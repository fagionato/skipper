#!/usr/bin/env python3
"""`sk_notify_events`: eventos por transição, ledger, deduplicação, pending e filtro."""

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
import sk_notify_events as ne  # noqa: E402
import sk_state  # noqa: E402

DEFAULT_CONFIG = {
    "queue": {"on_done": ""},
    "notify": {
        "project_label": "Demo",
        "telegram_thread_id": None,
        "events": list(ne.EVENTS),
    },
}
POST_MERGE_CONFIG = {
    "queue": {"on_done": "post_merge_docs_branch"},
    "notify": {
        "project_label": "Demo",
        "telegram_thread_id": None,
        "events": list(ne.EVENTS),
    },
}


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def make_state(**extra):
    state = {
        "schema": 1,
        "run_id": "run-notify",
        "status": "running",
        "project": {"id": "demo", "name": "Demo"},
        "queue": [
            {"id": "US-001", "title": "História", "kind": "story", "status": "in_progress"},
            {"id": "BUG-010", "title": "Defeito", "kind": "bug", "status": "in_progress"},
        ],
        "waiting": None,
        "error": None,
        "resume_history": [],
    }
    state.update(extra)
    return state


class FakeSender:
    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [])

    def __call__(self, run_dir, tag, message):
        self.calls.append((str(run_dir), tag, message))
        if self.results:
            result = self.results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        return True


def ledger(run_dir):
    path = Path(run_dir) / ne.LEDGER_FILENAME
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class EventMappingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name) / "run"
        self.run_dir.mkdir()

    def emit(self, state, old, new, sender, **context):
        ctx = {"run_dir": self.run_dir, "notifier": sender, "config": DEFAULT_CONFIG}
        ctx.update(context)
        return ne.emit(state, old, new, ctx)

    def test_needs_user_error_and_run_done_events(self):
        sender = FakeSender()

        state = make_state(waiting={"reason": "dúvida", "questions": ["qual?"]})
        self.emit(state, "running", "waiting_user", sender)
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(sender.calls[0][1], "aguardando você")
        self.assertIn("qual?", sender.calls[0][2])
        entries = ledger(self.run_dir)
        self.assertEqual([e["event"] for e in entries], ["needs_user"])
        self.assertEqual(entries[0]["status"], "confirmed")
        self.assertIsNone(entries[0]["unit"])

        state = make_state(error={"step": "gate", "message": "vermelho", "unit": "US-001", "at": "T"})
        self.emit(state, "running", "error", sender)
        self.assertEqual(sender.calls[-1][1], "erro")
        self.assertIn("vermelho", sender.calls[-1][2])

        state = make_state(status="completed", queue=[
            {"id": "US-001", "status": "merged"},
            {"id": "US-002", "status": "delivered"},
        ])
        self.emit(state, "running", "completed", sender)
        self.assertEqual(sender.calls[-1][1], "run concluído")
        self.assertIn("2/2", sender.calls[-1][2])
        self.assertEqual([e["event"] for e in ledger(self.run_dir)],
                         ["needs_user", "error", "run_done"])

    def test_unit_done_and_user_story_done_alias(self):
        sender = FakeSender()
        state = make_state()
        state["queue"][0]["status"] = "merged"
        state["queue"][0]["pr"] = {"number": 12, "state": "MERGED", "merged_at": "2026-01-01T00:00:00Z"}
        state["queue"][1]["status"] = "merged"
        self.emit(state, "in_progress", "merged", sender, unit="US-001", kind="story")
        self.emit(state, "in_progress", "merged", sender, unit="BUG-010", kind="bug")
        self.assertEqual([call[1] for call in sender.calls], ["US concluída", "unidade concluída"])
        self.assertIn("US-001", sender.calls[0][2])
        self.assertIn("PR #12", sender.calls[0][2])
        entries = ledger(self.run_dir)
        self.assertEqual([(e["event"], e["unit"]) for e in entries],
                         [("user_story_done", "US-001"), ("unit_done", "BUG-010")])

    def test_post_merge_docs_branch_waits_for_documentation_synced(self):
        sender = FakeSender()
        state = make_state()
        state["queue"][0].update(kind="story", status="implemented", documentation_synced=False)
        ctx = {"unit": "US-001", "kind": "story", "old_documentation_synced": False,
               "config": POST_MERGE_CONFIG}
        self.emit(state, "in_progress", "implemented", sender, **ctx)
        self.assertEqual(sender.calls, [])
        state["queue"][0].update(status="merged", documentation_synced=True)
        self.emit(state, "implemented", "merged", sender, **ctx)
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(ledger(self.run_dir)[0]["event"], "user_story_done")

    def test_events_filter_skips_unlisted_event(self):
        sender = FakeSender()
        config = {
            "queue": {"on_done": ""},
            "notify": {"project_label": "Demo", "telegram_thread_id": None,
                       "events": ["unit_done"]},
        }
        state = make_state(waiting={"reason": "duvida"})
        ne.emit(state, "running", "waiting_user",
                {"run_dir": self.run_dir, "notifier": sender, "config": config})
        state["queue"][1]["status"] = "merged"
        ne.emit(state, "in_progress", "merged",
                {"run_dir": self.run_dir, "notifier": sender, "config": config,
                 "unit": "BUG-010", "kind": "bug"})
        state["queue"][0]["status"] = "merged"
        ne.emit(state, "in_progress", "merged",
                {"run_dir": self.run_dir, "notifier": sender, "config": config,
                 "unit": "US-001", "kind": "story"})
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual([e["event"] for e in ledger(self.run_dir)], ["unit_done"])

    def test_same_transition_is_deduplicated_and_state_is_untouched(self):
        sender = FakeSender()
        state = make_state(status="waiting_user", waiting={"reason": "duvida", "questions": ["?"]})
        before = json.dumps(state, sort_keys=True)
        self.emit(state, "running", "waiting_user", sender)
        self.emit(state, "running", "waiting_user", sender)
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(json.dumps(state, sort_keys=True), before)
        entries = ledger(self.run_dir)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["status"], "confirmed")
        self.assertEqual(entries[0]["attempts"], 1)
        self.assertIn("needs_user|-|", entries[0]["key"])

    def test_pending_is_retried_on_next_transition_and_no_duplicate_confirmed(self):
        sender = FakeSender(results=[False, True, True])
        state = make_state(error={"step": "gate", "message": "falhou", "at": "1"})
        self.emit(state, "running", "error", sender)
        entries = ledger(self.run_dir)
        self.assertEqual(entries[0]["status"], "pending")
        self.assertEqual(len(sender.calls), 1)
        # Próxima transição reenvia o pending e processa o novo evento.
        state2 = make_state(status="completed")
        self.emit(state2, "error", "completed", sender)
        self.assertEqual(len(sender.calls), 3)  # retry do pending + novo evento
        entries = {e["event"]: e for e in ledger(self.run_dir)}
        self.assertEqual(entries["error"]["status"], "confirmed")
        self.assertEqual(entries["run_done"]["status"], "confirmed")
        # Mesma chave confirmada não reenvia.
        self.emit(state, "running", "error", sender)
        self.assertEqual(len(sender.calls), 3)

    def test_flush_retries_pending_and_reports(self):
        failing = FakeSender(results=[False])
        state = make_state(error={"step": "gate", "message": "falhou", "at": "1"})
        self.emit(state, "running", "error", failing)
        self.assertEqual(ledger(self.run_dir)[0]["status"], "pending")

        fixed = FakeSender()
        result = ne.flush(self.run_dir, state=state, notifier=fixed)
        self.assertEqual(result["retried"], 1)
        self.assertEqual(len(result["confirmed"]), 1)
        self.assertEqual(result["pending"], [])
        self.assertEqual(ledger(self.run_dir)[0]["status"], "confirmed")
        again = ne.flush(self.run_dir, state=state, notifier=fixed)
        self.assertEqual(again["retried"], 0)
        self.assertEqual(len(fixed.calls), 1)

    def test_flush_cli_does_not_touch_state(self):
        sender = FakeSender(results=[False])
        state = make_state(waiting={"reason": "duvida"})
        self.emit(state, "running", "waiting_user", sender)
        before = json.dumps(state, sort_keys=True)
        write_json(self.run_dir / "state.json", state)
        out = io.StringIO()
        with mock.patch.object(sk_state, "notify", return_value=True) as notify:
            with contextlib.redirect_stdout(out):
                code = ne.main(["flush", "--run", str(self.run_dir)])
        self.assertEqual(code, 0)
        self.assertTrue(notify.called)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["retried"], 1)
        self.assertEqual(ledger(self.run_dir)[0]["status"], "confirmed")
        self.assertEqual(json.dumps(state, sort_keys=True), before)

    def test_emit_unit_transition_via_sk_state_saves_ledger(self):
        state = make_state()
        sk_state.save_state(self.run_dir, state)
        before = sk_state.unit_snapshots(state)
        state["queue"][1]["status"] = "merged"
        state["queue"][1]["pr"] = {"number": 9, "state": "MERGED",
                                   "merged_at": "2026-01-01T00:00:00Z"}
        sk_state.save_state(self.run_dir, state)
        with mock.patch.object(sk_state, "notify", return_value=True) as notify:
            sk_state.emit_unit_transitions(self.run_dir, state, before)
        self.assertEqual(notify.call_count, 1)
        tag, message = notify.call_args.args[1], notify.call_args.args[2]
        self.assertEqual(tag, "unidade concluída")
        self.assertIn("BUG-010", message)
        self.assertEqual(ledger(self.run_dir)[0]["event"], "unit_done")

    def test_network_error_from_notifier_keeps_pending_without_raising(self):
        def boom(*_args):
            raise TimeoutError("rede lenta")

        state = make_state(waiting={"reason": "duvida"})
        before = json.dumps(state, sort_keys=True)
        results = self.emit(state, "running", "waiting_user", boom)
        self.assertEqual(results[0]["status"], "pending")
        self.assertIn("TimeoutError", results[0]["error"])
        self.assertEqual(json.dumps(state, sort_keys=True), before)
        self.assertEqual(ledger(self.run_dir)[0]["status"], "pending")


class StateIntegrationTests(unittest.TestCase):
    def test_fail_resume_and_set_status_trigger_events_without_failing_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            sk_state.save_state(run_dir, make_state(status="running"))
            sent = []

            def fake_notify(run_dir_, tag, message, require=False):
                sent.append((tag, message))
                return True

            with mock.patch.object(sk_state, "notify", side_effect=fake_notify):
                with contextlib.redirect_stdout(io.StringIO()):
                    sk_state.cmd_fail(type("A", (), {
                        "run": str(run_dir), "step": "gate", "message": "vermelho",
                        "unit": None, "evidence": None,
                    })())
                    answer = Path(tmp) / "answer.txt"
                    answer.write_text("resposta", encoding="utf-8")
                    sk_state.cmd_resume(type("A", (), {
                        "run": str(run_dir), "answer_file": str(answer),
                        "diagnosis_file": None,
                    })())
                    sk_state.cmd_set(type("A", (), {
                        "run": str(run_dir), "path": "status", "value": '"waiting_user"',
                    })())
                    sk_state.cmd_resume(type("A", (), {
                        "run": str(run_dir), "answer_file": str(answer),
                        "diagnosis_file": None,
                    })())
                    sk_state.cmd_set(type("A", (), {
                        "run": str(run_dir), "path": "status", "value": '"completed"',
                    })())
            tags = [tag for tag, _ in sent]
            self.assertEqual(tags, ["erro", "aguardando você", "run concluído"])
            events = [entry["event"] for entry in ledger(run_dir)]
            self.assertEqual(events, ["error", "needs_user", "run_done"])
            self.assertEqual(
                json.loads((run_dir / "state.json").read_text(encoding="utf-8"))["status"],
                "completed",
            )


class NetworkFailureTests(unittest.TestCase):
    def test_timeout_in_state_notify_does_not_break_command_and_stays_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            sk_state.save_state(run_dir, make_state(status="running"))
            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SKIPPER_NOTIFY_DISABLED", None)
                os.environ.pop("SKIPPER_NOTIFY_DRY_RUN", None)
                with mock.patch.object(
                    sk_state.subprocess,
                    "run",
                    side_effect=subprocess.TimeoutExpired("notify.sh", 10),
                ) as subproc:
                    with contextlib.redirect_stdout(io.StringIO()):
                        sk_state.cmd_fail(type("A", (), {
                            "run": str(run_dir), "step": "gate", "message": "falhou",
                            "unit": None, "evidence": None,
                        })())
            self.assertEqual(subproc.call_count, 1)
            self.assertLessEqual(subproc.call_args.kwargs.get("timeout"), 10)
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "error")
            entries = ledger(run_dir)
            self.assertEqual(entries[0]["event"], "error")
            self.assertEqual(entries[0]["status"], "pending")


if __name__ == "__main__":
    unittest.main()
