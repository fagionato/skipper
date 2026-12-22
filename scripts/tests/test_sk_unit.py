#!/usr/bin/env python3
"""Subcomandos de `sk_unit.py` contra um origin bare local, com `gh` e `make` falsos no PATH (sem rede)."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import errno
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_notify_events
import sk_state
import sk_unit

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, subprocess, sys, tempfile
db_path = os.environ["FAKE_GH_DB"]
db = json.load(open(db_path)) if os.path.exists(db_path) else []
a = sys.argv[1:]
main = os.environ.get("FAKE_GH_MAIN", "main")
def save(): json.dump(db, open(db_path, "w"))
def opt(name): return a[a.index(name) + 1] if name in a else None
def head_sha(p):
    if p.get("headRefOid"):
        return p["headRefOid"]
    r = subprocess.run(["git", "--git-dir", os.environ["FAKE_GH_ORIGIN"], "rev-parse",
                        f"refs/heads/{p['headRefName']}"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None
if a[:2] == ["repo", "view"]:
    print(json.dumps({"id": "R_fixture", "nameWithOwner": "test/demo", "url": "https://example.test/test/demo"}))
elif a[:1] == ["api"]:
    if a[1].endswith("/protection"):
        print("branch protection unavailable on Free private repository", file=sys.stderr); sys.exit(1)
    else:
        p = next(p for p in db if p["number"] == int(a[1].split("/")[-1]))
        base_name = p.get("baseRefName", main)
        git_dir = ["git", "--git-dir", os.environ["FAKE_GH_ORIGIN"], "rev-parse"]
        head_oid = p.get("headRefOid")
        base_sha = None
        if not head_oid:
            both = subprocess.run(git_dir + [base_name, f"refs/heads/{p['headRefName']}"],
                                  capture_output=True, text=True)
            if both.returncode == 0 and len(both.stdout.splitlines()) == 2:
                base_sha, head_oid = both.stdout.splitlines()
        if base_sha is None:
            check = subprocess.run(git_dir + [base_name], capture_output=True, text=True)
            if check.returncode:
                check = subprocess.run(git_dir + [main], capture_output=True, text=True)
            base_sha = check.stdout.strip()
        print(json.dumps({"number": p["number"], "node_id": p.get("node_id", "PR_" + str(p["number"])),
              "state": p["state"].lower(), "merged": p["state"] == "MERGED", "merged_at": p["mergedAt"],
              "merge_commit_sha": p.get("merge_commit_sha"),
              "base": {"ref": p.get("baseRefName", main), "sha": base_sha,
                       "repo": {"node_id": p.get("baseRepoId", "R_fixture"), "full_name": "test/demo"}},
              "head": {"ref": p["headRefName"], "sha": head_oid or head_sha(p),
                       "repo": {"node_id": p.get("headRepoId", "R_fixture"), "full_name": "test/demo"}}}))
elif a[:2] == ["pr", "list"]:
    head = opt("--head")
    print(json.dumps([{"number": p["number"], "url": p["url"], "headRefName": p["headRefName"]}
                      for p in db if p["headRefName"] == head and p["state"] == "OPEN"]))
elif a[:2] == ["pr", "create"]:
    n = len(db) + 1
    db.append({"number": n, "url": f"https://example.test/pr/{n}", "headRefName": opt("--head"),
               "baseRefName": opt("--base") or main, "state": "OPEN", "mergedAt": None,
               "mergeable": "MERGEABLE", "title": opt("--title")})
    save(); print(db[-1]["url"])
elif a[:2] == ["pr", "edit"]:
    p = next(p for p in db if p["number"] == int(a[2]))
    p["body"] = open(opt("--body-file")).read()
    save()
elif a[:2] == ["pr", "view"]:
    p = next(p for p in db if p["number"] == int(a[2]))
    print(json.dumps({"state": p["state"], "mergedAt": p["mergedAt"],
                      "mergeable": p["mergeable"], "headRefName": p["headRefName"],
                      "baseRefName": p.get("baseRefName", main),
                      "headRefOid": head_sha(p), "mergeCommit": {"oid": p.get("merge_commit_sha")}}))
elif a[:2] == ["pr", "merge"]:
    p = next(p for p in db if p["number"] == int(a[2]))
    if p["mergeable"] != "MERGEABLE":
        print("not mergeable", file=sys.stderr); sys.exit(1)
    actual = head_sha(p)
    matched = opt("--match-head-commit")
    if matched and matched != actual:
        print("head changed", file=sys.stderr); sys.exit(1)
    base_name = p.get("baseRefName", main)
    subprocess.check_output(["git", "--git-dir", os.environ["FAKE_GH_ORIGIN"], "rev-parse", base_name], text=True).strip()
    p["headRefOid"] = actual
    tmp = tempfile.mkdtemp()
    env = dict(os.environ, GIT_AUTHOR_NAME="gh", GIT_AUTHOR_EMAIL="g@x", GIT_COMMITTER_NAME="gh", GIT_COMMITTER_EMAIL="g@x")
    for cmd in (["clone", "-q", os.environ["FAKE_GH_ORIGIN"], tmp + "/c"],):
        subprocess.run(["git", *cmd], check=True, env=env)
    for cmd in (["fetch", "-q", "origin", p["headRefName"]],
                ["merge", "--no-ff", "-q", "-m", "Merge pull request", "FETCH_HEAD"],
                ["push", "-q", "origin", f"HEAD:{base_name}"]):
        subprocess.run(["git", "-C", tmp + "/c", *cmd], check=True, env=env)
    p["merge_commit_sha"] = subprocess.check_output(["git", "-C", tmp + "/c", "rev-parse", "HEAD"], text=True).strip()
    p["state"], p["mergedAt"] = "MERGED", "2026-01-01T00:00:00Z"
    save()
else:
    sys.exit(2)
'''

FAKE_MAKE = r'''#!/bin/sh
if [ "$FAKE_MAKE_FAIL" = "$1" ]; then echo "erro simulado em $1"; exit 2; fi
if [ "$1" = "gen" ]; then mkdir -p Demo.xcodeproj; fi
echo "make $1 ok"
'''


def sh(cwd, *cmd):
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

class UnitIdTests(unittest.TestCase):
    def test_aceita_ids_de_qualquer_parser(self):
        for uid in ("US-1", "BUG-042", "CC-SPIKE-003", "CC-US-029", "TASK-7"):
            self.assertTrue(sk_unit.UNIT_RE.match(uid), uid)

    def test_recusa_ids_malformados(self):
        for uid in ("", "123", "US", "US-", "-US-1", "US--1", "US-1-", "us 1", "US-A"):
            self.assertFalse(sk_unit.UNIT_RE.match(uid), uid)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(os.path.realpath(self.tmp.name))
        self.root = root
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name, body in (("gh", FAKE_GH), ("make", FAKE_MAKE)):
            path = bin_dir / name
            path.write_text(body)
            path.chmod(path.stat().st_mode | stat.S_IEXEC)
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_DB": str(root / "gh.json"), "FAKE_GH_ORIGIN": str(root / "origin.git"),
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@x", "FAKE_MAKE_FAIL": "",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        notes = mock.patch.object(sk_state, "notify")
        self.notify = notes.start()
        self.addCleanup(notes.stop)
        # Caminho de notificação dos testes: chama o `sk_state.notify` mockado
        # (o fail-safe de `tests/__init__.py` desliga o envio real).
        sender = mock.patch.object(
            sk_notify_events,
            "send_notification",
            side_effect=lambda run_dir, tag, message: sk_state.notify(run_dir, tag, message),
        )
        sender.start()
        self.addCleanup(sender.stop)

        sh(root, "git", "init", "-q", "--bare", "-b", "main", "origin.git")
        sh(root, "git", "clone", "-q", "origin.git", "demo")
        self.can = root / "demo"
        (self.can / ".gitignore").write_text("*.xcodeproj/\nbuild/\n/android/gradlew\n")
        fixture = Path(__file__).resolve().parent / "fixtures" / "ios-android.skipper.toml"
        (self.can / ".skipper.toml").write_text(fixture.read_text(encoding="utf-8"), encoding="utf-8")
        (self.can / "README.md").write_text("demo\n")
        sh(self.can, "git", "add", "-A")
        sh(self.can, "git", "commit", "-q", "-m", "init")
        sh(self.can, "git", "push", "-q", "origin", "HEAD:main")
        sh(self.can, "git", "fetch", "-q", "origin", "main")
        sh(self.can, "git", "branch", "-q", "--set-upstream-to=origin/main", "main")

        self.run_dir = root / "run"
        self.run_dir.mkdir()
        queue = sk_state.queue_from_resolved([
            {"id": "US-001", "title": "Título Legal"}, {"id": "US-002", "title": "Outra"},
            {"id": "BUG-010", "title": "Crash ao tocar"}])
        state = {"status": "running", "scope": {"kind": "us"}, "current_us": None, "queue": queue,
                 "repo": {"canonical_dir": str(self.can), "worktrees_base": str(root / "wts" / "run")}}
        sk_state.save_state(self.run_dir, state)

    # --- utilidades
    def sk_state_cmd(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.object(sys, "argv", ["sk_state.py", *argv]):
                return sk_state.main()

    def approve_extra(self, unit="US-001", round_no=3, answer="Autorizo a rodada extra"):
        code = self.sk_state_cmd(
            "ask-extra-round",
            "--run",
            str(self.run_dir),
            "--unit",
            unit,
            "--round",
            str(round_no),
        )
        self.assertEqual(code, 0)
        answer_file = self.root / f"approval-{unit}-{round_no}.txt"
        answer_file.write_text(answer, encoding="utf-8")
        code = self.sk_state_cmd(
            "resume", "--run", str(self.run_dir), "--answer-file", str(answer_file)
        )
        self.assertEqual(code, 0)

    def call(self, cmd, unit="US-001", *extra):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            code = sk_unit.main([cmd, "--run", str(self.run_dir), "--unit", unit, *extra])
        return code, json.loads(buf.getvalue())

    def ok(self, cmd, unit="US-001", *extra):
        code, out = self.call(cmd, unit, *extra)
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"], out)
        return out

    def fails(self, cmd, check, unit="US-001", *extra):
        code, out = self.call(cmd, unit, *extra)
        self.assertEqual(code, 1, out)
        self.assertFalse(out["ok"])
        self.assertEqual(out["failed"]["check"], check, out)
        return out

    def write_config(self, text):
        (self.can / ".skipper.toml").write_text(text, encoding="utf-8")

    def minimal_config(self):
        self.write_config('[project]\nid = "demo"\nname = "Demo"\n')

    def state(self, unit="US-001"):
        st = sk_state.load_state(self.run_dir)
        return next(u for u in st["queue"] if u["id"] == unit)

    def set_unit(self, unit="US-001", **fields):
        st = sk_state.load_state(self.run_dir)
        next(u for u in st["queue"] if u["id"] == unit).update(fields)
        sk_state.save_state(self.run_dir, st)

    def commit(self, wt, name="f.txt", body="x\n", trailer=True):
        Path(wt, name).write_text(body)
        sh(wt, "git", "add", "-A")
        msg = "feat: algo" + ("\n\nCo-Authored-By: Claude <noreply@anthropic.com>" if trailer else "")
        sh(wt, "git", "commit", "-q", "-m", msg)

    def advance_main(self, name="main.txt", body="m\n"):
        other = self.root / "other"
        if not other.exists():
            sh(self.root, "git", "clone", "-q", "origin.git", "other")
        sh(other, "git", "pull", "-q", "origin", "main")
        Path(other, name).write_text(body)
        sh(other, "git", "add", "-A")
        sh(other, "git", "commit", "-q", "-m", "main avança")
        sh(other, "git", "push", "-q", "origin", "HEAD:main")

    def opened(self, unit="US-001"):
        return self.ok("open", unit)["worktree"]

    def prready(self, unit="US-001", name="f.txt"):
        wt = self.opened(unit)
        self.commit(wt, name)
        self.ok("publish", unit)
        body = self.root / "body.md"
        body.write_text("corpo")
        self.ok("pr", unit, "--title", f"feat: {unit}", "--body-file", str(body))
        return wt

    def android_with_pr(self, foundation=False):
        self.set_unit(platform="android", risk="alto", foundation=foundation)
        brief = self.root / "brief.md"
        brief.write_text("# Brief\n")
        self.ok("artifacts", "US-001", "--brief", str(brief))
        wt = self.opened()
        self.commit(wt)
        self.ok("publish")
        body = self.root / "body.md"
        body.write_text("corpo")
        self.ok("pr", "US-001", "--title", "feat: US-001", "--body-file", str(body))
        return wt

    def add_review_evidence(
        self, *, status="completed", verified=True, verdict="APROVAR", head=None,
        branch=None, round_=1, worktree=None,
    ):
        wt = worktree or self.state()["worktree"]
        head = head or sh(wt, "git", "rev-parse", "HEAD")
        branch = branch or self.state()["branch"]
        result = self.run_dir / f"review-result-r{round_}.json"
        result.write_text(json.dumps({
            "git": {"head": head, "branch": branch},
            "final_text": f"## Veredito\n{verdict}\n",
        }))
        directory = self.run_dir / "external-agents"
        directory.mkdir(exist_ok=True)
        record = directory / f"US-001-reviewer_risk-r{round_}.json"
        record.write_text(json.dumps({
            "unit": "US-001", "role": "reviewer_risk", "review_round": round_,
            "status": status, "verified": verified, "ended_at": "2026-12-02T08:00:00-03:00",
            "worktree": wt, "result": str(result),
        }))
        return record

    def final_review(self, status="completed", verified=True, verdict="APROVAR", before=None,
                     correction_round=None, author=None, triage=True):
        extra = []
        if correction_round:
            extra += ["--correction-round", str(correction_round)]
        if author:
            extra += ["--author-approved", author]
        started = self.ok("review-final", "US-001", "--start", *extra)
        snapshot = {"head": started["candidate"]["identity"]["head_sha"],
                    "branch": started["candidate"]["identity"]["branch"], "dirty_files": 0}
        result = {"delivery": {"review_id": started["review_id"], "candidate": started["candidate"]},
                  "status": status, "verification": {"match": verified},
                  "git_before": before or snapshot, "git": snapshot,
                  "final_text": f"## Veredito\n{verdict}\n"}
        path = self.root / f"final-{started['review_id']}.json"
        path.write_text(json.dumps(result))
        out = self.ok("review-final", "US-001", "--finish", started["review_id"], "--result", str(path))
        if verdict == "MUDANÇAS NECESSÁRIAS" and status == "completed" and verified and triage:
            findings = self.root / "triage.json"
            findings.write_text(json.dumps([{"severity": "major", "ref": "file.py:1", "verdict": "aceito", "motivo": "defeito confirmado"}]))
            self.ok("review-final", "US-001", "--triage", started["review_id"], "--findings-file", str(findings))
        if verdict == "APROVAR" and status == "completed" and verified:
            # D-065: o merge do PR criado pelo fluxo atual exige o test-all verde no SHA do candidato.
            self.call("test-gate")
        return out

    def accept_qa(self):
        return self.ok("qa-green", "US-001", "--request-id", self.state()["user_test"]["id"], "--approve", "verde do autor")


class OpenTests(Base):
    def test_happy_path_and_state(self):
        out = self.ok("open")
        self.assertEqual(out["branch"], "feat/us-001-titulo-legal")
        wt = Path(out["worktree"])
        self.assertEqual(wt, self.root / "wts" / "run" / "US-001")
        self.assertTrue((wt / "Demo.xcodeproj").is_dir())
        u = self.state()
        self.assertEqual((u["status"], u["branch"]), ("in_progress", "feat/us-001-titulo-legal"))
        self.assertEqual(u["base_main"], sh(self.can, "git", "rev-parse", "origin/main"))
        self.assertEqual(sk_state.load_state(self.run_dir)["current_us"], "US-001")
        self.assertEqual(sh(wt, "git", "branch", "--show-current"), u["branch"])
        self.assertIn("[open]", (self.run_dir / "RUN_LOG.md").read_text())

    def test_open_with_neutral_adapter_skips_bootstrap(self):
        self.minimal_config()
        seen, original = [], sk_unit.run

        def spy(cmd, *args, **kwargs):
            seen.append(list(cmd))
            return original(cmd, *args, **kwargs)

        with mock.patch.object(sk_unit, "run", spy):
            out = self.ok("open")
        self.assertIn("sem_bootstrap", out["done"])
        self.assertFalse((Path(out["worktree"]) / "Demo.xcodeproj").exists())
        self.assertFalse([cmd for cmd in seen if cmd[:1] == ["make"]], seen)

    def test_open_passes_bootstrap_timeout_from_adapter(self):
        fixture = (self.can / ".skipper.toml").read_text(encoding="utf-8")
        self.write_config(
            fixture.replace("bootstrap_timeout_s = 900", "bootstrap_timeout_s = 1234")
        )
        seen, original = [], sk_unit.run

        def spy(cmd, cwd=None, timeout=300, env=None):
            if list(cmd)[:1] == ["make"]:
                seen.append(timeout)
            return original(cmd, cwd, timeout, env)

        with mock.patch.object(sk_unit, "run", spy):
            self.ok("open")
        self.assertEqual(seen, [1234])

    def test_idempotent(self):
        first = self.ok("open")
        second = self.ok("open")
        self.assertTrue(second["reused"])
        self.assertEqual(first["worktree"], second["worktree"])
        self.assertEqual(sh(self.can, "git", "worktree", "list").count("US-001"), 1)

    def test_bug_uses_fix_prefix_and_slug_override(self):
        out = self.ok("open", "BUG-010", "--slug", "Meu Slug!")
        self.assertEqual(out["branch"], "fix/bug-010-meu-slug")

    def test_no_gen(self):
        out = self.ok("open", "US-001", "--no-gen")
        self.assertFalse((Path(out["worktree"]) / "Demo.xcodeproj").exists())

    def test_gen_failure(self):
        os.environ["FAKE_MAKE_FAIL"] = "gen"
        self.fails("open", "gen")

    def test_preexisting_remote_branch_is_never_adopted(self):
        sh(self.can, "git", "switch", "-q", "-c", "feat/us-001-velha")
        self.commit(self.can, "velha.txt")
        sh(self.can, "git", "push", "-q", "origin", "feat/us-001-velha")
        sh(self.can, "git", "switch", "-q", "main")
        sh(self.can, "git", "branch", "-q", "-D", "feat/us-001-velha")
        out = self.fails("open", "preexisting")
        found = out["preexisting"][0]
        self.assertEqual(found["branch"], "feat/us-001-velha")
        self.assertEqual(found["ahead_of_main"], 1)
        self.assertIsNone(self.state()["worktree"])
        self.assertFalse((self.root / "wts" / "run" / "US-001").exists())

    def _config_branch_sem_id(self):
        fixture = (self.can / ".skipper.toml").read_text(encoding="utf-8")
        self.assertNotIn("[branches]", fixture)
        self.write_config(fixture + '\n[branches]\nstory = "docs/{slug}"\n')
        sh(self.can, "git", "commit", "-qam", "branches")
        sh(self.can, "git", "push", "-q", "origin", "HEAD:main")

    def _push_branch(self, name):
        sh(self.can, "git", "switch", "-q", "-c", name)
        self.commit(self.can, name.replace("/", "_") + ".txt")
        sh(self.can, "git", "push", "-q", "origin", name)
        sh(self.can, "git", "switch", "-q", "main")
        sh(self.can, "git", "branch", "-q", "-D", name)

    def test_padrao_sem_id_nao_acusa_branch_de_outra_unidade(self):
        self._config_branch_sem_id()
        self._push_branch("docs/outra-unidade")
        out = self.ok("open")
        self.assertEqual(out["branch"], "docs/titulo-legal")

    def test_padrao_sem_id_ainda_acusa_a_branch_exata(self):
        self._config_branch_sem_id()
        self._push_branch("docs/titulo-legal")
        out = self.fails("open", "preexisting")
        self.assertEqual(out["preexisting"][0]["branch"], "docs/titulo-legal")

    def test_preexisting_open_pr(self):
        db = [{"number": 7, "url": "u", "headRefName": "feat/us-001-titulo-legal", "state": "OPEN",
               "mergedAt": None, "mergeable": "MERGEABLE"}]
        (self.root / "gh.json").write_text(json.dumps(db))
        out = self.fails("open", "preexisting")
        self.assertEqual(out["preexisting"][0]["pr"]["number"], 7)


class HygieneTests(Base):
    def test_ignore_generated_globs_come_from_adapter(self):
        wt = self.opened()
        self.commit(wt, "foo.generated")
        out = self.ok("hygiene", "US-001", "--trailer", "Co-Authored-By: Outro <o@x>")
        self.assertNotIn("foo.generated", " ".join(out["warnings"]))
        self.write_config(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            '[hygiene]\nignore_generated = ["*.generated"]\n'
        )
        out = self.ok("hygiene", "US-001", "--trailer", "Co-Authored-By: Outro <o@x>")
        self.assertIn("foo.generated", " ".join(out["warnings"]))

    def test_happy_and_warnings(self):
        wt = self.opened()
        self.commit(wt, "a.orig")
        out = self.ok("hygiene", "US-001", "--trailer", "Co-Authored-By: Outro <o@x>")
        self.assertEqual((out["commits"], out["files_changed"]), (1, 1))
        joined = " ".join(out["warnings"])
        self.assertIn("a.orig", joined)
        self.assertIn("diferente", joined)

    def test_no_commits(self):
        self.opened()
        self.fails("hygiene", "no_commits")

    def test_dirty(self):
        wt = self.opened()
        self.commit(wt)
        Path(wt, "sujo.txt").write_text("x")
        self.fails("hygiene", "dirty")

    def test_missing_coauthor(self):
        wt = self.opened()
        self.commit(wt, trailer=False)
        self.fails("hygiene", "missing_coauthor")

    def test_wrong_branch(self):
        wt = self.opened()
        self.commit(wt)
        sh(wt, "git", "switch", "-q", "-c", "outra")
        self.fails("hygiene", "branch")

    def test_requires_open(self):
        self.fails("hygiene", "not_opened")


class PublishTests(Base):
    def test_happy_and_idempotent(self):
        wt = self.opened()
        self.commit(wt)
        first = self.ok("publish")
        self.assertTrue(first["pushed"])
        head = sh(wt, "git", "rev-parse", "HEAD")
        self.assertEqual(sh(self.root, "git", "-C", "origin.git", "rev-parse", self.state()["branch"]), head)
        second = self.ok("publish")
        self.assertFalse(second["pushed"])
        self.assertEqual(second["head"], head)

    def test_never_generic_push(self):
        wt = self.opened()
        self.commit(wt)
        seen = []
        real = sk_unit.run

        def spy(cmd, cwd=None, timeout=300):
            seen.append(list(cmd))
            return real(cmd, cwd, timeout)

        with mock.patch.object(sk_unit, "run", spy):
            self.ok("publish")
        pushes = [c for c in seen if c[:2] == ["git", "push"]]
        self.assertTrue(pushes)
        for c in pushes:
            self.assertTrue(any(a.startswith("HEAD:refs/heads/") for a in c), c)
            self.assertNotIn("--force", c)

    def test_blocking_gates(self):
        self.opened()
        self.fails("publish", "no_commits")

    def test_main_moved(self):
        wt = self.opened()
        self.commit(wt)
        real = sk_unit.run
        moved = []

        def hook(cmd, cwd=None, timeout=300):
            if cmd[:3] == ["git", "push", "-u"] and not moved:
                moved.append(1)
                self.advance_main()
            return real(cmd, cwd, timeout)

        with mock.patch.object(sk_unit, "run", hook):
            out = self.fails("publish", "main_moved")
        self.assertTrue(out["pushed"])


class SyncMainTests(Base):
    def test_noop_then_merge(self):
        wt = self.opened()
        self.commit(wt)
        self.assertFalse(self.ok("sync-main")["merged"])
        self.advance_main()
        out = self.ok("sync-main")
        self.assertTrue(out["merged"])
        self.assertEqual(out["main"], sh(wt, "git", "rev-parse", "origin/main"))
        self.assertTrue(Path(wt, "main.txt").exists())
        self.assertFalse(self.ok("sync-main")["merged"])

    def test_conflict_leaves_merge_open_and_is_repeatable(self):
        wt = self.opened()
        self.commit(wt, "a.txt", "da unidade\n")
        self.advance_main("a.txt", "da main\n")
        out = self.fails("sync-main", "conflict")
        self.assertEqual(out["files"], ["a.txt"])
        self.assertEqual(sh(wt, "git", "diff", "--name-only", "--diff-filter=U"), "a.txt")
        self.assertEqual(self.fails("sync-main", "conflict")["files"], ["a.txt"])
        Path(wt, "a.txt").write_text("resolvido\n")
        sh(wt, "git", "add", "a.txt")
        self.fails("sync-main", "merge_in_progress")
        sh(wt, "git", "commit", "-q", "--no-edit")
        self.assertFalse(self.ok("sync-main")["merged"])


class PrTests(Base):
    def test_not_published(self):
        wt = self.opened()
        self.commit(wt)
        body = self.root / "b.md"
        body.write_text("x")
        self.fails("pr", "not_published", "US-001", "--title", "t", "--body-file", str(body))

    def test_dirty(self):
        wt = self.opened()
        self.commit(wt)
        self.ok("publish")
        Path(wt, "z").write_text("z")
        body = self.root / "b.md"
        body.write_text("x")
        self.fails("pr", "dirty", "US-001", "--title", "t", "--body-file", str(body))

    def test_spec_s0_checker_blocks_pr(self):
        wt = self.opened()
        Path(wt, "Scripts").mkdir()
        self.commit(wt, "Scripts/check_spec_s0.py", "import sys\nprint('§0 #9: longa', file=sys.stderr)\nsys.exit(1)\n")
        self.ok("publish")
        body = self.root / "b.md"
        body.write_text("x")
        self.fails("pr", "spec_s0", "US-001", "--title", "t", "--body-file", str(body))
        self.assertFalse((self.root / "gh.json").exists() and json.loads((self.root / "gh.json").read_text()))

    def test_spec_s0_checker_error_is_not_a_format_failure(self):
        wt = self.opened()
        Path(wt, "Scripts").mkdir()
        self.commit(wt, "Scripts/check_spec_s0.py", "import sys\nsys.exit(2)\n")
        self.ok("publish")
        body = self.root / "b.md"
        body.write_text("x")
        self.fails("pr", "spec_s0_erro", "US-001", "--title", "t", "--body-file", str(body))

    def test_unpublished_branch_reports_not_published_before_spec_s0(self):
        wt = self.opened()
        Path(wt, "Scripts").mkdir()
        self.commit(wt, "Scripts/check_spec_s0.py", "import sys\nsys.exit(1)\n")
        body = self.root / "b.md"
        body.write_text("x")
        self.fails("pr", "not_published", "US-001", "--title", "t", "--body-file", str(body))

    def test_checker_missing_from_branch_but_on_main_blocks_pr(self):
        wt = self.opened()
        self.commit(wt)
        self.ok("publish")
        self.advance_main()
        Path(self.root, "other", "Scripts").mkdir()
        self.advance_main("Scripts/check_spec_s0.py", "import sys\nsys.exit(0)\n")
        sh(wt, "git", "fetch", "-q", "origin")
        body = self.root / "b.md"
        body.write_text("x")
        self.fails("pr", "spec_s0_ausente", "US-001", "--title", "t", "--body-file", str(body))

    def test_happy_and_reuse(self):
        wt = self.prready()
        u = self.state()
        self.assertEqual(u["pr"], {"number": 1, "url": "https://example.test/pr/1", "state": "OPEN"})
        body = self.root / "body.md"
        out = self.ok("pr", "US-001", "--title", "t", "--body-file", str(body))
        self.assertIn("pr_existente", out["done"])
        self.assertEqual(len(json.loads((self.root / "gh.json").read_text())), 1)
        self.assertEqual(len(out["commits"]), 1)
        self.assertEqual(out["files"], ["A\tf.txt"])
        self.assertTrue(Path(wt).is_dir())

    def test_update_body_rewrites_existing_pr_body(self):
        self.prready()
        body = self.root / "body-final.md"
        body.write_text("corpo final", encoding="utf-8")
        out = self.ok("pr", "US-001", "--title", "t", "--body-file", str(body), "--update-body")
        self.assertIn("pr_corpo_atualizado", out["done"])
        prs = json.loads((self.root / "gh.json").read_text())
        self.assertEqual(len(prs), 1)
        self.assertEqual(prs[0]["body"], "corpo final")

    def test_update_body_without_open_pr_is_usage_error(self):
        wt = self.opened()
        self.commit(wt)
        self.ok("publish")
        body = self.root / "body.md"
        body.write_text("corpo")
        code, _ = self.call("pr", "US-001", "--title", "t", "--body-file", str(body), "--update-body")
        self.assertEqual(code, 2)
        self.assertFalse((self.root / "gh.json").exists() and json.loads((self.root / "gh.json").read_text()))

    def test_missing_body_file_is_usage_error(self):
        wt = self.opened()
        self.commit(wt)
        code, out = self.call("pr", "US-001", "--title", "t", "--body-file", str(self.root / "nao-existe"))
        self.assertEqual(code, 2)


class TestGateTests(Base):
    """D-065: test-all no SHA do candidato Android, com prova exigida no merge."""

    def test_pr_android_novo_exige_test_gate_e_registra_o_sha(self):
        wt = self.android_with_pr()
        self.assertTrue(self.state()["delivery"]["test_gate_required"])
        out = self.ok("test-gate")
        head = sh(wt, "git", "rev-parse", "HEAD")
        self.assertEqual(out["test_gate"]["head_sha"], head)
        self.assertTrue(out["test_gate"]["passed"])
        self.assertTrue(Path(out["test_gate"]["log"]).is_file())

    def test_test_all_vermelho_registra_e_falha(self):
        self.android_with_pr()
        with mock.patch.dict(os.environ, {"FAKE_MAKE_FAIL": "test-all"}):
            self.fails("test-gate", "test_gate_failed")
        self.assertFalse(self.state()["delivery"]["test_gate"]["passed"])

    def test_pr_adotado_ou_retomado_tambem_exige_test_gate(self):
        wt = self.android_with_pr()
        self.set_unit(pr=None)
        st = sk_state.load_state(self.run_dir)
        st["queue"][0]["delivery"].pop("test_gate_required", None)
        sk_state.save_state(self.run_dir, st)
        body = self.root / "body.md"
        self.ok("pr", "US-001", "--title", "t", "--body-file", str(body))
        self.assertTrue(self.state()["delivery"]["test_gate_required"])

    def test_log_do_test_gate_alterado_bloqueia_o_merge(self):
        self.android_with_pr()
        self.final_review()  # registra a revisão APROVAR e o test-gate do SHA
        Path(self.state()["delivery"]["test_gate"]["log"]).write_text("adulterado")
        self.fails("merge", "test_gate_pending")

    def test_test_gate_without_candidate_fails_citing_the_adapter_key(self):
        self.android_with_pr()
        self.write_config(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            '[delivery.android]\neach_sha = ["make android-test"]\n'
        )
        code, out = self.call("test-gate")
        self.assertEqual(code, 2, out)
        self.assertIn("delivery.android.candidate", out["failed"]["detail"])

    def test_merge_sem_test_gate_e_recusado(self):
        self.android_with_pr()
        started = self.ok("review-final", "US-001", "--start")
        snapshot = {"head": started["candidate"]["identity"]["head_sha"],
                    "branch": started["candidate"]["identity"]["branch"], "dirty_files": 0}
        result = self.root / "final.json"
        result.write_text(json.dumps({"delivery": {"review_id": started["review_id"], "candidate": started["candidate"]},
                                      "status": "completed", "verification": {"match": True},
                                      "git_before": snapshot, "git": snapshot, "final_text": "## Veredito\nAPROVAR\n"}))
        self.ok("review-final", "US-001", "--finish", started["review_id"], "--result", str(result))
        self.fails("merge", "test_gate_pending")
        self.ok("test-gate")
        self.ok("merge")


class EvidenceTests(Base):
    def test_missing_then_copy_latest(self):
        wt = self.opened()
        self.fails("evidence", "no_suite_evidence")
        old = Path(wt, "build/validation/test-1")
        new = Path(wt, "build/validation/test-2")
        for d, tag in ((old, "old"), (new, "new")):
            d.mkdir(parents=True)
            (d / "run.json").write_text(json.dumps({"tag": tag}))
        os.utime(old / "run.json", (1, 1))
        (new / "flakes.txt").write_text("flaky")
        out = self.ok("evidence")
        suite = self.run_dir / "evidence-us-001-suite.json"
        self.assertEqual(json.loads(suite.read_text()), {"tag": "new"})
        self.assertEqual((self.run_dir / "evidence-us-001-flakes.txt").read_text(), "flaky")
        self.assertEqual(out["evidence"]["suite"], str(suite))


class PlatformTests(Base):
    def android_ready(self, unit="US-001"):
        self.set_unit(unit, platform="android", risk="alto")
        brief = self.root / "brief.md"
        brief.write_text("# Brief\n")
        self.ok("artifacts", unit, "--brief", str(brief))

    def test_android_open_without_each_sha_fails_citing_the_adapter_key(self):
        self.minimal_config()
        self.set_unit(platform="android", risk="alto")
        brief = self.root / "brief.md"
        brief.write_text("# Brief\n")
        self.ok("artifacts", "US-001", "--brief", str(brief))
        code, out = self.call("open")
        self.assertEqual(code, 2, out)
        self.assertIn("delivery.android.each_sha", out["failed"]["detail"])
        self.assertFalse((self.root / "wts" / "run" / "US-001").exists())

    def test_android_brief_budget_comes_from_adapter(self):
        fixture = (self.can / ".skipper.toml").read_text(encoding="utf-8")
        self.write_config(fixture.replace("brief_max_tokens = 25000", "brief_max_tokens = 10"))
        self.set_unit(platform="android", risk="alto")
        brief = self.root / "brief.md"
        brief.write_text("x" * 44)
        out = self.fails("artifacts", "brief_grande", "US-001", "--brief", str(brief))
        self.assertIn("10", out["failed"]["detail"])
        self.assertIsNone(self.state()["brief_path"])

    def test_android_open_requires_the_registered_brief(self):
        self.set_unit(platform="android", risk="alto")
        out = self.fails("open", "missing_brief")
        self.assertIn("artifacts --brief", out["failed"]["detail"])
        self.assertFalse((self.root / "wts" / "run" / "US-001").exists())

    def test_android_open_revalidates_the_registered_brief_size(self):
        self.android_ready()
        Path(self.state()["brief_path"]).write_text("x" * 100_001)
        out = self.fails("open", "brief_grande")
        self.assertIn("25", out["failed"]["detail"])
        self.assertIsNone(self.state()["brief_path"])
        self.fails("open", "missing_brief")

    def test_android_open_skips_make_gen_and_records_platform(self):
        self.android_ready()
        out = self.ok("open")
        self.assertEqual(out["platform"], "android")
        self.assertIn("sem_gen_android", out["done"])
        self.assertFalse((Path(out["worktree"]) / "Demo.xcodeproj").exists())
        self.assertEqual(self.state()["platform"], "android")

    def test_android_open_warns_on_low_disk_without_blocking(self):
        self.android_ready()
        base = self.root / "wts" / "run"
        base.mkdir(parents=True, exist_ok=True)
        low = types.SimpleNamespace(free=sk_unit.ANDROID_MIN_FREE_BYTES - 1)
        with mock.patch.object(sk_unit.shutil, "disk_usage", return_value=low) as disk_usage:
            out = self.ok("open")
        disk_usage.assert_called_once_with(base)
        self.assertTrue(any("espaço livre baixo" in w for w in out["warnings"]), out)
        self.assertEqual(self.state()["platform"], "android")

    def test_android_open_no_disk_warning_with_enough_space(self):
        self.android_ready()
        base = self.root / "wts" / "run"
        base.mkdir(parents=True, exist_ok=True)
        enough = types.SimpleNamespace(free=sk_unit.ANDROID_MIN_FREE_BYTES)
        with mock.patch.object(sk_unit.shutil, "disk_usage", return_value=enough) as disk_usage:
            out = self.ok("open")
        disk_usage.assert_called_once_with(base)
        self.assertFalse(any("espaço livre" in w for w in out.get("warnings", [])), out)

    def test_android_evidence_reports_the_android_commands(self):
        self.android_ready()
        self.opened()
        out = self.fails("evidence", "android_evidence")
        self.assertIn("android-test", out["failed"]["detail"])

    def test_artifacts_register_brief_report_and_review(self):
        sources = {}
        for name, body in (("pacote.md", "# P-412\n"), ("relatorio.md", "## Resultado\n"),
                           ("revisao.md", "## Veredito\nAPROVAR\n")):
            path = self.root / name
            path.write_text(body)
            sources[name] = path
        out = self.ok(
            "artifacts", "US-001",
            "--brief", str(sources["pacote.md"]),
            "--report", str(sources["relatorio.md"]),
            "--review", str(sources["revisao.md"]),
        )
        unit = self.state()
        self.assertEqual(unit["brief_path"], str(self.run_dir / "brief-us-001.md"))
        self.assertEqual(unit["report_path"], str(self.run_dir / "report-us-001.md"))
        self.assertEqual(unit["review_path"], str(self.run_dir / "review-us-001.md"))
        self.assertEqual(
            (self.run_dir / "brief-us-001.md").read_text(), "# P-412\n"
        )
        self.assertEqual(
            set(out["paths"]), {"brief_path", "report_path", "review_path"}
        )
        self.assertEqual(sk_state.load_state(self.run_dir)["queue"][0]["brief_path"],
                         unit["brief_path"])

    def test_artifacts_rejects_brief_over_the_token_budget(self):
        big = self.root / "grande.md"
        big.write_text("x" * 100_001)
        out = self.fails("artifacts", "brief_grande", "US-001", "--brief", str(big))
        self.assertIn("25", out["failed"]["detail"])
        self.assertIsNone(self.state()["brief_path"])

    def test_invalid_brief_clears_the_previous_valid_reference(self):
        self.set_unit(platform="android", risk="alto")
        good = self.root / "bom.md"
        good.write_text("# Brief\n")
        self.ok("artifacts", "US-001", "--brief", str(good))
        self.assertIsNotNone(self.state()["brief_path"])
        big = self.root / "grande.md"
        big.write_text("x" * 100_001)
        self.fails("artifacts", "brief_grande", "US-001", "--brief", str(big))
        self.assertIsNone(self.state()["brief_path"])
        self.fails("open", "missing_brief")

    def test_artifacts_accepts_source_with_case_variant_of_the_destination(self):
        source = self.root / "Brief-US-001.md"
        source.write_text("# Brief\n")
        with (
            mock.patch.object(sk_unit.os.path, "samefile", return_value=True),
            mock.patch.object(sk_unit.shutil, "copy2") as copy,
        ):
            self.ok("artifacts", "US-001", "--brief", str(source))
        copy.assert_not_called()
        self.assertEqual(self.state()["brief_path"], str(self.run_dir / "brief-us-001.md"))

    def test_artifacts_requires_an_option_and_an_existing_file(self):
        code, _ = self.call("artifacts")
        self.assertEqual(code, 2)
        code, _ = self.call("artifacts", "US-001", "--brief", str(self.root / "nao-existe.md"))
        self.assertEqual(code, 2)


class DesignReviewTests(Base):
    def ready(self):
        wt = self.android_with_pr(foundation=True)
        self.final_review()
        return wt

    def approve(self):
        self.ok("design-review", "US-001", "--request")
        item = self.state()["design_review"]
        return self.ok("design-review", "US-001", "--approve", "Aprovado pelo autor",
                       "--request-id", item["id"])

    def test_foundation_requires_final_review_and_exact_request(self):
        self.android_with_pr(foundation=True)
        self.fails("merge", "review_pending")
        self.final_review()
        self.fails("merge", "design_pending")
        self.fails("design-review", "approval_missing", "US-001", "--approve", "ok")
        approved = self.approve()["design_review"]
        self.assertTrue(approved["approved"])
        self.assertEqual(approved["sha"], sh(self.state()["worktree"], "git", "rev-parse", "HEAD"))
        self.assertEqual(approved["review_id"], self.state()["delivery"]["active_review_id"])
        self.ok("merge")
        self.assertEqual(self.state()["delivery"]["phase"], "merged")

    def test_request_rejects_worktree_in_another_branch_at_same_sha(self):
        wt = self.ready()
        sh(wt, "git", "switch", "-q", "-c", "outra")
        self.fails("design-review", "branch", "US-001", "--request")

    def test_new_review_requires_new_design_even_without_intermediate_gate(self):
        self.ready()
        self.approve()
        old = self.state()["design_review"]["id"]
        self.final_review(status="timeout")
        self.final_review()
        self.fails("merge", "design_pending")
        fresh = self.ok("design-review", "US-001", "--request")["design_review"]
        self.assertNotEqual(fresh["id"], old)
        self.fails("design-review", "request_changed", "US-001", "--request-id", old, "--approve", "ok de A")
        self.assertFalse(self.state()["design_review"]["approved"])
        self.ok("design-review", "US-001", "--request-id", fresh["id"], "--approve", "ok de B")
        self.ok("merge")

    def test_negative_review_cannot_be_overridden_on_same_sha(self):
        self.ready()
        self.approve()
        self.final_review(verdict="MUDANÇAS NECESSÁRIAS")
        self.fails("merge", "review_changes")
        self.fails("review-final", "changes_required", "US-001", "--start")
        self.assertFalse(self.state()["design_review"]["approved"])

    def test_failed_and_incomplete_attempt_do_not_poison_later_complete_review(self):
        self.ready()
        pending = self.ok("review-final", "US-001", "--start")
        self.fails("design-review", "review_pending", "US-001", "--request")
        self.ok("review-final", "US-001", "--cancel", pending["review_id"], "--reason", "sessão perdida, processo encerrado")
        self.final_review(verified=False)
        self.final_review()
        self.approve()
        self.ok("merge")
        self.assertEqual([r["status"] for r in self.state()["delivery"]["reviews"]],
                         ["completed", "cancelled", "failed", "completed"])

    def test_only_explicit_current_attempt_counts_not_legacy_round_numbers(self):
        self.ready()
        self.set_unit(agents=[{"role": "reviewer_risk", "review_round": 99}])
        self.approve()
        self.ok("merge")

    def test_legacy_approval_and_legacy_review_are_not_promoted(self):
        self.android_with_pr(foundation=True)
        self.add_review_evidence()
        self.set_unit(design_review={"approved": True, "sha": sh(self.state()["worktree"], "git", "rev-parse", "HEAD")})
        self.fails("merge", "review_pending")

    def test_reply_is_cas_against_state_validated_before_network(self):
        self.ready()
        requested = self.ok("design-review", "US-001", "--request")["design_review"]
        original = sk_unit.observe_delivery
        def concurrent(ctx):
            value = original(ctx)
            unit = self.state()
            state = unit["delivery"]
            replacement = {**state["design_requests"][-1], "id": "request-B", "approved": False}
            state["design_requests"].append(replacement)
            state["revision"] += 1
            self.set_unit(delivery=state)
            return value
        with mock.patch.object(sk_unit, "observe_delivery", concurrent):
            self.fails("design-review", "delivery_changed", "US-001", "--request-id", requested["id"], "--approve", "resposta a A")
        self.assertFalse(self.state()["delivery"]["design_requests"][-1]["approved"])

    def test_changed_head_requires_new_review_design_and_qa(self):
        wt = self.ready()
        self.approve()
        self.ok("qa-prepare")
        self.accept_qa()
        previous = self.state()["delivery"]["candidate"]["id"]
        self.commit(wt, "novo.txt")
        self.ok("publish")
        self.fails("merge", "review_pending")
        self.final_review()
        self.fails("merge", "design_pending")
        self.approve()
        self.fails("merge", "qa_pending")
        self.ok("qa-prepare")
        self.accept_qa()
        self.ok("merge")
        self.assertNotEqual(self.state()["delivery"]["candidate"]["id"], previous)

    def test_main_advance_after_round_three_has_recovery_without_fourth_correction(self):
        wt = self.android_with_pr(foundation=True)
        self.set_unit(rounds={"review": 3, "fix": 2})
        self.final_review()
        self.approve()
        self.advance_main()
        self.fails("merge", "main_not_synced")
        self.assertEqual(self.state()["delivery"]["phase"], "sync_required")
        self.ok("sync-main")
        self.ok("publish")
        self.final_review()
        self.approve()
        self.ok("merge")
        self.assertEqual(self.state()["rounds"]["review"], 3)
        self.assertEqual(self.state()["delivery"]["correction_round"], 3)
        self.assertTrue(Path(wt).is_dir())

    def test_final_findings_cannot_reset_correction_budget_by_sync_or_new_sha(self):
        wt = self.android_with_pr(foundation=True)
        self.set_unit(rounds={"review": 3, "fix": 2})
        self.final_review(verdict="MUDANÇAS NECESSÁRIAS")
        self.commit(wt, "fix.txt")
        self.ok("publish")
        self.fails("review-final", "review_limit", "US-001", "--start")
        self.fails("review-final", "review_limit", "US-001", "--start", "--correction-round", "3", "--author-approved", "não autoriza quarta")

    def test_corrections_use_round_two_and_third_requires_author(self):
        wt = self.ready()
        self.final_review(verdict="MUDANÇAS NECESSÁRIAS")
        self.commit(wt, "fix2.txt")
        self.ok("publish")
        self.fails("review-final", "review_limit", "US-001", "--start")
        self.final_review(verdict="MUDANÇAS NECESSÁRIAS", correction_round=2)
        self.commit(wt, "fix3.txt")
        self.ok("publish")
        self.fails("review-final", "review_limit", "US-001", "--start", "--correction-round", "3")
        self.approve_extra("US-001", 3, "Autorizo a terceira correção")
        self.final_review(correction_round=3, author="Autorizo a terceira correção")
        self.approve()
        self.ok("merge")

    def test_final_review_extra_round_requires_dedicated_question_and_continue_fails(self):
        wt = self.android_with_pr()
        self.final_review(verdict="MUDANÇAS NECESSÁRIAS")
        self.commit(wt, "fix2.txt")
        self.ok("publish")
        self.final_review(verdict="MUDANÇAS NECESSÁRIAS", correction_round=2)
        self.commit(wt, "fix3.txt")
        self.ok("publish")
        self.fails("review-final", "review_limit", "US-001", "--start", "--correction-round", "3")
        # Texto literal isolado não vale: exige pergunta dedicada review_extra respondida via resume.
        self.fails(
            "review-final", "review_approval_required", "US-001",
            "--start", "--correction-round", "3", "--author-approved", "Autorizo a terceira",
        )
        # Responde "continue" à pergunta dedicada: ainda não aprova a rodada 3.
        code = self.sk_state_cmd(
            "ask-extra-round", "--run", str(self.run_dir), "--unit", "US-001", "--round", "3"
        )
        self.assertEqual(code, 0)
        answer = self.root / "continue.txt"
        answer.write_text("continue", encoding="utf-8")
        code = self.sk_state_cmd(
            "resume", "--run", str(self.run_dir), "--answer-file", str(answer)
        )
        self.assertEqual(code, 0)
        self.fails(
            "review-final", "review_approval_required", "US-001",
            "--start", "--correction-round", "3", "--author-approved", "continue",
        )
        # Nova pergunta dedicada com resposta explícita do autor libera a rodada 3.
        self.approve_extra("US-001", 3, "Autorizo a terceira")
        self.final_review(correction_round=3, author="Autorizo a terceira")
        extra_review = [
            review for review in self.state()["delivery"]["reviews"]
            if review.get("correction_round") == 3
        ][-1]
        self.assertEqual(extra_review["author_approval"], "Autorizo a terceira")
        self.assertTrue(extra_review["author_approval_question_id"])
        self.assertEqual(
            extra_review["question_id"], extra_review["author_approval_question_id"]
        )
        question = next(
            q for q in sk_state.load_state(self.run_dir)["questions"]
            if q["question_id"] == extra_review["question_id"]
        )
        self.assertEqual((question["status"], question["answer"]), ("answered", "Autorizo a terceira"))

    def test_final_review_extension_round_also_requires_dedicated_question(self):
        wt = self.android_with_pr()
        self.final_review(verdict="MUDANÇAS NECESSÁRIAS")
        self.commit(wt, "fix2.txt")
        self.ok("publish")
        self.final_review(verdict="MUDANÇAS NECESSÁRIAS", correction_round=2)
        self.commit(wt, "fix3.txt")
        self.ok("publish")
        self.approve_extra("US-001", 3, "Autorizo a terceira")
        self.final_review(
            verdict="MUDANÇAS NECESSÁRIAS", correction_round=3, author="Autorizo a terceira"
        )
        # Diagnóstico em error/review_limit abre +1 rodada de extensão (a 4ª).
        code = self.sk_state_cmd(
            "fail", "--run", str(self.run_dir), "--step", "review_limit",
            "--message", "rodada 4 necessária", "--unit", "US-001",
        )
        self.assertEqual(code, 0)
        answer = self.root / "diag-answer.txt"
        answer.write_text("segue com diagnóstico", encoding="utf-8")
        diagnosis = self.root / "diagnosis.json"
        diagnosis.write_text(
            json.dumps(
                {
                    "unit": "US-001",
                    "cause": "achado ainda aberto",
                    "corrective_action": "corrigir e revisar",
                    "evidence": "relatório da revisão final",
                }
            ),
            encoding="utf-8",
        )
        code = self.sk_state_cmd(
            "resume", "--run", str(self.run_dir), "--answer-file", str(answer),
            "--diagnosis-file", str(diagnosis),
        )
        self.assertEqual(code, 0)
        self.assertEqual(sk_state.load_state(self.run_dir)["status"], "running")
        self.commit(wt, "fix4.txt")
        self.ok("publish")
        self.fails(
            "review-final", "review_approval_required", "US-001",
            "--start", "--correction-round", "4", "--author-approved", "Autorizo a quarta",
        )
        self.approve_extra("US-001", 4, "Autorizo a quarta")
        self.final_review(verdict="APROVAR", correction_round=4, author="Autorizo a quarta")
        self.assertEqual(self.state()["delivery"]["correction_round"], 4)
        extension_review = [
            review for review in self.state()["delivery"]["reviews"]
            if review.get("correction_round") == 4
        ][-1]
        self.assertTrue(extension_review["author_approval_question_id"])
        self.assertEqual(extension_review["author_approval"], "Autorizo a quarta")

    def test_rejected_findings_allow_new_final_same_sha_without_reusing_design(self):
        self.ready()
        self.approve()
        previous = self.state()["design_review"]["id"]
        out = self.final_review(verdict="MUDANÇAS NECESSÁRIAS", triage=False)
        self.fails("review-final", "triage_required", "US-001", "--start")
        path = self.root / "rejected.json"
        path.write_text(json.dumps([{"severity": "blocker", "ref": "file.py:1", "verdict": "rejeitado", "motivo": "contrato confirmado pelo autor"}]))
        self.fails("review-final", "triage_approval", "US-001", "--triage", out["review"]["id"], "--findings-file", str(path))
        self.ok("review-final", "US-001", "--triage", out["review"]["id"], "--findings-file", str(path),
                "--author-approved", "Confirmo rejeitar este blocker")
        self.assertEqual(self.state()["delivery"]["phase"], "review_required")
        self.assertEqual(self.state()["status"], "review")
        self.fails("merge", "review_pending")
        self.final_review()
        self.fails("merge", "design_pending")
        self.approve()
        self.assertNotEqual(self.state()["design_review"]["id"], previous)
        self.assertEqual(self.state()["delivery"]["correction_round"], 1)
        self.ok("merge")

    def test_unnecessary_correction_flag_is_rejected(self):
        self.android_with_pr()
        self.fails("review-final", "review_scope", "US-001", "--start", "--correction-round", "2")

    def test_review_artifact_is_immutable_and_gate_checks_digest(self):
        self.ready()
        self.approve()
        review = self.state()["delivery"]["reviews"][-1]
        Path(review["result_file"]).write_text("substituído")
        self.fails("merge", "review_evidence_changed")

    def test_review_proof_requires_before_and_after_exact_candidate(self):
        self.android_with_pr()
        self.final_review(before={"head": "0" * 40, "branch": self.state()["branch"], "dirty_files": 0})
        self.fails("merge", "review_pending")
        self.final_review()
        self.ok("merge")

    def test_result_from_another_attempt_cannot_complete_current(self):
        self.android_with_pr()
        started = self.ok("review-final", "US-001", "--start")
        path = self.root / "wrong.json"
        path.write_text(json.dumps({"delivery": {"review_id": "wrong", "candidate": started["candidate"]}}))
        self.fails("review-final", "review_stale", "US-001", "--finish", started["review_id"], "--result", str(path))
        self.assertEqual(self.state()["delivery"]["phase"], "review_running")

    def test_transient_api_failure_does_not_invalidate_verified_candidate(self):
        self.ready()
        self.approve()
        before = self.state()["delivery"]["candidate"]["id"]
        with mock.patch.object(sk_unit, "gh_json", side_effect=sk_unit.Usage("offline")):
            code, _ = self.call("merge")
            self.assertEqual(code, 2)
        self.assertEqual(self.state()["delivery"]["candidate"]["id"], before)
        self.ok("merge")

    def test_same_request_is_idempotent_and_preserves_approval(self):
        self.ready()
        self.approve()
        before = self.state()["design_review"]
        out = self.ok("design-review", "US-001", "--request")
        self.assertTrue(out["already"])
        self.assertEqual(out["design_review"], before)

    def test_pr_identity_includes_head_repository_and_stable_pr_id(self):
        self.ready()
        self.approve()
        db = json.loads((self.root / "gh.json").read_text())
        db[0]["headRepoId"] = "R_fork"
        (self.root / "gh.json").write_text(json.dumps(db))
        self.fails("merge", "pr_repository_mismatch")

    def test_recreated_pr_at_same_number_does_not_reuse_approval(self):
        self.ready()
        self.approve()
        db = json.loads((self.root / "gh.json").read_text())
        db[0]["node_id"] = "PR_other"
        (self.root / "gh.json").write_text(json.dumps(db))
        self.fails("merge", "review_pending")

    def test_accepted_changes_cannot_be_cleared_by_dirty_aba_without_new_sha(self):
        wt = self.ready()
        self.final_review(verdict="MUDANÇAS NECESSÁRIAS")
        Path(wt, "dirty.txt").write_text("x")
        self.fails("merge", "dirty")
        Path(wt, "dirty.txt").unlink()
        self.fails("review-final", "changes_required", "US-001", "--start", "--correction-round", "2")

    def test_native_final_cannot_resume_a_run_paused_at_review_limit(self):
        self.android_with_pr()
        state = sk_state.load_state(self.run_dir)
        state["status"] = "waiting_user"
        state["waiting"] = {"reason": "review_limit"}
        sk_state.save_state(self.run_dir, state)
        self.fails("review-final", "run_stopped", "US-001", "--start")
        self.assertEqual(self.state()["delivery"]["reviews"], [])
        self.assertEqual(sk_state.load_state(self.run_dir)["status"], "waiting_user")

    def test_status_exposes_candidate_and_pending_ids_without_writing(self):
        self.ready()
        self.approve()
        self.ok("qa-prepare")
        before = (self.run_dir / "state.json").read_bytes()
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            sk_state.cmd_status(type("Args", (), {"run": str(self.run_dir)})())
        self.assertIn(self.state()["delivery"]["candidate"]["id"], output.getvalue())
        self.assertIn(self.state()["user_test"]["id"], output.getvalue())
        self.assertEqual((self.run_dir / "state.json").read_bytes(), before)

    def test_github_mutations_are_bound_to_explicit_origin_not_environment(self):
        self.ready()
        self.approve()
        seen, original = [], sk_unit.run
        def spy(cmd, cwd=None, timeout=300):
            seen.append(cmd)
            return original(cmd, cwd, timeout)
        with mock.patch.dict(os.environ, {"GH_REPO": "other/repo", "GH_HOST": "wrong.test"}), mock.patch.object(sk_unit, "run", spy):
            self.ok("merge")
        calls = [cmd for cmd in seen if cmd[:3] == ["gh", "pr", "merge"]]
        self.assertEqual(calls[0][calls[0].index("--repo") + 1], "example.test/test/demo")
        api = [cmd for cmd in seen if cmd[:2] == ["gh", "api"]]
        self.assertTrue(all(cmd[cmd.index("--hostname") + 1] == "example.test" for cmd in api))

    def test_dirty_aba_does_not_resurrect_approval(self):
        wt = self.ready()
        self.approve()
        old = self.state()["delivery"]["candidate"]["id"]
        Path(wt, "dirty.txt").write_text("x")
        self.fails("merge", "dirty")
        Path(wt, "dirty.txt").unlink()
        self.fails("merge", "review_pending")
        self.assertNotEqual(self.state()["delivery"]["candidate"]["id"], old)

    def test_ios_has_no_android_final_gate(self):
        self.prready()
        self.ok("merge")
        self.assertNotIn("delivery", self.state())


class AndroidQaTests(Base):
    def ready(self, foundation=False):
        wt = self.android_with_pr(foundation)
        self.final_review()
        return wt

    def test_prepare_keeps_worktree_and_canonical_and_uses_no_build(self):
        wt = self.ready()
        seen, original = [], sk_unit.run
        def spy(cmd, cwd=None, timeout=300):
            seen.append(cmd)
            return original(cmd, cwd, timeout)
        with mock.patch.object(sk_unit, "run", spy):
            out = self.ok("qa-prepare")
        self.assertTrue(Path(wt).is_dir())
        self.assertEqual(sh(self.can, "git", "branch", "--show-current"), "main")
        self.assertFalse([c for c in seen if c[0] == "make" or c[:2] == ["git", "switch"]])
        self.assertFalse(out["already"])
        self.assertEqual(self.state()["delivery"]["phase"], "qa_pending")

    def test_green_records_exact_response_without_commits_push_or_merge(self):
        wt = self.ready()
        self.ok("qa-prepare")
        before = sh(wt, "git", "rev-parse", "HEAD")
        seen, original = [], sk_unit.run
        def spy(cmd, cwd=None, timeout=300):
            seen.append(cmd)
            return original(cmd, cwd, timeout)
        with mock.patch.object(sk_unit, "run", spy):
            self.accept_qa()
        self.assertFalse([c for c in seen if c[:2] in (["git", "commit"], ["git", "push"]) or c[:3] == ["gh", "pr", "merge"]])
        self.assertEqual(sh(wt, "git", "rev-parse", "HEAD"), before)
        self.assertEqual(self.state()["delivery"]["phase"], "merge_ready")
        self.ok("merge")
        self.assertTrue(Path(wt).is_dir())

    def test_green_requires_request_id_and_literal_reply(self):
        self.ready()
        self.ok("qa-prepare")
        self.fails("qa-green", "approval_missing", "US-001", "--approve", "verde")
        self.fails("qa-green", "approval_missing", "US-001", "--request-id", self.state()["user_test"]["id"])
        self.fails("qa-green", "request_changed", "US-001", "--request-id", "outro", "--approve", "verde")

    def test_needed_qa_never_prepared_blocks_direct_merge(self):
        self.set_unit(platform="android", user_test={"needed": True, "checklist": [{"item": "device"}]})
        self.ready()
        self.fails("merge", "qa_pending")

    def test_awaiting_false_legacy_does_not_mean_green(self):
        self.ready()
        self.set_unit(user_test={"needed": True, "awaiting": False, "prepared_head": sh(self.state()["worktree"], "git", "rev-parse", "HEAD")})
        self.fails("merge", "qa_pending")

    def test_green_of_a_does_not_allow_direct_merge_of_b(self):
        wt = self.ready()
        self.ok("qa-prepare")
        self.accept_qa()
        self.commit(wt, "B.txt")
        self.ok("publish")
        self.final_review()
        self.fails("merge", "qa_pending")

    def test_new_final_review_same_sha_invalidates_qa(self):
        self.ready()
        self.ok("qa-prepare")
        self.accept_qa()
        self.final_review()
        self.fails("merge", "qa_pending")

    def test_changed_checklist_requires_new_response(self):
        self.ready()
        first = self.ok("qa-prepare")
        self.accept_qa()
        checklist = self.root / "checklist.json"
        checklist.write_text(json.dumps([{"item": "Novo caso", "how": "device"}]))
        second = self.ok("qa-prepare", "US-001", "--checklist-file", str(checklist))
        self.assertNotEqual(first["request_id"], second["request_id"])
        self.fails("qa-green", "request_changed", "US-001", "--request-id", first["request_id"], "--approve", "verde antigo")
        self.fails("merge", "qa_pending")

    def test_repeating_prepare_or_green_same_request_is_idempotent(self):
        self.ready()
        first = self.ok("qa-prepare")
        self.accept_qa()
        second = self.ok("qa-prepare")
        self.assertTrue(second["already"])
        self.assertEqual(first["request_id"], second["request_id"])
        self.accept_qa()
        self.ok("merge")

    def test_dirty_green_never_commits_staged_files(self):
        wt = self.ready()
        self.ok("qa-prepare")
        head = sh(wt, "git", "rev-parse", "HEAD")
        Path(wt, "STORIES.md").write_text("status tardio")
        sh(wt, "git", "add", "STORIES.md")
        self.fails("qa-green", "dirty", "US-001", "--request-id", self.state()["user_test"]["id"], "--approve", "verde")
        self.assertEqual(sh(wt, "git", "rev-parse", "HEAD"), head)

    def test_design_approval_does_not_replace_qa(self):
        self.ready(True)
        self.ok("design-review", "US-001", "--request")
        self.ok("design-review", "US-001", "--request-id", self.state()["design_review"]["id"], "--approve", "desenho ok")
        self.ok("qa-prepare")
        self.fails("merge", "qa_pending")
        self.accept_qa()
        self.ok("merge")

    def test_main_advance_requires_sync_review_and_new_qa(self):
        self.ready()
        self.ok("qa-prepare")
        self.accept_qa()
        self.advance_main()
        self.fails("merge", "main_not_synced")
        self.ok("sync-main")
        self.ok("publish")
        self.final_review()
        self.fails("merge", "qa_pending")
        self.ok("qa-prepare")
        self.accept_qa()
        self.ok("merge")

    def test_free_private_repository_merges_without_querying_protection(self):
        self.ready()
        seen, original = [], sk_unit.run
        def spy(cmd, cwd=None, timeout=300):
            seen.append(cmd)
            return original(cmd, cwd, timeout)
        with mock.patch.object(sk_unit, "run", spy):
            self.ok("merge")
        self.assertFalse([c for c in seen if c[:2] == ["gh", "api"] and any("protection" in a for a in c)])
        self.assertEqual(self.state()["status"], "merged")

    def test_server_rejects_head_advancing_in_last_merge_window(self):
        self.ready()
        original = sk_unit.run
        def race(cmd, cwd=None, timeout=300):
            if cmd[:3] == ["gh", "pr", "merge"]:
                db = json.loads((self.root / "gh.json").read_text())
                db[0]["headRefOid"] = "1" * 40
                (self.root / "gh.json").write_text(json.dumps(db))
            return original(cmd, cwd, timeout)
        with mock.patch.object(sk_unit, "run", race):
            self.fails("merge", "not_mergeable")

    def test_lost_response_after_remote_merge_reconciles_and_is_idempotent(self):
        self.ready()
        original = sk_unit.run
        def lost(cmd, cwd=None, timeout=300):
            result = original(cmd, cwd, timeout)
            if cmd[:3] == ["gh", "pr", "merge"]:
                return subprocess.CompletedProcess(cmd, 1, "", "resposta perdida")
            return result
        with mock.patch.object(sk_unit, "run", lost):
            self.fails("merge", "not_mergeable")
        branch = self.state()["branch"]
        sh(self.root / "origin.git", "git", "update-ref", "-d", f"refs/heads/{branch}")
        # Uma indisponibilidade de leitura não apaga a intenção nem exige reaprovação retroativa.
        with mock.patch.object(sk_unit, "gh_json", side_effect=sk_unit.Usage("API temporariamente indisponível")):
            code, _ = self.call("merge")
            self.assertEqual(code, 2)
        self.assertEqual(self.state()["delivery"]["merge"]["status"], "pending")
        self.ok("merge")
        self.ok("merge")
        self.assertEqual(self.state()["delivery"]["merge"]["status"], "confirmed")
        self.assertEqual(self.notify.call_count, 1)

    def test_closed_pr_and_wrong_branch_or_base_never_merge(self):
        self.ready()
        original = json.loads((self.root / "gh.json").read_text())
        for field, value, error in (("state", "CLOSED", "pr_not_open"),
                                    ("baseRefName", "develop", "pr_base_mismatch"),
                                    ("headRefName", "outra", "pr_branch_mismatch")):
            db = json.loads(json.dumps(original))
            db[0][field] = value
            (self.root / "gh.json").write_text(json.dumps(db))
            self.fails("merge", error)


class AndroidPostMergeCleanupTests(Base):
    """BUG-287: limpeza pós-merge do cache Gradle isolado e dos builds (só Android mesclado)."""

    def ready(self):
        wt = self.android_with_pr()
        self.final_review()
        return Path(wt)

    def cache_of(self, wt):
        return wt.parent / f".gradle-{wt.name}"

    def seed(self, wt, gradlew_exit=None):
        cache = self.cache_of(wt)
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "sentinel.txt").write_text("cache")
        (wt / "build").mkdir(exist_ok=True)
        (wt / "build" / "sentinel.txt").write_text("build")
        (wt / "android" / "build").mkdir(parents=True, exist_ok=True)
        (wt / "android" / "build" / "sentinel.txt").write_text("android build")
        for module in ("app", "core"):
            module_build = wt / "android" / module / "build"
            module_build.mkdir(parents=True, exist_ok=True)
            (module_build / "sentinel.txt").write_text(f"{module} build")
        if gradlew_exit is not None:
            record = self.root / "gradle-home.txt"
            gradlew = wt / "android" / "gradlew"
            gradlew.write_text(
                f'#!/bin/sh\nprintf %s "$GRADLE_USER_HOME" > "{record}"\nexit {gradlew_exit}\n')
            gradlew.chmod(gradlew.stat().st_mode | stat.S_IEXEC)
        return cache

    def fake_ctx(self, wt, base, unit_id="US-001", queue=None):
        return types.SimpleNamespace(platform="android", wt=str(wt), base=str(base),
                                     unit_id=unit_id, warnings=[], done=[],
                                     state={"queue": queue or []})

    def test_merge_removes_cache_and_builds_but_preserves_worktree_and_branch(self):
        wt = self.ready()
        cache = self.seed(wt, gradlew_exit=0)
        branch = self.state()["branch"]
        out = self.ok("merge")
        self.assertFalse(cache.exists())
        self.assertFalse((wt / "build").exists())
        self.assertFalse((wt / "android" / "build").exists())
        for module in ("app", "core"):
            self.assertFalse((wt / "android" / module / "build").exists(), module)
        self.assertTrue(wt.is_dir())
        self.assertIn(branch, sh(self.can, "git", "branch", "--list", branch))
        self.assertEqual((self.root / "gradle-home.txt").read_text(), str(cache))
        self.assertIn("cache_gradle_removido", out["done"])
        self.assertIn("builds_removidos", out["done"])

    def test_resume_after_merge_is_idempotent(self):
        wt = self.ready()
        cache = self.seed(wt, gradlew_exit=0)
        self.ok("merge")
        self.ok("merge")
        self.assertFalse(cache.exists())
        self.assertEqual(self.state()["status"], "merged")
        self.assertEqual(self.notify.call_count, 1)

    def test_unmerged_worktree_removes_nothing(self):
        wt = self.ready()
        cache = self.seed(wt)
        db = json.loads((self.root / "gh.json").read_text())
        db[0]["mergeable"] = "CONFLICTING"
        (self.root / "gh.json").write_text(json.dumps(db))
        self.fails("merge", "not_mergeable")
        self.assertEqual((cache / "sentinel.txt").read_text(), "cache")
        self.assertTrue((wt / "build" / "sentinel.txt").exists())
        self.assertTrue((wt / "android" / "build" / "sentinel.txt").exists())
        self.assertTrue((wt / "android" / "app" / "build" / "sentinel.txt").exists())
        self.assertNotEqual(self.state()["status"], "merged")

    def test_symlink_cache_is_refused_and_target_preserved(self):
        wt = self.ready()
        target = self.root / "elsewhere"
        target.mkdir()
        (target / "sentinel.txt").write_text("keep")
        cache = self.cache_of(wt)
        cache.symlink_to(target, target_is_directory=True)
        (wt / "build").mkdir(parents=True, exist_ok=True)
        (wt / "build" / "sentinel.txt").write_text("build")
        (wt / "android" / "build").mkdir(parents=True, exist_ok=True)
        (wt / "android" / "build" / "sentinel.txt").write_text("android build")
        out = self.ok("merge")
        self.assertTrue(cache.is_symlink())
        self.assertEqual((target / "sentinel.txt").read_text(), "keep")
        self.assertEqual((wt / "build" / "sentinel.txt").read_text(), "build")
        self.assertEqual((wt / "android" / "build" / "sentinel.txt").read_text(), "android build")
        self.assertTrue(any("symlink" in w for w in out["warnings"]), out)
        self.assertEqual(self.state()["status"], "merged")

    def test_cache_file_is_refused_and_builds_preserved(self):
        base = self.root / "wts" / "run"
        wt = base / "US-001"
        wt.mkdir(parents=True)
        cache = base / ".gradle-US-001"
        cache.write_text("keep")
        (wt / "build").mkdir()
        (wt / "build" / "sentinel.txt").write_text("build")
        (wt / "android" / "build").mkdir(parents=True)
        (wt / "android" / "build" / "sentinel.txt").write_text("android build")
        ctx = self.fake_ctx(wt, base)
        sk_unit.cleanup_merged_android(ctx)
        self.assertEqual(cache.read_text(), "keep")
        self.assertEqual((wt / "build" / "sentinel.txt").read_text(), "build")
        self.assertEqual((wt / "android" / "build" / "sentinel.txt").read_text(), "android build")
        self.assertTrue(any("não é diretório" in w for w in ctx.warnings), ctx.warnings)

    def test_worktree_of_other_unit_is_refused(self):
        base = self.root / "wts" / "run"
        wt = base / "US-002"
        wt.mkdir(parents=True)
        cache = base / ".gradle-US-002"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("keep")
        (wt / "build").mkdir()
        (wt / "build" / "sentinel.txt").write_text("keep")
        (wt / "android" / "build").mkdir(parents=True)
        (wt / "android" / "build" / "sentinel.txt").write_text("keep")
        ctx = self.fake_ctx(wt, base, unit_id="US-001")
        sk_unit.cleanup_merged_android(ctx)
        self.assertEqual((cache / "sentinel.txt").read_text(), "keep")
        self.assertEqual((wt / "build" / "sentinel.txt").read_text(), "keep")
        self.assertEqual((wt / "android" / "build" / "sentinel.txt").read_text(), "keep")
        self.assertTrue(any("US-002" in w and "US-001" in w for w in ctx.warnings), ctx.warnings)

    def test_worktree_symlink_is_refused_and_preserves_everything(self):
        base = self.root / "wts" / "run-wt-symlink"
        real_wt = base / "outro" / "US-001"
        real_wt.mkdir(parents=True)
        wt = base / "US-001"
        wt.symlink_to(real_wt, target_is_directory=True)
        cache = real_wt.parent / ".gradle-US-001"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("cache")
        (real_wt / "build").mkdir()
        (real_wt / "build" / "sentinel.txt").write_text("build")
        (real_wt / "android" / "build").mkdir(parents=True)
        (real_wt / "android" / "build" / "sentinel.txt").write_text("android build")
        record = self.root / "gradle-home-wt-symlink.txt"
        gradlew = real_wt / "android" / "gradlew"
        gradlew.write_text(f'#!/bin/sh\nprintf %s "$GRADLE_USER_HOME" > "{record}"\nexit 0\n')
        gradlew.chmod(gradlew.stat().st_mode | stat.S_IEXEC)
        ctx = self.fake_ctx(wt, base)
        sk_unit.cleanup_merged_android(ctx)
        self.assertTrue(wt.is_symlink())
        self.assertEqual((cache / "sentinel.txt").read_text(), "cache")
        self.assertEqual((real_wt / "build" / "sentinel.txt").read_text(), "build")
        self.assertEqual((real_wt / "android" / "build" / "sentinel.txt").read_text(), "android build")
        self.assertFalse(record.exists())
        self.assertEqual(ctx.done, [])
        self.assertTrue(any("symlink" in w for w in ctx.warnings), ctx.warnings)

    def test_gradle_stop_failure_keeps_cache_but_removes_builds_and_warns(self):
        wt = self.ready()
        cache = self.seed(wt, gradlew_exit=1)
        out = self.ok("merge")
        self.assertEqual((cache / "sentinel.txt").read_text(), "cache")
        self.assertFalse((wt / "build").exists())
        self.assertFalse((wt / "android" / "build").exists())
        self.assertFalse((wt / "android" / "app" / "build").exists())
        self.assertTrue(any("--stop" in w for w in out["warnings"]), out)
        self.assertEqual(self.state()["status"], "merged")

    def test_gradle_stop_timeout_keeps_cache_but_merge_completes(self):
        wt = self.ready()
        cache = self.seed(wt, gradlew_exit=0)
        real_run = subprocess.run

        def fake_run(cmd, **kwargs):
            if "--stop" in [str(c) for c in cmd]:
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
            return real_run(cmd, **kwargs)

        with mock.patch.object(sk_unit.subprocess, "run", fake_run):
            out = self.ok("merge")
        self.assertEqual((cache / "sentinel.txt").read_text(), "cache")
        self.assertFalse((wt / "build").exists())
        self.assertFalse((wt / "android" / "build").exists())
        self.assertFalse((wt / "android" / "core" / "build").exists())
        self.assertTrue(
            any("--stop" in w and "tempo esgotado" in w for w in out["warnings"]), out)
        self.assertEqual(self.state()["status"], "merged")

    def test_cleanup_runs_even_when_canonical_is_dirty(self):
        wt = self.ready()
        cache = self.seed(wt, gradlew_exit=0)
        sh(self.can, "git", "switch", "-q", "-c", "outra")
        out = self.ok("merge")
        self.assertFalse(cache.exists())
        self.assertTrue(out["cleanup_pending"])
        self.assertEqual(self.state()["status"], "merged")

    def test_cache_removal_waits_for_live_writer_and_concludes_after_exit(self):
        """BUG-290: com o escritor falso vivo o rmtree falha; só depois de ele sair a remoção conclui."""
        wt = self.ready()
        cache = self.seed(wt, gradlew_exit=0)
        writer = {"alive": True, "polls": 0, "failures": 0}
        polls = []

        def writers(_cache, deadline=None):
            writer["polls"] += 1
            if writer["polls"] >= 3:
                writer["alive"] = False  # o daemon sai após algumas consultas
            polls.append(writer["alive"])
            return [4321] if writer["alive"] else []

        real_rmtree = sk_unit.shutil.rmtree

        def racing(path, *args, **kwargs):
            if Path(path) == cache and writer["alive"]:
                writer["failures"] += 1
                (cache / "daemon.lock").write_text("lock")  # o daemon ainda grava no cache
                raise OSError(errno.ENOTEMPTY, "Directory not empty", str(path))
            return real_rmtree(path)

        sleep = mock.Mock()
        with mock.patch.object(sk_unit, "gradle_cache_processes", writers), \
                mock.patch.object(sk_unit, "GRADLE_STOP_POLL_SECONDS", 0), \
                mock.patch.object(sk_unit.time, "sleep", sleep), \
                mock.patch.object(sk_unit.shutil, "rmtree", racing):
            out = self.ok("merge")
        self.assertEqual(writer["failures"], 0)  # nenhuma remoção enquanto o escritor vive
        self.assertEqual(polls, [True, True, False])
        self.assertFalse(cache.exists())
        # Conta só as esperas do poll do Gradle (GRADLE_STOP_POLL_SECONDS = 0): o patch troca o
        # time.sleep global, e o Popen.wait(timeout=...) da stdlib também chama sleep enquanto espera
        # git/gh/gradlew — contar tudo tornava o teste instável (falhava com 96 != 2).
        self.assertEqual(sum(1 for call in sleep.call_args_list if call.args == (0,)), 2)
        self.assertIn("cache_gradle_removido", out["done"])
        self.assertFalse(any("ainda usam o cache" in w for w in out.get("warnings", [])), out)

    def test_remove_retries_after_transient_failure_and_concludes(self):
        """BUG-290: rmtree que falha uma vez com o daemon recriando arquivo é repetido e conclui."""
        wt = self.ready()
        cache = self.seed(wt, gradlew_exit=0)
        failures = []
        real_rmtree = sk_unit.shutil.rmtree

        def flaky(path, *args, **kwargs):
            if Path(path) == cache and not failures:
                failures.append(Path(path))
                (cache / "daemon.lock").write_text("lock")
                raise OSError(errno.ENOTEMPTY, "Directory not empty", str(path))
            return real_rmtree(path)

        with mock.patch.object(sk_unit, "gradle_cache_processes", return_value=[]), \
                mock.patch.object(sk_unit, "GRADLE_STOP_POLL_SECONDS", 0), \
                mock.patch.object(sk_unit.time, "sleep", mock.Mock()), \
                mock.patch.object(sk_unit.shutil, "rmtree", flaky):
            out = self.ok("merge")
        self.assertFalse(cache.exists())
        self.assertEqual(len(failures), 1)
        self.assertIn("cache_gradle_removido", out["done"])
        self.assertFalse(
            any("resíduo" in w and str(cache) in w for w in out.get("warnings", [])), out)

    def test_missing_inner_file_during_rmtree_is_not_success_until_target_is_gone(self):
        """BUG-290: FileNotFoundError com a raiz presente repete; só alvo ausente é sucesso."""
        wt = self.ready()
        cache = self.seed(wt, gradlew_exit=0)
        attempts = []
        real_rmtree = sk_unit.shutil.rmtree

        def racing(path, *args, **kwargs):
            if Path(path) == cache and not attempts:
                attempts.append(Path(path))
                (cache / "sumiu.txt").write_text("x")
                (cache / "sumiu.txt").unlink()  # o daemon apagou um arquivo interno
                raise FileNotFoundError(errno.ENOENT, "No such file or directory",
                                        str(cache / "sumiu.txt"))
            return real_rmtree(path)

        with mock.patch.object(sk_unit, "gradle_cache_processes", return_value=[]), \
                mock.patch.object(sk_unit, "GRADLE_STOP_POLL_SECONDS", 0), \
                mock.patch.object(sk_unit.time, "sleep", mock.Mock()), \
                mock.patch.object(sk_unit.shutil, "rmtree", racing):
            out = self.ok("merge")
        self.assertFalse(cache.exists())
        self.assertEqual(len(attempts), 1)
        self.assertIn("cache_gradle_removido", out["done"])
        self.assertFalse(
            any("resíduo" in w and str(cache) in w for w in out.get("warnings", [])), out)

    def test_persistent_missing_inner_file_reports_residual_instead_of_false_success(self):
        """BUG-290: FileNotFoundError persistente com a raiz presente não vira sucesso silencioso."""
        wt = self.ready()
        cache = self.seed(wt, gradlew_exit=0)
        attempts = []
        real_rmtree = sk_unit.shutil.rmtree

        def broken(path, *args, **kwargs):
            if Path(path) != cache:
                return real_rmtree(path)
            attempts.append(Path(path))
            raise FileNotFoundError(errno.ENOENT, "No such file or directory",
                                    str(cache / "sumiu.txt"))

        with mock.patch.object(sk_unit, "gradle_cache_processes", return_value=[]), \
                mock.patch.object(sk_unit, "GRADLE_STOP_POLL_SECONDS", 0), \
                mock.patch.object(sk_unit.time, "sleep", mock.Mock()), \
                mock.patch.object(sk_unit.shutil, "rmtree", broken):
            out = self.ok("merge")
        self.assertTrue(cache.is_dir())
        self.assertEqual(len(attempts), sk_unit.CACHE_REMOVE_ATTEMPTS)
        residual = [w for w in out["warnings"] if "resíduo" in w and str(cache) in w]
        self.assertEqual(len(residual), 1, out)
        self.assertNotIn("cache_gradle_removido", out["done"])
        self.assertEqual(self.state()["status"], "merged")

    def test_gradle_process_scan_filters_java_and_other_caches(self):
        """BUG-290: só processo Java com o cache exato da unidade (ucomm; limites dos dois lados)."""
        output = "\n".join([
            "  100 java /usr/bin/java -cp /base/.gradle-US-001/wrapper/dists/gradle/lib/x.jar "
            "org.gradle.launcher.daemon.bootstrap.GradleDaemon",
            "  101 node /usr/bin/node -e GRADLE_USER_HOME=/base/.gradle-US-001",
            "  102 java /usr/bin/java -cp /base/.gradle-US-0010/lib/x.jar org.gradle.launcher.daemon",
            "  103 java /usr/bin/java -cp /base/.gradle-US-001/caches/modules-2/x.jar "
            "org.jetbrains.kotlin.daemon.KotlinCompileDaemon",
            "  104 javac /usr/bin/javac /base/.gradle-US-001/x.jar",
            "  105 java /Applications/Android Studio.app/Contents/jbr/Contents/Home/bin/java "
            "-cp /base/.gradle-US-001/wrapper/dists/gradle/lib/y.jar GradleDaemon",
            "  106 java /usr/bin/java -cp /outro/base/.gradle-US-001/x.jar GradleDaemon",
        ])
        proc = subprocess.CompletedProcess([], 0, output, "")
        with mock.patch.object(sk_unit, "run", return_value=proc) as fake:
            pids = sk_unit.gradle_cache_processes(Path("/base/.gradle-US-001"))
        self.assertEqual(pids, [100, 103, 105])
        self.assertEqual(fake.call_args.args[0][:2], ["ps", "-A"])
        self.assertIn("pid=,ucomm=,command=", fake.call_args.args[0])

    def test_gradle_cache_process_query_respects_wait_deadline(self):
        """BUG-290: o orçamento da espera cobre a consulta e o fallback sem `-E` (relógio controlado)."""
        clock = [100.0]
        timeouts = []

        def slow_run(cmd, cwd=None, timeout=300, env=None):
            timeouts.append(timeout)
            clock[0] += timeout  # a consulta consome todo o orçamento restante
            return subprocess.CompletedProcess(cmd, 1, "", "ps recusou -E")

        with mock.patch.object(sk_unit, "run", slow_run), \
                mock.patch.object(sk_unit.time, "monotonic", lambda: clock[0]):
            with self.assertRaises(OSError):
                sk_unit.gradle_cache_processes(Path("/base/.gradle-US-001"), deadline=130.0)
        self.assertEqual(len(timeouts), 1)
        self.assertLessEqual(timeouts[0], 30)

    def test_wait_uses_remaining_budget_in_slow_query_and_proceeds(self):
        """BUG-290: consulta lenta estoura os 30 s, avisa e a remoção segue (não bloqueia o merge)."""
        ctx = self.fake_ctx(self.root / "wts" / "run" / "US-001", self.root / "wts" / "run")
        clock, sleeps = [0.0], []

        def slow_query(_cache, deadline=None):
            clock[0] += 40
            return [4321]

        with mock.patch.object(sk_unit, "gradle_cache_processes", slow_query), \
                mock.patch.object(sk_unit.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(sk_unit.time, "sleep", sleeps.append):
            self.assertFalse(sk_unit._wait_gradle_cache_idle(ctx, Path("/base/.gradle-US-001")))
        self.assertEqual(sleeps, [])
        self.assertTrue(any("ainda usam o cache" in w for w in ctx.warnings), ctx.warnings)

    def test_wait_shares_one_budget_across_queries_and_pauses(self):
        """BUG-290: consultas sucessivas e pausas consomem o mesmo orçamento, com deadline decrescente.

        Cada consulta gasta 5 s do relógio e a pausa gasta 0,5 s; o `deadline` repassado a
        `gradle_cache_processes` tem de encolher a cada rodada e a espera terminar perto de 30 s
        (não antes, nem muito depois), provando o orçamento único.
        """
        ctx = self.fake_ctx(self.root / "wts" / "run" / "US-001", self.root / "wts" / "run")
        clock, budgets, sleeps = [0.0], [], []

        def live_query(_cache, deadline=None):
            budgets.append(None if deadline is None else deadline - clock[0])
            clock[0] += 5.0  # cada consulta consome parte do relógio
            return [4321]

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        with mock.patch.object(sk_unit, "gradle_cache_processes", live_query), \
                mock.patch.object(sk_unit.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(sk_unit.time, "sleep", fake_sleep):
            self.assertFalse(sk_unit._wait_gradle_cache_idle(ctx, Path("/base/.gradle-US-001")))
        self.assertNotIn(None, budgets)  # o deadline é repassado em toda consulta
        self.assertEqual(budgets[0], sk_unit.GRADLE_STOP_WAIT_SECONDS)
        self.assertTrue(all(a > b for a, b in zip(budgets, budgets[1:])), budgets)
        self.assertEqual(len(budgets), 6)
        self.assertLess(budgets[-1], 5.0)  # última consulta já com quase todo o orçamento gasto
        self.assertEqual(sleeps, [0.5] * 5)
        self.assertGreaterEqual(clock[0], sk_unit.GRADLE_STOP_WAIT_SECONDS)
        self.assertLess(clock[0], sk_unit.GRADLE_STOP_WAIT_SECONDS + 5.0)
        self.assertTrue(any("ainda usam o cache" in w for w in ctx.warnings), ctx.warnings)

    def test_java_process_that_never_exits_keeps_cache_with_residual_size(self):
        """BUG-290: escritor que nunca sai → retries esgotam (falha depende dele vivo) e resíduo avisado."""
        wt = self.ready()
        cache = self.seed(wt, gradlew_exit=0)
        clock = [0.0]
        writer = {"failures": 0}
        attempted = []

        def writers(_cache, deadline=None):
            clock[0] += sk_unit.GRADLE_STOP_WAIT_SECONDS + 1  # consulta estoura o orçamento
            return [98765]

        real_rmtree = sk_unit.shutil.rmtree

        def failing(path, *args, **kwargs):
            if Path(path) != cache:
                return real_rmtree(path)
            attempted.append(Path(path))
            writer["failures"] += 1
            (cache / "daemon.lock").write_text("lock")  # ainda gravando: falha real
            raise OSError(errno.ENOTEMPTY, "Directory not empty", str(path))

        with mock.patch.object(sk_unit, "gradle_cache_processes", writers), \
                mock.patch.object(sk_unit.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(sk_unit.time, "sleep", mock.Mock()), \
                mock.patch.object(sk_unit.shutil, "rmtree", failing):
            out = self.ok("merge")
        self.assertTrue(cache.is_dir())
        self.assertEqual(writer["failures"], sk_unit.CACHE_REMOVE_ATTEMPTS)
        self.assertEqual(len(attempted), sk_unit.CACHE_REMOVE_ATTEMPTS)
        residual = [w for w in out["warnings"] if "resíduo" in w and str(cache) in w]
        self.assertEqual(len(residual), 1, out)
        self.assertIn("9 B", residual[0])  # sentinel (5 B) + daemon.lock (4 B)
        self.assertTrue(any("ainda usam o cache Gradle" in w for w in out["warnings"]), out)
        self.assertEqual(self.state()["status"], "merged")

    def test_all_module_builds_are_removed(self):
        """BUG-290: todo `android/<módulo>/build` sai, não só `android/build`."""
        base = self.root / "wts" / "run-modules"
        wt = base / "US-001"
        for module in ("app", "core", "audio", "data"):
            module_build = wt / "android" / module / "build"
            module_build.mkdir(parents=True)
            (module_build / "sentinel.txt").write_text(module)
        ctx = self.fake_ctx(wt, base)
        sk_unit.cleanup_merged_android(ctx)
        for module in ("app", "core", "audio", "data"):
            self.assertFalse((wt / "android" / module / "build").exists(), module)
        self.assertIn("builds_removidos", ctx.done)
        self.assertEqual(ctx.warnings, [])

    def test_module_build_symlink_refuses_entire_cleanup(self):
        base = self.root / "wts" / "run-module-symlink"
        wt = base / "US-001"
        wt.mkdir(parents=True)
        cache = base / ".gradle-US-001"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("cache")
        (wt / "android" / "app").mkdir(parents=True)
        target = self.root / "module-build-elsewhere"
        target.mkdir()
        (target / "sentinel.txt").write_text("keep")
        (wt / "android" / "app" / "build").symlink_to(target, target_is_directory=True)
        (wt / "android" / "core" / "build").mkdir(parents=True)
        (wt / "android" / "core" / "build" / "sentinel.txt").write_text("core")
        record = self.root / "gradle-home-module-symlink.txt"
        gradlew = wt / "android" / "gradlew"
        gradlew.write_text(f'#!/bin/sh\nprintf %s "$GRADLE_USER_HOME" > "{record}"\nexit 0\n')
        gradlew.chmod(gradlew.stat().st_mode | stat.S_IEXEC)
        ctx = self.fake_ctx(wt, base)
        sk_unit.cleanup_merged_android(ctx)
        self.assertTrue((wt / "android" / "app" / "build").is_symlink())
        self.assertEqual((target / "sentinel.txt").read_text(), "keep")
        self.assertEqual((cache / "sentinel.txt").read_text(), "cache")
        self.assertEqual((wt / "android" / "core" / "build" / "sentinel.txt").read_text(), "core")
        self.assertFalse(record.exists())
        self.assertEqual(ctx.done, [])
        self.assertTrue(any("symlink" in w for w in ctx.warnings), ctx.warnings)

    def test_module_build_through_symlinked_module_dir_is_refused(self):
        """Build alcançado por diretório symlink resolveria fora da worktree: recusa tudo."""
        base = self.root / "wts" / "run-module-dir-symlink"
        wt = base / "US-001"
        wt.mkdir(parents=True)
        cache = base / ".gradle-US-001"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("cache")
        real_module = self.root / "module-outside"
        (real_module / "build").mkdir(parents=True)
        (real_module / "build" / "sentinel.txt").write_text("keep")
        (wt / "android").mkdir()
        (wt / "android" / "app").symlink_to(real_module, target_is_directory=True)
        ctx = self.fake_ctx(wt, base)
        sk_unit.cleanup_merged_android(ctx)
        self.assertEqual((real_module / "build" / "sentinel.txt").read_text(), "keep")
        self.assertEqual((cache / "sentinel.txt").read_text(), "cache")
        self.assertEqual(ctx.done, [])
        self.assertTrue(any("fora da worktree" in w for w in ctx.warnings), ctx.warnings)

    def test_open_sweeps_leftover_cache_of_merged_android_unit(self):
        """BUG-290: o pré-voo (`open`) remove `.gradle-<unidade>` que ficou de unidade já mesclada."""
        base = self.root / "wts" / "run"
        old = base / "US-002"
        old.mkdir(parents=True)
        cache = base / ".gradle-US-002"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("cache")
        self.set_unit("US-002", platform="android", status="merged", worktree=str(old),
                      branch="feat/us-002-outra")
        self.set_unit("US-001", platform="android")
        brief = self.root / "brief.md"
        brief.write_text("# Brief\n")
        self.ok("artifacts", "US-001", "--brief", str(brief))
        out = self.ok("open")
        self.assertFalse(cache.exists())
        self.assertIn("caches_gradle_remanescentes_removidos", out["done"])

    def test_merge_sweeps_leftover_cache_of_another_merged_unit(self):
        """BUG-290: a varredura roda no `merge` e remove o cache de OUTRA unidade já mesclada."""
        wt = self.ready()
        current_cache = self.seed(wt, gradlew_exit=0)
        other = self.root / "wts" / "run" / "US-002"
        other.mkdir(parents=True)
        other_cache = other.parent / ".gradle-US-002"
        other_cache.mkdir()
        (other_cache / "sentinel.txt").write_text("other")
        self.set_unit("US-002", platform="android", status="merged", worktree=str(other),
                      branch="feat/us-002-outra")
        out = self.ok("merge")
        self.assertFalse(current_cache.exists())
        self.assertFalse(other_cache.exists())
        # Corrente: limpeza direta; outra unidade: só a varredura poderia remover.
        self.assertIn("cache_gradle_removido", out["done"])
        self.assertIn("caches_gradle_remanescentes_removidos", out["done"])

    def test_sweep_skips_current_unit_even_when_merged(self):
        """BUG-290: a varredura nunca refaz a limpeza da unidade corrente (status merged no estado)."""
        base = self.root / "wts" / "sweep-current"
        wt = base / "US-002"
        wt.mkdir(parents=True)
        cache = base / ".gradle-US-002"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("current")
        queue = [{"id": "US-002", "platform": "android", "status": "merged", "worktree": str(wt)}]
        ctx = self.fake_ctx(base, base, unit_id="US-002", queue=queue)
        sk_unit.sweep_merged_android_caches(ctx)
        self.assertTrue(cache.is_dir(), "a varredura removeu o cache da unidade corrente")
        self.assertEqual((cache / "sentinel.txt").read_text(), "current")
        self.assertEqual(ctx.done, [])
        self.assertEqual(ctx.warnings, [])

    def test_resumed_merge_removes_current_cache_directly_not_by_sweep(self):
        """BUG-290: unidade corrente já merged fica fora da varredura; só a limpeza direta tenta."""
        wt = self.ready()
        self.ok("merge")  # PR mesclado: status merged, como numa retomada
        cache = self.seed(wt, gradlew_exit=0)
        attempted = []
        real_rmtree = sk_unit.shutil.rmtree

        def failing(path, *args, **kwargs):
            if Path(path) != cache:
                return real_rmtree(path)
            attempted.append(Path(path))
            raise OSError(errno.ENOTEMPTY, "Directory not empty", str(path))

        with mock.patch.object(sk_unit, "gradle_cache_processes", return_value=[]), \
                mock.patch.object(sk_unit.time, "sleep", mock.Mock()), \
                mock.patch.object(sk_unit.shutil, "rmtree", failing):
            out = self.ok("merge")
        self.assertTrue(cache.is_dir())
        # Se a varredura não pulasse a unidade corrente, ela repetiria as tentativas (6, não 3).
        self.assertEqual(len(attempted), sk_unit.CACHE_REMOVE_ATTEMPTS)
        self.assertNotIn("cache_gradle_removido", out["done"])
        self.assertNotIn("caches_gradle_remanescentes_removidos", out["done"])

    def test_sweep_skips_unit_with_pending_author_qa(self):
        """QA Android usa a worktree: a varredura não derruba o build do autor."""
        base = self.root / "wts" / "sweep-qa"
        wt = base / "US-002"
        wt.mkdir(parents=True)
        cache = base / ".gradle-US-002"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("qa")
        queue = [{"id": "US-002", "platform": "android", "status": "merged",
                  "worktree": str(wt), "user_test": {"needed": True, "awaiting": True}}]
        ctx = self.fake_ctx(base, base, queue=queue)
        sk_unit.sweep_merged_android_caches(ctx)
        self.assertEqual((cache / "sentinel.txt").read_text(), "qa")
        self.assertNotIn("caches_gradle_remanescentes_removidos", ctx.done)
        self.assertTrue(any("QA do autor" in w for w in ctx.warnings), ctx.warnings)

    def test_sweep_uses_full_prevalidation_and_never_runs_wrapper(self):
        """BUG-290: a varredura recusa android/gradlew/build inválidos como a limpeza pós-merge."""
        base = self.root / "wts" / "sweep-targets"
        record = self.root / "gradle-home-sweep.txt"
        script = f'#!/bin/sh\nprintf %s "$GRADLE_USER_HOME" > "{record}"\nexit 0\n'

        def fake_gradlew(path):
            path.write_text(script)
            path.chmod(path.stat().st_mode | stat.S_IEXEC)

        for kind in ("android", "gradlew", "build"):
            with self.subTest(kind=kind):
                wt = base / kind / "US-002"
                wt.mkdir(parents=True)
                cache = wt.parent / ".gradle-US-002"
                cache.mkdir()
                (cache / "sentinel.txt").write_text("cache")
                real = self.root / f"sweep-real-{kind}"
                real.mkdir()
                if kind == "android":
                    fake_gradlew(real / "gradlew")
                    (real / "build").mkdir()
                    (real / "build" / "sentinel.txt").write_text("build")
                    (wt / "android").symlink_to(real, target_is_directory=True)
                else:
                    (wt / "android").mkdir()
                    if kind == "gradlew":
                        (wt / "android" / "build").mkdir()
                        (wt / "android" / "build" / "sentinel.txt").write_text("build")
                        fake_gradlew(real / "gradlew")
                        (wt / "android" / "gradlew").symlink_to(real / "gradlew")
                    else:
                        (real / "sentinel.txt").write_text("keep")
                        (wt / "android" / "build").symlink_to(real, target_is_directory=True)
                queue = [{"id": "US-002", "platform": "android", "status": "merged",
                          "worktree": str(wt)}]
                ctx = self.fake_ctx(base, base, queue=queue)
                sk_unit.sweep_merged_android_caches(ctx)
                self.assertEqual((cache / "sentinel.txt").read_text(), "cache", kind)
                if kind == "android":
                    self.assertEqual((real / "build" / "sentinel.txt").read_text(), "build")
                elif kind == "gradlew":
                    self.assertTrue((real / "gradlew").is_file())
                else:
                    self.assertEqual((real / "sentinel.txt").read_text(), "keep")
                self.assertFalse(record.exists(), kind)
                self.assertEqual(ctx.done, [], kind)
                self.assertTrue(
                    any("varredura de cache Android recusada" in w for w in ctx.warnings),
                    ctx.warnings)

    def _integration_sweep_fixture(self, base, phase="merged", wt_name="US-002-integration-abcdef012345",
                                   cache_symlink=False, history=False, qa_pending=False,
                                   build_symlink=False):
        other = base / "US-002"
        other.mkdir(parents=True, exist_ok=True)
        integration_wt = base / wt_name
        integration_wt.mkdir(parents=True, exist_ok=True)
        gradlew = integration_wt / "android" / "gradlew"
        gradlew.parent.mkdir(parents=True, exist_ok=True)
        gradlew.write_text('#!/bin/sh\nexit 0\n')
        gradlew.chmod(gradlew.stat().st_mode | stat.S_IEXEC)
        if build_symlink:
            real_build = base / "real-module-build"
            real_build.mkdir(parents=True, exist_ok=True)
            (real_build / "sentinel.txt").write_text("keep")
            (integration_wt / "android" / "app").mkdir(parents=True, exist_ok=True)
            (integration_wt / "android" / "app" / "build").symlink_to(
                real_build, target_is_directory=True)
        cache = base / f".gradle-{wt_name}"
        if cache_symlink:
            real = base / "real-integration-cache"
            real.mkdir(exist_ok=True)
            (real / "sentinel.txt").write_text("keep")
            cache.symlink_to(real, target_is_directory=True)
        else:
            cache.mkdir(parents=True, exist_ok=True)
            (cache / "sentinel.txt").write_text("integration cache")
        delivery = {"phase": phase,
                    "integration": {"worktree": None if history else str(integration_wt)}}
        if history:
            delivery["integration_history"] = [{"worktree": str(integration_wt)}]
        unit = {"id": "US-002", "platform": "android", "status": "merged",
                "worktree": str(other), "delivery": delivery}
        if qa_pending:
            unit["user_test"] = {"needed": True, "awaiting": True}
        queue = [unit]
        return cache, self.fake_ctx(base, base, unit_id="US-001", queue=queue)

    def test_sweep_removes_leftover_integration_cache_of_merged_unit(self):
        """BUG-293: resíduo da worktree de integração de outra unidade sai na varredura."""
        cache, ctx = self._integration_sweep_fixture(self.root / "wts" / "run-int")
        sk_unit.sweep_merged_android_caches(ctx)
        self.assertFalse(cache.exists())
        self.assertIn("caches_gradle_remanescentes_removidos", ctx.done)

    def test_sweep_keeps_integration_cache_while_integration_pending(self):
        """BUG-293: integração ainda pendente (entrega não merged) não tem o cache tocado."""
        cache, ctx = self._integration_sweep_fixture(
            self.root / "wts" / "run-int-pending", phase="merged_pending_validation")
        sk_unit.sweep_merged_android_caches(ctx)
        self.assertTrue((cache / "sentinel.txt").is_file())
        self.assertEqual(ctx.done, [])

    def test_sweep_refuses_integration_cache_with_bad_name_and_symlink(self):
        """BUG-293: nome fora do padrão e cache symlink recusam a varredura de integração."""
        cache, ctx = self._integration_sweep_fixture(
            self.root / "wts" / "run-int-badname", wt_name="US-002-integration-XYZ")
        sk_unit.sweep_merged_android_caches(ctx)
        self.assertTrue((cache / "sentinel.txt").is_file())
        self.assertEqual(ctx.done, [])
        self.assertTrue(any("fora do padrão" in w for w in ctx.warnings), ctx.warnings)
        cache, ctx = self._integration_sweep_fixture(
            self.root / "wts" / "run-int-symlink", cache_symlink=True)
        sk_unit.sweep_merged_android_caches(ctx)
        self.assertTrue(cache.is_symlink())
        self.assertEqual((cache / "sentinel.txt").read_text(), "keep")
        self.assertEqual(ctx.done, [])
        self.assertTrue(
            any("varredura de cache de integração recusada" in w for w in ctx.warnings),
            ctx.warnings)

    def test_sweep_removes_leftover_integration_history_cache(self):
        """Review #782-2: cache de alvo arquivado por integration-supersede também sai."""
        cache, ctx = self._integration_sweep_fixture(self.root / "wts" / "run-int-history",
                                                     history=True)
        sk_unit.sweep_merged_android_caches(ctx)
        self.assertFalse(cache.exists())
        self.assertIn("caches_gradle_remanescentes_removidos", ctx.done)

    def test_sweep_keeps_integration_cache_with_author_qa_pending(self):
        """Review #782-7: QA do autor pendente preserva também o cache de integração."""
        cache, ctx = self._integration_sweep_fixture(self.root / "wts" / "run-int-qa",
                                                     qa_pending=True)
        sk_unit.sweep_merged_android_caches(ctx)
        self.assertTrue((cache / "sentinel.txt").is_file())
        self.assertEqual(ctx.done, [])
        self.assertTrue(any("QA do autor ainda pendente" in w for w in ctx.warnings), ctx.warnings)

    def test_sweep_integration_cache_only_survives_symlink_build(self):
        """Review #782-3: modo cache-only — build symlink na WT de integração não recusa o cache."""
        cache, ctx = self._integration_sweep_fixture(self.root / "wts" / "run-int-buildlink",
                                                     build_symlink=True)
        sk_unit.sweep_merged_android_caches(ctx)
        self.assertFalse(cache.exists())
        self.assertTrue((self.root / "wts" / "run-int-buildlink" / "real-module-build"
                         / "sentinel.txt").is_file())

    def test_open_sweeps_leftover_integration_cache_of_merged_unit(self):
        """Review #782-7: o `open` (pré-voo) remove o cache de integração que ficou para trás."""
        base = self.root / "wts" / "run"
        cache, _ctx = self._integration_sweep_fixture(base)
        unit = {"id": "US-002", "platform": "android", "status": "merged",
                "worktree": str(base / "US-002"),
                "delivery": {"phase": "merged",
                             "merge": {"status": "confirmed", "receipt": {"merge_commit": "f" * 40}},
                             "integration": {"worktree": str(base / "US-002-integration-abcdef012345")}}}
        st = sk_state.load_state(self.run_dir)
        next(u for u in st["queue"] if u["id"] == "US-001").update(platform="android")
        st["queue"].append(unit)
        sk_state.save_state(self.run_dir, st)
        brief = self.root / "brief.md"
        brief.write_text("# Brief\n")
        self.ok("artifacts", "US-001", "--brief", str(brief))
        out = self.ok("open")
        self.assertFalse(cache.exists())
        self.assertIn("caches_gradle_remanescentes_removidos", out["done"])

    def test_sweep_skips_unit_with_unresolvable_path_and_removes_next(self):
        """Review #784-3: falha de resolve numa unidade pula só ela; a varredura continua."""
        base = self.root / "wts" / "sweep-resolve-loop"
        bad = base / "US-099"
        bad.mkdir(parents=True)
        wt = base / "US-098"
        wt.mkdir()
        gradlew = wt / "android" / "gradlew"
        gradlew.parent.mkdir(parents=True)
        gradlew.write_text('#!/bin/sh\nexit 0\n')
        gradlew.chmod(gradlew.stat().st_mode | stat.S_IEXEC)
        cache = base / ".gradle-US-098"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("cache")
        queue = [{"id": "US-099", "platform": "android", "status": "merged",
                  "worktree": str(bad)},
                 {"id": "US-098", "platform": "android", "status": "merged",
                  "worktree": str(wt)}]
        ctx = self.fake_ctx(base, base, unit_id="US-001", queue=queue)
        real_resolve = Path.resolve

        def flaky_resolve(self_path, *args, **kwargs):
            if "US-099" in str(self_path):
                raise RuntimeError("Symlink loop from " + str(self_path))
            return real_resolve(self_path, *args, **kwargs)

        with mock.patch.object(Path, "resolve", flaky_resolve):
            sk_unit.sweep_merged_android_caches(ctx)
        self.assertFalse(cache.exists())
        self.assertTrue(any("pulou US-099" in w for w in ctx.warnings), ctx.warnings)
        self.assertIn("caches_gradle_remanescentes_removidos", ctx.done)

    def test_sweep_refuses_symlink_outside_base_and_unmerged_unit(self):
        base = self.root / "wts" / "sweep"
        wt = base / "US-002"
        wt.mkdir(parents=True)
        target = self.root / "sweep-cache-target"
        target.mkdir()
        (target / "sentinel.txt").write_text("keep")
        (base / ".gradle-US-002").symlink_to(target, target_is_directory=True)
        active = base / "US-001"
        active.mkdir()
        active_cache = base / ".gradle-US-001"
        active_cache.mkdir()
        (active_cache / "sentinel.txt").write_text("active")
        outside = self.root / "sweep-outside" / "US-003"
        outside.mkdir(parents=True)
        outside_cache = outside.parent / ".gradle-US-003"
        outside_cache.mkdir()
        (outside_cache / "sentinel.txt").write_text("outside")
        queue = [
            {"id": "US-001", "platform": "android", "status": "in_progress",
             "worktree": str(active)},
            {"id": "US-002", "platform": "android", "status": "merged", "worktree": str(wt)},
            {"id": "US-003", "platform": "android", "status": "merged", "worktree": str(outside)},
            {"id": "US-004", "platform": "ios", "status": "merged", "worktree": str(base / "US-004")},
        ]
        ctx = self.fake_ctx(base, base, unit_id="US-001", queue=queue)
        sk_unit.sweep_merged_android_caches(ctx)
        self.assertEqual((target / "sentinel.txt").read_text(), "keep")
        self.assertEqual((active_cache / "sentinel.txt").read_text(), "active")
        self.assertEqual((outside_cache / "sentinel.txt").read_text(), "outside")
        self.assertNotIn("caches_gradle_remanescentes_removidos", ctx.done)
        self.assertTrue(any("symlink" in w for w in ctx.warnings), ctx.warnings)
        self.assertTrue(any("fora da base" in w for w in ctx.warnings), ctx.warnings)

    def test_target_outside_run_base_is_refused(self):
        base = self.root / "base"
        base.mkdir()
        wt = self.root / "outside" / "US-001"
        wt.mkdir(parents=True)
        cache = wt.parent / ".gradle-US-001"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("keep")
        (wt / "build").mkdir()
        (wt / "build" / "sentinel.txt").write_text("keep")
        ctx = self.fake_ctx(wt, base)
        sk_unit.cleanup_merged_android(ctx)
        self.assertEqual((cache / "sentinel.txt").read_text(), "keep")
        self.assertEqual((wt / "build" / "sentinel.txt").read_text(), "keep")
        self.assertTrue(any("fora da base" in w for w in ctx.warnings), ctx.warnings)

    def test_global_gradle_home_is_never_touched(self):
        home = self.root / "home"
        global_cache = home / ".gradle"
        global_cache.mkdir(parents=True)
        (global_cache / "sentinel.txt").write_text("keep")
        wt = global_cache / "US-001"
        wt.mkdir()
        cache = global_cache / ".gradle-US-001"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("keep")
        (wt / "build").mkdir()
        (wt / "build" / "sentinel.txt").write_text("keep")
        ctx = self.fake_ctx(wt, global_cache)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            sk_unit.cleanup_merged_android(ctx)
        self.assertEqual((global_cache / "sentinel.txt").read_text(), "keep")
        self.assertEqual((cache / "sentinel.txt").read_text(), "keep")
        self.assertEqual((wt / "build" / "sentinel.txt").read_text(), "keep")
        self.assertTrue(any("cache Gradle global" in w for w in ctx.warnings), ctx.warnings)

    def test_missing_artifacts_are_noop(self):
        wt = self.root / "wts" / "run" / "US-001"
        wt.mkdir(parents=True)
        ctx = self.fake_ctx(wt, self.root / "wts" / "run")
        sk_unit.cleanup_merged_android(ctx)
        self.assertEqual(ctx.warnings, [])
        self.assertEqual(ctx.done, [])

    def test_build_symlink_refuses_everything_without_running_gradlew(self):
        base = self.root / "wts" / "run-build-symlink"
        wt = base / "US-001"
        wt.mkdir(parents=True)
        cache = base / ".gradle-US-001"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("cache")
        target = self.root / "build-elsewhere"
        target.mkdir()
        (target / "sentinel.txt").write_text("keep")
        (wt / "build").symlink_to(target, target_is_directory=True)
        (wt / "android").mkdir()
        (wt / "android" / "build").mkdir()
        (wt / "android" / "build" / "sentinel.txt").write_text("android build")
        record = self.root / "gradle-home-build-symlink.txt"
        gradlew = wt / "android" / "gradlew"
        gradlew.write_text(f'#!/bin/sh\nprintf %s "$GRADLE_USER_HOME" > "{record}"\nexit 0\n')
        gradlew.chmod(gradlew.stat().st_mode | stat.S_IEXEC)
        ctx = self.fake_ctx(wt, base)
        sk_unit.cleanup_merged_android(ctx)
        self.assertTrue((wt / "build").is_symlink())
        self.assertEqual((target / "sentinel.txt").read_text(), "keep")
        self.assertEqual((cache / "sentinel.txt").read_text(), "cache")
        self.assertEqual((wt / "android" / "build" / "sentinel.txt").read_text(), "android build")
        self.assertFalse(record.exists())
        self.assertEqual(ctx.done, [])
        self.assertTrue(any("symlink" in w for w in ctx.warnings), ctx.warnings)

    def test_android_build_symlink_refuses_everything_without_running_gradlew(self):
        base = self.root / "wts" / "run-android-build-symlink"
        wt = base / "US-001"
        wt.mkdir(parents=True)
        cache = base / ".gradle-US-001"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("cache")
        (wt / "build").mkdir()
        (wt / "build" / "sentinel.txt").write_text("build")
        (wt / "android").mkdir()
        target = self.root / "android-build-elsewhere"
        target.mkdir()
        (target / "sentinel.txt").write_text("keep")
        (wt / "android" / "build").symlink_to(target, target_is_directory=True)
        record = self.root / "gradle-home-android-build-symlink.txt"
        gradlew = wt / "android" / "gradlew"
        gradlew.write_text(f'#!/bin/sh\nprintf %s "$GRADLE_USER_HOME" > "{record}"\nexit 0\n')
        gradlew.chmod(gradlew.stat().st_mode | stat.S_IEXEC)
        ctx = self.fake_ctx(wt, base)
        sk_unit.cleanup_merged_android(ctx)
        self.assertTrue((wt / "android" / "build").is_symlink())
        self.assertEqual((target / "sentinel.txt").read_text(), "keep")
        self.assertEqual((cache / "sentinel.txt").read_text(), "cache")
        self.assertEqual((wt / "build" / "sentinel.txt").read_text(), "build")
        self.assertFalse(record.exists())
        self.assertEqual(ctx.done, [])
        self.assertTrue(any("symlink" in w for w in ctx.warnings), ctx.warnings)

    def test_android_and_gradlew_symlinks_refuse_before_any_removal(self):
        for kind in ("android", "gradlew"):
            with self.subTest(kind=kind):
                base = self.root / "wts" / f"run-{kind}"
                wt = base / "US-001"
                wt.mkdir(parents=True)
                cache = base / ".gradle-US-001"
                cache.mkdir()
                (cache / "sentinel.txt").write_text("cache")
                (wt / "build").mkdir()
                (wt / "build" / "sentinel.txt").write_text("build")
                record = self.root / f"gradle-home-{kind}.txt"
                script = f'#!/bin/sh\nprintf %s "$GRADLE_USER_HOME" > "{record}"\nexit 0\n'
                if kind == "android":
                    real_android = self.root / f"android-real-{kind}"
                    real_android.mkdir()
                    gradlew = real_android / "gradlew"
                    gradlew.write_text(script)
                    gradlew.chmod(gradlew.stat().st_mode | stat.S_IEXEC)
                    (real_android / "build").mkdir()
                    (real_android / "build" / "sentinel.txt").write_text("android build")
                    (wt / "android").symlink_to(real_android, target_is_directory=True)
                else:
                    (wt / "android").mkdir()
                    (wt / "android" / "build").mkdir()
                    (wt / "android" / "build" / "sentinel.txt").write_text("android build")
                    elsewhere = self.root / f"gradlew-elsewhere-{kind}"
                    elsewhere.mkdir()
                    target_gradlew = elsewhere / "gradlew"
                    target_gradlew.write_text(script)
                    target_gradlew.chmod(target_gradlew.stat().st_mode | stat.S_IEXEC)
                    (wt / "android" / "gradlew").symlink_to(target_gradlew)
                ctx = self.fake_ctx(wt, base)
                sk_unit.cleanup_merged_android(ctx)
                self.assertEqual((cache / "sentinel.txt").read_text(), "cache")
                self.assertEqual((wt / "build" / "sentinel.txt").read_text(), "build")
                android_build = (self.root / f"android-real-{kind}" / "build" if kind == "android"
                                 else wt / "android" / "build")
                self.assertEqual((android_build / "sentinel.txt").read_text(), "android build")
                self.assertFalse(record.exists())
                self.assertTrue(any("symlink" in w for w in ctx.warnings), ctx.warnings)

    def test_resolve_failure_warns_and_merge_still_completes(self):
        wt = self.ready()
        cache = self.seed(wt, gradlew_exit=0)
        real_resolve = Path.resolve

        def flaky(path, *args, **kwargs):
            if str(path) == str(wt):
                raise OSError("link loop simulado")
            return real_resolve(path, *args, **kwargs)

        with mock.patch.object(Path, "resolve", flaky):
            out = self.ok("merge")
        self.assertEqual(self.state()["status"], "merged")
        self.assertTrue(
            any("limpeza pós-merge Android falhou" in w for w in out["warnings"]), out)
        self.assertEqual((cache / "sentinel.txt").read_text(), "cache")


class ConcurrentIntegrationTests(Base):
    def ready(self, foundation=False, qa=False):
        wt = self.android_with_pr(foundation)
        self.final_review()
        if foundation:
            self.design_approve()
        if qa:
            self.ok("qa-prepare")
            self.accept_qa()
        return wt

    def design_approve(self):
        self.ok("design-review", "US-001", "--request")
        self.ok("design-review", "US-001", "--request-id", self.state()["design_review"]["id"], "--approve", "desenho aprovado")

    def race(self, lost=False):
        original = sk_unit.run
        advanced = []
        def run(cmd, cwd=None, timeout=300):
            if cmd[:3] == ["gh", "pr", "merge"] and not advanced:
                advanced.append(True)
                self.advance_main()
            result = original(cmd, cwd, timeout)
            if lost and cmd[:3] == ["gh", "pr", "merge"]:
                return subprocess.CompletedProcess(cmd, 1, "", "resposta perdida")
            return result
        with mock.patch.object(sk_unit, "run", run):
            self.fails("merge", "not_mergeable" if lost else "integration_pending")
        if lost:
            self.fails("merge", "integration_pending")
        self.assertEqual(self.state()["status"], "merged_pending_validation")
        self.assertEqual(self.state()["pr"]["state"], "MERGED")
        self.assertEqual(self.notify.call_count, 0)
        return self.state()["delivery"]["merge"]["receipt"]["merge_commit"]

    def prepare_checks(self):
        prepared = self.ok("integration-prepare")
        self.ok("integration-checks")
        return prepared

    def test_concurrent_base_has_real_merge_validation_path_and_preserves_source(self):
        source = self.ready()
        source_head = sh(source, "git", "rev-parse", "HEAD")
        merge = self.race()
        self.fails("merge", "integration_pending")
        prepared = self.prepare_checks()
        self.assertEqual(sh(prepared["worktree"], "git", "rev-parse", "HEAD"), merge)
        self.assertEqual(sh(source, "git", "rev-parse", "HEAD"), source_head)
        self.final_review()
        self.ok("integration-complete")
        self.ok("merge")
        self.ok("integration-complete")
        self.assertEqual(self.state()["status"], "merged")
        self.assertEqual(self.notify.call_count, 1)
        self.assertTrue(Path(source).is_dir())

    def test_integration_checks_without_integration_commands_fails_citing_key(self):
        self.ready()
        self.race()
        self.ok("integration-prepare")
        self.write_config(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            '[delivery.android]\neach_sha = ["make android-test"]\n'
        )
        code, out = self.call("integration-checks")
        self.assertEqual(code, 2, out)
        self.assertIn("delivery.android.integration", out["failed"]["detail"])

    def test_integration_checks_rejects_integration_missing_each_sha_or_candidate(self):
        self.ready()
        self.race()
        self.ok("integration-prepare")
        self.write_config(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            '[delivery.android]\n'
            'each_sha = ["make android-test", "make parity"]\n'
            'candidate = ["make test-all"]\n'
            'integration = ["make android-test"]\n'
        )
        code, out = self.call("integration-checks")
        self.assertEqual(code, 2, out)
        detail = out["failed"]["detail"]
        self.assertIn("delivery.android.integration", detail)
        self.assertIn("make parity", detail)

    def test_integration_complete_removes_source_cache_and_builds(self):
        source = Path(self.ready())
        cache = source.parent / f".gradle-{source.name}"
        cache.mkdir()
        (cache / "sentinel.txt").write_text("cache")
        (source / "build").mkdir()
        (source / "build" / "sentinel.txt").write_text("build")
        (source / "android").mkdir()
        (source / "android" / "build").mkdir()
        (source / "android" / "build" / "sentinel.txt").write_text("android build")
        record = self.root / "gradle-home-integration.txt"
        gradlew = source / "android" / "gradlew"
        gradlew.write_text(f'#!/bin/sh\nprintf %s "$GRADLE_USER_HOME" > "{record}"\nexit 0\n')
        gradlew.chmod(gradlew.stat().st_mode | stat.S_IEXEC)
        self.race()
        self.prepare_checks()
        self.final_review()
        self.ok("integration-complete")
        self.assertFalse(cache.exists())
        self.assertFalse((source / "build").exists())
        self.assertFalse((source / "android" / "build").exists())
        self.assertTrue(source.is_dir())
        self.assertEqual(record.read_text(), str(cache))
        self.assertEqual(self.state()["status"], "merged")
        self.assertEqual(self.notify.call_count, 1)

    def test_integration_complete_sweeps_leftover_cache_of_another_merged_unit(self):
        """BUG-290: a varredura roda em `integration-complete` e remove o cache de outra unidade."""
        self.ready()
        self.race()
        self.prepare_checks()
        other = self.root / "wts" / "run" / "US-002"
        other.mkdir(parents=True)
        other_cache = other.parent / ".gradle-US-002"
        other_cache.mkdir()
        (other_cache / "sentinel.txt").write_text("other")
        self.set_unit("US-002", platform="android", status="merged", worktree=str(other),
                      branch="feat/us-002-outra")
        self.final_review()
        out = self.ok("integration-complete")
        self.assertFalse(other_cache.exists())
        self.assertIn("caches_gradle_remanescentes_removidos", out["done"])

    def test_integration_complete_removes_integration_cache(self):
        """BUG-293: o cache irmão da worktree de integração sai no integration-complete."""
        self.ready()
        self.race()
        prepared = self.prepare_checks()
        integration_wt = Path(prepared["worktree"])
        integration_cache = integration_wt.parent / f".gradle-{integration_wt.name}"
        integration_cache.mkdir()
        (integration_cache / "sentinel.txt").write_text("integration cache")
        record = self.root / "gradle-home-integration-cache.txt"
        gradlew = integration_wt / "android" / "gradlew"
        gradlew.parent.mkdir(parents=True, exist_ok=True)
        gradlew.write_text(f'#!/bin/sh\nprintf %s "$GRADLE_USER_HOME" > "{record}"\nexit 0\n')
        gradlew.chmod(gradlew.stat().st_mode | stat.S_IEXEC)
        self.final_review()
        self.ok("integration-complete")
        self.assertFalse(integration_cache.exists())
        self.assertEqual(record.read_text(), str(integration_cache))
        self.assertEqual(self.state()["status"], "merged")

    def test_qa_and_design_of_original_sha_do_not_approve_integrated_sha(self):
        self.ready(foundation=True, qa=True)
        old_design = self.state()["design_review"]["id"]
        old_qa = self.state()["user_test"]["id"]
        self.race()
        self.prepare_checks()
        self.fails("integration-complete", "review_pending")
        self.final_review()
        self.fails("integration-complete", "design_pending")
        self.design_approve()
        self.assertNotEqual(old_design, self.state()["design_review"]["id"])
        self.fails("integration-complete", "qa_pending")
        self.ok("qa-prepare")
        self.assertNotEqual(old_qa, self.state()["user_test"]["id"])
        self.fails("qa-green", "request_changed", "US-001", "--request-id", old_qa, "--approve", "verde antigo")
        self.accept_qa()
        self.ok("integration-complete")

    def test_integer_pr_record_can_reconcile_a_concurrent_integration(self):
        self.ready()
        self.set_unit(pr=1)
        self.race()
        self.prepare_checks()
        self.final_review()
        self.ok("integration-complete")
        self.assertEqual(self.state()["pr"]["number"], 1)

    def test_lost_response_and_deleted_remote_branch_recover_without_second_merge(self):
        self.ready()
        self.race(lost=True)
        sh(self.root / "origin.git", "git", "update-ref", "-d", f"refs/heads/{self.state()['branch']}")
        self.prepare_checks()
        self.final_review()
        self.ok("integration-complete")

    def test_final_review_requires_checks_on_real_merge_before_start(self):
        self.ready()
        self.race()
        self.fails("review-final", "integration_prepare_required", "US-001", "--start")
        self.ok("integration-prepare")
        self.fails("review-final", "integration_checks_pending", "US-001", "--start")
        self.ok("integration-checks")
        self.final_review()
        self.ok("integration-complete")

    def test_failing_checks_leave_integration_pending_and_can_be_retried(self):
        self.ready()
        self.race()
        self.ok("integration-prepare")
        with mock.patch.dict(os.environ, {"FAKE_MAKE_FAIL": "parity"}):
            self.fails("integration-checks", "integration_checks_failed")
        self.fails("integration-complete", "integration_checks_pending")
        self.ok("integration-checks")
        self.final_review()
        self.ok("integration-complete")

    def test_checks_include_test_all_when_defined_in_integrated_makefile(self):
        wt = self.android_with_pr()
        self.commit(wt, "Makefile", "android-test:\n\t@true\nparity:\n\t@true\ntest-all:\n\t@true\n")
        self.ok("publish")
        self.final_review()
        self.race()
        self.ok("integration-prepare")
        result = self.ok("integration-checks")
        self.assertEqual([item["argv"] for item in result["verification"]["commands"]],
                         [["make", "android-test"], ["make", "parity"], ["make", "test-all"]])

    def test_checks_log_mutation_blocks_completion_until_new_checks_and_review(self):
        self.ready()
        self.race()
        self.prepare_checks()
        self.final_review()
        validation = self.state()["delivery"]["integration"]["validation"]
        Path(validation["verification"]["commands"][0]["log"]).write_text("alterado")
        self.fails("integration-complete", "integration_checks_pending")
        self.ok("integration-checks")
        self.fails("integration-complete", "review_pending")
        self.final_review()
        self.ok("integration-complete")

    def test_later_main_commit_does_not_move_the_integration_validation_target(self):
        self.ready()
        merge = self.race()
        self.advance_main("later.txt", "next")
        prepared = self.prepare_checks()
        self.assertEqual(prepared["candidate"]["identity"]["head_sha"], merge)
        self.final_review()
        self.ok("integration-complete")

    def test_source_mutation_commands_are_refused_while_integration_pending(self):
        self.ready()
        self.race()
        self.fails("publish", "integration_pending")
        self.fails("sync-main", "integration_pending")
        self.fails("pr", "integration_pending", "US-001", "--title", "x", "--body-file", str(self.root / "body.md"))

    def test_preparing_twice_preserves_candidate_and_approvals(self):
        self.ready()
        self.race()
        first = self.prepare_checks()
        self.final_review()
        repeated = self.ok("integration-prepare")
        self.assertEqual(first["candidate"], repeated["candidate"])
        self.ok("integration-complete")

    def test_integration_worktree_dirty_or_wrong_sha_cannot_be_validated(self):
        self.ready()
        self.race()
        prepared = self.prepare_checks()
        wt = prepared["worktree"]
        Path(wt, "dirty.txt").write_text("x")
        self.fails("integration-complete", "integration_worktree")
        Path(wt, "dirty.txt").unlink()
        self.fails("integration-complete", "integration_checks_pending")
        self.ok("integration-checks")
        self.final_review()
        self.ok("integration-complete")

    def test_negative_integration_review_keeps_dependents_blocked(self):
        self.ready()
        self.race()
        self.prepare_checks()
        self.final_review(verdict="MUDANÇAS NECESSÁRIAS")
        self.fails("integration-complete", "review_changes")
        self.assertEqual(self.state()["status"], "merged_pending_validation")
        self.assertEqual(self.notify.call_count, 0)



class ReviewFollowupTests(Base):
    ready = ConcurrentIntegrationTests.ready
    design_approve = ConcurrentIntegrationTests.design_approve
    race = ConcurrentIntegrationTests.race
    prepare_checks = ConcurrentIntegrationTests.prepare_checks
    def test_generic_round_counter_cannot_consume_final_budget_twice(self):
        wt = self.android_with_pr()
        self.final_review(verdict="MUDANÇAS NECESSÁRIAS")
        self.set_unit(rounds={"review": 2, "fix": 1})
        self.commit(wt, "correction.txt")
        self.ok("publish")
        self.assertEqual(self.state()["delivery"]["correction_round"], 1)
        self.fails("review-final", "review_scope", "US-001", "--start", "--correction-round", "2", "--author-approved", "extra")
        self.final_review(correction_round=2)
        self.assertEqual(self.state()["delivery"]["correction_round"], 2)

    def state_set(self, path, value):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.object(sys, "argv", ["sk_state.py", "set", "--run", str(self.run_dir), path, json.dumps(value)]):
                return sk_state.main()

    def test_precandidate_sync_allows_policy_but_never_delivery_claim(self):
        self.set_unit(platform="android", foundation=True)
        brief = self.root / "brief.md"
        brief.write_text("brief")
        self.ok("artifacts", "US-001", "--brief", str(brief))
        wt = self.opened()
        self.commit(wt)
        self.advance_main()
        self.ok("sync-main")
        self.assertIsNone(self.state()["delivery"]["candidate"])
        self.state_set("queue.0.user_test", {"needed": True, "checklist": ["validar"]})
        self.state_set("queue.0.foundation", False)
        with self.assertRaises(SystemExit):
            self.state_set("queue.0.status", "merged")
        with self.assertRaises(SystemExit):
            self.state_set("status", "completed")
        self.assertNotEqual(self.state()["status"], "merged")

    def test_status_and_pr_cannot_bypass_delivery_or_complete_pending_run(self):
        self.android_with_pr()
        for path, value in (("queue.0.status", "merged"), ("queue.0.status", "skipped"),
                            ("queue.0.pr", None), ("status", "completed")):
            with self.assertRaises(SystemExit):
                self.state_set(path, value)
        self.assertEqual(self.state()["status"], "review")

    def test_closed_pr_replacement_archives_identity_and_requires_fresh_review(self):
        self.ready()
        db = json.loads((self.root / "gh.json").read_text())
        db[0]["state"] = "CLOSED"
        (self.root / "gh.json").write_text(json.dumps(db))
        body = self.root / "body.md"
        self.fails("pr", "pr_identity", "US-001", "--title", "replacement", "--body-file", str(body))
        self.ok("pr", "US-001", "--title", "replacement", "--body-file", str(body),
                "--replace-closed", "--reason", "PR fechado pelo autor")
        self.assertEqual(self.state()["pr"]["number"], 2)
        self.assertEqual(self.state()["delivery"]["pr_replacements"][0]["identity"]["pr_id"], "PR_1")
        self.fails("merge", "review_pending")
        self.fails("pr", "pr_replacement", "US-001", "--title", "x", "--body-file", str(body),
                   "--replace-closed", "--reason", "aberto")
        self.final_review()
        self.ok("merge")

    def corrective_pr(self):
        other = self.root / "correction"
        sh(self.root, "git", "clone", "-q", str(self.root / "origin.git"), str(other))
        sh(other, "git", "switch", "-q", "-c", "fix/integration")
        self.commit(other, "fix-integrated.txt")
        head = sh(other, "git", "rev-parse", "HEAD")
        sh(other, "git", "push", "-q", "origin", "HEAD:fix/integration")
        sh(other, "gh", "pr", "create", "--head", "fix/integration", "--title", "fix")
        sh(other, "gh", "pr", "merge", "2", "--merge", "--match-head-commit", head)
        return json.loads((self.root / "gh.json").read_text())[1]["merge_commit_sha"]

    def test_failed_integration_can_be_superseded_only_by_exact_corrective_merge(self):
        self.ready(foundation=True, qa=True)
        old_design, old_qa = self.state()["design_review"]["id"], self.state()["user_test"]["id"]
        original = self.race()
        self.ok("integration-prepare")
        with mock.patch.dict(os.environ, {"FAKE_MAKE_FAIL": "parity"}):
            self.fails("integration-checks", "integration_checks_failed")
        previous = self.state()["delivery"]["integration"]
        self.assertFalse(previous["validation"]["verification"]["passed"])
        with self.assertRaises(SystemExit):
            self.state_set("status", "completed")
        self.state_set("status", "waiting_user")
        # Sair de waiting_user/error só é permitido por resume com resposta real.
        answer = self.root / "answer.txt"
        answer.write_text("continuar após a checagem", encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.object(
                sys,
                "argv",
                [
                    "sk_state.py",
                    "resume",
                    "--run",
                    str(self.run_dir),
                    "--answer-file",
                    str(answer),
                ],
            ):
                self.assertEqual(sk_state.main(), 0)
        corrected = self.corrective_pr()
        args = ["--integration-id", previous["id"], "--pr", "2", "--sha", corrected, "--reason", "paridade corrigida no PR 2"]
        self.fails("integration-supersede", "integration_correction", "US-001",
                   "--integration-id", previous["id"], "--pr", "2", "--sha", original, "--reason", "alvo errado")
        self.ok("integration-supersede", "US-001", *args)
        current_id = self.state()["delivery"]["integration"]["id"]
        self.ok("integration-supersede", "US-001", *args)
        self.assertEqual(self.state()["delivery"]["integration"]["id"], current_id)
        self.assertEqual(self.state()["delivery"]["integration_history"][0], previous)
        self.assertEqual(self.state()["delivery"]["merge"]["receipt"]["merge_commit"], original)
        self.fails("integration-complete", "integration_prepare_required")
        prepared = self.prepare_checks()
        self.assertEqual(sh(prepared["worktree"], "git", "rev-parse", "HEAD"), corrected)
        self.fails("integration-complete", "review_pending")
        self.final_review()
        self.ok("design-review", "US-001", "--request")
        self.fails("design-review", "request_changed", "US-001", "--request-id", old_design, "--approve", "antigo")
        self.design_approve()
        self.fails("integration-complete", "qa_pending")
        self.ok("qa-prepare")
        self.fails("qa-green", "request_changed", "US-001", "--request-id", old_qa, "--approve", "antigo")
        self.accept_qa()
        self.ok("integration-complete")
        self.assertEqual(self.state()["status"], "merged")


    def test_supersession_revalidates_corrective_identity_and_recovers_prepare_crash(self):
        self.ready()
        self.race()
        self.prepare_checks()
        self.final_review(verdict="MUDANÇAS NECESSÁRIAS")
        previous = self.state()["delivery"]["integration"]
        corrected = self.corrective_pr()
        args = ["--integration-id", previous["id"], "--pr", "2", "--sha", corrected, "--reason", "review corrigida"]
        db_path = self.root / "gh.json"
        db = json.loads(db_path.read_text())
        for field, bad, check in (("state", "OPEN", "integration_correction"),
                                  ("baseRefName", "release", "pr_base_mismatch"),
                                  ("headRepoId", "R_other", "pr_repository_mismatch"),
                                  ("headRefOid", "0" * 40, "integration_correction")):
            damaged = json.loads(json.dumps(db))
            damaged[1][field] = bad
            db_path.write_text(json.dumps(damaged))
            self.fails("integration-supersede", check, "US-001", *args)
            self.assertEqual(self.state()["delivery"]["integration"]["id"], previous["id"])
        db_path.write_text(json.dumps(db))
        self.fails("integration-supersede", "integration_stale", "US-001",
                   "--integration-id", "stale", "--pr", "2", "--sha", corrected, "--reason", "x")
        self.ok("integration-supersede", "US-001", *args)
        original_git = sk_unit.git
        def crash(cwd, *command):
            if command[:2] == ("worktree", "add"):
                raise RuntimeError("queda depois do registro")
            return original_git(cwd, *command)
        with mock.patch.object(sk_unit, "git", crash), self.assertRaises(RuntimeError):
            self.call("integration-prepare")
        registered = self.state()["delivery"]["integration"]["worktree"]
        prepared = self.prepare_checks()
        self.assertEqual(prepared["worktree"], registered)
        self.assertEqual(self.state()["delivery"]["integration"]["validation"]["correction_round"], 1)
        self.fails("review-final", "review_limit", "US-001", "--start")
        self.final_review(correction_round=2)
        self.ok("integration-complete")


class MergeTests(Base):
    def test_legacy_external_merge_without_intent_is_not_marked_delivered(self):
        self.android_with_pr()
        db = json.loads((self.root / "gh.json").read_text())
        db[0].update(state="MERGED", mergedAt="2026-01-01T00:00:00Z", merge_commit_sha="0" * 40)
        (self.root / "gh.json").write_text(json.dumps(db))
        self.fails("merge", "merge_receipt")
        self.assertNotEqual(self.state()["status"], "merged")

    def test_android_open_pr_with_divergent_head_does_not_merge(self):
        self.android_with_pr(foundation=False)
        db = json.loads((self.root / "gh.json").read_text())
        db[0]["headRefOid"] = "3" * 40
        (self.root / "gh.json").write_text(json.dumps(db))
        self.fails("merge", "pr_head_mismatch")
        self.assertNotEqual(self.state()["status"], "merged")

    def test_open_pr_with_deleted_remote_branch_does_not_merge(self):
        wt = self.android_with_pr(foundation=False)
        branch = self.state()["branch"]
        head = sh(wt, "git", "rev-parse", "HEAD")
        db = json.loads((self.root / "gh.json").read_text())
        db[0]["headRefOid"] = head
        (self.root / "gh.json").write_text(json.dumps(db))
        sh(self.root / "origin.git", "git", "update-ref", "-d", f"refs/heads/{branch}")
        self.fails("merge", "branch_missing")
        self.assertNotEqual(self.state()["status"], "merged")

    def test_happy_cleanup_and_idempotent(self):
        wt = self.prready()
        branch = self.state()["branch"]
        out = self.ok("merge")
        self.assertFalse(out["cleanup_pending"])
        u = self.state()
        self.assertEqual((u["status"], u["pr"]["state"]), ("merged", "MERGED"))
        self.assertIsNone(sk_state.load_state(self.run_dir)["current_us"])
        self.assertFalse(Path(wt).exists())
        self.assertEqual(sh(self.can, "git", "branch", "--list", branch), "")
        self.assertEqual(sh(self.can, "git", "ls-remote", "--heads", "origin", branch), "")
        self.assertTrue((self.can / "f.txt").exists())  # pull --ff-only trouxe o merge
        self.assertEqual(self.notify.call_count, 1)
        again = self.ok("merge")
        self.assertFalse(again["cleanup_pending"])
        self.assertEqual(self.notify.call_count, 1)

    def test_notificado_so_quando_evento_de_unidade_e_permitido(self):
        self.prready()
        out = self.ok("merge")
        self.assertIn("notificado", out["done"])

    def test_notificado_ausente_quando_envio_falha(self):
        self.prready()
        with mock.patch.object(sk_notify_events, "send_notification", return_value=False):
            out = self.ok("merge")
        self.assertNotIn("notificado", out["done"])
        entries = [
            json.loads(line)
            for line in (self.run_dir / "notify-ledger.jsonl").read_text(
                encoding="utf-8"
            ).splitlines() if line.strip()
        ]
        self.assertEqual(entries[-1]["status"], "pending")
        self.assertIn("error", entries[-1])

    def test_notificado_credita_chave_staged_confirmada_por_outro_item_do_batch(self):
        key = "user_story_done|US-1|t1"
        batch = [
            {"staged_keys": set(), "results": [
                {"key": key, "status": "confirmed", "event": "user_story_done", "unit": "US-1"},
            ]},
            {"staged_keys": {key}, "results": []},
        ]
        self.assertTrue(sk_unit.unit_notification_confirmed(batch, "US-1"))
        self.assertFalse(sk_unit.unit_notification_confirmed(batch, "US-2"))
        batch[0]["results"][0]["status"] = "pending"
        self.assertFalse(sk_unit.unit_notification_confirmed(batch, "US-1"))

    def test_notificado_ausente_quando_evento_e_filtrado(self):
        fixture = (Path(__file__).resolve().parent / "fixtures" / "ios-android.skipper.toml").read_text(encoding="utf-8")
        self.write_config(fixture + '\n[notify]\nevents = ["needs_user"]\n')
        self.prready()
        out = self.ok("merge")
        self.assertNotIn("notificado", out["done"])
        self.assertEqual(self.notify.call_count, 0)

    def test_envio_do_merge_ocorre_depois_de_liberar_travas_de_estado_e_entrega(self):
        from contextlib import contextmanager

        active = {"file": 0, "delivery": 0}
        original_file = sk_state.file_lock
        original_delivery = sk_state.delivery_lock

        @contextmanager
        def file_wrap(path):
            active["file"] += 1
            try:
                with original_file(path):
                    yield
            finally:
                active["file"] -= 1

        @contextmanager
        def delivery_wrap(path):
            active["delivery"] += 1
            try:
                with original_delivery(path):
                    yield
            finally:
                active["delivery"] -= 1

        sent = []

        def sender(run_dir, tag, message):
            sent.append((active["file"], active["delivery"], tag, message))
            return True

        self.prready()
        with (
            mock.patch.object(sk_state, "file_lock", file_wrap),
            mock.patch.object(sk_state, "delivery_lock", delivery_wrap),
            mock.patch.object(sk_notify_events, "send_notification", side_effect=sender),
        ):
            out = self.ok("merge")
        self.assertIn("notificado", out["done"])
        self.assertEqual(len(sent), 1)
        self.assertEqual((sent[0][0], sent[0][1]), (0, 0))

    def test_not_mergeable_does_not_retry(self):
        self.prready()
        db = json.loads((self.root / "gh.json").read_text())
        db[0]["mergeable"] = "CONFLICTING"
        (self.root / "gh.json").write_text(json.dumps(db))
        self.fails("merge", "not_mergeable")
        self.assertEqual(self.state()["status"], "in_progress")

    def test_no_pr(self):
        self.opened()
        self.fails("merge", "no_pr")

    def test_canonical_elsewhere_skips_cleanup(self):
        wt = self.prready()
        sh(self.can, "git", "switch", "-q", "-c", "outra")
        out = self.ok("merge")
        self.assertTrue(out["cleanup_pending"])
        self.assertTrue(out["warnings"])
        self.assertTrue(Path(wt).is_dir())
        self.assertEqual(sh(self.can, "git", "branch", "--show-current"), "outra")
        self.assertEqual(self.state()["status"], "merged")
        # liberado o canonical, a reexecução termina só a limpeza que faltou
        sh(self.can, "git", "switch", "-q", "main")
        again = self.ok("merge")
        self.assertFalse(again["cleanup_pending"])
        self.assertFalse(Path(wt).exists())


class QaTests(Base):
    def test_prepare_happy_and_idempotent(self):
        wt = self.prready()
        branch = self.state()["branch"]
        out = self.ok("qa-prepare")
        self.assertFalse(out["queued"])
        self.assertFalse(Path(wt).exists())
        self.assertEqual(sh(self.can, "git", "branch", "--show-current"), branch)
        self.assertEqual(self.state()["status"], "awaiting_user_qa")
        self.assertTrue((self.can / "Demo.xcodeproj").is_dir())
        self.assertTrue(self.ok("qa-prepare")["already"])

    def test_prepare_passes_qa_build_timeout_from_adapter(self):
        self.prready()
        fixture = (self.can / ".skipper.toml").read_text(encoding="utf-8")
        self.write_config(
            fixture.replace("qa_build_timeout_s = 3600", "qa_build_timeout_s = 2345")
        )
        sh(self.can, "git", "add", ".skipper.toml")
        sh(self.can, "git", "commit", "-q", "-m", "ajusta timeout de QA")
        seen, original = [], sk_unit.run

        def spy(cmd, cwd=None, timeout=300, env=None):
            if list(cmd)[:1] == ["make"]:
                seen.append(timeout)
            return original(cmd, cwd, timeout, env)

        with mock.patch.object(sk_unit, "run", spy):
            self.ok("qa-prepare")
        self.assertEqual(seen, [2345, 2345])

    def test_prepare_build_failure(self):
        self.prready()
        os.environ["FAKE_MAKE_FAIL"] = "build"
        out = self.fails("qa-prepare", "build")
        self.assertIn("erro simulado", out["failed"]["detail"])
        os.environ["FAKE_MAKE_FAIL"] = ""
        self.ok("qa-prepare")  # retomada com o principal já na branch
        self.assertEqual(self.state()["status"], "awaiting_user_qa")

    def test_prepare_no_build(self):
        self.prready()
        self.ok("qa-prepare", "US-001", "--no-build")
        self.assertFalse((self.can / "Demo.xcodeproj").exists())

    def test_prepare_requires_published_and_synced(self):
        wt = self.opened()
        self.commit(wt)
        self.fails("qa-prepare", "not_published")
        self.ok("publish")
        self.advance_main()
        self.fails("qa-prepare", "main_not_synced")

    def test_canonical_busy_and_queue(self):
        self.prready("US-001", "a.txt")
        self.ok("qa-prepare")
        self.prready("US-002", "b.txt")
        out = self.ok("qa-prepare", "US-002")
        self.assertTrue(out["queued"])
        self.assertEqual(self.state("US-002")["status"], "qa_queued")
        self.assertTrue(Path(self.state("US-002")["worktree"]).is_dir())

    def test_canonical_busy_other_reason(self):
        wt = self.prready()
        (self.can / "sujo.txt").write_text("x")
        out = self.fails("qa-prepare", "canonical_busy")
        self.assertEqual(out["files"], ["?? sujo.txt"])
        self.assertTrue(Path(wt).is_dir())

    def test_green_merges_and_reports_next_queued(self):
        self.prready("US-001", "a.txt")
        self.ok("qa-prepare")
        self.prready("US-002", "b.txt")
        self.ok("qa-prepare", "US-002")
        branch = self.state()["branch"]
        (self.can / "STORIES.md").write_text("- [x] ok\n")
        (self.can / "untracked.txt").write_text("x")
        self.fails("qa-green", "unexpected_changes", "US-001", "--message", "docs: US-001 verificada")
        (self.can / "untracked.txt").unlink()
        sh(self.can, "git", "add", "STORIES.md")
        out = self.ok("qa-green", "US-001", "--message",
                      "docs: US-001 verificada pelo autor\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
        self.assertEqual(out["next_queued"], "US-002")
        self.assertEqual(self.state()["status"], "merged")
        self.assertEqual(sh(self.can, "git", "branch", "--show-current"), "main")
        self.assertEqual(sh(self.can, "git", "branch", "--list", branch), "")
        self.assertEqual(sh(self.can, "git", "ls-remote", "--heads", "origin", branch), "")
        self.assertTrue((self.can / "STORIES.md").exists())
        self.assertIn("Co-Authored-By", sh(self.can, "git", "log", "--format=%B", "-n", "3", "--no-merges"))
        again = self.ok("qa-green", "US-001", "--message", "x")
        self.assertIn("retomada_apos_push", again["done"])

    def test_green_nothing_staged(self):
        self.prready()
        self.ok("qa-prepare")
        self.fails("qa-green", "nothing_staged", "US-001", "--message", "x")

    def test_green_not_on_branch(self):
        self.prready()
        self.fails("qa-green", "not_on_branch", "US-001", "--message", "x")


class UsageTests(Base):
    def test_command_argv_bad_quotes_raise_usage_citing_key(self):
        with self.assertRaises(sk_unit.Usage) as caught:
            sk_unit.command_argv("make gen 'x", "verify.bootstrap")
        self.assertIn("verify.bootstrap", str(caught.exception))

    def test_bad_unit_and_unknown_unit(self):
        code, out = self.call("open", "XYZ")
        self.assertEqual(code, 2)
        code, out = self.call("open", "US-999")
        self.assertEqual(code, 2)
        self.assertFalse(out["ok"])


if __name__ == "__main__":
    unittest.main()
