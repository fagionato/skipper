#!/usr/bin/env bash
# Instala a skill skipper e os agentes globais por harness neste repositório.
#
# O checkout é a fonte única: os symlinks apontam para <repo>/skill e
# <repo>/agents/{claude,opencode}/; os scripts do motor e dos runners ficam em
# <repo>/scripts (o `arm` copia RUNTIME_FILES para $RUN_DIR/runtime). Antes de
# instalar, o script confere que o checkout tem skill, doctor, estado, runtime
# e os runners externos (opencode, codex, claude, muse, antigravity, dsh);
# checkout incompleto falha fechado. Nenhum segredo é lido nem gravado.
#
# Uso:
#   bash install.sh [--dry-run]
#   bash install.sh --uninstall [--dry-run]
#   bash install.sh --help
#
# Symlinks da skill:
#   $HOME/.agents/skills/skipper
#   $HOME/.claude/skills/skipper
#   $HOME/.codex/skills/skipper
#   ${XDG_CONFIG_HOME:-$HOME/.config}/opencode/skills/skipper
#   $HOME/.gemini/config/skills/skipper
# Agentes globais:
#   $HOME/.claude/agents/skipper-*.md
#   ${XDG_CONFIG_HOME:-$HOME/.config}/opencode/agents/skipper-*.md
# Muse/DSH: só instala se o diretório for confirmado por probe/convenção via
#   SKIPPER_MUSE_SKILLS_DIR / SKIPPER_DSH_SKILLS_DIR (absoluto ou ~/...);
#   senão imprime o que faltou e pula.
#
# Idempotente; nunca sobrescreve arquivo ou symlink alheio (avisa e pula).
# Posse de um symlink = alvo resolvido igual ao alvo esperado daquele destino.
# --uninstall remove somente symlinks que apontam para o alvo esperado deste repo.
# HOME e XDG_CONFIG_HOME alternativos são respeitados; XDG_CONFIG_HOME relativo
# cai para ~/.config. --dry-run não escreve nada.
#
# Saída: 0 quando instala/remove ou apenas pula caminhos alheios (aviso; o
# resumo traz pulados=); 1 quando alguma escrita (criar, atualizar ou remover)
# falha depois de conferida (o resumo traz falhas=).
# Janela residual: a revalidação e a ação ficam no mesmo processo Python, mas um
# escritor concorrente no mesmo diretório ainda pode trocar o destino entre o
# lstat e o syscall; nesse caso o script falha e não conta o item como sucesso.
set -u

SCRIPT_PATH="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "${BASH_SOURCE[0]}")"
SCRIPT_DIR="$(cd "$(dirname "$SCRIPT_PATH")" && pwd -P)"
REPO_ROOT="$SCRIPT_DIR"
SKILL_SRC="$REPO_ROOT/skill"
HOME_DIR="${HOME:?HOME não definido}"
XDG_RAW="${XDG_CONFIG_HOME:-}"
case "$XDG_RAW" in
  /*) XDG_DIR="$XDG_RAW" ;;
  *) XDG_DIR="$HOME_DIR/.config" ;;
esac
INSTALL_SH="$REPO_ROOT/install.sh"

DRY_RUN=0
UNINSTALL=0

CREATED=0
UPDATED=0
EXISTING=0
SKIPPED=0
REMOVED=0
FAILED=0

STATUS=""
DETAIL=""

usage() {
  awk 'NR > 1 { if ($0 == "set -u") exit; sub(/^# ?/, ""); print }' "$0"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) DRY_RUN=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *)
      echo "install.sh: argumento desconhecido: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

# Pré-condição fail closed: o checkout precisa ter os scripts que a skill,
# o doctor e os runners externos usam (RUNTIME_FILES + RUNNER_CLIS + doctor).
if [ "$UNINSTALL" != 1 ]; then
  if [ ! -f "$SKILL_SRC/SKILL.md" ]; then
    echo "✗ skill não encontrada em $SKILL_SRC (SKILL.md ausente)" >&2
    exit 1
  fi
  preflight_rc=0
  missing_required="$(python3 -B - "$REPO_ROOT" <<'PY'
import sys
from pathlib import Path

root = Path(sys.argv[1])
scripts = root / "scripts"
missing = []
for directory in ("queue_parsers", "delivery_profiles"):
    path = scripts / directory
    if not path.is_dir():
        missing.append(f"{directory}/")
    elif not any(path.glob("*.py")):
        missing.append(f"{directory}/*.py")
if missing:
    print("\n".join(missing))
    raise SystemExit(0)

sys.path.insert(0, str(scripts))
try:
    import sk_doctor
    import sk_state
except Exception as exc:  # checkout quebrado: import nem funciona
    print(f"import:{exc}")
    raise SystemExit(0)

required = set(sk_state.RUNTIME_FILES)
required.update(script for _, _, script in sk_doctor.RUNNER_CLIS)
required.add("sk_doctor.py")
required.add("sk_state.py")
required.add("sk_sweep.py")
missing = sorted(name for name in required if not (scripts / name).is_file())
print("\n".join(missing))
PY
)" || preflight_rc=$?
  if [ "$preflight_rc" -ne 0 ]; then
    echo "✗ não foi possível validar o checkout em $REPO_ROOT: preflight python3 saiu $preflight_rc" >&2
    exit 1
  fi
  if [ -n "$missing_required" ]; then
    case "$missing_required" in
      import:*)
        echo "✗ não foi possível validar o checkout em $REPO_ROOT: ${missing_required#import:}" >&2
        ;;
      *)
        echo "✗ checkout incompleto em $REPO_ROOT; faltam itens em scripts/:" >&2
        while IFS= read -r name; do
          [ -n "$name" ] && echo "  - $name" >&2
        done <<< "$missing_required"
        ;;
    esac
    exit 1
  fi
fi

expand_home() {
  case "$1" in
    "~") printf '%s' "$HOME_DIR" ;;
    "~/"*) printf '%s/%s' "$HOME_DIR" "${1#\~/}" ;;
    *) printf '%s' "$1" ;;
  esac
}

# Helper único de inspeção/ação: valida posse pelo alvo resolvido esperado,
# revalida imediatamente antes de agir (sem -f) e confere o pós-estado no mesmo
# processo. Emite status na 1a linha e detalhe na 2a linha.
run_link_action() { # <modo> <destino> <alvo-esperado>
  local output line
  output="$(python3 - "$1" "$2" "$3" <<'PY'
import os
import subprocess
import sys

mode, dest, expected = sys.argv[1], sys.argv[2], sys.argv[3]
plan = mode.startswith("plan-")
action = mode[5:] if plan else mode


def out(status, detail=""):
    print(status)
    print(detail)
    raise SystemExit(1 if status == "error" else 0)


def owned():
    try:
        return os.path.realpath(dest) == os.path.realpath(expected)
    except OSError:
        return False


def run_tool(argv):
    try:
        proc = subprocess.run(argv, capture_output=True, text=True)
        return proc.returncode, (proc.stderr or proc.stdout or "").strip()
    except OSError as exc:
        return 127, str(exc)


def create_link():
    # `ln -s` sem -f: nunca sobrescreve; se o destino virar diretório na
    # janela, o ln aninha um link e o pós-check o remove antes de falhar.
    rc, err = run_tool(["ln", "-s", expected, dest])
    if rc != 0:
        return False, err or f"ln saiu com {rc}"
    if (
        os.path.islink(dest)
        and owned()
        and os.readlink(dest) == expected
    ):
        return True, ""
    if os.path.isdir(dest):
        base = os.path.realpath(dest) if os.path.islink(dest) else dest
        nested = os.path.join(base, os.path.basename(expected.rstrip("/")))
        if os.path.islink(nested) and os.readlink(nested) == expected:
            try:
                os.unlink(nested)
            except OSError:
                pass
        return False, "destino virou diretório durante a criação; link aninhado removido"
    return False, "verificação pós-criação falhou"


if action == "install":
    if os.path.lexists(dest):
        if not os.path.islink(dest):
            out("foreign-nonlink")
        raw = os.readlink(dest)
        if not owned():
            out("foreign-link", raw)
        if raw == expected:
            out("existing")
        if plan:
            out("planned-update")
        if not os.path.islink(dest) or not owned():
            out("error", "destino mudou antes da atualização")
        try:
            os.unlink(dest)
        except OSError as exc:
            out("error", str(exc))
        ok, err = create_link()
        if not ok:
            out("error", err)
        out("updated")
    if plan:
        out("planned-create")
    if os.path.lexists(dest):
        out("error", "destino apareceu antes da criação")
    try:
        parent = os.path.dirname(dest) or "."
        os.makedirs(parent, exist_ok=True)
    except OSError as exc:
        out("error", str(exc))
    # revalidação imediatamente antes de agir (ln -s sem -f)
    if os.path.lexists(dest):
        out("error", "destino apareceu antes da criação")
    ok, err = create_link()
    if not ok:
        out("error", err)
    out("created")

if action == "uninstall":
    if not os.path.lexists(dest):
        out("absent")
    if not os.path.islink(dest):
        out("foreign-nonlink")
    raw = os.readlink(dest)
    if not owned():
        out("foreign-link", raw)
    if plan:
        out("planned-remove", raw)
    if not os.path.islink(dest) or not owned():
        out("error", "destino mudou antes da remoção")
    tmp = f"{dest}.skipper-rm-{os.getpid()}-{os.urandom(4).hex()}"
    try:
        os.rename(dest, tmp)
    except OSError as exc:
        out("error", str(exc))
    rc, err = run_tool(["rm", tmp])
    if rc != 0:
        if os.path.lexists(tmp) and not os.path.lexists(dest):
            try:
                os.rename(tmp, dest)
            except OSError:
                pass
        elif os.path.lexists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        out("error", err or f"rm saiu com {rc}")
    if os.path.lexists(tmp):
        if not os.path.lexists(dest):
            try:
                os.rename(tmp, dest)
            except OSError:
                pass
        out("error", "verificação pós-remoção falhou")
    if os.path.lexists(dest):
        out("error", "destino apareceu durante a remoção")
    out("removed", raw)

out("error", "modo inválido")
PY
)"
  local rc=$?
  STATUS=""
  DETAIL=""
  if [ -z "$output" ]; then
    STATUS="error"
    DETAIL="helper de symlink falhou (rc=$rc)"
    return 1
  fi
  while IFS= read -r line; do
    if [ -z "$STATUS" ]; then
      STATUS="$line"
    else
      DETAIL="$line"
    fi
  done <<< "$output"
  return "$rc"
}

install_link() { # <destino> <alvo absoluto>
  local dest="$1" target="$2" mode status detail rc
  if [ "$DRY_RUN" = 1 ]; then
    mode="plan-install"
  else
    mode="install"
  fi
  run_link_action "$mode" "$dest" "$target"
  rc=$?
  status="$STATUS"
  detail="$DETAIL"
  case "$status" in
    created)
      echo "✓ criado: $dest -> $target"
      CREATED=$((CREATED + 1))
      ;;
    updated)
      echo "✓ atualizado: $dest -> $target"
      UPDATED=$((UPDATED + 1))
      ;;
    existing)
      echo "✓ existe: $dest -> $target"
      EXISTING=$((EXISTING + 1))
      ;;
    planned-create)
      echo "[dry-run] criaria symlink: $dest -> $target"
      CREATED=$((CREATED + 1))
      ;;
    planned-update)
      echo "[dry-run] atualizaria symlink: $dest -> $target"
      UPDATED=$((UPDATED + 1))
      ;;
    foreign-nonlink)
      echo "⚠ pulado (arquivo/diretório alheio): $dest"
      SKIPPED=$((SKIPPED + 1))
      ;;
    foreign-link)
      echo "⚠ pulado (symlink alheio): $dest -> $detail"
      SKIPPED=$((SKIPPED + 1))
      ;;
    error|*)
      if [ -z "$status" ] || [ "$rc" -ne 0 ]; then
        echo "✗ falha ao instalar $dest: ${detail:-erro de escrita}" >&2
        FAILED=$((FAILED + 1))
      else
        echo "✗ falha ao instalar $dest: status inesperado ($status)" >&2
        FAILED=$((FAILED + 1))
      fi
      ;;
  esac
}

uninstall_link() { # <destino> <alvo esperado>
  local dest="$1" expected="$2" mode status detail rc
  if [ "$DRY_RUN" = 1 ]; then
    mode="plan-uninstall"
  else
    mode="uninstall"
  fi
  run_link_action "$mode" "$dest" "$expected"
  rc=$?
  status="$STATUS"
  detail="$DETAIL"
  case "$status" in
    removed)
      echo "✓ removido: $dest -> $detail"
      REMOVED=$((REMOVED + 1))
      ;;
    planned-remove)
      echo "[dry-run] removeria symlink: $dest -> $detail"
      REMOVED=$((REMOVED + 1))
      ;;
    foreign-nonlink)
      echo "⚠ pulado (não é symlink): $dest"
      SKIPPED=$((SKIPPED + 1))
      ;;
    foreign-link)
      echo "⚠ pulado (symlink alheio): $dest -> $detail"
      SKIPPED=$((SKIPPED + 1))
      ;;
    absent)
      ;;
    error|*)
      if [ -z "$status" ] || [ "$rc" -ne 0 ]; then
        echo "✗ falha ao remover $dest: ${detail:-erro de escrita}" >&2
        FAILED=$((FAILED + 1))
      else
        echo "✗ falha ao remover $dest: status inesperado ($status)" >&2
        FAILED=$((FAILED + 1))
      fi
      ;;
  esac
}

install_agents() { # <harness> <dir origem> <dir destino>
  local harness="$1" src_dir="$2" dest_dir="$3" src name dest
  if [ ! -d "$src_dir" ]; then
    return 0
  fi
  for src in "$src_dir"/skipper-*.md; do
    [ -f "$src" ] || continue
    name="$(basename "$src")"
    dest="$dest_dir/$name"
    install_link "$dest" "$src"
  done
}

uninstall_agents_dir() { # <harness> <dir destino>
  local harness="$1" dir="$2" link name expected
  [ -d "$dir" ] || return 0
  for link in "$dir"/skipper-*.md; do
    [ -L "$link" ] || continue
    name="$(basename "$link")"
    expected="$REPO_ROOT/agents/$harness/$name"
    uninstall_link "$link" "$expected"
  done
}

install_optional_skill() { # <rótulo> <var de diretório> <valor bruto>
  local label="$1" label_var="$2" raw="$3" expanded=""
  if [ -z "$raw" ]; then
    echo "⚠ $label: diretório de skills não confirmado por probe; pulado (defina $label_var=/caminho/absoluto para confirmar)"
    SKIPPED=$((SKIPPED + 1))
    return 0
  fi
  expanded="$(expand_home "$raw")"
  case "$expanded" in
    /*) ;;
    *)
      echo "⚠ $label: $label_var deve ser absoluto após expandir ~: $raw; pulado"
      SKIPPED=$((SKIPPED + 1))
      return 0
      ;;
  esac
  install_link "$expanded/skipper" "$SKILL_SRC"
}

uninstall_optional_skill() { # <rótulo> <var de diretório> <valor bruto>
  local label="$1" label_var="$2" raw="$3" expanded=""
  if [ -z "$raw" ]; then
    echo "· $label: diretório de skills não confirmado; nada a remover"
    return 0
  fi
  expanded="$(expand_home "$raw")"
  case "$expanded" in
    /*) ;;
    *)
      echo "⚠ $label: $label_var deve ser absoluto após expandir ~: $raw; pulado"
      SKIPPED=$((SKIPPED + 1))
      return 0
      ;;
  esac
  uninstall_link "$expanded/skipper" "$SKILL_SRC"
}

muse_raw="${SKIPPER_MUSE_SKILLS_DIR:-${MUSE_SKILLS_DIR:-}}"
dsh_raw="${SKIPPER_DSH_SKILLS_DIR:-${DSH_SKILLS_DIR:-}}"

if [ "$UNINSTALL" = 1 ]; then
  echo "Desinstalando symlinks do Skipper que apontam para $REPO_ROOT"
  uninstall_link "$HOME_DIR/.agents/skills/skipper" "$SKILL_SRC"
  uninstall_link "$HOME_DIR/.claude/skills/skipper" "$SKILL_SRC"
  uninstall_link "$HOME_DIR/.codex/skills/skipper" "$SKILL_SRC"
  uninstall_link "$XDG_DIR/opencode/skills/skipper" "$SKILL_SRC"
  uninstall_link "$HOME_DIR/.gemini/config/skills/skipper" "$SKILL_SRC"
  uninstall_agents_dir "claude" "$HOME_DIR/.claude/agents"
  uninstall_agents_dir "opencode" "$XDG_DIR/opencode/agents"
  uninstall_optional_skill "Muse" "SKIPPER_MUSE_SKILLS_DIR" "$muse_raw"
  uninstall_optional_skill "DSH" "SKIPPER_DSH_SKILLS_DIR" "$dsh_raw"
  if [ "$DRY_RUN" = 1 ]; then
    echo "resumo (dry-run): removeria=$REMOVED pulados=$SKIPPED falhas=$FAILED"
  else
    echo "resumo: removidos=$REMOVED pulados=$SKIPPED falhas=$FAILED"
  fi
  if [ "$FAILED" -gt 0 ]; then
    exit 1
  fi
  exit 0
fi

echo "Instalando Skipper de $REPO_ROOT"
install_link "$HOME_DIR/.agents/skills/skipper" "$SKILL_SRC"
install_link "$HOME_DIR/.claude/skills/skipper" "$SKILL_SRC"
install_link "$HOME_DIR/.codex/skills/skipper" "$SKILL_SRC"
install_link "$XDG_DIR/opencode/skills/skipper" "$SKILL_SRC"
install_link "$HOME_DIR/.gemini/config/skills/skipper" "$SKILL_SRC"
install_agents "claude" "$REPO_ROOT/agents/claude" "$HOME_DIR/.claude/agents"
install_agents "opencode" "$REPO_ROOT/agents/opencode" "$XDG_DIR/opencode/agents"
install_optional_skill "Muse" "SKIPPER_MUSE_SKILLS_DIR" "$muse_raw"
install_optional_skill "DSH" "SKIPPER_DSH_SKILLS_DIR" "$dsh_raw"
if [ "$DRY_RUN" = 1 ]; then
  echo "resumo (dry-run): criaria=$CREATED atualizaria=$UPDATED existentes=$EXISTING pulados=$SKIPPED falhas=$FAILED"
else
  echo "resumo: criados=$CREATED atualizados=$UPDATED existentes=$EXISTING pulados=$SKIPPED falhas=$FAILED"
fi
if [ "$FAILED" -gt 0 ]; then
  exit 1
fi
exit 0
