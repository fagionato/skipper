#!/usr/bin/env python3
"""Revisão final oficial contra git/gh e CLIs de modelos falsos; sem rede/modelos reais."""
try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import os
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sk_codex_runner
import sk_opencode_runner
import sk_quota
import sk_state
from test_sk_unit import Base, sh
from test_sk_codex_runner import FAKE as CODEX_FAKE, SESSION
from test_sk_opencode_runner import FAKE as OPENCODE_FAKE, AGENT_FILE


class AndroidDeliveryRunners(Base):
    def setup_runner(self, kind, scenario="ok"):
        wt = self.android_with_pr(foundation=True)
        role = "reviewer_risk"
        model, effort = ("gpt-6.1-sol", "xhigh") if kind == "codex" else ("opencode-go/deepseek-v4.1-flash", "max")
        state = sk_state.load_state(self.run_dir)
        state["orchestrator"] = {"harness": "claude" if kind == "codex" else "codex"}
        state["profile"] = {"harness": "claude" if kind == "codex" else "codex", "source": "Teste",
                            "roles": {role: {"model": model, "effort": effort, "runner": kind}}}
        sk_state.save_state(self.run_dir, state)
        bin_dir = self.root / "bin"
        binary = bin_dir / kind
        template = CODEX_FAKE if kind == "codex" else OPENCODE_FAKE
        binary.write_text(template.format(python=sys.executable, session=SESSION))
        binary.chmod(0o755)
        spec = {"scenario": scenario, "text": "## Veredito\nAPROVAR"}
        if kind == "opencode":
            agents = Path(wt) / ".opencode/agents"
            agents.mkdir(parents=True)
            (agents / "skipper-revisor.md").write_text(AGENT_FILE.with_name("skipper-revisor.md").read_text())
            sh(wt, "git", "add", ".opencode")
            sh(wt, "git", "commit", "-qm", "agente fixture")
            self.ok("publish")
            spec.update(agent="skipper-revisor", dirty=scenario == "dirty",
                        rules=sk_opencode_runner.parse_agent_rules(AGENT_FILE.with_name("skipper-revisor.md").read_text()),
                        export={"provider": "opencode-go", "model": "deepseek-v4.1-flash", "variant": "max", "agent": "skipper-revisor"})
        (bin_dir / "spec.json").write_text(json.dumps(spec))
        home = self.root / "codex-home"
        home.mkdir()
        patcher = mock.patch.dict(os.environ, {"CODEX_HOME": str(home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        prompt = self.root / "prompt.md"
        prompt.write_text("Revise o candidato completo da US-001, somente leitura.")
        return wt, ["run", "--run", str(self.run_dir), "--unit", "US-001", "--role", role,
                    "--worktree", wt, "--final-review", "--prompt-file", str(prompt)]

    def execute(self, kind, args):
        runner = sk_codex_runner if kind == "codex" else sk_opencode_runner
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(sk_quota, "check", return_value={"action": "continue", "warnings": []}))
            if kind == "opencode":
                stack.enter_context(mock.patch.object(runner, "make_context", side_effect=lambda a: runner.Context(a.worktree, sandbox=False, role=a.role)))
            output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            code = runner.main(args)
        return code, json.loads(output.getvalue())

    def assert_final_delivery(self, kind):
        wt, args = self.setup_runner(kind)
        self.set_unit(rounds={"review": 3, "fix": 2})
        code, result = self.execute(kind, args)
        self.assertEqual(code, 0, result)
        review_id = result["delivery"]["review_id"]
        self.assertEqual(self.state()["delivery"]["active_review_id"], review_id)
        self.assertEqual(self.state()["delivery"]["reviews"][-1]["status"], "completed")
        self.assertEqual(self.state()["rounds"]["review"], 3)
        record = sk_opencode_runner.record_path(self.run_dir, "US-001", "reviewer_risk", call=review_id)
        self.assertTrue(record.is_file())
        self.ok("design-review", "US-001", "--request")
        # Another final attempt gets a fresh record even though the correction budget is exhausted.
        again, next_result = self.execute(kind, args)
        self.assertEqual(again, 0, next_result)
        self.assertNotEqual(next_result["delivery"]["review_id"], review_id)
        self.assertTrue(record.is_file())

    def test_codex_final_mode_records_and_imports_exact_candidate_without_round_four(self):
        self.assert_final_delivery("codex")

    def test_opencode_final_mode_records_and_imports_exact_candidate_without_round_four(self):
        self.assert_final_delivery("opencode")

    def test_codex_runner_reviews_the_actual_integration_commit_then_completes(self):
        import sk_unit
        wt, args = self.setup_runner("codex")
        self.assertEqual(self.execute("codex", args)[0], 0)
        self.ok("design-review", "US-001", "--request")
        self.ok("design-review", "US-001", "--request-id", self.state()["design_review"]["id"], "--approve", "desenho original")
        self.ok("test-gate")
        original = sk_unit.run
        advanced = []
        def race(cmd, cwd=None, timeout=300):
            if cmd[:3] == ["gh", "pr", "merge"] and not advanced:
                advanced.append(True)
                self.advance_main()
            return original(cmd, cwd, timeout)
        with mock.patch.object(sk_unit, "run", race):
            self.fails("merge", "integration_pending")
        code, failed = self.execute("codex", args)
        self.assertEqual(code, 2, failed)
        self.assertIn("integration-prepare", failed["error"])
        prepared = self.ok("integration-prepare")
        self.ok("integration-checks")
        args[args.index("--worktree") + 1] = prepared["worktree"]
        code, reviewed = self.execute("codex", args)
        self.assertEqual(code, 0, reviewed)
        self.assertEqual(reviewed["git"]["head"], prepared["merge_commit"])
        calls = [json.loads(line) for line in (self.root / "bin/calls.jsonl").read_text().splitlines()]
        prompt = [call["stdin"] for call in calls if call["args"][:1] == ["exec"]][-1]
        self.assertIn(prepared["merge_commit"], prompt)
        self.assertIn('"kind": "integration"', prompt)
        self.ok("design-review", "US-001", "--request")
        self.ok("design-review", "US-001", "--request-id", self.state()["design_review"]["id"], "--approve", "integração aprovada")
        self.ok("integration-complete")
        self.assertEqual(self.state()["status"], "merged")

    def test_codex_profile_mismatch_does_not_create_valid_proof(self):
        _, args = self.setup_runner("codex")
        path = self.root / "bin/spec.json"
        spec = json.loads(path.read_text())
        spec["model"] = "outro-modelo"
        path.write_text(json.dumps(spec))
        code, result = self.execute("codex", args)
        self.assertEqual(code, 1, result)
        self.assertEqual(self.state()["delivery"]["reviews"][-1]["status"], "failed")
        self.fails("design-review", "review_pending", "US-001", "--request")

    def test_opencode_worktree_mutation_fails_and_can_be_reconciled(self):
        wt, args = self.setup_runner("opencode", "dirty")
        code, result = self.execute("opencode", args)
        self.assertEqual(code, 1, result)
        self.assertEqual(self.state()["delivery"]["phase"], "editing")
        pending = self.state()["delivery"]["active_review_id"]
        Path(wt, "sujo.txt").unlink()
        self.ok("review-final", "US-001", "--cancel", pending, "--reason", "processo já encerrado")
        self.final_review()
        self.ok("design-review", "US-001", "--request")

    def test_final_mode_cannot_be_used_for_implementer_or_with_correction_review_round(self):
        _, args = self.setup_runner("opencode")
        code, _ = self.execute("opencode", args + ["--review-round", "3"])
        self.assertEqual(code, 2)
        args[args.index("--role") + 1] = "implementer"
        self.assertEqual(self.execute("opencode", args)[0], 2)

    def test_final_dry_run_creates_no_attempt(self):
        _, args = self.setup_runner("codex")
        code, result = self.execute("codex", args + ["--dry-run"])
        self.assertEqual(code, 0, result)
        self.assertEqual(self.state()["delivery"]["reviews"], [])

    def test_generic_set_and_push_cannot_forge_approval_or_drop_qa(self):
        self.android_with_pr()
        self.final_review()
        self.ok("qa-prepare")
        for command, path, value in (("set", "queue.0.delivery.qa_requests.0.approved", "true"),
                                     ("set", "queue.0.user_test", '{"needed":false}'),
                                     ("set", "queue.0.delivery", "null"),
                                     ("push", "queue.0.delivery.reviews", '{}'),
                                     ("set", "queue.0.platform", '"ios"')):
            before = (self.run_dir / "state.json").read_bytes()
            with self.subTest(path=path), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                with mock.patch.object(sys, "argv", ["sk_state.py", command, "--run", str(self.run_dir), path, value]):
                    sk_state.main()
            self.assertEqual((self.run_dir / "state.json").read_bytes(), before)
        self.fails("merge", "qa_pending")
