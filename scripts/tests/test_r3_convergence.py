#!/usr/bin/env python3
"""R3: convergência, ticket protegido, disjuntores persistidos, B2, shadow e métricas."""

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
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sk_config
import sk_metrics
import sk_review
import sk_state

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.test",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.test",
}


def finding(fid, severity="major", file="a.kt", line=1, tags=None, parent=None, out=False, **extra):
    item = {
        "id": fid,
        "severity": severity,
        "file": file,
        "line": line,
        "tags": list(tags or []),
        "parent": parent,
        "out_of_scope": bool(out),
    }
    item.update(extra)
    return item


def round_record(round_no, head, findings, audit="full", short=False, status="completed"):
    return {
        "round": round_no,
        "cycle": 1,
        "status": status,
        "head_sha": head,
        "audit_mode": audit,
        "short_circuit": short,
        "findings_structured": findings,
    }


class GitFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write("base.txt", "base\n")
        self.commit("base")
        self.base = self.head()

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, **GIT_ENV},
        ).stdout.strip()

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.head()

    def head(self):
        return self.git("rev-parse", "HEAD")

    def config(self, mode="convergence"):
        config = sk_config.default_sections()
        config["delivery"]["review_mode"] = mode
        config["delivery"]["review_budget"] = 2
        config["delivery"]["review_hard_cap"] = 5
        config["delivery"]["review_total_cap"] = 8
        return config

    def state(self, rounds, breakers=None, extra_cycle=None):
        cycle = {
            "cycle": 1,
            "opened_at": "2026-01-01T00:00:00-03:00",
            "legacy_rounds": 0,
            "rounds": rounds,
            "diagnosis": None,
            "fingerprint": None,
            "breakers": breakers or [],
            "convergence_tickets": [],
            "convergence_warnings": [],
        }
        if extra_cycle:
            cycle.update(extra_cycle)
        return {
            "status": "running",
            "queue": [{"id": "US-001", "worktree": str(self.repo)}],
            "reviews": {
                "US-001": {"unit": "US-001", "key": "US-001", "cycles": [cycle], "diagnoses": []}
            },
        }

    def converge(self, state, mode="convergence", now="2026-01-01T00:00:01-03:00"):
        return sk_review.converge(state, "US-001", self.config(mode), now)


class ConvergeGoldenTests(GitFixture):
    def test_convergente_grava_ticket_no_head(self):
        c1 = self.head()
        self.write("a.kt", "v1\n")
        c2 = self.commit("r1 fix")
        # R2 estreita: um blocker, um major, 2 novos; R1 completa: 1 blocker, 2 majors, 2 novos.
        rounds = [
            round_record(1, c1, [
                finding("R1-1", "blocker", tags=["novo"]),
                finding("R1-2", "major", tags=["novo"]),
                finding("R1-3", "major"),
            ], audit="full"),
            round_record(2, c2, [
                finding("R2-1", "blocker", tags=["nao_fechado"], parent="R1-1"),
                finding("R2-2", "major", tags=["novo"]),
            ], audit="narrow"),
        ]
        state = self.state(rounds)
        out = self.converge(state)
        self.assertTrue(out["converge"], out)
        self.assertEqual(out["head_sha"], self.head())
        cycle = state["reviews"]["US-001"]["cycles"][0]
        tickets = cycle["convergence_tickets"]
        self.assertEqual(len(tickets), 1)
        self.assertTrue(tickets[0]["converge"])
        self.assertEqual(tickets[0]["head_sha"], self.head())
        self.assertEqual(tickets[0]["next_round"], 3)

    def test_estagnado_e_um_blocker_por_dois_majors_nao_convergem(self):
        c1 = self.head()
        self.write("a.kt", "v1\n")
        c2 = self.commit("fix1")
        stalled = [
            round_record(1, c1, [finding("R1-1", "major"), finding("R1-2", "minor")], audit="full"),
            round_record(2, c2, [finding("R2-1", "major", tags=["nao_fechado"], parent="R1-1")], audit="narrow"),
        ]
        # R2: B0 M1, R1: B0 M1 -> soma igual, C1 falha.
        state = self.state(stalled)
        out = self.converge(state)
        self.assertFalse(out["converge"])
        self.assertIn("C1_not_converging", out["reasons"])
        trade = [
            round_record(1, c1, [finding("R1-1", "blocker")], audit="full"),
            round_record(2, c2, [
                finding("R2-1", "major", tags=["novo"]),
                finding("R2-2", "major", tags=["novo"]),
            ], audit="narrow"),
        ]
        out = self.converge(self.state(trade))
        self.assertFalse(out["converge"])
        self.assertIn("C1_not_converging", out["reasons"])

    def test_erosao_por_minors_falha_c2(self):
        c1 = self.head()
        self.write("a.kt", "v1\n")
        c2 = self.commit("fix1")
        rounds = [
            round_record(1, c1, [finding("R1-1", "blocker")], audit="full"),
            round_record(2, c2, [
                finding("R2-1", "minor", tags=["novo"]),
                finding("R2-2", "minor", tags=["novo"]),
            ], audit="narrow"),
        ]
        out = self.converge(self.state(rounds))
        self.assertFalse(out["converge"])
        self.assertIn("C2_new_grew", out["reasons"])

    def _transition_rounds(self):
        c1 = self.head()
        self.write("touched.kt", "v1\n")
        c2 = self.commit("correção da rodada 1")
        self.write("touched.kt", "v2\n")
        c3 = self.commit("correção da rodada 2")
        rounds = [
            round_record(1, c1, [
                finding("R1-1", "blocker", file="touched.kt"),
                finding("R1-2", "major", file="touched.kt"),
            ], audit="full"),
            round_record(2, c2, [
                finding("R2-1", "major", file="touched.kt", tags=["nao_fechado"], parent="R1-2")
            ], audit="narrow"),
        ]
        return c1, c2, c3, rounds

    def test_transicao_estreita_para_completa_intocados_nao_abrem_b4(self):
        c1, c2, c3, rounds = self._transition_rounds()
        rounds.append(round_record(3, c3, [
            finding("R3-1", "minor", file="untouched.kt", tags=["novo"]),
            finding("R3-2", "minor", file="untouched2.kt", tags=["novo"]),
        ], audit="full"))
        state = self.state(rounds)
        out = self.converge(state)
        self.assertTrue(out["converge"], out)
        self.assertTrue(out["scope_transition"])
        self.assertTrue(out["naive_would_open_b4"])
        self.assertEqual(out["reference"]["kind"], "scope_transition")
        self.assertIn("touched.kt", out["reference"]["touched_files"])
        self.assertEqual(out["reference"]["delta_counts"]["new"], 0)
        ticket = state["reviews"]["US-001"]["cycles"][0]["convergence_tickets"][-1]
        self.assertTrue(ticket["naive_would_open_b4"])

    def test_transicao_com_regressao_em_arquivo_tocado_abre_b4(self):
        c1, c2, c3, rounds = self._transition_rounds()
        rounds.append(round_record(3, c3, [
            finding("R3-1", "major", file="touched.kt", tags=["novo"]),
        ], audit="full"))
        out = self.converge(self.state(rounds))
        self.assertFalse(out["converge"])
        self.assertIn("C1_delta_not_converging", out["reasons"])

    def test_r1_short_circuit_e_ignorado_como_ultima_completa(self):
        c1 = self.head()
        self.write("touched.kt", "v1\n")
        c2 = self.commit("corrige r2")
        self.write("touched.kt", "v2\n")
        c3 = self.commit("mais correção")
        # R1 curto-circuito (B1) é ignorado; R2 estreita vazia; R3 completa acha major intocado.
        rounds = [
            round_record(1, c1, [finding("R1-1", "blocker", tags=["estrutural"])],
                         audit="full", short=True),
            round_record(2, c2, [
                finding("R2-1", "major", tags=["nao_fechado"], parent="R1-1")
            ], audit="narrow"),
            round_record(3, c3, [
                finding("R3-1", "major", file="untouched.kt", tags=["novo"])
            ], audit="full"),
        ]
        out = self.converge(self.state(rounds))
        self.assertTrue(out["converge"], out)
        self.assertIsNone(out["reference"]["last_full"])
        self.assertTrue(out["naive_would_open_b4"])

    def test_recorrencia_por_parent_abre_b3_e_triagem_protege(self):
        c1 = self.head()
        state = self.state([
            round_record(1, c1, [finding("R1-1", "major")], audit="full"),
            round_record(2, c1, [
                finding("R2-1", "major", tags=["nao_fechado"], parent="R1-1")
            ], audit="narrow"),
            round_record(3, c1, [
                finding("R3-1", "major", tags=["nao_fechado"], parent="R2-1")
            ], audit="full"),
        ])
        recurrences = sk_review.recurrence_finding_ids(
            state["reviews"]["US-001"]["cycles"][0], 3,
            state["reviews"]["US-001"]["cycles"][0]["rounds"][2]["findings_structured"],
        )
        self.assertEqual(recurrences, ["R3-1"])
        state["reviews"]["US-001"]["cycles"][0]["breakers"] = [{
            "id": "brk-B3", "round": 3, "signals": ["B3"], "head_sha": c1,
            "opened_at": "t", "verdict": None, "closed_by": None, "closed_at": None,
        }]
        out = self.converge(state)
        self.assertFalse(out["converge"])
        self.assertFalse(out["checks"]["C3"])

    def test_dado_ausente_ou_git_falhando_nao_converge(self):
        c1 = self.head()
        missing_findings = [
            round_record(1, c1, [], audit="full"),
            {"round": 2, "status": "completed", "head_sha": c1, "audit_mode": "narrow"},
        ]
        out = self.converge(self.state(missing_findings))
        self.assertFalse(out["converge"])
        missing_head = [
            round_record(1, c1, [], audit="full"),
            {**round_record(2, c1, [], audit="narrow"), "head_sha": None},
        ]
        out = self.converge(self.state(missing_head))
        self.assertFalse(out["converge"])
        bad_git = [
            round_record(1, "0" * 40, [], audit="full"),
            round_record(2, "1" * 40, [], audit="narrow"),
        ]
        out = self.converge(self.state(bad_git))
        self.assertFalse(out["converge"])
        self.assertIn("git_failed", out["reasons"])

    def test_bloqueio_estrutural_b2_dirty_vs_clean(self):
        c1 = self.head()
        state = self.state([round_record(1, c1, [finding("R1-1", "major")], audit="full")])
        cfg = self.config("convergence")
        self.write("dirty.kt", "x\n")
        with self.assertRaises(sk_review.ReviewError) as caught:
            sk_review.structural_block(
                state, "US-001", cfg, 1, "2026-01-01T00:00:01-03:00",
                payload={"finding_id": "R1-1", "why_patch_fails": "x", "alternative": "y"},
            )
        self.assertEqual(caught.exception.check, "structural_block_dirty")
        self.assertEqual(state["reviews"]["US-001"]["cycles"][0]["breakers"], [])
        # Árvore limpa mas HEAD diferente da rodada -> recusa.
        self.git("add", "-A")
        self.git("commit", "-qm", "dirty commit")
        with self.assertRaises(sk_review.ReviewError) as caught:
            sk_review.structural_block(state, "US-001", cfg, 1, "t")
        self.assertEqual(caught.exception.check, "structural_block_head")
        # Árvore limpa e HEAD igual ao da rodada -> abre B2 persistido.
        c2 = self.head()
        state = self.state([round_record(1, c2, [finding("R1-1", "major")], audit="full")])
        result = sk_review.structural_block(
            state, "US-001", cfg, 1, "2026-01-01T00:00:01-03:00",
            payload={"finding_id": "R1-1", "why_patch_fails": "muda desenho",
                     "alternative": "outra abordagem"},
        )
        self.assertEqual(result["signal"], "B2")
        breakers = state["reviews"]["US-001"]["cycles"][0]["breakers"]
        self.assertEqual(breakers[0]["signals"], ["B2"])
        self.assertEqual(breakers[0]["finding_ids"], ["R1-1"])
        # finding_id inventado é recusado quando a rodada tem bloco estruturado.
        state2 = self.state([round_record(1, c2, [finding("R1-1", "major")], audit="full")])
        with self.assertRaises(sk_review.ReviewError) as caught:
            sk_review.structural_block(
                state2, "US-001", cfg, 1, "2026-01-01T00:00:01-03:00",
                payload={"finding_id": "R9-9"},
            )
        self.assertEqual(caught.exception.check, "structural_block")

    def test_caso_historico_remendos_sucessivos_e_auditoria_completa(self):
        c1 = self.head()
        self.write("touched.kt", "remendo 1\n")
        c2 = self.commit("remendo 1")
        # R1/R2 estreitas parecem convergir; R3 completa acha regressão estrutural no arquivo tocado.
        rounds = [
            round_record(1, c1, [
                finding("R1-1", "blocker", file="touched.kt"),
                finding("R1-2", "major", file="touched.kt"),
            ], audit="full"),
            round_record(2, c2, [
                finding("R2-1", "minor", file="touched.kt", tags=["nao_fechado"], parent="R1-1")
            ], audit="narrow"),
        ]
        out = self.converge(self.state(rounds))
        self.assertTrue(out["converge"], out)
        self.write("touched.kt", "remendo 2\n")
        c3 = self.commit("remendo 2")
        rounds.append(round_record(3, c3, [
            finding("R3-1", "major", file="touched.kt", tags=["novo"],
                    structural_signal="estado_duplicado",
                    why_patch_fails="remendo", alternative="desenho único"),
        ], audit="full"))
        out = self.converge(self.state(rounds))
        self.assertFalse(out["converge"])
        self.assertIn("C1_delta_not_converging", out["reasons"])

    def test_shadow_grava_aviso_e_nao_bloqueia_nem_substitui_d7(self):
        c1 = self.head()
        state = self.state([round_record(1, c1, [], audit="full")])
        cfg = self.config("shadow")
        record = sk_review.record_breaker_signal(
            state, "US-001", cfg, "B1", 1, "t", head_sha=c1
        )
        self.assertTrue(record["shadow"])
        cycle = state["reviews"]["US-001"]["cycles"][0]
        self.assertEqual(cycle["breakers"], [])
        self.assertEqual(len(cycle["shadow_breakers"]), 1)
        self.assertTrue(cycle["convergence_warnings"])
        metrics = sk_metrics.convergence_metrics(state, state["queue"][0])
        self.assertEqual(metrics["shadow_breakers_by_signal"]["B1"], 1)
        self.assertEqual(metrics["breakers_by_signal"], {})

    def test_metricas_r1_taxa_inclui_confirmados_e_deduplica_tickets(self):
        c1 = self.head()
        state = self.state(
            [],
            extra_cycle={
                "breakers": [
                    {"id": "b1", "round": 1, "signals": ["B1"], "head_sha": c1,
                     "opened_at": "t", "verdict": "LOCAL", "closed_by": "arbiter", "closed_at": "t"},
                    {"id": "b2", "round": 1, "signals": ["B1"], "head_sha": c1,
                     "opened_at": "t", "verdict": "ESTRUTURAL", "closed_by": "author", "closed_at": "t"},
                ],
            },
        )
        metrics = sk_metrics.convergence_metrics(state, state["queue"][0])
        self.assertEqual(metrics["r1_structural_b1"], 2)
        self.assertEqual(metrics["r1_structural_reverted_local"], 1)
        self.assertEqual(metrics["r1_structural_rejection_rate"], 0.5)
        # Retry de converge no mesmo (ciclo, rodada, head) conta uma única vez.
        self.write("fix-ticket.txt", "corrige\n")
        c2 = self.commit("corrige")
        rounds = [
            round_record(1, c1, [
                finding("R1-1", "blocker", file="touched.kt"),
                finding("R1-2", "major", file="touched.kt"),
            ], audit="full"),
            round_record(2, c2, [
                finding("R2-1", "major", file="touched.kt", tags=["nao_fechado"], parent="R1-2")
            ], audit="narrow"),
        ]
        state = self.state(rounds)
        first = self.converge(state)
        second = self.converge(state)
        self.assertEqual(first["converge"], second["converge"])
        cycle = state["reviews"]["US-001"]["cycles"][0]
        self.assertEqual(len(cycle["convergence_tickets"]), 2)
        metrics = sk_metrics.convergence_metrics(state, state["queue"][0])
        self.assertEqual(metrics["convergence_tickets"], 1)
        self.assertEqual(metrics["converged_tickets"], int(first["converge"] is True))

    def test_metricas_de_convergencia(self):
        c1 = self.head()
        state = self.state(
            [
                round_record(1, c1, [finding("R1-1", "blocker", tags=["estrutural"])], audit="full"),
                round_record(2, c1, [finding("R2-1", "major", tags=["novo"])], audit="narrow"),
            ],
            extra_cycle={
                "breakers": [
                    {"id": "b1", "round": 1, "signals": ["B1", "B3"], "head_sha": c1,
                     "opened_at": "t", "verdict": "LOCAL", "closed_by": "arbiter", "closed_at": "t"},
                    {"id": "b2", "round": 1, "signals": ["B2"], "head_sha": c1,
                     "opened_at": "t", "verdict": "ESTRUTURAL", "closed_by": "author", "closed_at": "t"},
                ],
                "structural_rejections": [{"round": 1, "reason": "missing_evidence"}],
                "shadow_decisions": [
                    {"round": 3, "engine_would_release": True, "author_approved": True},
                    {"round": 4, "engine_would_release": True, "author_approved": False},
                ],
            },
        )
        sk_review.converge(state, "US-001", self.config("convergence"), "t")
        state["reviews"]["US-001"]["cycles"][0]["rounds"][1]["released_by_convergence"] = True
        metrics = sk_metrics.convergence_metrics(state, state["queue"][0])
        self.assertEqual(metrics["rounds_released_by_convergence"], 1)
        self.assertEqual(metrics["breakers_by_signal"]["B1"], 1)
        self.assertEqual(metrics["structural_verdicts"]["LOCAL"], 1)
        self.assertEqual(metrics["r1_structural_barred"], 1)
        self.assertEqual(metrics["r1_structural_reverted_local"], 1)
        self.assertEqual(metrics["r1_structural_rejection_rate"], 0.5)
        self.assertEqual(metrics["shadow_decisions"]["total"], 2)
        self.assertEqual(metrics["shadow_decisions"]["agree"], 1)


if __name__ == "__main__":
    unittest.main()
