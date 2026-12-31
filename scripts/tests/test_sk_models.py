"""Linha de modelo e versão mais recente por CLI (D34). Nenhum CLI real é chamado."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sk_claude_profile  # noqa: E402
import sk_dsh_runner  # noqa: E402
import sk_models  # noqa: E402
import sk_profiles  # noqa: E402
import sk_state  # noqa: E402

CODEX = {"models": [
    {"slug": slug, "visibility": visibility,
     "supported_reasoning_levels": [{"effort": e} for e in efforts]}
    for slug, visibility, efforts in (
        ("gpt-7-sol", "hide", ["medium", "high", "xhigh"]),
        ("gpt-6.10-sol", "list", ["medium", "high"]),
        ("gpt-6.3-sol", "list", ["medium", "high", "xhigh"]),
        ("gpt-6.2-sol", "list", ["medium", "high", "xhigh"]),
        ("gpt-9-astra", "list", ["medium", "high", "xhigh"]),
        ("gpt-6-luna", "list", ["high"]),
    )
]}
OPENCODE = "\n".join((
    "opencode-go/deepseek-v4.1-flash", "opencode-go/deepseek-v5-flash-fast",
    "opencode-go/glm-5.4", "opencode-go/glm-5.3-flash", "outro/glm-9",
))
AGY = "\n".join((
    "gemini-helium-high\tHelium", "gemini-helium-xhigh\tHelium",
    "gemini-5-helium-high\tHelium 5", "claude-opus-5-5-medium\tOpus",
))


def fake_execute(argv, timeout=None):
    if argv[0] == "claude":
        alias = argv[argv.index("--model") + 1]
        return json.dumps({"modelUsage": {"claude-haiku-5-5": {}, f"claude-{alias}-5-6[1m]": {}}})
    return {
        "codex": json.dumps(CODEX), "opencode": OPENCODE, "agy": AGY,
        "muse": "muse-wonder-9.0\nmuse-ember-1.2\nmuse-ember-1.1\n",
    }[argv[0]]


class LineTests(unittest.TestCase):
    def test_line_ignores_only_version_and_date(self):
        same = (
            ("claude-opus-5-5", "claude-opus-6"), ("gpt-6-luna", "gpt-6.1-luna"),
            ("deepseek-v4.1-flash", "deepseek-v5-flash"), ("gemini-helium", "gemini-5-helium"),
            ("claude-haiku-4-5", "claude-haiku-4-5-20251001"),
        )
        for old, new in same:
            with self.subTest(new=new):
                self.assertTrue(sk_models.same_line_or_newer(new, old))
        for old, new in (
            ("glm-5.3", "glm-5.4-flash"), ("gpt-6.2-sol", "gpt-6.3-astra"),
            ("opencode-go/glm-5.3", "opencode/glm-5.4"), ("claude-opus-5-5", "claude-opus-5-4"),
            ("deepseek-v4.1-flash", "deepseek-v5-flash-free"),
        ):
            with self.subTest(new=new):
                self.assertFalse(sk_models.same_line_or_newer(new, old))

    def test_versions_compare_as_numbers(self):
        self.assertTrue(sk_models.same_line_or_newer("gpt-6.10-sol", "gpt-6.9-sol"))
        self.assertTrue(sk_models.same_line_or_newer("gpt-6-sol", "gpt-6.0-sol"))

    def test_every_table_model_stays_in_its_own_line(self):
        rank = sk_profiles.load_table()["rank"]
        for model in rank:
            self.assertTrue(sk_models.parse(model)[0][1:], model)


@mock.patch.dict(os.environ, {"SKIPPER_MODEL_UPDATES": "on"})
class UpgradeTests(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(sk_models, "_execute", side_effect=fake_execute)
        self.execute = patcher.start()
        self.addCleanup(patcher.stop)

    def test_claude_profile_moves_every_role_to_the_newest_version(self):
        profile = sk_profiles.resolve("claude", upgrade=True)
        roles = profile["roles"]
        self.assertEqual(roles["implementer_risk"]["model"], "claude-opus-5-6")
        self.assertEqual(roles["reviewer"]["model"], "claude-sonnet-5-6")
        # 6.10 não oferece xhigh e 7 está oculto: fica a maior versão que aceita o esforço.
        self.assertEqual(roles["reviewer_risk"]["model"], "gpt-6.3-sol")
        self.assertEqual(roles["implementer"]["model"], "opencode-go/deepseek-v4.1-flash")
        self.assertIn({"role": "arbiter", "from": "claude-opus-5-5", "to": "claude-opus-5-6",
                       "status": "updated"}, profile["model_updates"])
        # Um catálogo por CLI e um por linha Claude: opus, sonnet, codex e opencode (3 leituras).
        self.assertEqual(self.execute.call_count, 3 + sk_models.OPENCODE_READS)

    def test_opencode_ignores_models_listed_before_the_account_filter(self):
        outputs = iter((OPENCODE + "\nopencode-go/glm-6", OPENCODE, OPENCODE))
        self.execute.side_effect = lambda argv, timeout=None: next(outputs)
        found = sk_models.catalog("dsh", "opencode-go/glm-5.3")
        self.assertIn("opencode-go/glm-5.4", found)
        self.assertNotIn("opencode-go/glm-6", found)
        for call in self.execute.call_args_list:
            self.assertIn("--standalone", call.args[0])

    def test_every_harness_resolves_to_a_valid_profile(self):
        for harness in sk_profiles.HARNESSES:
            with self.subTest(harness=harness):
                sk_state.validate_profile(sk_profiles.resolve(harness, upgrade=True))
        muse = sk_profiles.resolve("muse", upgrade=True)["roles"]
        self.assertEqual(muse["orchestrator"]["model"], "muse-ember-1.2")
        dsh = sk_profiles.resolve("dsh", upgrade=True)["roles"]
        self.assertEqual(dsh["reviewer"]["model"], "gemini-5-helium")
        self.assertEqual(dsh["implementer_risk"]["model"], "gemini-helium")  # xhigh só no atual

    def test_removed_model_moves_up_and_missing_line_is_reported(self):
        config = {"agents": {"opencode": {
            "normal": {"implementer_fallback": {
                "model": "opencode/glm-5.3-flash", "effort": "max", "runner": ""}},
            "complexo": {"implementer": {
                "model": "opencode-go/glm-5.3", "effort": "high", "runner": ""}},
        }}}
        profile = sk_profiles.resolve("opencode", config, upgrade=True)
        self.assertEqual(profile["roles"]["implementer_risk"]["model"], "opencode-go/glm-5.4")
        self.assertIn({"role": "implementer_fallback", "from": "opencode/glm-5.3-flash",
                       "to": "opencode/glm-5.3-flash", "status": "unavailable"},
                      profile["model_updates"])

    def test_run_override_is_literal_and_adapter_is_a_minimum(self):
        config = {"agents": {"claude": {"normal": {"reviewer": {
            "model": "muse-ember-1.1", "effort": "max", "runner": "muse"}}}}}
        profile = sk_profiles.resolve(
            "claude", config, ["role=arbiter,model=claude-opus-5-5,effort=high"],
            reason="pedido", upgrade=True,
        )
        self.assertEqual(profile["roles"]["arbiter"]["model"], "claude-opus-5-5")
        self.assertEqual(profile["roles"]["reviewer"]["model"], "muse-ember-1.2")

    def test_catalog_failure_is_an_error_with_the_way_out(self):
        self.execute.side_effect = sk_models.ModelsError("claude não encontrado no PATH")
        with self.assertRaises(sk_profiles.ProfileError) as caught:
            sk_profiles.resolve("claude", upgrade=True)
        self.assertIn("claude não encontrado", str(caught.exception))
        self.assertIn("--pinned", str(caught.exception))
        self.execute.side_effect = lambda argv, timeout=None: "não é json"
        with self.assertRaises(sk_profiles.ProfileError):
            sk_profiles.resolve("claude", upgrade=True)

    def test_hung_cli_is_retried_and_then_reported(self):
        self.execute.side_effect = None
        mock.patch.stopall()
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "tentou"
            cli = Path(tmp) / "muse"
            cli.write_text(
                f'#!/bin/sh\n[ -e "{marker}" ] && echo muse-ember-1.3 && exit 0\n'
                f'touch "{marker}"\nexec sleep 30\n', encoding="utf-8")
            cli.chmod(0o755)
            with mock.patch.dict(os.environ, {"SKIPPER_MUSE": str(cli)}):
                self.assertIn("muse-ember-1.3", sk_models._execute(["muse"], timeout=2))
                cli.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
                with self.assertRaises(sk_models.ModelsError):
                    sk_models._execute(["muse"], timeout=0.2)

    def test_without_upgrade_no_cli_is_called(self):
        sk_profiles.resolve("claude")
        sk_profiles.check_orchestrator("claude", "claude-opus-5-6", "medium")
        self.execute.assert_not_called()


class OrchestratorTests(unittest.TestCase):
    def test_new_version_of_the_recommended_line_is_ok_and_keeps_its_strength(self):
        result = sk_profiles.check_orchestrator("claude", "claude-opus-5-6", "medium")
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["arbiter_writes_briefings"])  # medium < high do árbitro
        high = sk_profiles.check_orchestrator("claude", "claude-opus-6", "high")
        self.assertFalse(high["arbiter_writes_briefings"])

    def test_older_version_still_warns_as_weaker(self):
        result = sk_profiles.check_orchestrator("claude", "claude-opus-5-1", "max")
        self.assertEqual(result["status"], "warn")
        self.assertTrue(result["arbiter_writes_briefings"])


class VerificationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_confirmed_profile_requires_the_exact_version(self):
        transcript = self.dir / "t.jsonl"
        transcript.write_text(json.dumps({
            "type": "assistant", "effort": "high", "message": {"model": "claude-opus-5-6"},
        }), encoding="utf-8")
        extra = {"agent_type": "skipper-arbitro"}
        self.assertTrue(sk_claude_profile.report("arbiter", transcript, extra)["match"])
        for model, match in (("claude-opus-5-6", True), ("claude-opus-5-5", False)):
            (self.dir / "state.json").write_text(json.dumps({"profile": {
                "harness": "claude", "roles": {"arbiter": {"model": model, "effort": "high"}},
            }}), encoding="utf-8")
            with self.subTest(model=model):
                self.assertIs(
                    sk_claude_profile.report("arbiter", transcript, extra, self.dir)["match"], match)

    def test_dsh_patch_stuck_on_another_version_is_refused(self):
        patch = self.dir / "p.yml"
        patch.write_text("model: opencode-go/deepseek-v4.1-flash\n", encoding="utf-8")
        sk_dsh_runner.check_patch_model(str(patch), "opencode-go/deepseek-v4.1-flash")
        with self.assertRaises(sk_dsh_runner.Usage):
            sk_dsh_runner.check_patch_model(str(patch), "opencode-go/deepseek-v5-flash")


if __name__ == "__main__":
    unittest.main()
