#!/usr/bin/env python3
"""Montador dos handoffs: papéis, marcadores, condicionais, falha fechado e golden sintético."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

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
            "arbiter_structural", "final_review", "pr_body", "run_report",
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
            "Nota: §0 é lido pelo orquestrador; só os blocos de papel são renderizados pelo `sk_handoff`.",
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
            "- **Do contexto do run**",
            "- **Teto de tamanho**",
            "- **Antes de enviar**",
            "as regras do agente, a spec",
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
        section_0 = template.split("## 0. Qualidade do prompt", 1)[1].split(
            "<!-- perfil: android_candidate -->", 1
        )[0]
        self.assertNotIn("{{", section_0)
        self.assertNotIn("{{#if", section_0)
        self.assertNotIn("runbook-execucao.md", template)
        self.assertNotIn("fixtures/BI", template)
        self.assertNotIn("make android-build", template)
        self.assertNotIn("ac" + "hei", template.casefold())

    def test_section_0_3_placeholders_are_known_schema_keys(self):
        template = TEMPLATE.read_text(encoding="utf-8")
        note = template.split("## 0. Qualidade do prompt", 1)[0]
        self.assertIn(
            "A §0.3 é um modelo que o orquestrador preenche com as chaves do adaptador:",
            note,
        )
        section_03 = template.split("## 0.3", 1)[1].split("## 1. Coder", 1)[0]
        self.assertIn(
            "Modelo para o orquestrador: preencha as chaves do adaptador",
            section_03,
        )
        placeholders = set()
        for match in sk_handoff.PLACEHOLDER_TOKEN.finditer(section_03):
            token = match.group(1).strip()
            if token.startswith("#") or token in ("else", "/if"):
                continue
            base = sk_handoff._placeholder_base(token)[0]
            with self.subTest(token=token):
                self.assertIn(base, sk_handoff.KNOWN_BASE_KEYS)
            placeholders.add(base)
        expected = {
            "delivery.android.brief_max_tokens",
            "delivery.android.candidate",
            "delivery.android.each_sha",
            "docs.stories",
        }
        self.assertEqual(placeholders, expected)
        config = load_fixture(ANDROID_CONFIG)
        for dotted in expected:
            with self.subTest(schema_key=dotted):
                value = config
                for part in dotted.split("."):
                    self.assertIn(part, value)
                    value = value[part]
                self.assertIn(f"{{{{{dotted}}}}}", note)
                self.assertIn(f"{{{{{dotted}}}}}", section_03)

    def test_other_docs_dedupes_and_excludes_spec(self):
        config = load_fixture(STANDARD_CONFIG)
        config["docs"]["quality"] = config["docs"]["development"]
        config["docs"]["architecture"] = config["docs"]["spec"]
        implementer = sk_handoff.render_handoff(config, "implementer")
        self.assertIn(
            "Consulte outras seções de docs/DEV-EXEMPLO.md quando precisar; não leia\n"
            "esses documentos inteiros.",
            implementer,
        )
        self.assertNotIn(
            "Consulte outras seções de docs/DEV-EXEMPLO.md, docs/DEV-EXEMPLO.md",
            implementer,
        )
        self.assertNotIn(
            "Consulte outras seções de docs/spec/EXEMPLO-SPEC.md", implementer
        )
        reviewer = sk_handoff.render_handoff(config, "reviewer")
        self.assertIn(
            'do GUIA-AGENTE.md, § "Regras do exemplo" e § "Testes do exemplo"; '
            "docs/DEV-EXEMPLO.md só nas seções\nque o diff tocar. Audite:",
            reviewer,
        )
        self.assertNotIn(
            "docs/DEV-EXEMPLO.md e docs/DEV-EXEMPLO.md", reviewer
        )

        config["docs"]["development"] = config["docs"]["spec"]
        config["docs"]["quality"] = config["docs"]["spec"]
        config["docs"]["architecture"] = config["docs"]["spec"]
        config["guardrails"]["source"] = config["docs"]["spec"]
        implementer = sk_handoff.render_handoff(config, "implementer")
        self.assertNotIn("Consulte outras seções", implementer)
        self.assertNotIn("não leia", implementer)
        self.assertNotIn("quando precisar; de", implementer)
        reviewer = sk_handoff.render_handoff(config, "reviewer")
        self.assertNotIn("só nas seções", reviewer)
        self.assertNotIn(";  só", reviewer)
        self.assertIn(
            "do GUIA-AGENTE.md, docs/spec/EXEMPLO-SPEC.md. Audite:", reviewer
        )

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

    def test_standard_reviewer_evidence_period_stays_on_same_line(self):
        config = load_fixture(STANDARD_CONFIG)
        reviewer = sk_handoff.render_handoff(config, "reviewer")
        self.assertIn("`sk_unit.py hygiene` ok>.", reviewer)
        self.assertNotIn("ok>\n.", reviewer)

    def test_index_out_of_range_fails_closed(self):
        config = load_fixture(STANDARD_CONFIG)
        config["docs"]["canonical"] = [config["docs"]["canonical"][0]]
        with self.assertRaises(sk_handoff.HandoffError) as caught:
            sk_handoff.render_handoff(config, "reviewer")
        self.assertIn("docs.canonical[1]", str(caught.exception))

        android = load_fixture(ANDROID_CONFIG)
        android["delivery"]["android"]["each_sha"] = [
            android["delivery"]["android"]["each_sha"][0]
        ]
        with self.assertRaises(sk_handoff.HandoffError) as caught:
            sk_handoff.render_handoff(android, "reviewer")
        self.assertIn("delivery.android.each_sha[1]", str(caught.exception))

        template_text = TEMPLATE.read_text(encoding="utf-8")
        extra = (
            "{{docs.canonical[1]}} {{docs.canonical_stems[1]}} "
            "{{guardrails.reviewer_checks[1]}} {{verify.bootstrap[1]}}"
        )
        template_text = template_text.replace("<<CAMPO 9>>", extra)
        config = load_fixture(STANDARD_CONFIG)
        config["docs"]["canonical"] = [config["docs"]["canonical"][0]]
        config["guardrails"]["reviewer_checks"] = [config["guardrails"]["reviewer_checks"][0]]
        config["verify"]["bootstrap"] = [config["verify"]["bootstrap"][0]]
        with tempfile.TemporaryDirectory() as tmp:
            template = Path(tmp) / "handoff-templates.md"
            template.write_text(template_text, encoding="utf-8")
            with self.assertRaises(sk_handoff.HandoffError) as caught:
                sk_handoff.render_handoff(
                    config, "reviewer", template_path=template
                )
            message = str(caught.exception)
            for key in (
                "docs.canonical[1]", "docs.canonical_stems[1]",
                "guardrails.reviewer_checks[1]", "verify.bootstrap[1]",
            ):
                with self.subTest(key=key):
                    self.assertIn(key, message)

    def test_canonical_path_format_and_derived_docs(self):
        config = load_fixture(STANDARD_CONFIG)
        implementer = sk_handoff.render_handoff(config, "implementer")
        self.assertIn("2. docs/spec/EXEMPLO-SPEC.md: <§x.y da US>", implementer)
        self.assertIn(
            "Consulte outras seções de docs/DEV-EXEMPLO.md, "
            "docs/QUAL-EXEMPLO.md e docs/ARQ-EXEMPLO.md quando precisar;",
            implementer,
        )
        self.assertNotIn("docs/index/docs", implementer)
        reviewer = sk_handoff.render_handoff(config, "reviewer")
        self.assertIn(
            "(docs/spec/EXEMPLO-SPEC.md, docs/ARQ-EXEMPLO.md, …)?",
            reviewer,
        )
        pr_body = sk_handoff.render_handoff(config, "pr_body")
        self.assertIn(
            "<docs/spec/EXEMPLO-SPEC.md §0 #NNN (resumo) / docs/ARQ-EXEMPLO.md / ... / \"nenhum\">",
            pr_body,
        )

    def test_generic_pr_body_implementation_summary_in_both_profiles(self):
        for fixture in (STANDARD_CONFIG, ANDROID_CONFIG):
            with self.subTest(fixture=fixture.name):
                config = load_fixture(fixture)
                text = sk_handoff.render_handoff(config, "pr_body")
                self.assertIn("- <papel/modelo/esforço conforme perfil do run>", text)
                for forbidden in ("DeepSeek", "Sonnet", "implementer_risk", "implementer_fallback"):
                    self.assertNotIn(forbidden, text)

    def test_run_context_default_and_declared(self):
        config = load_fixture(STANDARD_CONFIG)
        implementer = sk_handoff.render_handoff(config, "implementer")
        self.assertIn("<trecho pertinente do docs/HISTORICO-RUN.md>", implementer)
        reviewer = sk_handoff.render_handoff(config, "reviewer")
        self.assertIn("<docs/HISTORICO-RUN.md § Achados rejeitados>", reviewer)

        config["docs"]["run_context"] = ""
        implementer = sk_handoff.render_handoff(config, "implementer")
        self.assertIn("<trecho pertinente do contexto do run>", implementer)
        self.assertNotIn("HISTORICO-RUN.md", implementer)
        self.assertNotIn("CONTEXTO.md", implementer)
        reviewer = sk_handoff.render_handoff(config, "reviewer")
        self.assertIn("<achados já rejeitados no contexto do run>", reviewer)
        self.assertNotIn("HISTORICO-RUN.md", reviewer)
        report = sk_handoff.render_handoff(config, "run_report")
        self.assertIn("### Candidatos a bug (do contexto do run)", report)

    def test_android_build_parameter_and_fail_closed(self):
        android = load_fixture(ANDROID_CONFIG)
        implementer = sk_handoff.render_handoff(android, "implementer")
        self.assertIn("`make android-compile` quando o alvo existir", implementer)
        bug = sk_handoff.render_handoff(android, "implementer_bug")
        self.assertIn("`make android-compile` quando o alvo existir", bug)
        self.assertIn("rodar a suíte iOS completa (`make check-all`)", bug)
        self.assertIn("só roda no caso do item 2", bug)
        android["delivery"]["android"]["build"] = ""
        with self.assertRaises(sk_handoff.HandoffError) as caught:
            sk_handoff.render_handoff(android, "implementer")
        self.assertIn("delivery.android.build", str(caught.exception))

        with tempfile.TemporaryDirectory() as tmp:
            missing_build = Path(tmp) / "sem-build.skipper.toml"
            missing_build.write_text(
                ANDROID_CONFIG.read_text(encoding="utf-8").replace(
                    'build = "make android-compile"\n', ""
                ),
                encoding="utf-8",
            )
            loaded = sk_config.load_config(config=missing_build)
            self.assertEqual(loaded["delivery"]["android"]["build"], "")
            with self.assertRaises(sk_handoff.HandoffError) as caught:
                sk_handoff.render_handoff(loaded, "implementer_bug")
            self.assertIn("delivery.android.build", str(caught.exception))

    def test_bug_prohibited_is_conditional_like_implementer(self):
        standard = load_fixture(STANDARD_CONFIG)
        bug = sk_handoff.render_handoff(standard, "implementer_bug")
        self.assertIn(
            "rodar a suíte completa (`make check-all`); tocar no checkout principal.",
            bug,
        )
        self.assertNotIn("suíte iOS", bug)
        android = load_fixture(ANDROID_CONFIG)
        bug_android = sk_handoff.render_handoff(android, "implementer_bug")
        self.assertIn("rodar a suíte iOS completa (`make check-all`)", bug_android)
        self.assertIn("só roda no caso do item 2", bug_android)

    def test_diagnostic_block_only_with_var(self):
        config = load_fixture(STANDARD_CONFIG)
        without = sk_handoff.render_handoff(config, "implementer_bug")
        self.assertNotIn("Mandato: diagnóstico antes de correção.", without)
        with_var = sk_handoff.render_handoff(
            config, "implementer_bug", vars={"run.diagnostic": "1"}
        )
        self.assertIn("Mandato: diagnóstico antes de correção.", with_var)

    def test_whitespace_only_required_values_fail_closed(self):
        config = load_fixture(STANDARD_CONFIG)
        config["docs"]["spec"] = "   "
        config["docs"]["quality_reuse_rule"] = "\t"
        config["guardrails"]["reviewer_checks"] = ["   "]
        with self.assertRaises(sk_handoff.HandoffError) as caught:
            sk_handoff.render_handoff(config, "reviewer")
        message = str(caught.exception)
        for key in (
            "docs.spec", "docs.quality_reuse_rule", "guardrails.reviewer_checks",
        ):
            with self.subTest(key=key):
                self.assertIn(key, message)

        config = load_fixture(STANDARD_CONFIG)
        config["verify"]["build"] = "   "
        config["commit"]["lang"] = "   "
        config["commit"]["trailer_template"] = "   "
        with self.assertRaises(sk_handoff.HandoffError) as caught:
            sk_handoff.render_handoff(config, "implementer")
        message = str(caught.exception)
        for key in ("verify.build", "commit.lang", "commit.trailer_template"):
            with self.subTest(key=key):
                self.assertIn(key, message)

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
                "GUIA-AGENTE.md", "docs/spec/EXEMPLO-SPEC.md",
                "docs/backlog/HISTORIAS.md", "docs/ARQ-EXEMPLO.md",
                "docs/DEV-EXEMPLO.md", "docs/QUAL-EXEMPLO.md",
            ):
                path = repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("doc\n", encoding="utf-8")
            with self.assertRaises(sk_handoff.HandoffError) as caught:
                sk_handoff.render_handoff(
                    config, "reviewer", repo=repo
                )
            message = str(caught.exception)
            self.assertIn("docs.bugs (docs/backlog/DEFEITOS.md)", message)
            self.assertNotIn("docs.spec (", message)

            (repo / "docs/backlog/DEFEITOS.md").write_text("bugs\n", encoding="utf-8")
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

    def test_verify_selected_optional_placeholder_comes_from_var(self):
        config = load_fixture(STANDARD_CONFIG)
        without = sk_handoff.render_handoff(config, "implementer")
        self.assertNotIn("Alvos selecionados", without)
        with_var = sk_handoff.render_handoff(
            config,
            "implementer",
            vars={"verify.selected": "AppTests/Foo AppTests/Bar"},
        )
        self.assertIn(
            "Alvos selecionados pelo `sk_tests.py select` para este diff: "
            "AppTests/Foo AppTests/Bar.",
            with_var,
        )
        bug = sk_handoff.render_handoff(
            config,
            "implementer_bug",
            vars={"verify.selected": "AppTests/Regression"},
        )
        self.assertIn("AppTests/Regression", bug)
        blank = sk_handoff.render_handoff(
            config, "implementer", vars={"verify.selected": "   "}
        )
        self.assertNotIn("Alvos selecionados", blank)
        proc = run_cli([
            "render",
            "--config",
            str(STANDARD_CONFIG),
            "--role",
            "implementer",
            "--var",
            "verify.selected=AppTests/Foo",
        ])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("AppTests/Foo", proc.stdout)

    def test_commit_trailer_comes_from_template_without_literal_model(self):
        config = load_fixture(STANDARD_CONFIG)
        without_model = sk_handoff.render_handoff(config, "implementer")
        self.assertIn("<trailer>", without_model)
        self.assertNotIn("DeepSeek", without_model)
        self.assertNotIn("noreply@exemplo.test", without_model)
        with_model = sk_handoff.render_handoff(
            config, "implementer", vars={"model": "Modelo Exemplo"}
        )
        self.assertIn(
            "Co-Authored-By: Modelo Exemplo <noreply@exemplo.test>", with_model
        )
        self.assertNotIn("<trailer>", with_model)

    def test_commit_trailer_email_follows_the_runtime(self):
        config = load_fixture(STANDARD_CONFIG)
        config["commit"]["trailer_template"] = "Co-Authored-By: {model} <{email}>"
        for runtime, domain in (
            ("claude", "anthropic.com"), ("codex", "openai.com"),
            ("opencode", "opencode.ai"), ("muse", "meta.com"),
            ("dsh", "deepseek.com"), ("antigravity", "google.com"), ("agy", "google.com"),
        ):
            with self.subTest(runtime=runtime):
                self.assertEqual(
                    sk_handoff.format_trailer(config, "M", runtime),
                    f"Co-Authored-By: M <noreply@{domain}>",
                )
        for runtime in (None, "", "outro"):
            with self.subTest(runtime=runtime):
                with self.assertRaises(sk_handoff.HandoffError):
                    sk_handoff.format_trailer(config, "M", runtime)
        # runner externo prevalece sobre o harness do orquestrador
        rendered = sk_handoff.render_handoff(
            config, "implementer", harness="claude",
            vars={"model": "M", "runner": "opencode"},
        )
        self.assertIn("Co-Authored-By: M <noreply@opencode.ai>", rendered)
        native = sk_handoff.render_handoff(
            config, "implementer", harness="claude", vars={"model": "M"}
        )
        self.assertIn("Co-Authored-By: M <noreply@anthropic.com>", native)
        self.assertIn("<trailer>", sk_handoff.render_handoff(config, "implementer"))

    def test_preamble_runner_prevails_over_harness_in_trailer(self):
        import sk_preamble

        config = load_fixture(STANDARD_CONFIG)
        config["commit"]["trailer_template"] = "Co-Authored-By: {model} <{email}>"
        text = sk_preamble.build(config, "implementer", "dsh", "M", "antigravity")
        self.assertIn("Co-Authored-By: M <noreply@google.com>", text)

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
        config["delivery"]["review_mode"] = "budget"
        reviewer = sk_handoff.render_handoff(config, "reviewer")
        narrow = sk_handoff.render_handoff(config, "reviewer_round")
        self.assertIn("Audite:\n1. Cada critério aberto", reviewer)
        self.assertNotIn("Audite SOMENTE:", reviewer)
        self.assertIn("Audite SOMENTE: 1) cada achado aceito foi fechado", narrow)
        self.assertNotIn("1. Cada critério aberto", narrow)
        self.assertIn("Não reabra achados rejeitados nem faça nova auditoria geral.", narrow)
        self.assertIn("Audite:\nEsta é a rodada", narrow)
        self.assertIn("Rodada 2/3 (escopo estreito)", TEMPLATE.read_text(encoding="utf-8"))

    def test_orcamento_de_revisao_no_handoff_depende_de_review_extra_with_author(self):
        config = load_fixture(STANDARD_CONFIG)
        reviewer = sk_handoff.render_handoff(config, "reviewer")
        # Padrão (2 + extra) reproduz exatamente o texto original: sem linha nova no cabeçalho.
        self.assertNotIn("Orçamento de revisão", reviewer)
        narrow = sk_handoff.render_handoff(config, "reviewer_round")
        self.assertIn("Esta é a rodada <n> (2 ou 3).", narrow)
        self.assertNotIn("orçamento", narrow.lower())
        pr_body = sk_handoff.render_handoff(config, "pr_body")
        self.assertIn(
            "- Rodada 3 (se houve, autorizada pelo autor, escopo estreito):",
            pr_body,
        )
        template = TEMPLATE.read_text(encoding="utf-8")
        for literal in (
            "sk_state.py review-begin",
            "sk_state.py review-bind",
            "sk_state.py review-complete",
            "review_extra_with_author",
            "delivery.review_budget",
        ):
            self.assertIn(literal, template)

        # Não padrão (3 sem extra): a linha de orçamento aparece e a Rodada 3 é do orçamento.
        config["delivery"]["review_budget"] = 3
        config["delivery"]["review_extra_with_author"] = False
        reviewer = sk_handoff.render_handoff(config, "reviewer")
        self.assertIn(
            "Orçamento de revisão: até 3 rodada(s); sem rodada extra", reviewer
        )
        self.assertNotIn("só com aprovação explícita do autor", reviewer)
        narrow = sk_handoff.render_handoff(config, "reviewer_round")
        self.assertIn("Esta é a rodada <n> (2 ou 3).", narrow)
        pr_body = sk_handoff.render_handoff(config, "pr_body")
        self.assertIn(
            "- Rodada 3 (se houve, dentro do orçamento, escopo estreito):",
            pr_body,
        )
        self.assertNotIn("autorizada pelo autor", pr_body)
        self.assertNotIn("Rodada extra não existe", pr_body)

        # Orçamento maior usa a frase genérica de rodadas.
        config["delivery"]["review_budget"] = 5
        config["delivery"]["review_extra_with_author"] = True
        narrow = sk_handoff.render_handoff(config, "reviewer_round")
        self.assertIn("Esta é a rodada <n> (2 a 6).", narrow)
        self.assertIn(
            "Orçamento de revisão: até 5 rodada(s); a rodada extra (5+1) "
            "só com aprovação explícita do autor",
            sk_handoff.render_handoff(config, "reviewer"),
        )

    def test_golden_sintetico_3_sem_extra_exercita_caso_nao_padrao(self):
        config = load_fixture(ANDROID_CONFIG)
        config["delivery"]["review_budget"] = 3
        config["delivery"]["review_extra_with_author"] = False
        golden_dir = FIXTURES / "handoff_golden_3semextra"
        for role in ("reviewer", "reviewer_round", "final_review", "pr_body"):
            with self.subTest(role=role):
                rendered = sk_handoff.render_handoff(config, role)
                self.assertEqual(
                    rendered + "\n",
                    (golden_dir / f"{role}.txt").read_text(encoding="utf-8"),
                )
        self.assertIn(
            "Orçamento de revisão: até 3 rodada(s); sem rodada extra",
            sk_handoff.render_handoff(config, "reviewer"),
        )
        self.assertIn(
            "- Rodada 3 (se houve, dentro do orçamento, escopo estreito):",
            sk_handoff.render_handoff(config, "pr_body"),
        )


if __name__ == "__main__":
    unittest.main()
