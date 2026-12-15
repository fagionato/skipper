"""Apoio sintético aos testes dos parsers de fila (fixtures em scripts/tests/fixtures/queues)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "queues"


def run_script(name, *args, cwd=None, env=None):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / name), *[str(arg) for arg in args]],
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
    )


def git(repo, *args, check=True):
    proc = subprocess.run(
        ["git", "-C", str(repo), *map(str, args)],
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {args} falhou: {proc.stderr}")
    return proc.stdout.strip()


def copy_fixture(parser_name, dest):
    source = FIXTURES / parser_name
    target = Path(dest)
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)
    return target


def git_repo_from_fixture(parser_name, tmp, default_ref=None):
    repo = copy_fixture(parser_name, Path(tmp) / "repo")
    if default_ref is not None:
        config = repo / ".skipper.toml"
        text = config.read_text(encoding="utf-8")
        text = text.replace('ref = ""', f'ref = "{default_ref}"')
        config.write_text(text, encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.invalid")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "fixture sintética")
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def commit_all(repo, message="fixture sintética"):
    git(repo, "add", ".")
    git(repo, "commit", "-qm", message)


def resolve_cli(repo, *selector, config=None, ref=None, cwd=None):
    args = ["resolve", "--repo", str(repo)]
    if config is not None:
        args += ["--config", str(config)]
    if ref is not None:
        args += ["--ref", ref]
    args += [str(item) for item in selector]
    proc = run_script("sk_queue.py", *args, cwd=cwd)
    if proc.returncode != 0:
        raise AssertionError(
            f"sk_queue resolve falhou ({proc.returncode}): {proc.stderr}"
        )
    return json.loads(proc.stdout)


def write_file(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path
