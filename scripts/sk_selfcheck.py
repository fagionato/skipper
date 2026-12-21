#!/usr/bin/env python3
"""Self-check do clone do Skipper: avisa quando o clone está atrás de `origin/main`.

O run usa o clone local do Skipper e nada faz `pull` automático. Este helper faz
`git fetch` no clone e compara `HEAD` com `origin/main`; o resultado é **só aviso**
(nunca bloqueia e nunca atualiza o clone). Sem rede ou sem `origin/main`, o estado é
`unverified` ("não verificado") com aviso.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

SCHEMA = 1
FETCH_TIMEOUT_S = 15
LOCAL_GIT_TIMEOUT_S = 5


def normalize_root(raw) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(raw))))


def default_root() -> Path:
    """Clone do Skipper: override explícito ou o checkout que contém este módulo."""
    raw = os.environ.get("SKIPPER_SELF_CHECK_ROOT", "").strip()
    if raw:
        return normalize_root(raw)
    return Path(__file__).resolve().parents[1]


def _run_git(root: Path, args, timeout: int):
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,
        ), None
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc) or exc.__class__.__name__


def _tail(text: str, limit: int = 2) -> str:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return "; ".join(lines[-limit:]) if lines else ""


def _base(root: Path) -> dict:
    return {
        "command": "self-check",
        "schema": SCHEMA,
        "root": str(root),
        "status": "unverified",
        "warning": True,
        "behind": None,
        "ahead": None,
        "head": None,
        "origin_main": None,
        "pull_command": None,
        "message": "",
        "detail": None,
        "ok": True,
        "exit_code": 0,
    }


def unverified(root: Path, detail: str) -> dict:
    payload = _base(root)
    payload["detail"] = detail
    payload["message"] = f"Skipper não verificado ({detail})"
    return payload


def _rev(root: Path, rev: str) -> str | None:
    proc, error = _run_git(root, ["rev-parse", "--verify", "-q", rev], LOCAL_GIT_TIMEOUT_S)
    if proc is None or proc.returncode != 0:
        return None
    value = (proc.stdout or "").strip()
    return value or None


def self_check(root=None, *, timeout: int | None = None) -> dict:
    """Faz `git fetch` no clone `root` e compara HEAD com origin/main."""
    explicit = root is not None
    root_path = normalize_root(root) if explicit else default_root()
    if not explicit and Path(__file__).resolve().parent.name == "runtime":
        return unverified(
            root_path,
            "cópia de runtime sem clone do Skipper informado "
            "(use --skipper-root ou SKIPPER_SELF_CHECK_ROOT)",
        )
    if not root_path.is_dir():
        return unverified(root_path, f"checkout não encontrado: {root_path}")

    probe, error = _run_git(
        root_path, ["rev-parse", "--is-inside-work-tree"], LOCAL_GIT_TIMEOUT_S
    )
    if probe is None:
        return unverified(root_path, f"git indisponível: {error}")
    if probe.returncode != 0 or (probe.stdout or "").strip() != "true":
        detail = _tail(probe.stderr or probe.stdout) or "não é um checkout Git"
        return unverified(root_path, detail)

    fetch_timeout = int(timeout) if timeout is not None else FETCH_TIMEOUT_S
    fetch, error = _run_git(
        root_path, ["fetch", "--prune", "origin", "main"], fetch_timeout
    )
    if fetch is None:
        return unverified(root_path, f"git fetch falhou: {error}")
    if fetch.returncode != 0:
        detail = _tail(fetch.stderr or fetch.stdout) or f"código {fetch.returncode}"
        return unverified(root_path, f"git fetch falhou: {detail}")

    head = _rev(root_path, "HEAD")
    origin_main = _rev(root_path, "origin/main")
    if not head or not origin_main:
        missing = "HEAD" if not head else "origin/main"
        return unverified(root_path, f"{missing} indisponível após o fetch")

    behind_proc, error = _run_git(
        root_path, ["rev-list", "--count", "HEAD..origin/main"], LOCAL_GIT_TIMEOUT_S
    )
    if behind_proc is None or behind_proc.returncode != 0:
        detail = error or _tail(behind_proc.stderr or behind_proc.stdout)
        return unverified(root_path, f"contagem de commits falhou: {detail}")
    try:
        behind = int((behind_proc.stdout or "").strip())
    except ValueError:
        return unverified(root_path, "contagem de commits inválida")

    ahead_proc, _ = _run_git(
        root_path, ["rev-list", "--count", "origin/main..HEAD"], LOCAL_GIT_TIMEOUT_S
    )
    ahead = None
    if ahead_proc is not None and ahead_proc.returncode == 0:
        try:
            ahead = int((ahead_proc.stdout or "").strip())
        except ValueError:
            ahead = None

    pull_command = f"git -C {shlex.quote(str(root_path))} pull --ff-only origin main"
    payload = _base(root_path)
    payload.update({
        "head": head,
        "origin_main": origin_main,
        "behind": behind,
        "ahead": ahead,
    })
    if behind > 0:
        commits = "commit" if behind == 1 else "commits"
        message = f"Skipper {behind} {commits} atrás — atualize: {pull_command}"
        if ahead:
            ahead_commits = "commit" if ahead == 1 else "commits"
            message += f" (e {ahead} {ahead_commits} à frente; branch divergente)"
        payload.update({
            "status": "behind",
            "warning": True,
            "pull_command": pull_command,
            "message": message,
        })
        return payload

    payload.update({
        "status": "up_to_date",
        "warning": False,
        "message": "Skipper atualizado (origin/main sem commits novos)",
    })
    return payload
