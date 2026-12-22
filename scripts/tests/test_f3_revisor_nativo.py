#!/usr/bin/env python3
"""F3: revisor nativo sem trabalho manual (prompts, review-report e native-result)."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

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
import sk_handoff
import sk_state
import sk_unit
from test_sk_unit import Base, sh

SCRIPTS = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "f3_revisor_nativo"
ANDROID_CONFIG = Path(__file__).resolve().parent / "fixtures" / "handoff-exemplo-android.skipper.toml"

BASE_SHA = "7a1ddad4cbcd8145d27f32ca8cf4ba5b07d6494a"
ROUND1_SHA = "d3b21e685dcf9847e2a54d914f02fb297a838b60"
HEAD_SHA = "e87e42ddd16299c5001a11b152a4c5e4afddedce"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.test",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.test",
    "GIT_AUTHOR_DATE": "2026-01-02T03:04:05Z",
    "GIT_COMMITTER_DATE": "2026-01-02T03:04:05Z",
}


def build_prompt_fixture():
    """Run sintético (repo git + estado/triagem + brief/briefing/bloco) determinístico."""
    tmp = tempfile.TemporaryDirectory()
    root = Path(os.path.realpath(tmp.name))
    canonical = root / "repo"
    canonical.mkdir()
    env = dict(os.environ, **GIT_ENV)

    def git(cwd, *args):
        return subprocess.run(
            ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
        ).stdout.strip()

    git(canonical, "init", "-q", "-b", "main")
    (canonical / "README.md").write_text("demo\n", encoding="utf-8")
    git(canonical, "add", "-A")
    git(canonical, "commit", "-qm", "base")
    git(canonical, "checkout", "-qb", "feat/us-001-demo")
    (canonical / "src.txt").write_text("base\n", encoding="utf-8")
    git(canonical, "add", "-A")
    git(canonical, "commit", "-qm", "feat: base da unidade")
    (canonical / "fix.txt").write_text("fix\n", encoding="utf-8")
    git(canonical, "add", "-A")
    git(canonical, "commit", "-qm", "fix: fecha achado aceito")

    run_dir = root / "run"
    run_dir.mkdir()
    (run_dir / "brief-us-001.md").write_text(
        "# Brief US-001\nConteúdo sintético do brief da unidade.\n", encoding="utf-8"
    )
    (run_dir / "briefing.md").write_text(
        "# Brief US-001 (android)\n"
        "1. Objetivo: entregar o exemplo.\n"
        "5. Não-objetivos: não mudar o módulo legado.\n"
        "9. Risco/foco da revisão (ALTO): foco no caminho de erro e no rollback.\n",
        encoding="utf-8",
    )
    (run_dir / "bloco.md").write_text(
        "## US-001 — Unidade sintética\n\n"
        "Refs: §1.2, §2.3\n"
        "**Aceite:**\n- [ ] critério sintético do exemplo\n",
        encoding="utf-8",
    )
    state = {
        "schema": 1,
        "run_id": "run-f3",
        "status": "running",
        "repo": {"canonical_dir": str(canonical), "worktrees_base": str(root / "wts")},
        "constraints": ["Só Android", "Sem fallback silencioso"],
        "decisions": [
            {
                "unit": "US-001",
                "question": "Qual formato?",
                "answer": "Formato sintético.",
                "canonical": "§1.2",
            },
            {
                "unit": "US-002",
                "question": "Outra unidade?",
                "answer": "Não vaza nesta unidade.",
                "canonical": "§9",
            },
        ],
        "queue": [
            {
                "id": "US-001",
                "title": "Unidade sintética",
                "phase": "1.2",
                "kind": "story",
                "platform": "android",
                "risk": "normal",
                "foundation": False,
                "opus": False,
                "opus_marker": False,
                "worktree": str(canonical),
                "branch": "feat/us-001-demo",
                "brief_path": str(run_dir / "brief-us-001.md"),
                "status": "in_progress",
                "findings": [
                    {
                        "round": 1,
                        "severity": "major",
                        "ref": "src.txt:1",
                        "verdict": "aceito",
                        "motivo": "quebra o critério sintético",
                    },
                    {
                        "round": 1,
                        "severity": "nit",
                        "ref": "fix.txt:1",
                        "verdict": "rejeitado",
                        "motivo": "preferência sem impacto",
                    },
                ],
                "delivery": {
                    "version": 1,
                    "phase": "review_running",
                    "active_review_id": "rid-final",
                    "candidate": {
                        "id": "cand-f3",
                        "identity": {
                            "host": "github.com",
                            "repo": "exemplo/projeto",
                            "pr": 42,
                            "pr_id": "PR_fixture_42",
                            "branch": "feat/us-001-demo",
                            "head_sha": HEAD_SHA,
                            "base_ref": "main",
                            "base_sha": BASE_SHA,
                        },
                        "created_at": "2026-01-02T03:05:00-03:00",
                    },
                    "reviews": [
                        {
                            "id": "rid-final",
                            "candidate_id": "cand-f3",
                            "head_sha": HEAD_SHA,
                            "status": "running",
                            "started_at": "2026-01-02T03:06:00-03:00",
                            "verified": False,
                            "verdict": None,
                        }
                    ],
                },
            }
        ],
        "reviews": {
            "US-001": {
                "unit": "US-001",
                "key": "US-001",
                "cycles": [
                    {
                        "cycle": 1,
                        "legacy_rounds": 0,
                        "rounds": [
                            {
                                "round": 1,
                                "status": "completed",
                                "head_sha": ROUND1_SHA,
                                "result": "changes",
                            },
                            {
                                "round": 2,
                                "status": "reserved",
                                "head_sha": HEAD_SHA,
                                "result": None,
                            },
                        ],
                    }
                ],
            }
        },
        "profile": {
            "harness": "claude",
            "roles": {
                "reviewer": {"model": "claude-sonnet-5-5", "effort": "high"},
                "reviewer_risk": {"model": "gpt-6.1-sol", "effort": "xhigh"},
            },
        },
        "orchestrator": {
            "harness": "claude",
            "model": "claude-opus-5-5",
            "effort": "medium",
        },
    }
    sk_state.save_state(run_dir, state)
    return tmp, root, run_dir


def render_cli(role, run_dir, *extra):
    return subprocess.run(
        [
            sys.executable,
            "-B",
            str(SCRIPTS / "sk_handoff.py"),
            "render",
            "--config",
            str(ANDROID_CONFIG),
            "--role",
            role,
            "--run",
            str(run_dir),
            "--unit",
            "US-001",
            *extra,
        ],
        capture_output=True,
        text=True,
    )


class F3PromptGoldenTests(unittest.TestCase):
    def test_reviewer_round_prompt_matches_golden(self):
        tmp, root, run_dir = build_prompt_fixture()
        self.addCleanup(tmp.cleanup)
        proc = render_cli("reviewer_round", run_dir, "--round", "2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rendered = proc.stdout.replace(str(root), "<ROOT>")
        golden = (FIXTURES / "prompt-reviewer-round.txt").read_text(encoding="utf-8")
        self.assertEqual(rendered, golden)
        prompt = proc.stdout
        self.assertEqual(prompt.count("Você é o revisor adversarial"), 1)
        self.assertNotIn("1. Cada critério aberto", prompt)
        self.assertIn("Audite SOMENTE: 1) cada achado aceito foi fechado", prompt)
        self.assertIn("Só Android", prompt)
        self.assertIn("Formato sintético.", prompt)
        self.assertNotIn("Não vaza nesta unidade.", prompt)
        self.assertIn("não mudar o módulo legado", prompt)
        self.assertIn("foco no caminho de erro", prompt)
        self.assertIn("- [major] src.txt:1 — quebra o critério sintético", prompt)
        self.assertIn("- [nit] fix.txt:1 — preferência sem impacto", prompt)
        self.assertIn("fix: fecha achado aceito", prompt)
        self.assertIn(f"diff {ROUND1_SHA}..HEAD", prompt)
        self.assertIn("feat/us-001-demo", prompt)
        self.assertIsNotNone(sk_unit.REVIEW_VERDICT_RE.search(prompt))
        self.assertIsNotNone(
            sk_unit.REVIEW_VERDICT_RE.search("## Veredito\nMUDANÇAS NECESSÁRIAS\n")
        )
        self.assertIn("sk_unit.py review-report", prompt)

    def test_final_review_prompt_matches_golden(self):
        tmp, root, run_dir = build_prompt_fixture()
        self.addCleanup(tmp.cleanup)
        proc = render_cli("final_review", run_dir)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rendered = proc.stdout.replace(str(root), "<ROOT>")
        golden = (FIXTURES / "prompt-final-review.txt").read_text(encoding="utf-8")
        self.assertEqual(rendered, golden)
        prompt = proc.stdout
        self.assertEqual(prompt.count("Você é o revisor adversarial"), 1)
        self.assertEqual(prompt.count("Bloco da unidade:"), 1)
        self.assertIn("exemplo/projeto#42", prompt)
        self.assertIn("PR_fixture_42", prompt)
        self.assertIn("cand-f3", prompt)
        self.assertIn(f"Head {HEAD_SHA}", prompt)
        self.assertIn(f"Base main {BASE_SHA}", prompt)
        self.assertIn("Conteúdo sintético do brief da unidade.", prompt)
        self.assertIn("Não aprove com evidência incompleta.", prompt)
        self.assertIn("Só Android", prompt)
        self.assertIn("Formato sintético.", prompt)
        self.assertIn("não mudar o módulo legado", prompt)
        self.assertIn("foco no caminho de erro", prompt)
        self.assertIsNotNone(sk_unit.REVIEW_VERDICT_RE.search(prompt))
        self.assertIn("## Veredito\nAPROVAR", prompt)
        self.assertIn("## Veredito\nMUDANÇAS NECESSÁRIAS", prompt)
        self.assertNotIn("sk_unit.py review-report", prompt)
        self.assertIn("sk_unit.py review-final --native-result", prompt)

    def test_reviewer_round_without_previous_sha_fails_closed(self):
        tmp, _root, run_dir = build_prompt_fixture()
        self.addCleanup(tmp.cleanup)
        state = sk_state.load_state(run_dir)
        previous = state["reviews"]["US-001"]["cycles"][-1]["rounds"][0]
        previous.pop("head_sha")
        previous["completed_at"] = "2026-01-02T03:04:05Z"
        sk_state.save_state(run_dir, state)
        proc = render_cli("reviewer_round", run_dir, "--round", "2")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("run.previous_sha", proc.stderr)

    def test_reviewer_round_ambiguous_unrounded_findings_fail_closed(self):
        tmp, _root, run_dir = build_prompt_fixture()
        self.addCleanup(tmp.cleanup)
        state = sk_state.load_state(run_dir)
        for finding in state["queue"][0]["findings"]:
            finding.pop("round")
        state["reviews"]["US-001"]["cycles"][-1]["rounds"][1]["status"] = "completed"
        sk_state.save_state(run_dir, state)
        # Rodada 2 usa a rodada 1 como anterior: fallback sem `round` não é ambíguo.
        proc = render_cli("reviewer_round", run_dir, "--round", "2")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("src.txt:1", proc.stdout)
        # Rodada 3 teria a rodada 2 como anterior: achados sem `round` são ambíguos.
        proc = render_cli("reviewer_round", run_dir, "--round", "3")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("achados sem campo `round`", proc.stderr)

    def test_boundaries_fail_closed(self):
        tmp, _root, run_dir = build_prompt_fixture()
        self.addCleanup(tmp.cleanup)
        proc = render_cli("reviewer_round", run_dir, "--round", "1")
        self.assertEqual(proc.returncode, 2)
        self.assertIn("rodada >= 2", proc.stderr)
        state = sk_state.load_state(run_dir)
        state["queue"][0]["delivery"]["candidate"] = None
        sk_state.save_state(run_dir, state)
        proc = render_cli("final_review", run_dir)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("delivery.candidate", proc.stderr)


class F3ReviewReportTests(Base):
    def setUp(self):
        super().setUp()
        cfg = self.can / ".skipper.toml"
        text = cfg.read_text(encoding="utf-8")
        if "review_mode" not in text:
            if "[delivery]" in text:
                text = text.replace("[delivery]\n", '[delivery]\nreview_mode = "budget"\n', 1)
            else:
                text += '\n[delivery]\nreview_mode = "budget"\n'
            cfg.write_text(text, encoding="utf-8")

    def start_round(self, round_no=1, reviewer="revisor-f3"):
        code = self.sk_state_cmd("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        self.assertEqual(code, 0)
        code = self.sk_state_cmd(
            "review-bind", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", str(round_no), "--reviewer-id", reviewer,
        )
        self.assertEqual(code, 0)

    def test_review_report_writes_validated_file_for_review_complete(self):
        self.start_round()
        text = "## Veredito\nMUDANÇAS NECESSÁRIAS\n\n## Achados\n1. [major] src.txt:1 — problema\n"
        source = self.root / "relatorio.md"
        source.write_text(text, encoding="utf-8")
        out = self.ok("review-report", "US-001", "--round", "1", "--text-file", str(source))
        expected = self.run_dir / "report-reviewer-US-001-c1-r1.md"
        self.assertEqual(out["report_path"], str(expected))
        self.assertEqual(out["verdict"], "MUDANÇAS NECESSÁRIAS")
        self.assertEqual(out["result"], "changes")
        self.assertEqual(expected.read_text(encoding="utf-8"), text)
        self.assertEqual(out["sha256"], out["digest"])
        code = self.sk_state_cmd(
            "review-complete", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--report", str(expected), "--result", "changes",
        )
        self.assertEqual(code, 0)
        record = self.state_reviews_round(1)
        self.assertEqual(record["status"], "completed")
        self.assertEqual(record["result"], "changes")
        self.assertEqual(record["report_sha256"], out["digest"])

    def state_reviews_round(self, round_no):
        state = sk_state.load_state(self.run_dir)
        rounds = state["reviews"]["US-001"]["cycles"][-1]["rounds"]
        return next(item for item in rounds if item["round"] == round_no)

    def test_review_report_reads_stdin(self):
        self.start_round()
        text = "## Veredito\nAPROVAR\n\n## Achados\nNenhum.\n"
        with mock.patch.object(sys, "stdin", io.StringIO(text)):
            out = self.ok("review-report", "US-001", "--round", "1", "--stdin")
        self.assertEqual(out["verdict"], "APROVAR")
        self.assertEqual(out["result"], "approved")
        path = self.run_dir / "report-reviewer-US-001-c1-r1.md"
        self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_review_report_rejects_invalid_text_fail_closed(self):
        self.start_round()
        missing = self.root / "sem-veredito.md"
        missing.write_text("## Achados\nsem veredito\n", encoding="utf-8")
        self.fails("review-report", "review_verdict", "US-001", "--round", "1",
                   "--text-file", str(missing))
        self.assertFalse((self.run_dir / "report-reviewer-US-001-c1-r1.md").exists())
        empty = self.root / "vazio.md"
        empty.write_text("   \n", encoding="utf-8")
        self.fails("review-report", "review_report", "US-001", "--round", "1",
                   "--text-file", str(empty))
        code, out = self.call("review-report", "US-001", "--round", "0",
                              "--text-file", str(missing))
        self.assertEqual(code, 2, out)

    def test_review_report_does_not_overwrite_completed_round_different_text(self):
        self.start_round()
        first = self.root / "r1.md"
        first.write_text("## Veredito\nAPROVAR\n", encoding="utf-8")
        out = self.ok("review-report", "US-001", "--round", "1", "--text-file", str(first))
        code = self.sk_state_cmd(
            "review-complete", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--report", out["report_path"], "--result", "approved",
        )
        self.assertEqual(code, 0)
        other = self.root / "r2.md"
        other.write_text("## Veredito\nMUDANÇAS NECESSÁRIAS\n", encoding="utf-8")
        self.fails("review-report", "review_immutable", "US-001", "--round", "1",
                   "--text-file", str(other))
        self.assertIn("APROVAR", (self.run_dir / "report-reviewer-US-001-c1-r1.md").read_text(encoding="utf-8"))

    def test_review_report_never_overwrites_existing_different_bytes_any_status(self):
        # Rodada reservada/vinculada (ainda não concluída): mesma bytes idempotente, outro falha.
        self.start_round()
        same = self.root / "same.md"
        same.write_text("## Veredito\nAPROVAR\n", encoding="utf-8")
        self.ok("review-report", "US-001", "--round", "1", "--text-file", str(same))
        self.ok("review-report", "US-001", "--round", "1", "--text-file", str(same))
        other = self.root / "other.md"
        other.write_text("## Veredito\nMUDANÇAS NECESSÁRIAS\n", encoding="utf-8")
        self.fails("review-report", "review_immutable", "US-001", "--round", "1",
                   "--text-file", str(other))
        self.assertEqual((self.run_dir / "report-reviewer-US-001-c1-r1.md").read_text(encoding="utf-8"),
                         same.read_text(encoding="utf-8"))
        # Sem rodada no estado (review-begin ausente): arquivo existente também é protegido.
        path2 = self.run_dir / "report-reviewer-US-001-c1-r2.md"
        path2.write_text("## Veredito\nAPROVAR\n", encoding="utf-8")
        self.fails("review-report", "review_immutable", "US-001", "--round", "2",
                   "--text-file", str(other))
        self.assertEqual(path2.read_text(encoding="utf-8"), "## Veredito\nAPROVAR\n")
        self.ok("review-report", "US-001", "--round", "2", "--text-file", str(same))
        # Rodada concluída em estado antigo/migrado sem report_sha256: também protegida.
        state = sk_state.load_state(self.run_dir)
        state["reviews"]["US-001"]["cycles"][-1]["rounds"].append(
            {"round": 3, "status": "completed", "report_sha256": None,
             "result": "approved", "report": str(self.run_dir / "report-reviewer-US-001-c1-r3.md")}
        )
        sk_state.save_state(self.run_dir, state)
        path3 = self.run_dir / "report-reviewer-US-001-c1-r3.md"
        path3.write_text("## Veredito\nAPROVAR\n", encoding="utf-8")
        self.fails("review-report", "review_immutable", "US-001", "--round", "3",
                   "--text-file", str(other))
        self.assertEqual(path3.read_text(encoding="utf-8"), "## Veredito\nAPROVAR\n")


class F3NativeResultTests(Base):
    def native_ready(self):
        wt = self.android_with_pr()
        state = sk_state.load_state(self.run_dir)
        state["profile"] = {
            "harness": "claude",
            "roles": {
                "reviewer": {"model": "claude-sonnet-5-5", "effort": "high"},
                "reviewer_risk": {"model": "gpt-6.1-sol", "effort": "xhigh"},
            },
        }
        state["orchestrator"] = {
            "harness": "claude",
            "model": "claude-opus-5-5",
            "effort": "medium",
        }
        next(u for u in state["queue"] if u["id"] == "US-001")["risk"] = "normal"
        sk_state.save_state(self.run_dir, state)
        return wt

    def write_text(self, name="final-text.md", verdict="APROVAR"):
        path = self.root / name
        path.write_text(
            f"## Veredito\n{verdict}\n\n## Achados\nNenhum achado sintético.\n",
            encoding="utf-8",
        )
        return path

    def test_native_result_builds_finish_json_and_finish_accepts_it(self):
        wt = self.native_ready()
        started = self.ok("review-final", "US-001", "--start")
        head = sh(wt, "git", "rev-parse", "HEAD")
        branch = self.state()["branch"]
        expected_snapshot = {"head": head, "branch": branch, "dirty_files": 0}
        self.assertEqual(started["git_before"], expected_snapshot)
        record = self.state()["delivery"]["reviews"][-1]
        self.assertEqual(record["git_before"], expected_snapshot)
        text_file = self.write_text()
        native = self.ok(
            "review-final", "US-001", "--native-result",
            "--review-id", started["review_id"],
            "--text-file", str(text_file),
            "--started-at", "2026-01-02T03:04:05Z",
        )
        result_file = Path(native["result_file"])
        self.assertEqual(result_file, self.run_dir / "evidence" / f"native-final-{started['review_id']}.json")
        self.assertTrue(result_file.is_file())
        payload = json.loads(result_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["delivery"], {
            "review_id": started["review_id"], "candidate": started["candidate"],
        })
        self.assertEqual(payload["status"], "completed")
        self.assertEqual(payload["started_at"], "2026-01-02T03:04:05Z")
        self.assertEqual(payload["git_before"], expected_snapshot)
        self.assertEqual(payload["git"], expected_snapshot)
        self.assertEqual(payload["final_text"], text_file.read_text(encoding="utf-8"))
        self.assertEqual(payload["verification"], {
            "match": True,
            "method": "native-subagent",
            "model": "claude-sonnet-5-5",
            "effort": "high",
        })
        self.assertEqual(native["verdict"], "APROVAR")
        finished = self.ok(
            "review-final", "US-001", "--finish", started["review_id"],
            "--result", str(result_file),
        )
        review = finished["review"]
        self.assertEqual(review["status"], "completed")
        self.assertTrue(review["verified"])
        self.assertEqual(review["verdict"], "APROVAR")
        self.assertEqual(self.state()["delivery"]["active_review_id"], started["review_id"])
        final_copy = self.run_dir / "evidence" / f"final-{started['review_id']}.json"
        self.assertEqual(final_copy.read_bytes(), result_file.read_bytes())
        self.assertEqual(review["result_file"], str(final_copy))

    def test_finish_with_text_file_does_native_result_and_finish(self):
        self.native_ready()
        started = self.ok("review-final", "US-001", "--start")
        text_file = self.write_text()
        out = self.ok(
            "review-final", "US-001", "--finish", started["review_id"],
            "--text-file", str(text_file),
            "--started-at", "2026-01-02T03:04:05Z",
        )
        self.assertEqual(out["review"]["status"], "completed")
        self.assertTrue(out["review"]["verified"])
        self.assertEqual(out["review"]["verdict"], "APROVAR")
        self.assertTrue((self.run_dir / "evidence" / f"native-final-{started['review_id']}.json").is_file())
        self.assertTrue((self.run_dir / "evidence" / f"final-{started['review_id']}.json").is_file())

    def test_native_result_rejects_missing_verdict_and_wrong_ticket(self):
        self.native_ready()
        started = self.ok("review-final", "US-001", "--start")
        bad = self.root / "bad.md"
        bad.write_text("## Achados\nsem veredito\n", encoding="utf-8")
        self.fails(
            "review-final", "review_verdict", "US-001", "--native-result",
            "--review-id", started["review_id"], "--text-file", str(bad),
        )
        self.assertFalse(
            (self.run_dir / "evidence" / f"native-final-{started['review_id']}.json").exists()
        )
        good = self.write_text()
        self.fails(
            "review-final", "review_stale", "US-001", "--native-result",
            "--review-id", "outra-tentativa", "--text-file", str(good),
        )

    def test_text_file_and_started_at_rejected_with_non_native_modes(self):
        self.native_ready()
        text_file = self.write_text()
        cases = (
            ("--start", "--text-file", str(text_file)),
            ("--start", "--started-at", "2026-01-02T03:04:05Z"),
            ("--cancel", "tid", "--text-file", str(text_file)),
            ("--cancel", "tid", "--started-at", "2026-01-02T03:04:05Z"),
            ("--triage", "tid", "--text-file", str(text_file)),
            ("--triage", "tid", "--started-at", "2026-01-02T03:04:05Z"),
        )
        for extra in cases:
            with self.subTest(extra=extra):
                code, out = self.call("review-final", "US-001", *extra)
                self.assertEqual(code, 2, out)
                self.assertFalse(out["ok"])
                self.assertEqual(out["failed"]["check"], "uso_ou_ambiente")
        self.assertEqual(self.state()["delivery"]["reviews"], [])

    def test_native_result_records_dirty_worktree_and_finish_marks_failed(self):
        wt = self.native_ready()
        started = self.ok("review-final", "US-001", "--start")
        Path(wt, "dirty.txt").write_text("x\n", encoding="utf-8")
        text_file = self.write_text()
        native = self.ok(
            "review-final", "US-001", "--native-result",
            "--review-id", started["review_id"], "--text-file", str(text_file),
        )
        self.assertEqual(native["status"], "failed")
        self.assertFalse(native["verification"]["match"])
        self.assertEqual(native["git"]["dirty_files"], 1)
        Path(wt, "dirty.txt").unlink()
        out = self.ok(
            "review-final", "US-001", "--finish", started["review_id"],
            "--result", native["result_file"],
        )
        self.assertEqual(out["review"]["status"], "failed")
        self.assertFalse(out["review"]["verified"])
        self.assertIsNone(out["review"]["verdict"])


if __name__ == "__main__":
    unittest.main()
