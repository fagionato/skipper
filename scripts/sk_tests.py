#!/usr/bin/env python3
"""Seleção inteligente de testes e provas vinculadas ao SHA (DESIGN §5).

Uso:
  sk_tests.py select --base REF [--head REF] [--config ARQUIVO] [--repo DIR]
  sk_tests.py run    --run RUN_DIR --sha SHA --kind full|focused|docs --cmd COMANDO
                     [--repo DIR] [--timeout S] [--flaky-file ARQUIVO ...]
  sk_tests.py prove  --run RUN_DIR --sha SHA --kind full|focused|docs --log ARQUIVO --exit N
                     [--flaky-file ARQUIVO ...]
  sk_tests.py proven --run RUN_DIR --sha SHA [--kind full|focused|docs]

`select` combina `sk_scope.classify` com `[verify]`:
  - diff `docs` → só `verify.docs_checks` (sem teste de código, sem suíte);
  - arquivos de código são casados com `verify.map` na ordem declarada; os alvos únicos
    são unidos por `verify.focused_join` e substituem `{tests}` em `verify.focused`;
  - código sem glob correspondente entra em `unmapped_files` e cai em `verify.unmapped`:
    `"full"` (padrão conservador) força `needs_full=true`; `"none_warn"` só funciona se o
    adaptador declarar explicitamente e emite aviso no stderr — nunca é o padrão;
  - `needs_full` é verdadeiro se algum arquivo do diff casar `verify.full_when`; sem
    `full_when` declarado, qualquer diff `code` exige a suíte completa.
  Saída JSON: `{class, focused_cmd|null, targets, unmapped_files, docs_checks, needs_full}`.
  Os globs normalizam caminho e padrão para NFC e seguem a semântica de `sk_scope`.

Prova reutilizável é gravada só por quem executou o comando e conhece o exit real:
`run` executa `--cmd` no `--repo`, salva o log em `<run>/evidence/tests/<sha>-<kind>.log`
e grava a prova; `prove` registra uma execução já feita. A prova fica em
`<run>/evidence/tests/<sha>-<kind>.json` com `schema=1`, SHA completo (40/64 hex),
kind, `passed`, `exit_code`, `log` absoluto, `digest` SHA-256 do log, flakes e timestamp.
`proven` sai 0 só quando existe prova `schema=1`, `passed=true` para o SHA/kind cujo log
ainda existe e cujo SHA-256 confere com o gravado; caso contrário sai 1. Erros de
uso/ambiente saem 2.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import sk_config
import sk_scope


class TestsError(Exception):
    """Erro de uso/ambiente em `sk_tests`."""


PROOF_KINDS = ("full", "focused", "docs")
SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


def normalize_sha(sha) -> str:
    text = str(sha or "").strip().lower()
    if not SHA_RE.fullmatch(text):
        raise TestsError(
            f"SHA inválido: {sha!r} (esperado hexadecimal de 40 ou 64 caracteres)"
        )
    return text


def normalize_kind(kind) -> str:
    text = str(kind or "").strip()
    if text not in PROOF_KINDS:
        raise TestsError(
            f"kind inválido: {kind!r} (esperado um de: {', '.join(PROOF_KINDS)})"
        )
    return text


def evidence_tests_dir(run_dir) -> Path:
    return Path(run_dir).expanduser().resolve() / "evidence" / "tests"


def proof_path(run_dir, sha, kind) -> Path:
    return evidence_tests_dir(run_dir) / f"{normalize_sha(sha)}-{normalize_kind(kind)}.json"


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def read_flaky_file(path) -> list[str]:
    source = Path(path).expanduser()
    try:
        text = source.read_text(encoding="utf-8")
    except OSError as exc:
        raise TestsError(f"não foi possível ler --flaky-file {source}: {exc}") from exc
    return [line.strip() for line in text.splitlines() if line.strip()]


def collect_flakes(paths) -> list[str]:
    flakes = []
    for path in paths or ():
        flakes.extend(read_flaky_file(path))
    return flakes


def record_proof(
    run_dir,
    sha,
    kind,
    log_path,
    exit_code,
    *,
    flakes=None,
) -> dict:
    """Grava a prova vinculada ao SHA e ao digest SHA-256 do log."""
    sha_value = normalize_sha(sha)
    kind_value = normalize_kind(kind)
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        raise TestsError(f"--exit deve ser um inteiro: {exit_code!r}")
    log = Path(log_path).expanduser()
    if not log.is_file():
        raise TestsError(f"log da prova inexistente: {log}")
    log = log.resolve()
    digest = sha256_file(log)
    proof = {
        "schema": 1,
        "sha": sha_value,
        "kind": kind_value,
        "passed": exit_code == 0,
        "exit_code": exit_code,
        "log": str(log),
        "digest": digest,
        "flakes": list(flakes or []),
        "recorded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    path = proof_path(run_dir, sha_value, kind_value)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{sha_value}-{kind_value}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(proof, ensure_ascii=False, indent=2) + "\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return proof


def check_proven(run_dir, sha, kind="full") -> tuple[bool, dict | None, str]:
    """Confere a prova e o digest do log; devolve (proven, prova, motivo)."""
    sha_value = normalize_sha(sha)
    kind_value = normalize_kind(kind)
    path = proof_path(run_dir, sha_value, kind_value)
    if not path.is_file():
        return False, None, f"prova ausente: {path}"
    try:
        proof = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, None, f"prova ilegível em {path}: {exc}"
    if not isinstance(proof, dict):
        return False, None, f"prova inválida em {path}"
    if proof.get("schema") != 1:
        return False, proof, "prova com schema ausente ou desconhecido"
    if proof.get("sha") != sha_value or proof.get("kind") != kind_value:
        return False, proof, "prova pertence a outro SHA ou kind"
    if proof.get("passed") is not True or proof.get("exit_code") != 0:
        return False, proof, "prova não é verde (exit_code diferente de 0)"
    raw_log = proof.get("log")
    if not isinstance(raw_log, str) or not raw_log.strip():
        return False, proof, "prova sem caminho de log"
    log = Path(raw_log).expanduser()
    if not log.is_absolute():
        log = Path(run_dir).expanduser().resolve() / log
    if not log.is_file():
        return False, proof, f"log da prova ausente: {log}"
    expected = proof.get("digest")
    if not isinstance(expected, str) or not expected:
        return False, proof, "prova sem digest do log"
    try:
        actual = sha256_file(log)
    except OSError as exc:
        return False, proof, f"log da prova ilegível: {exc}"
    if actual != expected:
        return False, proof, "log adulterado: SHA-256 diverge do digest da prova"
    return True, proof, ""


def proven(run_dir, sha, kind="full") -> bool:
    ok, _proof, _reason = check_proven(run_dir, sha, kind)
    return ok


def run_command(
    run_dir,
    sha,
    kind,
    command,
    *,
    cwd=".",
    timeout=None,
    flakes=None,
) -> tuple[int, dict]:
    """Executa o comando, salva `<sha>-<kind>.log` e grava a prova pelo exit real."""
    sha_value = normalize_sha(sha)
    kind_value = normalize_kind(kind)
    if isinstance(command, str):
        try:
            argv = shlex.split(command)
        except ValueError as exc:
            raise TestsError(f"comando inválido: {exc}") from exc
    else:
        argv = [str(part) for part in command]
    if not argv:
        raise TestsError("comando vazio")
    directory = evidence_tests_dir(run_dir)
    directory.mkdir(parents=True, exist_ok=True)
    log_path = directory / f"{sha_value}-{kind_value}.log"
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        exit_code = proc.returncode
        content = (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired as exc:
        exit_code = 124
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        content = f"{stdout}{stderr}\ncomando excedeu o timeout de {timeout}s\n"
    except OSError as exc:
        raise TestsError(f"não foi possível executar {argv[0]!r}: {exc}") from exc
    log_path.write_text(content, encoding="utf-8")
    proof = record_proof(
        run_dir, sha_value, kind_value, log_path, exit_code, flakes=flakes
    )
    return exit_code, proof


def select(
    repo,
    base,
    head,
    *,
    config_path=None,
    config=None,
    stderr=None,
) -> dict:
    if not str(base or "").strip():
        raise TestsError("--base é obrigatório")
    if not str(head or "").strip():
        raise TestsError("--head não pode ser vazio")
    sections = config if isinstance(config, dict) else sk_scope.load_sections(config_path, repo)
    verify = sections.get("verify") or {}
    docs_checks = list(verify.get("docs_checks") or [])
    scope = sk_scope.classify(
        repo,
        base,
        head,
        config=sections,
        stderr=stderr,
    )
    if scope["class"] == "docs":
        return {
            "class": "docs",
            "focused_cmd": None,
            "targets": [],
            "unmapped_files": [],
            "docs_checks": docs_checks,
            "needs_full": False,
        }

    code_files = scope["code_files"]
    target_map = verify.get("map") or {}
    matched_globs = set()
    targets: list[str] = []
    seen_targets: set[str] = set()
    for glob, values in target_map.items():
        if any(sk_scope.glob_match(path, glob) for path in code_files):
            matched_globs.add(glob)
            for target in values:
                if target not in seen_targets:
                    seen_targets.add(target)
                    targets.append(target)
    unmapped_files = [
        path
        for path in code_files
        if not any(sk_scope.glob_match(path, glob) for glob in matched_globs)
    ]

    raw_focused = str(verify.get("focused") or "").strip()
    separator = verify.get("focused_join")
    if separator is None:
        separator = sk_config.DEFAULT_VERIFY_FOCUSED_JOIN
    focused_cmd = None
    if raw_focused:
        if "{tests}" in raw_focused:
            if targets:
                focused_cmd = raw_focused.replace("{tests}", separator.join(targets))
        else:
            focused_cmd = raw_focused

    full_when = verify.get("full_when") or []
    if full_when:
        needs_full = any(
            sk_scope.matches_any(path, full_when) for path in scope["files"]
        )
    else:
        # Conservador: sem full_when declarado, todo diff de código pede a suíte.
        needs_full = True

    unmapped_mode = verify.get("unmapped") or sk_config.DEFAULT_VERIFY_UNMAPPED
    stream = stderr if stderr is not None else sys.stderr
    if unmapped_files and unmapped_mode == "full":
        needs_full = True
    elif unmapped_files:
        print(
            "sk_tests: aviso: código sem glob em verify.map caiu em "
            "verify.unmapped=none_warn (sem teste focado): "
            + ", ".join(unmapped_files),
            file=stream,
        )

    return {
        "class": "code",
        "focused_cmd": focused_cmd,
        "targets": targets,
        "unmapped_files": unmapped_files,
        "docs_checks": docs_checks,
        "needs_full": bool(needs_full),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sel = sub.add_parser("select", help="seleciona testes focados/suíte/docs pelo diff")
    sel.add_argument("--base", required=True, help="ref/SHA base")
    sel.add_argument("--head", default="HEAD", help="ref/SHA head (padrão: HEAD)")
    sel.add_argument("--config", help="caminho do adaptador .skipper.toml")
    sel.add_argument("--repo", default=".", help="repositório git (padrão: cwd)")

    run_cmd = sub.add_parser(
        "run", help="executa o comando, salva o log e grava a prova pelo exit real"
    )
    run_cmd.add_argument("--run", required=True, help="diretório do run")
    run_cmd.add_argument("--sha", required=True, help="SHA do commit testado")
    run_cmd.add_argument("--kind", required=True, choices=PROOF_KINDS)
    run_cmd.add_argument(
        "--cmd", dest="command", required=True, help="comando a executar"
    )
    run_cmd.add_argument("--repo", default=".", help="diretório de trabalho (padrão: cwd)")
    run_cmd.add_argument("--timeout", type=float, default=None)
    run_cmd.add_argument(
        "--flaky-file",
        action="append",
        default=[],
        help="arquivo com flakes (um por linha); pode repetir",
    )

    prove_cmd = sub.add_parser("prove", help="grava prova verde/vermelha vinculada ao SHA")
    prove_cmd.add_argument("--run", required=True, help="diretório do run")
    prove_cmd.add_argument("--sha", required=True, help="SHA do commit testado")
    prove_cmd.add_argument("--kind", required=True, choices=PROOF_KINDS)
    prove_cmd.add_argument("--log", required=True, help="arquivo de log da execução")
    prove_cmd.add_argument("--exit", dest="exit_code", required=True, type=int)
    prove_cmd.add_argument(
        "--flaky-file",
        action="append",
        default=[],
        help="arquivo com flakes (um por linha); pode repetir",
    )

    proven_cmd = sub.add_parser("proven", help="consulta prova verde válida para o SHA")
    proven_cmd.add_argument("--run", required=True, help="diretório do run")
    proven_cmd.add_argument("--sha", required=True, help="SHA do commit testado")
    proven_cmd.add_argument("--kind", choices=PROOF_KINDS, default="full")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "select":
            result = select(
                args.repo,
                args.base,
                args.head,
                config_path=args.config,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "run":
            flakes = collect_flakes(args.flaky_file)
            exit_code, proof = run_command(
                args.run,
                args.sha,
                args.kind,
                args.command,
                cwd=args.repo,
                timeout=args.timeout,
                flakes=flakes,
            )
            print(
                json.dumps(
                    {
                        "exit_code": exit_code,
                        "path": str(proof_path(args.run, args.sha, args.kind)),
                        "proof": proof,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return exit_code
        if args.cmd == "prove":
            flakes = collect_flakes(args.flaky_file)
            proof = record_proof(
                args.run,
                args.sha,
                args.kind,
                args.log,
                args.exit_code,
                flakes=flakes,
            )
            print(
                json.dumps(
                    {
                        "path": str(proof_path(args.run, args.sha, args.kind)),
                        "proof": proof,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        if args.cmd == "proven":
            ok, proof, reason = check_proven(args.run, args.sha, args.kind)
            print(
                json.dumps(
                    {
                        "sha": normalize_sha(args.sha),
                        "kind": normalize_kind(args.kind),
                        "proven": ok,
                        "proof": proof,
                        "reason": reason or None,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0 if ok else 1
    except (TestsError, sk_scope.ScopeError, sk_config.ConfigError) as exc:
        print(f"sk_tests: {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
