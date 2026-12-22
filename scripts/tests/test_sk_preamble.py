#!/usr/bin/env python3
"""Preâmbulo comum: papéis × harnesses, falha fechado, CLI e higiene dos agentes globais."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_config
import sk_handoff
import sk_opencode_runner
import sk_preamble

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
FIXTURE = SCRIPTS / "tests" / "fixtures" / "handoff-exemplo.skipper.toml"
HARNESSES = ("claude", "codex", "opencode", "muse")
ROLES = ("implementer", "fixer", "reviewer", "arbiter")
PROJECT_NAMES = (
    "ac" + "hei",
    "concilia" + "cartao",
    "diario" + "app",
    "template" + "app",
)


def load_fixture():
    return sk_config.load_config(config=FIXTURE)


def run_cli(args):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "sk_preamble.py"), *args],
        capture_output=True,
        text=True,
    )


class PreambleTests(unittest.TestCase):
    def test_every_role_and_harness_renders_with_correct_output_contract(self):
        config = load_fixture()
        for role in ROLES:
            for harness in HARNESSES:
                with self.subTest(role=role, harness=harness):
                    text = sk_preamble.build(config, role, harness, "Modelo Exemplo")
                    self.assertTrue(text.strip())
                    self.assertIn("Não faça perguntas", text)
                    self.assertIn("sk_handoff", text)
                    if role in ("implementer", "fixer"):
                        self.assertIn(sk_handoff.REPORT_HEADING, text)
                        self.assertIn(
                            f"comece pelo cabeçalho `{sk_handoff.REPORT_HEADING}`",
                            text,
                        )
                    else:
                        self.assertNotIn(sk_handoff.REPORT_HEADING, text)
                        self.assertNotIn("comece pelo cabeçalho", text)
                        self.assertIn(
                            "A última mensagem segue exatamente o formato de saída "
                            "pedido pelo prompt",
                            text,
                        )
                        self.assertIn("começando pelo primeiro heading dele", text)
                        self.assertIn("sem cabeçalho adicional", text)

    def test_reviewer_preamble_plus_handoff_has_no_conflicting_first_line(self):
        config = load_fixture()
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                preamble = sk_preamble.build(
                    config, "reviewer", harness, "Modelo Exemplo"
                )
                handoff = sk_handoff.render_handoff(
                    config, "reviewer", harness=harness
                )
                prompt = preamble.rstrip() + "\n\n---\n\n" + handoff
                self.assertNotIn(sk_handoff.REPORT_HEADING, preamble)
                self.assertNotIn(sk_handoff.REPORT_HEADING, prompt)
                self.assertIn("## Veredito", prompt)
                self.assertEqual(prompt.count("Formato da resposta (obrigatório):"), 1)
                self.assertIn("começando pelo primeiro heading dele", preamble)
                self.assertIn("sem cabeçalho adicional", preamble)
                self.assertNotIn("comece pelo cabeçalho", preamble)

    def test_implementer_and_fixer_carry_worktree_git_docs_verify_and_trailer(self):
        config = load_fixture()
        for role in ("implementer", "fixer"):
            with self.subTest(role=role):
                text = sk_preamble.build(config, role, "codex", "Modelo Exemplo")
                self.assertIn("só nesta worktree", text)
                for command in ("git push", "pull", "fetch", "rebase", "switch",
                                "worktree", "stash", "clean", "reset --hard", "gh",
                                "curl", "wget"):
                    self.assertIn(command, text)
                self.assertIn(config["docs"]["stories"], text)
                self.assertIn(config["docs"]["bugs"], text)
                self.assertIn(config["docs"]["spec"], text)
                self.assertIn(config["verify"]["build"], text)
                self.assertIn(config["verify"]["focused"], text)
                self.assertIn(sk_handoff.format_trailer(config, "Modelo Exemplo"), text)
                self.assertNotIn(
                    sk_handoff.format_trailer(config, "Outro Modelo"), text
                )
                self.assertIn(sk_handoff.REPORT_HEADING, text)

    def test_reviewer_tests_depend_on_harness_capability_and_arbiter_never_runs(self):
        config = load_fixture()
        allowed = "Você pode rodar build e testes focados"
        denied = "Não rode build nem testes"
        for harness in HARNESSES:
            expected = bool(config["harness"][harness]["reviewer_may_run_tests"])
            with self.subTest(harness=harness):
                reviewer = sk_preamble.build(config, "reviewer", harness, "Modelo Exemplo")
                self.assertIn(f"harness.{harness}.reviewer_may_run_tests", reviewer)
                self.assertEqual(allowed in reviewer, expected)
                self.assertEqual(denied in reviewer, not expected)
                arbiter = sk_preamble.build(config, "arbiter", harness, "Modelo Exemplo")
                self.assertNotIn(allowed, arbiter)
                self.assertIn(denied, arbiter)
        config["harness"]["codex"]["reviewer_may_run_tests"] = True
        self.assertIn(
            allowed, sk_preamble.build(config, "reviewer", "codex", "Modelo Exemplo")
        )
        self.assertNotIn(
            allowed, sk_preamble.build(config, "arbiter", "codex", "Modelo Exemplo")
        )

    def test_arbiter_risk_and_structural_use_arbiter_preamble(self):
        config = load_fixture()
        base = sk_preamble.build(config, "arbiter", "codex", "Modelo Exemplo")
        for role in ("arbiter_risk", "arbiter_triage", "arbiter_structural"):
            with self.subTest(role=role):
                text = sk_preamble.build(config, role, "codex", "Modelo Exemplo")
                self.assertIn("Você é o árbitro", text)
                self.assertEqual(text, base)

    def test_fail_closed_lists_missing_keys_for_implementer_and_fixer(self):
        config = load_fixture()
        config["docs"]["stories"] = ""
        config["docs"]["bugs"] = "   "
        config["docs"]["spec"] = ""
        config["verify"]["build"] = ""
        config["verify"]["focused"] = ""
        config["commit"]["trailer_template"] = ""
        for role in ("implementer", "fixer"):
            with self.subTest(role=role):
                with self.assertRaises(sk_handoff.HandoffError) as caught:
                    sk_preamble.build(config, role, "codex", "")
                message = str(caught.exception)
                for key in (
                    "docs.stories", "docs.bugs", "docs.spec",
                    "verify.build", "verify.focused",
                    "commit.trailer_template", "model",
                ):
                    self.assertIn(key, message)

    def test_trailer_template_without_model_placeholder_fails_closed(self):
        config = load_fixture()
        config["commit"]["trailer_template"] = "Co-Authored-By: fixo"
        with self.assertRaises(sk_handoff.HandoffError) as caught:
            sk_preamble.build(config, "implementer", "codex", "Modelo Exemplo")
        self.assertIn("commit.trailer_template", str(caught.exception))

    def test_invalid_role_and_missing_harness_fail_closed(self):
        config = load_fixture()
        with self.assertRaises(sk_handoff.HandoffError):
            sk_preamble.build(config, "outro", "codex", "Modelo Exemplo")
        with self.assertRaises(sk_handoff.HandoffError) as caught:
            sk_preamble.build(config, "reviewer", "", "Modelo Exemplo")
        self.assertIn("harness", str(caught.exception))

    def test_output_has_no_project_name_or_literal_model_from_source(self):
        config = load_fixture()
        for role in ROLES:
            for harness in HARNESSES:
                with self.subTest(role=role, harness=harness):
                    text = sk_preamble.build(config, role, harness, "Modelo Exemplo")
                    self.assertNotIn(config["project"]["name"], text)
                    for name in PROJECT_NAMES:
                        self.assertNotIn(name, text.casefold())
                    for model in ("DeepSeek", "Sonnet", "Opus", "GPT-"):
                        self.assertNotIn(model, text)

    def test_cli_show_renders_and_fails_closed_with_exit_two(self):
        proc = run_cli([
            "show", "--config", str(FIXTURE), "--role", "implementer",
            "--harness", "codex", "--model", "Modelo Exemplo",
        ])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(sk_handoff.REPORT_HEADING, proc.stdout)
        self.assertIn("Co-Authored-By: Modelo Exemplo <noreply@exemplo.test>", proc.stdout)
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.skipper.toml"
            bad.write_text('[project]\nid = "exemplo"\nname = "Projeto Exemplo"\n',
                           encoding="utf-8")
            failed = run_cli([
                "show", "--config", str(bad), "--role", "implementer",
                "--harness", "codex",
            ])
            self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
            for key in ("docs.stories", "docs.bugs", "docs.spec",
                        "verify.build", "verify.focused",
                        "commit.trailer_template"):
                self.assertIn(key, failed.stderr)


class AgentDefinitionsTests(unittest.TestCase):
    def test_shipped_opencode_agents_pass_policy_failures(self):
        config = load_fixture()
        for name, role in (
            ("skipper-implementador", "implementer"),
            ("skipper-revisor", "reviewer"),
            ("skipper-arbitro", "arbiter"),
        ):
            path = REPO / "agents" / "opencode" / f"{name}.md"
            with self.subTest(agent=name):
                self.assertTrue(path.is_file(), path)
                self.assertEqual(
                    sk_opencode_runner.agent_for(role, config), name
                )
                rules = sk_opencode_runner.parse_agent_rules(
                    path.read_text(encoding="utf-8")
                )
                self.assertEqual(
                    sk_opencode_runner.policy_failures(rules, name, config=config), []
                )

    def test_agent_prefix_revalidates_the_allowlist_in_the_runner(self):
        for good in ("skipper", "ac"):
            with self.subTest(good=good):
                config = {"harness": {"opencode": {"agent_prefix": good}}}
                self.assertEqual(sk_opencode_runner.agent_prefix(config), good)
        for bad in ("../x", "Ac", "", "outro"):
            with self.subTest(bad=bad):
                config = {"harness": {"opencode": {"agent_prefix": bad}}}
                with self.assertRaises(sk_opencode_runner.Usage) as caught:
                    sk_opencode_runner.agent_prefix(config)
                self.assertIn("agent_prefix", str(caught.exception))

    def test_claude_agent_frontmatter_has_normal_model_and_role_limits(self):
        expected = {
            "skipper-implementador": ("claude-sonnet-5-5", "high"),
            "skipper-revisor": ("claude-sonnet-5-5", "high"),
            "skipper-arbitro": ("claude-opus-5-5", "high"),
        }
        for name, (model, effort) in expected.items():
            path = REPO / "agents" / "claude" / f"{name}.md"
            with self.subTest(agent=name):
                self.assertTrue(path.is_file(), path)
                text = path.read_text(encoding="utf-8")
                front = text.split("---", 2)[1]
                self.assertIn(f"name: {name}", front)
                self.assertIn(f"model: {model}", front)
                self.assertIn(f"effort: {effort}", front)
                self.assertIn("sk_handoff", text)
                self.assertIn("complexo", text)
                self.assertIn("leitura dirigida", text.casefold())
        reviewer = (REPO / "agents" / "claude" / "skipper-revisor.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("harness.claude.reviewer_may_run_tests", reviewer)
        self.assertIn("não rode", reviewer.casefold())

    def test_agents_have_no_commands_trailer_or_private_data(self):
        files = sorted((REPO / "agents").rglob("*.md"))
        self.assertEqual(len(files), 6)
        for path in files:
            text = path.read_text(encoding="utf-8")
            lowered = text.casefold()
            with self.subTest(path=str(path.relative_to(REPO))):
                self.assertIsNone(re.search(r"\bmake\b", text, re.IGNORECASE), path)
                self.assertNotIn("TEST_ONLY", text)
                self.assertNotIn("Co-Authored-By", text)
                self.assertNotIn("mcp__", text)
                for name in PROJECT_NAMES:
                    self.assertNotIn(name, lowered, path)
                self.assertNotIn("xcode", lowered, path)
                self.assertNotIn("simulador", lowered, path)
                self.assertNotIn("deepseek", lowered, path)


if __name__ == "__main__":
    unittest.main()
