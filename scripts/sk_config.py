#!/usr/bin/env python3
"""Adaptador `.skipper.toml` do Skipper: localiza, lê e aplica os defaults da S1a.

Uso:
  sk_config.py [--repo <checkout>] [--config <arquivo>]

Sem `--repo`, procura `.skipper.toml` subindo a partir do diretório atual. Com `--repo`, a busca
parte do checkout canônico informado. Com `--config`, lê explicitamente o arquivo informado (útil
para adaptadores fora do repositório). Imprime o adaptador normalizado em JSON e sai 2 com erro
claro quando o arquivo não existe.

Chaves desta fase:
  [project] id, name, main_branch="main"
  [paths]   state_root, worktree_root, legacy_state_roots=[]
  [branches] story, bug, task, spike, docs (padrões de branch; placeholders {id}, {num}, {slug}, {harness})
  [docs]    agent_rules, spec, spec_read_protocol, canonical=[], quality_reuse_rule,
            stories, bugs, architecture="", development="", quality="", run_context=""
  [guardrails] source, reviewer_checks=[]
  [commit]  lang="pt-BR", trailer_template="" (precisa conter {model} quando preenchido;
            não embuta um modelo concreto no template)
  [prompt.caps] briefing_lines=40, implementer_kb=8, reviewer_kb=6, arbiter_kb=6
  [notify]  project_label (opcional; padrão project.name), telegram_thread_id (opcional,
            inteiro positivo), events (lista opcional; padrão todos os eventos)
  [harness.<nome>] reviewer_may_run_tests (claude=true, demais=false),
            agent_prefix (só OpenCode; padrão "skipper", "ac" na convivência legada)
  [agents.<harness>.<normal|complexo>.<papel>] override da tabela global (§6.2) com
            model/effort/runner (runner vazio = nativo); chave desconhecida é erro
  [verify]  bootstrap=[], build="", focused="", full="", map={glob = [alvos]},
            focused_join=" ", unmapped="full"|"none_warn", full_when=[],
            docs_globs=["docs/**", "*.md"], code_extensions=[...],
            code_basenames=["Makefile", "Dockerfile", "Rakefile", "Gemfile", "Justfile"],
            docs_checks=[], long_cmd_timeout_s=600,
            bootstrap_timeout_s=900, qa_build_timeout_s=3600
            (chave desconhecida em [verify] é erro; focused com {tests} sem map avisa)
  [hygiene] ignore_generated=[]
  [gate]    pr_checks=[]
  [locks]   merge="skipper-merge.lock", merge_legacy=[], resources={}
  [sandbox] extra_ro=[], extra_rw=[], env=[]
  [queue]   parser="", ref="origin/<main_branch>" (default origin/main), options={}, on_done="",
            on_done_sections={tipo = ["Seção", ...]}, on_done_edit={command = "..."}
  [delivery] by_platform={}, merge="gh"|"label", merge_label="verde",
             ci="watch"|"reconcile", ci_timeout_min=60, auto_merge=true,
             review_budget=2, review_extra_with_author=true,
             review_mode="convergence"|"budget"|"shadow",
             review_hard_cap=5, review_total_cap=8,
             post_merge={allowed_paths=[], gate="review_required"}
  [delivery.android] each_sha=[], candidate=[], candidate_timeout_s=10800,
                     integration=[], device="", device_lock_script="", build="",
                     brief_max_tokens=25000, gradlew_path="android/gradlew",
                     gradle_stop_timeout_s=120,
                     integration_branch_prefix="codex/integration",
                     integration_worktree_pattern="{unit}-integration-{sha12}",
                     qa_checklist=[{item, how}...]
O default de `state_root` é `~/Library/Developer/skipper/runs/<project.id>`. Seções ausentes
ganham defaults neutros (recurso desligado); os comandos de produto vêm do adaptador.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import tomllib
import unicodedata
from pathlib import Path

import sk_profiles

CONFIG_FILENAME = ".skipper.toml"
DEFAULT_STATE_ROOT_PARTS = ("Library", "Developer", "skipper", "runs")
DEFAULT_WORKTREE_ROOT = "{repo_parent}/{repo}-worktrees/{run_id}"
DEFAULT_LEGACY_STATE_ROOTS: list[str] = []
DEFAULT_VERIFY_LONG_CMD_TIMEOUT_S = 600
DEFAULT_VERIFY_BOOTSTRAP_TIMEOUT_S = 900
DEFAULT_VERIFY_QA_BUILD_TIMEOUT_S = 3600
DEFAULT_VERIFY_DOCS_GLOBS = ["docs/**", "*.md"]
DEFAULT_VERIFY_CODE_EXTENSIONS = [
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
    ".swift", ".kt", ".kts", ".java",
    ".sh", ".bash", ".zsh", ".rb", ".go", ".rs",
    ".c", ".h", ".cpp", ".hpp", ".cs", ".php", ".pl", ".lua", ".sql",
    ".mk",
]
DEFAULT_VERIFY_CODE_BASENAMES = [
    "Makefile", "Dockerfile", "Rakefile", "Gemfile", "Justfile",
]
DEFAULT_VERIFY_FOCUSED_JOIN = " "
DEFAULT_VERIFY_UNMAPPED = "full"
VERIFY_UNMAPPED_CHOICES = ("full", "none_warn")
VERIFY_KEYS = {
    "bootstrap",
    "build",
    "focused",
    "full",
    "map",
    "focused_join",
    "unmapped",
    "full_when",
    "docs_globs",
    "code_extensions",
    "code_basenames",
    "docs_checks",
    "long_cmd_timeout_s",
    "bootstrap_timeout_s",
    "qa_build_timeout_s",
}
DEFAULT_LOCKS_MERGE = "skipper-merge.lock"
DEFAULT_ANDROID_CANDIDATE_TIMEOUT_S = 10800
DEFAULT_ANDROID_BRIEF_MAX_TOKENS = 25000
DEFAULT_ANDROID_GRADLEW_PATH = "android/gradlew"
DEFAULT_ANDROID_GRADLE_STOP_TIMEOUT_S = 120
DEFAULT_ANDROID_INTEGRATION_BRANCH_PREFIX = "codex/integration"
DEFAULT_ANDROID_INTEGRATION_WORKTREE_PATTERN = "{unit}-integration-{sha12}"
DEFAULT_ANDROID_QA_CHECKLIST = [
    {
        "item": "PR/worktree da branch Android",
        "how": "conferir o PR e testar o build/APK gerado da worktree, sem simulador",
    },
    {"item": "Gate Android na worktree", "how": "{gate}"},
    {"item": "Device/emulador somente se a US exigir", "how": "{device}"},
]
DELIVERY_PROFILES = ("standard", "android_candidate")
DEFAULT_DELIVERY_MERGE = "gh"
DEFAULT_DELIVERY_MERGE_LABEL = "verde"
DEFAULT_DELIVERY_CI = "watch"
DEFAULT_DELIVERY_CI_TIMEOUT_MIN = 60
DEFAULT_DELIVERY_REVIEW_BUDGET = 2
DEFAULT_DELIVERY_REVIEW_EXTRA_WITH_AUTHOR = True
DEFAULT_DELIVERY_REVIEW_MODE = "convergence"
DEFAULT_DELIVERY_REVIEW_HARD_CAP = 5
DEFAULT_DELIVERY_REVIEW_TOTAL_CAP = 8
REVIEW_MODES = ("budget", "shadow", "convergence")
DEFAULT_DELIVERY_POST_MERGE = {"allowed_paths": [], "gate": "review_required"}
ON_DONE_STRATEGIES = (
    "markdown_before_pr",
    "frontmatter_before_pr",
    "post_merge_docs_branch",
)
ON_DONE_UNIT_KINDS = ("story", "task", "bug", "spike", "epic")
ON_DONE_EDIT_KEYS = {"command"}
DEFAULT_DOCS = {
    "agent_rules": "",
    "spec": "",
    "spec_read_protocol": "",
    "canonical": [],
    "quality_reuse_rule": "",
    "stories": "",
    "bugs": "",
    "architecture": "",
    "development": "",
    "quality": "",
    "run_context": "",
}
DEFAULT_GUARDRAILS = {"source": "", "reviewer_checks": []}
DEFAULT_COMMIT = {"lang": "pt-BR", "trailer_template": ""}
DEFAULT_PROMPT_CAPS = {
    "briefing_lines": 40,
    "implementer_kb": 8,
    "reviewer_kb": 6,
    "arbiter_kb": 6,
}
DEFAULT_BRANCHES = {"story": "", "bug": "", "task": "", "spike": "", "docs": ""}
NOTIFY_EVENTS = (
    "needs_user",
    "error",
    "unit_done",
    "user_story_done",
    "run_done",
)
DEFAULT_NOTIFY = {
    "project_label": "",
    "telegram_thread_id": None,
    "events": list(NOTIFY_EVENTS),
}
DEFAULT_HARNESSES = {
    "claude": {"reviewer_may_run_tests": True},
    "codex": {"reviewer_may_run_tests": False},
    "opencode": {"reviewer_may_run_tests": False, "agent_prefix": "skipper"},
    "muse": {"reviewer_may_run_tests": False},
    "dsh": {"reviewer_may_run_tests": False},
    "antigravity": {"reviewer_may_run_tests": False},
}
HARNESS_KEYS = {"reviewer_may_run_tests", "agent_prefix"}
AGENT_PREFIXES = ("skipper", "ac")

_DEFAULT_SECTIONS = {
    "branches": dict(DEFAULT_BRANCHES),
    "docs": copy.deepcopy(DEFAULT_DOCS),
    "guardrails": copy.deepcopy(DEFAULT_GUARDRAILS),
    "commit": dict(DEFAULT_COMMIT),
    "prompt": {"caps": dict(DEFAULT_PROMPT_CAPS)},
    "notify": copy.deepcopy(DEFAULT_NOTIFY),
    "harness": copy.deepcopy(DEFAULT_HARNESSES),
    "agents": {},
    "verify": {
        "bootstrap": [],
        "build": "",
        "focused": "",
        "full": "",
        "map": {},
        "focused_join": DEFAULT_VERIFY_FOCUSED_JOIN,
        "unmapped": DEFAULT_VERIFY_UNMAPPED,
        "full_when": [],
        "docs_globs": copy.deepcopy(DEFAULT_VERIFY_DOCS_GLOBS),
        "code_extensions": list(DEFAULT_VERIFY_CODE_EXTENSIONS),
        "code_basenames": list(DEFAULT_VERIFY_CODE_BASENAMES),
        "docs_checks": [],
        "long_cmd_timeout_s": DEFAULT_VERIFY_LONG_CMD_TIMEOUT_S,
        "bootstrap_timeout_s": DEFAULT_VERIFY_BOOTSTRAP_TIMEOUT_S,
        "qa_build_timeout_s": DEFAULT_VERIFY_QA_BUILD_TIMEOUT_S,
    },
    "hygiene": {"ignore_generated": []},
    "gate": {"pr_checks": []},
    "locks": {
        "merge": DEFAULT_LOCKS_MERGE,
        "merge_legacy": [],
        "resources": {},
    },
    "sandbox": {"extra_ro": [], "extra_rw": [], "env": []},
    "queue": {
        "parser": "",
        "ref": "origin/main",
        "options": {},
        "on_done": "",
        "on_done_sections": {},
        "on_done_edit": {},
    },
    "delivery": {
        "by_platform": {},
        "merge": DEFAULT_DELIVERY_MERGE,
        "merge_label": DEFAULT_DELIVERY_MERGE_LABEL,
        "ci": DEFAULT_DELIVERY_CI,
        "ci_timeout_min": DEFAULT_DELIVERY_CI_TIMEOUT_MIN,
        "auto_merge": True,
        "review_budget": DEFAULT_DELIVERY_REVIEW_BUDGET,
        "review_extra_with_author": DEFAULT_DELIVERY_REVIEW_EXTRA_WITH_AUTHOR,
        "review_mode": DEFAULT_DELIVERY_REVIEW_MODE,
        "review_hard_cap": DEFAULT_DELIVERY_REVIEW_HARD_CAP,
        "review_total_cap": DEFAULT_DELIVERY_REVIEW_TOTAL_CAP,
        "post_merge": copy.deepcopy(DEFAULT_DELIVERY_POST_MERGE),
        "android": {
            "each_sha": [],
            "candidate": [],
            "candidate_timeout_s": DEFAULT_ANDROID_CANDIDATE_TIMEOUT_S,
            "integration": [],
            "device": "",
            "device_lock_script": "",
            "build": "",
            "brief_max_tokens": DEFAULT_ANDROID_BRIEF_MAX_TOKENS,
            "gradlew_path": DEFAULT_ANDROID_GRADLEW_PATH,
            "gradle_stop_timeout_s": DEFAULT_ANDROID_GRADLE_STOP_TIMEOUT_S,
            "integration_branch_prefix": DEFAULT_ANDROID_INTEGRATION_BRANCH_PREFIX,
            "integration_worktree_pattern": DEFAULT_ANDROID_INTEGRATION_WORKTREE_PATTERN,
            "qa_checklist": copy.deepcopy(DEFAULT_ANDROID_QA_CHECKLIST),
        }
    },
}


def has_explicit_review_mode(canonical_dir) -> bool:
    """True quando `.skipper.toml` declara `delivery.review_mode` explicitamente."""
    if not canonical_dir:
        return False
    cfg_path = Path(canonical_dir).expanduser() / ".skipper.toml"
    if not cfg_path.is_file():
        return False
    try:
        raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return False
    delivery = raw.get("delivery") if isinstance(raw, dict) else None
    return isinstance(delivery, dict) and delivery.get("review_mode") is not None


def default_sections() -> dict:
    """Seções operacionais com defaults neutros (sem adaptador ou para testes isolados)."""
    return copy.deepcopy(_DEFAULT_SECTIONS)


class ConfigError(Exception):
    """Adaptador ausente, ilegível ou inválido."""


def _example_config() -> str:
    return (
        f"{CONFIG_FILENAME} na raiz do checkout canônico com, por exemplo:\n"
        "[project]\n"
        'id = "meu-projeto"\n'
        'name = "Meu Projeto"\n'
        "\n"
        "[paths]\n"
        '# state_root = "~/Library/Developer/skipper/runs/meu-projeto"\n'
    )


def _expand_path(raw, home: Path | None = None, base_dir: Path | None = None) -> str:
    text = os.path.expandvars(str(raw))
    base_home = Path(home).expanduser() if home is not None else Path.home()
    if text == "~":
        return str(base_home)
    if text.startswith("~/"):
        return str(base_home / text[2:])
    path = Path(text).expanduser()
    if not path.is_absolute() and base_dir is not None:
        path = (Path(base_dir) / path).resolve()
    return str(path)


def main_branch(config=None) -> str:
    """Branch base configurada em `project.main_branch` (default `main`)."""
    project = (config or {}).get("project") if isinstance(config, dict) else None
    value = project.get("main_branch") if isinstance(project, dict) else None
    text = str(value or "").strip()
    return text or "main"


def is_main_branch(branch, config=None) -> bool:
    """Branch de base reservada: `main`, `master` ou o `project.main_branch` configurado."""
    name = str(branch or "").strip()
    return name in {"main", "master", main_branch(config)}


def worktrees_base(config, canonical, run_id: str) -> Path:
    """`paths.worktree_root` expandido (relativo ao canônico ou absoluto) com os padrões.

    Placeholders: `{repo_parent}`, `{repo}` e `{run_id}`. Sem config ou com o valor padrão,
    devolve a fórmula `{repo_parent}/{repo}-worktrees/{run_id}`.
    """
    raw = DEFAULT_WORKTREE_ROOT
    paths = (config or {}).get("paths") if isinstance(config, dict) else None
    if isinstance(paths, dict) and paths.get("worktree_root") not in (None, ""):
        if not isinstance(paths.get("worktree_root"), str):
            raise ConfigError("paths.worktree_root deve ser texto")
        raw = paths["worktree_root"].strip() or DEFAULT_WORKTREE_ROOT
    canonical_path = Path(canonical).expanduser().resolve()
    mapping = {
        "repo_parent": str(canonical_path.parent),
        "repo": canonical_path.name,
        "run_id": run_id,
    }
    try:
        rendered = raw.format(**mapping)
    except (KeyError, IndexError, ValueError) as exc:
        raise ConfigError(
            f"paths.worktree_root tem placeholder inválido ({exc}); use {{repo_parent}}, "
            f"{{repo}} e {{run_id}}"
        ) from exc
    if not rendered.strip():
        raise ConfigError("paths.worktree_root não pode ser vazio")
    expanded = _expand_path(rendered, base_dir=canonical_path)
    return Path(expanded)


def find_config(repo=None, config=None) -> Path:
    """Localiza `.skipper.toml` na raiz do checkout informado (ou sobe a partir do cwd).

    Com `config`, usa explicitamente o arquivo informado (útil para adaptadores fora do repo).
    """
    if config is not None:
        candidate = Path(config).expanduser().resolve()
        if not candidate.is_file():
            raise ConfigError(f"adaptador não encontrado: {candidate}")
        return candidate
    start = Path(repo if repo is not None else os.getcwd()).expanduser().resolve()
    if start.is_file():
        start = start.parent
    for directory in (start, *start.parents):
        candidate = directory / CONFIG_FILENAME
        if candidate.is_file():
            return candidate
    raise ConfigError(
        f"{CONFIG_FILENAME} não encontrado a partir de {start}. Crie {_example_config()}"
    )


def _string(value, dotted: str, path: Path, *, required: bool = True) -> str:
    if value is None:
        if required:
            raise ConfigError(f"chave obrigatória ausente: {dotted} em {path}")
        return ""
    if not isinstance(value, str):
        raise ConfigError(f"{dotted} deve ser texto em {path}")
    if required and not value.strip():
        raise ConfigError(f"{dotted} não pode ser vazio em {path}")
    return value.strip()


def _clean_name(value, dotted: str, path: Path) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConfigError(f"{dotted} deve ser texto em {path}")
    return " ".join(unicodedata.normalize("NFC", value).split())


def _validate_project_id(project_id: str, path: Path) -> str:
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", project_id)
        or ".." in project_id
    ):
        raise ConfigError(
            f"project.id deve ser um slug sem / nem .. em {path}: {project_id!r}"
        )
    return project_id


def _table(raw, name: str, path: Path) -> dict:
    value = raw.get(name, {})
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] deve ser uma tabela em {path}")
    return value


def _string_list(value, dotted: str, path: Path) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{dotted} deve ser uma lista de textos em {path}")
    cleaned = []
    for item in value:
        text = item.strip()
        if not text:
            raise ConfigError(f"{dotted} não pode conter texto vazio em {path}")
        cleaned.append(text)
    return cleaned


def _optional_string(value, dotted: str, path: Path) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConfigError(f"{dotted} deve ser texto em {path}")
    return value.strip()


def _positive_int(value, dotted: str, path: Path, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{dotted} deve ser inteiro positivo em {path}")
    return value


def _simple_lock_name(value, dotted: str, path: Path) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{dotted} deve ser texto em {path}")
    text = value.strip()
    if not text:
        raise ConfigError(f"{dotted} não pode ser vazio em {path}")
    if (
        text in (".", "..")
        or ".." in text
        or "/" in text
        or "\\" in text
        or Path(text).is_absolute()
    ):
        raise ConfigError(
            f"{dotted} deve ser nome simples de trava, sem caminho, .. ou separador em {path}: {text!r}"
        )
    return text


def _string_map(value, dotted: str, path: Path) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{dotted} deve ser uma tabela em {path}")
    result = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigError(f"{dotted} tem chave inválida em {path}")
        _simple_lock_name(key, f"{dotted} (chave)", path)
        if not isinstance(item, str):
            raise ConfigError(f"{dotted}.{key} deve ser texto em {path}")
        result[key] = _simple_lock_name(item, f"{dotted}.{key}", path)
    return result


def _verify_target_map(value, dotted: str, path: Path) -> dict[str, list[str]]:
    """Tabela glob → lista de alvos de teste, preservando a ordem declarada no TOML."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"verify.map deve ser uma tabela glob → lista de textos em {path}")
    result = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip():
            raise ConfigError(f"verify.map tem glob inválido em {path}")
        glob = key.strip()
        if glob in result:
            raise ConfigError(f"verify.map tem glob repetido: {glob!r} em {path}")
        if not isinstance(item, list) or not all(isinstance(part, str) for part in item):
            raise ConfigError(
                f"verify.map.{glob} deve ser uma lista de textos em {path}"
            )
        if not item:
            raise ConfigError(f"verify.map.{glob} não pode ser uma lista vazia em {path}")
        targets = []
        for part in item:
            text = part.strip()
            if not text:
                raise ConfigError(
                    f"verify.map.{glob} não pode conter texto vazio em {path}"
                )
            targets.append(text)
        result[glob] = targets
    return result


def _verify_code_extensions(value, dotted: str, path: Path) -> list[str]:
    if value is None:
        return list(DEFAULT_VERIFY_CODE_EXTENSIONS)
    items = _string_list(value, dotted, path)
    if not items:
        raise ConfigError(f"{dotted} não pode ser vazia em {path}")
    cleaned = []
    for item in items:
        ext = item.lower()
        if not re.fullmatch(r"\.[a-z0-9][a-z0-9_+-]*", ext):
            raise ConfigError(
                f"{dotted} deve conter extensões com ponto inicial e sem caminho "
                f"em {path}: {item!r}"
            )
        cleaned.append(ext)
    return cleaned


def _verify_code_basenames(value, dotted: str, path: Path) -> list[str]:
    if value is None:
        return list(DEFAULT_VERIFY_CODE_BASENAMES)
    items = _string_list(value, dotted, path)
    if not items:
        raise ConfigError(f"{dotted} não pode ser vazia em {path}")
    cleaned = []
    for item in items:
        name = unicodedata.normalize("NFC", item)
        if (
            name in (".", "..")
            or "/" in name
            or "\\" in name
            or not name.strip()
        ):
            raise ConfigError(
                f"{dotted} deve conter nomes simples de arquivo, sem caminho "
                f"em {path}: {item!r}"
            )
        cleaned.append(name)
    return cleaned


def _verify_focused_join(value, path: Path) -> str:
    if value is None:
        return DEFAULT_VERIFY_FOCUSED_JOIN
    if not isinstance(value, str):
        raise ConfigError(f"verify.focused_join deve ser texto em {path}")
    if value == "":
        raise ConfigError(f"verify.focused_join não pode ser vazio em {path}")
    return value


def _bool(value, dotted: str, path: Path, default: bool) -> bool:
    if value is None:
        return default
    if type(value) is not bool:
        raise ConfigError(f"{dotted} deve ser booleano em {path}")
    return value


def _relative_path(value, dotted: str, path: Path, default: str) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ConfigError(f"{dotted} deve ser texto em {path}")
    text = value.strip()
    if not text:
        raise ConfigError(f"{dotted} não pode ser vazio em {path}")
    rel = Path(text)
    if rel.is_absolute() or ".." in rel.parts:
        raise ConfigError(f"{dotted} deve ser caminho relativo sem .. em {path}: {text!r}")
    return text


def _delivery_choice(value, dotted: str, path: Path, allowed, default: str) -> str:
    if value is None:
        text = default
    elif not isinstance(value, str):
        raise ConfigError(f"{dotted} deve ser texto em {path}")
    else:
        text = value.strip()
    if text not in allowed:
        raise ConfigError(
            f"{dotted} deve ser um de {', '.join(allowed)} em {path}: {text!r}"
        )
    return text


def _profile_map(value, dotted: str, path: Path) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{dotted} deve ser uma tabela em {path}")
    result = {}
    for key, item in value.items():
        if not isinstance(key, str):
            raise ConfigError(f"{dotted} tem chave inválida em {path}")
        if not isinstance(item, str):
            raise ConfigError(f"{dotted}.{key} deve ser texto em {path}")
        name = item.strip()
        if name not in DELIVERY_PROFILES:
            raise ConfigError(
                f"{dotted}.{key}: perfil de entrega desconhecido {name!r} em {path} "
                f"(esperado: {', '.join(DELIVERY_PROFILES)})"
            )
        result[key] = name
    return result


def _qa_checklist(value, dotted: str, path: Path) -> list[dict]:
    if value is None:
        return copy.deepcopy(DEFAULT_ANDROID_QA_CHECKLIST)
    if not isinstance(value, list):
        raise ConfigError(f"{dotted} deve ser uma lista em {path}")
    if not value:
        raise ConfigError(f"{dotted} não pode ser vazia em {path}")
    result = []
    for index, item in enumerate(value):
        where = f"{dotted}[{index}]"
        if not isinstance(item, dict):
            raise ConfigError(f"{where} deve ser uma tabela em {path}")
        unknown = sorted(set(item) - {"item", "how"})
        if unknown:
            keys = ", ".join(f"{where}.{key}" for key in unknown)
            raise ConfigError(f"chave(s) desconhecida(s): {keys} em {path}")
        label = item.get("item")
        how = item.get("how", "")
        if not isinstance(label, str) or not label.strip():
            raise ConfigError(f"{where}.item deve ser texto não vazio em {path}")
        if not isinstance(how, str):
            raise ConfigError(f"{where}.how deve ser texto em {path}")
        result.append({"item": label.strip(), "how": how.strip()})
    return result


def _reject_unknown(table: dict, allowed, section: str, path: Path) -> None:
    unknown = sorted(key for key in table if key not in allowed)
    if unknown:
        keys = ", ".join(f"{section}.{key}" for key in unknown)
        raise ConfigError(f"chave(s) desconhecida(s): {keys} em {path}")


def _notify_section(value, project_name: str, path: Path) -> dict:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ConfigError(f"[notify] deve ser uma tabela em {path}")
    _reject_unknown(
        value,
        {"project_label", "telegram_thread_id", "events"},
        "notify",
        path,
    )
    label_raw = value.get("project_label")
    if label_raw is None:
        label = project_name
    else:
        label = _clean_name(label_raw, "notify.project_label", path)
        if not label:
            label = project_name
    thread = value.get("telegram_thread_id")
    if thread is not None and (
        isinstance(thread, bool) or not isinstance(thread, int) or thread <= 0
    ):
        raise ConfigError(
            f"notify.telegram_thread_id deve ser inteiro positivo em {path}"
        )
    events_raw = value.get("events")
    if events_raw is None:
        events = list(NOTIFY_EVENTS)
    else:
        events = _string_list(events_raw, "notify.events", path)
        unknown = [event for event in events if event not in NOTIFY_EVENTS]
        if unknown:
            raise ConfigError(
                "notify.events contém evento(s) desconhecido(s): "
                + ", ".join(unknown)
                + f" em {path} (esperado: {', '.join(NOTIFY_EVENTS)})"
            )
    return {
        "project_label": label,
        "telegram_thread_id": thread,
        "events": events,
    }


def _normalize_sections(raw: dict, path: Path, project_name: str = "", main_branch_name: str = "main") -> dict:
    branches_raw = _table(raw, "branches", path)
    _reject_unknown(branches_raw, set(DEFAULT_BRANCHES), "branches", path)
    branches = {
        key: _optional_string(branches_raw.get(key), f"branches.{key}", path)
        for key in DEFAULT_BRANCHES
    }

    docs_raw = _table(raw, "docs", path)
    _reject_unknown(docs_raw, set(DEFAULT_DOCS), "docs", path)
    docs = {
        "agent_rules": _optional_string(
            docs_raw.get("agent_rules"), "docs.agent_rules", path
        ),
        "spec": _optional_string(docs_raw.get("spec"), "docs.spec", path),
        "spec_read_protocol": _optional_string(
            docs_raw.get("spec_read_protocol"), "docs.spec_read_protocol", path
        ),
        "canonical": _string_list(docs_raw.get("canonical"), "docs.canonical", path),
        "quality_reuse_rule": _optional_string(
            docs_raw.get("quality_reuse_rule"), "docs.quality_reuse_rule", path
        ),
        "stories": _optional_string(docs_raw.get("stories"), "docs.stories", path),
        "bugs": _optional_string(docs_raw.get("bugs"), "docs.bugs", path),
        "architecture": _optional_string(
            docs_raw.get("architecture"), "docs.architecture", path
        ),
        "development": _optional_string(
            docs_raw.get("development"), "docs.development", path
        ),
        "quality": _optional_string(
            docs_raw.get("quality"), "docs.quality", path
        ),
        "run_context": _optional_string(
            docs_raw.get("run_context"), "docs.run_context", path
        ),
    }

    guardrails_raw = _table(raw, "guardrails", path)
    _reject_unknown(guardrails_raw, set(DEFAULT_GUARDRAILS), "guardrails", path)
    guardrails = {
        "source": _optional_string(
            guardrails_raw.get("source"), "guardrails.source", path
        ),
        "reviewer_checks": _string_list(
            guardrails_raw.get("reviewer_checks"),
            "guardrails.reviewer_checks",
            path,
        ),
    }

    commit_raw = _table(raw, "commit", path)
    _reject_unknown(commit_raw, set(DEFAULT_COMMIT), "commit", path)
    lang_raw = commit_raw.get("lang", DEFAULT_COMMIT["lang"])
    commit_lang = _string(lang_raw, "commit.lang", path)
    trailer_raw = _optional_string(
        commit_raw.get("trailer_template"), "commit.trailer_template", path
    )
    if trailer_raw and "{model}" not in trailer_raw:
        raise ConfigError(
            f"commit.trailer_template deve conter {{model}} em {path}"
        )
    commit = {"lang": commit_lang, "trailer_template": trailer_raw}

    prompt_raw = _table(raw, "prompt", path)
    _reject_unknown(prompt_raw, {"caps"}, "prompt", path)
    caps_raw = prompt_raw.get("caps", {})
    if caps_raw is None:
        caps_raw = {}
    if not isinstance(caps_raw, dict):
        raise ConfigError(f"[prompt.caps] deve ser uma tabela em {path}")
    _reject_unknown(caps_raw, set(DEFAULT_PROMPT_CAPS), "prompt.caps", path)
    caps = {
        key: _positive_int(
            caps_raw.get(key), f"prompt.caps.{key}", path, default
        )
        for key, default in DEFAULT_PROMPT_CAPS.items()
    }
    prompt = dict(prompt_raw)
    prompt["caps"] = caps

    harness_raw = _table(raw, "harness", path)
    harness = copy.deepcopy(DEFAULT_HARNESSES)
    for name, table in harness_raw.items():
        if not isinstance(name, str) or not name.strip():
            raise ConfigError(f"[harness] tem nome de harness inválido em {path}")
        if not isinstance(table, dict):
            raise ConfigError(f"[harness.{name}] deve ser uma tabela em {path}")
        _reject_unknown(table, HARNESS_KEYS, f"harness.{name}", path)
        entry = harness.setdefault(
            name, {"reviewer_may_run_tests": name == "claude"}
        )
        if "reviewer_may_run_tests" in table:
            flag = table["reviewer_may_run_tests"]
            if type(flag) is not bool:
                raise ConfigError(
                    f"harness.{name}.reviewer_may_run_tests deve ser booleano em {path}"
                )
            entry["reviewer_may_run_tests"] = flag
        if "agent_prefix" in table:
            prefix = table["agent_prefix"]
            if not isinstance(prefix, str) or prefix.strip() not in AGENT_PREFIXES:
                raise ConfigError(
                    f"harness.{name}.agent_prefix deve ser um de "
                    f"{', '.join(AGENT_PREFIXES)} em {path}: {prefix!r}"
                )
            entry["agent_prefix"] = prefix.strip()

    agents_raw = _table(raw, "agents", path)
    try:
        agents = sk_profiles.validate_config_agents(agents_raw)
    except sk_profiles.ProfileError as exc:
        raise ConfigError(f"{exc} em {path}") from exc

    verify_raw = _table(raw, "verify", path)
    _reject_unknown(verify_raw, VERIFY_KEYS, "verify", path)
    verify = dict(verify_raw)
    verify.update(
        bootstrap=_string_list(verify_raw.get("bootstrap"), "verify.bootstrap", path),
        build=_optional_string(verify_raw.get("build"), "verify.build", path),
        focused=_optional_string(verify_raw.get("focused"), "verify.focused", path),
        full=_optional_string(verify_raw.get("full"), "verify.full", path),
        map=_verify_target_map(verify_raw.get("map"), "verify.map", path),
        focused_join=_verify_focused_join(verify_raw.get("focused_join"), path),
        unmapped=_delivery_choice(
            verify_raw.get("unmapped"),
            "verify.unmapped",
            path,
            VERIFY_UNMAPPED_CHOICES,
            DEFAULT_VERIFY_UNMAPPED,
        ),
        full_when=_string_list(
            verify_raw.get("full_when"), "verify.full_when", path
        ),
        docs_globs=_string_list(
            verify_raw.get("docs_globs"), "verify.docs_globs", path
        ),
        code_extensions=_verify_code_extensions(
            verify_raw.get("code_extensions"), "verify.code_extensions", path
        ),
        code_basenames=_verify_code_basenames(
            verify_raw.get("code_basenames"), "verify.code_basenames", path
        ),
        docs_checks=_string_list(
            verify_raw.get("docs_checks"), "verify.docs_checks", path
        ),
        long_cmd_timeout_s=_positive_int(
            verify_raw.get("long_cmd_timeout_s"),
            "verify.long_cmd_timeout_s",
            path,
            DEFAULT_VERIFY_LONG_CMD_TIMEOUT_S,
        ),
        bootstrap_timeout_s=_positive_int(
            verify_raw.get("bootstrap_timeout_s"),
            "verify.bootstrap_timeout_s",
            path,
            DEFAULT_VERIFY_BOOTSTRAP_TIMEOUT_S,
        ),
        qa_build_timeout_s=_positive_int(
            verify_raw.get("qa_build_timeout_s"),
            "verify.qa_build_timeout_s",
            path,
            DEFAULT_VERIFY_QA_BUILD_TIMEOUT_S,
        ),
    )
    # docs_globs ausente no TOML herda o padrão; lista vazia declarada é respeitada (tudo code).
    if "docs_globs" not in verify_raw:
        verify["docs_globs"] = list(DEFAULT_VERIFY_DOCS_GLOBS)
    if "{tests}" in verify["focused"] and not verify["map"]:
        print(
            "sk_config: aviso: verify.focused usa {tests} e verify.map está vazio "
            f"em {path}; verify.map é recomendado para mapear os globs de código "
            "para alvos de teste",
            file=sys.stderr,
        )

    hygiene_raw = _table(raw, "hygiene", path)
    hygiene = dict(hygiene_raw)
    hygiene["ignore_generated"] = _string_list(
        hygiene_raw.get("ignore_generated"), "hygiene.ignore_generated", path
    )

    gate_raw = _table(raw, "gate", path)
    gate = dict(gate_raw)
    gate["pr_checks"] = _string_list(gate_raw.get("pr_checks"), "gate.pr_checks", path)

    locks_raw = _table(raw, "locks", path)
    locks = dict(locks_raw)
    merge = locks_raw.get("merge", DEFAULT_LOCKS_MERGE)
    if merge is None:
        raise ConfigError(f"locks.merge não pode ser vazio em {path}")
    locks["merge"] = _simple_lock_name(merge, "locks.merge", path)
    locks["merge_legacy"] = [
        _simple_lock_name(item, "locks.merge_legacy", path)
        for item in _string_list(
            locks_raw.get("merge_legacy"), "locks.merge_legacy", path
        )
    ]
    locks["resources"] = _string_map(
        locks_raw.get("resources"), "locks.resources", path
    )

    sandbox_raw = _table(raw, "sandbox", path)
    sandbox = dict(sandbox_raw)
    sandbox.update(
        extra_ro=_string_list(sandbox_raw.get("extra_ro"), "sandbox.extra_ro", path),
        extra_rw=_string_list(sandbox_raw.get("extra_rw"), "sandbox.extra_rw", path),
        env=_string_list(sandbox_raw.get("env"), "sandbox.env", path),
    )
    for name in sandbox["env"]:
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name):
            raise ConfigError(f"sandbox.env tem nome inválido: {name!r} em {path}")

    delivery_raw = _table(raw, "delivery", path)
    _reject_unknown(
        delivery_raw,
        {
            "by_platform",
            "merge",
            "merge_label",
            "ci",
            "ci_timeout_min",
            "auto_merge",
            "review_budget",
            "review_extra_with_author",
            "review_mode",
            "review_hard_cap",
            "review_total_cap",
            "post_merge",
            "android",
        },
        "delivery",
        path,
    )
    post_merge_raw = delivery_raw.get("post_merge", {})
    if post_merge_raw is None:
        post_merge_raw = {}
    if not isinstance(post_merge_raw, dict):
        raise ConfigError(f"[delivery.post_merge] deve ser uma tabela em {path}")
    _reject_unknown(
        post_merge_raw,
        {"allowed_paths", "gate"},
        "delivery.post_merge",
        path,
    )
    allowed_paths = _string_list(
        post_merge_raw.get("allowed_paths"),
        "delivery.post_merge.allowed_paths",
        path,
    )
    for item in allowed_paths:
        rel = Path(item)
        if rel.is_absolute() or ".." in rel.parts:
            raise ConfigError(
                f"delivery.post_merge.allowed_paths deve conter caminhos relativos sem .. "
                f"em {path}: {item!r}"
            )
    post_merge = {
        "allowed_paths": allowed_paths,
        "gate": _delivery_choice(
            post_merge_raw.get("gate"),
            "delivery.post_merge.gate",
            path,
            ("light_ok", "review_required"),
            DEFAULT_DELIVERY_POST_MERGE["gate"],
        ),
    }
    review_budget = _positive_int(
        delivery_raw.get("review_budget"),
        "delivery.review_budget",
        path,
        DEFAULT_DELIVERY_REVIEW_BUDGET,
    )
    review_extra_with_author = _bool(
        delivery_raw.get("review_extra_with_author"),
        "delivery.review_extra_with_author",
        path,
        DEFAULT_DELIVERY_REVIEW_EXTRA_WITH_AUTHOR,
    )
    by_platform = _profile_map(
        delivery_raw.get("by_platform"), "delivery.by_platform", path
    )
    android_probe = delivery_raw.get("android")
    has_android_table = isinstance(android_probe, dict) and any(
        bool(android_probe.get(key))
        for key in ("each_sha", "candidate", "integration", "device")
    )
    explicit_mode = (
        "review_mode" in delivery_raw and delivery_raw.get("review_mode") is not None
    )
    has_android_candidate = (
        any(str(value) == "android_candidate" for value in by_platform.values())
        or has_android_table
    )
    default_mode = (
        "budget" if (not explicit_mode and has_android_candidate) else DEFAULT_DELIVERY_REVIEW_MODE
    )
    if not explicit_mode and has_android_candidate:
        print(
            f"sk_config: aviso: delivery.review_mode omitido em {path} com "
            "android_candidate; usando 'budget' até a D18 "
            "(review inteligente ainda é só unidade regular)",
            file=sys.stderr,
        )
    review_mode = _delivery_choice(
        delivery_raw.get("review_mode"),
        "delivery.review_mode",
        path,
        REVIEW_MODES,
        default_mode,
    )
    review_hard_cap = _positive_int(
        delivery_raw.get("review_hard_cap"),
        "delivery.review_hard_cap",
        path,
        DEFAULT_DELIVERY_REVIEW_HARD_CAP,
    )
    review_total_cap = _positive_int(
        delivery_raw.get("review_total_cap"),
        "delivery.review_total_cap",
        path,
        DEFAULT_DELIVERY_REVIEW_TOTAL_CAP,
    )
    explicit_caps = (
        "review_hard_cap" in delivery_raw or "review_total_cap" in delivery_raw
    )
    if not explicit_mode and not explicit_caps:
        if review_hard_cap < review_budget:
            review_hard_cap = review_budget
        if review_total_cap < review_hard_cap:
            review_total_cap = review_hard_cap
    if review_mode != "budget" or explicit_caps:
        if review_hard_cap < review_budget:
            raise ConfigError(
                f"delivery.review_hard_cap ({review_hard_cap}) deve ser >= "
                f"delivery.review_budget ({review_budget}) em {path}"
            )
        if review_total_cap < review_hard_cap:
            raise ConfigError(
                f"delivery.review_total_cap ({review_total_cap}) deve ser >= "
                f"delivery.review_hard_cap ({review_hard_cap}) em {path}"
            )
    android_raw = delivery_raw.get("android", {})
    if android_raw is None:
        android_raw = {}
    if not isinstance(android_raw, dict):
        raise ConfigError(f"[delivery.android] deve ser uma tabela em {path}")
    merge = _delivery_choice(
        delivery_raw.get("merge"),
        "delivery.merge",
        path,
        ("gh", "label"),
        DEFAULT_DELIVERY_MERGE,
    )
    merge_label_raw = delivery_raw.get(
        "merge_label", DEFAULT_DELIVERY_MERGE_LABEL
    )
    if merge_label_raw is None:
        merge_label_raw = DEFAULT_DELIVERY_MERGE_LABEL
    if not isinstance(merge_label_raw, str):
        raise ConfigError(f"delivery.merge_label deve ser texto em {path}")
    merge_label = merge_label_raw.strip()
    if merge == "label" and not merge_label:
        raise ConfigError(f"delivery.merge_label não pode ser vazio com delivery.merge=label em {path}")
    ci = _delivery_choice(
        delivery_raw.get("ci"),
        "delivery.ci",
        path,
        ("watch", "reconcile"),
        DEFAULT_DELIVERY_CI,
    )
    ci_timeout_min = _positive_int(
        delivery_raw.get("ci_timeout_min"),
        "delivery.ci_timeout_min",
        path,
        DEFAULT_DELIVERY_CI_TIMEOUT_MIN,
    )
    integration_pattern = _string(
        android_raw.get("integration_worktree_pattern")
        if "integration_worktree_pattern" in android_raw
        else DEFAULT_ANDROID_INTEGRATION_WORKTREE_PATTERN,
        "delivery.android.integration_worktree_pattern",
        path,
    )
    if "{unit}" not in integration_pattern or "{sha12}" not in integration_pattern:
        raise ConfigError(
            "delivery.android.integration_worktree_pattern deve conter {unit} e {sha12} "
            f"em {path}"
        )
    try:
        integration_pattern.format(unit="US-001", sha12="a" * 12)
    except (KeyError, IndexError, ValueError) as exc:
        raise ConfigError(
            f"delivery.android.integration_worktree_pattern inválido em {path}: {exc}"
        ) from exc
    android = dict(android_raw)
    android.update(
        each_sha=_string_list(
            android_raw.get("each_sha"), "delivery.android.each_sha", path
        ),
        candidate=_string_list(
            android_raw.get("candidate"), "delivery.android.candidate", path
        ),
        candidate_timeout_s=_positive_int(
            android_raw.get("candidate_timeout_s"),
            "delivery.android.candidate_timeout_s",
            path,
            DEFAULT_ANDROID_CANDIDATE_TIMEOUT_S,
        ),
        integration=_string_list(
            android_raw.get("integration"), "delivery.android.integration", path
        ),
        device=_optional_string(
            android_raw.get("device"), "delivery.android.device", path
        ),
        device_lock_script=_optional_string(
            android_raw.get("device_lock_script"),
            "delivery.android.device_lock_script",
            path,
        ),
        build=_optional_string(
            android_raw.get("build"), "delivery.android.build", path
        ),
        brief_max_tokens=_positive_int(
            android_raw.get("brief_max_tokens"),
            "delivery.android.brief_max_tokens",
            path,
            DEFAULT_ANDROID_BRIEF_MAX_TOKENS,
        ),
        gradlew_path=_relative_path(
            android_raw.get("gradlew_path"),
            "delivery.android.gradlew_path",
            path,
            DEFAULT_ANDROID_GRADLEW_PATH,
        ),
        gradle_stop_timeout_s=_positive_int(
            android_raw.get("gradle_stop_timeout_s"),
            "delivery.android.gradle_stop_timeout_s",
            path,
            DEFAULT_ANDROID_GRADLE_STOP_TIMEOUT_S,
        ),
        integration_branch_prefix=_string(
            android_raw.get("integration_branch_prefix")
            if "integration_branch_prefix" in android_raw
            else DEFAULT_ANDROID_INTEGRATION_BRANCH_PREFIX,
            "delivery.android.integration_branch_prefix",
            path,
        ),
        integration_worktree_pattern=integration_pattern,
        qa_checklist=_qa_checklist(
            android_raw.get("qa_checklist"),
            "delivery.android.qa_checklist",
            path,
        ),
    )
    delivery = {
        "by_platform": by_platform,
        "merge": merge,
        "merge_label": merge_label,
        "ci": ci,
        "ci_timeout_min": ci_timeout_min,
        "auto_merge": _bool(
            delivery_raw.get("auto_merge"),
            "delivery.auto_merge",
            path,
            True,
        ),
        "review_budget": review_budget,
        "review_extra_with_author": review_extra_with_author,
        "review_mode": review_mode,
        "review_hard_cap": review_hard_cap,
        "review_total_cap": review_total_cap,
        "post_merge": post_merge,
        "android": android,
    }

    queue_raw = _table(raw, "queue", path)
    _reject_unknown(
        queue_raw,
        {"parser", "ref", "options", "on_done", "on_done_sections", "on_done_edit"},
        "queue",
        path,
    )
    on_done_raw = queue_raw.get("on_done", "")
    if on_done_raw is None:
        on_done_raw = ""
    if not isinstance(on_done_raw, str):
        raise ConfigError(f"queue.on_done deve ser texto em {path}")
    on_done = on_done_raw.strip()
    if on_done and on_done not in ON_DONE_STRATEGIES:
        raise ConfigError(
            f"queue.on_done deve ser um de {', '.join(ON_DONE_STRATEGIES)} em {path}: "
            f"{on_done!r}"
        )
    sections_raw = queue_raw.get("on_done_sections", {})
    if sections_raw is None:
        sections_raw = {}
    if not isinstance(sections_raw, dict):
        raise ConfigError(f"[queue.on_done_sections] deve ser uma tabela em {path}")
    on_done_sections = {}
    for kind, names in sections_raw.items():
        key = kind.strip().lower() if isinstance(kind, str) else ""
        if key not in ON_DONE_UNIT_KINDS:
            raise ConfigError(
                f"queue.on_done_sections.{kind}: tipo de unidade desconhecido em {path} "
                f"(esperado: {', '.join(ON_DONE_UNIT_KINDS)})"
            )
        if not isinstance(names, list) or not all(
            isinstance(item, str) and item.strip() for item in names
        ):
            raise ConfigError(
                f"queue.on_done_sections.{key} deve ser uma lista de seções não vazias "
                f"em {path}"
            )
        on_done_sections[key] = [item.strip() for item in names]
    edit_raw = queue_raw.get("on_done_edit")
    if edit_raw is None:
        on_done_edit = {}
    else:
        if not isinstance(edit_raw, dict):
            raise ConfigError(f"[queue.on_done_edit] deve ser uma tabela em {path}")
        _reject_unknown(edit_raw, ON_DONE_EDIT_KEYS, "queue.on_done_edit", path)
        command = edit_raw.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ConfigError(
                f"queue.on_done_edit.command deve ser texto não vazio em {path}"
            )
        command = command.strip()
        try:
            command.format(
                unit="US-001",
                path="docs/unit.md",
                abs_path="/tmp/unit.md",
                worktree="/tmp/wt",
                status="delivered",
            )
        except (KeyError, IndexError, ValueError) as exc:
            raise ConfigError(
                f"queue.on_done_edit.command tem placeholder inválido em {path}: {exc}"
            ) from exc
        on_done_edit = {"command": command}
    parser_value = _optional_string(queue_raw.get("parser"), "queue.parser", path)
    ref_default = f"origin/{main_branch_name}"
    ref_value = queue_raw.get("ref", ref_default)
    if ref_value is None:
        ref_value = ref_default
    if not isinstance(ref_value, str):
        raise ConfigError(f"queue.ref deve ser texto em {path}")
    options_raw = queue_raw.get("options", {})
    if options_raw is None:
        options_raw = {}
    if not isinstance(options_raw, dict):
        raise ConfigError(f"[queue.options] deve ser uma tabela em {path}")
    queue = {
        "parser": parser_value,
        "ref": ref_value.strip(),
        "options": copy.deepcopy(options_raw),
        "on_done": on_done,
        "on_done_sections": on_done_sections,
        "on_done_edit": on_done_edit,
    }

    return {
        "branches": branches,
        "docs": docs,
        "guardrails": guardrails,
        "commit": commit,
        "prompt": prompt,
        "harness": harness,
        "agents": agents,
        "verify": verify,
        "hygiene": hygiene,
        "gate": gate,
        "locks": locks,
        "sandbox": sandbox,
        "queue": queue,
        "delivery": delivery,
        "notify": _notify_section(raw.get("notify"), project_name, path),
    }


def load_config(repo=None, home=None, config=None) -> dict:
    """Lê o adaptador e devolve um dict com os defaults desta fase."""
    path = find_config(repo, config=config)
    try:
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    except OSError as exc:
        raise ConfigError(f"não foi possível ler {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path} não é um TOML válido: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"{path} precisa conter tabelas TOML")

    raw_project = raw.get("project", {})
    if not isinstance(raw_project, dict):
        raise ConfigError(f"[project] deve ser uma tabela em {path}")
    project_id = _validate_project_id(
        _string(raw_project.get("id"), "project.id", path), path
    )
    project_name = _clean_name(raw_project.get("name"), "project.name", path)
    if not project_name:
        project_name = project_id
    main_branch = _string(
        raw_project.get("main_branch", "main"), "project.main_branch", path
    ) or "main"
    project = dict(raw_project)
    project.update(id=project_id, name=project_name, main_branch=main_branch)

    raw_paths = raw.get("paths", {})
    if not isinstance(raw_paths, dict):
        raise ConfigError(f"[paths] deve ser uma tabela em {path}")
    paths = dict(raw_paths)
    base_home = Path(home).expanduser() if home is not None else Path.home()
    default_state_root = base_home.joinpath(*DEFAULT_STATE_ROOT_PARTS, project_id)
    state_root_raw = raw_paths.get("state_root")
    if state_root_raw is None or (
        isinstance(state_root_raw, str) and not state_root_raw.strip()
    ):
        state_root = str(default_state_root)
    elif isinstance(state_root_raw, str):
        state_root = _expand_path(state_root_raw, home=base_home, base_dir=path.parent)
    else:
        raise ConfigError(f"paths.state_root deve ser texto em {path}")
    worktree_raw = raw_paths.get("worktree_root", DEFAULT_WORKTREE_ROOT)
    if worktree_raw is not None and not isinstance(worktree_raw, str):
        raise ConfigError(f"paths.worktree_root deve ser texto em {path}")
    legacy_raw = raw_paths.get("legacy_state_roots", [])
    if legacy_raw is None:
        legacy_raw = []
    if not isinstance(legacy_raw, list) or not all(
        isinstance(item, str) for item in legacy_raw
    ):
        raise ConfigError(f"paths.legacy_state_roots deve ser uma lista de textos em {path}")
    paths.update(
        state_root=state_root,
        worktree_root=worktree_raw,
        legacy_state_roots=list(legacy_raw),
    )

    result = dict(raw)
    result["project"] = project
    result["paths"] = paths
    result.update(_normalize_sections(raw, path, project_name, main_branch))
    return result


def try_load(repo=None, home=None, config=None) -> dict | None:
    """Como `load_config`, mas devolve None só quando o adaptador não existe; inválido propaga."""
    if config is not None:
        find_config(repo, config=config)
        return load_config(repo, home=home, config=config)
    try:
        find_config(repo)
    except ConfigError:
        return None
    return load_config(repo, home=home)


# Aliases curtos usados por chamadores e testes.
load = load_config
find = find_config


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", help="checkout canônico onde procurar .skipper.toml")
    parser.add_argument("--config", help="caminho explícito de um adaptador .skipper.toml")
    parser.add_argument("repo_pos", nargs="?", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    repo = args.repo or args.repo_pos
    try:
        config = load_config(repo, config=args.config)
    except ConfigError as exc:
        print(f"sk_config: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(config, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
