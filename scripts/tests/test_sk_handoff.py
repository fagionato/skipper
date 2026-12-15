#!/usr/bin/env python3
"""Montador dos handoffs: papéis, marcadores, condicionais, falha fechado e golden sintético."""

import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_config
import sk_handoff
import sk_queue

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
TESTS = SCRIPTS / "tests"
FIXTURES = TESTS / "fixtures"
GOLDEN = FIXTURES / "handoff_golden"
STANDARD_CONFIG = FIXTURES / "handoff-exemplo.skipper.toml"
ANDROID_CONFIG = FIXTURES / "handoff-exemplo-android.skipper.toml"
TEMPLATE = REPO / "skill" / "references" / "handoff-templates.md"


def load_fixture(path=ANDROID_CONFIG):
    return sk_config.load_config(config=path)


def run_cli(args, env=None):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / "sk_handoff.py"), *args],
        capture_output=True,
        text=True,
        env=env,
    )


class HandoffRenderTests(unittest.TestCase):
    def test_all_roles_render_and_match_synthetic_golden(self):
        config = load_fixture(ANDROID_CONFIG)
        self.assertEqual(set(sk_handoff.ROLES), {
            "implementer", "implementer_bug", "reviewer", "reviewer_round",
            "fixer", "arbiter_triage", "arbiter_criteria", "arbiter_briefing",
            "final_review", "pr_body", "run_report",
        })
        for role in sk_handoff.ROLES:
            with self.subTest(role=role):
                text = sk_handoff.render_handoff(config, role)
                self.assertNotIn("{{", text)
                self.assertNotIn("}}", text)
                golden = GOLDEN / f"{role}.txt"
                self.assertTrue(golden.is_file(), golden)
                self.assertEqual(text + "\n", golden.read_text(encoding="utf-8"))

    def test_briefing_markers_and_shared_report_heading(self):
        config = load_fixture(ANDROID_CONFIG)
        self.assertEqual(sk_handoff.REPORT_HEADING, "## Relatório final")
        implementer = sk_handoff.render_handoff(config, "implementer")
        self.assertIn("<<BRIEFING: campos 1–8>>", implementer)
        self.assertNotIn("<<CAMPO 9>>", implementer)
        self.assertIn(sk_handoff.REPORT_HEADING, implementer)
        for role in ("implementer_bug", "fixer", "run_report"):
            self.assertIn(sk_handoff.REPORT_HEADING, sk_handoff.render_handoff(config, role))
        for role in ("reviewer", "reviewer_round", "final_review"):
            text = sk_handoff.render_handoff(config, role)
            self.assertIn("<<CAMPO 9>>", text)
            self.assertNotIn("<<BRIEFING: campos 1–8>>", text)
        for role in ("arbiter_triage", "arbiter_criteria", "arbiter_briefing"):
            text = sk_handoff.render_handoff(config, role)
            self.assertNotIn("<<BRIEFING", text)
            self.assertNotIn("<<CAMPO 9>>", text)

    def test_section_0_and_reviewer_arbiter_literals_are_present(self):
        template = TEMPLATE.read_text(encoding="utf-8")
        literals = (
            "## 0. Qualidade do prompt (leia antes de montar qualquer handoff)",
            "O template fixa a moldura",
            "O subagente começa do zero: só sabe o que o prompt diz e o que ele mesmo ler.",
            "### 0.1 O briefing de cada unidade tem estes nove campos",
            "1. **Objetivo e porquê**",
            "2. **Onde mexer**",
            "3. **Reuso obrigatório**",
            "4. **Armadilha**",
            "5. **Não-objetivos**",
            "6. **Prova por critério**",
            "7. **Leitura dirigida**",
            "8. **Decisões do autor e pontos de parada**",
            "9. **Risco e foco da revisão**",
            "### 0.2 Regras de montagem",
            "- **Aponte, não despeje.**",
            "- **Cole o bloco da unidade.**",
            "- **Diga o porquê das restrições**",
            "- **Não repita a moldura**",
            "- **Do `CONTEXTO.md`**",
            "- **Teto de tamanho**",
            "- **Antes de enviar**",
            "Formato da resposta (obrigatório):",
            "## Veredito",
            "APROVAR | MUDANÇAS NECESSÁRIAS",
            "## Achados",
            "1. [blocker|major|minor|nit] <arquivo:linha> — problema — critério/§ afetado — por que importa —",
            "Severidade: blocker = quebra critério, guardrail ou dado do usuário;",
            "Blockers e majors impedem o merge.",
            "Regra: na dúvida entre aceitar e rejeitar um blocker ou major, ACEITAR. Rejeição de blocker que você",
            "Prova tautológica = o teste passaria mesmo com a implementação removida ou errada.",
            "## Relatório final",
        )
        for literal in literals:
            with self.subTest(literal=literal):
                self.assertIn(literal, template)
        self.assertNotIn("ac" + "hei", template.casefold())

    def test_android_conditional_only_with_android_candidate(self):
        standard = load_fixture(STANDARD_CONFIG)
        android_roles = (
            "implementer", "implementer_bug", "reviewer", "reviewer_round",
            "fixer", "arbiter_triage", "arbiter_criteria", "arbiter_briefing",
            "pr_body", "run_report",
        )
        for role in android_roles:
            with self.subTest(standard_role=role):
                text = sk_handoff.render_handoff(standard, role)
                self.assertNotIn("android", text.casefold())
                self.assertNotIn("§0.3", text)
        with self.assertRaises(sk_handoff.HandoffError) as caught:
            sk_handoff.render_handoff(standard, "final_review")
        self.assertIn("android_candidate", str(caught.exception))

        android = load_fixture(ANDROID_CONFIG)
        self.assertIn("Em unidade `android`, o brief da §0.3",
                      sk_handoff.render_handoff(android, "implementer"))
        self.assertIn("Em unidade `android`, o brief da §0.3",
                      sk_handoff.render_handoff(android, "reviewer"))
        self.assertIn("`android` →", sk_handoff.render_handoff(android, "fixer"))
        self.assertIn("Android: revisão final em paralelo",
                      sk_handoff.render_handoff(android, "pr_body"))
        final_review = sk_handoff.render_handoff(android, "final_review")
        self.assertIn("Revisão final da entrega Android, somente leitura.", final_review)
        self.assertIn("Candidato:", final_review)

    def test_fail_closed_reports_all_missing_keys(self):
        config = load_fixture(STANDARD_CONFIG)
        config["docs"]["canonical"] = []
        config["docs"]["spec"] = ""
        config["verify"]["build"] = ""
        config["verify"]["focused"] = ""
        config["commit"]["trailer_template"] = ""
        with self.assertRaises(sk_handoff.HandoffError) as caught:
            sk_handoff.render_handoff(config, "implementer")
        message = str(caught.exception)
        for key in (
            "docs.canonical", "docs.spec", "verify.build", "verify.focused",
            "commit.trailer_template",
        ):
            with self.subTest(key=key):
                self.assertIn(key, message)

    def test_fail_closed_reviewer_guardrails_and_fixer_verify(self):
        config = load_fixture(STANDARD_CONFIG)
        config["guardrails"]["reviewer_checks"] = []
        with self.assertRaises(sk_handoff.HandoffError) as caught:
            sk_handoff.render_handoff(config, "reviewer")
        self.assertIn("guardrails.reviewer_checks", str(caught.exception))

        config = load_fixture(STANDARD_CONFIG)
        config["verify"]["build"] = ""
        config["verify"]["focused"] = ""
        with self.assertRaises(sk_handoff.HandoffError) as caught:
            sk_handoff.render_handoff(config, "fixer")
        message = str(caught.exception)
        self.assertIn("verify.build", message)
        self.assertIn("verify.focused", message)

    def test_fail_closed_cli_exit_two_lists_all_missing_and_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.skipper.toml"
            bad.write_text('[project]\nid = "exemplo"\nname = "Projeto Exemplo"\n',
                           encoding="utf-8")
            proc = run_cli(["render", "--config", str(bad), "--role", "reviewer"])
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            for key in (
                "guardrails.reviewer_checks", "docs.canonical", "docs.agent_rules",
                "docs.spec", "docs.stories", "guardrails.source",
            ):
                self.assertIn(key, proc.stderr)
            implementer = run_cli([
                "render", "--config", str(bad), "--role", "implementer",
            ])
            self.assertEqual(implementer.returncode, 2)
            for key in (
                "verify.bootstrap", "verify.build", "verify.focused", "verify.full",
                "commit.trailer_template",
            ):
                self.assertIn(key, implementer.stderr)
            profile = run_cli([
                "render", "--config", str(STANDARD_CONFIG), "--role", "final_review",
            ])
            self.assertEqual(profile.returncode, 2)
            self.assertIn("android_candidate", profile.stderr)

    def test_unknown_placeholder_in_template_fails_closed(self):
        text = TEMPLATE.read_text(encoding="utf-8")
        text = text.replace("{{project.name}}", "{{project.desconhecido}}")
        text = text.replace("{{commit.lang}}", "{{commit.idioma}}")
        with tempfile.TemporaryDirectory() as tmp:
            template = Path(tmp) / "handoff-templates.md"
            template.write_text(text, encoding="utf-8")
            config = load_fixture(ANDROID_CONFIG)
            with self.assertRaises(sk_handoff.HandoffError) as caught:
                sk_handoff.render_handoff(
                    config, "implementer", template_path=template
                )
            message = str(caught.exception)
            self.assertIn("project.desconhecido", message)
            self.assertIn("commit.idioma", message)

    def test_repo_option_checks_every_docs_path(self):
        config = load_fixture(STANDARD_CONFIG)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            for name in (
                "AGENTS.md", "SPEC.md", "STORIES.md", "ARCHITECTURE.md",
                "DEVELOPMENT.md", "QUALITY.md",
            ):
                (repo / name).write_text("doc\n", encoding="utf-8")
            with self.assertRaises(sk_handoff.HandoffError) as caught:
                sk_handoff.render_handoff(
                    config, "reviewer", repo=repo
                )
            message = str(caught.exception)
            self.assertIn("docs.bugs (BUG_REPORTS.md)", message)
            self.assertNotIn("docs.spec (", message)

            (repo / "BUG_REPORTS.md").write_text("bugs\n", encoding="utf-8")
            rendered = sk_handoff.render_handoff(config, "reviewer", repo=repo)
            self.assertIn("Projeto Exemplo", rendered)

    def test_warning_over_cap_does_not_truncate(self):
        config = load_fixture(STANDARD_CONFIG)
        config["prompt"]["caps"]["implementer_kb"] = 1
        stream = io.StringIO()
        rendered = sk_handoff.render_handoff(
            config, "implementer", stderr=stream
        )
        warning = stream.getvalue()
        self.assertIn("aviso", warning)
        self.assertIn("implementer", warning)
        self.assertIn("prompt.caps.implementer_kb", warning)
        self.assertGreater(len(rendered.encode("utf-8")), 1024)
        self.assertIn(sk_handoff.REPORT_HEADING, rendered)

        with tempfile.TemporaryDirectory() as tmp:
            toml = Path(tmp) / "cap.skipper.toml"
            toml.write_text(
                STANDARD_CONFIG.read_text(encoding="utf-8").replace(
                    "implementer_kb = 8", "implementer_kb = 1"
                ),
                encoding="utf-8",
            )
            proc = run_cli(["render", "--config", str(toml), "--role", "implementer"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("aviso", proc.stderr)
            self.assertNotIn("aviso", proc.stdout)
            self.assertIn(sk_handoff.REPORT_HEADING, proc.stdout)
            self.assertGreater(len(proc.stdout.encode("utf-8")), 1024)

    def test_harness_reviewer_may_run_tests_capability(self):
        config = load_fixture(STANDARD_CONFIG)
        sentence = "Você pode rodar build e testes focados"
        self.assertNotIn(
            sentence, sk_handoff.render_handoff(config, "reviewer")
        )
        self.assertNotIn(
            sentence, sk_handoff.render_handoff(config, "reviewer", harness="opencode")
        )
        self.assertIn(
            sentence, sk_handoff.render_handoff(config, "reviewer", harness="claude")
        )
        config["harness"]["opencode"]["reviewer_may_run_tests"] = True
        self.assertIn(
            sentence, sk_handoff.render_handoff(config, "reviewer", harness="opencode")
        )
        config["harness"]["claude"]["reviewer_may_run_tests"] = False
        self.assertNotIn(
            sentence, sk_handoff.render_handoff(config, "reviewer", harness="claude")
        )

    def test_commit_trailer_comes_from_template_without_literal_model(self):
        config = load_fixture(STANDARD_CONFIG)
        without_model = sk_handoff.render_handoff(config, "implementer")
        self.assertIn("<trailer>", without_model)
        self.assertNotIn("DeepSeek", without_model)
        self.assertNotIn("noreply@example.com", without_model)
        with_model = sk_handoff.render_handoff(
            config, "implementer", vars={"model": "Modelo Exemplo"}
        )
        self.assertIn(
            "Co-Authored-By: Modelo Exemplo <noreply@example.com>", with_model
        )
        self.assertNotIn("<trailer>", with_model)

    def test_unit_json_envelope_fills_unit_placeholders(self):
        envelope = sk_queue.resolve_queue(
            str(FIXTURES / "queues" / "stories_md"),
            {"kind": "single", "id": "US-001"},
            ref="",
        )
        with tempfile.TemporaryDirectory() as tmp:
            unit_file = Path(tmp) / "envelope.json"
            unit_file.write_text(
                json.dumps(envelope, ensure_ascii=False), encoding="utf-8"
            )
            proc = run_cli([
                "render", "--config", str(ANDROID_CONFIG), "--role", "implementer",
                "--unit-json", str(unit_file),
            ])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("US-001", proc.stdout)
            self.assertIn("Base iOS", proc.stdout)
            self.assertNotIn("<US-NNN>", proc.stdout)
            self.assertNotIn("<US-NNN — título>", proc.stdout)

    def test_reviewer_round_uses_narrow_round_block(self):
        config = load_fixture(STANDARD_CONFIG)
        reviewer = sk_handoff.render_handoff(config, "reviewer")
        narrow = sk_handoff.render_handoff(config, "reviewer_round")
        self.assertIn("Audite:\n1. Cada critério aberto", reviewer)
        self.assertNotIn("Audite SOMENTE:", reviewer)
        self.assertIn("Audite SOMENTE: 1) cada achado aceito foi fechado", narrow)
        self.assertNotIn("1. Cada critério aberto", narrow)
        self.assertIn("Não reabra achados rejeitados nem faça nova auditoria geral.", narrow)
        self.assertIn("Audite:\nEsta é a rodada", narrow)


if __name__ == "__main__":
    unittest.main()
