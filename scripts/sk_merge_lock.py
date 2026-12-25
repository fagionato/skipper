#!/usr/bin/env python3
"""Trava de merge compartilhada por worktrees/runs do mesmo git-common-dir.

Fora de um run: sk_merge_lock.py --repo <checkout> -- gh pr merge <n> --merge --match-head-commit <sha>
Não coordena clones em outras máquinas nem o site do GitHub.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import sys
import subprocess
from contextlib import contextmanager
from pathlib import Path

import sk_config


def _lock_sections(canonical):
    try:
        config = sk_config.try_load(canonical)
    except sk_config.ConfigError as exc:
        raise ValueError(str(exc)) from exc
    return config if config is not None else sk_config.default_sections()


class LockBusy(Exception):
    """`repository_lock(..., blocking=False)` encontrou a trava já tomada por outro processo."""


@contextmanager
def repository_lock(checkout, config=None, blocking=True):
    common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            cwd=checkout, text=True, capture_output=True, check=True).stdout.strip()
    root = Path(common).resolve()
    canonical = root.parent
    sections = config if config is not None else _lock_sections(canonical)
    locks = sections["locks"]
    names = [locks["merge"], *locks.get("merge_legacy", [])]
    handles, paths = [], []
    seen_inodes = set()
    flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
    try:
        for name in names:
            path = (root / name).resolve()
            if any(path == locked for locked in paths):
                continue
            handle = path.open("a+")
            try:
                stat = os.fstat(handle.fileno())
                inode = (stat.st_dev, stat.st_ino)
                if inode in seen_inodes:
                    handle.close()
                    continue
                try:
                    fcntl.flock(handle.fileno(), flags)
                except BlockingIOError:
                    handle.close()
                    raise LockBusy(f"trava de merge ocupada: {path}") from None
            except BaseException:
                if not handle.closed:
                    handle.close()
                raise
            seen_inodes.add(inode)
            handles.append(handle)
            paths.append(path)
        yield paths[0]
    finally:
        for handle in reversed(handles):
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if (command[:3] != ["gh", "pr", "merge"] or "--merge" not in command
            or "--match-head-commit" not in command
            or any(flag in command for flag in ("--admin", "--auto", "--squash", "--rebase"))):
        parser.error("use gh pr merge --merge --match-head-commit <SHA>, sem bypass ou auto-merge")
    def git(*parts):
        return subprocess.run(["git", *parts], cwd=args.repo, text=True, capture_output=True, check=True).stdout.strip()
    if any(flag in command for flag in ("--repo", "-R")):
        parser.error("o destino é sempre o origin do checkout informado em --repo")
    try:
        expected_head = command[command.index("--match-head-commit") + 1]
        if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", expected_head) or not command[3].isdigit():
            parser.error("informe número explícito do PR e SHA completo")
        sections = _lock_sections(args.repo)
        main_branch = sk_config.main_branch(sections)
        with repository_lock(args.repo, config=sections):
            origin = git("remote", "get-url", "origin")
            before = json.loads(subprocess.run(["gh", "pr", "view", command[3], "--repo", origin,
                                "--json", "state,baseRefName,headRefOid"], cwd=args.repo, text=True,
                                capture_output=True, check=True).stdout)
            if before.get("state") != "OPEN" or before.get("baseRefName") != main_branch or before.get("headRefOid") != expected_head:
                print(f"PR não está aberto em {main_branch} no head esperado; reconcilie sua identidade antes de mesclar", file=sys.stderr)
                return 1
            git("fetch", "origin", main_branch)
            base = git("rev-parse", f"origin/{main_branch}")
            if subprocess.run(["git", "merge-base", "--is-ancestor", base, expected_head], cwd=args.repo).returncode:
                print("main avançou: sincronize/valide/revise antes de mesclar", file=sys.stderr)
                return 1
            result = subprocess.run([*command, "--repo", origin], cwd=args.repo)
            if result.returncode:
                return result.returncode
            info = json.loads(subprocess.run(["gh", "pr", "view", command[3], "--repo", origin,
                              "--json", "state,baseRefName,mergeCommit,headRefOid"], cwd=args.repo, text=True,
                              capture_output=True, check=True).stdout)
            git("fetch", "origin", main_branch)
            merge = (info.get("mergeCommit") or {}).get("oid")
            parents = git("show", "-s", "--format=%P", merge) if merge else ""
            present = bool(merge) and subprocess.run(["git", "merge-base", "--is-ancestor", merge, f"origin/{main_branch}"],
                                                        cwd=args.repo).returncode == 0
            if (info.get("state") != "MERGED" or info.get("baseRefName") != main_branch
                    or info.get("headRefOid") != expected_head or not present
                    or parents.split() != [base, expected_head]):
                print("merge realizado, integração pendente de validação: confira o recibo e valide o commit "
                      "efetivo; não repita o merge nem conclua a entrega", file=sys.stderr)
                return 3
            return 0
    except (OSError, subprocess.SubprocessError, ValueError, IndexError) as exc:
        print(f"falha ao executar/reconciliar merge: {exc}; confira o PR antes de repetir", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())


@contextmanager
def test_lock(checkout):
    """Serializa os comandos de candidato (ex.: `make test-all` no simulador único) por repositório.

    Vale entre worktrees, unidades e runs do mesmo git-common-dir.
    """
    common = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                            cwd=checkout, text=True, capture_output=True, check=True).stdout.strip()
    with (Path(common).resolve() / "skipper-test-gate.lock").open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

