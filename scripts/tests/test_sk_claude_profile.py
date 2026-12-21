#!/usr/bin/env python3
"""Perfil efetivo do Claude Code: agent_types skipper-* e papéis por risco."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_claude_profile

REPO = Path(__file__).resolve().parents[2]
SKIPPER_AGENTS = {"skipper-implementador", "skipper-revisor", "skipper-arbitro"}


class ClaudeProfileAgentTypeTests(unittest.TestCase):
    def test_profile_agent_types_are_the_shipped_skipper_agents(self):
        types = {
            spec["agent_type"]
            for spec in sk_claude_profile.PROFILE.values()
            if "agent_type" in spec
        }
        types.add(sk_claude_profile.NATIVE_IMPLEMENTER["agent_type"])
        self.assertEqual(types, SKIPPER_AGENTS)
        for name in sorted(types):
            with self.subTest(agent=name):
                self.assertTrue((REPO / "agents" / "claude" / f"{name}.md").is_file())
                self.assertFalse(name.startswith("ac-"))

    def test_expected_for_returns_skipper_agent_types_and_risk_roles(self):
        expected = {
            "implementer": ("opencode-go/deepseek-v4.1-flash", "max", "opencode", "skipper-implementador"),
            "implementer_risk": ("claude-opus-5-5", "xhigh", None, "skipper-implementador"),
            "implementer_fallback": ("claude-sonnet-5-5", "high", None, "skipper-implementador"),
            "reviewer": ("claude-sonnet-5-5", "high", None, "skipper-revisor"),
            "reviewer_risk": ("gpt-6.2-sol", "xhigh", "codex", "skipper-revisor"),
            "arbiter": ("claude-opus-5-5", "high", None, "skipper-arbitro"),
            "arbiter_risk": ("claude-opus-5-5", "high", None, "skipper-arbitro"),
        }
        for role, (model, effort, runner, agent_type) in expected.items():
            with self.subTest(role=role):
                spec = sk_claude_profile.expected_for(role, None)
                self.assertEqual(spec["model"], model)
                self.assertEqual(spec["effort"], effort)
                self.assertEqual(spec.get("runner"), runner)
                self.assertEqual(spec["agent_type"], agent_type)

    def test_expected_for_orchestrator_and_risk_read_state_orchestrator(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run"
            run.mkdir()
            (run / "state.json").write_text(
                json.dumps(
                    {
                        "orchestrator": {
                            "harness": "claude",
                            "session_id": "ses",
                            "model": "claude-sonnet-5-5",
                            "effort": "high",
                        },
                        "profile": {
                            "harness": "claude",
                            "roles": {
                                "orchestrator": {
                                    "model": "claude-opus-5-5",
                                    "effort": "medium",
                                },
                                "orchestrator_risk": {
                                    "model": "claude-opus-5-5",
                                    "effort": "xhigh",
                                },
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            for role in ("orchestrator", "orchestrator_risk"):
                with self.subTest(role=role):
                    spec = sk_claude_profile.expected_for(role, run)
                    self.assertEqual(
                        (spec["model"], spec["effort"]),
                        ("claude-sonnet-5-5", "high"),
                    )

    def test_expected_for_uses_arbiter_risk_override_with_base_agent_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run"
            run.mkdir()
            (run / "state.json").write_text(
                json.dumps(
                    {
                        "profile": {
                            "harness": "claude",
                            "roles": {
                                "orchestrator": {
                                    "model": "claude-opus-5-5",
                                    "effort": "medium",
                                },
                                "implementer": {
                                    "model": "claude-sonnet-5-5",
                                    "effort": "high",
                                },
                                "reviewer": {
                                    "model": "claude-sonnet-5-5",
                                    "effort": "high",
                                },
                                "arbiter": {
                                    "model": "claude-opus-5-5",
                                    "effort": "high",
                                },
                                "arbiter_risk": {
                                    "model": "claude-opus-5-5",
                                    "effort": "max",
                                },
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            spec = sk_claude_profile.expected_for("arbiter_risk", run)
            self.assertEqual(
                (spec["model"], spec["effort"], spec["agent_type"]),
                ("claude-opus-5-5", "max", "skipper-arbitro"),
            )

    def test_agent_cli_accepts_arbiter_risk_and_matches_skipper_agent(self):
        with tempfile.TemporaryDirectory() as tmp:
            projects = Path(tmp) / "projects"
            transcript = projects / "-wt" / "session" / "subagents" / "agent-ag01.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "effort": "high",
                        "message": {"model": "claude-opus-5-5"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            transcript.with_suffix(".meta.json").write_text(
                json.dumps({"agentType": "skipper-arbitro"}), encoding="utf-8"
            )
            out = io.StringIO()
            with (
                mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(Path(tmp))}),
                mock.patch.object(
                    sys,
                    "argv",
                    ["sk_claude_profile.py", "agent", "--id", "ag01", "--role", "arbiter_risk"],
                ),
                contextlib.redirect_stdout(out),
            ):
                code = sk_claude_profile.main()
            result = json.loads(out.getvalue())
            self.assertEqual(code, 0, result)
            self.assertTrue(result["match"])
            self.assertEqual(result["role"], "arbiter_risk")
            self.assertEqual(result["expected"]["agent_type"], "skipper-arbitro")


if __name__ == "__main__":
    unittest.main()
