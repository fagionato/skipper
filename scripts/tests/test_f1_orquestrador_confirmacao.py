#!/usr/bin/env python3
"""F1: D6 (orquestrador = sessão), D5 (confirmação do continuar) e D7 (rodada extra)."""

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

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import sk_metrics  # noqa: E402
import sk_profiles  # noqa: E402
import sk_state  # noqa: E402


def run_script(name, *args, env=None):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / name), *[str(arg) for arg in args]],
        capture_output=True,
        text=True,
        env=env or dict(os.environ, SKIPPER_NOTIFY_DISABLED="1"),
    )


def sk_state_call(*args):
    return run_script("sk_state.py", *args)


def split_confirmation(stdout):
    """Separa o texto humano do bloco JSON final de `confirm-resume`."""
    marker = stdout.rindex("\n{\n")
    text = stdout[:marker]
    payload = json.loads(stdout[marker + 1:])
    return text, payload


class OrchestratorStateTests(unittest.TestCase):
    def init_run(self, tmp, *extra, run_id="run-f1"):
        root = Path(tmp) / "runs"
        canonical = Path(tmp) / "demo"
        canonical.mkdir(exist_ok=True)
        proc = sk_state_call(
            "init",
            "--root",
            root,
            "--run-id",
            run_id,
            "--scope",
            "teste f1",
            "--kind",
            "single",
            "--canonical",
            canonical,
            "--author-confirmation", "Confirmo (teste)", "--orchestrator-session",
            "ses-local",
            *extra,
        )
        return proc, canonical

    def test_init_requires_effort_and_records_it_in_state_and_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing, _ = self.init_run(tmp, "--model", "claude-sonnet-5-5")
            self.assertEqual(missing.returncode, 2)
            self.assertIn("--effort", missing.stderr)
            self.assertFalse((Path(tmp) / "runs" / "run-f1").exists())

            proc, _ = self.init_run(
                tmp,
                "--harness",
                "claude",
                "--model",
                "claude-sonnet-5-5",
                "--effort",
                "high",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run_dir = Path(proc.stdout.strip())
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(
                state["orchestrator"],
                {
                    "harness": "claude",
                    "session_id": "ses-local",
                    "model": "claude-sonnet-5-5",
                    "effort": "high",
                    "cwd": state["orchestrator"]["cwd"],
                },
            )
            log = (run_dir / "RUN_LOG.md").read_text(encoding="utf-8")
            self.assertIn("modelo: claude-sonnet-5-5", log)
            self.assertIn("esforço: high", log)

    def test_orchestrator_rewrites_logs_from_to_and_old_run_without_effort_reads(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-antigo"
            run_dir.mkdir()
            sk_state.save_state(
                run_dir,
                {
                    "schema": 1,
                    "run_id": "run-antigo",
                    "status": "running",
                    "orchestrator": {
                        "harness": "claude",
                        "session_id": "ses-old",
                        "model": "claude-opus-5-5",
                        "cwd": "/tmp/antigo",
                        "transcript_session": "transcricao-old",
                    },
                },
            )
            # Run antigo sem effort continua legível (status/get não quebram).
            status = sk_state_call("status", "--run", run_dir)
            self.assertEqual(status.returncode, 0, status.stderr)
            get = sk_state_call("get", "--run", run_dir, "orchestrator.model")
            self.assertEqual(get.returncode, 0, get.stderr)
            self.assertEqual(get.stdout.strip(), "claude-opus-5-5")

            proc = sk_state_call(
                "orchestrator",
                "--run",
                run_dir,
                "--harness",
                "claude",
                "--session",
                "ses-new",
                "--model",
                "claude-sonnet-5-5",
                "--effort",
                "high",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertTrue(out["changed"])
            self.assertEqual(out["orchestrator"]["effort"], "high")
            state = sk_state.load_state(run_dir)
            self.assertEqual(
                {
                    key: state["orchestrator"][key]
                    for key in ("harness", "session_id", "model", "effort", "cwd")
                },
                {
                    "harness": "claude",
                    "session_id": "ses-new",
                    "model": "claude-sonnet-5-5",
                    "effort": "high",
                    "cwd": "/tmp/antigo",
                },
            )
            self.assertEqual(state["orchestrator"]["transcript_session"], "transcricao-old")
            log = (run_dir / "RUN_LOG.md").read_text(encoding="utf-8")
            self.assertIn("de ", log)
            self.assertIn("→ para ", log)
            self.assertIn("modelo=claude-opus-5-5", log)
            self.assertIn("modelo=claude-sonnet-5-5", log)
            self.assertIn("esforço=high", log)

            # Entrada inválida não grava.
            before = (run_dir / "state.json").read_bytes()
            bad = sk_state_call(
                "orchestrator",
                "--run",
                run_dir,
                "--harness",
                "claude",
                "--session",
                "ses-x",
                "--model",
                "m",
                "--effort",
                "   ",
            )
            self.assertEqual(bad.returncode, 2)
            self.assertEqual((run_dir / "state.json").read_bytes(), before)

    def test_metrics_and_report_read_orchestrator_from_state_only(self):
        state = {
            "run_id": "run-metricas",
            "created_at": "2026-11-01T10:00:00+00:00",
            "status": "completed",
            "orchestrator": {
                "harness": "claude",
                "session_id": "ses-real",
                "model": "claude-sonnet-5-5",
                "effort": "high",
            },
            "profile": {
                "harness": "claude",
                "roles": {
                    "orchestrator": {
                        "model": "claude-opus-5-5",
                        "effort": "medium",
                    }
                },
            },
            "queue": [
                {
                    "id": "US-1",
                    "title": "x",
                    "status": "merged",
                    "rounds": {"review": 0, "fix": 0},
                    "agents": [],
                }
            ],
        }
        entry = sk_metrics.collect_orchestrator(
            state, state["queue"][0], None, None, None, None, None, None, []
        )
        self.assertEqual(
            (entry["model"], entry["effort"]),
            ("claude-sonnet-5-5", "high"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / "run-metricas"
            run.mkdir()
            (run / "state.json").write_text(json.dumps(state), encoding="utf-8")
            summary = sk_metrics.summarize_root(root)
            info = summary["runs"][0]
            self.assertEqual(info["orchestrator_model"], "claude-sonnet-5-5")
            self.assertEqual(info["orchestrator_effort"], "high")
            markdown = sk_metrics.render_summary_markdown(summary)
            self.assertIn("claude-sonnet-5-5 (high)", markdown)
            self.assertNotIn("claude-opus-5-5", markdown)

            # Run antigo sem effort: lê sem quebrar e effort fica None.
            old = root / "run-antigo"
            old.mkdir()
            (old / "state.json").write_text(
                json.dumps(
                    {
                        "status": "aborted",
                        "orchestrator": {
                            "harness": "opencode",
                            "model": "deepseek",
                        },
                        "queue": [],
                    }
                ),
                encoding="utf-8",
            )
            old_summary = sk_metrics.summarize_root(root)
            old_info = next(r for r in old_summary["runs"] if r["run"] == "run-antigo")
            self.assertEqual(old_info["orchestrator_model"], "deepseek")
            self.assertIsNone(old_info["orchestrator_effort"])

    def test_profiles_show_and_check_call_table_orchestrator_recommended(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sk_profiles.main(["show", "--harness", "claude"])
        self.assertEqual(code, 0, err.getvalue())
        shown = json.loads(out.getvalue())
        self.assertIn("recomendado", shown["orchestrator_note"])
        self.assertIn("state.orchestrator", shown["orchestrator_note"])

        result = sk_profiles.check_orchestrator(
            "claude", "claude-sonnet-5-5", "high"
        )
        self.assertEqual(result["status"], "warn")
        self.assertIn("recomendado", result["message"])
        ok = sk_profiles.check_orchestrator("claude", "claude-opus-5-5", "medium")
        self.assertEqual(ok["status"], "ok")
        self.assertIn("recomendado", ok["message"])


class ConfirmResumeTests(unittest.TestCase):
    def make_run(self, tmp, **extra):
        run_dir = Path(tmp) / "run-confirm"
        run_dir.mkdir()
        state = {
            "schema": 1,
            "run_id": "run-confirm",
            "status": "running",
            "scope": {"input": "fase 7", "kind": "phase", "us_ids": ["US-1", "US-2"]},
            "queue": [
                {"id": "US-1", "title": "Já entregue", "status": "merged"},
                {
                    "id": "US-2",
                    "title": "Unidade atual",
                    "status": "in_progress",
                    "worktree": "/wt/us-2",
                    "branch": "feat/us-2",
                    "pr": {"number": 12},
                },
            ],
            "current_us": "US-2",
            "profile": {
                "harness": "claude",
                "roles": {
                    "orchestrator": {
                        "model": "claude-opus-5-5",
                        "effort": "medium",
                    },
                    "implementer": {
                        "model": "opencode-go/deepseek-v4.1-flash",
                        "effort": "max",
                        "runner": "opencode",
                    },
                },
            },
            "orchestrator": {
                "harness": "claude",
                "session_id": "ses-real",
                "model": "claude-sonnet-5-5",
                "effort": "high",
                "cwd": "/tmp",
            },
            "decisions": [
                {"unit": "US-1", "question": "Usar X?", "answer": "Sim", "canonical": "SPEC"}
            ],
            "constraints": ["não usar rede"],
        }
        state.update(extra)
        sk_state.save_state(run_dir, state)
        return run_dir

    def test_confirm_resume_prints_text_and_json_writes_waiting_and_ok_via_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = self.make_run(tmp)
            proc = sk_state_call(
                "confirm-resume",
                "--run",
                run_dir,
                "--skipper-root",
                Path(tmp) / "skipper-inexistente",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            text, payload = split_confirmation(proc.stdout)
            for expected in (
                "US-2",
                "in_progress",
                "PR #12",
                "claude-sonnet-5-5",
                "high",
                "orchestrator: claude-opus-5-5 (medium) (recomendado)",
                "Usar X?",
                "não usar rede",
                "checkpoint",
            ):
                self.assertIn(expected, text)
            self.assertEqual(payload["remaining_queue"][0]["id"], "US-2")
            self.assertEqual(payload["remaining_queue"][0]["status"], "in_progress")
            self.assertEqual(payload["remaining_queue"][0]["pr"], 12)
            self.assertEqual(
                payload["roles"]["implementer"]["model"],
                "opencode-go/deepseek-v4.1-flash",
            )
            self.assertEqual(payload["roles"]["implementer"]["effort"], "max")
            self.assertNotIn(
                "implementer: opencode-go/deepseek-v4.1-flash (max) · runner opencode (recomendado)",
                text,
            )
            self.assertEqual(payload["orchestrator"]["model"], "claude-sonnet-5-5")
            self.assertEqual(payload["orchestrator"]["effort"], "high")
            self.assertEqual(payload["decisions"], [
                {"unit": "US-1", "question": "Usar X?", "answer": "Sim", "canonical": "SPEC"}
            ])
            self.assertEqual(payload["constraints"], ["não usar rede"])
            self.assertIn("US-2", payload["next_step"])

            state = sk_state.load_state(run_dir)
            self.assertEqual(state["status"], "waiting_user")
            self.assertEqual(state["waiting"]["reason"], "resume_confirm")
            self.assertTrue(state["waiting"]["questions"])
            self.assertIn("confirmação de retomada", (run_dir / "RUN_LOG.md").read_text(encoding="utf-8"))

            # Idempotente enquanto espera o OK: não altera o estado.
            before = (run_dir / "state.json").read_bytes()
            again = sk_state_call(
                "confirm-resume",
                "--run",
                run_dir,
                "--skipper-root",
                Path(tmp) / "skipper-inexistente",
            )
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertEqual((run_dir / "state.json").read_bytes(), before)

            # O OK volta pelo resume --answer-file normal.
            answer = Path(tmp) / "ok.txt"
            answer.write_text("confirmo", encoding="utf-8")
            resumed = sk_state_call("resume", "--run", run_dir, "--answer-file", answer)
            self.assertEqual(resumed.returncode, 0, resumed.stderr)
            state = sk_state.load_state(run_dir)
            self.assertEqual(state["status"], "running")
            self.assertIsNone(state.get("waiting"))
            history = state["resume_history"][-1]
            self.assertEqual(history["answer"], "confirmo")
            self.assertEqual(history["waiting"]["reason"], "resume_confirm")

    def test_confirm_resume_refuses_non_running_without_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            for status in ("waiting_user", "error", "completed", "aborted"):
                with self.subTest(status=status):
                    case = Path(tmp) / status
                    case.mkdir()
                    run_dir = self.make_run(
                        case,
                        status=status,
                        waiting={"reason": "question", "questions": ["?"]},
                    )
                    before = (run_dir / "state.json").read_bytes()
                    proc = sk_state_call(
                        "confirm-resume",
                        "--run",
                        run_dir,
                        "--skipper-root",
                        Path(tmp) / "skipper-inexistente",
                    )
                    self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                    self.assertEqual((run_dir / "state.json").read_bytes(), before)

    def test_claim_automatic_does_not_confirm_or_change_confirmed_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = self.make_run(
                tmp,
                recovery={
                    "mode": "cron",
                    "cron_id": "cron-1",
                    "session": "ses-real",
                    "attempts": 0,
                    "last_attempt_epoch": None,
                    "heartbeat_seen": 0,
                    "poll_seconds": 1800,
                    "stall_seconds": 120,
                    "cooldown_seconds": 300,
                    "max_attempts": 3,
                },
                last_heartbeat_epoch=0,
            )
            original = sk_state.load_state(run_dir)
            confirmed = {
                key: json.dumps(original.get(key), sort_keys=True)
                for key in ("orchestrator", "profile", "decisions", "constraints")
            }
            with (
                mock.patch.object(
                    sk_state.sk_quota,
                    "check",
                    return_value={"action": "continue", "warnings": []},
                ),
                mock.patch.object(sk_state, "notify"),
            ):
                result = sk_state.claim(run_dir, "cron-1", 1800000000)
            self.assertIn(result["action"], {"continue", "skip"})
            state = sk_state.load_state(run_dir)
            self.assertEqual(state["status"], "running")
            self.assertIsNone(state.get("waiting"))
            for key, value in confirmed.items():
                self.assertEqual(json.dumps(state.get(key), sort_keys=True), value)

            # Confirm-resume manual deixa waiting_user; claim automático para.
            proc = sk_state_call(
                "confirm-resume",
                "--run",
                run_dir,
                "--skipper-root",
                Path(tmp) / "skipper-inexistente",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            waiting_bytes = (run_dir / "state.json").read_bytes()
            result = sk_state.claim(run_dir, "cron-1", 1800000600)
            self.assertEqual((result["action"], result["reason"]), ("stop", "waiting_user"))
            self.assertEqual((run_dir / "state.json").read_bytes(), waiting_bytes)


class ReviewExtraQuestionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.root = root
        self.repo = root / "repo"
        self.repo.mkdir()
        (self.repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            "[delivery]\nreview_budget = 2\nreview_extra_with_author = true\n",
            encoding="utf-8",
        )
        self.run_dir = root / "run-revisao"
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
        self.reports = root / "reports"
        self.reports.mkdir()

    def ok(self, *args):
        proc = sk_state_call(*args)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def fails(self, *args):
        proc = sk_state_call(*args)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc

    def state(self):
        return sk_state.load_state(self.run_dir)

    def exhaust(self, round_no, reviewer):
        report = self.reports / f"r{round_no}.md"
        report.write_text(f"relatório {round_no}", encoding="utf-8")
        self.ok("review-begin", "--run", self.run_dir, "--unit", "US-001")
        self.ok(
            "review-bind",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--round",
            str(round_no),
            "--reviewer-id",
            reviewer,
        )
        self.ok(
            "review-complete",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--round",
            str(round_no),
            "--report",
            str(report),
            "--result",
            "changes",
        )

    def answer(self, text):
        path = self.root / f"answer-{len(list(self.root.glob('answer-*')))}.txt"
        path.write_text(text, encoding="utf-8")
        return path

    def ask(self, round_no=3, unit="US-001"):
        return self.ok(
            "ask-extra-round",
            "--run",
            self.run_dir,
            "--unit",
            unit,
            "--round",
            str(round_no),
        )

    def test_round3_requires_dedicated_question_and_continue_never_approves(self):
        # Resposta de resume_confirm (D5) não pode servir como aprovação de rodada extra.
        confirmation = sk_state_call(
            "confirm-resume",
            "--run",
            self.run_dir,
            "--skipper-root",
            self.root / "skipper-inexistente",
        )
        self.assertEqual(confirmation.returncode, 0, confirmation.stderr)
        _, confirmation_payload = split_confirmation(confirmation.stdout)
        self.assertEqual(confirmation_payload["action"], "confirm-resume")
        self.ok(
            "resume",
            "--run",
            self.run_dir,
            "--answer-file",
            self.answer("Autorizo a rodada extra 3"),
        )
        self.exhaust(1, "rev-1")
        self.exhaust(2, "rev-2")
        proc = self.fails(
            "review-begin",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--author-approved",
            "Autorizo a rodada extra 3",
        )
        self.assertIn("review_approval_required", proc.stderr)
        self.assertEqual(self.state()["status"], "running")
        self.assertIsNone(self.state().get("error"))

        # Abre pergunta dedicada: waiting review_extra + waiting_user com question_id.
        opened = self.ask(3)
        qid = opened["question_id"]
        state = self.state()
        self.assertEqual(state["status"], "waiting_user")
        self.assertEqual(state["waiting"]["reason"], "review_extra")
        self.assertEqual(state["waiting"]["question_id"], qid)
        question = next(q for q in state["questions"] if q["question_id"] == qid)
        self.assertEqual(
            (question["reason"], question["status"], question["unit"], question["round"]),
            ("review_extra", "waiting", "US-001", 3),
        )
        self.assertEqual(question["question_id"], qid)

        # Responde "continue": não aprova a rodada 3.
        self.ok(
            "resume",
            "--run",
            self.run_dir,
            "--answer-file",
            self.answer("continue"),
        )
        state = self.state()
        question = next(q for q in state["questions"] if q["question_id"] == qid)
        self.assertEqual((question["status"], question["answer"]), ("answered", "continue"))
        self.assertEqual(state["resume_history"][-1]["question_id"], qid)
        proc = self.fails(
            "review-begin",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--author-approved",
            "continue",
        )
        self.assertIn("review_approval_required", proc.stderr)
        self.assertEqual(self.state()["status"], "running")
        self.assertIsNone(self.state().get("error"))
        # Texto diferente da resposta gravada também não vale.
        self.fails(
            "review-begin",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--author-approved",
            "tudo bem",
        )

        # Nova pergunta com resposta explícita do autor libera e guarda question_id/resposta.
        reopened = self.ask(3)
        new_qid = reopened["question_id"]
        self.assertNotEqual(new_qid, qid)
        self.ok(
            "resume",
            "--run",
            self.run_dir,
            "--answer-file",
            self.answer("Autorizo a rodada extra 3"),
        )
        third = self.ok(
            "review-begin",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--author-approved",
            "Autorizo a rodada extra 3",
        )
        self.assertEqual((third["round"], third["extra_author_round"]), (3, True))
        self.assertEqual(third["author_approval_question_id"], new_qid)
        state = self.state()
        record = state["reviews"]["US-001"]["cycles"][0]["rounds"][2]
        self.assertEqual(record["author_approval"], "Autorizo a rodada extra 3")
        self.assertEqual(record["author_approval_question_id"], new_qid)
        self.assertEqual(record["question_id"], new_qid)
        question = next(q for q in state["questions"] if q["question_id"] == new_qid)
        self.assertEqual(question["status"], "answered")
        self.assertEqual(question["answer"], "Autorizo a rodada extra 3")

    def test_extra_round_approval_is_bound_to_review_cycle(self):
        # Pergunta/permissão do ciclo 1 respondida com texto literal.
        first = self.ask(3)
        self.assertEqual(first["cycle"], 1)
        self.ok(
            "resume",
            "--run",
            self.run_dir,
            "--answer-file",
            self.answer("Autorizo a rodada extra 3"),
        )
        state = self.state()
        q1 = next(q for q in state["questions"] if q["question_id"] == first["question_id"])
        self.assertEqual((q1["cycle"], q1["status"], q1["answer"]), (1, "answered", "Autorizo a rodada extra 3"))

        # Abre o ciclo 2 de revisão via failure/diagnóstico (resume --diagnosis-file).
        self.ok(
            "fail",
            "--run",
            self.run_dir,
            "--step",
            "review_limit",
            "--message",
            "novo ciclo",
            "--unit",
            "US-001",
        )
        answer = self.answer("segue no ciclo 2")
        diagnosis = self.root / "diagnosis-cycle2.json"
        diagnosis.write_text(
            json.dumps(
                {
                    "unit": "US-001",
                    "cause": "achado do ciclo 1",
                    "corrective_action": "revisar no ciclo 2",
                    "evidence": "relatório do ciclo 1",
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
        state = self.state()
        self.assertEqual(
            [cycle["cycle"] for cycle in state["reviews"]["US-001"]["cycles"]],
            [1, 2],
        )
        # Consome as duas rodadas normais do ciclo 2; a próxima é a extra (rodada 3).
        self.exhaust(1, "rev-c2-1")
        self.exhaust(2, "rev-c2-2")
        # A aprovação respondida no ciclo 1 não vale no ciclo 2, mesmo com o mesmo texto.
        proc = self.fails(
            "review-begin",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--author-approved",
            "Autorizo a rodada extra 3",
        )
        self.assertIn("review_approval_required", proc.stderr)
        self.assertIn("ciclo 2", proc.stderr)

        # Nova pergunta registra o ciclo 2 e libera a rodada 3 do ciclo 2.
        second = self.ask(3)
        self.assertEqual(second["cycle"], 2)
        q2 = next(q for q in self.state()["questions"] if q["question_id"] == second["question_id"])
        self.assertEqual((q2["cycle"], q2["status"]), (2, "waiting"))
        self.ok(
            "resume",
            "--run",
            self.run_dir,
            "--answer-file",
            self.answer("Autorizo a rodada extra 3"),
        )
        third = self.ok(
            "review-begin",
            "--run",
            self.run_dir,
            "--unit",
            "US-001",
            "--author-approved",
            "Autorizo a rodada extra 3",
        )
        self.assertEqual((third["round"], third["cycle"], third["extra_author_round"]), (3, 2, True))
        self.assertEqual(third["author_approval_question_id"], second["question_id"])

    def test_questions_are_protected_from_set_and_push(self):
        self.ask(3)
        before = (self.run_dir / "state.json").read_bytes()
        for argv in (
            ["set", "--run", self.run_dir, "questions", "[]"],
            ["push", "--run", self.run_dir, "questions", '{"question_id":"forjada"}'],
        ):
            proc = sk_state_call(*argv)
            self.assertNotEqual(proc.returncode, 0, proc.stdout)
            self.assertEqual((self.run_dir / "state.json").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
