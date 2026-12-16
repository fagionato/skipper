#!/bin/bash
# Notificações da skill skipper (best-effort: nunca quebra o fluxo).
#
# Canais:
#   - Telegram (principal, push no celular) — bot próprio; token e config fora do repo.
#   - macOS (osascript) — aviso local no Mac.
#   - Reminders — o agente cria/atualiza via MCP (este script não mexe no app).
#
# Uso:
#   notify.sh --run <run-dir|-> --tag <evento> --message <texto> [--project <nome>] [--dry-run] [--no-local] [--require-telegram]
#   notify.sh setup-telegram     # pede o token do bot (não fica no histórico) e salva com 600
#   notify.sh discover-chat      # descobre o chat_id via getUpdates e grava a config
#   notify.sh test               # envia mensagem de teste (sai != 0 se o Telegram falhar)
#
# Config (fora do repo):  ~/.config/secretaria/skipper-notify.json   (600)
#   {"telegram": {"enabled": true, "chat_id": "...", "token_file": "~/.config/secretaria/telegram-skipper.token",
#                 "projects": {"<project.id>": {"message_thread_id": "..."}}},
#    "local": {"enabled": true}}
# Compatibilidade: sem o arquivo novo, usa ~/.config/secretaria/achei-execucao-notify.json.
# Overrides para teste: SKIPPER_NOTIFY_CONFIG, SKIPPER_TELEGRAM_TOKEN_FILE, SKIPPER_TELEGRAM_API_BASE
# (ACHEI_* continua aceito como fallback).
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NEW_CONF="$HOME/.config/secretaria/skipper-notify.json"
OLD_CONF="$HOME/.config/secretaria/achei-execucao-notify.json"
if [ -n "${SKIPPER_NOTIFY_CONFIG:-}" ]; then
  CONF="$SKIPPER_NOTIFY_CONFIG"
elif [ -n "${ACHEI_NOTIFY_CONFIG:-}" ]; then
  CONF="$ACHEI_NOTIFY_CONFIG"
elif [ -f "$NEW_CONF" ]; then
  CONF="$NEW_CONF"
elif [ -f "$OLD_CONF" ]; then
  CONF="$OLD_CONF"
else
  CONF="$NEW_CONF"
fi
DEFAULT_TOKEN_FILE="$HOME/.config/secretaria/telegram-skipper.token"
LEGACY_TOKEN_FILE="$HOME/.config/secretaria/telegram-achei.token"
API_BASE="${SKIPPER_TELEGRAM_API_BASE:-${ACHEI_TELEGRAM_API_BASE:-https://api.telegram.org}}"

usage() {
  sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//'
  exit 2
}

die() { echo "notify: $*" >&2; exit 1; }

log_line() { # <run-dir> <texto>
  local dir="$1" text="$2"
  [ -n "$dir" ] && [ "$dir" != "-" ] && [ -d "$dir" ] || return 0
  printf '[%s] %s\n' "$(date '+%F %T')" "$text" >> "$dir/notify.log"
}

conf_get() { # <dot.path>
  python3 - "$CONF" "$1" <<'PY' 2>/dev/null || true
import json, sys
try:
    data = json.load(open(sys.argv[1]))
except Exception:
    data = {}
cur = data
for part in sys.argv[2].split("."):
    cur = cur.get(part) if isinstance(cur, dict) else None
print("" if cur is None else cur)
PY
}

local_enabled() {
  case "$(conf_get local.enabled)" in
    false|False|0) return 1 ;;
    *) return 0 ;;
  esac
}

expand_home_path() {
  case "$1" in
    "~") printf '%s' "$HOME" ;;
    "~/"*) printf '%s/%s' "$HOME" "${1#\~/}" ;;
    *) printf '%s' "$1" ;;
  esac
}

setup_token_path() {
  local f
  if [ -n "${SKIPPER_TELEGRAM_TOKEN_FILE:-}" ]; then
    f="$SKIPPER_TELEGRAM_TOKEN_FILE"
  elif [ -n "${ACHEI_TELEGRAM_TOKEN_FILE:-}" ]; then
    f="$ACHEI_TELEGRAM_TOKEN_FILE"
  else
    f="$(conf_get telegram.token_file)"
    [ -n "$f" ] || f="$DEFAULT_TOKEN_FILE"
  fi
  expand_home_path "$f"
}

token_file_path() {
  local f
  if [ -n "${SKIPPER_TELEGRAM_TOKEN_FILE:-}" ]; then
    f="$SKIPPER_TELEGRAM_TOKEN_FILE"
  elif [ -n "${ACHEI_TELEGRAM_TOKEN_FILE:-}" ]; then
    f="$ACHEI_TELEGRAM_TOKEN_FILE"
  else
    f="$(conf_get telegram.token_file)"
    if [ -z "$f" ]; then
      if [ -s "$DEFAULT_TOKEN_FILE" ] || [ ! -s "$LEGACY_TOKEN_FILE" ]; then
        f="$DEFAULT_TOKEN_FILE"
      else
        f="$LEGACY_TOKEN_FILE"
      fi
    fi
  fi
  expand_home_path "$f"
}

token_value() {
  local f
  f="$(token_file_path)" || return 1
  [ -s "$f" ] || return 1
  tr -d ' \t\r\n' < "$f"
}

escape_osa() {
  printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' | tr '\n' ' '
}

send_local() { # <titulo> <texto>
  command -v osascript >/dev/null 2>&1 || return 1
  osascript -e "display notification \"$(escape_osa "$2")\" with title \"$(escape_osa "$1")\"" >/dev/null 2>&1
}

thread_id_for_project() {
  local value="" lookup="${PROJECT_LOOKUP_NAME:-$PROJECT_NAME}"
  if [ -n "${PROJECT_ID:-}" ]; then
    value="$(conf_get "telegram.projects.$PROJECT_ID.message_thread_id")"
  fi
  if [ -z "$value" ] && [ -n "$lookup" ]; then
    value="$(python3 - "$CONF" "$lookup" <<'PY' 2>/dev/null || true
import json, re, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    raise SystemExit(0)
projects = ((data.get("telegram") or {}).get("projects") or {})
name = sys.argv[2]
def norm(value):
    return re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")
for key in (name, name.lower(), norm(name)):
    entry = projects.get(key)
    if isinstance(entry, dict):
        value = entry.get("message_thread_id")
        if value not in (None, ""):
            print(value)
            raise SystemExit(0)
for key, entry in projects.items():
    if isinstance(entry, dict) and norm(key) == norm(name):
        value = entry.get("message_thread_id")
        if value not in (None, ""):
            print(value)
            break
PY
)"
  fi
  if [ -z "$value" ] && [ -n "${PROJECT_CONFIG_THREAD:-}" ]; then
    value="$PROJECT_CONFIG_THREAD"
  fi
  if [ -z "$value" ]; then
    value="$(conf_get telegram.message_thread_id)"
  fi
  printf '%s' "$value"
}

send_telegram() { # <texto>; motivo da falha vai para stderr
  local text="$1" chat tok resp rc thread
  chat="$(conf_get telegram.chat_id)"
  [ -n "$chat" ] || { echo "sem chat_id configurado (rode discover-chat)" >&2; return 1; }
  tok="$(token_value)" || { echo "token do bot ausente/vazio (arquivo de token ausente ou vazio)" >&2; return 1; }
  thread="$(thread_id_for_project)"
  if [ -n "$thread" ]; then
    resp="$(curl -fsS --max-time 5 -X POST "$API_BASE/bot$tok/sendMessage" \
        -d chat_id="$chat" -d message_thread_id="$thread" --data-urlencode text="$text" 2>&1)"
  else
    resp="$(curl -fsS --max-time 5 -X POST "$API_BASE/bot$tok/sendMessage" \
        -d chat_id="$chat" --data-urlencode text="$text" 2>&1)"
  fi
  rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "falha de rede/API (curl rc=$rc): $(printf '%s' "$resp" | head -c 120)" >&2
    return 1
  fi
  printf '%s' "$resp" | grep -q '"ok":true' || { echo "resposta inesperada: $(printf '%s' "$resp" | head -c 160)" >&2; return 1; }
  return 0
}

setup_telegram() {
  local tok target
  target="$(setup_token_path)"
  mkdir -p "$(dirname "$target")"
  read -rsp "Cole o token do bot (BotFather) e aperte Enter: " tok
  printf '\n'
  [ -n "$tok" ] || die "token vazio"
  umask 077
  printf '%s\n' "$tok" > "$target"
  chmod 600 "$target"
  echo "✅ token salvo em $target"
  echo "Próximo passo: mande qualquer mensagem para o seu bot no Telegram e rode:"
  echo "  bash \"$0\" discover-chat"
}

discover_chat() {
  local tok resp target
  tok="$(token_value)" || die "token do bot ausente — rode setup-telegram primeiro"
  resp="$(curl -fsS --max-time 15 "$API_BASE/bot$tok/getUpdates")" || die "falha ao falar com a API do Telegram (token/rede)"
  target="$(token_file_path)"
  CONF="$CONF" TOKEN_FILE="$target" RESP="$resp" python3 - <<'PY' || exit 1
import json, os, sys
resp = json.loads(os.environ["RESP"])
if not resp.get("ok"):
    print("getUpdates retornou ok=false: " + json.dumps(resp)[:200], file=sys.stderr)
    raise SystemExit(1)
chat = None
for upd in reversed(resp.get("result", [])):
    msg = upd.get("message") or upd.get("edited_message") or upd.get("channel_post") or {}
    value = (msg.get("chat") or {}).get("id")
    if value is not None:
        chat = value
        break
if chat is None:
    print("nenhuma mensagem encontrada — mande 'oi' para o bot no Telegram e rode de novo", file=sys.stderr)
    raise SystemExit(1)
conf_path = os.environ["CONF"]
conf = {}
try:
    with open(conf_path, encoding="utf-8") as fh:
        conf = json.load(fh)
except Exception:
    pass
conf.setdefault("telegram", {})["enabled"] = True
conf["telegram"]["chat_id"] = str(chat)
conf["telegram"]["token_file"] = os.environ["TOKEN_FILE"]
conf.setdefault("local", {}).setdefault("enabled", True)
os.makedirs(os.path.dirname(conf_path), exist_ok=True)
with open(conf_path, "w", encoding="utf-8") as fh:
    json.dump(conf, fh, ensure_ascii=False, indent=2)
    fh.write("\n")
os.chmod(conf_path, 0o600)
masked = str(chat)
print(f"✅ chat_id descoberto: {masked[:3]}…{masked[-3:]} (config: {conf_path})")
PY
  chmod 600 "$target" 2>/dev/null || true
  echo "Próximo passo: bash \"$0\" test"
}

run_notify() {
  local run_dir="$1" tag="$2" message="$3" dry="$4" no_local="$5"
  local prefix="[$PROJECT_NAME · skipper]" header full tg_status local_status err_file thread
  header="$prefix"
  [ -n "$tag" ] && header="$prefix $tag"
  TG_FAILED=0
  if [ -n "$tag" ]; then
    full="$header"$'\n'"$message"
  else
    full="$prefix $message"
  fi

  if [ "$dry" = 1 ]; then
    thread="$(thread_id_for_project)"
    echo "dry-run: projeto=$PROJECT_NAME · prefixo=$header · tópico=${thread:-nenhum}"
    echo "dry-run: Telegram=$( [ -n "$(conf_get telegram.chat_id)" ] && echo configurado || echo não-configurado ) · token=$( token_value >/dev/null 2>&1 && echo presente || echo ausente ) · local=$( local_enabled && echo on || echo off )"
    echo "dry-run: mensagem: ${full//$'\n'/ · }"
    return 0
  fi

  tg_status="skip"
  err_file="$(mktemp -t ac-notify-err)"
  if send_telegram "$full" 2>"$err_file"; then
    tg_status="ok"
  else
    tg_status="fail: $(head -c 120 "$err_file" 2>/dev/null | tr '\n' ' ')"
    TG_FAILED=1
  fi
  rm -f "$err_file"

  local_status="skip"
  if [ "$no_local" = 1 ] || ! local_enabled; then
    local_status="skip"
  elif send_local "$header" "$message"; then
    local_status="ok"
  else
    local_status="fail"
  fi

  log_line "$run_dir" "tag='${tag:-}' telegram=$tg_status local=$local_status msg=$(printf '%s' "$message" | tr '\n' ' ' | cut -c1-300)"
  if [ "${REQUIRE_TG:-0}" = 1 ] && [ "$TG_FAILED" = 1 ]; then
    return 1
  fi
  return 0
}

# ---------------- main ----------------
MODE="notify"
RUN_DIR=""
TAG=""
MESSAGE=""
PROJECT_ARG=""
DRY=0
NO_LOCAL=0
REQUIRE_TG=0

while [ $# -gt 0 ]; do
  case "$1" in
    setup-telegram) MODE="setup"; shift ;;
    discover-chat) MODE="discover"; shift ;;
    test) MODE="test"; shift ;;
    --run) RUN_DIR="${2:-}"; shift 2 ;;
    --tag) TAG="${2:-}"; shift 2 ;;
    --message) MESSAGE="${2:-}"; shift 2 ;;
    --project) PROJECT_ARG="${2:-}"; shift 2 ;;
    --dry-run) DRY=1; shift ;;
    --no-local) NO_LOCAL=1; shift ;;
    --require-telegram) REQUIRE_TG=1; shift ;;
    -h|--help) usage ;;
    *) echo "notify: argumento desconhecido: $1" >&2; usage ;;
  esac
done

PROJECT_NAME=""
PROJECT_ID=""
STATE_PROJECT_NAME=""
PROJECT_LOOKUP_NAME=""
PROJECT_CONFIG_THREAD=""
if [ -n "$RUN_DIR" ] && [ "$RUN_DIR" != "-" ] && [ -f "$RUN_DIR/state.json" ]; then
  state_project="$(python3 - "$RUN_DIR/state.json" "$SCRIPT_DIR" <<'PY' 2>/dev/null || true
import json, os, sys
from pathlib import Path
try:
    state = json.load(open(sys.argv[1], encoding="utf-8"))
except Exception:
    raise SystemExit(0)
project = state.get("project") if isinstance(state, dict) else None
if isinstance(project, dict):
    name = project.get("name") or project.get("id") or ""
    pid = project.get("id") or ""
elif isinstance(project, str):
    name, pid = project, ""
else:
    raise SystemExit(0)
label = name
thread = ""
canonical = ((state.get("repo") or {}).get("canonical_dir")
             if isinstance(state, dict) else None)
cfg_error = None
if canonical:
    try:
        sys.path.insert(0, sys.argv[2])
        import sk_config
        cfg = sk_config.try_load(canonical)
    except Exception as exc:
        cfg = None
        cfg_error = exc
    notify = (cfg or {}).get("notify") or {}
    label = notify.get("project_label") or name
    value = notify.get("telegram_thread_id")
    thread = "" if value in (None, "") else str(value)
if cfg_error is not None:
    try:
        from datetime import datetime
        log_path = Path(sys.argv[1]).parent / "notify.log"
        marker = "config: [notify] inválida: " + " ".join(str(cfg_error).split())
        try:
            existing = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            existing = ""
        if marker not in existing:
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(f"[{stamp}] {marker}\n")
    except Exception:
        pass
print(chr(31).join((str(pid), str(label), str(thread), str(name))))
PY
)"
  if [ -n "$state_project" ]; then
    IFS=$'\x1f' read -r PROJECT_ID state_label PROJECT_CONFIG_THREAD STATE_PROJECT_NAME <<< "$state_project"
    PROJECT_NAME="$state_label"
    PROJECT_LOOKUP_NAME="$STATE_PROJECT_NAME"
  fi
fi
if [ -n "$PROJECT_ARG" ]; then
  if [ "$PROJECT_NAME" != "$PROJECT_ARG" ] && [ "$STATE_PROJECT_NAME" != "$PROJECT_ARG" ]; then
    PROJECT_ID=""
    PROJECT_CONFIG_THREAD=""
    PROJECT_LOOKUP_NAME="$PROJECT_ARG"
  fi
  PROJECT_NAME="$PROJECT_ARG"
fi
[ -n "$PROJECT_LOOKUP_NAME" ] || PROJECT_LOOKUP_NAME="${STATE_PROJECT_NAME:-$PROJECT_NAME}"
[ -n "$PROJECT_NAME" ] || PROJECT_NAME="Skipper"

case "$MODE" in
  setup) setup_telegram ;;
  discover) discover_chat ;;
  test)
    run_notify "-" "teste" "Teste do canal de notificação da skill skipper. Se você está lendo isto no Telegram, está funcionando ✅" 0 0
    [ "$TG_FAILED" = 1 ] && die "Telegram NÃO operacional — confira setup-telegram/discover-chat (detalhes acima)"
    echo "✅ Telegram operacional"
    ;;
  notify)
    [ -n "$MESSAGE" ] || die "informe --message"
    run_notify "$RUN_DIR" "$TAG" "$MESSAGE" "$DRY" "$NO_LOCAL"
    ;;
esac
