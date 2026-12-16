#!/usr/bin/env python3
"""Seleção de testes (`select`) e provas vinculadas ao SHA (`prove`/`proven`)."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sk_config
import sk_tests
import sk_unit
from test_sk_unit import Base


SCRIPTS = Path(__file__).resolve().parents[1]


def git(cwd, *args):
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.test",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.test",
    )
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def default_verify(**overrides):
    cfg = sk_config.default_sections()
    cfg["verify"].update(overrides)
    return cfg


class SelectBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        write(self.repo / "README.md", "inicial\n")
        write(self.repo / "docs" / "guia.md", "inicial\n")
        write(self.repo / "src" / "app.py", "print('a')\n")
        write(self.repo / "src" / "api" / "client.py", "print('b')\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "init")
        self.base = git(self.repo, "rev-parse", "HEAD")

    def commit_change(self, changes, message="mudanca"):
        for relative, content in changes.items():
            write(self.repo / relative, content)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", message)
        return git(self.repo, "rev-parse", "HEAD")

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "sk_tests.py"), *args],
            capture_output=True,
            text=True,
        )


class SelectTests(SelectBase):
    def test_mapped_diff_formats_focused_in_declared_map_order(self):
        head = self.commit_change(
            {
                "src/api/client.py": "print('novo')\n",
                "src/app.py": "print('novo')\n",
            }
        )
        config = default_verify(
            focused='make test TESTS="{tests}"',
            map={
                "src/api/**": ["ApiTests", "Shared"],
                "src/**": ["UnitTests", "Shared"],
            },
            full_when=["shared/**"],
        )
        out = sk_tests.select(self.repo, self.base, head, config=config)
        self.assertEqual(out["class"], "code")
        self.assertEqual(
            out["focused_cmd"], 'make test TESTS="ApiTests Shared UnitTests"'
        )
        self.assertEqual(out["targets"], ["ApiTests", "Shared", "UnitTests"])
        self.assertEqual(out["unmapped_files"], [])
        self.assertEqual(out["docs_checks"], [])
        self.assertFalse(out["needs_full"])

    def test_custom_focused_join(self):
        head = self.commit_change({"src/app.py": "print('novo')\n"})
        config = default_verify(
            focused="runner {tests}",
            focused_join=",",
            map={"src/**": ["A", "B"]},
            full_when=["shared/**"],
        )
        out = sk_tests.select(self.repo, self.base, head, config=config)
        self.assertEqual(out["focused_cmd"], "runner A,B")
        self.assertEqual(out["targets"], ["A", "B"])

    def test_unmapped_code_falls_back_to_full_by_default(self):
        head = self.commit_change(
            {"src/app.py": "print('novo')\n", "config/extra.ini": "x=1\n"}
        )
        err = io.StringIO()
        config = default_verify(
            focused="runner {tests}",
            map={"src/**": ["UnitTests"]},
            full_when=["shared/**"],
        )
        out = sk_tests.select(
            self.repo, self.base, head, config=config, stderr=err
        )
        self.assertEqual(out["class"], "code")
        self.assertEqual(out["targets"], ["UnitTests"])
        self.assertEqual(out["focused_cmd"], "runner UnitTests")
        self.assertEqual(out["unmapped_files"], ["config/extra.ini"])
        self.assertTrue(out["needs_full"])
        self.assertNotIn("aviso", err.getvalue())

    def test_none_warn_only_when_explicit_and_warns(self):
        head = self.commit_change({"src/app.py": "print('novo')\n"})
        err = io.StringIO()
        config = default_verify(
            focused="runner {tests}",
            unmapped="none_warn",
            full_when=["shared/**"],
        )
        out = sk_tests.select(
            self.repo, self.base, head, config=config, stderr=err
        )
        self.assertEqual(out["unmapped_files"], ["src/app.py"])
        self.assertIsNone(out["focused_cmd"])
        self.assertFalse(out["needs_full"])
        self.assertIn("aviso", err.getvalue())
        self.assertIn("none_warn", err.getvalue())

    def test_docs_only_returns_only_docs_checks(self):
        head = self.commit_change(
            {"README.md": "novo\n", "docs/guia.md": "novo\n"}
        )
        config = default_verify(
            focused="runner {tests}",
            map={"src/**": ["UnitTests"]},
            full_when=["src/**"],
            docs_checks=["check-docs", "diff-check"],
        )
        out = sk_tests.select(self.repo, self.base, head, config=config)
        self.assertEqual(
            out,
            {
                "class": "docs",
                "focused_cmd": None,
                "targets": [],
                "unmapped_files": [],
                "docs_checks": ["check-docs", "diff-check"],
                "needs_full": False,
            },
        )

    def test_full_when_matches_only_declared_globs(self):
        config = default_verify(
            focused="runner {tests}",
            map={"src/**": ["UnitTests"], "shared/**": ["SharedTests"]},
            full_when=["shared/**", "Makefile"],
        )
        head = self.commit_change({"src/app.py": "print('novo')\n"}, "src")
        out = sk_tests.select(self.repo, self.base, head, config=config)
        self.assertFalse(out["needs_full"])
        self.assertEqual(out["focused_cmd"], "runner UnitTests")
        base = head
        head = self.commit_change({"shared/core.py": "x = 1\n"}, "shared")
        out = sk_tests.select(self.repo, base, head, config=config)
        self.assertTrue(out["needs_full"])
        self.assertEqual(out["focused_cmd"], "runner SharedTests")
        base = head
        head = self.commit_change({"Makefile": "all:\n"}, "make")
        out = sk_tests.select(self.repo, base, head, config=config)
        self.assertTrue(out["needs_full"])
        self.assertEqual(out["unmapped_files"], ["Makefile"])
        self.assertIsNone(out["focused_cmd"])

    def test_without_full_when_code_requires_full_even_when_mapped(self):
        head = self.commit_change({"src/app.py": "print('novo')\n"})
        config = default_verify(
            focused="runner {tests}",
            map={"src/**": ["UnitTests"]},
            full_when=[],
        )
        out = sk_tests.select(self.repo, self.base, head, config=config)
        self.assertEqual(out["focused_cmd"], "runner UnitTests")
        self.assertTrue(out["needs_full"])

    def test_static_focused_command_without_placeholder(self):
        head = self.commit_change({"src/app.py": "print('novo')\n"})
        config = default_verify(
            focused="check-docs",
            map={"src/**": ["UnitTests"]},
            full_when=["shared/**"],
        )
        out = sk_tests.select(self.repo, self.base, head, config=config)
        self.assertEqual(out["focused_cmd"], "check-docs")
        self.assertEqual(out["targets"], ["UnitTests"])
        self.assertFalse(out["needs_full"])

    def test_map_root_glob_does_not_match_nested_path(self):
        head = self.commit_change({"src/api/client.py": "print('novo')\n"})
        config = default_verify(
            focused="runner {tests}",
            map={"src/*.py": ["TopTests"]},
            full_when=["shared/**"],
        )
        out = sk_tests.select(self.repo, self.base, head, config=config)
        self.assertEqual(out["unmapped_files"], ["src/api/client.py"])
        self.assertIsNone(out["focused_cmd"])
        self.assertTrue(out["needs_full"])

    def test_scope_select_cli_reads_config_and_emits_json(self):
        head = self.commit_change({"src/app.py": "print('novo')\n"})
        adapter = self.root / "adapter.toml"
        write(
            adapter,
            '[project]\nid = "demo"\n\n'
            "[verify]\n"
            'focused = "runner {tests}"\n'
            'full_when = ["shared/**"]\n\n'
            "[verify.map]\n"
            '"src/**" = ["UnitTests"]\n',
        )
        proc = self.run_cli(
            "select",
            "--repo",
            str(self.repo),
            "--base",
            self.base,
            "--head",
            head,
            "--config",
            str(adapter),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["focused_cmd"], "runner UnitTests")
        self.assertFalse(out["needs_full"])
        self.assertEqual(out["targets"], ["UnitTests"])


class ProofTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.log = self.root / "suite.log"
        self.log.write_text("todos os testes passaram\n", encoding="utf-8")
        self.sha = "a" * 40
        self.other_sha = "b" * 40

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "sk_tests.py"), *args],
            capture_output=True,
            text=True,
        )

    def test_prove_then_proven_same_sha_and_other_sha(self):
        before = self.run_cli(
            "proven", "--run", str(self.run_dir), "--sha", self.sha, "--kind", "full"
        )
        self.assertEqual(before.returncode, 1, before.stdout)
        self.assertFalse(json.loads(before.stdout)["proven"])

        flakes = self.root / "flakes.txt"
        flakes.write_text("TestLento\n\nTestOrdem\n", encoding="utf-8")
        proved = self.run_cli(
            "prove",
            "--run",
            str(self.run_dir),
            "--sha",
            self.sha,
            "--kind",
            "full",
            "--log",
            str(self.log),
            "--exit",
            "0",
            "--flaky-file",
            str(flakes),
        )
        self.assertEqual(proved.returncode, 0, proved.stderr)
        proof_file = (
            self.run_dir / "evidence" / "tests" / f"{self.sha}-full.json"
        )
        self.assertTrue(proof_file.is_file())
        proof = json.loads(proof_file.read_text(encoding="utf-8"))
        self.assertEqual(proof["sha"], self.sha)
        self.assertEqual(proof["kind"], "full")
        self.assertTrue(proof["passed"])
        self.assertEqual(proof["exit_code"], 0)
        self.assertEqual(proof["flakes"], ["TestLento", "TestOrdem"])
        self.assertEqual(
            proof["digest"],
            hashlib.sha256(self.log.read_bytes()).hexdigest(),
        )
        self.assertTrue(sk_tests.proven(self.run_dir, self.sha, "full"))

        after = self.run_cli(
            "proven", "--run", str(self.run_dir), "--sha", self.sha, "--kind", "full"
        )
        self.assertEqual(after.returncode, 0, after.stdout)
        payload = json.loads(after.stdout)
        self.assertTrue(payload["proven"])
        self.assertEqual(payload["proof"]["sha"], self.sha)

        other = self.run_cli(
            "proven",
            "--run",
            str(self.run_dir),
            "--sha",
            self.other_sha,
            "--kind",
            "full",
        )
        self.assertEqual(other.returncode, 1, other.stdout)
        self.assertFalse(json.loads(other.stdout)["proven"])
        self.assertFalse(sk_tests.proven(self.run_dir, self.other_sha, "full"))

        focused = self.run_cli(
            "proven",
            "--run",
            str(self.run_dir),
            "--sha",
            self.sha,
            "--kind",
            "focused",
        )
        self.assertEqual(focused.returncode, 1, focused.stdout)

    def test_tampered_log_invalidates_proof(self):
        sk_tests.record_proof(self.run_dir, self.sha, "full", self.log, 0)
        self.assertTrue(sk_tests.proven(self.run_dir, self.sha, "full"))
        self.log.write_text("resultado adulterado\n", encoding="utf-8")
        ok, _proof, reason = sk_tests.check_proven(
            self.run_dir, self.sha, "full"
        )
        self.assertFalse(ok)
        self.assertIn("diverge", reason)
        proc = self.run_cli(
            "proven", "--run", str(self.run_dir), "--sha", self.sha, "--kind", "full"
        )
        self.assertEqual(proc.returncode, 1, proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertFalse(payload["proven"])

    def test_failed_exit_is_recorded_but_never_proven(self):
        sk_tests.record_proof(self.run_dir, self.sha, "full", self.log, 7)
        proof = json.loads(
            (
                self.run_dir / "evidence" / "tests" / f"{self.sha}-full.json"
            ).read_text(encoding="utf-8")
        )
        self.assertFalse(proof["passed"])
        self.assertEqual(proof["exit_code"], 7)
        self.assertFalse(sk_tests.proven(self.run_dir, self.sha, "full"))
        proc = self.run_cli(
            "proven", "--run", str(self.run_dir), "--sha", self.sha, "--kind", "full"
        )
        self.assertEqual(proc.returncode, 1)

    def test_prove_with_missing_log_and_invalid_sha_fail_closed(self):
        proc = self.run_cli(
            "prove",
            "--run",
            str(self.run_dir),
            "--sha",
            self.sha,
            "--kind",
            "full",
            "--log",
            str(self.root / "nao-existe.log"),
            "--exit",
            "0",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("sk_tests:", proc.stderr)
        for bad_sha in ("../fora", "a" * 7, "a" * 39, "g" * 40):
            with self.subTest(bad_sha=bad_sha):
                proc = self.run_cli(
                    "prove",
                    "--run",
                    str(self.run_dir),
                    "--sha",
                    bad_sha,
                    "--kind",
                    "full",
                    "--log",
                    str(self.log),
                    "--exit",
                    "0",
                )
                self.assertEqual(proc.returncode, 2)
        self.assertFalse((self.run_dir / "evidence").exists())

    def test_run_cli_executes_saves_log_and_proof_with_real_exit(self):
        flakes = self.root / "flakes.txt"
        flakes.write_text("TestFlaky\n", encoding="utf-8")
        cmd = f'{sys.executable} -c "print(42)"'
        proc = self.run_cli(
            "run",
            "--run",
            str(self.run_dir),
            "--sha",
            self.sha,
            "--kind",
            "focused",
            "--repo",
            str(self.root),
            "--cmd",
            cmd,
            "--flaky-file",
            str(flakes),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(proc.stdout)
        proof = payload["proof"]
        self.assertTrue(proof["passed"])
        self.assertEqual(proof["kind"], "focused")
        self.assertEqual(proof["flakes"], ["TestFlaky"])
        log = Path(proof["log"])
        self.assertTrue(log.is_file())
        self.assertIn("42", log.read_text(encoding="utf-8"))
        self.assertTrue(
            (
                self.run_dir / "evidence" / "tests" / f"{self.sha}-focused.json"
            ).is_file()
        )
        self.assertTrue(sk_tests.proven(self.run_dir, self.sha, "focused"))

        fail_cmd = f'{sys.executable} -c "import sys; sys.exit(3)"'
        failed = self.run_cli(
            "run",
            "--run",
            str(self.run_dir),
            "--sha",
            self.other_sha,
            "--kind",
            "full",
            "--repo",
            str(self.root),
            "--cmd",
            fail_cmd,
        )
        self.assertEqual(failed.returncode, 3, failed.stderr)
        failed_proof = json.loads(failed.stdout)["proof"]
        self.assertFalse(failed_proof["passed"])
        self.assertEqual(failed_proof["exit_code"], 3)
        self.assertFalse(sk_tests.proven(self.run_dir, self.other_sha, "full"))

    def test_proven_rejects_schema_mismatch_and_oserror_on_hash(self):
        sk_tests.record_proof(self.run_dir, self.sha, "full", self.log, 0)
        proof_file = self.run_dir / "evidence" / "tests" / f"{self.sha}-full.json"
        proof = json.loads(proof_file.read_text(encoding="utf-8"))
        proof["schema"] = 999
        proof_file.write_text(json.dumps(proof), encoding="utf-8")
        ok, _proof, reason = sk_tests.check_proven(
            self.run_dir, self.sha, "full"
        )
        self.assertFalse(ok)
        self.assertIn("schema", reason)

        proof["schema"] = 1
        proof_file.write_text(json.dumps(proof), encoding="utf-8")
        with mock.patch.object(
            sk_tests, "sha256_file", side_effect=OSError("sumiu no meio")
        ):
            ok, _proof, reason = sk_tests.check_proven(
                self.run_dir, self.sha, "full"
            )
            self.assertFalse(ok)
            self.assertIn("ilegível", reason)
            self.assertFalse(sk_tests.proven(self.run_dir, self.sha, "full"))

    def test_prove_uses_unique_temp_file_and_cleans_up(self):
        sk_tests.record_proof(self.run_dir, self.sha, "full", self.log, 0)
        evidence_dir = self.run_dir / "evidence" / "tests"
        self.assertEqual(
            [p.name for p in evidence_dir.iterdir()], [f"{self.sha}-full.json"]
        )


class StandardProfileProofTests(Base):
    def write_verify(self, body):
        self.write_config(
            '[project]\nid = "demo"\nname = "Demo"\n\n[verify]\n' + body
        )

    def head_of(self, wt):
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=wt,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def test_candidate_gate_reuses_existing_green_proof_without_running(self):
        wt = self.opened()
        self.commit(wt)
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=wt,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        log = self.root / "suite-previa.log"
        log.write_text("verde\n", encoding="utf-8")
        sk_tests.record_proof(self.run_dir, head, "full", log, 0)

        seen, original = [], sk_unit.run

        def spy(cmd, cwd=None, timeout=300, env=None):
            seen.append(list(cmd))
            return original(cmd, cwd, timeout, env)

        with mock.patch.object(sk_unit, "run", spy):
            out = self.ok("test-gate")
        self.assertTrue(out["test_gate"]["reused"])
        self.assertTrue(out["test_gate"]["passed"])
        self.assertIn("prova_reutilizada", out["done"])
        self.assertFalse(
            [cmd for cmd in seen if cmd and "test-shards" in " ".join(cmd)]
        )

    def test_candidate_gate_runs_full_once_and_records_proof_for_sha(self):
        wt = self.opened()
        self.commit(wt)
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=wt,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        seen, original = [], sk_unit.run

        def spy(cmd, cwd=None, timeout=300, env=None):
            seen.append(list(cmd))
            return original(cmd, cwd, timeout, env)

        with mock.patch.object(sk_unit, "run", spy):
            first = self.ok("test-gate")
            runs_after_first = len(
                [cmd for cmd in seen if "test-shards" in " ".join(cmd)]
            )
            second = self.ok("test-gate")
        self.assertFalse(first["test_gate"]["reused"])
        self.assertTrue(first["test_gate"]["passed"])
        self.assertEqual(runs_after_first, 1)
        self.assertTrue(second["test_gate"]["reused"])
        self.assertEqual(
            len([cmd for cmd in seen if "test-shards" in " ".join(cmd)]), 1
        )
        self.assertTrue(sk_tests.proven(self.run_dir, head, "full"))
        proof_file = self.run_dir / "evidence" / "tests" / f"{head}-full.json"
        self.assertTrue(proof_file.is_file())
        proof = json.loads(proof_file.read_text(encoding="utf-8"))
        log = Path(proof["log"])
        self.assertTrue(log.is_file())
        self.assertEqual(
            proof["digest"], hashlib.sha256(log.read_bytes()).hexdigest()
        )

    def test_candidate_gate_tampered_log_triggers_new_run(self):
        wt = self.opened()
        self.commit(wt)
        first = self.ok("test-gate")
        log = Path(first["test_gate"]["log"])
        log.write_text("adulterado\n", encoding="utf-8")
        self.assertFalse(sk_tests.proven(self.run_dir, first["test_gate"]["sha"], "full"))
        seen, original = [], sk_unit.run

        def spy(cmd, cwd=None, timeout=300, env=None):
            seen.append(list(cmd))
            return original(cmd, cwd, timeout, env)

        with mock.patch.object(sk_unit, "run", spy):
            second = self.ok("test-gate")
        self.assertFalse(second["test_gate"]["reused"])
        self.assertEqual(
            len([cmd for cmd in seen if "test-shards" in " ".join(cmd)]), 1
        )

    def test_candidate_gate_failed_full_records_red_proof(self):
        wt = self.opened()
        self.commit(wt)
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=wt,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        with mock.patch.dict(os.environ, {"FAKE_MAKE_FAIL": "test-shards"}):
            out = self.fails("test-gate", "test_gate_failed")
        self.assertFalse(out["test_gate"]["passed"])
        self.assertFalse(sk_tests.proven(self.run_dir, head, "full"))
        proof = json.loads(
            (
                self.run_dir / "evidence" / "tests" / f"{head}-full.json"
            ).read_text(encoding="utf-8")
        )
        self.assertFalse(proof["passed"])
        self.assertNotEqual(proof["exit_code"], 0)

    def test_evidence_only_copies_and_never_creates_reusable_proof(self):
        wt = self.opened()
        self.commit(wt)
        head = self.head_of(wt)
        old = Path(wt, "build/validation/test-1")
        old.mkdir(parents=True)
        (old / "run.json").write_text(json.dumps({"tag": "sem-status"}))
        out = self.ok("evidence")
        self.assertNotIn("prova", out["done"])
        self.assertNotIn("proven", out.get("evidence", {}))
        self.assertTrue(
            (self.run_dir / "evidence-us-001-suite.json").is_file()
        )
        self.assertFalse(sk_tests.proven(self.run_dir, head, "full"))
        self.assertFalse(
            (self.run_dir / "evidence" / "tests" / f"{head}-full.json").exists()
        )
        seen, original = [], sk_unit.run

        def spy(cmd, cwd=None, timeout=300, env=None):
            seen.append(list(cmd))
            return original(cmd, cwd, timeout, env)

        with mock.patch.object(sk_unit, "run", spy):
            gate = self.ok("test-gate")
        self.assertFalse(gate["test_gate"]["reused"])
        self.assertEqual(
            len([cmd for cmd in seen if "test-shards" in " ".join(cmd)]), 1
        )

    def test_candidate_gate_docs_branch_runs_only_docs_checks_with_docs_proof(self):
        self.write_verify(
            'focused = \'make test TEST_ONLY="{tests}"\'\n'
            'full = "make test-shards"\n'
            'full_when = ["src/**"]\n'
            'docs_checks = ["make docs-check"]\n\n'
            "[verify.map]\n"
            '"src/**" = ["UnitTests"]\n'
        )
        wt = self.opened()
        self.commit(wt, "README.md", "doc\n")
        head = self.head_of(wt)
        seen, original = [], sk_unit.run

        def spy(cmd, cwd=None, timeout=300, env=None):
            seen.append(list(cmd))
            return original(cmd, cwd, timeout, env)

        with mock.patch.object(sk_unit, "run", spy):
            out = self.ok("test-gate")
        self.assertEqual(out["selection"]["class"], "docs")
        self.assertEqual(out["test_gate"]["kind"], "docs")
        self.assertTrue(out["test_gate"]["passed"])
        self.assertEqual(
            [cmd for cmd in seen if cmd[:1] == ["make"]],
            [["make", "docs-check"]],
        )
        self.assertTrue(
            (
                self.run_dir / "evidence" / "tests" / f"{head}-docs.json"
            ).is_file()
        )
        self.assertTrue(sk_tests.proven(self.run_dir, head, "docs"))

    def test_candidate_gate_focused_branch_runs_focused_without_full(self):
        self.write_verify(
            'focused = \'make test TEST_ONLY="{tests}"\'\n'
            'full = "make test-shards"\n'
            'full_when = ["shared/**"]\n'
            'docs_checks = ["make docs-check"]\n\n'
            "[verify.map]\n"
            '"f.txt" = ["AppTests"]\n'
        )
        wt = self.opened()
        self.commit(wt)
        head = self.head_of(wt)
        seen, original = [], sk_unit.run

        def spy(cmd, cwd=None, timeout=300, env=None):
            seen.append(list(cmd))
            return original(cmd, cwd, timeout, env)

        with mock.patch.object(sk_unit, "run", spy):
            out = self.ok("test-gate")
        self.assertEqual(out["selection"]["class"], "code")
        self.assertFalse(out["selection"]["needs_full"])
        self.assertEqual(out["selection"]["focused_cmd"], 'make test TEST_ONLY="AppTests"')
        self.assertEqual(out["test_gate"]["kind"], "focused")
        self.assertTrue(out["test_gate"]["passed"])
        self.assertEqual(
            [cmd for cmd in seen if cmd[:1] == ["make"]],
            [["make", "test", "TEST_ONLY=AppTests"]],
        )
        self.assertTrue(
            (
                self.run_dir / "evidence" / "tests" / f"{head}-focused.json"
            ).is_file()
        )
        self.assertTrue(sk_tests.proven(self.run_dir, head, "focused"))

    def test_candidate_gate_full_branch_runs_verify_full(self):
        self.write_verify(
            'focused = \'make test TEST_ONLY="{tests}"\'\n'
            'full = "make test-shards"\n'
            'full_when = ["src/**"]\n'
            'docs_checks = ["make docs-check"]\n\n'
            "[verify.map]\n"
            '"src/**" = ["UnitTests"]\n'
        )
        wt = self.opened()
        Path(wt, "src").mkdir()
        self.commit(wt, "src/app.py", "x = 1\n")
        head = self.head_of(wt)
        seen, original = [], sk_unit.run

        def spy(cmd, cwd=None, timeout=300, env=None):
            seen.append(list(cmd))
            return original(cmd, cwd, timeout, env)

        with mock.patch.object(sk_unit, "run", spy):
            out = self.ok("test-gate")
        self.assertEqual(out["selection"]["class"], "code")
        self.assertTrue(out["selection"]["needs_full"])
        self.assertEqual(out["test_gate"]["kind"], "full")
        self.assertEqual(
            [cmd for cmd in seen if cmd[:1] == ["make"]],
            [["make", "test-shards"]],
        )
        self.assertTrue(
            (
                self.run_dir / "evidence" / "tests" / f"{head}-full.json"
            ).is_file()
        )
        self.assertTrue(sk_tests.proven(self.run_dir, head, "full"))

    def test_candidate_gate_missing_command_for_branch_cites_key(self):
        self.write_verify(
            'focused = \'make test TEST_ONLY="{tests}"\'\n'
            'full = "make test-shards"\n'
            'full_when = ["src/**"]\n'
            'docs_checks = []\n\n'
            "[verify.map]\n"
            '"src/**" = ["UnitTests"]\n'
        )
        wt = self.opened()
        self.commit(wt, "README.md", "doc\n")
        code, out = self.call("test-gate")
        self.assertEqual(code, 2, out)
        self.assertIn("verify.docs_checks", out["failed"]["detail"])

    def test_candidate_gate_missing_focused_command_cites_key(self):
        self.write_verify(
            'focused = ""\n'
            'full = "make test-shards"\n'
            'full_when = ["shared/**"]\n'
            'docs_checks = ["make docs-check"]\n\n'
            "[verify.map]\n"
            '"f.txt" = ["AppTests"]\n'
        )
        wt = self.opened()
        self.commit(wt)
        code, out = self.call("test-gate")
        self.assertEqual(code, 2, out)
        self.assertIn("verify.focused", out["failed"]["detail"])

    def test_candidate_gate_missing_full_command_cites_key(self):
        self.write_verify(
            'focused = \'make test TEST_ONLY="{tests}"\'\n'
            'full = ""\n'
            'full_when = []\n'
            'docs_checks = ["make docs-check"]\n'
        )
        wt = self.opened()
        self.commit(wt)
        code, out = self.call("test-gate")
        self.assertEqual(code, 2, out)
        self.assertIn("verify.full", out["failed"]["detail"])

    def test_candidate_gate_discards_when_head_changes_during_run(self):
        wt = self.opened()
        self.commit(wt)
        head = self.head_of(wt)
        original = sk_unit.run
        committed = []

        def spy(cmd, cwd=None, timeout=300, env=None):
            result = original(cmd, cwd, timeout, env)
            if (
                not committed
                and cmd[:1] == ["make"]
                and "test-shards" in " ".join(cmd)
            ):
                committed.append(1)
                Path(wt, "novo.txt").write_text("x\n", encoding="utf-8")
                original(["git", "add", "-A"], wt, 300, env)
                original(["git", "commit", "-q", "-m", "mudou"], wt, 300, env)
            return result

        with mock.patch.object(sk_unit, "run", spy):
            out = self.fails("test-gate", "candidate_stale")
        self.assertTrue(committed)
        self.assertNotEqual(self.head_of(wt), head)
        self.assertFalse(
            (
                self.run_dir / "evidence" / "tests" / f"{head}-full.json"
            ).exists()
        )
        self.assertIn("log", out)


if __name__ == "__main__":
    unittest.main()
