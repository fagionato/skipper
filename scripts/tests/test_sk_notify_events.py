#!/usr/bin/env python3
"""`sk_notify_events`: eventos por transição, ledger, deduplicação, pending e filtro."""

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
        with mock.patch.object(ne, "send_notification", return_value=True) as sender:
            with contextlib.redirect_stdout(out):
                code = ne.main(["flush", "--run", str(self.run_dir)])
        self.assertEqual(code, 0)
        self.assertTrue(sender.called)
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
            with mock.patch.object(
                ne, "send_notification",
                side_effect=lambda run_dir, tag, message: sk_state.notify(run_dir, tag, message),
            ):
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

            with mock.patch.object(ne, "send_notification", side_effect=fake_notify):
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


class ReviewFixesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.default_config = DEFAULT_CONFIG

    def test_disabled_and_dry_run_are_pending_with_explicit_error_and_never_call_notify(self):
        for index, env_name in enumerate(("SKIPPER_NOTIFY_DISABLED", "SKIPPER_NOTIFY_DRY_RUN")):
            with self.subTest(env=env_name):
                run_dir = self.root / f"run-{index}"
                run_dir.mkdir()
                state = make_state(waiting={"reason": "dúvida"})
                before = json.dumps(state, sort_keys=True)
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("SKIPPER_NOTIFY_DISABLED", None)
                    os.environ.pop("SKIPPER_NOTIFY_DRY_RUN", None)
                    os.environ[env_name] = "1"
                    with mock.patch.object(sk_state, "notify") as notify:
                        with mock.patch.object(sk_state.subprocess, "run") as subprocess_run:
                            results = ne.emit(
                                state, "running", "waiting_user",
                                {"run_dir": run_dir, "config": self.default_config},
                            )
                notify.assert_not_called()
                subprocess_run.assert_not_called()
                self.assertEqual(results[0]["status"], "pending")
                self.assertIn(env_name, results[0]["error"])
                entries = ledger(run_dir)
                self.assertEqual(entries[0]["status"], "pending")
                self.assertNotEqual(entries[0]["status"], "confirmed")
                self.assertIn(env_name, entries[0]["error"])
                self.assertEqual(json.dumps(state, sort_keys=True), before)

    def test_flush_dry_run_previews_without_touching_ledger_or_calling_sender(self):
        failing = FakeSender(results=[False])
        state = make_state(waiting={"reason": "dúvida"})
        ne.emit(state, "running", "waiting_user",
                {"run_dir": self.run_dir, "config": self.default_config, "notifier": failing})
        ledger_path = self.run_dir / ne.LEDGER_FILENAME
        before = ledger_path.read_bytes()
        out = io.StringIO()
        with mock.patch.object(ne, "send_notification", side_effect=AssertionError("não enviar")) as sender:
            with contextlib.redirect_stdout(out):
                code = ne.main(["flush", "--run", str(self.run_dir), "--dry-run"])
        self.assertEqual(code, 0)
        sender.assert_not_called()
        self.assertEqual(ledger_path.read_bytes(), before)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["would_retry"], 1)
        self.assertEqual(payload["retried"], 0)
        self.assertEqual(len(payload["pending"]), 1)

    def test_flush_with_dry_run_env_stays_pending_and_never_confirms(self):
        failing = FakeSender(results=[False])
        state = make_state(waiting={"reason": "dúvida"})
        ne.emit(state, "running", "waiting_user",
                {"run_dir": self.run_dir, "config": self.default_config, "notifier": failing})
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SKIPPER_NOTIFY_DISABLED", None)
            os.environ["SKIPPER_NOTIFY_DRY_RUN"] = "1"
            with mock.patch.object(sk_state, "notify") as notify:
                result = ne.flush(self.run_dir, state=state)
        notify.assert_not_called()
        self.assertEqual(result["retried"], 1)
        self.assertEqual(result["confirmed"], [])
        self.assertEqual(len(result["pending"]), 1)
        entry = ledger(self.run_dir)[0]
        self.assertEqual(entry["status"], "pending")
        self.assertIn("SKIPPER_NOTIFY_DRY_RUN", entry["error"])

    def test_ledger_write_fsyncs_and_survives_kill_between_attempts_without_resending_confirmed(self):
        fsync_dir = self.root / "run-fsync"
        fsync_dir.mkdir()
        with mock.patch.object(ne.os, "fsync", wraps=os.fsync) as fsync:
            ne._write_ledger(fsync_dir, {
                "k": {"key": "k", "event": "error", "status": "pending", "attempts": 0,
                      "at": "t", "tag": "erro", "message": "m"},
            })
        self.assertGreaterEqual(fsync.call_count, 1)

        failing = FakeSender(results=[False, False, False])
        error_state = make_state(error={"step": "gate", "message": "falhou", "at": "1"})
        ne.emit(error_state, "running", "error",
                {"run_dir": self.run_dir, "config": self.default_config, "notifier": failing})
        wait_state = make_state(waiting={"reason": "duvida"})
        ne.emit(wait_state, "running", "waiting_user",
                {"run_dir": self.run_dir, "config": self.default_config, "notifier": failing})
        keys = [entry["key"] for entry in ledger(self.run_dir)]
        self.assertEqual(len(keys), 2)

        class InterruptOnSecond:
            def __init__(self):
                self.calls = []

            def __call__(self, run_dir, tag, message):
                self.calls.append((tag, message))
                if len(self.calls) == 1:
                    return True
                raise KeyboardInterrupt("kill no meio do laço")

        killer = InterruptOnSecond()
        with self.assertRaises(KeyboardInterrupt):
            ne.flush(self.run_dir, state=wait_state, notifier=killer)
        entries = {entry["key"]: entry for entry in ledger(self.run_dir)}
        self.assertEqual(entries[keys[0]]["status"], "confirmed")
        self.assertEqual(entries[keys[1]]["status"], "pending")

        fixed = FakeSender()
        result = ne.flush(self.run_dir, state=wait_state, notifier=fixed)
        self.assertEqual(result["retried"], 1)
        self.assertEqual(len(fixed.calls), 1)
        self.assertNotIn(entries[keys[0]]["message"], fixed.calls[0][2])
        self.assertIn(entries[keys[1]]["message"], fixed.calls[0][2])
        entries = {entry["key"]: entry for entry in ledger(self.run_dir)}
        self.assertEqual(entries[keys[0]]["status"], "confirmed")
        self.assertEqual(entries[keys[1]]["status"], "confirmed")

    def test_pending_retry_cap_per_transition_keeps_rest_for_next_flush(self):
        state = make_state()
        state["queue"][0].update(status="merged", kind="story")
        failing = FakeSender(results=[False] * 100)
        for index in range(7):
            ne.emit(state, "in_progress", "merged", {
                "run_dir": self.run_dir, "config": self.default_config, "notifier": failing,
                "unit": "US-001", "kind": "story", "transition_id": f"t{index}",
            })
        self.assertEqual(sum(1 for e in ledger(self.run_dir) if e["status"] == "pending"), 7)
        success = FakeSender()
        ne.emit(state, "in_progress", "merged", {
            "run_dir": self.run_dir, "config": self.default_config, "notifier": success,
            "unit": "US-001", "kind": "story", "transition_id": "t-new",
        })
        # 5 pendings retomados + o evento novo; os outros 2 pendings ficam para depois.
        self.assertEqual(len(success.calls), 6)
        statuses = [e["status"] for e in ledger(self.run_dir)]
        self.assertEqual(statuses.count("confirmed"), 6)
        self.assertEqual(statuses.count("pending"), 2)
        remaining = FakeSender()
        result = ne.flush(self.run_dir, state=state, notifier=remaining)
        self.assertEqual(result["retried"], 2)
        self.assertEqual(len(remaining.calls), 2)
        self.assertTrue(all(e["status"] == "confirmed" for e in ledger(self.run_dir)))

    def test_default_sender_optout_uses_no_local_and_curl_timeout_below_subprocess(self):
        home = self.root / "home"
        run_dir = self.root / "run-send"
        run_dir.mkdir()
        state = make_state(waiting={"reason": "duvida"})
        write_json(run_dir / "state.json", state)
        write_json(home / ".config/secretaria/skipper-notify.json", {
            "telegram": {"chat_id": "42", "token_file": str(self.root / "token")},
            "local": {"enabled": True},
        })
        (self.root / "token").write_text("111:fromfile\n", encoding="utf-8")
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        curl_log = self.root / "curl.log"
        osa_log = self.root / "osa.log"
        curl = bin_dir / "curl"
        curl.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$CURL_LOG\"\nprintf '{\"ok\":true}'\n",
            encoding="utf-8",
        )
        curl.chmod(0o755)
        osascript = bin_dir / "osascript"
        osascript.write_text(
            "#!/bin/sh\nprintf '%s\\n' \"$@\" > \"$OSA_LOG\"\n",
            encoding="utf-8",
        )
        osascript.chmod(0o755)
        env = {
            "HOME": str(home),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "CURL_LOG": str(curl_log),
            "OSA_LOG": str(osa_log),
        }
        with mock.patch.dict(os.environ, env, clear=True):
            results = ne.emit(state, "running", "waiting_user",
                              {"run_dir": run_dir, "config": self.default_config})
        self.assertEqual(results[0]["status"], "confirmed")
        curl_args = curl_log.read_text(encoding="utf-8")
        self.assertIn("/sendMessage", curl_args)
        self.assertIn("--max-time", curl_args)
        self.assertIn("--max-time\n5", curl_args)
        self.assertIn("[Demo · skipper] aguardando você", curl_args)
        self.assertFalse(osa_log.exists())
        self.assertEqual(ledger(run_dir)[0]["status"], "confirmed")

    def test_state_locks_are_released_before_sending(self):
        from contextlib import contextmanager

        sent = []
        active = {"file": 0, "delivery": 0}
        original_file = sk_state.file_lock
        original_delivery = sk_state.delivery_lock

        @contextmanager
        def file_wrap(path):
            active["file"] += 1
            try:
                with original_file(path):
                    yield
            finally:
                active["file"] -= 1

        @contextmanager
        def delivery_wrap(path):
            active["delivery"] += 1
            try:
                with original_delivery(path):
                    yield
            finally:
                active["delivery"] -= 1

        def sender(run_dir, tag, message):
            sent.append((active["file"], active["delivery"], tag, message))
            return True

        sk_state.save_state(self.run_dir, make_state(status="running"))
        with (
            mock.patch.object(sk_state, "file_lock", file_wrap),
            mock.patch.object(sk_state, "delivery_lock", delivery_wrap),
            mock.patch.object(ne, "send_notification", side_effect=sender),
        ):
            with contextlib.redirect_stdout(io.StringIO()):
                sk_state.cmd_set(type("A", (), {
                    "run": str(self.run_dir), "path": "status",
                    "value": '"waiting_user"',
                })())
                sk_state.cmd_fail(type("A", (), {
                    "run": str(self.run_dir), "step": "gate",
                    "message": "falhou", "unit": None, "evidence": None,
                })())
        self.assertEqual(len(sent), 2)
        self.assertTrue(all(entry[0] == 0 and entry[1] == 0 for entry in sent), sent)

    def test_claim_watchdog_timeout_sends_only_error_event_with_step_in_message(self):
        recovery = {
            "mode": "cron", "cron_id": "cron-1", "attempts": 3, "max_attempts": 3,
            "stall_seconds": 120, "cooldown_seconds": 300,
            "last_attempt_epoch": 100, "heartbeat_seen": 0,
        }
        state = make_state(status="running", recovery=recovery, last_heartbeat_epoch=0)
        sk_state.save_state(self.run_dir, state)
        sent = []

        def sender(run_dir, tag, message):
            sent.append((tag, message))
            return True

        with (
            mock.patch.object(sk_state.sk_quota, "check",
                              return_value={"action": "continue", "warnings": []}),
            mock.patch.object(ne, "send_notification", side_effect=sender),
            mock.patch.object(sk_state, "notify", side_effect=AssertionError("manual duplicado")),
        ):
            result = sk_state.claim(self.run_dir, "cron-1", 1000000)
        self.assertEqual((result["action"], result["reason"]), ("stop", "resume_limit"))
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "erro")
        self.assertIn("watchdog_timeout", sent[0][1])
        self.assertEqual([e["event"] for e in ledger(self.run_dir)], ["error"])

    def test_write_ahead_persists_pending_inside_batch_and_own_batch_sends_once(self):
        run_dir = self.root / "run-wa"
        run_dir.mkdir()
        state = make_state(status="running")
        sk_state.save_state(run_dir, state)
        sent = []

        def sender(run_dir_, tag, message):
            sent.append((tag, message))
            return True

        with mock.patch.object(ne, "send_notification", side_effect=sender):
            with sk_state.notify_batch() as batch:
                old = sk_state.change_status(state, "waiting_user")
                state["waiting"] = {"reason": "write-ahead"}
                sk_state.save_state_with_transition(run_dir, state, old)
                inside = ledger(run_dir)
                self.assertEqual(len(inside), 1)
                self.assertEqual(inside[0]["event"], "needs_user")
                self.assertEqual(inside[0]["status"], "pending")
                self.assertEqual(sent, [])
                self.assertTrue(batch and batch[0]["staged_keys"])
        self.assertEqual(len(sent), 1)
        entries = ledger(run_dir)
        self.assertEqual(entries[0]["status"], "confirmed")
        self.assertEqual(entries[0]["attempts"], 1)

    def test_sigkill_inside_batch_after_save_leaves_pending_and_flush_sends_once(self):
        import signal as signal_module
        import time

        scripts = Path(__file__).resolve().parents[1]
        run_dir = self.root / "run-sigkill"
        run_dir.mkdir()
        state = make_state(status="running")
        sk_state.save_state(run_dir, state)
        ready = self.root / "kill.ready"
        child_code = (
            "import sys, time\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(scripts)!r})\n"
            "import sk_state\n"
            "run, ready = Path(sys.argv[1]), Path(sys.argv[2])\n"
            "state = sk_state.load_state(run)\n"
            "with sk_state.notify_batch():\n"
            "    old = sk_state.change_status(state, 'waiting_user')\n"
            "    state['waiting'] = {'reason': 'kill'}\n"
            "    sk_state.save_state_with_transition(run, state, old)\n"
            "    ready.write_text('ready', encoding='utf-8')\n"
            "    time.sleep(30)\n"
        )
        env = dict(os.environ)
        env["SKIPPER_NOTIFY_DISABLED"] = "1"
        proc = subprocess.Popen(
            [sys.executable, "-c", child_code, str(run_dir), str(ready)],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                time.sleep(0.02)
            self.assertTrue(ready.exists(), "filho não chegou ao batch")
            os.kill(proc.pid, signal_module.SIGKILL)
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        entries = ledger(run_dir)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["event"], "needs_user")
        self.assertEqual(entries[0]["status"], "pending")
        self.assertEqual(
            json.loads((run_dir / "state.json").read_text(encoding="utf-8"))["status"],
            "waiting_user",
        )
        sender = FakeSender()
        result = ne.flush(run_dir, notifier=sender)
        self.assertEqual(result["retried"], 1)
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(ledger(run_dir)[0]["status"], "confirmed")
        again = ne.flush(run_dir, notifier=sender)
        self.assertEqual(again["retried"], 0)
        self.assertEqual(len(sender.calls), 1)

    def test_cmd_set_e_cmd_push_emitem_transicoes_de_unidade_apos_salvar(self):
        repo = self.root / "repo-notify"
        repo.mkdir()
        (repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n',
            encoding="utf-8",
        )
        run_dir = self.root / "run-set"
        run_dir.mkdir()
        state = make_state(status="running")
        state["repo"] = {"canonical_dir": str(repo)}
        sk_state.save_state(run_dir, state)
        sender = FakeSender()

        with mock.patch.object(ne, "send_notification", side_effect=sender):
            sk_state.cmd_set(type("A", (), {
                "run": str(run_dir), "path": "queue.0.status", "value": '"merged"',
            })())
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(sender.calls[0][1], "US concluída")
        self.assertEqual(ledger(run_dir)[0]["event"], "user_story_done")

        # documentation_synced em post_merge_docs_branch também dispara via set.
        (repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            '[queue]\non_done = "post_merge_docs_branch"\n',
            encoding="utf-8",
        )
        run_docs = self.root / "run-docs"
        run_docs.mkdir()
        docs_state = make_state(status="running")
        docs_state["repo"] = {"canonical_dir": str(repo)}
        docs_state["queue"][0].update(status="merged", documentation_synced=False)
        sk_state.save_state(run_docs, docs_state)
        docs_sender = FakeSender()
        with mock.patch.object(ne, "send_notification", side_effect=docs_sender):
            sk_state.cmd_set(type("A", (), {
                "run": str(run_docs), "path": "queue.0.documentation_synced", "value": "true",
            })())
        self.assertEqual(len(docs_sender.calls), 1)
        self.assertEqual(docs_sender.calls[0][1], "US concluída")
        self.assertEqual(ledger(run_docs)[0]["event"], "user_story_done")

        # push também passa pelo snapshot/emit (unidade nova já merged).
        (repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n',
            encoding="utf-8",
        )
        run_push = self.root / "run-push"
        run_push.mkdir()
        push_state = make_state(status="running")
        push_state["repo"] = {"canonical_dir": str(repo)}
        push_state["queue"] = push_state["queue"][:1]
        sk_state.save_state(run_push, push_state)
        push_sender = FakeSender()
        with mock.patch.object(ne, "send_notification", side_effect=push_sender):
            sk_state.cmd_push(type("A", (), {
                "run": str(run_push), "path": "queue",
                "value": json.dumps({"id": "BUG-020", "title": "Novo bug",
                                     "kind": "bug", "status": "merged"}),
            })())
        self.assertEqual(len(push_sender.calls), 1)
        self.assertEqual(push_sender.calls[0][1], "unidade concluída")
        self.assertEqual(ledger(run_push)[0]["event"], "unit_done")

    def test_invalid_notify_config_logs_once_and_keeps_default_fallback(self):
        repo = self.root / "repo-invalid"
        repo.mkdir()
        (repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            "[notify]\ndesconhecido = 1\n",
            encoding="utf-8",
        )
        state = make_state(status="running")
        state["repo"] = {"canonical_dir": str(repo)}
        sender = FakeSender()
        ne.emit(state, "running", "error",
                {"run_dir": self.run_dir, "notifier": sender})
        ne.emit(state, "running", "waiting_user",
                {"run_dir": self.run_dir, "notifier": sender})
        log = (self.run_dir / "notify.log").read_text(encoding="utf-8")
        self.assertEqual(log.count("config: [notify] inválida:"), 1)
        self.assertIn("notify.desconhecido", log)
        self.assertEqual(len(sender.calls), 2)


class StepAndFailSafeTests(unittest.TestCase):
    def test_cmd_step_passes_through_emit_unit_transitions(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            state = make_state(status="running")
            state["queue"] = [{
                "id": "BUG-224", "title": "Bug", "kind": "bug", "status": "pending",
                "execution_plan": {
                    "current_step": None,
                    "steps": [{"id": "E1", "title": "Step", "briefing": "x",
                               "status": "pending", "entry_sha": None, "exit_sha": None,
                               "agents": [], "findings": [],
                               "rounds": {"review": 0, "fix": 0},
                               "evidence": None, "handoff": None}],
                },
            }]
            sk_state.save_state(run_dir, state)
            with mock.patch.object(sk_state, "emit_unit_transitions", return_value=0) as emit:
                with contextlib.redirect_stdout(io.StringIO()):
                    sk_state.cmd_step(type("A", (), {
                        "run": str(run_dir), "unit": "BUG-224", "step": "E1",
                        "action": "start", "commit": "a" * 40,
                    })())
            self.assertEqual(emit.call_count, 1)
            args = emit.call_args.args
            self.assertEqual(args[0], run_dir.resolve())
            self.assertEqual(args[1]["queue"][0]["status"], "in_progress")
            self.assertEqual(args[2]["BUG-224"]["status"], "pending")

    def test_tests_package_sets_fail_safe_env_by_default_and_allows_optout(self):
        scripts = Path(__file__).resolve().parents[1]
        base_env = {key: value for key, value in os.environ.items()
                    if key != "SKIPPER_NOTIFY_DISABLED"}
        code = (
            f"import sys, os; sys.path.insert(0, {str(scripts)!r}); "
            "import tests; print(os.environ.get('SKIPPER_NOTIFY_DISABLED'))"
        )
        proc = subprocess.run([sys.executable, "-c", code], env=base_env,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "1")

    def test_cada_arquivo_de_teste_importa_o_failsafe_e_execucao_direta_liga_a_env(self):
        scripts = Path(__file__).resolve().parents[1]
        tests_dir = scripts / "tests"
        for path in sorted(tests_dir.glob("test_*.py")):
            text = path.read_text(encoding="utf-8")
            self.assertTrue(
                "_failsafe" in text or "import tests" in text,
                f"{path.name} sem fail-safe para execução direta",
            )
        base_env = {key: value for key, value in os.environ.items()
                    if key != "SKIPPER_NOTIFY_DISABLED"}
        code = (
            "import os, runpy, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "runpy.run_path(sys.argv[2], run_name='failsafe_probe')\n"
            "print(os.environ.get('SKIPPER_NOTIFY_DISABLED'))\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code, str(tests_dir),
             str(tests_dir / "test_delivery_profiles.py")],
            env=base_env, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "1")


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
