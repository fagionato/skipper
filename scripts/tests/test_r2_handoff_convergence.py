#!/usr/bin/env python3
"""R2: golden tests dos templates de handoff nos modos de convergência."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sk_config
import sk_handoff

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "handoff-exemplo.skipper.toml"


def config_for(mode):
    text = FIXTURE.read_text(encoding="utf-8")
    text += (
        "\n[delivery]\n"
        f'review_mode = "{mode}"\n'
        "review_budget = 2\n"
        "review_hard_cap = 5\n"
        "review_total_cap = 8\n"
    )
    tmp = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False, encoding="utf-8")
    tmp.write(text)
    tmp.close()
    try:
        return sk_config.load_config(config=tmp.name)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


class ConvergenceHandoffGoldenTests(unittest.TestCase):
    def test_budget_continua_sem_blocos_novos(self):
        cfg = sk_config.load_config(config=FIXTURE)
        reviewer = sk_handoff.render_handoff(cfg, "reviewer")
        self.assertNotIn("chave-segura", reviewer)
        self.assertIn("`report-reviewer-<n>.md`.", reviewer)
        self.assertNotIn("Abordagem primeiro", reviewer)
        self.assertNotIn("## Achados (estruturado)", reviewer)
        fixer = sk_handoff.render_handoff(cfg, "fixer")
        self.assertNotIn("BLOQUEIO ESTRUTURAL", fixer)
        pr = sk_handoff.render_handoff(cfg, "pr_body")
        self.assertNotIn("### Convergência", pr)

    def test_reviewer_rodada_1_item_0_checklist_e_estruturado(self):
        cfg = config_for("shadow")
        text = sk_handoff.render_handoff(cfg, "reviewer", vars={"run.round": "1"})
        self.assertIn("Abordagem primeiro", text)
        for signal in (
            "estado_duplicado",
            "fallback_silencioso",
            "caso_especial_em_vez_de_invariante",
            "wrapper_sobre_contrato_quebrado",
            "vazamento_entre_subsistemas",
            "contradiz_contrato_ou_decisao",
        ):
            self.assertIn(signal, text)
        self.assertIn("why_patch_fails", text)
        self.assertIn("alternative", text)
        self.assertIn("## Achados (estruturado)", text)
        self.assertIn("report-reviewer-<chave-segura>-c<ciclo>-r<rodada>.md", text)
        self.assertNotIn("audit_mode = full", text)

    def test_reviewer_rodada_2_estreita_exige_tags_e_estruturado(self):
        cfg = config_for("convergence")
        text = sk_handoff.render_handoff(cfg, "reviewer_round", vars={"run.round": "2"})
        self.assertIn("Audite SOMENTE", text)
        self.assertIn("nao_fechado", text)
        self.assertIn("## Achados (estruturado)", text)
        self.assertNotIn("Abordagem primeiro", text)

    def test_rodada_3_e_auditoria_completa_com_ids_anteriores(self):
        cfg = config_for("shadow")
        text = sk_handoff.render_handoff(
            cfg,
            "reviewer",
            vars={
                "run.round": "3",
                "run.previous_findings": "- R2-1 [major] veredito=aceito tags=nao_fechado",
                "run.previous_sha": "abc123",
            },
        )
        self.assertIn("Abordagem primeiro", text)
        self.assertIn("audit_mode = full", text)
        self.assertIn("R2-1", text)
        narrow = sk_handoff.render_handoff(
            cfg,
            "reviewer_round",
            vars={"run.round": "3", "run.previous_findings": "- R2-1", "run.previous_sha": "abc123"},
        )
        self.assertIn("Abordagem primeiro", narrow)
        self.assertIn("audit_mode = full", narrow)
        self.assertNotIn("Audite SOMENTE", narrow)

    def test_fixer_bloqueio_estrutural_e_pr_convergencia(self):
        cfg = config_for("convergence")
        fixer = sk_handoff.render_handoff(cfg, "fixer")
        self.assertIn("BLOQUEIO ESTRUTURAL", fixer)
        pr = sk_handoff.render_handoff(
            cfg, "pr_body", vars={"run.convergence_section": "| R1 | 1/0/1 | completa |"}
        )
        self.assertIn("### Convergência", pr)
        self.assertIn("| R1 |", pr)

    def test_arbiter_structural_prompt_e_resposta_json(self):
        cfg = config_for("convergence")
        text = sk_handoff.render_handoff(
            cfg,
            "arbiter_structural",
            vars={
                "run.breaker_signals": "- B1: rodada 1 achado R1-1",
                "run.cycle_history": "- R1: audit_mode=full",
            },
        )
        self.assertIn("diff origin/main...HEAD", text)
        self.assertIn("B1: rodada 1", text)
        self.assertIn("R1: audit_mode=full", text)
        self.assertIn("LOCAL|ESTRUTURAL|AUTOR", text)
        self.assertNotIn("{{", text)


if __name__ == "__main__":
    unittest.main()
