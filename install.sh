#!/usr/bin/env bash
# Instala a skill skipper e os agentes globais por harness neste repositório.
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
# Agentes globais:
#   $HOME/.claude/agents/skipper-*.md
#   ${XDG_CONFIG_HOME:-$HOME/.config}/opencode/agents/skipper-*.md
# Muse/DSH: só instala se o diretório for confirmado por probe/convenção via
#   SKIPPER_MUSE_SKILLS_DIR / SKIPPER_DSH_SKILLS_DIR; senão imprime o que faltou.
#
# Idempotente; nunca sobrescreve arquivo ou symlink alheio (avisa e pula).
# --uninstall remove somente symlinks que apontam para este repositório.
# HOME alternativo é respeitado; --dry-run não escreve nada.
set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$SCRIPT_DIR"
SKILL_SRC="$REPO_ROOT/skill"
HOME_DIR="${HOME:?HOME não definido}"
XDG_DIR="${XDG_CONFIG_HOME:-$HOME_DIR/.config}"
INSTALL_SH="$REPO_ROOT/install.sh"

DRY_RUN=0
UNINSTALL=0

CREATED=0
UPDATED=0
EXISTING=0
SKIPPED=0
REMOVED=0

usage() {
  sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'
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

if [ ! -d "$SKILL_SRC" ]; then
  echo "✗ skill não encontrada em $SKILL_SRC" >&2
  exit 1
fi

# Caminho absoluto normalizado de um symlink existente.
readlink_abs() {
  python3 - "$1" <<'PY' 2>/dev/null
import os
import sys

path = sys.argv[1]
try:
    target = os.readlink(path)
except OSError:
    raise SystemExit(1)
if not os.path.isabs(target):
    target = os.path.join(os.path.dirname(os.path.abspath(path)), target)
print(os.path.normpath(target))
PY
}

realpath_of() {
  python3 - "$1" <<'PY' 2>/dev/null
import os
import sys

print(os.path.realpath(sys.argv[1]))
PY
}

# O symlink aponta para dentro deste repositório?
target_is_ours() {
  local link="$1" abs real repo_real
  abs="$(readlink_abs "$link")" || return 1
  case "$abs" in
    "$REPO_ROOT"|"$REPO_ROOT"/*) return 0 ;;
  esac
  real="$(realpath_of "$link")" || return 1
  repo_real="$(realpath_of "$REPO_ROOT")"
  case "$real" in
    "$REPO_ROOT"|"$REPO_ROOT"/*) return 0 ;;
    "$repo_real"|"$repo_real"/*) return 0 ;;
  esac
  return 1
}

install_link() { # <destino> <alvo absoluto>
  local dest="$1" target="$2" current
  if [ -L "$dest" ]; then
    current="$(readlink "$dest" 2>/dev/null || true)"
    if [ "$current" = "$target" ]; then
      echo "✓ existe: $dest -> $target"
      EXISTING=$((EXISTING + 1))
      return 0
    fi
    if target_is_ours "$dest"; then
      if [ "$DRY_RUN" = 1 ]; then
        echo "[dry-run] atualizaria symlink: $dest -> $target (atual: $current)"
      else
        ln -sfn "$target" "$dest"
        echo "✓ atualizado: $dest -> $target"
      fi
      UPDATED=$((UPDATED + 1))
      return 0
    fi
    echo "⚠ pulado (symlink alheio): $dest -> $current"
    SKIPPED=$((SKIPPED + 1))
    return 0
  fi
  if [ -e "$dest" ]; then
    echo "⚠ pulado (arquivo/diretório alheio): $dest"
    SKIPPED=$((SKIPPED + 1))
    return 0
  fi
  if [ "$DRY_RUN" = 1 ]; then
    echo "[dry-run] criaria symlink: $dest -> $target"
  else
    mkdir -p "$(dirname "$dest")" || {
      echo "✗ falha ao criar diretório de $dest" >&2
      exit 1
    }
    ln -s "$target" "$dest"
    echo "✓ criado: $dest -> $target"
  fi
  CREATED=$((CREATED + 1))
  return 0
}

uninstall_link() { # <destino>
  local dest="$1" current
  if [ -L "$dest" ]; then
    if target_is_ours "$dest"; then
      current="$(readlink "$dest" 2>/dev/null || true)"
      if [ "$DRY_RUN" = 1 ]; then
        echo "[dry-run] removeria symlink: $dest -> $current"
      else
        rm -f "$dest"
        echo "✓ removido: $dest -> $current"
      fi
      REMOVED=$((REMOVED + 1))
      return 0
    fi
    echo "⚠ pulado (symlink aponta para fora deste repo): $dest -> $(readlink "$dest" 2>/dev/null || true)"
    SKIPPED=$((SKIPPED + 1))
    return 0
  fi
  if [ -e "$dest" ]; then
    echo "⚠ pulado (não é symlink): $dest"
    SKIPPED=$((SKIPPED + 1))
    return 0
  fi
  return 0
}

install_agents() { # <dir origem> <dir destino>
  local src_dir="$1" dest_dir="$2" src name dest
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

uninstall_agents_dir() { # <dir destino>
  local dir="$1" link
  [ -d "$dir" ] || return 0
  for link in "$dir"/skipper-*.md; do
    [ -L "$link" ] || continue
    uninstall_link "$link"
  done
}

install_optional_skill() { # <rótulo> <variável de diretório> <valor>
  local label="$1" label_var="$2" dir="$3"
  if [ -z "$dir" ]; then
    echo "⚠ $label: diretório de skills não confirmado por probe; pulado (defina $label_var=/caminho/absoluto para confirmar)"
    SKIPPED=$((SKIPPED + 1))
    return 0
  fi
  install_link "$dir/skipper" "$SKILL_SRC"
}

uninstall_optional_skill() { # <rótulo> <variável> <valor>
  local label="$1" label_var="$2" dir="$3"
  if [ -z "$dir" ]; then
    echo "· $label: diretório de skills não confirmado; nada a remover"
    return 0
  fi
  uninstall_link "$dir/skipper"
}

muse_dir="${SKIPPER_MUSE_SKILLS_DIR:-${MUSE_SKILLS_DIR:-}}"
dsh_dir="${SKIPPER_DSH_SKILLS_DIR:-${DSH_SKILLS_DIR:-}}"

if [ "$UNINSTALL" = 1 ]; then
  echo "Desinstalando symlinks do Skipper que apontam para $REPO_ROOT"
  uninstall_link "$HOME_DIR/.agents/skills/skipper"
  uninstall_link "$HOME_DIR/.claude/skills/skipper"
  uninstall_link "$HOME_DIR/.codex/skills/skipper"
  uninstall_link "$XDG_DIR/opencode/skills/skipper"
  uninstall_agents_dir "$HOME_DIR/.claude/agents"
  uninstall_agents_dir "$XDG_DIR/opencode/agents"
  uninstall_optional_skill "Muse" "SKIPPER_MUSE_SKILLS_DIR" "$muse_dir"
  uninstall_optional_skill "DSH" "SKIPPER_DSH_SKILLS_DIR" "$dsh_dir"
  echo "resumo: removidos=$REMOVED pulados=$SKIPPED"
  exit 0
fi

echo "Instalando Skipper de $REPO_ROOT"
install_link "$HOME_DIR/.agents/skills/skipper" "$SKILL_SRC"
install_link "$HOME_DIR/.claude/skills/skipper" "$SKILL_SRC"
install_link "$HOME_DIR/.codex/skills/skipper" "$SKILL_SRC"
install_link "$XDG_DIR/opencode/skills/skipper" "$SKILL_SRC"
install_agents "$REPO_ROOT/agents/claude" "$HOME_DIR/.claude/agents"
install_agents "$REPO_ROOT/agents/opencode" "$XDG_DIR/opencode/agents"
install_optional_skill "Muse" "SKIPPER_MUSE_SKILLS_DIR" "$muse_dir"
install_optional_skill "DSH" "SKIPPER_DSH_SKILLS_DIR" "$dsh_dir"
if [ "$DRY_RUN" = 1 ]; then
  echo "resumo (dry-run): criaria=$CREATED atualizaria=$UPDATED existentes=$EXISTING pulados=$SKIPPED"
else
  echo "resumo: criados=$CREATED atualizados=$UPDATED existentes=$EXISTING pulados=$SKIPPED"
fi
exit 0
