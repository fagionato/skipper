#!/usr/bin/env python3
"""R0: nome versionado do relatório do revisor e leitura do nome legado."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sk_review
import sk_state
import sk_unit
from test_sk_unit import Base


class ReportPathHelpersTests(unittest.TestCase):
    def test_chave_segura_e_injetiva(self):
        self.assertEqual(sk_review.safe_review_key("BUG-001#E1"), "BUG-001_u23_E1")
        self.assertEqual(sk_review.safe_review_key("US-001"), "US-001")
        # `_` literal é escapado: nenhuma colisão entre chaves diferentes.
        values = ["A#B", "A_u23_B", "A_u23_B#C", "A/B", "A B"]
        self.assertEqual(len({sk_review.safe_review_key(v) for v in values}), len(values))
        self.assertEqual(
            sk_review.report_filename("BUG-001#E1", 2, 1),
            "report-reviewer-BUG-001_u23_E1-c2-r1.md",
        )

    def test_resolve_le_versionado_e_cai_no_legado(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            self.assertIsNone(sk_review.resolve_report_path(run_dir, "US-001", 1, 1))
            legacy = sk_review.legacy_report_path(run_dir, 1)
            legacy.write_text("legado", encoding="utf-8")
            self.assertEqual(
                sk_review.resolve_report_path(run_dir, "US-001", 1, 1), legacy
            )
            new = sk_review.report_path(run_dir, "US-001", 1, 1)
            new.write_text("novo", encoding="utf-8")
            self.assertEqual(
                sk_review.resolve_report_path(run_dir, "US-001", 1, 1), new
            )


class ReviewReportNamingTests(Base):
    def setUp(self):
        super().setUp()
        cfg = self.can / ".skipper.toml"
        text = cfg.read_text(encoding="utf-8")
        if "review_mode" not in text:
            if "[delivery]" in text:
                text = text.replace("[delivery]\n", '[delivery]\nreview_mode = "budget"\n', 1)
            else:
                text += '\n[delivery]\nreview_mode = "budget"\n'
            cfg.write_text(text, encoding="utf-8")

    def write_review(self, text):
        source = self.root / "relatorio.md"
        source.write_text(text, encoding="utf-8")
        return source

    def test_novo_ciclo_rodada_1_nao_colide_com_ciclo_anterior(self):
        st = sk_state.load_state(self.run_dir)
        entry = {
            "unit": "US-001",
            "key": "US-001",
            "cycles": [
                {"cycle": 1, "legacy_rounds": 0, "rounds": [], "diagnoses": []},
                {"cycle": 2, "legacy_rounds": 0, "rounds": [], "diagnoses": []},
            ],
            "diagnoses": [],
        }
        st.setdefault("reviews", {})["US-001"] = entry
        sk_state.save_state(self.run_dir, st)
        source = self.write_review("## Veredito\nAPROVAR\n")
        out1 = self.ok("review-report", "US-001", "--round", "1", "--text-file", str(source))
        expected = self.run_dir / "report-reviewer-US-001-c2-r1.md"
        self.assertEqual(out1["report_path"], str(expected))
        self.assertTrue(expected.is_file())
        self.assertFalse((self.run_dir / "report-reviewer-US-001-c1-r1.md").exists())
        self.assertFalse((self.run_dir / "report-reviewer-1.md").exists())

    def test_le_nome_legado_sem_sobrescrever(self):
        text = "## Veredito\nAPROVAR\n"
        legacy = self.run_dir / "report-reviewer-1.md"
        legacy.write_text(text, encoding="utf-8")
        source = self.write_review(text)
        out = self.ok("review-report", "US-001", "--round", "1", "--text-file", str(source))
        self.assertEqual(out["report_path"], str(legacy))
        self.assertFalse((self.run_dir / "report-reviewer-US-001-c1-r1.md").exists())
        other = self.write_review("## Veredito\nMUDANÇAS NECESSÁRIAS\n")
        self.fails(
            "review-report", "review_immutable", "US-001",
            "--round", "1", "--text-file", str(other),
        )
        self.assertEqual(legacy.read_text(encoding="utf-8"), text)


if __name__ == "__main__":
    unittest.main()
