try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_state

class BugStepsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run = Path(self.tmp.name)
        self.state = {"status": "running", "scope": {"kind": "bugs"}, "current_us": None,
                      "repo": {"canonical_dir": str(self.run)},
                      "queue": sk_state.queue_from_resolved([{"id": "BUG-224"}])}
        (self.run / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n\n[delivery]\nreview_mode = "budget"\n',
            encoding="utf-8",
        )
        sk_state.save_state(self.run, self.state)
        self.plan = self.run / "plan.json"
        self.plan.write_text(json.dumps([{"id": f"E{i}", "title": f"Stage {i}",
                                         "briefing": f"Criteria {i}"} for i in range(1, 3)]))

    def call(self, *args):
        parsed = sk_state.build_parser().parse_args([args[0], "--run", str(self.run), *args[1:]])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return parsed.func(parsed)

    def register(self):
        return self.call("steps-plan", "--unit", "BUG-224", "--file", str(self.plan))

    def step(self, action, step="E1", **kwargs):
        argv = ["step", "--unit", "BUG-224", "--step", step, "--action", action]
        if action == "review":
            report = self.run / f"report-{step}-{len(list(self.run.glob('report-*.md')))}.md"
            report.write_text("relatório de teste\n", encoding="utf-8")
            kwargs.setdefault("reviewer-id", f"rev-{step}-{report.stem}")
            kwargs.setdefault("report", str(report))
            kwargs.setdefault("review-result", "changes")
        for k, v in kwargs.items():
            argv.extend(["--" + k, v])
        return self.call(*argv)

    def load(self):
        return sk_state.load_state(self.run)

    def complete(self, step):
        self.step("start", step, commit="a" * 40)
        self.step("review", step)
        self.step("verify", step)
        self.step("complete", step, commit="b" * 40, evidence="RUN_LOG.md#tests",
                  handoff="CONTEXTO.md#" + step)

    def test_default_legacy_run_has_no_plan_and_can_finish(self):
        self.assertNotIn("execution_plan", self.load()["queue"][0])
        self.call("set", "queue.0.status", "merged")
        self.call("set", "status", "completed")
        self.assertEqual(self.load()["status"], "completed")

    def test_sequential_stages_preserve_checkpoint_across_reload(self):
        self.register()
        self.complete("E1")
        saved = self.load()["queue"][0]["execution_plan"]["steps"][0]
        self.register()  # idempotent replay must not reset completed checkpoint
        self.assertEqual(saved, self.load()["queue"][0]["execution_plan"]["steps"][0])
        self.step("current")
        self.complete("E2")
        unit = self.load()["queue"][0]
        self.assertEqual(unit["status"], "verifying")
        self.assertTrue(all(s["status"] == "completed" for s in unit["execution_plan"]["steps"]))
        self.call("set", "queue.0.status", "merged")
        self.call("set", "status", "completed")

    def test_no_skipping_or_premature_closure_and_atomic_failure(self):
        self.register()
        original = (self.run / "state.json").read_bytes()
        for action in [lambda: self.step("start", "E2", commit="a" * 40),
                       lambda: self.call("set", "queue.0.status", "merged"),
                       lambda: self.call("set", "queue.0.pr", '{"number":123}'),
                       lambda: self.call("set", "status", "completed")]:
            with self.assertRaises(SystemExit):
                action()
            self.assertEqual(original, (self.run / "state.json").read_bytes())

    def test_review_resume_and_correction_counters_are_per_stage(self):
        self.register()
        self.step("start", commit="a" * 40)
        self.step("review")
        self.step("review")  # duplicate after crash
        self.assertEqual(self.load()["queue"][0]["execution_plan"]["steps"][0]["rounds"]["review"], 1)
        self.step("fix")
        self.step("review")
        self.step("verify")
        self.step("complete", commit="b" * 40, evidence="tests", handoff="handoff")
        self.step("start", "E2", commit="b" * 40)
        self.assertEqual(self.load()["queue"][0]["execution_plan"]["steps"][1]["rounds"],
                         {"review": 0, "fix": 0})

    def test_waiting_user_cannot_be_overridden_by_stage(self):
        self.register()
        self.call("set", "status", "waiting_user")
        with self.assertRaises(SystemExit):
            self.step("start", commit="a" * 40)
        self.step("current")  # read-only reconciliation remains possible

    def test_invalid_plan_and_plan_replacement_rejected(self):
        self.register()
        self.plan.write_text('[{"id":"E1","title":"different","briefing":"x"}]')
        with self.assertRaises(SystemExit):
            self.register()
        for data in [[], [{"id": "E1", "title": "x", "briefing": " "}],
                     [{"id": "E1", "title": "x", "briefing": "x", "status": "completed"}]]:
            self.plan.write_text(json.dumps(data))
            with self.assertRaises(SystemExit):
                self.register()

    def test_completion_requires_review_verification_and_evidence(self):
        self.register()
        with self.assertRaises(SystemExit):
            self.step("start", commit="short")
        self.step("start", commit="a" * 40)
        with self.assertRaises(SystemExit):
            self.step("complete", commit="b" * 40, evidence="tests", handoff="x")
        self.step("review")
        self.step("verify")
        with self.assertRaises(SystemExit):
            self.step("complete", commit="b" * 40)

    def test_verification_failure_returns_to_same_stage_fixer(self):
        self.register()
        self.step("start", commit="a" * 40)
        self.step("review")
        self.step("verify")
        self.step("fix")
        self.assertEqual(self.load()["queue"][0]["execution_plan"]["steps"][0]["status"], "fixing")
        self.step("review")
        self.step("verify")
        self.step("complete", commit="b" * 40, evidence="green", handoff="contract")

    def test_correction_limit(self):
        self.register()
        self.step("start", commit="a" * 40)
        self.step("review")
        self.step("fix")
        self.step("review")
        with self.assertRaises(SystemExit):
            self.step("fix")

    def test_third_review_needs_author_approval_and_is_recorded(self):
        self.register()
        self.step("start", commit="a" * 40)
        self.step("review")
        self.step("fix")
        self.step("review")
        approval = "Autor autorizou a 3ª rodada de review do BUG-224 na conversa"
        with self.assertRaises(SystemExit):
            self.step("fix")  # limite padrão: 2 revisões
        opened = self.call(
            "ask-extra-round", "--unit", "BUG-224", "--step", "E1", "--round", "3"
        )
        self.assertEqual(opened, 0)
        answer = self.run / "approval.txt"
        answer.write_text(approval, encoding="utf-8")
        self.assertEqual(
            self.call("resume", "--answer-file", str(answer)), 0
        )
        self.step("fix", **{"author-approved": approval})
        self.step("review", **{"author-approved": approval})
        stage = self.load()["queue"][0]["execution_plan"]["steps"][0]
        self.assertEqual(stage["rounds"], {"review": 3, "fix": 2})
        self.assertEqual(stage["author_approval"], approval)
        with self.assertRaises(SystemExit):
            self.step("fix", **{"author-approved": approval})  # não há 4ª rodada
        state = self.load()
        self.assertEqual(state["status"], "error")
        self.assertEqual(state["error"]["step"], "review_limit")
        answer = self.run / "answer.txt"
        answer.write_text("continuar", encoding="utf-8")
        diag = self.run / "diag.json"
        diag.write_text(
            json.dumps(
                {
                    "unit": "BUG-224#E1",
                    "cause": "estouro do orçamento da etapa",
                    "corrective_action": "seguir para verificação",
                    "evidence": "três revisões registradas",
                }
            ),
            encoding="utf-8",
        )
        self.call(
            "resume",
            "--answer-file",
            str(answer),
            "--diagnosis-file",
            str(diag),
        )
        self.step("verify")
        self.step("complete", commit="b" * 40, evidence="tests", handoff="handoff")


if __name__ == "__main__":
    unittest.main()
