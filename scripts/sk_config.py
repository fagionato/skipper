#!/usr/bin/env python3
"""Adaptador `.skipper.toml` do Skipper: localiza, lê e aplica os defaults da S1a.

Uso:
  sk_config.py [--repo <checkout>]

Sem `--repo`, procura `.skipper.toml` subindo a partir do diretório atual. Com `--repo`, a busca
parte do checkout canônico informado. Imprime o adaptador normalizado em JSON e sai 2 com erro
claro quando o arquivo não existe.

Chaves desta fase:
  [project] id, name, main_branch="main"
  [paths]   state_root, worktree_root, legacy_state_roots=[]
O default de `state_root` é `~/Library/Developer/skipper/runs/<project.id>`.
"""

from __future__ import annotations

import argparse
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


def find_config(repo=None) -> Path:
    """Localiza `.skipper.toml` na raiz do checkout informado (ou subindo a partir do cwd)."""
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


def load_config(repo=None, home=None) -> dict:
    """Lê o adaptador e devolve um dict com os defaults desta fase."""
    path = find_config(repo)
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
    return result


def try_load(repo=None, home=None) -> dict | None:
    """Como `load_config`, mas devolve None só quando o adaptador não existe; inválido propaga."""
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
    parser.add_argument("repo_pos", nargs="?", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    repo = args.repo or args.repo_pos
    try:
        config = load_config(repo)
    except ConfigError as exc:
        print(f"sk_config: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(config, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
