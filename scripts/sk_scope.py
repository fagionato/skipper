#!/usr/bin/env python3
"""Classificação determinística do diff em `docs` × `code` (DESIGN §3.7 C6).

Uso:
  sk_scope.py classify --base REF [--head REF] [--config ARQUIVO] [--repo DIR]

Regra padrão:
  - arquivo cujo basename está em `[verify].code_basenames` é sempre `code`
    (inclusive sob `docs/`);
  - arquivo com extensão de código em `[verify].code_extensions` é sempre `code`
    (inclusive sob `docs/`);
  - arquivo que casa `[verify].docs_globs` é `docs`;
  - qualquer outro arquivo é `code`;
  - diff vazio é classificado como `docs`, com aviso no stderr.

Os globs têm semântica explícita de caminho POSIX, sem `fnmatch`:
  * `*` e `?` não atravessam `/`; `[...]` e `{...}` são caracteres literais;
  * `**` só é especial como componente inteiro do caminho (`**` ou `**/`);
    `foo**` e `**.md` tratam cada `*` como curinga de um componente;
  * `**/` casa zero ou mais diretórios (`docs/**` casa `docs/a.md` e `docs/x/y.md`);
  * `**` no fim casa qualquer sufixo, inclusive com `/` e quebras de linha;
  * `*.md` casa só na raiz; `**/*.md` casa na raiz e em qualquer subdiretório;
  * caminho e padrão são normalizados para NFC antes de casar.

Somente leitura; saída JSON `{"class": "docs"|"code", "files": [...], "code_files": [...]}`.
Código de saída: 0 ok ou diff vazio · 2 erro de uso/git/adaptador.
"""

from __future__ import annotations

import argparse
import functools
import json
import re
import subprocess
import sys
import unicodedata
from pathlib import Path

import sk_config


class ScopeError(Exception):
    """Falha ao ler o diff ou o adaptador."""


def _nfc(value: str) -> str:
    return unicodedata.normalize("NFC", str(value))


def _component_regex(component: str) -> str:
    out = []
    for char in component:
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(char))
    return "".join(out)


def _glob_regex(pattern: str) -> re.Pattern:
    """Traduz um glob POSIX de caminho para regex ancorado (sem fnmatch)."""
    pattern = _nfc(pattern).strip().replace("\\", "/")
    while pattern.startswith("./"):
        pattern = pattern[2:]
    components = pattern.split("/")
    out = ["^"]
    need_sep = False
    for index, component in enumerate(components):
        last = index == len(components) - 1
        if component == "**":
            if last:
                if need_sep:
                    out.append("/")
                out.append(r"[\s\S]*")
                need_sep = False
            else:
                if need_sep:
                    out.append("/")
                out.append(r"(?:[\s\S]*/)?")
                need_sep = False
            continue
        if need_sep:
            out.append("/")
        out.append(_component_regex(component))
        need_sep = True
    out.append("$")
    return re.compile("".join(out))


@functools.lru_cache(maxsize=256)
def _compiled(pattern: str) -> re.Pattern:
    return _glob_regex(pattern)


def glob_match(path: str, pattern: str) -> bool:
    """Casa um caminho relativo POSIX contra um glob, com `**` e NFC explícitos."""
    normalized = _nfc(path).replace("\\", "/")
    if normalized.startswith("./"):
        normalized = normalized[2:]
    normalized_pattern = _nfc(pattern)
    while normalized_pattern.startswith("./"):
        normalized_pattern = normalized_pattern[2:]
    return bool(_compiled(normalized_pattern).match(normalized))


def matches_any(path: str, patterns) -> bool:
    return any(glob_match(path, pattern) for pattern in (patterns or ()))


def changed_files(repo, base: str, head: str) -> list[str]:
    """Arquivos alterados em `base...head` (merge-base), contando renomeações nos dois lados."""
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "diff",
            "--name-only",
            "-z",
            "--no-renames",
            f"{base}...{head}",
        ],
        capture_output=True,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", "replace").strip()
        raise ScopeError(
            f"git diff {base}...{head} falhou em {repo}: {detail or 'sem detalhe'}"
        )
    output = proc.stdout.decode("utf-8", "replace")
    return [item for item in output.split("\0") if item]


def classify_files(
    files,
    docs_globs,
    code_extensions,
    code_basenames=None,
) -> dict:
    """Classifica uma lista de caminhos relativos já lida do diff."""
    extensions = {
        (ext if str(ext).startswith(".") else f".{ext}").lower()
        for ext in (code_extensions or ())
    }
    if code_basenames is None:
        code_basenames = sk_config.DEFAULT_VERIFY_CODE_BASENAMES
    basenames = {_nfc(str(name).strip()) for name in (code_basenames or ())}
    files = list(files)
    code_files = []
    for path in files:
        normalized = _nfc(path).replace("\\", "/")
        basename = normalized.rsplit("/", 1)[-1]
        suffix = Path(normalized).suffix.lower()
        if basename in basenames:
            code_files.append(path)
        elif suffix and suffix in extensions:
            code_files.append(path)
        elif not matches_any(normalized, docs_globs):
            code_files.append(path)
    return {
        "class": "code" if code_files else "docs",
        "files": files,
        "code_files": code_files,
    }


def load_sections(config_path=None, repo=".") -> dict:
    if config_path:
        return sk_config.load_config(config=config_path)
    try:
        loaded = sk_config.try_load(repo)
    except sk_config.ConfigError as exc:
        raise ScopeError(str(exc)) from exc
    return loaded if loaded is not None else sk_config.default_sections()


def classify(
    repo=".",
    base="",
    head="HEAD",
    *,
    config_path=None,
    config=None,
    stderr=None,
) -> dict:
    if not str(base or "").strip():
        raise ScopeError("--base é obrigatório")
    if not str(head or "").strip():
        raise ScopeError("--head não pode ser vazio")
    sections = config if isinstance(config, dict) else load_sections(config_path, repo)
    verify = sections.get("verify") or {}
    docs_globs = verify.get("docs_globs")
    if docs_globs is None:
        docs_globs = list(sk_config.DEFAULT_VERIFY_DOCS_GLOBS)
    code_extensions = verify.get("code_extensions")
    if code_extensions is None:
        code_extensions = list(sk_config.DEFAULT_VERIFY_CODE_EXTENSIONS)
    code_basenames = verify.get("code_basenames")
    if code_basenames is None:
        code_basenames = list(sk_config.DEFAULT_VERIFY_CODE_BASENAMES)
    files = changed_files(repo, base, head)
    if not files:
        stream = stderr if stderr is not None else sys.stderr
        print(
            f"sk_scope: aviso: diff vazio entre {base} e {head}; classificando como docs",
            file=stream,
        )
    return classify_files(files, docs_globs, code_extensions, code_basenames)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    item = sub.add_parser("classify", help="classifica o diff em docs ou code")
    item.add_argument("--base", required=True, help="ref/SHA base")
    item.add_argument("--head", default="HEAD", help="ref/SHA head (padrão: HEAD)")
    item.add_argument("--config", help="caminho do adaptador .skipper.toml")
    item.add_argument("--repo", default=".", help="repositório git (padrão: cwd)")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "classify":
            result = classify(
                args.repo,
                args.base,
                args.head,
                config_path=args.config,
            )
    except (ScopeError, sk_config.ConfigError) as exc:
        print(f"sk_scope: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
