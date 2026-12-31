"""Runner Antigravity (Gemini via agy) com um `agy` falso: nenhum modelo, rede ou custo."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import sk_antigravity_runner as ag
import sk_profiles
import sk_state

FAKE_AGY = """#!/bin/sh
cat > /dev/null
if [ -n "$FAKE_AGY_WRITE" ]; then echo x > "$PWD/sujou.txt"; fi
if [ -n "$FAKE_AGY_QUOTA_REPORT" ]; then
  if [ -n "$FAKE_AGY_DENIED" ]; then
    echo '{"conversation_id":"c-1","status":"SUCCESS","response":"Relatório: quota exceeded; rate_limit; HTTP 429","num_turns":1,"denied_actions":["shell"]}'
  else
    echo '{"conversation_id":"c-1","status":"SUCCESS","response":"Relatório: quota exceeded; rate_limit; HTTP 429","num_turns":1}'
  fi
  exit 0
fi
if [ -n "$FAKE_AGY_QUOTA" ]; then
  echo '{"conversation_id":"c-1","status":"ERROR","response":"","error":"Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 163h43m41s.","finished_reason":"error"}'
  echo 'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): quota","status":"RESOURCE_EXHAUSTED","error_code":429,"retryable":true}' >&2
  exit 1
fi
echo '{"conversation_id":"c-1","status":"SUCCESS","response":"OK\\nVEREDITO: APROVADO","num_turns":1,"usage":{"total_tokens":10}}'
"""


def profile(role, model="gemini-4-hydrogen", effort="xhigh", harness="claude"):
    return {"harness": harness, "roles": {role: {"model": model, "effort": effort,
                                                 "runner": "antigravity"}}}


class ValidationTest(unittest.TestCase):
    def test_family(self):
        self.assertEqual(sk_profiles.model_family("gemini-4-hydrogen"), "gemini")
        self.assertIn("antigravity", sk_profiles.RUNNERS)

    def test_all_external_roles_any_harness(self):
        for harness in ("claude", "codex", "opencode", "dsh", "muse", "antigravity"):
            for role in ag.EXTERNAL_ROLES:
                sk_state.validate_profile(profile(role, harness=harness),
                                          require_codex_roles=False)

    def test_accepts_claude_opus_via_antigravity(self):
        for role in ("arbiter", "arbiter_risk"):
            sk_state.validate_profile(
                profile(role, model="claude-opus-5-5", effort="medium"),
                require_codex_roles=False,
            )
        ag.check_model("claude-opus-5-5", "medium")
        ag.check_model("claude-sonnet-5-5", "high")

    def test_rejects(self):
        bad = [
            profile("orchestrator"),
            profile("reviewer", model="gemini-4-hydrogen-xhigh"),
            profile("reviewer", effort="max"),
            profile("reviewer", model="gpt-5"),
            profile("arbiter", model="claude-opus-5-5", effort="xhigh"),
            profile("arbiter", model="claude-opus-5-5-medium", effort="medium"),
        ]
        for prof in bad:
            with self.assertRaises(ValueError):
                sk_state.validate_profile(prof, require_codex_roles=False)

    def test_family_rule_with_gemini(self):
        prof = {"harness": "claude", "table_version": 1, "roles": {
            "implementer": {"model": "gemini-4-hydrogen", "effort": "high",
                            "runner": "antigravity"},
            "reviewer": {"model": "gemini-helium", "effort": "high", "runner": "antigravity"},
        }}
        sk_state.validate_profile(prof)


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        fake = self.tmp / "agy"
        fake.write_text(FAKE_AGY)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        os.environ["SKIPPER_AGY"] = str(fake)
        self.wt = self.tmp / "wt"
        self.wt.mkdir()
        for cmd in (["init", "-q"], ["-c", "user.email=a@b", "-c", "user.name=a",
                                     "commit", "-q", "--allow-empty", "-m", "i"]):
            subprocess.run(["git", "-C", str(self.wt), *cmd], check=True)
        self.prompt = self.tmp / "p.md"
        self.prompt.write_text("revise")

    def tearDown(self):
        os.environ.pop("SKIPPER_AGY", None)
        os.environ.pop("FAKE_AGY_WRITE", None)
        os.environ.pop("FAKE_AGY_QUOTA", None)
        os.environ.pop("FAKE_AGY_QUOTA_REPORT", None)
        os.environ.pop("FAKE_AGY_DENIED", None)

    def run_cli(self, *extra):
        out = StringIO()
        with redirect_stdout(out):
            code = ag.main(["run", "--model", "gemini-4-hydrogen", "--effort", "xhigh",
                            "--unit", "U-1", "--worktree", str(self.wt), "--prompt-file",
                            str(self.prompt), "--out-dir", str(self.tmp / "ev"), *extra])
        return code, json.loads(out.getvalue())

    def test_reviewer_plan_mode_and_final_result(self):
        delivery = self.tmp / "d.json"
        delivery.write_text(json.dumps({"review_id": "r1", "candidate": {"x": 1}}))
        code, out = self.run_cli("--role", "reviewer", "--delivery-file", str(delivery))
        self.assertEqual(code, 0, out)
        ev = json.loads(Path(out["evidence"]).read_text())
        self.assertEqual(ev["mode"], "plan")
        self.assertIn("--effort", ev["argv"])
        self.assertIn("--dangerously-skip-permissions", ev["argv"])
        self.assertTrue(ev["verification"]["match"])
        result = json.loads(Path(out["final_result"]).read_text())
        self.assertEqual(result["delivery"]["review_id"], "r1")
        self.assertEqual(result["status"], "completed")

    def test_reviewer_that_writes_fails(self):
        os.environ["FAKE_AGY_WRITE"] = "1"
        code, out = self.run_cli("--role", "reviewer")
        self.assertEqual(code, 1)
        self.assertTrue(out["worktree_changed"])

    def test_implementer_auto_mode_may_write(self):
        os.environ["FAKE_AGY_WRITE"] = "1"
        code, out = self.run_cli("--role", "implementer", "--conversation", "c-0")
        self.assertEqual(code, 0, out)
        ev = json.loads(Path(out["evidence"]).read_text())
        self.assertEqual(ev["mode"], "auto")
        self.assertIn("c-0", ev["argv"])

    def test_reviewer_rejects_conversation(self):
        for role in ("arbiter", "arbiter_risk"):
            with self.subTest(role=role):
                code, out = self.run_cli("--role", role, "--conversation", "c-0")
                self.assertEqual(code, 2)

    def test_run_profile_arbiter_and_arbiter_risk(self):
        run = self.tmp / "run"
        run.mkdir()
        roles = {
            "orchestrator": {"model": "gemini-helium", "effort": "high"},
            "implementer": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max",
                            "runner": "opencode"},
            "reviewer": {"model": "opencode-go/glm-5.3-flash", "effort": "max",
                         "runner": "opencode"},
            "arbiter": {"model": "claude-opus-5-5", "effort": "medium",
                        "runner": "antigravity"},
            "arbiter_risk": {"model": "claude-opus-5-5", "effort": "medium",
                             "runner": "antigravity"},
        }
        state = {
            "profile": {"harness": "antigravity", "roles": roles},
            "orchestrator": {"harness": "antigravity", "model": "gemini-helium",
                             "effort": "high"},
            "queue": [{"id": "U-1", "risk": "normal"}],
        }

        def run_role(role, risk=None):
            state["queue"][0]["risk"] = risk or ("alto" if role.endswith("_risk") else "normal")
            (run / "state.json").write_text(json.dumps(state), encoding="utf-8")
            out = StringIO()
            with redirect_stdout(out):
                code = ag.main([
                    "run", "--run", str(run), "--role", role, "--unit", "U-1",
                    "--worktree", str(self.wt), "--prompt-file", str(self.prompt),
                    "--out-dir", str(self.tmp / f"ev-{role}"),
                ])
            return code, json.loads(out.getvalue())

        for role in ("arbiter", "arbiter_risk"):
            with self.subTest(role=role):
                code, result = run_role(role)
                self.assertEqual(code, 0, result)
                self.assertEqual(result["status"], "completed")
                evidence = json.loads(Path(result["evidence"]).read_text(encoding="utf-8"))
                self.assertEqual(evidence["role"], role)
                self.assertEqual(evidence["mode"], "plan")
                self.assertEqual(evidence["model_requested"], "claude-opus-5-5")
                self.assertEqual(evidence["effort_requested"], "medium")
        # Papel que não corresponde ao risco da unidade é recusado antes de lançar.
        for role, risk in (("arbiter", "alto"), ("arbiter_risk", "normal")):
            with self.subTest(role=role, risk=risk):
                code, _ = run_role(role, risk)
                self.assertEqual(code, 2)
        # Perfil legado sem arbiter_risk: a unidade complexa usa o papel base, como nos outros runners.
        del roles["arbiter_risk"]
        code, result = run_role("arbiter", "alto")
        self.assertEqual(code, 0, result)
        evidence = json.loads(Path(result["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(evidence["role"], "arbiter")
        self.assertEqual(evidence["model_requested"], "claude-opus-5-5")

    def test_quota_error_exits_4_with_limit_evidence(self):
        from datetime import datetime

        os.environ["FAKE_AGY_QUOTA"] = "1"
        code, out = self.run_cli("--role", "reviewer")
        self.assertEqual(code, 4, out)
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["limit"]["kind"], "quota")
        self.assertEqual(out["limit"]["provider"], "antigravity")
        self.assertIn("Individual quota reached", out["limit"]["raw"])
        reset = datetime.fromisoformat(out["limit"]["reset_at"])
        self.assertIsNotNone(reset.tzinfo)
        evidence = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(evidence["status"], "failed")
        self.assertEqual(evidence["limit"], out["limit"])

    def test_quota_text_in_agent_report_is_not_limit_on_local_failures(self):
        os.environ["FAKE_AGY_QUOTA_REPORT"] = "1"
        os.environ["FAKE_AGY_WRITE"] = "1"
        code, out = self.run_cli("--role", "reviewer")
        self.assertEqual(code, 1, out)
        self.assertEqual(out["status"], "failed")
        self.assertIsNone(out["limit"])
        self.assertTrue(any("somente leitura" in p for p in out["problems"]))

        os.environ.pop("FAKE_AGY_WRITE")
        os.environ["FAKE_AGY_DENIED"] = "1"
        code, out = self.run_cli("--role", "reviewer")
        self.assertEqual(code, 1, out)
        self.assertIsNone(out["limit"])
        self.assertTrue(any("negadas" in p for p in out["problems"]))

    def test_rejects_suffixed_model(self):
        out = StringIO()
        with redirect_stdout(out):
            code = ag.main(["probe", "--model", "gemini-4-hydrogen-xhigh"])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
