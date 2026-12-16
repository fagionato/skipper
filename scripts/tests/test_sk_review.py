#!/usr/bin/env python3
"""Orçamento persistente de revisão (`sk_review.py` via `sk_state.py`)."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import sk_state  # noqa: E402


def run_script(name, *args, cwd=None):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / name), *[str(arg) for arg in args]],
        cwd=cwd,
        capture_output=True,
        text=True,
    )


class ReviewBase(unittest.TestCase):
    budget = 2
    extra = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.write_config(self.budget, self.extra)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        sk_state.save_state(
            self.run_dir,
            {
                "schema": 1,
                "run_id": "run-revisao",
                "status": "running",
                "queue": [
                    {"id": "US-001", "title": "Unidade", "status": "pending"},
                    {"id": "US-002", "title": "Outra", "status": "pending"},
                ],
                "repo": {"canonical_dir": str(self.repo)},
            },
        )
        self.reports = self.root / "reports"
        self.reports.mkdir()

    def write_config(self, budget, extra):
        (self.repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            "[delivery]\n"
            f"review_budget = {budget}\n"
            f"review_extra_with_author = {'true' if extra else 'false'}\n",
            encoding="utf-8",
        )

    def call(self, *args):
        return run_script("sk_state.py", *args)

    def ok(self, *args):
        proc = self.call(*args)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def fails(self, *args):
        proc = self.call(*args)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def state(self):
        return sk_state.load_state(self.run_dir)

    def report(self, name, text):
        path = self.reports / name
        path.write_text(text, encoding="utf-8")
        return path

    def begin(self, unit="US-001", *extra):
        return self.ok("review-begin", "--run", self.run_dir, "--unit", unit, *extra)

    def bind(self, round_no, reviewer, unit="US-001"):
        return self.ok(
            "review-bind",
            "--run",
            self.run_dir,
            "--unit",
            unit,
            "--round",
            str(round_no),
            "--reviewer-id",
            reviewer,
        )

    def complete(self, round_no, report_path, result, unit="US-001"):
        return self.ok(
            "review-complete",
            "--run",
            self.run_dir,
            "--unit",
            unit,
            "--round",
            str(round_no),
            "--report",
            str(report_path),
            "--result",
            result,
        )

    def exhaust_round(self, round_no, reviewer, report_path, result="changes"):
        self.begin()
        self.bind(round_no, reviewer)
        return self.complete(round_no, report_path, result)


class ReviewBudgetTests(ReviewBase):
    def test_reserva_antes_do_revisor_budget_2_e_extra_com_autor(self):
        first = self.begin()
        self.assertEqual((first["round"], first["cycle"], first["budget"]), (1, 1, 2))
        record = self.state()["reviews"]["US-001"]["cycles"][0]["rounds"][0]
        self.assertEqual(record["status"], "reserved")
        self.assertEqual(self.state()["queue"][0]["rounds"]["review"], 1)
        self.bind(1, "rev-1")
        self.assertEqual(
            self.state()["reviews"]["US-001"]["cycles"][0]["rounds"][0]["reviewer_id"],
            "rev-1",
        )
        report1 = self.report("r1.md", "primeira revisão")
        self.complete(1, report1, "changes")
        second = self.begin()
        self.assertEqual(second["round"], 2)
        self.bind(2, "rev-2")
        report2 = self.report("r2.md", "segunda revisão")
        self.complete(2, report2, "changes")
        # Terceira sem aprovação literal do autor estoura o orçamento.
        proc = self.fails(
            "review-begin", "--run", self.run_dir, "--unit", "US-001"
        )
        self.assertIn("orçamento", proc.stderr)
        state = self.state()
        self.assertEqual(state["status"], "error")
        self.assertEqual(state["error"]["step"], "review_limit")
        self.assertEqual(state["error"]["unit"], "US-001")
        self.assertEqual(state["error"]["evidence"]["budget"], 2)
        self.assertTrue(state["error"]["evidence"]["requires_author_approval"])
        for field in ("step", "message", "unit", "evidence", "at"):
            self.assertIn(field, state["error"])
        # O run está em error; review-begin não rereserva sem resume.
        self.fails("review-begin", "--run", self.run_dir, "--unit", "US-001")
        answer = self.root / "answer.txt"
        answer.write_text("continuar", encoding="utf-8")
        diagnosis = self.root / "diag.json"
        diagnosis.write_text(
            json.dumps(
                {
                    "unit": "US-001",
                    "cause": "terceira rodada ainda necessária",
                    "corrective_action": "revisar com autor",
                    "evidence": "relatórios r1/r2",
                }
            ),
            encoding="utf-8",
        )
        self.ok(
            "resume",
            "--run",
            self.run_dir,
            "--answer-file",
            answer,
            "--diagnosis-file",
            diagnosis,
        )
        # Ciclo novo: rodadas 1 e 2 normais; a 3ª exige aprovação literal do autor.
        self.begin()
        self.bind(1, "rev-3")
        self.complete(1, self.report("c2r1.md", "ciclo 2 rodada 1"), "changes")
        self.begin()
        self.bind(2, "rev-4")
        self.complete(2, self.report("c2r2.md", "ciclo 2 rodada 2"), "changes")
        third = self.begin("US-001", "--author-approved", "autorizo a terceira")
        self.assertEqual(third["round"], 3)
        self.assertTrue(third["extra_author_round"])
        self.bind(3, "rev-5")
        report3 = self.report("c2r3.md", "terceira")
        self.complete(3, report3, "changes")
        # Depois da rodada extra, a quarta estoura mesmo com aprovação.
        proc = self.fails(
            "review-begin",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--author-approved",
            "nova",
        )
        self.assertIn("orçamento", proc.stderr)
        self.assertEqual(self.state()["error"]["step"], "review_limit")

    def test_bind_exige_revisor_novo_e_rodada_aberta_unica(self):
        self.begin()
        self.bind(1, "rev-a")
        self.fails(
            "review-bind",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--round",
            "1",
            "--reviewer-id",
            "rev-a",
        )
        # Rodada ainda aberta impede nova reserva.
        self.fails("review-begin", "--run", self.run_dir, "--unit", "US-001")
        report = self.report("r.md", "ok")
        self.complete(1, report, "changes")
        self.begin()
        proc = self.fails(
            "review-bind",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--round",
            "2",
            "--reviewer-id",
            "rev-a",
        )
        self.assertIn("revisor", proc.stderr.lower())
        self.assertEqual(self.state()["reviews"]["US-001"]["cycles"][0]["rounds"][1]["status"], "reserved")
        self.bind(2, "rev-b")
        self.fails(
            "review-bind",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--round",
            "99",
            "--reviewer-id",
            "rev-c",
        )

    def test_complete_sha256_imutavel_e_idempotente(self):
        self.begin()
        report = self.report("r1.md", "relatório v1\n")
        self.fails(
            "review-complete",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--round",
            "1",
            "--report",
            report,
            "--result",
            "approved",
        )
        self.bind(1, "rev-1")
        digest = hashlib.sha256(report.read_bytes()).hexdigest()
        done = self.complete(1, report, "approved")
        self.assertEqual(done["report_sha256"], digest)
        self.assertFalse(done["already_completed"])
        record = self.state()["reviews"]["US-001"]["cycles"][0]["rounds"][0]
        self.assertEqual((record["result"], record["report_sha256"]), ("approved", digest))
        again = self.complete(1, report, "approved")
        self.assertTrue(again["already_completed"])
        # Segunda chamada diferente falha e não sobrescreve.
        other_report = self.report("r1b.md", "relatório v2")
        self.fails(
            "review-complete",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--round",
            "1",
            "--report",
            report,
            "--result",
            "changes",
        )
        self.fails(
            "review-complete",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--round",
            "1",
            "--report",
            other_report,
            "--result",
            "approved",
        )
        saved = self.state()["reviews"]["US-001"]["cycles"][0]["rounds"][0]
        self.assertEqual((saved["result"], saved["report_sha256"]), ("approved", digest))
        self.fails(
            "review-complete",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--round",
            "1",
            "--report",
            self.reports / "nao-existe.md",
            "--result",
            "approved",
        )
        empty = self.report("empty.md", "   \n")
        self.fails(
            "review-complete",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--round",
            "1",
            "--report",
            empty,
            "--result",
            "approved",
        )

    def test_legacy_rounds_countam_no_budget(self):
        state = self.state()
        state["queue"][0]["rounds"] = {"review": 2, "fix": 0}
        sk_state.save_state(self.run_dir, state)
        proc = self.fails("review-begin", "--run", self.run_dir, "--unit", "US-001")
        self.assertIn("orçamento", proc.stderr)
        self.assertEqual(self.state()["error"]["step"], "review_limit")
        state = self.state()
        state["status"] = "running"
        state["error"] = None
        sk_state.save_state(self.run_dir, state)
        third = self.begin("US-001", "--author-approved", "autorizo")
        self.assertEqual((third["round"], third["extra_author_round"]), (3, True))


class ReviewBudget3Tests(ReviewBase):
    budget = 3
    extra = False

    def test_budget_3_sem_extra_recusa_quarta_e_vira_error(self):
        report = self.report("r.md", "mudanças")
        for round_no, reviewer in ((1, "r1"), (2, "r2"), (3, "r3")):
            self.exhaust_round(round_no, reviewer, report)
        proc = self.fails(
            "review-begin",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--author-approved",
            "não libera extra",
        )
        self.assertIn("orçamento", proc.stderr)
        state = self.state()
        self.assertEqual(state["status"], "error")
        self.assertEqual(state["error"]["step"], "review_limit")
        self.assertEqual(state["error"]["evidence"]["budget"], 3)
        self.assertFalse(state["error"]["evidence"]["extra_with_author"])


class ReviewResumeDiagnosisTests(ReviewBase):
    budget = 1
    extra = False

    def trigger_limit(self):
        report = self.report("r.md", "mudanças")
        self.exhaust_round(1, "rev-1", report)
        self.fails("review-begin", "--run", self.run_dir, "--unit", "US-001")
        state = self.state()
        self.assertEqual((state["status"], state["error"]["step"]), ("error", "review_limit"))

    def resume(self, answer_text, diagnosis=None):
        answer = self.root / "answer.txt"
        answer.write_text(answer_text, encoding="utf-8")
        args = ["resume", "--run", self.run_dir, "--answer-file", answer]
        if diagnosis is not None:
            diag = self.root / "diagnosis.json"
            diag.write_text(json.dumps(diagnosis), encoding="utf-8")
            args += ["--diagnosis-file", diag]
        return self.call(*args)

    def test_resume_exige_resposta_real_e_diagnostico_novo(self):
        self.trigger_limit()
        good = {
            "unit": "US-001",
            "cause": "critério mal interpretado",
            "corrective_action": "corrigir o plano e revisar",
            "evidence": "relatório com achado X",
        }
        # resposta vazia mantém a espera
        empty = self.resume("   \n", good)
        self.assertNotEqual(empty.returncode, 0)
        self.assertEqual(self.state()["status"], "error")
        # sem diagnóstico não abre ciclo novo
        no_diag = self.resume("continuar")
        self.assertNotEqual(no_diag.returncode, 0)
        self.assertEqual(self.state()["status"], "error")
        # diagnóstico incompleto falha
        incomplete = dict(good)
        incomplete.pop("evidence")
        self.assertNotEqual(self.resume("continuar", incomplete).returncode, 0)
        self.assertEqual(self.state()["status"], "error")
        # diagnóstico de outra unidade falha
        wrong_unit = dict(good, unit="US-002")
        self.assertNotEqual(self.resume("continuar", wrong_unit).returncode, 0)
        self.assertEqual(self.state()["status"], "error")
        # diagnóstico válido retoma e abre novo ciclo
        proc = self.resume("continuar com plano corrigido", good)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual((out["status"], out["from_status"], out["review_cycle"]), ("running", "error", 2))
        state = self.state()
        self.assertEqual(state["status"], "running")
        self.assertIsNone(state["error"])
        self.assertEqual(len(state["reviews"]["US-001"]["cycles"]), 2)
        self.assertEqual(len(state["reviews"]["US-001"]["diagnoses"]), 1)
        history = state["resume_history"][-1]
        self.assertEqual(history["answer"], "continuar com plano corrigido")
        self.assertEqual(history["error"]["step"], "review_limit")
        self.assertEqual(history["diagnosis"], good)
        # Novo ciclo tem orçamento integral: rodada 1 do ciclo 2 é reservada.
        self.exhaust_round(1, "rev-2", self.report("r2.md", "mudanças"))
        self.fails("review-begin", "--run", self.run_dir, "--unit", "US-001")
        # Mesmo diagnóstico (mesmo fingerprint) é recusado.
        repeated = self.resume("outra resposta", good)
        self.assertNotEqual(repeated.returncode, 0)
        self.assertIn("repetido", repeated.stderr.lower())
        state = self.state()
        self.assertEqual(state["status"], "error")
        self.assertEqual(len(state["reviews"]["US-001"]["diagnoses"]), 1)
        # Diagnóstico diferente abre o terceiro ciclo.
        other = dict(good, cause="outra causa", corrective_action="outra ação")
        proc = self.resume("nova resposta", other)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        state = self.state()
        self.assertEqual(state["status"], "running")
        self.assertEqual(len(state["reviews"]["US-001"]["cycles"]), 3)
        self.assertEqual(len(state["reviews"]["US-001"]["diagnoses"]), 2)

    def test_waiting_user_resume_exige_answer_file_nao_vazia(self):
        state = self.state()
        state["status"] = "waiting_user"
        state["waiting"] = {"reason": "duvida", "questions": ["qual?"], "checklist": []}
        sk_state.save_state(self.run_dir, state)
        empty = self.root / "empty.txt"
        empty.write_text(" \n", encoding="utf-8")
        self.assertNotEqual(
            self.call(
                "resume", "--run", self.run_dir, "--answer-file", empty
            ).returncode,
            0,
        )
        self.assertEqual(self.state()["status"], "waiting_user")
        answer = self.root / "answer.txt"
        answer.write_text("resposta literal do autor", encoding="utf-8")
        proc = self.call("resume", "--run", self.run_dir, "--answer-file", answer)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        state = self.state()
        self.assertEqual(state["status"], "running")
        self.assertIsNone(state["waiting"])
        self.assertEqual(state["resume_history"][-1]["answer"], "resposta literal do autor")


if __name__ == "__main__":
    unittest.main()
