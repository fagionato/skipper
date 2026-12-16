#!/usr/bin/env python3
"""Utilidades compartilhadas pelos parsers de fila do Skipper."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def git_blob_hash_bytes(data: bytes) -> str:
    """SHA-1 do objeto blob do Git, igual a `git hash-object` sem gravar no índice."""
    header = f"blob {len(data)}\0".encode("ascii")
    return hashlib.sha1(header + data).hexdigest()


def ordering_facts(priority_ids, units) -> list[dict]:
    """Fatos canônicos de ordem: IDs na prioridade, deps e gates ordenados."""
    by_id = {unit["id"]: unit for unit in units}
    return [
        {
            "id": ident,
            "depends_on": sorted(by_id[ident].get("depends_on") or []),
            "decision_gates": sorted(by_id[ident].get("decision_gates") or []),
        }
        for ident in priority_ids
    ]


def ordering_digest(facts) -> str:
    return hashlib.sha256(
        json.dumps(facts, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def ordering_digest_for(priority_ids, units) -> str:
    return ordering_digest(ordering_facts(priority_ids, units))


def default_ref(repo) -> str:
    """Ref padrão do parser: `[queue].ref` do `.skipper.toml` do repo.

    Sem adaptador, exige `--ref` explícito (não presume `origin/main`).
    """
    import sk_config

    try:
        config = sk_config.try_load(repo)
    except sk_config.ConfigError as exc:
        raise ValueError(f"não foi possível derivar o ref padrão: {exc}") from exc
    if config is None:
        raise ValueError(
            "informe --ref explicitamente: .skipper.toml ausente para derivar o ref padrão"
        )
    queue = config.get("queue") or {}
    ref = queue.get("ref")
    if not isinstance(ref, str):
        ref = ""
    return ref.strip()


def run_git(repo: Path, *args: str, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise ValueError(f"git {' '.join(args[:2])} falhou: {detail}")
    return proc.stdout


class RepoSource:
    """Lê arquivos de um ref Git congelado no SHA; `ref == ""` lê o diretório (testes)."""

    def __init__(self, repo, ref: str | None = None):
        self.repo = Path(repo).expanduser().resolve()
        if ref is None:
            ref = default_ref(self.repo)
        self.ref = "" if ref is None else str(ref)
        self.sha = ""
        if self.ref:
            self.sha = run_git(
                self.repo, "rev-parse", "--verify", f"{self.ref}^{{commit}}"
            ).strip()

    @property
    def env_repo(self) -> str:
        return str(self.repo)

    def _git_object(self) -> str:
        return self.sha or self.ref

    def exists(self, path: str) -> bool:
        if self.ref:
            proc = subprocess.run(
                ["git", "-C", str(self.repo), "cat-file", "-e", f"{self.sha}:{path}"],
                capture_output=True,
            )
            return proc.returncode == 0
        return (self.repo / path).exists()

    def read_optional(self, path: str) -> str | None:
        if not path:
            return None
        if self.ref:
            if not self.exists(path):
                return None
            return run_git(self.repo, "show", f"{self.sha}:{path}")
        target = self.repo / path
        if not target.is_file():
            return None
        return target.read_text(encoding="utf-8")

    def read(self, path: str) -> str:
        text = self.read_optional(path)
        if text is None:
            if self.ref:
                raise ValueError(f"arquivo não encontrado em {self.ref}: {path}")
            raise ValueError(f"arquivo não encontrado: {self.repo / path}")
        return text

    def list_dir(self, path: str) -> list[str]:
        if self.ref:
            if not self.exists(path):
                return []
            out = run_git(self.repo, "ls-tree", "--name-only", f"{self.sha}:{path}")
            return [name for name in out.splitlines() if name.strip()]
        folder = self.repo / path
        if not folder.is_dir():
            return []
        return sorted(item.name for item in folder.iterdir() if item.is_file())

    def list_tree(self, path: str) -> list[str]:
        if self.ref:
            out = run_git(
                self.repo, "ls-tree", "-r", "--name-only", self.sha, path
            )
            return [item for item in out.splitlines() if item.strip()]
        folder = self.repo / path
        if not folder.exists():
            return []
        if folder.is_file():
            return [path]
        return sorted(
            str(item.relative_to(self.repo)).replace("\\", "/")
            for item in folder.rglob("*")
            if item.is_file()
        )

    def blob_sha(self, path: str) -> str:
        if not self.ref:
            return ""
        out = run_git(self.repo, "ls-tree", self.sha, path).strip()
        if not out:
            return ""
        parts = out.split()
        return parts[2] if len(parts) >= 3 else ""
