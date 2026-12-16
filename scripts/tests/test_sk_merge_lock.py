#!/usr/bin/env python3
"""Coordenação entre processos/runs e worktrees, sem GitHub real."""
try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sk_merge_lock
from test_sk_unit import Base, sh

CHILD = '''import sys
sys.path.insert(0, sys.argv[1])
from sk_merge_lock import repository_lock
with repository_lock(sys.argv[2]) as path:
    print(path, flush=True)
'''


class RepositoryLockTests(unittest.TestCase):
    def test_worktrees_and_different_runs_share_lock_but_unrelated_repository_does_not(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("repo", "other"):
                sh(root, "git", "init", "-q", root / name)
            repo = root / "repo"
            sh(repo, "git", "config", "user.name", "Fixture")
            sh(repo, "git", "config", "user.email", "fixture@example.invalid")
            sh(repo, "git", "commit", "--allow-empty", "-qm", "init")
            wt = root / "worktree"
            sh(repo, "git", "worktree", "add", "-qb", "feature", wt)
            argv = [sys.executable, "-B", "-c", CHILD, str(Path(sk_merge_lock.__file__).parent)]
            with sk_merge_lock.repository_lock(repo) as path:
                blocked = subprocess.Popen([*argv, str(wt)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.addCleanup(lambda: blocked.kill() if blocked.poll() is None else None)
                # A different repository finishes while this repository is locked.
                other = subprocess.run([*argv, str(root / "other")], text=True, capture_output=True, timeout=10)
                self.assertEqual(other.returncode, 0, other.stderr)
                self.assertIsNone(blocked.poll())
            output, errors = blocked.communicate(timeout=10)
            self.assertEqual(blocked.returncode, 0, errors)
            self.assertEqual(Path(output.strip()), path)
            # Process death releases the OS lock; no stale directory/owner recovery is needed.
            holder = subprocess.Popen([sys.executable, "-B", "-c",
                'import sys,time;sys.path.insert(0,sys.argv[1]);from sk_merge_lock import repository_lock\n'
                'with repository_lock(sys.argv[2]):\n print("locked",flush=True);time.sleep(60)',
                str(Path(sk_merge_lock.__file__).parent), str(repo)], stdout=subprocess.PIPE, text=True)
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            holder.terminate()
            holder.wait(timeout=10)
            holder.stdout.close()
            recovered = subprocess.run([*argv, str(wt)], text=True, capture_output=True, timeout=10)
            self.assertEqual(recovered.returncode, 0, recovered.stderr)


class MergeWrapperTests(Base):
    def wrapper(self, wt, head):
        return subprocess.run([sys.executable, "-B", str(Path(sk_merge_lock.__file__)), "--repo", wt, "--",
                               "gh", "pr", "merge", "1", "--merge", "--match-head-commit", head],
                              text=True, capture_output=True)

    def test_wrapper_merges_with_exact_head_on_free_repository(self):
        wt = self.prready()
        result = self.wrapper(wt, sh(wt, "git", "rev-parse", "HEAD"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.root / "gh.json").read_text())[0]["state"], "MERGED")

    def test_wrapper_blocks_stale_base_before_remote_side_effect(self):
        wt = self.prready()
        self.advance_main()
        result = self.wrapper(wt, sh(wt, "git", "rev-parse", "HEAD"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads((self.root / "gh.json").read_text())[0]["state"], "OPEN")

    def test_legacy_contention_blocks_after_new_lock_is_acquired(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sh(root, "git", "init", "-q", root / "repo")
            repo = root / "repo"
            (repo / ".skipper.toml").write_text(
                '[project]\nid = "demo"\n\n'
                '[locks]\nmerge = "new-merge.lock"\n'
                'merge_legacy = ["legacy-a.lock", "legacy-b.lock"]\n',
                encoding="utf-8",
            )
            scripts = str(Path(sk_merge_lock.__file__).parent)
            trylock = (
                "import fcntl, sys\n"
                "handle = open(sys.argv[1], 'a+')\n"
                "try:\n"
                "    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                "except BlockingIOError:\n"
                "    sys.exit(7)\n"
                "handle.close()\n"
            )
            holder_script = (
                "import fcntl, sys\n"
                "handle = open(sys.argv[1], 'a+')\n"
                "fcntl.flock(handle.fileno(), fcntl.LOCK_EX)\n"
                "print('locked', flush=True)\n"
                "sys.stdin.read()\n"
            )
            contender_script = (
                "import sys\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "from sk_merge_lock import repository_lock\n"
                "with repository_lock(sys.argv[2]) as path:\n"
                "    print(path, flush=True)\n"
            )
            def trylock_code(path):
                return subprocess.run(
                    [sys.executable, "-B", "-c", trylock, str(path)],
                    capture_output=True, text=True, timeout=10,
                ).returncode

            git_dir = repo.resolve() / ".git"
            holder = subprocess.Popen(
                [sys.executable, "-B", "-c", holder_script, str(git_dir / "legacy-a.lock")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            )
            contender = None
            try:
                self.assertEqual(holder.stdout.readline().strip(), "locked")
                contender = subprocess.Popen(
                    [sys.executable, "-B", "-c", contender_script, scripts, str(repo)],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if trylock_code(git_dir / "new-merge.lock") == 7:
                        break
                    time.sleep(0.02)
                else:
                    self.fail("a trava nova não foi adquirida antes da legada")
                self.assertIsNone(contender.poll())
                self.assertEqual(trylock_code(git_dir / "legacy-a.lock"), 7)
                self.assertEqual(trylock_code(git_dir / "legacy-b.lock"), 0)
                holder.stdin.close()
                holder.wait(timeout=5)
                output, errors = contender.communicate(timeout=10)
                self.assertEqual(contender.returncode, 0, errors)
                self.assertEqual(Path(output.strip()), git_dir / "new-merge.lock")
            finally:
                if contender is not None and contender.poll() is None:
                    contender.kill()
                    contender.wait(timeout=5)
                if holder.poll() is None:
                    holder.kill()
                    holder.wait(timeout=5)
                if holder.stdin and not holder.stdin.closed:
                    holder.stdin.close()
            self.assertEqual(trylock_code(git_dir / "new-merge.lock"), 0)
            self.assertEqual(trylock_code(git_dir / "legacy-a.lock"), 0)
            self.assertEqual(trylock_code(git_dir / "legacy-b.lock"), 0)

    def test_duplicate_lock_by_resolved_path_does_not_deadlock(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            sh(root, "git", "init", "-q", root / "repo")
            repo = root / "repo"
            (repo / ".skipper.toml").write_text(
                '[project]\nid = "demo"\n\n'
                '[locks]\nmerge = "same.lock"\n'
                'merge_legacy = ["alias.lock"]\n',
                encoding="utf-8",
            )
            alias = repo / ".git" / "alias.lock"
            alias.symlink_to("same.lock")
            with sk_merge_lock.repository_lock(repo) as path:
                self.assertEqual(path, repo.resolve() / ".git" / "same.lock")
                self.assertTrue(path.is_file())

    def test_wrapper_refuses_wrong_pr_base_or_head_before_merge(self):
        wt = self.prready()
        head = sh(wt, "git", "rev-parse", "HEAD")
        path = self.root / "gh.json"
        original = json.loads(path.read_text())
        for field, value in (("baseRefName", "develop"), ("headRefOid", "f" * 40), ("state", "CLOSED")):
            with self.subTest(field=field):
                db = json.loads(json.dumps(original))
                db[0][field] = value
                path.write_text(json.dumps(db))
                result = self.wrapper(wt, head)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertNotEqual(json.loads(path.read_text())[0]["state"], "MERGED")

    def test_ios_and_android_unit_merges_use_the_shared_repository_lock(self):
        import sk_unit
        from unittest import mock
        original = sk_merge_lock.repository_lock
        seen = []
        from contextlib import contextmanager
        @contextmanager
        def trace(repo):
            seen.append(repo)
            with original(repo):
                yield
        self.prready()
        with mock.patch.object(sk_unit.sk_merge_lock, "repository_lock", trace):
            self.ok("merge")
        self.assertEqual(seen, [str(self.can)])
