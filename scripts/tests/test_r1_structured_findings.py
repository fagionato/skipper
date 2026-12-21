#!/usr/bin/env python3
"""R1: bloco de achados estruturados, validação, triagem protegida e sinais B1/B3."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sk_review
import sk_state
import sk_unit
from test_sk_unit import Base


def finding(
    fid,
    severity="major",
    file="src.txt",
    line=1,
    tags=None,
    parent=None,
    out_of_scope=False,
    **extra
):
    item = {
        "id": fid,
        "severity": severity,
        "file": file,
        "line": line,
        "tags": list(tags or []),
        "parent": parent,
        "out_of_scope": out_of_scope,
    }
    item.update(extra)
    return item


def report_text(verdict, findings, fenced=True):
    block = json.dumps(findings, ensure_ascii=False, indent=2)
    if fenced:
        block = "```json\n" + block + "\n```"
    return (
        f"## Veredito\n{verdict}\n\n## Achados\nlista\n\n"
        f"## Achados (estruturado)\n{block}\n"
    )


class StructuredBase(Base):
    mode = "shadow"

    def setUp(self):
        super().setUp()
        self.configure_mode(self.mode)

    def configure_mode(self, mode, budget=5):
        text = (
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            "[delivery]\n"
            f'review_mode = "{mode}"\n'
            f"review_budget = {budget}\n"
            "review_extra_with_author = false\n"
            "review_hard_cap = 5\n"
            "review_total_cap = 8\n"
        )
        self.write_config(text)

    def begin_round(self, round_no, reviewer="rev-1"):
        code = self.sk_state_cmd(
            "review-begin", "--run", str(self.run_dir), "--unit", "US-001"
        )
        self.assertEqual(code, 0)
        code = self.sk_state_cmd(
            "review-bind", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", str(round_no), "--reviewer-id", reviewer,
        )
        self.assertEqual(code, 0)

    def report(self, round_no, text):
        source = self.root / f"report-{round_no}.md"
        source.write_text(text, encoding="utf-8")
        return self.call(
            "review-report", "US-001", "--round", str(round_no),
            "--text-file", str(source),
        )

    def triage(self, round_no, entries):
        path = self.root / f"triage-{round_no}.json"
        path.write_text(json.dumps(entries), encoding="utf-8")
        return self.sk_state_cmd(
            "review-triage", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", str(round_no), "--findings-file", str(path),
        )

    def state(self):
        return sk_state.load_state(self.run_dir)

    def state_fails(self, *args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                self.sk_state_cmd(*args)
        self.assertNotEqual(caught.exception.code, 0)
        return caught.exception.code

    def round_record(self, round_no):
        return next(
            item for item in self.state()["reviews"]["US-001"]["cycles"][-1]["rounds"]
            if item["round"] == round_no
        )


class ReviewReportValidationTests(StructuredBase):
    def test_r1_valido_grava_metadata_e_triagem_protegida(self):
        self.begin_round(1)
        text = report_text(
            "MUDANÇAS NECESSÁRIAS",
            [
                finding("R1-1", "major", tags=["estrutural"],
                        structural_signal="estado_duplicado",
                        why_patch_fails="remendo local",
                        alternative="unificar estado"),
                finding("R1-2", "minor", file="outro.txt", line=7),
            ],
        )
        code, out = self.report(1, text)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["findings_structured"][0]["id"], "R1-1")
        self.assertTrue(out["short_circuit"] is False)  # mistura com achado de linha
        self.assertEqual(out["audit_mode"], "full")
        record = self.round_record(1)
        self.assertEqual(record["audit_mode"], "full")
        self.assertEqual(len(record["findings_structured"]), 2)
        self.assertIn("head_sha", record)
        # Triagem: todos os ids, desconhecidos e faltando recusados.
        missing_path = self.root / "triage-missing.json"
        missing_path.write_text(json.dumps([
            {"id": "R1-1", "verdict": "aceito", "motivo": "ok"}
        ]), encoding="utf-8")
        self.state_fails(
            "review-triage", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--findings-file", str(missing_path),
        )
        unknown_path = self.root / "triage-unknown.json"
        unknown_path.write_text(json.dumps([
            {"id": "R1-1", "verdict": "aceito", "motivo": "ok"},
            {"id": "R1-2", "verdict": "rejeitado", "motivo": "nit"},
            {"id": "R1-9", "verdict": "aceito", "motivo": "x"},
        ]), encoding="utf-8")
        self.state_fails(
            "review-triage", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--findings-file", str(unknown_path),
        )
        empty_motive = self.root / "triage-motive.json"
        empty_motive.write_text(json.dumps([
            {"id": "R1-1", "verdict": "aceito", "motivo": " "},
            {"id": "R1-2", "verdict": "rejeitado", "motivo": "nit"},
        ]), encoding="utf-8")
        self.state_fails(
            "review-triage", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--findings-file", str(empty_motive),
        )
        entries = [
            {"id": "R1-1", "verdict": "aceito", "motivo": "real",
             "severity": "blocker", "arbiter": {"verdict": "confirmou"},
             "tags": ["estrutural"]},
            {"id": "R1-2", "verdict": "rejeitado", "motivo": "preferência",
             "severity": "nit"},
        ]
        path = self.root / "triage-1.json"
        path.write_text(json.dumps(entries), encoding="utf-8")
        out_path = self.root / "triage-out.json"
        code = self.sk_state_cmd(
            "review-triage", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--findings-file", str(path),
        )
        self.assertEqual(code, 0)
        record = self.round_record(1)
        triaged = {item["id"]: item for item in record["triage"]["findings"]}
        self.assertEqual(triaged["R1-1"]["reported_severity"], "major")
        self.assertEqual(triaged["R1-1"]["severity"], "blocker")
        self.assertEqual(triaged["R1-1"]["tags"], ["estrutural"])
        self.assertEqual(triaged["R1-1"]["arbiter"], {"verdict": "confirmou"})
        projected = {item["id"]: item for item in self.state()["queue"][0]["findings"]}
        self.assertEqual(projected["R1-1"]["verdict"], "aceito")
        self.assertEqual(projected["R1-2"]["severity"], "nit")
        # push/set diretos em queue.*.findings são recusados no modo shadow.
        before = (self.run_dir / "state.json").read_bytes()
        self.state_fails(
            "push", "--run", str(self.run_dir), "queue.0.findings",
            '{"severity":"minor","ref":"x:1","verdict":"aceito","motivo":"x"}',
        )
        self.assertEqual((self.run_dir / "state.json").read_bytes(), before)

    def test_erros_de_validacao_recusam_sem_gravar_relatorio(self):
        self.begin_round(1)
        bad_cases = [
            ("json quebrado", "## Veredito\nMUDANÇAS NECESSÁRIAS\n\n## Achados (estruturado)\n```json\n[\n```\n"),
            ("sem secao", "## Veredito\nMUDANÇAS NECESSÁRIAS\n"),
            (
                "id duplicado",
                report_text("MUDANÇAS NECESSÁRIAS", [
                    finding("R1-1"), finding("R1-1", file="b.txt")
                ]),
            ),
            (
                "parent inexistente",
                report_text("MUDANÇAS NECESSÁRIAS", [
                    finding("R1-1"), finding("R1-2", tags=["nao_fechado"], parent="R0-1")
                ]),
            ),
            (
                "tag nao_fechado na rodada 1",
                report_text("MUDANÇAS NECESSÁRIAS", [finding("R1-1", tags=["nao_fechado"])]),
            ),
            (
                "APROVAR com major",
                report_text("APROVAR", [finding("R1-1", "major")]),
            ),
            (
                "estrutural sem evidencia",
                report_text("MUDANÇAS NECESSÁRIAS", [
                    finding("R1-1", "blocker", tags=["estrutural"])
                ]),
            ),
        ]
        for index, (name, text) in enumerate(bad_cases):
            with self.subTest(case=name):
                code, out = self.report(1, text)
                self.assertEqual(code, 1, out)
                self.assertEqual(out["failed"]["check"], "review_findings", out)
                self.assertFalse(
                    (self.run_dir / "report-reviewer-US-001-c1-r1.md").exists()
                )
        rejections = self.state()["reviews"]["US-001"]["cycles"][0]["structural_rejections"]
        self.assertEqual(len(rejections), 1)
        self.assertEqual(rejections[0]["finding_id"], "R1-1")

    def test_short_circuit_exige_blocker_ou_major(self):
        self.begin_round(1)
        text = report_text("MUDANÇAS NECESSÁRIAS", [
            finding("R1-1", "minor", tags=["estrutural"],
                    structural_signal="estado_duplicado",
                    why_patch_fails="x", alternative="y")
        ])
        code, out = self.report(1, text)
        self.assertEqual(code, 0, out)
        self.assertFalse(out["short_circuit"])
        self.assertNotIn("B1", out["signals"])
        self.assertFalse(self.round_record(1)["short_circuit"])

    def test_review_report_sem_reserva_falha_nos_modos_novos(self):
        text = report_text("MUDANÇAS NECESSÁRIAS", [finding("R1-1", "major")])
        code, out = self.report(1, text)
        self.assertEqual(code, 1, out)
        self.assertEqual(out["failed"]["check"], "review_reservation")
        self.assertFalse((self.run_dir / "report-reviewer-US-001-c1-r1.md").exists())

    def test_falha_de_escrita_nao_muta_estado_nem_abre_disjuntor(self):
        self.begin_round(1)
        text = report_text("MUDANÇAS NECESSÁRIAS", [
            finding("R1-1", "blocker", tags=["estrutural"],
                    structural_signal="estado_duplicado",
                    why_patch_fails="x", alternative="y")
        ])
        source = self.root / "report-write.md"
        source.write_text(text, encoding="utf-8")
        with mock.patch.object(sk_unit.os, "replace", side_effect=OSError("disco cheio")):
            code, out = self.call(
                "review-report", "US-001", "--round", "1",
                "--text-file", str(source),
            )
        self.assertEqual(code, 2, out)
        record = self.round_record(1)
        self.assertNotIn("findings_structured", record)
        cycle = self.state()["reviews"]["US-001"]["cycles"][0]
        self.assertEqual(cycle["breakers"], [])
        self.assertEqual(cycle.get("shadow_breakers", []), [])

    def test_triagem_idempotente_e_imutavel_apos_rodada_posterior(self):
        self.begin_round(1)
        code, out = self.report(1, report_text("MUDANÇAS NECESSÁRIAS", [
            finding("R1-1", "major")
        ]))
        self.assertEqual(code, 0, out)
        entries = [{"id": "R1-1", "verdict": "aceito", "motivo": "real"}]
        path = self.root / "triage-idem.json"
        path.write_text(json.dumps(entries), encoding="utf-8")
        for _ in range(2):
            self.assertEqual(self.sk_state_cmd(
                "review-triage", "--run", str(self.run_dir), "--unit", "US-001",
                "--round", "1", "--findings-file", str(path),
            ), 0)
        findings = [f for f in self.state()["queue"][0]["findings"] if f.get("round") == 1]
        self.assertEqual(len(findings), 1)
        # Completa a rodada 1 e reserva a rodada 2: mudar a triagem da R1 é recusado.
        self.assertEqual(self.sk_state_cmd(
            "review-complete", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--report", out["report_path"], "--result", "changes",
        ), 0)
        self.begin_round(2, "rev-2")
        changed = self.root / "triage-changed.json"
        changed.write_text(json.dumps([
            {"id": "R1-1", "verdict": "rejeitado", "motivo": "mudou"}
        ]), encoding="utf-8")
        self.state_fails(
            "review-triage", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--findings-file", str(changed),
        )
        triage = self.round_record(1)["triage"]
        self.assertEqual(triage["findings"][0]["verdict"], "aceito")

    def test_push_com_config_invalida_falha_fechado(self):
        self.write_config("isto nao e toml valido\n")
        before = (self.run_dir / "state.json").read_bytes()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            with mock.patch.object(sys, "argv", [
                "sk_state.py", "push", "--run", str(self.run_dir),
                "queue.0.findings",
                '{"severity":"minor","ref":"x:1","verdict":"aceito","motivo":"x"}',
            ]):
                with self.assertRaises(SystemExit) as caught:
                    sk_state.main()
        self.assertNotEqual(caught.exception.code, 0)
        self.assertIn("fail closed", stderr.getvalue())
        self.assertEqual((self.run_dir / "state.json").read_bytes(), before)

    def test_parent_rejeitado_é_recusado(self):
        self.begin_round(1)
        code, _ = self.report(1, report_text("MUDANÇAS NECESSÁRIAS", [finding("R1-1")]))
        self.assertEqual(code, 0)
        path = self.root / "triage-rej.json"
        path.write_text(json.dumps([
            {"id": "R1-1", "verdict": "rejeitado", "motivo": "falso"}
        ]), encoding="utf-8")
        self.assertEqual(self.sk_state_cmd(
            "review-triage", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--findings-file", str(path),
        ), 0)
        self.assertEqual(self.sk_state_cmd(
            "review-complete", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--report",
            str(self.run_dir / "report-reviewer-US-001-c1-r1.md"),
            "--result", "changes",
        ), 0)
        self.begin_round(2, "rev-2")
        code, out = self.report(2, report_text("MUDANÇAS NECESSÁRIAS", [
            finding("R2-1", tags=["nao_fechado"], parent="R1-1")
        ]))
        self.assertEqual(code, 1, out)
        self.assertIn("não foi aceito", out["failed"]["detail"])


class ValidationUnitTests(unittest.TestCase):
    def test_rodada_2_exige_tag_e_parent_coerente(self):
        prev = [{"id": "R1-1", "severity": "major", "file": "a", "line": 1,
                 "tags": [], "parent": None, "out_of_scope": False}]
        accepted = {"R1-1"}
        base = "## Veredito\nMUDANÇAS NECESSÁRIAS\n\n## Achados (estruturado)\n"
        missing_tag = json.dumps([finding("R2-1")])
        with self.assertRaises(sk_review.ReviewError):
            sk_review.validate_findings_block(
                base + "```json\n" + missing_tag + "\n```\n", 2,
                verdict="MUDANÇAS NECESSÁRIAS", previous_findings=prev,
                accepted_ids=accepted,
            )
        both_tags = json.dumps([finding("R2-1", tags=["novo", "nao_fechado"], parent="R1-1")])
        with self.assertRaises(sk_review.ReviewError):
            sk_review.validate_findings_block(
                base + "```json\n" + both_tags + "\n```\n", 2,
                verdict="MUDANÇAS NECESSÁRIAS", previous_findings=prev,
                accepted_ids=accepted,
            )
        ok = json.dumps([finding("R2-1", tags=["nao_fechado"], parent="R1-1")])
        result = sk_review.validate_findings_block(
            base + "```json\n" + ok + "\n```\n", 2,
            verdict="MUDANÇAS NECESSÁRIAS", previous_findings=prev,
            accepted_ids=accepted,
        )
        self.assertEqual(result[0]["id"], "R2-1")


class BreakerSignalTests(StructuredBase):
    def test_shadow_registra_aviso_sem_disjuntor(self):
        self.begin_round(1)
        code, out = self.report(1, report_text("MUDANÇAS NECESSÁRIAS", [
            finding("R1-1", "blocker", tags=["estrutural"],
                    structural_signal="fallback_silencioso",
                    why_patch_fails="infla o fallback", alternative="falhar explícito")
        ]))
        self.assertEqual(code, 0, out)
        self.assertTrue(out["short_circuit"])
        self.assertIn("B1", out["signals"])
        cycle = self.state()["reviews"]["US-001"]["cycles"][0]
        self.assertEqual(cycle["breakers"], [])
        self.assertEqual(len(cycle["shadow_breakers"]), 1)
        self.assertTrue(cycle["shadow_breakers"][0]["shadow"])
        self.assertTrue(cycle["convergence_warnings"])

    def test_convergence_abre_disjuntor_b3_por_recorrencia(self):
        self.configure_mode("convergence")
        self.begin_round(1)
        code, _ = self.report(1, report_text("MUDANÇAS NECESSÁRIAS", [
            finding("R1-1", "major")
        ]))
        self.assertEqual(code, 0)
        triage1 = self.root / "t1.json"
        triage1.write_text(json.dumps([
            {"id": "R1-1", "verdict": "aceito", "motivo": "real"}
        ]), encoding="utf-8")
        self.assertEqual(self.sk_state_cmd(
            "review-triage", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--findings-file", str(triage1),
        ), 0)
        self.sk_state_cmd(
            "review-complete", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--report", str(self.run_dir / "report-reviewer-US-001-c1-r1.md"),
            "--result", "changes",
        )
        self.begin_round(2, "rev-2")
        code, _ = self.report(2, report_text("MUDANÇAS NECESSÁRIAS", [
            finding("R2-1", tags=["nao_fechado"], parent="R1-1")
        ]))
        self.assertEqual(code, 0)
        triage2 = self.root / "t2.json"
        triage2.write_text(json.dumps([
            {"id": "R2-1", "verdict": "aceito", "motivo": "real"}
        ]), encoding="utf-8")
        self.assertEqual(self.sk_state_cmd(
            "review-triage", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "2", "--findings-file", str(triage2),
        ), 0)
        self.sk_state_cmd(
            "review-complete", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "2", "--report", str(self.run_dir / "report-reviewer-US-001-c1-r2.md"),
            "--result", "changes",
        )
        self.begin_round(3, "rev-3")
        code, out = self.report(3, report_text("MUDANÇAS NECESSÁRIAS", [
            finding("R3-1", tags=["nao_fechado"], parent="R2-1")
        ]))
        self.assertEqual(code, 0, out)
        self.assertIn("B3", out["signals"])
        breakers = self.state()["reviews"]["US-001"]["cycles"][0]["breakers"]
        self.assertEqual(len(breakers), 1)
        self.assertIn("B3", breakers[0]["signals"])
        self.assertIsNone(breakers[0]["closed_at"])


if __name__ == "__main__":
    unittest.main()
