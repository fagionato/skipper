try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sk_codex_quota as hook
import sk_quota
import sk_state

SCRIPTS = Path(__file__).resolve().parents[1]


class CodexQuotaHookTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.run = self.root / "example"
        self.run.mkdir()
        self.state = {
            "status": "running",
            "project": {"id": "demo", "name": "Demo"},
            "orchestrator": {"harness": "codex", "session_id": "codex-thread"},
            "recovery": {"mode": "heartbeat", "automation_id": "auto", "session": "codex-thread"},
            "quota": {
                "paused": True,
                "heartbeat_schedule": {"wake_at": 120},
            },
        }
        sk_state.save_state(self.run, self.state)
        self.event = {
            "hook_event_name": "Stop",
            "session_id": "codex-thread",
            "last_assistant_message": f"O checkpoint está salvo.\n\n{hook.pause_message('Demo')}",
        }
        hook.arm(self.run, self.event["session_id"])
        self.ticket = sk_state.load_state(self.run)["recovery"]["quota_hook"]

    def test_hook_routes_only_the_armed_pause_in_the_matching_codex_thread(self):
        with patch.object(hook, "wait_for_release", return_value={"decision": "block"}) as wait:
            for fields in (
                {"session_id": "another-thread"},
                {"hook_event_name": "SubagentStop"},
                {"last_assistant_message": "Checkpoint salvo."},
            ):
                self.assertEqual(hook.handle_stop({**self.event, **fields}, self.root, 1000), {})
            wait.assert_not_called()
            # A later quota pause can also occur after a Stop continuation in the same turn.
            self.assertEqual(
                hook.handle_stop({**self.event, "stop_hook_active": True}, self.root, 1000),
                {"decision": "block"},
            )
            wait.assert_called_once_with(self.run, "codex-thread", self.ticket, 1000)

    def test_wait_checks_directly_until_both_windows_have_released(self):
        now = 0
        queries = []

        def sleep(seconds):
            nonlocal now
            self.assertGreater(seconds, 0)
            self.assertLessEqual(seconds, sk_quota.SLEEP_SLICE_SECONDS)
            now += seconds

        def check(run_dir):
            queries.append(now)
            state = sk_state.load_state(run_dir)
            if len(queries) == 1:
                state["quota"]["heartbeat_schedule"] = {"wake_at": 240}
                sk_state.save_state(run_dir, state)
                return {"action": "wait"}
            state["quota"] = {"paused": False}
            sk_state.save_state(run_dir, state)
            return {"action": "continue", "warnings": []}

        result = hook.wait_for_release(
            self.run, "codex-thread", self.ticket, 1000, check=check,
            clock=lambda: now, monotonic=lambda: now, sleep=sleep,
        )
        self.assertEqual(queries, [120, 240])
        self.assertEqual(result["decision"], "block")
        self.assertIn("heartbeat auto", result["reason"])
        self.assertEqual(hook.handle_stop(self.event, self.root, 1000), {})

    def test_pause_or_rearm_during_query_wins_over_release(self):
        for change in ({"mode": "manual"}, {"quota_hook": "replacement"}):
            with self.subTest(change=change):
                state = sk_state.load_state(self.run)
                state["recovery"]["quota_hook"] = self.ticket
                state["recovery"]["mode"] = "heartbeat"
                state["quota"]["paused"] = True
                sk_state.save_state(self.run, state)

                def check(run_dir):
                    state = sk_state.load_state(run_dir)
                    state["recovery"].update(change)
                    state["quota"]["paused"] = False
                    sk_state.save_state(run_dir, state)
                    return {"action": "continue", "warnings": []}

                self.assertEqual(
                    hook.wait_for_release(self.run, "codex-thread", self.ticket, 1000,
                                          check=check, clock=lambda: 120),
                    {},
                )

    def test_in_flight_heartbeat_never_checks_or_claims_during_hook_pause(self):
        with patch.object(sk_quota, "check") as check:
            for quota_only in (False, True):
                result = sk_state.claim(
                    self.run, "auto", 600, mode="heartbeat", quota_only=quota_only
                )
                self.assertEqual(result, {"action": "skip", "reason": "quota_hook"})
            check.assert_not_called()

    def test_heartbeat_already_querying_when_hook_is_armed_defers_to_hook(self):
        state = sk_state.load_state(self.run)
        del state["recovery"]["quota_hook"]
        sk_state.save_state(self.run, state)

        def check(run_dir, *, epoch):
            hook.arm(run_dir, "codex-thread")
            return {"action": "wait"}

        with patch.object(sk_quota, "check", side_effect=check):
            result = sk_state.claim(self.run, "auto", 600, mode="heartbeat")
        self.assertEqual(result, {"action": "skip", "reason": "quota_hook"})

    def test_arm_cli_prints_exact_pause_message_with_state_project_name(self):
        env = {
            **os.environ,
            "CODEX_THREAD_ID": "codex-thread",
            "SKIPPER_EXEC_ROOT": str(self.root),
        }
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "sk_codex_quota.py"),
             "arm", "--run", str(self.run)],
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            proc.stdout.strip(),
            "Aguardando a renovação da cota do Skipper (Demo).",
        )

    def test_arm_creates_schedule_for_run_paused_before_first_heartbeat_arm(self):
        state = sk_state.load_state(self.run)
        del state["quota"]["heartbeat_schedule"]
        sk_state.save_state(self.run, state)
        hook.arm(self.run, "codex-thread")
        self.assertEqual(
            sk_state.load_state(self.run)["quota"]["heartbeat_schedule"]["basis"], "backoff"
        )

    def test_arm_without_config_or_env_fails_closed(self):
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("SKIPPER_EXEC_ROOT", "ACHEI_EXEC_ROOT")
        }
        env["CODEX_THREAD_ID"] = "codex-thread"
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "sk_codex_quota.py"),
             "arm", "--run", str(self.run)],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn(".skipper.toml", proc.stderr)
        self.assertNotIn("Aguardando", proc.stdout)

    def test_hook_accepts_explicit_root_and_is_silent_without_adapter(self):
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("SKIPPER_EXEC_ROOT", "ACHEI_EXEC_ROOT")
        }
        event = {"hook_event_name": "Stop", "session_id": "another-thread",
                 "last_assistant_message": "x"}
        with_root = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "sk_codex_quota.py"),
             "hook", "--wait-seconds", "10", "--root", str(self.root)],
            cwd=self.root,
            env=env,
            input=json.dumps(event),
            capture_output=True,
            text=True,
        )
        self.assertEqual(with_root.returncode, 0, with_root.stderr)
        self.assertEqual(json.loads(with_root.stdout), {})
        no_root = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "sk_codex_quota.py"),
             "hook", "--wait-seconds", "10"],
            cwd=self.root,
            env=env,
            input=json.dumps(event),
            capture_output=True,
            text=True,
        )
        self.assertEqual((no_root.returncode, no_root.stdout, no_root.stderr), (0, "{}\n", ""))

    def test_handle_stop_matches_nfd_pause_message(self):
        state = sk_state.load_state(self.run)
        state["project"] = {"id": "demo", "name": "Projeto A\u00e7\u00e3o"}
        sk_state.save_state(self.run, state)
        nfd = unicodedata.normalize("NFD", hook.pause_message("Projeto A\u00e7\u00e3o"))
        self.event["last_assistant_message"] = f"Checkpoint salvo.\n\n{nfd}"
        with patch.object(hook, "wait_for_release", return_value={"decision": "block"}) as wait:
            self.assertEqual(hook.handle_stop(self.event, self.root, 1000),
                             {"decision": "block"})
        wait.assert_called_once_with(self.run, "codex-thread", self.ticket, 1000)

    def test_pause_message_and_state_project_name_collapse_line_breaks(self):
        self.assertEqual(
            hook.pause_message("Projeto\nQuebrado"),
            "Aguardando a renova\u00e7\u00e3o da cota do Skipper (Projeto Quebrado).",
        )
        state = sk_state.load_state(self.run)
        state["project"] = {"id": "demo", "name": "Projeto\nQuebrado"}
        sk_state.save_state(self.run, state)
        self.assertEqual(sk_state.project_name(state), "Projeto Quebrado")
        self.event["last_assistant_message"] = (
            "Checkpoint salvo.\n\n" + hook.pause_message("Projeto Quebrado")
        )
        with patch.object(hook, "wait_for_release", return_value={"decision": "block"}) as wait:
            self.assertEqual(hook.handle_stop(self.event, self.root, 1000),
                             {"decision": "block"})
        wait.assert_called_once_with(self.run, "codex-thread", self.ticket, 1000)

    def test_global_hook_is_silent_outside_a_skipper_project(self):
        env = {key: value for key, value in os.environ.items()
               if key not in ("SKIPPER_EXEC_ROOT", "ACHEI_EXEC_ROOT")}
        with tempfile.TemporaryDirectory() as outside:
            command = [sys.executable, "-B", str(SCRIPTS / "sk_codex_quota.py"),
                       "hook", "--wait-seconds", "5"]
            result = subprocess.run(
                command, cwd=outside, env=env, input=json.dumps(self.event),
                capture_output=True, text=True,
            )
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "{}\n", ""))
            # Evento maior que o buffer do pipe precisa ser consumido por inteiro.
            process = subprocess.Popen(
                command, cwd=outside, env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            with process:
                process.stdin.write(b"x" * (4 * 1024 * 1024))
                process.stdin.close()
                self.assertEqual(process.stdout.read(), b"{}\n")
            self.assertEqual(process.returncode, 0)
            # Adaptador presente porém inválido continua sendo erro.
            (Path(outside) / ".skipper.toml").write_text("[project\n", encoding="utf-8")
            result = subprocess.run(
                command, cwd=outside, env=env, input=json.dumps(self.event),
                capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("sk_codex_quota:", result.stderr)

    def test_project_hook_config_runs_the_command_for_an_unrelated_thread_as_noop(self):
        """Fixture congelada; reapontar para o arquivo publicado do hooks.json na S3."""
        repo = Path(__file__).resolve().parents[2]
        fixture = Path(__file__).resolve().parent / "fixtures" / "codex_hooks.json"
        config = json.loads(fixture.read_text())
        handler = config["hooks"]["Stop"][0]["hooks"][0]
        result = subprocess.run(
            ["sh", "-c", handler["command"]],
            cwd=repo,
            env={**os.environ, "SKIPPER_EXEC_ROOT": str(self.root)},
            input=json.dumps({**self.event, "session_id": "another-thread"}),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(result.stdout), {})
