#!/usr/bin/env python3
"""R4: modo convergence — tabela §3.8, árbitro estrutural, LOCAL/ESTRUTURAL/AUTOR e resume."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sk_config
import sk_review
import sk_state
from test_sk_unit import Base, sh

STRUCTURAL = {
    "id": "R1-1",
    "severity": "blocker",
    "file": "src.txt",
    "line": 1,
    "tags": ["estrutural"],
    "parent": None,
    "out_of_scope": False,
    "structural_signal": "estado_duplicado",
    "why_patch_fails": "remendo local",
    "alternative": "unificar estado",
}


def report_text(verdict, findings):
    return (
        f"## Veredito\n{verdict}\n\n## Achados\nlista\n\n"
        "## Achados (estruturado)\n```json\n"
        + json.dumps(findings, ensure_ascii=False)
        + "\n```\n"
    )


def finding(fid, severity="major", file="src.txt", line=1, tags=None, parent=None, out=False):
    return {
        "id": fid,
        "severity": severity,
        "file": file,
        "line": line,
        "tags": list(tags or []),
        "parent": parent,
        "out_of_scope": out,
    }


def round_record(round_no, head, findings, audit="full", short=False):
    return {
        "round": round_no,
        "cycle": 1,
        "status": "completed",
        "head_sha": head,
        "audit_mode": audit,
        "short_circuit": short,
        "findings_structured": findings,
        "result": "changes",
        "report_sha256": "x",
    }


class ConvergenceModeBase(Base):
    budget = 2
    extra = True
    hard_cap = 5
    total_cap = 8

    def setUp(self):
        super().setUp()
        self.configure(mode="convergence", arbiter=True)
        self.set_worktree()

    def configure(
        self,
        mode="convergence",
        arbiter=True,
        budget=None,
        extra=None,
        hard_cap=None,
        total_cap=None,
    ):
        budget = self.budget if budget is None else budget
        extra = self.extra if extra is None else extra
        hard_cap = self.hard_cap if hard_cap is None else hard_cap
        total_cap = self.total_cap if total_cap is None else total_cap
        self.write_config(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            "[delivery]\n"
            f'review_mode = "{mode}"\n'
            f"review_budget = {budget}\n"
            f"review_extra_with_author = {'true' if extra else 'false'}\n"
            f"review_hard_cap = {hard_cap}\n"
            f"review_total_cap = {total_cap}\n"
        )
        state = sk_state.load_state(self.run_dir)
        roles = {
            "implementer": {"model": "m", "effort": "high"},
            "reviewer": {"model": "m", "effort": "high"},
        }
        if arbiter:
            roles["arbiter"] = {"model": "a", "effort": "high"}
        state["profile"] = {"harness": "opencode", "roles": roles}
        sk_state.save_state(self.run_dir, state)

    def set_worktree(self):
        state = sk_state.load_state(self.run_dir)
        for unit in state["queue"]:
            if unit["id"] == "US-001":
                unit["worktree"] = str(self.can)
                unit["branch"] = "feat/us-001-demo"
                unit["base_main"] = self.head()
        sk_state.save_state(self.run_dir, state)

    def head(self):
        return sh(self.can, "git", "rev-parse", "HEAD")

    def commit(self, name, body):
        Path(self.can, name).write_text(body, encoding="utf-8")
        sh(self.can, "git", "add", "-A")
        sh(self.can, "git", "commit", "-q", "-m", f"chore: {name}")
        return self.head()

    def state(self):
        return sk_state.load_state(self.run_dir)

    def state_cmd(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.object(sys, "argv", ["sk_state.py", *argv]):
                return sk_state.main()

    def state_ok(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.object(sys, "argv", ["sk_state.py", *argv]):
                code = sk_state.main()
        self.assertEqual(code, 0, buf.getvalue())
        text = buf.getvalue().strip()
        return json.loads(text) if text.startswith("{") else text

    def state_fail(self, *argv):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with mock.patch.object(sys, "argv", ["sk_state.py", *argv]):
                with self.assertRaises(SystemExit) as caught:
                    sk_state.main()
        self.assertNotEqual(caught.exception.code, 0)

    def set_cycles(self, cycles, breaks=None):
        state = self.state()
        entry = {"unit": "US-001", "key": "US-001", "cycles": cycles, "diagnoses": []}
        state.setdefault("reviews", {})["US-001"] = entry
        sk_state.save_state(self.run_dir, state)

    def cycle(self, rounds, breakers=None, **extra):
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
        cycle.update(extra)
        return cycle

    def open_breaker(self, signals=("B1",), round_no=1, head=None, **extra):
        head = head or self.head()
        breaker = {
            "id": f"brk-{signals[0]}-r{round_no}",
            "round": round_no,
            "signals": list(signals),
            "head_sha": head,
            "opened_at": "2026-01-01T00:00:00-03:00",
            "verdict": None,
            "closed_by": None,
            "closed_at": None,
        }
        breaker.update(extra)
        return breaker

    def write_json(self, name, payload):
        path = self.root / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    def write_text(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path


class DecisionTableTests(ConvergenceModeBase):
    def test_budget_breaker_fechado_libera_como_hoje(self):
        out = self.state_ok("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        self.assertEqual(out["round"], 1)
        self.assertFalse(out["released_by_convergence"])

    def test_budget_breaker_aberto_com_arbiter_recusa_e_pede_estrutural(self):
        self.set_cycles([self.cycle([], [self.open_breaker()])])
        self.state_fail("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        state = self.state()
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["reviews"]["US-001"]["cycles"][0]["rounds"], [])

    def test_budget_breaker_aberto_sem_arbiter_vai_waiting_user_structural(self):
        self.configure(arbiter=False)
        self.set_cycles([self.cycle([], [self.open_breaker()])])
        self.state_fail("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        state = self.state()
        self.assertEqual(state["status"], "waiting_user")
        self.assertEqual(state["waiting"]["reason"], "structural")
        self.assertTrue(state["waiting"]["options"])

    def test_budget_mais_um_com_ticket_valido_libera_sem_pergunta(self):
        head = self.head()
        rounds = [
            round_record(1, head, [
                finding("R1-1", "blocker"), finding("R1-2", "major")
            ], audit="full"),
            round_record(2, head, [
                finding("R2-1", "major", tags=["nao_fechado"], parent="R1-1")
            ], audit="narrow"),
        ]
        self.set_cycles([self.cycle(rounds)])
        ticket = self.state_ok("converge", "--run", str(self.run_dir), "--unit", "US-001")
        self.assertTrue(ticket["converge"], ticket)
        out = self.state_ok("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        self.assertEqual(out["round"], 3)
        self.assertTrue(out["released_by_convergence"])
        self.assertEqual(out["convergence_ticket_id"], ticket["ticket_id"])
        record = self.state()["reviews"]["US-001"]["cycles"][0]["rounds"][-1]
        self.assertTrue(record["released_by_convergence"])
        self.assertEqual(record["convergence_ticket_id"], ticket["ticket_id"])

    def test_budget_mais_um_sem_convergencia_abre_b4_e_recusa(self):
        head = self.head()
        rounds = [
            round_record(1, head, [finding("R1-1", "major")], audit="full"),
            round_record(2, head, [finding("R2-1", "major", tags=["nao_fechado"], parent="R1-1")], audit="narrow"),
        ]
        self.set_cycles([self.cycle(rounds)])
        self.state_fail("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        cycle = self.state()["reviews"]["US-001"]["cycles"][0]
        self.assertEqual(len(cycle["rounds"]), 2)
        b4 = [b for b in cycle["breakers"] if "B4" in b["signals"]]
        self.assertEqual(len(b4), 1)

    def test_ticket_de_outro_sha_nao_libera(self):
        old_head = self.head()
        rounds = [
            round_record(1, old_head, [finding("R1-1", "major")], audit="full"),
            round_record(2, old_head, [], audit="narrow"),
        ]
        self.set_cycles([self.cycle(rounds)])
        out = self.state_ok("converge", "--run", str(self.run_dir), "--unit", "US-001")
        self.assertTrue(out["converge"], out)
        self.commit("novo.txt", "mudou o head\n")
        self.state_fail("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        cycle = self.state()["reviews"]["US-001"]["cycles"][0]
        self.assertTrue(any("B4" in b["signals"] for b in cycle["breakers"]))

    def test_budget_mais_um_sem_arbiter_usa_review_extra_d7(self):
        self.configure(arbiter=False)
        head = self.head()
        rounds = [
            round_record(1, head, [], audit="full"),
            round_record(2, head, [], audit="narrow"),
        ]
        self.set_cycles([self.cycle(rounds)])
        self.state_fail("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        state = self.state()
        self.assertEqual(state["status"], "running")
        self.assertIsNone(state.get("error"))
        opened = self.state_ok(
            "ask-extra-round", "--run", str(self.run_dir), "--unit", "US-001", "--round", "3"
        )
        answer = self.write_text("answer.txt", "Autorizo a rodada extra 3")
        self.state_ok("resume", "--run", str(self.run_dir), "--answer-file", str(answer))
        out = self.state_ok(
            "review-begin", "--run", str(self.run_dir), "--unit", "US-001",
            "--author-approved", "Autorizo a rodada extra 3",
        )
        self.assertEqual(out["round"], 3)
        self.assertTrue(out["extra_author_round"])
        self.assertEqual(out["author_approval_question_id"], opened["question_id"])

    def test_tetos_hard_cap_e_total_cap_viram_review_limit(self):
        head = self.head()
        rounds = [
            round_record(i, head, [], audit="full" if i != 2 else "narrow")
            for i in range(1, 6)
        ]
        self.set_cycles([self.cycle(rounds)])
        self.state_fail("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        state = self.state()
        self.assertEqual(state["status"], "error")
        self.assertEqual(state["error"]["step"], "review_limit")
        self.assertEqual(state["error"]["evidence"]["review_hard_cap"], 5)
        # total_cap por chave somando ciclos.
        self.configure(hard_cap=5, total_cap=6)
        cycle1 = self.cycle(
            [round_record(i, head, [], audit="full") for i in range(1, 6)], cycle=1
        )
        cycle2 = self.cycle(
            [round_record(1, head, [], audit="full")], cycle=2
        )
        state = self.state()
        state["status"] = "running"
        state["error"] = None
        state["reviews"]["US-001"]["cycles"] = [cycle1, cycle2]
        sk_state.save_state(self.run_dir, state)
        self.state_fail("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        state = self.state()
        self.assertEqual(state["status"], "error")
        self.assertEqual(state["error"]["step"], "review_limit")


    def test_steps_plan_recusado_em_convergence(self):
        steps = self.write_json("steps.json", [
            {"id": "E1", "title": "etapa", "briefing": "brief"}
        ])
        self.state_fail(
            "steps-plan", "--run", str(self.run_dir), "--unit", "BUG-010",
            "--file", str(steps),
        )
        unit = next(u for u in self.state()["queue"] if u["id"] == "BUG-010")
        self.assertNotIn("execution_plan", unit)


class StructuralVerdictFlowTests(ConvergenceModeBase):
    def structural_verdict(self, payload, extra=()):
        file = self.write_json("arbiter.json", payload)
        return self.state_ok(
            "review-structural-verdict", "--run", str(self.run_dir), "--unit", "US-001",
            "--result-file", str(file), *extra,
        )

    def test_b1_r1_local_fecha_libera_rodada_completa_e_isencao_unica(self):
        # Rodada 1 real com achado estrutural de curto-circuito.
        self.state_ok("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        self.state_ok(
            "review-bind", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--reviewer-id", "rev-1",
        )
        source = self.write_text("report1.md", report_text("MUDANÇAS NECESSÁRIAS", [STRUCTURAL]))
        code, out = self._unit_report_round(1, source)
        self.assertEqual(code, 0, out)
        self.assertTrue(out["short_circuit"])
        cycle = self.state()["reviews"]["US-001"]["cycles"][0]
        self.assertEqual(cycle["breakers"][0]["signals"], ["B1"])
        result = self.structural_verdict({"verdict": "LOCAL", "evidence": "falso alarme local"})
        self.assertTrue(result["closed"])
        self.assertTrue(result["r1_local_exempt"])
        self.assertEqual(result["grant_round"], 2)
        cycle = self.state()["reviews"]["US-001"]["cycles"][0]
        breaker = cycle["breakers"][0]
        self.assertEqual((breaker["verdict"], breaker["closed_by"]), ("LOCAL", "arbiter"))
        self.assertTrue(breaker["r1_local_exempt"])
        # +1 rodada de auditoria completa, mesmo sendo a rodada 2.
        self.state_ok("review-complete", "--run", str(self.run_dir), "--unit", "US-001",
                      "--round", "1", "--report", out["report_path"], "--result", "changes")
        nxt = self.state_ok("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        self.assertEqual(nxt["round"], 2)
        self.assertTrue(nxt["released_by_local"])
        self.assertEqual(nxt["forced_audit_mode"], "full")
        # Segundo disjuntor no ciclo -> LOCAL vai ao autor (waiting_user structural).
        self.state_ok("review-cancel", "--run", str(self.run_dir), "--unit", "US-001", "--round", "2")
        state = self.state()
        cycle = state["reviews"]["US-001"]["cycles"][0]
        cycle["breakers"].append(self.open_breaker(signals=("B1",), round_no=1))
        sk_state.save_state(self.run_dir, state)
        result = self.structural_verdict({"verdict": "LOCAL", "evidence": "segundo"})
        self.assertFalse(result["closed"])
        self.assertEqual(result["status"], "waiting_user")
        state = self.state()
        self.assertEqual(state["status"], "waiting_user")
        self.assertEqual(state["waiting"]["reason"], "structural")
        self.assertIsNone(state["reviews"]["US-001"]["cycles"][0]["breakers"][-1]["closed_at"])

    def test_isencao_b1_r1_nao_consome_cota_para_b4_b3_e_terceiro_disjuntor_volta_autor(self):
        head = self.head()
        for second_signal in ("B4", "B3"):
            with self.subTest(second=second_signal):
                state = self.state()
                state["status"] = "running"
                state["waiting"] = None
                sk_state.save_state(self.run_dir, state)
                cycle = self.cycle(
                    [round_record(1, head, [STRUCTURAL], audit="full", short=True)],
                    [self.open_breaker(signals=("B1",), round_no=1, head=head)],
                )
                self.set_cycles([cycle])
                first = self.structural_verdict({"verdict": "LOCAL", "evidence": "r1"})
                self.assertTrue(first["closed"])
                self.assertTrue(first["r1_local_exempt"])
                state = self.state()
                cycle = state["reviews"]["US-001"]["cycles"][0]
                cycle["rounds"].append(round_record(2, head, [], audit="full"))
                cycle["breakers"].append(
                    self.open_breaker(signals=(second_signal,), round_no=2, head=head)
                )
                sk_state.save_state(self.run_dir, state)
                second = self.structural_verdict(
                    {"verdict": "LOCAL", "evidence": "segundo local"}
                )
                self.assertTrue(second["closed"], second)
                self.assertFalse(second.get("r1_local_exempt", False))
                # Terceiro disjuntor não isento no ciclo -> LOCAL vai ao autor.
                state = self.state()
                cycle = state["reviews"]["US-001"]["cycles"][0]
                cycle["rounds"].append(round_record(3, head, [], audit="full"))
                cycle["breakers"].append(
                    self.open_breaker(signals=("B1",), round_no=3, head=head)
                )
                sk_state.save_state(self.run_dir, state)
                third = self.structural_verdict(
                    {"verdict": "LOCAL", "evidence": "terceiro"}
                )
                self.assertFalse(third["closed"])
                self.assertEqual(third["status"], "waiting_user")
                self.assertEqual(self.state()["waiting"]["reason"], "structural")

    def test_segundo_b1_na_r1_vai_ao_autor(self):
        head = self.head()
        cycle = self.cycle(
            [round_record(1, head, [STRUCTURAL], audit="full", short=True)],
            [self.open_breaker(signals=("B1",), round_no=1, head=head)],
        )
        self.set_cycles([cycle])
        first = self.structural_verdict({"verdict": "LOCAL", "evidence": "r1"})
        self.assertTrue(first["r1_local_exempt"])
        state = self.state()
        cycle = state["reviews"]["US-001"]["cycles"][0]
        cycle["breakers"].append(
            self.open_breaker(signals=("B1",), round_no=1, head=head)
        )
        sk_state.save_state(self.run_dir, state)
        second = self.structural_verdict({"verdict": "LOCAL", "evidence": "2o b1 r1"})
        self.assertFalse(second["closed"])
        self.assertEqual(second["status"], "waiting_user")
        self.assertEqual(self.state()["waiting"]["reason"], "structural")

    def _unit_report_round(self, round_no, source):
        import sk_unit

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            code = sk_unit.main([
                "review-report", "--run", str(self.run_dir), "--unit", "US-001",
                "--round", str(round_no), "--text-file", str(source),
            ])
        return code, json.loads(buf.getvalue())

    def test_estrutural_vai_waiting_user_e_resume_abre_novo_ciclo(self):
        self.set_cycles([self.cycle([], [self.open_breaker()])])
        payload = {
            "verdict": "ESTRUTURAL",
            "evidence": "defeito de desenho",
            "diagnosis": {
                "cause": "estado duplicado em dois módulos",
                "corrective_action": "unificar fonte de verdade",
                "evidence": "diff mostra duas cópias",
                "approach": "extrair um único store",
                "return_point": None,
            },
        }
        result = self.structural_verdict(payload)
        self.assertEqual(result["status"], "waiting_user")
        self.assertEqual(result["verdict"], "ESTRUTURAL")
        state = self.state()
        self.assertEqual(state["status"], "waiting_user")
        self.assertEqual(state["waiting"]["reason"], "structural")
        self.assertEqual(len(state["waiting"]["options"]), 4)
        breaker = state["reviews"]["US-001"]["cycles"][0]["breakers"][0]
        self.assertIsNone(breaker["closed_at"])
        self.assertEqual(breaker["diagnosis"]["cause"], "estado duplicado em dois módulos")
        answer = self.write_text("answer.txt", "ESTRUTURAL")
        diagnosis = self.write_json("diagnosis.json", {
            "unit": "US-001",
            "cause": "estado duplicado",
            "corrective_action": "unificar",
            "evidence": "diff",
        })
        out = self.state_ok(
            "resume", "--run", str(self.run_dir), "--answer-file", str(answer),
            "--diagnosis-file", str(diagnosis),
        )
        self.assertEqual(out["status"], "running")
        self.assertEqual(out["review_cycle"], 2)
        self.assertEqual(out["structural_decision"], "ESTRUTURAL")
        state = self.state()
        self.assertEqual(state["status"], "running")
        self.assertEqual(len(state["reviews"]["US-001"]["cycles"]), 2)
        old_breaker = state["reviews"]["US-001"]["cycles"][0]["breakers"][0]
        self.assertEqual((old_breaker["closed_by"], old_breaker["verdict"]), ("author", "ESTRUTURAL"))
        self.assertIsNotNone(old_breaker["closed_at"])

    def test_autor_vai_waiting_e_resume_local_fecha_e_libera(self):
        self.set_cycles([self.cycle([], [self.open_breaker()])])
        result = self.structural_verdict({"verdict": "AUTOR", "evidence": "toca decisão do autor"})
        self.assertEqual(result["status"], "waiting_user")
        state = self.state()
        self.assertEqual(state["waiting"]["reason"], "structural")
        self.assertIsNone(state["reviews"]["US-001"]["cycles"][0]["breakers"][0]["closed_at"])
        answer = self.write_text("answer.txt", "LOCAL")
        out = self.state_ok("resume", "--run", str(self.run_dir), "--answer-file", str(answer))
        self.assertEqual(out["status"], "running")
        self.assertEqual(out["structural_decision"], "LOCAL")
        self.assertEqual(out["grant_round"], 1)
        breaker = self.state()["reviews"]["US-001"]["cycles"][0]["breakers"][0]
        self.assertEqual((breaker["closed_by"], breaker["verdict"]), ("author", "LOCAL"))
        self.assertIsNotNone(breaker["closed_at"])

    def test_resume_abort_encerra_run_e_estrutural_exige_diagnostico(self):
        self.set_cycles([self.cycle([], [self.open_breaker()])])
        self.structural_verdict({"verdict": "AUTOR", "evidence": "x"})
        answer = self.write_text("answer.txt", "ESTRUTURAL")
        self.state_fail("resume", "--run", str(self.run_dir), "--answer-file", str(answer))
        self.assertEqual(self.state()["status"], "waiting_user")
        abort = self.write_text("abort.txt", "ABORT")
        out = self.state_ok("resume", "--run", str(self.run_dir), "--answer-file", str(abort))
        self.assertEqual(out["status"], "aborted")
        state = self.state()
        self.assertEqual(state["status"], "aborted")
        self.assertIsNotNone(state["reviews"]["US-001"]["cycles"][0]["breakers"][0]["closed_at"])

    def test_head_andando_com_disjuntor_aberto_exige_autor(self):
        old_head = self.head()
        self.set_cycles([self.cycle([], [self.open_breaker(head=old_head)])])
        self.commit("drift.txt", "head andou\n")
        result = self.structural_verdict({"verdict": "LOCAL", "evidence": "local"})
        self.assertFalse(result["closed"])
        self.assertTrue(result["head_drifted"])
        state = self.state()
        self.assertEqual(state["status"], "waiting_user")
        breaker = state["reviews"]["US-001"]["cycles"][0]["breakers"][0]
        self.assertTrue(breaker["head_drifted"])
        self.assertIsNone(breaker["closed_at"])

    def test_arbiter_malformado_mantem_aberto_e_segunda_falha_vai_waiting(self):
        self.set_cycles([self.cycle([], [self.open_breaker()])])
        bad = self.write_text("bad.json", "{ isto não é json")
        for attempt in (1, 2):
            with self.subTest(attempt=attempt):
                calls = []
                with mock.patch.object(
                    sk_state,
                    "emit_transition",
                    side_effect=lambda state, old, new: calls.append((old, new)),
                ):
                    self.state_fail(
                        "review-structural-verdict", "--run", str(self.run_dir),
                        "--unit", "US-001", "--result-file", str(bad),
                    )
                state = self.state()
                breaker = state["reviews"]["US-001"]["cycles"][0]["breakers"][0]
                self.assertIsNone(breaker["closed_at"])
                self.assertEqual(breaker["malformed_failures"], attempt)
                if attempt == 1:
                    self.assertEqual(state["status"], "running")
                    self.assertNotIn(("running", "waiting_user"), calls)
                else:
                    self.assertEqual(state["status"], "waiting_user")
                    self.assertEqual(state["waiting"]["reason"], "structural")
                    self.assertIn(("running", "waiting_user"), calls)

    def test_return_point_base_e_base_sha_aceitos(self):
        base = self.head()
        self.commit("mid-base.txt", "meio\n")
        tip = self.commit("tip-base.txt", "fim\n")
        for index, value in enumerate(("base", base)):
            with self.subTest(return_point=value):
                state = self.state()
                state["status"] = "running"
                state["waiting"] = None
                sk_state.save_state(self.run_dir, state)
                self.set_cycles([self.cycle([], [self.open_breaker(head=tip)])])
                self.structural_verdict({"verdict": "AUTOR", "evidence": "x"})
                answer = self.write_text(f"answer-{index}.txt", "ESTRUTURAL")
                diag = self.write_json(f"diag-base-{index}.json", {
                    "unit": "US-001",
                    "cause": f"c{index}",
                    "corrective_action": "a",
                    "evidence": "e",
                    "return_point": value,
                })
                out = self.state_ok(
                    "resume", "--run", str(self.run_dir), "--answer-file", str(answer),
                    "--diagnosis-file", str(diag),
                )
                self.assertEqual(out["review_cycle"], 2)

    def test_return_point_ancestral_validado(self):
        base = self.head()
        mid = self.commit("mid.txt", "meio\n")
        tip = self.commit("tip.txt", "fim\n")
        self.set_cycles([self.cycle([], [self.open_breaker(head=tip)])])
        self.structural_verdict({"verdict": "AUTOR", "evidence": "x"})
        answer = self.write_text("answer.txt", "ESTRUTURAL")
        good = self.write_json("diag-good.json", {
            "unit": "US-001",
            "cause": "c",
            "corrective_action": "a",
            "evidence": "e",
            "return_point": mid,
        })
        out = self.state_ok(
            "resume", "--run", str(self.run_dir), "--answer-file", str(answer),
            "--diagnosis-file", str(good),
        )
        self.assertEqual(out["review_cycle"], 2)
        # Outro ciclo com return_point antes da base -> recusado.
        state = self.state()
        unit = next(u for u in state["queue"] if u["id"] == "US-001")
        unit["base_main"] = mid
        state["reviews"]["US-001"]["cycles"][-1]["breakers"].append(self.open_breaker(head=tip))
        state["status"] = "waiting_user"
        state["waiting"] = sk_review.structural_waiting(
            "US-001", state["reviews"]["US-001"]["cycles"][-1]
        )
        sk_state.save_state(self.run_dir, state)
        bad = self.write_json("diag-bad.json", {
            "unit": "US-001",
            "cause": "c",
            "corrective_action": "a",
            "evidence": "e",
            "return_point": base,
        })
        self.state_fail(
            "resume", "--run", str(self.run_dir), "--answer-file", str(answer),
            "--diagnosis-file", str(bad),
        )


class ShadowModeTests(ConvergenceModeBase):
    def test_shadow_nao_bloqueia_e_mantem_d7_registrando_concordancia(self):
        self.configure(mode="shadow", arbiter=False, budget=1, extra=True, hard_cap=5, total_cap=8)
        # Break shadow deliberado não bloqueia review-begin.
        self.set_cycles([self.cycle([], shadow_breakers=[self.open_breaker()])])
        self.state_ok("review-begin", "--run", str(self.run_dir), "--unit", "US-001")
        self.state_ok(
            "review-bind", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--reviewer-id", "rev-1",
        )
        report = self.write_text("r1.md", "## Veredito\nMUDANÇAS NECESSÁRIAS\n")
        self.state_ok(
            "review-complete", "--run", str(self.run_dir), "--unit", "US-001",
            "--round", "1", "--report", str(report), "--result", "changes",
        )
        self.state_ok(
            "ask-extra-round", "--run", str(self.run_dir), "--unit", "US-001", "--round", "2"
        )
        answer = self.write_text("answer.txt", "Autorizo a rodada extra 2")
        self.state_ok("resume", "--run", str(self.run_dir), "--answer-file", str(answer))
        out = self.state_ok(
            "review-begin", "--run", str(self.run_dir), "--unit", "US-001",
            "--author-approved", "Autorizo a rodada extra 2",
        )
        self.assertEqual(out["round"], 2)
        self.assertIn("shadow_convergence", out)
        self.assertFalse(out["shadow_convergence"]["engine_would_release"])
        self.assertTrue(out["shadow_convergence"]["author_approved"])
        cycle = self.state()["reviews"]["US-001"]["cycles"][0]
        self.assertEqual(len(cycle["shadow_decisions"]), 1)
        self.assertEqual(len(cycle["shadow_breakers"]), 2)  # B1 semeado + B4 shadow


class InitRefusalTests(unittest.TestCase):
    def _init(self, config_extra, queue_item=None, empty=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo = root / "repo"
        repo.mkdir()
        (repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n\n[delivery]\n'
            'review_mode = "convergence"\nreview_budget = 2\n'
            'review_hard_cap = 5\nreview_total_cap = 8\n' + config_extra,
            encoding="utf-8",
        )
        queue_file = root / "queue.json"
        payload = {"us": [] if empty else [queue_item]}
        queue_file.write_text(json.dumps(payload), encoding="utf-8")
        profile = root / "profile.json"
        profile.write_text(json.dumps({
            "harness": "opencode",
            "roles": {
                "implementer": {"model": "m", "effort": "high"},
                "reviewer": {"model": "m", "effort": "high"},
            },
        }), encoding="utf-8")
        return root, repo, queue_file, profile

    def _run_init(self, repo, queue_file, profile):
        return subprocess.run(
            [
                sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "sk_state.py"),
                "init", "--root", str(repo.parent / "runs"), "--run-id", "run1",
                "--scope", "teste", "--kind", "single", "--queue-file", str(queue_file),
                "--canonical", str(repo), "--orchestrator-session", "sess",
                "--author-confirmation", "confirmo", "--harness", "opencode",
                "--model", "m", "--effort", "high", "--profile-file", str(profile),
            ],
            capture_output=True,
            text=True,
        )

    def test_recusa_convergence_em_unidade_android_e_etapa_de_bug(self):
        _, repo, queue_file, profile = self._init("", {
            "id": "US-001", "title": "android", "platform": "android"
        })
        proc = self._run_init(repo, queue_file, profile)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("convergence", proc.stderr)
        self.assertIn("Android", proc.stderr)
        _, repo, queue_file, profile = self._init("", {
            "id": "BUG-001", "title": "bug",
            "execution_plan": {"steps": [{"id": "E1", "status": "pending"}]},
        })
        proc = self._run_init(repo, queue_file, profile)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("etapa de bug", proc.stderr)
        # Unidade regular em convergence continua aceita.
        _, repo, queue_file, profile = self._init("", {
            "id": "US-002", "title": "regular", "platform": "ios"
        })
        proc = self._run_init(repo, queue_file, profile)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_by_platform_android_candidate_recusado_mesmo_com_fila_vazia(self):
        _, repo, queue_file, profile = self._init(
            'by_platform = { android = "android_candidate" }\n',
            empty=True,
        )
        proc = self._run_init(repo, queue_file, profile)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("android_candidate", proc.stderr)

    def test_resolve_profile_falha_fechado_em_convergence(self):
        _, repo, queue_file, profile = self._init(
            'by_platform = { android = "standard" }\n',
            {"id": "US-003", "title": "sem mapa", "platform": "ios"},
        )
        proc = self._run_init(repo, queue_file, profile)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("resolver o perfil", proc.stderr)

    def test_default_implicito_cai_para_budget_em_etapa_de_bug_e_android(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo = root / "repo"
        repo.mkdir()
        (repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n',
            encoding="utf-8",
        )
        queue_file = root / "queue.json"
        queue_file.write_text(
            json.dumps({
                "us": [{
                    "id": "BUG-001", "title": "bug",
                    "execution_plan": {"steps": [{"id": "E1", "status": "pending"}]},
                }],
            }),
            encoding="utf-8",
        )
        profile = root / "profile.json"
        profile.write_text(json.dumps({
            "harness": "opencode",
            "roles": {
                "implementer": {"model": "m", "effort": "high"},
                "reviewer": {"model": "m", "effort": "high"},
            },
        }), encoding="utf-8")
        proc = self._run_init(repo, queue_file, profile)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("budget", proc.stderr)
        st = sk_state.load_state(root / "runs" / "run1")
        self.assertEqual(st.get("review_mode_override"), "budget")


if __name__ == "__main__":
    unittest.main()
