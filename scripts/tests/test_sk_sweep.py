#!/usr/bin/env python3
"""`sk_sweep.py` contra um origin bare local, sem rede (gh falso só onde o teste precisa)."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_config
import sk_merge_lock
import sk_sweep
import sk_unit

FAKE_GH_MERGED = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
a = sys.argv[1:]
def opt(name):
    return a[a.index(name) + 1] if name in a else None
def head_sha(head):
    r = subprocess.run(["git", "--git-dir", os.environ["FAKE_GH_ORIGIN"], "rev-parse",
                        f"refs/heads/{head}"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None
if a[:2] == ["pr", "list"]:
    state, head, base = opt("--state"), opt("--head"), opt("--base")
    if state == "merged" and head:
        print(json.dumps([{"number": 1, "headRefOid": head_sha(head), "baseRefName": "main"}]))
    else:
        print(json.dumps([]))
else:
    sys.exit(2)
'''

FAKE_GH_STACKED = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
a = sys.argv[1:]
def opt(name):
    return a[a.index(name) + 1] if name in a else None
def head_sha(head):
    r = subprocess.run(["git", "--git-dir", os.environ["FAKE_GH_ORIGIN"], "rev-parse",
                        f"refs/heads/{head}"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None
if a[:2] == ["pr", "list"]:
    state, head, base = opt("--state"), opt("--head"), opt("--base")
    if state == "merged" and head:
        print(json.dumps([{"number": 1, "headRefOid": head_sha(head), "baseRefName": "main"}]))
    elif state == "open" and base:
        print(json.dumps([{"number": 2}]))
    else:
        print(json.dumps([]))
else:
    sys.exit(2)
'''

FAKE_GH_OPEN_HEAD = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
a = sys.argv[1:]
def opt(name):
    return a[a.index(name) + 1] if name in a else None
def head_sha(head):
    r = subprocess.run(["git", "--git-dir", os.environ["FAKE_GH_ORIGIN"], "rev-parse",
                        f"refs/heads/{head}"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None
if a[:2] == ["pr", "list"]:
    state, head = opt("--state"), opt("--head")
    if state == "merged" and head:
        print(json.dumps([{"number": 1, "headRefOid": head_sha(head), "baseRefName": "main"}]))
    elif state == "open" and head:
        print(json.dumps([{"number": 3}]))
    else:
        print(json.dumps([]))
else:
    sys.exit(2)
'''

FAKE_GH_BAD_JSON = r'''#!/usr/bin/env python3
print('{"unexpected": true}')
'''

FAKE_GH_FAIL = r'''#!/usr/bin/env python3
import sys
print("gh unavailable", file=sys.stderr)
sys.exit(1)
'''


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        sh(self.root, "git", "init", "-q", "--bare", "-b", "main", "origin.git")
        sh(self.root, "git", "clone", "-q", "origin.git", "demo")
        self.can = self.root / "demo"
        self.state_root = self.root / "state"
        self.state_root.mkdir()
        (self.can / ".skipper.toml").write_text(
            "[project]\n"
            'id = "demo"\n'
            "\n"
            "[paths]\n"
            f'state_root = "{self.state_root}"\n'
            "\n"
            "[branches]\n"
            'story = "feat/us-{num}-{slug}"\n'
            'bug = "fix/bug-{num}-{slug}"\n',
            encoding="utf-8",
        )
        (self.can / "README.md").write_text("demo\n")
        sh(self.can, "git", "add", "-A")
        sh(self.can, "git", "-c", "user.email=t@x", "-c", "user.name=t", "commit", "-q", "-m", "init")
        sh(self.can, "git", "push", "-q", "origin", "HEAD:main")
        sh(self.can, "git", "fetch", "-q", "origin", "main")
        sh(self.can, "git", "branch", "-q", "--set-upstream-to=origin/main", "main")
        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in ("SKIPPER_EXEC_ROOT", "ACHEI_EXEC_ROOT")
        }
        patcher = mock.patch.dict(os.environ, clean_env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Por padrão, nenhum teste chama o `gh` real do ambiente.
        self.fake_gh(FAKE_GH_FAIL)

    def fake_gh(self, body: str):
        bin_dir = self.root / "bin"
        bin_dir.mkdir(exist_ok=True)
        path = bin_dir / "gh"
        path.write_text(body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
        patcher = mock.patch.dict(os.environ, {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_ORIGIN": str(self.root / "origin.git"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def merge_branch(self, name: str, base: str = "main") -> str:
        """Cria `name` a partir de `base`, mescla com --no-ff e empurra tudo. Devolve o SHA do tip."""
        sh(self.can, "git", "checkout", "-q", "-b", name, base)
        path = self.can / (name.replace("/", "-") + ".txt")
        path.write_text("x\n")
        sh(self.can, "git", "add", "-A")
        sh(self.can, "git", "-c", "user.email=t@x", "-c", "user.name=t", "commit", "-q", "-m", f"feat: {name}")
        sh(self.can, "git", "push", "-q", "-u", "origin", name)
        tip = sh(self.can, "git", "rev-parse", name)
        sh(self.can, "git", "checkout", "-q", "main")
        sh(self.can, "git", "-c", "user.email=t@x", "-c", "user.name=t", "merge", "--no-ff", "-q",
           "-m", f"Merge pull request: {name}", name)
        sh(self.can, "git", "push", "-q", "origin", "main")
        return tip

    def open_branch(self, name: str, base: str = "main") -> str:
        """Cria `name` a partir de `base` sem mesclar (fica aberta/não mesclada)."""
        sh(self.can, "git", "checkout", "-q", "-b", name, base)
        path = self.can / (name.replace("/", "-") + ".txt")
        path.write_text("wip\n")
        sh(self.can, "git", "add", "-A")
        sh(self.can, "git", "-c", "user.email=t@x", "-c", "user.name=t", "commit", "-q", "-m", f"wip: {name}")
        sh(self.can, "git", "push", "-q", "-u", "origin", name)
        tip = sh(self.can, "git", "rev-parse", name)
        sh(self.can, "git", "checkout", "-q", "main")
        return tip

    def add_worktree(self, branch: str, run_id: str = "run1") -> Path:
        base = self.root / "demo-worktrees" / run_id
        base.mkdir(parents=True, exist_ok=True)
        path = base / branch.replace("/", "-")
        sh(self.can, "git", "worktree", "add", "-q", str(path), branch)
        return path

    def write_state(self, run_id: str, queue: list, *, worktrees_base=None, root=None, repo_override=None):
        base_root = Path(root) if root is not None else self.state_root
        run_dir = base_root / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        repo_info = (
            repo_override
            if repo_override is not None
            else {"canonical_dir": str(self.can), "worktrees_base": worktrees_base}
        )
        state = {
            "run_id": run_id,
            "status": "completed",
            "repo": repo_info,
            "queue": queue,
        }
        (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
        return run_dir

    def unit(self, unit_id, branch, *, status="merged", profile="standard",
             synced=True, worktree=None, platform=None):
        entry = {
            "id": unit_id, "status": status, "branch": branch,
            "documentation_synced": synced,
        }
        if profile is not None:
            entry["delivery_profile"] = profile
        if platform is not None:
            entry["platform"] = platform
        if worktree is not None:
            entry["worktree"] = str(worktree)
            entry["worktree_provenance"] = {
                "created_by": "open", "branch": branch, "worktree": str(worktree),
            }
        return entry

    def sweep(self, apply=False):
        return sk_sweep.sweep(str(self.can), apply=apply)

    def kept_reason(self, payload, kind, name):
        for item in payload["kept"]:
            if item["kind"] == kind and item["name"] == name:
                return item["reason"]
        return None


class RemovalTests(Base):
    def test_merged_branch_without_any_state_json_is_removed(self):
        self.merge_branch("feat/us-1-foo")
        plan = self.sweep(apply=False)
        self.assertEqual(plan["status"], "pending")
        names = {c["name"] for c in plan["candidates"]["local_branches"]}
        self.assertIn("feat/us-1-foo", names)

        applied = self.sweep(apply=True)
        self.assertEqual(applied["status"], "swept")
        self.assertEqual(applied["exit_code"], 0)
        branches = sh(self.can, "git", "branch", "--list", "feat/us-1-foo")
        self.assertEqual(branches, "")

    def test_second_run_is_idempotent_and_clean(self):
        self.fake_gh(FAKE_GH_MERGED)
        self.merge_branch("feat/us-1-foo")
        first = self.sweep(apply=True)
        self.assertEqual(first["status"], "swept")
        again = self.sweep(apply=True)
        self.assertEqual(again["status"], "clean")
        self.assertEqual(again["removed"], [])

    def test_cleanup_pending_regression_worktree_and_branches_removed_together(self):
        """Caso relatado: `merge` não conseguiu limpar (principal ocupado) e ficou pendente;
        `sweep --apply` resolve sozinho, sem depender de ninguém repetir `merge`."""
        self.merge_branch("feat/us-1-foo")
        wt = self.add_worktree("feat/us-1-foo")
        self.write_state("run1", [self.unit("US-1", "feat/us-1-foo", worktree=wt)],
                          worktrees_base=str(wt.parent))
        sh(self.can, "git", "checkout", "-q", "-b", "scratch")
        (self.can / "dirty.txt").write_text("oops\n")

        applied = self.sweep(apply=True)
        kinds = {(r["kind"], r.get("branch") or r.get("name")) for r in applied["removed"]}
        self.assertIn(("worktree", "feat/us-1-foo"), kinds)
        self.assertIn(("local_branch", "feat/us-1-foo"), kinds)
        self.assertFalse(wt.exists())
        self.assertEqual(sh(self.can, "git", "branch", "--show-current"), "scratch")

    def test_legacy_state_with_null_worktrees_base_uses_default_fallback(self):
        self.merge_branch("feat/us-1-foo")
        wt = self.add_worktree("feat/us-1-foo", run_id="run-legacy")
        self.write_state("run-legacy", [self.unit("US-1", "feat/us-1-foo", worktree=wt)],
                          worktrees_base=None)
        applied = self.sweep(apply=True)
        kinds = {(r["kind"], r.get("branch") or r.get("name")) for r in applied["removed"]}
        self.assertIn(("worktree", "feat/us-1-foo"), kinds)
        self.assertIn(("local_branch", "feat/us-1-foo"), kinds)
        self.assertFalse(wt.exists())

    def test_orphan_worktree_registry_is_pruned(self):
        self.merge_branch("feat/us-1-foo")
        wt = self.add_worktree("feat/us-1-foo")
        self.write_state("run1", [self.unit("US-1", "feat/us-1-foo", worktree=wt)],
                          worktrees_base=str(wt.parent))
        shutil.rmtree(wt)
        before = sh(self.can, "git", "worktree", "list", "--porcelain")
        self.assertIn("prunable", before)

        applied = self.sweep(apply=True)
        kinds = [r["kind"] for r in applied["removed"]]
        self.assertIn("worktree_orphan", kinds)
        after = sh(self.can, "git", "worktree", "list", "--porcelain")
        self.assertNotIn("prunable", after)

    def test_remote_deletion_requires_gh_confirmation_of_merged_pr(self):
        self.fake_gh(FAKE_GH_MERGED)
        self.merge_branch("feat/us-1-foo")
        sh(self.can, "git", "branch", "-D", "feat/us-1-foo")
        applied = self.sweep(apply=True)
        kinds = {(r["kind"], r["name"]) for r in applied["removed"]}
        self.assertIn(("remote_branch", "feat/us-1-foo"), kinds)

    def test_remote_deletion_refused_when_pr_as_base_is_open(self):
        self.fake_gh(FAKE_GH_STACKED)
        self.merge_branch("feat/us-1-foo")
        sh(self.can, "git", "branch", "-D", "feat/us-1-foo")
        applied = self.sweep(apply=True)
        self.assertEqual(self.kept_reason(applied, "remote_branch", "feat/us-1-foo"), "pr_unverified")
        self.assertEqual(applied["status"], "pending")
        self.assertTrue(applied["warnings"])

    def test_remote_deletion_refused_when_pr_as_head_is_open(self):
        self.fake_gh(FAKE_GH_OPEN_HEAD)
        self.merge_branch("feat/us-1-foo")
        sh(self.can, "git", "branch", "-D", "feat/us-1-foo")
        applied = self.sweep(apply=True)
        self.assertEqual(self.kept_reason(applied, "remote_branch", "feat/us-1-foo"), "pr_unverified")
        self.assertEqual(applied["status"], "pending")
        self.assertTrue(applied["warnings"])

    def test_remote_deletion_kept_when_gh_fails_or_returns_invalid_json(self):
        self.merge_branch("feat/us-1-foo")
        sh(self.can, "git", "branch", "-D", "feat/us-1-foo")
        for script in (FAKE_GH_FAIL, FAKE_GH_BAD_JSON):
            with self.subTest(script=script.splitlines()[1]):
                self.fake_gh(script)
                applied = self.sweep(apply=True)
                self.assertEqual(
                    self.kept_reason(applied, "remote_branch", "feat/us-1-foo"), "pr_unverified"
                )
                self.assertEqual(applied["status"], "pending")
                self.assertEqual(applied["exit_code"], 0)
                self.assertTrue(applied["warnings"])

    def test_upstream_restored_even_when_tracking_ref_was_pruned(self):
        self.merge_branch("feat/us-1-foo")
        # Apaga só a ref remota de tracking para simular `fetch --prune` após delete remoto.
        sh(self.can, "git", "config", "branch.feat/us-1-foo.remote", "origin")
        sh(self.can, "git", "config", "branch.feat/us-1-foo.merge", "refs/heads/ghost-ref")
        orig_git = sk_unit.git

        def refuse_branch_delete(cwd, *args):
            if args[:2] == ("branch", "-d"):
                return subprocess.CompletedProcess(["git", *args], 1, "", "refused")
            return orig_git(cwd, *args)

        with mock.patch.object(sk_unit, "git", side_effect=refuse_branch_delete):
            applied = self.sweep(apply=True)
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "delete_refused")
        self.assertEqual(sh(self.can, "git", "config", "--get", "branch.feat/us-1-foo.remote"), "origin")
        self.assertEqual(
            sh(self.can, "git", "config", "--get", "branch.feat/us-1-foo.merge"),
            "refs/heads/ghost-ref",
        )


class FailClosedTests(Base):
    def test_unmerged_branch_with_clean_owned_worktree_is_never_removed(self):
        self.open_branch("feat/us-1-foo")
        wt = self.add_worktree("feat/us-1-foo")
        self.write_state("run1", [self.unit("US-1", "feat/us-1-foo", status="merged", worktree=wt)],
                          worktrees_base=str(wt.parent))
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "worktree", "feat/us-1-foo"), "not_merged")
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "in_use")
        self.assertTrue(wt.exists())

    def test_unmerged_orphan_worktree_is_not_pruned(self):
        self.open_branch("feat/us-1-foo")
        wt = self.add_worktree("feat/us-1-foo")
        self.write_state("run1", [self.unit("US-1", "feat/us-1-foo", status="merged", worktree=wt)],
                          worktrees_base=str(wt.parent))
        shutil.rmtree(wt)
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "worktree", "feat/us-1-foo"), "not_merged")
        self.assertIn("prunable", sh(self.can, "git", "worktree", "list", "--porcelain"))

    def test_android_profile_is_never_removed_even_merged_and_clean(self):
        self.merge_branch("feat/us-1-foo")
        wt = self.add_worktree("feat/us-1-foo")
        self.write_state(
            "run1",
            [self.unit("US-1", "feat/us-1-foo", profile="android_candidate", worktree=wt)],
            worktrees_base=str(wt.parent),
        )
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "android_preserved")
        self.assertTrue(wt.exists())

    def test_legacy_android_unit_without_delivery_profile_is_preserved(self):
        self.merge_branch("feat/us-1-foo")
        wt = self.add_worktree("feat/us-1-foo")
        self.write_state(
            "run1",
            [self.unit("US-1", "feat/us-1-foo", profile=None, platform="Android", worktree=wt)],
            worktrees_base=str(wt.parent),
        )
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "worktree", "feat/us-1-foo"), "android_preserved")
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "android_preserved")
        self.assertTrue(wt.exists())

    def test_unknown_profile_is_preserved(self):
        self.merge_branch("feat/us-1-foo")
        self.write_state("run1", [self.unit("US-1", "feat/us-1-foo", profile="future_profile")])
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "unknown_profile")

    def test_docs_sync_pending_keeps_merged_unit(self):
        self.merge_branch("feat/us-1-foo")
        self.write_state("run1", [self.unit("US-1", "feat/us-1-foo", synced=False)])
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "docs_sync_pending")

    def test_active_unit_is_never_touched(self):
        self.open_branch("feat/us-1-foo")
        self.write_state("run1", [self.unit("US-1", "feat/us-1-foo", status="in_progress")])
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "active_run")

    def test_skipper_exec_root_env_is_scanned(self):
        env_root = self.root / "env-state"
        env_root.mkdir()
        self.merge_branch("feat/us-1-foo")
        self.write_state(
            "run-env",
            [self.unit("US-1", "feat/us-1-foo", profile="android_candidate")],
            root=env_root,
        )
        with mock.patch.dict(os.environ, {"SKIPPER_EXEC_ROOT": str(env_root)}):
            applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "android_preserved")

    def test_legacy_state_roots_are_scanned(self):
        legacy_root = self.root / "legacy-state"
        legacy_root.mkdir()
        (self.can / ".skipper.toml").write_text(
            self.can.joinpath(".skipper.toml").read_text(encoding="utf-8")
            + f'\nlegacy_state_roots = ["{legacy_root}"]\n'
            if "legacy_state_roots" not in self.can.joinpath(".skipper.toml").read_text(encoding="utf-8")
            else self.can.joinpath(".skipper.toml").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        # Garante que legacy_state_roots fique sob [paths]
        (self.can / ".skipper.toml").write_text(
            "[project]\n"
            'id = "demo"\n\n'
            "[paths]\n"
            f'state_root = "{self.state_root}"\n'
            f'legacy_state_roots = ["{legacy_root}"]\n\n'
            "[branches]\n"
            'story = "feat/us-{num}-{slug}"\n'
            'bug = "fix/bug-{num}-{slug}"\n',
            encoding="utf-8",
        )
        self.merge_branch("feat/us-1-foo")
        self.write_state(
            "run-old",
            [self.unit("US-1", "feat/us-1-foo", profile="android_candidate")],
            root=legacy_root,
        )
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "android_preserved")

    def test_out_of_scope_branch_is_never_touched_even_if_merged(self):
        self.merge_branch("totally-unrelated-name")
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(
            self.kept_reason(applied, "local_branch", "totally-unrelated-name"), "out_of_scope"
        )

    def test_branch_pattern_with_only_slug_does_not_identify_scope(self):
        (self.can / ".skipper.toml").write_text(
            self.can.joinpath(".skipper.toml").read_text(encoding="utf-8")
            .replace('story = "feat/us-{num}-{slug}"', 'story = "feat/{slug}"')
        )
        self.merge_branch("feat/anything-goes")
        applied = self.sweep(apply=True)
        self.assertEqual(
            self.kept_reason(applied, "local_branch", "feat/anything-goes"), "out_of_scope"
        )

    def test_unmerged_branch_is_never_touched(self):
        self.open_branch("feat/us-1-foo")
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "not_merged")

    def test_fast_forward_merge_has_no_merge_proof_and_is_kept(self):
        sh(self.can, "git", "checkout", "-q", "-b", "feat/us-1-foo")
        (self.can / "x.txt").write_text("x\n")
        sh(self.can, "git", "add", "-A")
        sh(self.can, "git", "-c", "user.email=t@x", "-c", "user.name=t", "commit", "-q", "-m", "feat")
        sh(self.can, "git", "push", "-q", "-u", "origin", "feat/us-1-foo")
        sh(self.can, "git", "checkout", "-q", "main")
        sh(self.can, "git", "merge", "--ff-only", "-q", "feat/us-1-foo")
        sh(self.can, "git", "push", "-q", "origin", "main")
        applied = self.sweep(apply=True)
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "not_merged")

    def test_current_branch_of_canonical_is_never_removed(self):
        self.merge_branch("feat/us-1-foo")
        sh(self.can, "git", "checkout", "-q", "feat/us-1-foo")
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "in_use")

    def test_manually_created_worktree_without_provenance_is_never_removed(self):
        self.merge_branch("feat/us-1-foo")
        wt = self.add_worktree("feat/us-1-foo")
        self.write_state("run1", [{
            "id": "US-1", "status": "merged", "branch": "feat/us-1-foo",
            "delivery_profile": "standard", "documentation_synced": True,
            "worktree": str(wt),
        }], worktrees_base=str(wt.parent))
        applied = self.sweep(apply=True)
        self.assertEqual(self.kept_reason(applied, "worktree", "feat/us-1-foo"), "not_owned")
        self.assertTrue(wt.exists())
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "in_use")

    def test_dirty_worktree_is_never_removed(self):
        self.merge_branch("feat/us-1-foo")
        wt = self.add_worktree("feat/us-1-foo")
        self.write_state("run1", [self.unit("US-1", "feat/us-1-foo", worktree=wt)],
                          worktrees_base=str(wt.parent))
        (wt / "scratch.txt").write_text("uncommitted\n")
        applied = self.sweep(apply=True)
        self.assertEqual(self.kept_reason(applied, "worktree", "feat/us-1-foo"), "dirty")
        self.assertTrue(wt.exists())
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "in_use")

    def test_corrupted_state_json_blocks_the_whole_sweep(self):
        self.merge_branch("feat/us-1-foo")
        run_dir = self.state_root / "broken"
        run_dir.mkdir()
        (run_dir / "state.json").write_text("{not json", encoding="utf-8")
        applied = self.sweep(apply=True)
        self.assertEqual(applied["status"], "blocked")
        self.assertEqual(applied["exit_code"], 1)
        self.assertEqual(applied["removed"], [])
        self.assertNotEqual(sh(self.can, "git", "branch", "--list", "feat/us-1-foo"), "")

    def test_broken_symlink_missing_canonical_and_invalid_queue_block_sweep(self):
        self.merge_branch("feat/us-1-foo")
        # 1. symlink quebrado
        bad_sym = self.state_root / "sym-run"
        bad_sym.mkdir()
        (bad_sym / "state.json").symlink_to(self.root / "does-not-exist.json")
        applied = self.sweep(apply=True)
        self.assertEqual(applied["status"], "blocked")
        shutil.rmtree(bad_sym)

        # 2. repo.canonical_dir ausente
        self.write_state("no-can", [], repo_override={"worktrees_base": None})
        applied = self.sweep(apply=True)
        self.assertEqual(applied["status"], "blocked")
        shutil.rmtree(self.state_root / "no-can")

        # 3. queue inválida (não lista)
        run_q = self.state_root / "bad-queue"
        run_q.mkdir()
        (run_q / "state.json").write_text(json.dumps({
            "repo": {"canonical_dir": str(self.can)},
            "queue": 5,
        }), encoding="utf-8")
        applied = self.sweep(apply=True)
        self.assertEqual(applied["status"], "blocked")
        self.assertNotEqual(sh(self.can, "git", "branch", "--list", "feat/us-1-foo"), "")

    def test_state_json_from_a_different_repository_is_ignored(self):
        self.merge_branch("feat/us-1-foo")
        other_repo = self.root / "not-this-repo"
        self.write_state("run1", [self.unit("US-1", "feat/us-1-foo", status="in_progress")])
        state_path = self.state_root / "run1" / "state.json"
        data = json.loads(state_path.read_text(encoding="utf-8"))
        data["repo"]["canonical_dir"] = str(other_repo)
        state_path.write_text(json.dumps(data), encoding="utf-8")
        applied = self.sweep(apply=True)
        kinds = {(r["kind"], r.get("name")) for r in applied["removed"]}
        self.assertIn(("local_branch", "feat/us-1-foo"), kinds)

    def test_multiple_state_records_keep_most_restrictive_protection(self):
        self.merge_branch("feat/us-1-foo")
        wt = self.add_worktree("feat/us-1-foo")
        self.write_state(
            "run1",
            [self.unit("US-1", "feat/us-1-foo", profile="android_candidate", worktree=wt)],
            worktrees_base=str(wt.parent),
        )
        self.write_state(
            "run2",
            [self.unit("US-1", "feat/us-1-foo", profile="standard", status="merged")],
            worktrees_base=str(wt.parent),
        )
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "android_preserved")
        self.assertTrue(wt.exists())

    def test_multiple_state_records_keep_active_run_over_merged(self):
        self.merge_branch("feat/us-1-foo")
        self.write_state("run1", [self.unit("US-1", "feat/us-1-foo", status="in_progress")])
        self.write_state("run2", [self.unit("US-1", "feat/us-1-foo", status="merged")])
        applied = self.sweep(apply=True)
        self.assertEqual(applied["removed"], [])
        self.assertEqual(self.kept_reason(applied, "local_branch", "feat/us-1-foo"), "active_run")

    def test_no_force_or_dash_capital_d_flag_is_ever_used(self):
        import ast
        import inspect
        import re
        source = inspect.getsource(sk_sweep)
        module_doc = ast.get_docstring(ast.parse(source), clean=False) or ""
        code_only = source.replace(module_doc, "", 1)
        for line in code_only.splitlines():
            sanitized = re.sub(r"--force-with-lease(?:=\S+)?", "", line)
            self.assertNotIn("--force", sanitized, line)
            self.assertNotRegex(sanitized, r'"-D"', line)

    def test_non_blocking_lock_releases_first_lock_when_second_is_busy(self):
        cfg = sk_config.default_sections()
        cfg["locks"]["merge"] = "primary.lock"
        cfg["locks"]["merge_legacy"] = ["legacy.lock"]
        common = Path(sh(self.can, "git", "rev-parse", "--path-format=absolute", "--git-common-dir"))
        holder = subprocess.Popen(
            [sys.executable, "-B", "-c",
             "import fcntl, sys, time\n"
             "f = open(sys.argv[1], 'a+')\n"
             "fcntl.flock(f.fileno(), fcntl.LOCK_EX)\n"
             "print('locked', flush=True)\n"
             "time.sleep(10)",
             str(common / "legacy.lock")],
            stdout=subprocess.PIPE, text=True,
        )
        self.addCleanup(holder.stdout.close)
        self.addCleanup(lambda: holder.kill() if holder.poll() is None else None)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            with self.assertRaises(sk_merge_lock.LockBusy):
                with sk_merge_lock.repository_lock(self.can, config=cfg, blocking=False):
                    self.fail("não deveria adquirir lock quando legacy está ocupado")
            # Se o primeiro lock foi liberado no unwind, conseguimos travá-lo sem bloquear.
            import fcntl
            with open(common / "primary.lock", "a+") as check:
                fcntl.flock(check.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            holder.terminate()
            holder.wait(timeout=10)


class CliTests(Base):
    def test_busy_lock_returns_status_busy_without_removing_anything(self):
        self.merge_branch("feat/us-1-foo")
        holder = subprocess.Popen(
            [sys.executable, "-B", "-c",
             "import sys, time; sys.path.insert(0, sys.argv[1]); import sk_merge_lock\n"
             "with sk_merge_lock.repository_lock(sys.argv[2]):\n"
             " print('locked', flush=True); time.sleep(10)",
             str(Path(sk_unit.__file__).parent), str(self.can)],
            stdout=subprocess.PIPE, text=True,
        )
        self.addCleanup(holder.stdout.close)
        self.addCleanup(lambda: holder.kill() if holder.poll() is None else None)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            proc = subprocess.run(
                [sys.executable, "-B", str(Path(sk_sweep.__file__)), "--repo", str(self.can),
                 "--apply", "--json"],
                text=True, capture_output=True, timeout=10,
            )
        finally:
            holder.terminate()
            holder.wait(timeout=10)
        out = json.loads(proc.stdout)
        self.assertEqual(out["status"], "busy")
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(out["removed"], [])

    def test_missing_adapter_is_usage_error_exit_2_with_json_envelope(self):
        proc = subprocess.run(
            [sys.executable, "-B", str(Path(sk_sweep.__file__)), "--repo", str(self.root), "--json"],
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 2)
        err = json.loads(proc.stdout)
        self.assertEqual(err["command"], "sweep")
        self.assertEqual(err["exit_code"], 2)
        self.assertFalse(err["ok"])

    def test_plan_then_apply_via_cli_json(self):
        self.merge_branch("feat/us-1-foo")
        plan = subprocess.run(
            [sys.executable, "-B", str(Path(sk_sweep.__file__)), "--repo", str(self.can), "--json"],
            text=True, capture_output=True, timeout=10, check=True,
        )
        self.assertEqual(json.loads(plan.stdout)["status"], "pending")
        self.assertNotEqual(sh(self.can, "git", "branch", "--list", "feat/us-1-foo"), "")

        applied = subprocess.run(
            [sys.executable, "-B", str(Path(sk_sweep.__file__)), "--repo", str(self.can),
             "--apply", "--json"],
            text=True, capture_output=True, timeout=10, check=True,
        )
        self.assertEqual(json.loads(applied.stdout)["status"], "swept")

    def test_doctor_sweep_plan_apply_human_and_usage_error_json(self):
        doctor = Path(sk_sweep.__file__).parent / "sk_doctor.py"
        bad = subprocess.run(
            [sys.executable, "-B", str(doctor), "sweep", "--repo", str(self.root), "--json"],
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(bad.returncode, 2)
        err = json.loads(bad.stdout)
        self.assertEqual(err["command"], "sweep")
        self.assertEqual(err["exit_code"], 2)
        self.assertFalse(err["ok"])
        self.assertIn("sk_doctor:", bad.stderr)

        self.merge_branch("feat/us-1-foo")
        human = subprocess.run(
            [sys.executable, "-B", str(doctor), "sweep", "--repo", str(self.can)],
            text=True, capture_output=True, timeout=10, check=True,
        )
        self.assertIn("pending (plano)", human.stdout)
        self.assertNotEqual(sh(self.can, "git", "branch", "--list", "feat/us-1-foo"), "")

        applied = subprocess.run(
            [sys.executable, "-B", str(doctor), "sweep", "--repo", str(self.can), "--apply", "--json"],
            text=True, capture_output=True, timeout=10, check=True,
        )
        self.assertEqual(json.loads(applied.stdout)["status"], "swept")
        self.assertEqual(sh(self.can, "git", "branch", "--list", "feat/us-1-foo"), "")


if __name__ == "__main__":
    unittest.main()
