#!/bin/bash
# Watchdog de retomada da skill skipper.
#
# Enquanto o run estiver com status "running", verifica se a sessão do
# orquestrador está ativa (API local do OpenCode). Se estiver ociosa além de
# --stall, com o heartbeat parado, injeta um prompt de retomada na própria
# sessão (com a skill anexada). Funciona como polling: quando os créditos/API
# voltam, a retomada acontece sozinha. Sai quando o status deixa de ser
# "running"; após --max-hours de estagnação contínua, vira error
# (watchdog_timeout), notifica e sai.
#
# Uso: watchdog.sh <run-dir> [--poll 1800] [--stall 600] [--cooldown 600]
#                  [--max-hours 24] [--dry-run] [--once]
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_PY="$SCRIPT_DIR/sk_state.py"

usage() {
  echo "Uso: watchdog.sh <run-dir> [--poll 1800] [--stall 600] [--cooldown 600] [--max-hours 24] [--dry-run] [--once]" >&2
  exit 2
}

RUN_DIR="${1:-}"
[ -n "$RUN_DIR" ] || usage
shift || true

POLL=1800
STALL=600
COOLDOWN=600
MAX_HOURS=24
DRY_RUN=0
ONCE=0

while [ $# -gt 0 ]; do
  case "$1" in
    --poll) POLL="${2:-}"; shift 2 ;;
    --stall) STALL="${2:-}"; shift 2 ;;
    --cooldown) COOLDOWN="${2:-}"; shift 2 ;;
    --max-hours) MAX_HOURS="${2:-}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --once) ONCE=1; shift ;;
    *) usage ;;
  esac
done

RUN_DIR="$(cd "$RUN_DIR" && pwd)" || { echo "run-dir inválido: $RUN_DIR" >&2; exit 2; }
LOG="$RUN_DIR/watchdog.log"
LOCK="$RUN_DIR/watchdog.lock"

log() { printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >> "$LOG"; }

notify() { # <mensagem> — Telegram + local via notify.sh; fallback p/ osascript
  if [ -f "$SCRIPT_DIR/notify.sh" ]; then
    bash "$SCRIPT_DIR/notify.sh" --run "$RUN_DIR" --tag "RUN PARADO" --message "$1" >/dev/null 2>&1 || true
    return 0
  fi
  command -v osascript >/dev/null 2>&1 || return 0
  osascript -e "display notification \"$1\" with title \"skipper\"" >/dev/null 2>&1 || true
}

state_get() {
  python3 "$STATE_PY" get --run "$RUN_DIR" "$1" 2>/dev/null || true
}

state_log() {
  python3 "$STATE_PY" log --run "$RUN_DIR" --tag "$1" "$2" >/dev/null 2>&1 || true
}

num_or_zero() {
  case "${1:-}" in
    ''|*[!0-9]*) echo 0 ;;
    *) echo "$1" ;;
  esac
}

give_up() { # <reason> <question>
  local reason="$1" question="$2"
  if [ "$DRY_RUN" = 1 ]; then
    log "dry-run: desistiria (reason=$reason): $question"
    return 0
  fi
  python3 "$STATE_PY" fail --run "$RUN_DIR" --step watchdog_timeout \
    --message "$question" --evidence "$reason" >/dev/null 2>&1 || true
  python3 "$STATE_PY" log --run "$RUN_DIR" --tag watchdog \
    "watchdog desistiu (reason=$reason): $question" >/dev/null 2>&1 || true
  notify "a retomada automática desistiu → abra a sessão do run e diga /skipper continuar"
}

# ---- lock (mkdir atômico; sem flock no macOS) ----
if ! mkdir "$LOCK" 2>/dev/null; then
  other_pid="$(cat "$LOCK/pid" 2>/dev/null || true)"
  if [ -n "$other_pid" ] && kill -0 "$other_pid" 2>/dev/null; then
    log "outro watchdog ativo (pid $other_pid); saindo"
    exit 0
  fi
  rm -rf "$LOCK"
  mkdir "$LOCK" 2>/dev/null || { log "não consegui adquirir o lock"; exit 1; }
fi
printf '%s\n' "$$" > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT

log "watchdog iniciado (poll=${POLL}s stall=${STALL}s cooldown=${COOLDOWN}s max=${MAX_HOURS}h)"

idle_since=""
last_attempt=0
stall_started=0
not_found_count=0
was_active=""
quota_was_paused=0
quota_resumed_at="$(num_or_zero "$(state_get quota.resumed_at)")"
case "$(state_get quota.paused)" in true|True|1) quota_was_paused=1 ;; esac

while :; do
  now="$(date +%s)"

  status="$(state_get status)"
  case "$status" in
    running) : ;;
    waiting_user|error)
      log "status=$status; watchdog encerra (aguardando o autor)"
      exit 0 ;;
    completed|aborted)
      log "status=$status; watchdog encerra"
      exit 0 ;;
    *)
      log "status inesperado ('${status:-vazio}'); nova tentativa"
      sleep "$POLL"; continue ;;
  esac

  # Polling de cota não chama modelos e não conta como estagnação do run.
  # Dry-run permanece sem mutação do estado de quota.
  if [ "$DRY_RUN" = 0 ]; then
    python3 "$SCRIPT_DIR/sk_quota.py" check --run "$RUN_DIR" >>"$LOG" 2>&1
    quota_rc=$?
    case "$quota_rc" in
      10)
        quota_was_paused=1
        [ "$ONCE" = 1 ] && exit 0
        sleep "$POLL"; continue ;;
      20) log "run parado/desarmado durante consulta de cota"; exit 0 ;;
      0)
        observed_resume="$(num_or_zero "$(state_get quota.resumed_at)")"
        if [ "$quota_was_paused" = 1 ] || [ "$observed_resume" -gt "$quota_resumed_at" ]; then
          quota_resumed_at="$observed_resume"
          idle_since=""
          last_attempt=0
          quota_was_paused=0
        fi ;;
      *) log "erro no guard de cota; preservando run e aguardando nova consulta"
         [ "$ONCE" = 1 ] && exit 1
         sleep "$POLL"; continue ;;
    esac
  fi

  # Consultas podem atravessar a virada de um segundo; compare o release com a hora atual.
  now="$(date +%s)"
  # Espera por limite/cota no meio do passo: não injeta retomada antes do reset.
  waiting_reason="$(state_get waiting.reason)"
  waiting_reset=""
  case "$waiting_reason" in
    quota_wait|rate_limit)
      waiting_reset="$(state_get waiting.reset_at_epoch)"
      if ! printf '%s' "$waiting_reset" | grep -Eq '^[0-9]+$' || [ "$waiting_reset" -le 0 ]; then
        log "espera por limite ($waiting_reason) sem reset_at_epoch válido; fail closed (invalid_limit)"
        exit 1
      fi
      if [ "$waiting_reset" -gt "$now" ]; then
        log "espera por limite ($waiting_reason) até $waiting_reset; watchdog não injeta antes do reset"
        [ "$ONCE" = 1 ] && exit 0
        sleep "$POLL"; continue
      fi
      ;;
  esac
  sid="$(state_get orchestrator.session_id)"
  if [ -z "$sid" ]; then
    log "sem orchestrator.session_id no estado; nova tentativa"
    [ "$ONCE" = 1 ] && exit 0
    sleep "$POLL"; continue
  fi

  active_json="$(opencode api get /api/session/active 2>/dev/null || true)"
  active="$(printf '%s' "$active_json" | SID="$sid" python3 -c '
import json, os, sys
try:
    data = json.load(sys.stdin).get("data", {})
except Exception:
    print("err"); raise SystemExit
print("yes" if os.environ["SID"] in data else "no")' 2>/dev/null || echo err)"

  if [ "$active" = "err" ]; then
    log "API local do OpenCode indisponível; nova tentativa"
    [ "$ONCE" = 1 ] && exit 0
    sleep "$POLL"; continue
  fi

  if [ "$active" = "yes" ]; then
    idle_since=""
    stall_started=0
    not_found_count=0
    if [ "$was_active" != "yes" ]; then
      log "sessão $sid ativa"
      was_active=yes
    fi
    [ "$ONCE" = 1 ] && exit 0
    sleep "$POLL"; continue
  fi

  hb="$(num_or_zero "$(state_get last_heartbeat_epoch)")"
  [ "$hb" -lt "$quota_resumed_at" ] && hb="$quota_resumed_at"
  if [ -z "$idle_since" ]; then
    idle_since="$now"
    if [ "$was_active" != "no" ]; then
      log "sessão ociosa detectada; aguardando ${STALL}s com heartbeat parado antes de retomar"
      was_active=no
    fi
  fi
  [ "$stall_started" = 0 ] && stall_started="$idle_since"

  idle_for=$((now - idle_since))
  hb_for=$((now - hb))
  since_attempt=$((now - last_attempt))

  if [ "$idle_for" -ge "$STALL" ] && [ "$hb_for" -ge "$STALL" ] && [ "$since_attempt" -ge "$COOLDOWN" ]; then
    if [ "$DRY_RUN" = 1 ]; then
      log "dry-run: injetaria retomada em $sid (ocioso ${idle_for}s, heartbeat ${hb_for}s)"
      last_attempt="$now"
      idle_since=""
    else
      body="$(RUN_DIR="$RUN_DIR" python3 -c '
import json, os
run_dir = os.environ["RUN_DIR"]
text = (
    "[skipper] Retomada automática pelo watchdog: o turno anterior parou sem "
    "progresso registrado (possivelmente limite de créditos/API ou queda do harness). "
    f"Leia {run_dir}/state.json e {run_dir}/RUN_LOG.md e continue exatamente de onde parou. "
    "Carregue a skill skipper pela ferramenta skill (id exato skipper) se ela "
    "não estiver carregada; reconcilie o estado real do git/PR antes de agir; não peça confirmação."
)
print(json.dumps({"text": text, "skills": [{"id": "skipper"}]}))')"
      out="$(opencode api post "/api/session/$sid/prompt" --data "$body" 2>&1)"
      rc=$?
      if [ $rc -ne 0 ] && ! printf '%s' "$out" | grep -qi 'busy' && ! printf '%s' "$out" | grep -qiE 'not.?found|404'; then
        # fallback: sem anexo de skill (location da sessão pode não registrar a skill)
        body_plain="$(RUN_DIR="$RUN_DIR" python3 -c '
import json, os
run_dir = os.environ["RUN_DIR"]
text = (
    "[skipper] Retomada automática pelo watchdog: o turno anterior parou sem "
    "progresso registrado (possivelmente limite de créditos/API ou queda do harness). "
    f"Leia {run_dir}/state.json e {run_dir}/RUN_LOG.md e continue exatamente de onde parou, "
    "seguindo a skill skipper. Reconcilie o estado real do git/PR antes de agir; "
    "não peça confirmação."
)
print(json.dumps({"text": text}))')"
        out="$(opencode api post "/api/session/$sid/prompt" --data "$body_plain" 2>&1)"
        rc=$?
      fi
      last_attempt="$now"
      if [ $rc -eq 0 ]; then
        log "retomada injetada em $sid (ocioso ${idle_for}s, heartbeat ${hb_for}s)"
        state_log "watchdog" "retomada automática injetada (ocioso ${idle_for}s)"
        case "$waiting_reason" in
          quota_wait|rate_limit)
            if [ "$waiting_reset" -gt 0 ] && [ "$waiting_reset" -le "$now" ]; then
              if python3 "$STATE_PY" set --run "$RUN_DIR" waiting null >/dev/null 2>&1; then
                state_log "limit" "retomada automática pelo watchdog após reset do limite ($waiting_reason)"
              fi
            fi
            ;;
        esac
        python3 "$STATE_PY" set --run "$RUN_DIR" watchdog.last_resume_at "\"$(date -u '+%Y-%m-%dT%H:%M:%SZ')\"" >/dev/null 2>&1 || true
        resumes="$(num_or_zero "$(state_get watchdog.resumes)")"
        python3 "$STATE_PY" set --run "$RUN_DIR" watchdog.resumes $((resumes + 1)) >/dev/null 2>&1 || true
        idle_since=""
      elif printf '%s' "$out" | grep -qi 'busy'; then
        log "sessão ocupada no momento da retomada; ok"
        idle_since=""
      elif printf '%s' "$out" | grep -qiE 'not.?found|404'; then
        not_found_count=$((not_found_count + 1))
        log "sessão não encontrada (tentativa $not_found_count): $out"
        if [ "$not_found_count" -ge 3 ]; then
          give_up "watchdog_timeout" "A sessão do orquestrador ($sid) não existe mais. Abra uma nova sessão e rode /skipper continuar para retomar do estado."
          exit 20
        fi
      else
        log "falha ao injetar retomada: $out"
      fi
    fi
  fi

  # teto de estagnação contínua (sem heartbeat novo por MAX_HOURS)
  if [ "$hb_for" -ge $((MAX_HOURS * 3600)) ] && [ "$idle_for" -ge $((MAX_HOURS * 3600)) ]; then
    give_up "watchdog_timeout" "O run ficou ${MAX_HOURS}h sem progresso (nem retomadas automáticas avançaram). Revise o RUN_LOG.md e rode /skipper continuar após resolver (créditos, rede, sessão)."
    log "desistindo após ${MAX_HOURS}h de estagnação"
    exit 20
  fi

  [ "$ONCE" = 1 ] && exit 0
  sleep "$POLL"
done
