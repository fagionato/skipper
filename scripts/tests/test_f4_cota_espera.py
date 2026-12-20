#!/usr/bin/env python3
"""F4: limite/cota no meio do passo viram espera classificada e retomada pelo reset."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import sk_quota as quota
import sk_sentinel as sentinel
import sk_state

CLAUDE_NATIVE = (
    "Agent terminated early due to an API error: You've hit your 5-hour limit "
    "· resets 4:40pm (America/Sao_Paulo) (error type rate_limit, HTTP 429, "
    "request id req_0000000000000000, model sent to the API: claude-sonnet-5-5)"
)
AGY_STDOUT = {
    "status": "ERROR",
    "response": "",
    "error": (
        "Individual quota reached. Please upgrade your subscription to increase "
        "your limits. Resets in 163h43m41s."
    ),
    "finished_reason": "error",
    "conversation_id": "conv-f4",
}
AGY_STDERR = (
    'AGY_ERROR: {"short_error":"RESOURCE_EXHAUSTED (code 429): quota exceeded",'
    '"status":"RESOURCE_EXHAUSTED","error_code":429,"retryable":true}'
)
EPOCH = 1800000000


def run_script(script, *args, env=None, cwd=SCRIPTS, input_text=None, timeout=30):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / script), *map(str, args)],
        cwd=str(cwd),
        env=env or {**os.environ, "SKIPPER_NOTIFY_DISABLED": "1"},
        input=input_text,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


class LimitClassifierTests(unittest.TestCase):
    def test_claude_native_signature_timezone_and_day_rollover(self):
        tz = ZoneInfo("America/Sao_Paulo")
        before = quota.classify_limit(
            CLAUDE_NATIVE, now=datetime(2026, 12, 19, 15, 0, tzinfo=tz)
        )
        self.assertEqual(before["kind"], "rate_limit")
        self.assertEqual(before["provider"], "claude")
        self.assertEqual(before["reset_at"], "2026-12-19T16:40:00-03:00")
        self.assertIn("You've hit your 5-hour limit", before["raw"])
        self.assertEqual(set(before), {"kind", "provider", "reset_at", "raw"})

        after = quota.classify_limit(
            CLAUDE_NATIVE, now=datetime(2026, 12, 19, 18, 0, tzinfo=tz)
        )
        self.assertEqual(after["reset_at"], "2026-12-20T16:40:00-03:00")

        exact = quota.classify_limit(
            CLAUDE_NATIVE, now=datetime(2026, 12, 19, 16, 40, tzinfo=tz)
        )
        self.assertEqual(exact["reset_at"], "2026-12-20T16:40:00-03:00")

    def test_antigravity_quota_stdout_relative_reset_and_stderr(self):
        result = quota.classify_limit(AGY_STDOUT, now=EPOCH, timezone="UTC")
        expected = datetime.fromtimestamp(
            EPOCH + 163 * 3600 + 43 * 60 + 41, timezone.utc
        ).isoformat(timespec="seconds")
        self.assertEqual(
            result,
            {
                "kind": "quota",
                "provider": "antigravity",
                "reset_at": expected,
                "raw": AGY_STDOUT["error"],
            },
        )

        stderr = quota.classify_limit(AGY_STDERR, now=EPOCH)
        self.assertEqual(stderr["kind"], "quota")
        self.assertEqual(stderr["provider"], "antigravity")
        self.assertIsNone(stderr["reset_at"])
        self.assertIn("RESOURCE_EXHAUSTED", stderr["raw"])

        combined = quota.classify_limit([AGY_STDERR, AGY_STDOUT], now=EPOCH, timezone="UTC")
        self.assertEqual(combined["reset_at"], expected)
        self.assertEqual(combined["kind"], "quota")

        as_text = quota.classify_limit(json.dumps(AGY_STDOUT), now=EPOCH, timezone="UTC")
        self.assertEqual(as_text["reset_at"], expected)

    def test_opencode_codex_and_dsh_signatures_reuse_quota_shapes(self):
        opencode = {
            "type": "error",
            "sessionID": "ses_test",
            "error": {
                "type": "provider.quota",
                "message": "Upstream request failed: Insufficient account funds",
                "status": 402,
            },
        }
        result = quota.classify_limit(opencode)
        self.assertEqual(result["kind"], "quota")
        self.assertEqual(result["provider"], "opencode")
        self.assertIsNone(result["reset_at"])
        self.assertIn("Insufficient account funds", result["raw"])

        rate = quota.classify_limit(
            {
                "type": "error",
                "sessionID": "ses_test",
                "error": {
                    "type": "provider.rate_limit",
                    "message": "Rate limit exceeded",
                    "status": 429,
                    "resets_at": EPOCH + 3600,
                },
            },
            timezone="UTC",
        )
        self.assertEqual(rate["kind"], "rate_limit")
        self.assertEqual(rate["provider"], "opencode")
        self.assertEqual(
            rate["reset_at"],
            datetime.fromtimestamp(EPOCH + 3600, timezone.utc).isoformat(timespec="seconds"),
        )

        tz = ZoneInfo("America/Sao_Paulo")
        codex = quota.classify_limit(
            {
                "type": "turn.failed",
                "error": {
                    "message": (
                        "You've hit your usage limit. Try again at 4:40pm "
                        "(America/Sao_Paulo)."
                    )
                },
            },
            now=datetime(2026, 12, 19, 15, 0, tzinfo=tz),
        )
        self.assertEqual(codex["kind"], "rate_limit")
        self.assertEqual(codex["provider"], "codex")
        self.assertEqual(codex["reset_at"], "2026-12-19T16:40:00-03:00")

        dsh = quota.classify_limit(
            {
                "type": "final",
                "reason": {
                    "kind": "failed",
                    "message": "RESOURCE_EXHAUSTED (code 429)",
                },
            },
            provider="dsh",
        )
        self.assertEqual(dsh["kind"], "rate_limit")
        self.assertEqual(dsh["provider"], "dsh")
        self.assertIsNone(dsh["reset_at"])

    def test_other_errors_and_invalid_inputs_return_none(self):
        for value in (
            None,
            "",
            "  ",
            123,
            "erro qualquer sem assinatura",
            {"type": "turn.failed", "error": {"message": "Invalid value"}},
            {"status": "ERROR", "error": "modelo desconhecido"},
            "[]",
            b"\xff\xfe",
        ):
            with self.subTest(value=value):
                self.assertIsNone(quota.classify_limit(value))

    def test_loose_quota_and_429_texts_are_false_positives(self):
        examples = (
            "error: test failed with exit code 429 ms elapsed",
            "AssertionError in quota check: expected 90 got 80",
            "Updated docs for quota handling and rate_limit classification.",
            'AGY_ERROR: {"short_error":"NOT_FOUND (code 404): model not found",'
            '"status":"NOT_FOUND","error_code":404}',
            "Failed to load antigravity runner config: permission denied",
        )
        for text in examples:
            with self.subTest(text=text):
                self.assertIsNone(quota.classify_limit(text))
                self.assertIsNone(quota.classify_limit(text, provider="antigravity"))

    def test_required_limit_signatures_and_structured_429(self):
        for text in (
            "quota reached",
            "quota exceeded",
            "quota exhausted",
            "individual quota",
            "insufficient_quota",
            "provider.quota",
        ):
            with self.subTest(text=text):
                result = quota.classify_limit(text)
                self.assertEqual(result["kind"], "quota")
                self.assertIn(result["provider"], ("unknown", "opencode", "antigravity"))
        self.assertEqual(
            quota.classify_limit("rate_limit exceeded")["kind"], "rate_limit"
        )
        self.assertEqual(
            quota.classify_limit("upstream HTTP 429")["kind"], "rate_limit"
        )
        structured = quota.classify_limit({"error": {"message": "x", "status": 429}})
        self.assertEqual(structured["kind"], "rate_limit")
        self.assertEqual(
            quota.classify_limit({"error": {"code": 429, "message": "x"}})["kind"],
            "rate_limit",
        )

    def test_relative_reset_with_conjunctions_sums_all_parts(self):
        tz = ZoneInfo("America/Sao_Paulo")
        now = datetime(2026, 12, 20, 17, 0, tzinfo=tz)
        result = quota.classify_limit(
            "rate_limit exceeded; resets in 2 hours and 30 minutes",
            now=now,
            timezone="America/Sao_Paulo",
        )
        self.assertEqual(result["kind"], "rate_limit")
        self.assertEqual(result["reset_at"], "2026-12-20T19:30:00-03:00")

    def test_inline_iso_reset_in_free_text(self):
        result = quota.classify_limit(
            "rate_limit exceeded; resets at 2026-12-20T16:40:00-03:00"
        )
        self.assertEqual(result["kind"], "rate_limit")
        self.assertEqual(result["reset_at"], "2026-12-20T16:40:00-03:00")
        naive = quota.classify_limit(
            "rate_limit exceeded; resets at 2026-12-20T16:40:00",
            timezone="America/Sao_Paulo",
        )
        self.assertEqual(naive["reset_at"], "2026-12-20T16:40:00-03:00")

    def test_invalid_explicit_timezone_fails_closed_for_reset(self):
        result = quota.classify_limit(AGY_STDOUT, now=EPOCH, timezone="Fuso/Nao/Existe")
        self.assertEqual(result["kind"], "quota")
        self.assertIsNone(result["reset_at"])

    def test_cli_classify_reads_file_without_state_or_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            agy_file = Path(tmp) / "agy.json"
            agy_file.write_text(json.dumps(AGY_STDOUT), encoding="utf-8")
            proc = run_script("sk_quota.py", "classify", "--file", agy_file)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual((out["kind"], out["provider"]), ("quota", "antigravity"))
            reset = datetime.fromisoformat(out["reset_at"])
            self.assertIsNotNone(reset.tzinfo)
            self.assertAlmostEqual(
                reset.timestamp(), time.time() + 163 * 3600 + 43 * 60 + 41, delta=60
            )

            claude_file = Path(tmp) / "claude.txt"
            claude_file.write_text(CLAUDE_NATIVE, encoding="utf-8")
            proc = run_script("sk_quota.py", "classify", "--file", claude_file)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            out = json.loads(proc.stdout)
            self.assertEqual((out["kind"], out["provider"]), ("rate_limit", "claude"))
            self.assertIsNotNone(datetime.fromisoformat(out["reset_at"]).tzinfo)


def base_state():
    heartbeat = int(time.time()) - 3600
    return {
        "schema": 1,
        "run_id": "run-f4",
        "status": "running",
        "queue": [{"id": "US-123", "title": "Unidade", "status": "in_progress"}],
        "scope": {"input": "teste"},
        "orchestrator": {"harness": "claude", "session_id": "ses-orch"},
        "profile": {
            "harness": "claude",
            "roles": {
                "implementer": {"model": "claude-sonnet-5-5", "effort": "high"}
            },
        },
        "last_heartbeat_epoch": heartbeat,
        "questions": [],
        "recovery": {
            "mode": "cron",
            "cron_id": "cron-1",
            "attempts": 0,
            "last_attempt_epoch": None,
            "heartbeat_seen": heartbeat,
            **sk_state.RECOVERY_DEFAULTS,
        },
        "quota": quota.initial_state(),
    }


class WaitLimitStateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.run_dir = self.base / "run"
        self.run_dir.mkdir()
        self.state = base_state()
        sk_state.save_state(self.run_dir, self.state)

    def save(self, state=None):
        sk_state.save_state(self.run_dir, state or sk_state.load_state(self.run_dir))

    def wait_limit(self, reset_at, *, kind="rate_limit", provider="claude", extra=()):
        args = [
            "wait-limit", "--run", self.run_dir, "--unit", "US-123",
            "--role", "implementer", "--provider", provider,
            "--reset-at", reset_at.isoformat(timespec="seconds"),
        ]
        if kind is not None:
            args += ["--kind", kind]
        args += list(extra)
        return run_script("sk_state.py", *args)

    def test_wait_limit_records_waiting_evidence_and_session(self):
        evidence = self.base / "evidence.json"
        evidence.write_text(
            json.dumps({
                "limit": {
                    "kind": "quota",
                    "provider": "opencode",
                    "reset_at": None,
                    "raw": "Individual quota reached",
                },
                "status": "failed",
            }),
            encoding="utf-8",
        )
        reset = datetime.now(timezone.utc) + timedelta(hours=2)
        proc = self.wait_limit(
            reset, kind=None, provider="opencode",
            extra=("--evidence", str(evidence), "--session", "ses-impl"),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual((out["action"], out["status"]), ("wait", "running"))
        state = sk_state.load_state(self.run_dir)
        self.assertEqual(state["status"], "running")
        self.assertEqual(state["profile"], self.state["profile"])
        waiting = state["waiting"]
        self.assertEqual(waiting["reason"], "quota_wait")
        self.assertEqual(waiting["kind"], "quota")
        self.assertEqual(waiting["provider"], "opencode")
        self.assertEqual(waiting["unit"], "US-123")
        self.assertEqual(waiting["role"], "implementer")
        self.assertEqual(waiting["reset_at"], reset.isoformat(timespec="seconds"))
        self.assertEqual(waiting["reset_at_epoch"], int(reset.timestamp()))
        self.assertEqual(waiting["session"], "ses-impl")
        self.assertEqual(waiting["evidence"]["status"], "failed")
        self.assertEqual(waiting["evidence_file"], str(evidence.resolve()))
        self.assertFalse(waiting["exceeded_cap"])
        self.assertEqual(waiting["questions"], [])
        log = (self.run_dir / "RUN_LOG.md").read_text(encoding="utf-8")
        self.assertIn("retomada automática pelo reset", log)

        status = run_script("sk_state.py", "status", "--run", self.run_dir)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("Espera por limite (quota_wait)", status.stdout)
        self.assertIn("opencode (quota)", status.stdout)
        self.assertIn("US-123/implementer", status.stdout)

    def test_wait_limit_infers_session_from_evidence_and_default_kind(self):
        evidence = self.base / "evidence.json"
        evidence.write_text(json.dumps({"sessionId": "ses-ev"}), encoding="utf-8")
        reset = datetime.now(timezone.utc) + timedelta(hours=2)
        proc = self.wait_limit(
            reset, kind=None, provider="antigravity",
            extra=("--evidence", str(evidence)),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        waiting = sk_state.load_state(self.run_dir)["waiting"]
        self.assertEqual(waiting["reason"], "quota_wait")
        self.assertEqual(waiting["kind"], "quota")
        self.assertEqual(waiting["session"], "ses-ev")

    def test_claim_skips_before_reset_and_resumes_same_step_after(self):
        reset = datetime.now(timezone.utc) + timedelta(hours=1)
        proc = self.wait_limit(
            reset, kind="rate_limit", provider="claude",
            extra=("--session", "ses-impl"),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        waiting = sk_state.load_state(self.run_dir)["waiting"]
        reset_epoch = int(waiting["reset_at_epoch"])
        before_reset = sk_state.load_state(self.run_dir)
        self.assertEqual(before_reset["profile"], self.state["profile"])

        with patch.object(
            sk_state.sk_quota, "check", side_effect=AssertionError("não consultar")
        ):
            skipped = sk_state.claim(self.run_dir, "cron-1", reset_epoch - 1)
        self.assertEqual((skipped["action"], skipped["reason"]), ("skip", "limit"))
        self.assertEqual(skipped["waiting"]["unit"], "US-123")
        saved = sk_state.load_state(self.run_dir)
        self.assertEqual(saved["waiting"], waiting)
        self.assertEqual(saved["recovery"]["attempts"], 0)
        self.assertIsNone(saved["recovery"]["last_attempt_epoch"])
        self.assertEqual(saved["profile"], self.state["profile"])

        continue_quota = {"action": "continue", "warnings": []}
        with patch.object(sk_state.sk_quota, "check", return_value=continue_quota):
            probe = sk_state.claim(
                self.run_dir, "cron-1", reset_epoch, quota_only=True
            )
        self.assertEqual(probe["action"], "continue")
        self.assertEqual(probe["limit"]["unit"], "US-123")
        self.assertIsNotNone(sk_state.load_state(self.run_dir)["waiting"])

        with patch.object(sk_state.sk_quota, "check", return_value=continue_quota):
            resumed = sk_state.claim(self.run_dir, "cron-1", reset_epoch)
        self.assertEqual(resumed["action"], "continue")
        self.assertEqual(resumed["attempt"], 0)
        limit = resumed["limit"]
        self.assertEqual(limit["reason"], "rate_limit")
        self.assertEqual(limit["provider"], "claude")
        self.assertEqual(limit["unit"], "US-123")
        self.assertEqual(limit["role"], "implementer")
        self.assertEqual(limit["session"], "ses-impl")
        self.assertEqual(limit["reset_at_epoch"], reset_epoch)
        saved = sk_state.load_state(self.run_dir)
        self.assertIsNone(saved["waiting"])
        self.assertEqual(saved["status"], "running")
        self.assertEqual(saved["profile"], self.state["profile"])
        self.assertEqual(saved["recovery"]["attempts"], 0)
        self.assertIsNone(saved["recovery"]["last_attempt_epoch"])
        log = (self.run_dir / "RUN_LOG.md").read_text(encoding="utf-8")
        self.assertIn("retomada automática por rate_limit de claude", log)

    def test_reset_beyond_cap_asks_author_and_respects_d5_d7(self):
        reset = datetime.now(timezone.utc) + timedelta(hours=48)
        proc = self.wait_limit(reset, kind="quota", provider="antigravity")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual((out["action"], out["status"]), ("ask", "waiting_user"))
        state = sk_state.load_state(self.run_dir)
        self.assertEqual(state["status"], "waiting_user")
        waiting = state["waiting"]
        self.assertEqual(waiting["reason"], "quota_wait")
        self.assertTrue(waiting["exceeded_cap"])
        self.assertEqual(len(waiting["questions"]), 1)
        self.assertIn("24h", waiting["questions"][0])
        self.assertEqual(state["questions"], [])

        stopped = sk_state.claim(self.run_dir, "cron-1", int(reset.timestamp()) + 1)
        self.assertEqual((stopped["action"], stopped["reason"]), ("stop", "waiting_user"))
        status = run_script("sk_state.py", "status", "--run", self.run_dir)
        self.assertIn("aguardando resposta do autor", status.stdout)

        answer = self.base / "answer.txt"
        answer.write_text("vou aguardar e reviso depois\n", encoding="utf-8")
        resumed = run_script("sk_state.py", "resume", "--run", self.run_dir,
                             "--answer-file", answer)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        state = sk_state.load_state(self.run_dir)
        self.assertEqual(state["status"], "running")
        self.assertIsNone(state["waiting"])
        history = state["resume_history"][-1]
        self.assertEqual(history["from_status"], "waiting_user")
        self.assertEqual(history["waiting"]["reason"], "quota_wait")
        self.assertNotIn("question_id", history)
        self.assertEqual(state["questions"], [])

        # Teto configurável: o mesmo reset de 48 h cabe com --max-wait-hours 100.
        proc = run_script(
            "sk_state.py", "wait-limit", "--run", self.run_dir, "--unit", "US-123",
            "--role", "implementer", "--provider", "antigravity",
            "--reset-at", reset.isoformat(timespec="seconds"), "--kind", "quota",
            "--max-wait-hours", "100",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual((out["action"], out["status"]), ("wait", "running"))
        state = sk_state.load_state(self.run_dir)
        self.assertFalse(state["waiting"]["exceeded_cap"])
        self.assertEqual(state["waiting"]["max_wait_hours"], 100.0)

        short = datetime.now(timezone.utc) + timedelta(hours=2)
        proc = run_script(
            "sk_state.py", "wait-limit", "--run", self.run_dir, "--unit", "US-123",
            "--role", "implementer", "--provider", "claude",
            "--reset-at", short.isoformat(timespec="seconds"), "--kind", "rate_limit",
            "--max-wait-hours", "1",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        state = sk_state.load_state(self.run_dir)
        self.assertEqual(state["status"], "waiting_user")
        self.assertTrue(state["waiting"]["exceeded_cap"])

    def test_wait_limit_fails_closed_on_invalid_input_or_wrong_status(self):
        cases = (
            ("2026-12-20T16:40:00", "rate_limit"),  # sem timezone
            ("não é ISO", "rate_limit"),
        )
        for raw, kind in cases:
            with self.subTest(reset=raw):
                proc = run_script(
                    "sk_state.py", "wait-limit", "--run", self.run_dir,
                    "--unit", "US-123", "--role", "implementer",
                    "--provider", "claude", "--reset-at", raw, "--kind", kind,
                )
                self.assertNotEqual(proc.returncode, 0)
                state = sk_state.load_state(self.run_dir)
                self.assertEqual(state["status"], "running")
                self.assertIsNone(state.get("waiting"))

        reset = datetime.now(timezone.utc) + timedelta(hours=1)
        proc = run_script(
            "sk_state.py", "wait-limit", "--run", self.run_dir, "--unit", "US-123",
            "--role", "implementer", "--provider", "claude",
            "--reset-at", reset.isoformat(timespec="seconds"),
            "--max-wait-hours", "0",
        )
        self.assertNotEqual(proc.returncode, 0)

        state = base_state()
        state["status"] = "waiting_user"
        state["waiting"] = {
            "reason": "question", "questions": ["?"], "checklist": [],
            "since": "2026-12-19T12:00:00-03:00",
        }
        sk_state.save_state(self.run_dir, state)
        proc = self.wait_limit(reset)
        self.assertNotEqual(proc.returncode, 0)
        saved = sk_state.load_state(self.run_dir)
        self.assertEqual(saved["waiting"]["reason"], "question")


def watchdog_fixture(base, waiting, post_exit=0):
    run = base / "run"
    run.mkdir()
    state = base_state()
    state["orchestrator"] = {"harness": "opencode", "session_id": "ses-orch"}
    state["recovery"] = None
    if waiting is not None:
        state["waiting"] = waiting
    sk_state.save_state(run, state)
    fake = base / "opencode"
    fake.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if "/api/experimental/usage/limits" in args:
    print(Path(os.environ["QUOTA_FIXTURE"]).read_text())
elif "/api/session/active" in args:
    print('{"data": {}}')
elif "post" in args:
    with open(os.environ["PROMPTS_LOG"], "a") as fh:
        fh.write("prompt\\n")
    print(os.environ.get("POST_OUTPUT", "{}"))
    sys.exit(int(os.environ.get("POST_EXIT", "0")))
else:
    print('{}')
""",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    fixture = base / "quota.json"
    fixture.write_text(
        json.dumps({
            "data": {
                "go": {
                    "rolling": {"percent": 10, "resetsAt": (time.time() + 3600) * 1000},
                    "weekly": {"percent": 20, "resetsAt": (time.time() + 3600) * 1000},
                }
            }
        }),
        encoding="utf-8",
    )
    prompts = base / "prompts.log"
    env = {
        **os.environ,
        "PATH": str(base) + os.pathsep + os.environ["PATH"],
        "QUOTA_FIXTURE": str(fixture),
        "PROMPTS_LOG": str(prompts),
        "POST_EXIT": str(post_exit),
        "POST_OUTPUT": "erro simulado" if post_exit else "{}",
    }
    return run, env, prompts


def limit_waiting(reset_epoch=None):
    waiting = {
        "reason": "rate_limit",
        "kind": "rate_limit",
        "provider": "claude",
        "unit": "US-123",
        "role": "implementer",
        "reset_at": "2026-12-20T16:40:00-03:00",
        "since": "2026-12-19T12:00:00-03:00",
        "session": "ses-impl",
        "questions": [],
        "checklist": [],
    }
    if reset_epoch is not None:
        waiting["reset_at_epoch"] = reset_epoch
    return waiting


class LimitSentinelAndWatchdogTests(unittest.TestCase):
    def test_sentinel_suppresses_stall_during_limit_wait_and_alerts_after_wake(self):
        old = EPOCH - 20000
        during = {
            "status": "running",
            "waiting": {"reason": "rate_limit", "reset_at_epoch": EPOCH + 5000},
        }
        self.assertIsNone(sentinel.assess(during, old, EPOCH, 3600))
        expired = {
            "status": "running",
            "waiting": {"reason": "rate_limit", "reset_at_epoch": EPOCH - 601},
        }
        self.assertEqual(
            sentinel.assess(expired, old, EPOCH, 3600), "limit_wake_missed"
        )
        self.assertEqual(
            sentinel.stagnation_since(expired, old, "limit_wake_missed"), EPOCH - 1
        )

    def test_watchdog_does_not_inject_before_limit_reset_and_clears_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            run = base / "run"
            run.mkdir()
            state = base_state()
            state["orchestrator"] = {"harness": "opencode", "session_id": "ses-orch"}
            state["recovery"] = None
            state["waiting"] = {
                "reason": "rate_limit",
                "kind": "rate_limit",
                "provider": "claude",
                "unit": "US-123",
                "role": "implementer",
                "reset_at": "2026-12-20T16:40:00-03:00",
                "reset_at_epoch": int(time.time()) + 3600,
                "since": "2026-12-19T12:00:00-03:00",
                "questions": [],
                "checklist": [],
            }
            sk_state.save_state(run, state)
            fake = base / "opencode"
            fake.write_text(
                """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if "/api/experimental/usage/limits" in args:
    print(Path(os.environ["QUOTA_FIXTURE"]).read_text())
elif "/api/session/active" in args:
    print('{"data": {}}')
elif "post" in args:
    with open(os.environ["PROMPTS_LOG"], "a") as fh:
        fh.write("prompt\\n")
    print('{}')
else:
    print('{}')
""",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            fixture = base / "quota.json"
            fixture.write_text(
                json.dumps({
                    "data": {
                        "go": {
                            "rolling": {"percent": 10, "resetsAt": (time.time() + 3600) * 1000},
                            "weekly": {"percent": 20, "resetsAt": (time.time() + 3600) * 1000},
                        }
                    }
                }),
                encoding="utf-8",
            )
            prompts = base / "prompts.log"
            env = {
                **os.environ,
                "PATH": str(base) + os.pathsep + os.environ["PATH"],
                "QUOTA_FIXTURE": str(fixture),
                "PROMPTS_LOG": str(prompts),
            }
            args = [
                "bash", str(SCRIPTS / "watchdog.sh"), str(run), "--once",
                "--stall", "0", "--cooldown", "0",
            ]
            first = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertFalse(prompts.exists())
            saved = sk_state.load_state(run)
            self.assertIn("waiting", saved)
            self.assertEqual(saved["waiting"]["reason"], "rate_limit")

            saved["waiting"]["reset_at_epoch"] = int(time.time()) - 10
            sk_state.save_state(run, saved)
            second = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(prompts.read_text(encoding="utf-8").splitlines(), ["prompt"])
            self.assertIsNone(sk_state.load_state(run)["waiting"])

    def test_watchdog_keeps_waiting_when_resume_post_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            waiting = limit_waiting(int(time.time()) - 10)
            run, env, prompts = watchdog_fixture(base, waiting, post_exit=1)
            proc = subprocess.run(
                [
                    "bash", str(SCRIPTS / "watchdog.sh"), str(run), "--once",
                    "--stall", "0", "--cooldown", "0",
                ],
                env=env, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(prompts.exists())
            saved = sk_state.load_state(run)
            self.assertEqual(saved["waiting"], waiting)
            log = (run / "watchdog.log").read_text(encoding="utf-8")
            self.assertIn("falha ao injetar retomada", log)
            self.assertNotIn("retomada automática pelo watchdog", log)

    def test_watchdog_fails_closed_without_valid_reset_at_epoch(self):
        for label, mutate in (
            ("ausente", lambda w: w.pop("reset_at_epoch", None)),
            ("inválido", lambda w: w.__setitem__("reset_at_epoch", "abc")),
            ("zero", lambda w: w.__setitem__("reset_at_epoch", 0)),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                waiting = limit_waiting(int(time.time()) - 10)
                mutate(waiting)
                run, env, prompts = watchdog_fixture(base, waiting)
                proc = subprocess.run(
                    [
                        "bash", str(SCRIPTS / "watchdog.sh"), str(run), "--once",
                        "--stall", "0", "--cooldown", "0",
                    ],
                    env=env, capture_output=True, text=True, timeout=20,
                )
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(prompts.exists())
                saved = sk_state.load_state(run)
                self.assertEqual(saved["waiting"], waiting)
                log = (run / "watchdog.log").read_text(encoding="utf-8")
                self.assertIn("fail closed (invalid_limit)", log)


if __name__ == "__main__":
    unittest.main()
