#!/usr/bin/env python3
"""Orçamento persistente de revisão (`sk_review.py` via `sk_state.py`)."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import sk_review  # noqa: E402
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

    def write_config(self, budget, extra, mode="budget"):
        (self.repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            "[delivery]\n"
            f'review_mode = "{mode}"\n'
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

    def approve_extra(self, unit="US-001", round_no=3, answer="autorizo a rodada extra", step=None):
        args = [
            "ask-extra-round",
            "--run",
            self.run_dir,
            "--unit",
            unit,
            "--round",
            str(round_no),
        ]
        if step:
            args += ["--step", step]
        opened = self.ok(*args)
        answer_file = self.root / f"answer-{opened['question_id']}.txt"
        answer_file.write_text(answer, encoding="utf-8")
        self.ok("resume", "--run", self.run_dir, "--answer-file", answer_file)
        return opened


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
        # Rodada extra sem aprovação literal recusa sem virar error (pergunta ao autor).
        proc = self.fails(
            "review-begin", "--run", self.run_dir, "--unit", "US-001"
        )
        self.assertIn("--author-approved", proc.stderr)
        state = self.state()
        self.assertEqual(state["status"], "running")
        self.assertIsNone(state.get("error"))
        self.assertEqual(len(state["reviews"]["US-001"]["cycles"][0]["rounds"]), 2)
        self.assertEqual(state["queue"][0]["rounds"]["review"], 2)
        # Com a pergunta dedicada review_extra respondida via resume, a rodada extra é
        # reservada usando o texto literal da resposta.
        question = self.approve_extra("US-001", 3, "autorizo a terceira")
        third = self.begin("US-001", "--author-approved", "autorizo a terceira")
        self.assertEqual(third["author_approval_question_id"], question["question_id"])
        self.assertEqual(third["round"], 3)
        self.assertTrue(third["extra_author_round"])
        self.bind(3, "rev-3")
        report3 = self.report("r3.md", "terceira")
        self.complete(3, report3, "changes")
        # Só depois de a rodada extra também ser gasta nasce o error/review_limit.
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
        state = self.state()
        self.assertEqual(state["status"], "error")
        self.assertEqual(state["error"]["step"], "review_limit")
        self.assertEqual(state["error"]["unit"], "US-001")
        self.assertEqual(state["error"]["evidence"]["budget"], 2)
        self.assertEqual(state["error"]["evidence"]["used"], 3)
        for field in ("step", "message", "unit", "evidence", "at"):
            self.assertIn(field, state["error"])
        # O run está em error; review-begin não rereserva sem resume/diagnóstico.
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
                    "evidence": "relatórios r1/r2/r3",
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
        # Ciclo novo tem orçamento integral de novo.
        new_cycle = self.begin()
        self.assertEqual((new_cycle["cycle"], new_cycle["round"]), (2, 1))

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
        self.assertIn("--author-approved", proc.stderr)
        # Falta de aprovação na extra não vira error; run segue running.
        state = self.state()
        self.assertEqual(state["status"], "running")
        self.assertIsNone(state.get("error"))
        self.approve_extra("US-001", 3, "autorizo")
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

    def test_diagnostico_aceita_evidence_json_e_inclui_chaves_extras_no_fingerprint(self):
        self.trigger_limit()
        base = {
            "unit": "US-001",
            "cause": "evidência estruturada",
            "corrective_action": "corrigir",
            "evidence": {"logs": ["a.log"], "checks": [{"nome": "x"}]},
            "severity": "major",
        }
        proc = self.resume("continuar", base)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        state = self.state()
        self.assertEqual(
            state["reviews"]["US-001"]["cycles"][-1]["diagnosis"]["evidence"],
            base["evidence"],
        )
        # Esgota o ciclo 2 e tenta o mesmo diagnóstico: repetido.
        self.exhaust_round(1, "rev-2", self.report("r2.md", "mudanças"))
        self.fails("review-begin", "--run", self.run_dir, "--unit", "US-001")
        repeated = self.resume("outra", base)
        self.assertNotEqual(repeated.returncode, 0)
        self.assertIn("repetido", repeated.stderr.lower())
        # Mudar só uma chave extra muda o fingerprint e é aceito.
        other = dict(base, severity="minor")
        proc = self.resume("nova", other)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(self.state()["reviews"]["US-001"]["diagnoses"]), 2)

    def test_diagnostico_recusa_evidence_booleana_numerica_ou_vazia(self):
        self.trigger_limit()
        base = {
            "unit": "US-001",
            "cause": "evidência inválida",
            "corrective_action": "corrigir",
            "evidence": "válida",
        }
        for bad in (False, True, 0, 1, 1.5, None, "", "   ", [], {}):
            with self.subTest(evidence=bad):
                proc = self.resume("continuar", dict(base, evidence=bad))
                self.assertNotEqual(proc.returncode, 0)
                self.assertEqual(self.state()["status"], "error")
        # Texto/list/dict não vazios seguem válidos.
        proc = self.resume("continuar", base)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class ReviewCancelTests(ReviewBase):
    def test_cancel_sem_revisor_devolve_orcamento_e_vinculado_consome(self):
        self.begin()
        result = self.ok(
            "review-cancel",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--round",
            "1",
            "--reason",
            "revisor não lançado",
        )
        self.assertFalse(result["consumed"])
        self.assertTrue(result["refunded"])
        state = self.state()
        self.assertEqual(state["reviews"]["US-001"]["cycles"][0]["rounds"], [])
        self.assertEqual(state["queue"][0]["rounds"]["review"], 0)
        self.assertEqual(
            state["reviews"]["US-001"]["cycles"][0]["cancelled"][0]["consumed"], False
        )
        again = self.begin()
        self.assertEqual(again["round"], 1)
        self.bind(1, "rev-1")
        result = self.ok(
            "review-cancel",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--round",
            "1",
        )
        self.assertTrue(result["consumed"])
        self.assertFalse(result["refunded"])
        state = self.state()
        record = state["reviews"]["US-001"]["cycles"][0]["rounds"][0]
        self.assertEqual((record["status"], record["consumed_budget"]), ("cancelled", True))
        self.assertEqual(state["queue"][0]["rounds"]["review"], 1)
        # A rodada vinculada consumiu o orçamento: a próxima é a rodada 2.
        next_round = self.begin()
        self.assertEqual(next_round["round"], 2)
        self.bind(2, "rev-2")


class AndroidRegularReviewTests(ReviewBase):
    def test_review_begin_bind_complete_funciona_para_android_sem_tocar_rounds_legado(self):
        state = self.state()
        state["queue"].append(
            {
                "id": "US-003",
                "title": "Android",
                "status": "pending",
                "platform": "android",
                "rounds": {"review": 2, "fix": 1},
            }
        )
        sk_state.save_state(self.run_dir, state)
        # rounds.review=2 legado não é lido como orçamento: rodada 1 nasce sem exigir aprovação.
        first = self.ok(
            "review-begin", "--run", self.run_dir, "--unit", "US-003"
        )
        self.assertEqual((first["round"], first["cycle"]), (1, 1))
        state = self.state()
        unit = next(u for u in state["queue"] if u["id"] == "US-003")
        self.assertEqual(unit["rounds"], {"review": 2, "fix": 1})
        entry = state["reviews"]["US-003"]
        self.assertEqual(entry["cycles"][0]["legacy_rounds"], 0)
        self.bind(1, "rev-android", unit="US-003")
        report = self.report("android-r1.md", "revisão regular android")
        self.complete(1, report, "changes", unit="US-003")
        state = self.state()
        unit = next(u for u in state["queue"] if u["id"] == "US-003")
        self.assertEqual(unit["rounds"], {"review": 2, "fix": 1})
        second = self.ok(
            "review-begin", "--run", self.run_dir, "--unit", "US-003"
        )
        self.assertEqual(second["round"], 2)
        # O orçamento de correção Android em sk_delivery não é alterado por review-*.
        import sk_delivery

        self.assertEqual(
            sk_delivery.round_approval(3, "aprovação do autor"), "aprovação do autor"
        )
        with self.assertRaises(sk_delivery.DeliveryError):
            sk_delivery.round_approval(3, None)

    def test_require_reserved_registra_launched_at_e_recusa_segundo_lancamento(self):
        self.begin()
        state = self.state()
        result = sk_review.require_reserved(
            state,
            "US-001",
            1,
            now="2026-12-16T10:00:00-03:00",
            pid=4321,
            runner="teste",
        )
        self.assertEqual(result["launched_at"], "2026-12-16T10:00:00-03:00")
        record = state["reviews"]["US-001"]["cycles"][0]["rounds"][0]
        self.assertEqual(record["launch_pid"], 4321)
        self.assertEqual(record["launch_runner"], "teste")
        with self.assertRaises(sk_review.ReviewError) as caught:
            sk_review.require_reserved(
                state,
                "US-001",
                1,
                now="2026-12-16T10:05:00-03:00",
                pid=9999,
                runner="teste",
            )
        self.assertEqual(caught.exception.check, "review_relaunch")
        self.assertIn("review-cancel", caught.exception.detail)
        self.assertIn("review-begin", caught.exception.detail)
        # Relançamento explícito: review-cancel (reserva sem vínculo) + novo review-begin.
        sk_state.save_state(self.run_dir, state)
        self.ok(
            "review-cancel", "--run", self.run_dir, "--unit", "US-001", "--round", "1"
        )
        again = self.begin()
        self.assertEqual((again["round"], again["cycle"]), (1, 1))
        state = self.state()
        relaunch = sk_review.require_reserved(
            state,
            "US-001",
            1,
            now="2026-12-16T10:10:00-03:00",
            pid=5555,
            runner="teste",
        )
        self.assertEqual(relaunch["launched_at"], "2026-12-16T10:10:00-03:00")


class StepBudgetMixin(ReviewBase):
    budget = 2
    extra = True

    def setUp(self):
        super().setUp()
        state = self.state()
        state["queue"].append(
            {
                "id": "BUG-224",
                "title": "Bug em etapas",
                "status": "pending",
                "rounds": {"review": 0, "fix": 0},
            }
        )
        sk_state.save_state(self.run_dir, state)
        plan = self.root / "plan.json"
        plan.write_text(
            json.dumps(
                [
                    {"id": "E1", "title": "Etapa 1", "briefing": "Critério 1"},
                    {"id": "E2", "title": "Etapa 2", "briefing": "Critério 2"},
                ]
            ),
            encoding="utf-8",
        )
        self.ok(
            "steps-plan", "--run", self.run_dir, "--unit", "BUG-224", "--file", plan
        )

    def step(self, action, step_id="E1", *extra, expect_ok=True):
        args = [
            "step",
            "--run",
            self.run_dir,
            "--unit",
            "BUG-224",
            "--step",
            step_id,
            "--action",
            action,
        ]
        if action == "start":
            args += ["--commit", "a" * 40]
        args += list(extra)
        proc = self.call(*args)
        if expect_ok:
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            return json.loads(proc.stdout) if proc.stdout.strip() else None
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def review(self, reviewer, step_id="E1", *extra, expect_ok=True, name=None):
        report = self.report(name or f"{step_id}-{reviewer}.md", f"relatório {reviewer}")
        args = [
            "--reviewer-id",
            reviewer,
            "--report",
            str(report),
            "--review-result",
            "changes",
        ] + list(extra)
        return self.step("review", step_id, *args, expect_ok=expect_ok)

    def bug(self):
        state = self.state()
        return next(u for u in state["queue"] if u["id"] == "BUG-224")


class StepBudgetExtraTests(StepBudgetMixin):
    budget = 2
    extra = True

    def test_step_usa_budget_do_adaptador_2_mais_extra_com_autor(self):
        self.step("start")
        self.review("rev-1")
        self.step("fix")
        self.review("rev-2")
        # Extra sem aprovação recusa sem error (pergunta ao autor).
        proc = self.step("fix", expect_ok=False)
        self.assertIn("--author-approved", proc.stderr)
        state = self.state()
        self.assertEqual(state["status"], "running")
        self.assertIsNone(state.get("error"))
        # Aprovação literal registrada na pergunta dedicada review_extra libera a rodada extra.
        self.approve_extra("BUG-224", 3, "autorizo a extra", step="E1")
        self.step("fix", "E1", "--author-approved", "autorizo a extra")
        self.review("rev-3")
        stage = self.bug()["execution_plan"]["steps"][0]
        self.assertEqual(stage["rounds"], {"review": 3, "fix": 2})
        self.assertEqual(stage["author_approval"], "autorizo a extra")
        entry = self.state()["reviews"]["BUG-224#E1"]
        self.assertEqual(len(entry["cycles"][0]["rounds"]), 3)
        self.assertEqual(
            [r["reviewer_id"] for r in entry["cycles"][0]["rounds"]],
            ["rev-1", "rev-2", "rev-3"],
        )
        # Outra etapa tem o próprio ciclo/orçamento.
        self.step("verify")
        self.step(
            "complete",
            "E1",
            "--commit",
            "b" * 40,
            "--evidence",
            "RUN_LOG",
            "--handoff",
            "CONTEXTO",
        )
        self.step("start", "E2")
        fresh = self.review("rev-4", "E2")
        self.assertIn("review", json.dumps(fresh).lower())
        self.assertIn("BUG-224#E2", self.state()["reviews"])
        # A etapa E2 também segue 2 + extra com aprovação, e a 4ª estoura.
        self.step("fix", "E2")
        self.review("rev-5", "E2")
        proc = self.step("fix", "E2", expect_ok=False)
        self.assertIn("--author-approved", proc.stderr)
        self.assertEqual(self.state()["status"], "running")
        self.approve_extra("BUG-224", 3, "autorizo a extra da E2", step="E2")
        self.step("fix", "E2", "--author-approved", "autorizo a extra da E2")
        self.review("rev-6", "E2")
        proc = self.step("fix", "E2", "--author-approved", "nova", expect_ok=False)
        self.assertIn("orçamento", proc.stderr)
        state = self.state()
        self.assertEqual(state["status"], "error")
        self.assertEqual(state["error"]["step"], "review_limit")
        self.assertEqual(state["error"]["unit"], "BUG-224#E2")
        # Resume com diagnóstico da chave unidade+etapa abre novo ciclo da etapa.
        answer = self.root / "answer.txt"
        answer.write_text("continuar", encoding="utf-8")
        diag = self.root / "diag.json"
        diag.write_text(
            json.dumps(
                {
                    "unit": "BUG-224#E2",
                    "cause": "etapa precisa de nova revisão",
                    "corrective_action": "corrigir e revisar",
                    "evidence": {"stage": "E2"},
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
            diag,
        )
        self.assertEqual(self.state()["status"], "running")
        self.assertEqual(
            len(self.state()["reviews"]["BUG-224#E2"]["cycles"]), 2
        )

    def test_revisor_reutilizado_na_etapa_e_recusado(self):
        self.step("start")
        self.review("rev-1")
        self.step("fix")
        before = (self.run_dir / "state.json").read_bytes()
        proc = self.review("rev-1", expect_ok=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(before, (self.run_dir / "state.json").read_bytes())
        self.review("rev-2")


class StepBudgetThreeNoExtraTests(StepBudgetMixin):
    budget = 3
    extra = False

    def test_step_budget_3_sem_extra_aceita_terceira_e_recusa_quarta_em_error(self):
        self.step("start")
        self.review("rev-1")
        self.step("fix")
        self.review("rev-2")
        self.step("fix")
        # Terceira sem aprovação é permitida no orçamento 3 sem extra.
        self.review("rev-3")
        proc = self.step("fix", expect_ok=False)
        self.assertIn("orçamento", proc.stderr)
        state = self.state()
        self.assertEqual(state["status"], "error")
        self.assertEqual(state["error"]["step"], "review_limit")
        self.assertEqual(state["error"]["unit"], "BUG-224#E1")
        self.assertEqual(state["error"]["evidence"]["budget"], 3)
        self.assertFalse(state["error"]["evidence"]["extra_with_author"])
        # Nunca há 3ª com aprovação quando extra desabilitado? A 3ª já foi normal;
        # a 4ª é recusada mesmo com aprovação.
        self.assertNotIn("author_approval", self.bug()["execution_plan"]["steps"][0])


if __name__ == "__main__":
    unittest.main()
