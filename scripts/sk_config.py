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
  [verify]  bootstrap=[], build="", focused="", full="", long_cmd_timeout_s=600,
            bootstrap_timeout_s=900, qa_build_timeout_s=3600
  [hygiene] ignore_generated=[]
  [gate]    pr_checks=[]
  [locks]   merge="skipper-merge.lock", merge_legacy=[], resources={}
  [sandbox] extra_ro=[], extra_rw=[], env=[]
  [queue]   parser="", ref="origin/main", options={}
  [delivery.android] each_sha=[], candidate=[], candidate_timeout_s=10800,
                     integration=[], device="", device_lock_script="",
                     brief_max_tokens=25000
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

CONFIG_FILENAME = ".skipper.toml"
DEFAULT_STATE_ROOT_PARTS = ("Library", "Developer", "skipper", "runs")
DEFAULT_WORKTREE_ROOT = "{repo_parent}/{repo}-worktrees/{run_id}"
DEFAULT_LEGACY_STATE_ROOTS: list[str] = []
DEFAULT_VERIFY_LONG_CMD_TIMEOUT_S = 600
DEFAULT_VERIFY_BOOTSTRAP_TIMEOUT_S = 900
DEFAULT_VERIFY_QA_BUILD_TIMEOUT_S = 3600
DEFAULT_LOCKS_MERGE = "skipper-merge.lock"
DEFAULT_ANDROID_CANDIDATE_TIMEOUT_S = 10800
DEFAULT_ANDROID_BRIEF_MAX_TOKENS = 25000

_DEFAULT_SECTIONS = {
    "verify": {
        "bootstrap": [],
        "build": "",
        "focused": "",
        "full": "",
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
    "queue": {"parser": "", "ref": "origin/main", "options": {}},
    "delivery": {
        "android": {
            "each_sha": [],
            "candidate": [],
            "candidate_timeout_s": DEFAULT_ANDROID_CANDIDATE_TIMEOUT_S,
            "integration": [],
            "device": "",
            "device_lock_script": "",
            "brief_max_tokens": DEFAULT_ANDROID_BRIEF_MAX_TOKENS,
        }
    },
}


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


def _normalize_sections(raw: dict, path: Path) -> dict:
    verify_raw = _table(raw, "verify", path)
    verify = dict(verify_raw)
    verify.update(
        bootstrap=_string_list(verify_raw.get("bootstrap"), "verify.bootstrap", path),
        build=_optional_string(verify_raw.get("build"), "verify.build", path),
        focused=_optional_string(verify_raw.get("focused"), "verify.focused", path),
        full=_optional_string(verify_raw.get("full"), "verify.full", path),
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
    android_raw = delivery_raw.get("android", {})
    if android_raw is None:
        android_raw = {}
    if not isinstance(android_raw, dict):
        raise ConfigError(f"[delivery.android] deve ser uma tabela em {path}")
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
        brief_max_tokens=_positive_int(
            android_raw.get("brief_max_tokens"),
            "delivery.android.brief_max_tokens",
            path,
            DEFAULT_ANDROID_BRIEF_MAX_TOKENS,
        ),
    )
    delivery = dict(delivery_raw)
    delivery["android"] = android

    queue_raw = _table(raw, "queue", path)
    queue = dict(queue_raw)
    queue["parser"] = _optional_string(queue_raw.get("parser"), "queue.parser", path)
    ref_value = queue_raw.get("ref", "origin/main")
    if ref_value is None:
        ref_value = "origin/main"
    if not isinstance(ref_value, str):
        raise ConfigError(f"queue.ref deve ser texto em {path}")
    queue["ref"] = ref_value.strip()
    options_raw = queue_raw.get("options", {})
    if options_raw is None:
        options_raw = {}
    if not isinstance(options_raw, dict):
        raise ConfigError(f"[queue.options] deve ser uma tabela em {path}")
    queue["options"] = copy.deepcopy(options_raw)
    if "on_done" in queue and queue["on_done"] is not None and not isinstance(queue["on_done"], str):
        raise ConfigError(f"queue.on_done deve ser texto em {path}")

    return {
        "verify": verify,
        "hygiene": hygiene,
        "gate": gate,
        "locks": locks,
        "sandbox": sandbox,
        "queue": queue,
        "delivery": delivery,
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
    result.update(_normalize_sections(raw, path))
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
