#!/usr/bin/env python3
"""Regressão da pausa por cota; fixtures nativas, sem modelo, rede ou credenciais."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import sk_quota as quota
import sk_state

EPOCH = 1800000000


def native(provider, short=20, weekly=30, reset=EPOCH + 3600):
    if provider == "codex":
        return {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {"usedPercent": short, "resetsAt": reset},
                    "secondary": {"usedPercent": weekly, "resetsAt": reset + 604800},
                }
            }
        }
    if provider == "claude":
        return {
            "rate_limits": {
                "five_hour": {"used_percentage": short, "resets_at": reset},
                "seven_day": {"used_percentage": weekly, "resets_at": reset + 604800},
            }
        }
    if provider == "muse":
        return {
            "schemaVersion": 1,
            "allowance": {
                "window": {"usedPercent": short, "resetsAtMs": reset * 1000},
                "weekly": {"usedPercent": weekly, "resetsAtMs": (reset + 604800) * 1000},
            },
        }
    return {
        "data": {
            "go": {
                "rolling": {"percent": short, "resetsAt": reset * 1000},
                "weekly": {"percent": weekly, "resetsAt": (reset + 604800) * 1000},
            }
        }
    }


def muse_payload(short=15, weekly=24, reset=EPOCH + 3600, weekly_reset=None):
    return {
        "allowance": {
            "asOfMs": EPOCH * 1000,
            "source": "mint",
            "tier": "plano-privado",
            "window": {"usedPercent": short, "resetsAtMs": reset * 1000},
            "weekly": {
                "usedPercent": weekly,
                "resetsAtMs": (weekly_reset or reset + 604800) * 1000,
            },
        },
        "hint": None,
        "reason": None,
        "schemaVersion": 1,
    }


def state(harness="claude"):
    return {
        "status": "running",
        "queue": [{"id": "US-123", "step": "fix"}],
        "orchestrator": {"harness": harness, "session_id": "test-session"},
        "profile": {
            "roles": {
                "implementer": {
                    "model": "opencode-go/deepseek-v4.1-flash",
                    "runner": "opencode",
                }
            }
        },
        "last_heartbeat_epoch": EPOCH - 3600,
        "recovery": {
            "mode": "cron",
            "cron_id": "cron-1",
            "attempts": 3,
            "last_attempt_epoch": EPOCH - 900,
            "heartbeat_seen": EPOCH - 3600,
            **sk_state.RECOVERY_DEFAULTS,
        },
        "quota": quota.initial_state(),
    }

class HeartbeatScheduleTests(unittest.TestCase):
    def test_defer_until_after_last_blocking_window_with_retry_cadence(self):
        rows, _ = quota.normalize("codex", native("codex", short=94, weekly=96), EPOCH)
        opencode, _ = quota.normalize("opencode", native("opencode", short=93), EPOCH)
        evaluation = quota.evaluate({}, rows + opencode, [])
        schedule = quota.heartbeat_schedule(evaluation["blocked"], None, EPOCH)

        expected = EPOCH + 3600 + 604800 + quota.HEARTBEAT_RESET_GRACE_SECONDS
        self.assertEqual(schedule["wake_at"], expected)
        self.assertEqual(schedule["basis"], "reset")
        self.assertEqual(
            schedule["rrule"],
            f"DTSTART:20270122T090100Z\nRRULE:FREQ=MINUTELY;INTERVAL={quota.HEARTBEAT_RETRY_MINUTES};BYSECOND=0",
        )

    def test_missing_reset_reuses_pending_wake_and_backs_off_after_it(self):
        blocked = [{"resets_at": None}]
        schedule = quota.heartbeat_schedule(blocked, None, EPOCH)
        self.assertEqual(schedule["basis"], "backoff")
        self.assertEqual(schedule["wake_at"], EPOCH + quota.HEARTBEAT_RETRY_MINUTES * 60)
        self.assertEqual(quota.heartbeat_schedule(blocked, schedule, EPOCH + 60), schedule)

        for multiplier in (2, 4, 8):
            now = schedule["wake_at"]
            schedule = quota.heartbeat_schedule(blocked, schedule, now)
            expected = min(
                quota.HEARTBEAT_RETRY_MINUTES * multiplier, quota.HEARTBEAT_MAX_RETRY_MINUTES
            )
            self.assertEqual(schedule["retry_minutes"], expected)
            self.assertEqual(schedule["wake_at"], now + expected * 60)

    def test_heartbeat_schedule_backoff_is_15_30_60_then_saturates_at_60(self):
        blocked = [{"resets_at": None}]
        now, schedule = EPOCH, quota.heartbeat_schedule(blocked, None, EPOCH)
        observed = []
        for _ in range(4):
            observed.append((schedule["retry_minutes"], schedule["wake_at"] - now))
            now = schedule["wake_at"]
            schedule = quota.heartbeat_schedule(blocked, schedule, now)
        self.assertEqual(observed, [(15, 900), (30, 1800), (60, 3600), (60, 3600)])


class WindowTests(unittest.TestCase):
    def test_native_formats_guard_both_windows_and_convert_opencode_milliseconds(self):
        for provider in quota.PROVIDERS:
            with self.subTest(provider=provider):
                rows, warnings = quota.normalize(
                    provider, native(provider, weekly=95), EPOCH
                )
                self.assertFalse(warnings)
                self.assertEqual([r["window"] for r in rows], list(quota.WINDOWS))
                self.assertEqual(rows[0]["resets_at"], EPOCH + 3600)
                result = quota.evaluate({}, rows, warnings)
                self.assertEqual(result["action"], "wait")
                self.assertEqual(result["blocked"][0]["window"], "weekly")

    def test_codex_multi_bucket_does_not_fall_back_to_legacy_lower_usage(self):
        data = native("codex")
        data["rateLimits"] = {"primary": {"usedPercent": 0, "resetsAt": EPOCH + 99}}
        data["rateLimitsByLimitId"]["other"] = {
            "primary": {"usedPercent": 99, "resetsAt": EPOCH + 100},
            "secondary": None,
        }
        rows, warnings = quota.normalize("codex", data, EPOCH)
        self.assertTrue(warnings)
        self.assertEqual(quota.evaluate({}, rows, warnings)["action"], "wait")

    def test_missing_invalid_or_expired_window_is_unknown_not_zero(self):
        for bad in (None, True, "20", float("nan"), float("inf"), -1, 101):
            for provider in quota.PROVIDERS:
                with self.subTest(bad=bad, provider=provider):
                    rows, warnings = quota.normalize(
                        provider, native(provider, short=bad, weekly=99), EPOCH
                    )
                    self.assertEqual(len(rows), 1)
                    self.assertTrue(warnings)
                    self.assertEqual(
                        quota.evaluate({}, rows, warnings)["action"], "wait"
                    )
        rows, warnings = quota.normalize("codex", native("codex", reset=EPOCH), EPOCH)
        self.assertEqual([r["window"] for r in rows], ["weekly"])
        self.assertTrue(warnings)

    def test_threshold_is_strict_and_pause_requires_below_threshold_to_release(self):
        def evaluate(value, paused=False):
            rows, _ = quota.normalize("codex", native("codex", short=value), EPOCH)
            return quota.evaluate({"paused": paused}, rows, [])["action"]

        threshold = quota.THRESHOLD_PERCENT
        self.assertEqual(evaluate(threshold), "continue")
        self.assertEqual(evaluate(threshold + 0.01), "wait")
        self.assertEqual(evaluate(threshold, paused=True), "wait")
        self.assertEqual(evaluate(threshold - 0.01, paused=True), "continue")

    def test_unavailable_source_warns_even_when_releasing_a_pause(self):
        result = quota.evaluate({"paused": True}, [], ["opencode: indisponível"])
        self.assertEqual(result["action"], "continue")
        self.assertEqual(result["reason"], "unavailable")
        self.assertTrue(result["warnings"])


class StateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.run_dir = Path(self.temporary.name)
        self.save(state())

    def save(self, value):
        sk_state.save_state(self.run_dir, value)

    def collector(self, short=20, weekly=30, unavailable=None):
        def collect(run_dir, provider, run_state, epoch):
            if provider == unavailable:
                return [], [f"{provider}: indisponível"]
            return quota.normalize(provider, native(provider, short, weekly, reset=epoch + 3600), epoch)

        return collect

    def test_sources_include_external_implementer_on_each_harness(self):
        for harness in quota.PROVIDERS:
            self.assertEqual(
                quota.sources_for(state(harness)), sorted({harness, "opencode"})
            )

    def test_pause_resume_preserve_work_and_do_not_beat_or_change_running(self):
        original = sk_state.load_state(self.run_dir)
        first = quota.check(self.run_dir, self.collector(weekly=98), EPOCH)
        self.assertEqual(first["action"], "wait")
        persisted = sk_state.load_state(self.run_dir)
        self.assertTrue(persisted["quota"]["paused"])
        for key in ("queue", "status", "last_heartbeat_epoch", "recovery"):
            self.assertEqual(persisted[key], original[key])
        # Another process can release the persisted pause; short recovery alone is insufficient.
        self.assertEqual(
            quota.check(self.run_dir, self.collector(short=0, weekly=98), EPOCH)[
                "action"
            ],
            "wait",
        )
        self.assertEqual(
            quota.check(self.run_dir, self.collector(), EPOCH)["action"], "continue"
        )

    def test_check_accepts_run_dir_as_text_like_the_runners(self):
        # BUG-242: sk_opencode_runner/sk_codex_runner passam `args.run` (str) direto.
        result = quota.check(str(self.run_dir), self.collector(), EPOCH)
        self.assertEqual(result["action"], "continue")
        self.assertTrue((self.run_dir / ".quota.lock").exists())

    def test_unknown_claude_does_not_override_high_opencode(self):
        result = quota.check(
            self.run_dir, self.collector(weekly=99, unavailable="claude"), EPOCH
        )
        self.assertEqual(result["action"], "wait")
        self.assertTrue(result["warnings"])

    def test_stopped_or_manually_paused_run_never_queries_or_resumes(self):
        for status in ("waiting_user", "completed", "aborted", "running"):
            value = state()
            value["status"] = status
            value["recovery"]["mode"] = "manual"
            self.save(value)
            with patch.object(
                quota, "collect", side_effect=AssertionError("não consultar")
            ):
                result = quota.check(self.run_dir, collector=quota.collect, epoch=EPOCH)
            self.assertEqual(result["action"], "stop")

    def test_manual_pause_during_query_wins(self):
        def collect(*args):
            value = sk_state.load_state(self.run_dir)
            value["status"] = "waiting_user"
            self.save(value)
            return [], []

        self.assertEqual(quota.check(self.run_dir, collect, EPOCH)["action"], "stop")
        self.assertEqual(sk_state.load_state(self.run_dir)["status"], "waiting_user")

    def test_quota_wait_does_not_exhaust_cron_retries_and_recovery_resets_attempts(
        self,
    ):
        check = quota.check
        with patch.object(
            sk_state.sk_quota,
            "check",
            side_effect=lambda run, epoch: check(run, self.collector(weekly=95), epoch),
        ):
            for _ in range(5):
                result = sk_state.claim(self.run_dir, "cron-1", EPOCH)
                self.assertEqual(
                    (result["action"], result["reason"]), ("skip", "quota")
                )
        self.assertEqual(sk_state.load_state(self.run_dir)["recovery"]["attempts"], 3)
        with patch.object(
            sk_state.sk_quota,
            "check",
            side_effect=lambda run, epoch: check(run, self.collector(), epoch),
        ):
            result = sk_state.claim(self.run_dir, "cron-1", EPOCH + 1)
        self.assertEqual((result["action"], result["attempt"]), ("continue", 1))
        self.assertEqual(result["quota"]["action"], "continue")

    def test_invalid_cron_never_changes_quota(self):
        with patch.object(quota, "check", side_effect=AssertionError("não consultar")):
            result = sk_state.claim(self.run_dir, "wrong", EPOCH)
        self.assertEqual(result["reason"], "cron_mismatch")

    def test_heartbeat_quota_claim_defers_then_releases_without_reserving_attempt(self):
        data = sk_state.load_state(self.run_dir)
        data["orchestrator"]["harness"] = "codex"
        data["recovery"].update(mode="heartbeat", automation_id="heartbeat-1", attempts=0)
        sk_state.save_state(self.run_dir, data)
        check = quota.check
        with patch.object(
            quota, "check",
            side_effect=lambda run, epoch: check(run, self.collector(weekly=95), epoch),
        ):
            result = sk_state.claim(self.run_dir, "heartbeat-1", EPOCH, mode="heartbeat", quota_only=True)
        self.assertEqual(result["reason"], "quota")
        schedule = result["quota"]["heartbeat_schedule"]
        self.assertEqual(
            sk_state.load_state(self.run_dir)["quota"]["heartbeat_schedule"], schedule
        )

        with patch.object(
            quota, "check",
            side_effect=lambda run, epoch: check(run, self.collector(), epoch),
        ):
            result = sk_state.claim(
                self.run_dir, "heartbeat-1", schedule["wake_at"], mode="heartbeat", quota_only=True
            )
        self.assertEqual(result["action"], "continue")
        self.assertEqual(result["quota"]["reason"], "below_threshold")
        saved = sk_state.load_state(self.run_dir)
        self.assertNotIn("heartbeat_schedule", saved["quota"])
        self.assertEqual(saved["recovery"]["attempts"], 0)

    def test_other_process_can_release_quota_before_cron_claim(self):
        quota.check(self.run_dir, self.collector(weekly=98), EPOCH)
        quota.check(self.run_dir, self.collector(), EPOCH + 1)
        check = quota.check
        with patch.object(
            sk_state.sk_quota,
            "check",
            side_effect=lambda run, epoch: check(run, self.collector(), epoch),
        ):
            result = sk_state.claim(self.run_dir, "cron-1", EPOCH + 2)
        self.assertEqual((result["action"], result["attempt"]), ("continue", 1))

    def test_capture_discards_sensitive_fields_and_expired_short_keeps_weekly(self):
        data = native("claude", weekly=99, reset=EPOCH + 10)
        data.update(api_key="secret", transcript_path="private-transcript")
        quota.capture(self.run_dir, "claude", data, EPOCH)
        path = quota.sample_path(self.run_dir, "claude")
        self.assertNotIn("secret", path.read_text())
        self.assertNotIn("private-transcript", path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        rows, warnings = quota.read_sample(self.run_dir, "claude", EPOCH + 11)
        self.assertEqual([r["window"] for r in rows], ["weekly"])
        self.assertTrue(warnings)
        rows, warnings = quota.read_sample(
            self.run_dir, "claude", EPOCH + quota.SAMPLE_MAX_AGE_SECONDS + 1
        )
        self.assertFalse(rows)
        self.assertTrue(warnings)


class WatchdogTests(unittest.TestCase):
    def test_old_run_pauses_without_inference_or_timeout_then_resumes_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            run = base / "run"
            run.mkdir()
            data = state("opencode")
            data["recovery"] = None
            data["last_heartbeat_epoch"] = (
                0  # Would immediately exceed the old 24h timeout.
            )
            sk_state.save_state(run, data)
            script = base / "opencode"
            script.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
if "/api/experimental/usage/limits" in args:
    print(Path(os.environ["QUOTA_FIXTURE"]).read_text())
elif "/api/session/active" in args:
    print('{"data": {}}')
elif "post" in args:
    with open(os.environ["PROMPTS_LOG"], "a") as f: f.write("prompt\\n")
    print('{}')
else:
    print('{}')
""")
            script.chmod(0o755)
            fixture = base / "quota.json"
            prompts = base / "prompts"
            env = {
                **os.environ,
                "PATH": str(base) + os.pathsep + os.environ["PATH"],
                "QUOTA_FIXTURE": str(fixture),
                "PROMPTS_LOG": str(prompts),
            }
            args = [
                "bash",
                str(SCRIPTS / "watchdog.sh"),
                str(run),
                "--once",
                "--stall",
                "0",
                "--cooldown",
                "0",
            ]
            fixture.write_text(
                json.dumps(native("opencode", weekly=98, reset=time.time() + 3600))
            )
            first = subprocess.run(args, env=env, capture_output=True, timeout=20)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertFalse(prompts.exists())
            self.assertEqual(sk_state.load_state(run)["status"], "running")
            self.assertTrue(sk_state.load_state(run)["quota"]["paused"])
            fixture.write_text(json.dumps(native("opencode", reset=time.time() + 3600)))
            second = subprocess.run(args, env=env, capture_output=True, timeout=20)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(prompts.read_text().splitlines(), ["prompt"])
            self.assertEqual(sk_state.load_state(run)["status"], "running")


class CodexQueryTests(unittest.TestCase):
    def test_app_server_query_only_initializes_and_reads_limits(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            calls = directory / "calls.json"
            fake = directory / "codex"
            fake.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
methods = []
for line in sys.stdin:
    request = json.loads(line)
    methods.append(request["method"])
    Path(os.environ["METHODS_FILE"]).write_text(json.dumps(methods))
    if request["method"] == "initialize":
        print(json.dumps({"id": 1, "result": {}}), flush=True)
    elif request["method"] == "account/rateLimits/read":
        print(json.dumps({"id": 2, "result": {"rateLimits": {"primary": {"usedPercent": 95, "resetsAt": 1900000000}}}}), flush=True)
""")
            fake.chmod(0o755)
            with patch.dict(
                os.environ,
                {
                    "PATH": str(directory) + os.pathsep + os.environ["PATH"],
                    "METHODS_FILE": str(calls),
                },
            ):
                result = quota.codex_limits()
            self.assertEqual(result["rateLimits"]["primary"]["usedPercent"], 95)
            self.assertEqual(
                json.loads(calls.read_text()),
                ["initialize", "initialized", "account/rateLimits/read"],
            )


def iso(epoch):
    return time.strftime("%Y-%m-%dT%H:%M:%S.654Z", time.gmtime(epoch))


def usage(short=65, weekly=49, fable=66, reset=EPOCH + 3600, status="ok", short_reset=None):
    windows = [
        {"label": "5-hour limit", "percentUsed": short, "resetsAt": iso(short_reset or reset)},
        {"label": "Weekly \u00b7 all models", "percentUsed": weekly, "resetsAt": iso(reset + 86400)},
        {"label": "Weekly \u00b7 Fable", "percentUsed": fable, "resetsAt": iso(reset + 86400)},
    ]
    return {"status": status, "windows": windows}


class GetUsageTests(unittest.TestCase):
    def test_full_object_and_plan_only_are_equivalent(self):
        plan = usage()
        a = quota.normalize("claude", {"plan": plan, "context": {}}, EPOCH)
        b = quota.normalize("claude", plan, EPOCH)
        self.assertEqual(a, b)
        rows, warnings = a
        self.assertFalse(warnings)
        got = {(r["bucket"], r["window"]): r for r in rows}
        self.assertEqual(set(got), {("claude", "short"), ("claude", "weekly"), ("fable", "weekly")})
        self.assertEqual(got[("claude", "short")]["used_percent"], 65)
        self.assertEqual(got[("claude", "short")]["resets_at"], EPOCH + 3600 + 0.654)

    def test_model_weekly_filtered_by_run_models(self):
        rows, _ = quota.normalize("claude", usage(fable=99), EPOCH, ["claude-opus-5-5"])
        self.assertNotIn("fable", [r["bucket"] for r in rows])
        rows, _ = quota.normalize("claude", usage(fable=99), EPOCH, ["claude-fable-5"])
        self.assertIn("fable", [r["bucket"] for r in rows])
        rows, _ = quota.normalize("claude", usage(fable=99), EPOCH, None)
        self.assertIn("fable", [r["bucket"] for r in rows])

    def test_not_ok_or_empty_or_missing_short_is_unavailable(self):
        for bad in (usage(status="error"), {"status": "ok", "windows": []}, {"status": "ok"}):
            rows, warnings = quota.normalize("claude", bad, EPOCH)
            self.assertEqual(rows, [])
            self.assertTrue(warnings)
        no_short = usage()
        no_short["windows"] = no_short["windows"][1:]
        rows, warnings = quota.normalize("claude", no_short, EPOCH)
        self.assertIn("claude/claude/short: leitura indisponível", warnings)
        self.assertEqual(quota.evaluate({}, rows, warnings)["reason"], "unavailable")

    def test_reset_in_the_past_is_unavailable_not_zero(self):
        rows, warnings = quota.normalize("claude", usage(short_reset=EPOCH - 10), EPOCH)
        self.assertNotIn("short", [r["window"] for r in rows])
        self.assertIn("claude/claude/short: leitura indisponível", warnings)

    def test_unknown_label_is_ignored(self):
        plan = usage()
        plan["windows"].append({"label": "Extra", "percentUsed": 99, "resetsAt": iso(EPOCH + 9)})
        rows, warnings = quota.normalize("claude", plan, EPOCH)
        self.assertFalse(warnings)
        self.assertEqual(len(rows), 3)

    def test_rate_limits_format_still_works(self):
        rows, warnings = quota.normalize("claude", native("claude"), EPOCH)
        self.assertFalse(warnings)
        self.assertEqual(len(rows), 2)


class RunFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.run_dir = Path(self.temporary.name)
        sk_state.save_state(self.run_dir, state())

    def mutate(self, **changes):
        current = sk_state.load_state(self.run_dir)
        for key, value in changes.items():
            current[key] = value
        sk_state.save_state(self.run_dir, current)

    def main(self, argv, stdin=""):
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO(stdin)), patch("sys.stdout", out):
            code = quota.main(argv)
        return code, out.getvalue()


class CaptureModelsTests(RunFixture):
    def test_capture_passes_run_models_to_normalize(self):
        current = sk_state.load_state(self.run_dir)
        current["orchestrator"]["model"] = "claude-opus-5-5"
        current["profile"]["roles"]["reviewer"] = {"model": "claude-sonnet-5-5"}
        sk_state.save_state(self.run_dir, current)
        self.assertEqual(
            quota.run_models(self.run_dir), ["claude-sonnet-5-5", "claude-opus-5-5"]
        )
        quota.capture(self.run_dir, "claude", usage(fable=99), EPOCH)
        sample = json.loads(quota.sample_path(self.run_dir, "claude").read_text())
        self.assertNotIn("fable", [r["bucket"] for r in sample["readings"]])
        current["profile"] = None
        sk_state.save_state(self.run_dir, current)
        self.assertIsNone(quota.run_models(self.run_dir))

    def test_check_capture_runs_both_in_one_call(self):
        raw = json.dumps({"plan": usage(short=95, reset=int(time.time()) + 3600)})
        code, out = self.main(["check", "--run", str(self.run_dir), "--capture", "claude"], raw)
        self.assertEqual(code, 10)
        self.assertEqual(json.loads(out)["action"], "wait")
        self.assertTrue(quota.sample_path(self.run_dir, "claude").exists())
        with self.assertRaises(SystemExit):
            with patch("sys.stderr", io.StringIO()):
                self.main(["check", "--run", str(self.run_dir), "--capture", "claude"], "{")


class SleepTests(RunFixture):
    def pause(self, reset=EPOCH + 3600, wait=None):
        blocked = [{"provider": "claude", "bucket": "claude", "window": "short",
                    "used_percent": 95, "resets_at": reset}]
        self.mutate(quota={**quota.initial_state(), "paused": True, "blocked": blocked,
                           **({"wait": wait} if wait else {})})

    def run_sleep(self, clock, on_sleep=None, max_hours=26):
        now = [clock]
        slices = []

        def sleeper(seconds):
            slices.append(seconds)
            now[0] += seconds
            if on_sleep:
                on_sleep(now[0])

        result = quota.sleep_until(self.run_dir, max_hours, clock=lambda: now[0], sleeper=sleeper)
        return result, slices

    def test_known_reset_sleeps_in_slices_until_reset_plus_grace(self):
        self.pause()
        (result, code), slices = self.run_sleep(EPOCH)
        self.assertEqual(code, 0)
        expected = -(-(EPOCH + 3600 + quota.HEARTBEAT_RESET_GRACE_SECONDS) // 60) * 60
        self.assertEqual(result, {"action": "wake", "reason": "reset", "wake_at": expected})
        self.assertTrue(all(0 < s <= 60 for s in slices))
        self.assertGreaterEqual(sum(slices), expected - EPOCH)

    def test_wait_is_recorded_and_logged(self):
        self.pause()
        seen = {}

        def on_sleep(_now):
            seen.update(sk_state.load_state(self.run_dir)["quota"]["wait"])

        self.run_sleep(EPOCH, on_sleep)
        self.assertEqual(seen["basis"], "reset")
        self.assertEqual(seen["pid"], os.getpid())
        self.assertEqual(seen["started_at"], EPOCH)
        self.assertIn("espera local", (self.run_dir / "RUN_LOG.md").read_text())

    def test_unknown_reset_uses_backoff_15_then_30(self):
        self.pause(reset=None)
        (result, _), _ = self.run_sleep(EPOCH)
        self.assertEqual((result["reason"], result["wake_at"]), ("backoff", EPOCH + 900))
        previous = {"basis": "backoff", "wake_at": EPOCH + 900, "retry_minutes": 15}
        self.pause(reset=None, wait=previous)
        (result, _), _ = self.run_sleep(EPOCH + 900)
        self.assertEqual(result["wake_at"], EPOCH + 900 + 30 * 60)
        self.assertEqual(sk_state.load_state(self.run_dir)["quota"]["wait"]["retry_minutes"], 30)

    def test_not_paused_wakes_and_stopped_run_stops_with_20(self):
        (result, code), _ = self.run_sleep(EPOCH)
        self.assertEqual((result["reason"], code), ("not_paused", 0))
        self.pause()
        self.mutate(status="waiting_user")
        (result, code), _ = self.run_sleep(EPOCH)
        self.assertEqual((result["action"], code), ("stop", 20))
        self.mutate(status="running", recovery={"mode": "manual"})
        (result, code), _ = self.run_sleep(EPOCH)
        self.assertEqual((result["reason"], code), ("recovery_disarmed", 20))

    def test_stop_while_sleeping_and_superseded(self):
        self.pause()
        (result, code), _ = self.run_sleep(
            EPOCH, lambda _n: self.mutate(status="stopped"))
        self.assertEqual((result["action"], code), ("stop", 20))
        self.mutate(status="running")
        self.pause()

        def supersede(_n):
            current = sk_state.load_state(self.run_dir)
            current["quota"]["wait"]["pid"] = os.getpid() + 1
            sk_state.save_state(self.run_dir, current)

        (result, code), _ = self.run_sleep(EPOCH, supersede)
        self.assertEqual((result["reason"], code), ("superseded", 20))

    def test_max_hours_wakes_before_reset(self):
        self.pause(reset=EPOCH + 10 * 3600)
        (result, code), _ = self.run_sleep(EPOCH, max_hours=1)
        self.assertEqual((result["reason"], code), ("max_hours", 0))

    def test_check_preserves_wait_while_paused_and_drops_it_on_release(self):
        wait = {"basis": "reset", "wake_at": EPOCH + 3700, "retry_minutes": 15,
                "pid": 123, "started_at": EPOCH}
        self.pause(wait=wait)
        collect = lambda run_dir, provider, run_state, epoch: quota.normalize(
            provider, native(provider, short=96, reset=epoch + 3600), epoch)
        quota.check(self.run_dir, collect, EPOCH)
        self.assertEqual(sk_state.load_state(self.run_dir)["quota"]["wait"], wait)
        low = lambda run_dir, provider, run_state, epoch: quota.normalize(
            provider, native(provider, short=10, weekly=10, reset=epoch + 3600), epoch)
        quota.check(self.run_dir, low, EPOCH + 60)
        self.assertNotIn("wait", sk_state.load_state(self.run_dir)["quota"])

    def test_cli_sleep_prints_json_and_exit_code(self):
        code, out = self.main(["sleep", "--run", str(self.run_dir)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["reason"], "not_paused")



class AuthorOverrideTests(unittest.TestCase):
    def rows(self, weekly):
        rows, _ = quota.normalize("codex", native("codex", weekly=weekly), EPOCH)
        opencode, _ = quota.normalize("opencode", native("opencode", weekly=95), EPOCH)
        return rows + opencode

    def test_override_releases_only_its_provider_below_100(self):
        override = {"provider": "codex", "expires_at": EPOCH + 60}
        kept, warnings = quota.apply_override(override, self.rows(96), [], EPOCH)
        result = quota.evaluate({}, kept, warnings)
        self.assertEqual(result["action"], "wait")
        self.assertEqual({r["provider"] for r in result["blocked"]}, {"opencode"})
        self.assertTrue(any("liberado pelo autor" in w for w in warnings))

    def test_override_still_blocks_at_100_and_after_expiry(self):
        override = {"provider": "codex", "expires_at": EPOCH + 60}
        kept, _ = quota.apply_override(override, self.rows(100), [], EPOCH)
        self.assertIn("codex", {r["provider"] for r in kept})
        kept, _ = quota.apply_override(override, self.rows(96), [], EPOCH + 60)
        self.assertIn("codex", {r["provider"] for r in kept})

    def test_grant_override_records_state_and_rejects_past_or_empty_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            (run / "state.json").write_text(json.dumps(state()))
            (run / "RUN_LOG.md").write_text("## Log\n")
            with self.assertRaises(ValueError):
                quota.grant_override(run, "codex", EPOCH - 1, "x", epoch=EPOCH)
            with self.assertRaises(ValueError):
                quota.grant_override(run, "codex", EPOCH + 60, " ", epoch=EPOCH)
            quota.grant_override(run, "codex", EPOCH + 60, "pedido do autor", epoch=EPOCH)
            saved = json.loads((run / "state.json").read_text())["quota_override"]
            self.assertEqual(saved["provider"], "codex")
            self.assertIn("liberação do autor", (run / "RUN_LOG.md").read_text())

def dsh_state():
    data = state("dsh")
    data["project"] = {"id": "demo", "name": "Demo"}
    data["orchestrator"] = {
        "harness": "dsh",
        "session_id": "dsh-session",
        "cwd": "/synthetic/demo",
    }
    data["profile"] = {
        "harness": "dsh",
        "roles": {
            "implementer": {
                "model": "muse-ember-1.1",
                "effort": "max",
                "provider": "muse",
                "runtime": "muse",
            },
            "reviewer": {
                "model": "opencode-go/deepseek-v4.1-flash",
                "effort": "max",
                "provider": "deepseek-harness-native",
                "runtime": "dsh",
            },
        },
    }
    data["recovery"] = {
        "mode": "heartbeat",
        "automation_id": "hb-1",
        "session": "dsh-session",
        "attempts": 0,
        "last_attempt_epoch": None,
        "heartbeat_seen": EPOCH - 3600,
        "heartbeat_cron": "*/30 * * * *",
        **sk_state.RECOVERY_DEFAULTS,
    }
    data["quota"] = quota.initial_state()
    data["last_heartbeat_epoch"] = EPOCH - 3600
    return data


def dsh_collector(blocked=True):
    def collect(run_dir, provider, run_state, epoch):
        if provider == "muse":
            weekly = 96 if blocked else 10
            return quota.normalize(
                "muse",
                muse_payload(
                    short=10,
                    weekly=weekly,
                    reset=epoch + 3600,
                    weekly_reset=epoch + 7200,
                ),
                epoch,
            )
        return quota.normalize(
            provider,
            native(provider, short=10, weekly=20 if blocked else 10, reset=epoch + 3600),
            epoch,
        )

    return collect


class MuseSourceTests(unittest.TestCase):
    def roles(self, role, harness="dsh"):
        return quota.sources_for(
            {
                "orchestrator": {"harness": harness},
                "profile": {"roles": {"implementer": role}},
            }
        )

    def test_muse_inferred_from_runner_provider_runtime_model_and_harness(self):
        base = {"model": "modelo-neutro", "effort": "max"}
        for key in ("runner", "provider", "runtime"):
            for value in ("opencode", "codex", "claude", "muse"):
                with self.subTest(key=key, value=value):
                    self.assertEqual(self.roles({**base, key: value}), [value])
        self.assertEqual(self.roles({**base, "model": "muse-ember-1.1"}), ["muse"])
        self.assertEqual(self.roles({}, harness="muse"), ["muse"])
        self.assertEqual(
            self.roles(
                {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"},
            ),
            ["opencode"],
        )

    def test_dsh_profile_infers_muse_and_opencode_sources(self):
        data = dsh_state()
        self.assertEqual(quota.sources_for(data), ["muse", "opencode"])

    def test_sources_for_ignores_non_string_fields_and_is_hashable(self):
        malformed = {
            "orchestrator": {"harness": "codex"},
            "profile": {
                "roles": {
                    "implementer": {
                        "model": ["muse-ember-1.1"],
                        "runner": 3,
                        "provider": {"nome": "muse"},
                        "runtime": ["muse"],
                    }
                }
            },
        }
        self.assertEqual(quota.sources_for(malformed), ["codex"])
        mixed = {
            "orchestrator": {"harness": "dsh"},
            "profile": {
                "roles": {
                    "a": {"model": None, "runner": ["opencode"], "provider": 1},
                    "b": {"model": "muse-ember-1.1", "provider": "muse"},
                }
            },
        }
        self.assertEqual(quota.sources_for(mixed), ["muse"])


class MuseUsageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.run_dir = Path(self.temporary.name)
        sk_state.save_state(self.run_dir, {"status": "running"})

    def test_normalize_valid_maps_windows_and_resets_in_milliseconds(self):
        rows, warnings = quota.normalize(
            "muse", muse_payload(short=15, weekly=91), EPOCH
        )
        self.assertFalse(warnings)
        self.assertEqual(
            [(r["provider"], r["bucket"], r["window"]) for r in rows],
            [("muse", "muse", "short"), ("muse", "muse", "weekly")],
        )
        self.assertEqual([r["used_percent"] for r in rows], [15, 91])
        self.assertEqual(rows[0]["resets_at"], EPOCH + 3600)
        self.assertEqual(rows[1]["resets_at"], EPOCH + 3600 + 604800)
        self.assertEqual(set(rows[0]), {"provider", "bucket", "window", "used_percent", "resets_at"})
        self.assertEqual(quota.evaluate({}, rows, warnings)["action"], "wait")

    def test_normalize_rejects_other_schema_or_missing_fields(self):
        for bad in (
            {**muse_payload(), "schemaVersion": 2},
            {**muse_payload(), "schemaVersion": True},
            {"schemaVersion": 1},
            muse_payload(short=None),
        ):
            with self.subTest(bad=bad):
                rows, warnings = quota.normalize("muse", bad, EPOCH)
                self.assertTrue(warnings)
                self.assertLessEqual(len(rows), 1)
                if not rows:
                    self.assertEqual(quota.evaluate({}, rows, warnings)["reason"], "unavailable")

    def test_collect_uses_muse_usage_probe_and_discards_extra_fields_and_stderr(self):
        payload = muse_payload(short=93, weekly=20)
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=json.dumps(payload), stderr="token=segredo"
        )
        with patch.object(quota.subprocess, "run", return_value=completed) as run:
            rows, warnings = quota.collect(self.run_dir, "muse", {}, EPOCH)
        self.assertFalse(warnings)
        self.assertEqual([r["used_percent"] for r in rows], [93, 20])
        self.assertEqual(run.call_args.args[0], ["muse", "usage", "--json"])
        self.assertEqual(run.call_args.kwargs["timeout"], quota.QUERY_TIMEOUT_SECONDS)
        quota.capture(self.run_dir, "muse", payload, EPOCH)
        sample = quota.sample_path(self.run_dir, "muse").read_text()
        for extra in ("mint", "plano-privado", "asOfMs", "schemaVersion"):
            self.assertNotIn(extra, sample)

    def test_collect_falls_back_to_native_sample_when_cli_schema_or_field_fails(self):
        quota.capture(
            self.run_dir, "muse", muse_payload(short=10, weekly=95), EPOCH - 10
        )
        missing = muse_payload(short=1, weekly=1)
        del missing["allowance"]["window"]
        scenarios = (
            (
                "schema",
                {"return_value": subprocess.CompletedProcess(
                    [], 0, json.dumps({**muse_payload(short=1, weekly=1), "schemaVersion": 2}),
                    "segredo",
                )},
            ),
            (
                "missing",
                {"return_value": subprocess.CompletedProcess(
                    [], 0, json.dumps(missing), "segredo"
                )},
            ),
            (
                "exit",
                {"return_value": subprocess.CompletedProcess([], 1, "", "segredo")},
            ),
            ("absent", {"side_effect": FileNotFoundError("muse")}),
            (
                "timeout",
                {"side_effect": subprocess.TimeoutExpired(["muse"], quota.QUERY_TIMEOUT_SECONDS)},
            ),
        )
        for name, effect in scenarios:
            with self.subTest(name=name), patch.object(quota.subprocess, "run", **effect):
                rows, warnings = quota.collect(self.run_dir, "muse", {}, EPOCH)
            self.assertEqual([r["used_percent"] for r in rows], [10, 95])
            self.assertIn("muse: consulta direta indisponível", warnings)
            self.assertNotIn("segredo", json.dumps(warnings))
            self.assertEqual(quota.evaluate({}, rows, warnings)["action"], "wait")

    def test_cli_absent_without_sample_warns_instead_of_zero_percent(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            with patch.object(quota.subprocess, "run", side_effect=FileNotFoundError("muse")):
                rows, warnings = quota.collect(run, "muse", {}, EPOCH)
        self.assertEqual(rows, [])
        self.assertTrue(warnings)
        result = quota.evaluate({}, rows, warnings)
        self.assertEqual((result["action"], result["reason"]), ("continue", "unavailable"))

    def test_invalid_or_expired_muse_window_falls_back_to_native_sample(self):
        quota.capture(
            self.run_dir, "muse", muse_payload(short=95, weekly=20), EPOCH - 10
        )
        null_percent = muse_payload(short=10, weekly=20)
        null_percent["allowance"]["window"]["usedPercent"] = None
        expired_reset = muse_payload(short=10, weekly=20, reset=EPOCH - 60)
        for name, payload in (("null", null_percent), ("expired", expired_reset)):
            with self.subTest(name=name):
                completed = subprocess.CompletedProcess(
                    [], 0, json.dumps(payload), ""
                )
                with patch.object(
                    quota.subprocess, "run", return_value=completed
                ):
                    rows, warnings = quota.collect(self.run_dir, "muse", {}, EPOCH)
                self.assertEqual([r["used_percent"] for r in rows], [95, 20])
                self.assertIn("muse: consulta direta indisponível", warnings)
                result = quota.evaluate({}, rows, warnings)
                self.assertEqual(result["action"], "wait")

    def test_muse_is_in_provider_choices_and_capture_accepts_it(self):
        self.assertIn("muse", quota.PROVIDERS)
        out = io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(json.dumps(muse_payload()))),
            patch("sys.stdout", out),
        ):
            code = quota.main(
                ["capture", "--run", str(self.run_dir), "--provider", "muse"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["captured"], "muse")
        self.assertTrue(quota.sample_path(self.run_dir, "muse").is_file())


class DshPauseTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.run_dir = Path(self.temporary.name)
        sk_state.save_state(self.run_dir, dsh_state())

    def test_valid_cron_enforces_charset_ranges_and_rejects_injection_payload(self):
        for valid in (
            "*/30 * * * *",
            "0 2 7 11 *",
            "1,2 5-10/2 1 12 0-7",
            "0 9 * * MON-FRI",
            "0 9 * * mon-fri",
            "0 9 1 JAN-DEC *",
            "0 9 1 jan-dec *",
            "0 9 * * MON-SUN",
            "0 9 * * SUN-SAT/2",
        ):
            with self.subTest(valid=valid):
                self.assertTrue(quota.valid_cron(valid))
        payload = "* * * * *';echo${IFS}PWNED;#"
        huge = "9" * 5000
        for invalid in (
            payload,
            "a b c d e",
            "60 * * * *",
            "* 24 * * *",
            "* * 0 * *",
            "* * * 13 *",
            "* * * * 8",
            "*/0 * * * *",
            "*/30 * * * * #",
            "@daily",
            "0 9 * * FOOBAR",
            "0 9 * * MON-XXX",
            "MON 9 * * *",
            "0 9 * * 123",
            "0 9 * * MON-FRI/100",
            "0 9 * * " + huge,
            "*/" + huge + " * * * *",
        ):
            with self.subTest(invalid=invalid[:40]):
                self.assertFalse(quota.valid_cron(invalid))
        data = dsh_state()
        data["recovery"]["heartbeat_cron"] = payload
        data["recovery"]["quota_pause"] = {
            "wake_at": EPOCH + 1000,
            "restore_cron": "0 9 * * " + huge,
            "timezone": "America/Sao_Paulo",
        }
        schedule = {"wake_at": EPOCH + 60, "retry_minutes": 15}
        pause = quota.dsh_pause_plan(data, schedule)
        restore = quota.dsh_restore_plan(data, data["recovery"]["quota_pause"])
        for plan in (pause, restore):
            self.assertEqual(plan["restore_cron"], "*/30 * * * *")
            self.assertNotIn("PWNED", plan.get("restore_command", ""))
            self.assertNotIn(";", plan.get("restore_command", ""))
        self.assertEqual(
            pause["update_command"],
            "paseo heartbeat update hb-1 --cron '1 5 15 1 *' --timezone America/Sao_Paulo",
        )
        self.assertEqual(
            restore["command"],
            "paseo heartbeat update hb-1 --cron '*/30 * * * *' --timezone America/Sao_Paulo",
        )

    def test_dst_ambiguous_wake_shifts_to_first_unambiguous_minute_both_folds(self):
        tz = ZoneInfo("America/New_York")
        fold0 = int(datetime(2027, 11, 7, 1, 30, tzinfo=tz, fold=0).timestamp())
        fold1 = int(datetime(2027, 11, 7, 1, 30, tzinfo=tz, fold=1).timestamp())
        shifted = int(datetime(2027, 11, 7, 2, 0, tzinfo=tz).timestamp())
        self.assertNotEqual(fold0, fold1)
        for fold_epoch in (fold0, fold1):
            with self.subTest(epoch=fold_epoch):
                self.assertEqual(
                    quota.dst_safe_wake(fold_epoch, "America/New_York"), shifted
                )
                self.assertEqual(
                    quota.cron_once_for(fold_epoch, "America/New_York"),
                    "0 2 7 11 *",
                )
                run_dir = self.run_dir / f"fold-{fold_epoch}"
                run_dir.mkdir()
                sk_state.save_state(run_dir, dsh_state())

                def collect(_run, provider, _state, epoch):
                    target = fold_epoch - 60
                    if provider == "muse":
                        return quota.normalize(
                            "muse",
                            muse_payload(
                                short=10,
                                weekly=95,
                                reset=target,
                                weekly_reset=target,
                            ),
                            epoch,
                        )
                    return quota.normalize(
                        "opencode",
                        native("opencode", short=10, weekly=10, reset=epoch + 3600),
                        epoch,
                    )

                result = quota.check(
                    run_dir,
                    collect,
                    fold_epoch - 120,
                    timezone="America/New_York",
                )
                self.assertEqual(result["action"], "wait")
                self.assertEqual(result["dsh_pause"]["wake_at"], shifted)
                self.assertEqual(result["dsh_pause"]["cron_once"], "0 2 7 11 *")
                self.assertEqual(result["heartbeat_schedule"]["wake_at"], shifted)
                saved = sk_state.load_state(run_dir)
                self.assertEqual(
                    saved["recovery"]["quota_pause"]["wake_at"], shifted
                )

    def test_dst_spring_gap_resolves_to_first_unambiguous_minute_after(self):
        tz = ZoneInfo("America/New_York")
        expected = int(datetime(2027, 3, 14, 3, 0, tzinfo=tz).timestamp())
        for wall in (
            datetime(2027, 3, 14, 2, 0),
            datetime(2027, 3, 14, 2, 30),
            datetime(2027, 3, 14, 2, 59),
        ):
            with self.subTest(wall=wall):
                self.assertEqual(
                    quota.resolve_local_minute(wall, "America/New_York"), expected
                )
        # Um epoch real nunca cai na lacuna; a conversão direta segue inequívoca.
        real = int(datetime(2027, 3, 14, 2, 30, tzinfo=tz).timestamp())
        self.assertEqual(quota.cron_once_for(real, "America/New_York"), "30 3 14 3 *")

    def test_cron_once_rounds_up_to_next_minute(self):
        self.assertEqual(quota.cron_once_for(EPOCH, "UTC"), "0 8 15 1 *")
        self.assertEqual(quota.cron_once_for(EPOCH + 1, "UTC"), "1 8 15 1 *")
        self.assertEqual(quota.cron_once_for(EPOCH + 45, "UTC"), "1 8 15 1 *")
        self.assertEqual(
            quota.cron_once_for(EPOCH + 60, "UTC"), "1 8 15 1 *"
        )

    def test_check_uses_recorded_heartbeat_cron_and_timezone(self):
        data = dsh_state()
        data["recovery"]["heartbeat_cron"] = "*/20 * * * *"
        data["recovery"]["timezone"] = "America/New_York"
        sk_state.save_state(self.run_dir, data)
        result = quota.check(self.run_dir, dsh_collector(True), EPOCH)
        pause = result["dsh_pause"]
        self.assertEqual(pause["restore_cron"], "*/20 * * * *")
        self.assertEqual(pause["timezone"], "America/New_York")

    def test_cron_once_formats_day_month_rollover_in_timezone(self):
        sao_paulo = ZoneInfo("America/Sao_Paulo")
        wake = int(datetime(2027, 12, 31, 23, 45, tzinfo=sao_paulo).timestamp())
        self.assertEqual(
            quota.cron_once_for(wake, "America/Sao_Paulo"), "45 23 31 12 *"
        )
        self.assertEqual(quota.cron_once_for(wake, "UTC"), "45 2 1 1 *")
        utc_wake = int(datetime(2027, 2, 1, 2, 30, tzinfo=timezone.utc).timestamp())
        self.assertEqual(quota.cron_once_for(utc_wake, "UTC"), "30 2 1 2 *")
        self.assertEqual(
            quota.cron_once_for(utc_wake, "America/Sao_Paulo"), "30 23 31 1 *"
        )
        with self.assertRaises(ValueError):
            quota.cron_once_for(wake, "Planeta/Invalido")

    def test_check_pause_returns_dsh_pause_persists_it_and_never_calls_paseo(self):
        wake = EPOCH + 7200 + quota.HEARTBEAT_RESET_GRACE_SECONDS
        with patch.object(
            quota.subprocess, "run", side_effect=AssertionError("não chamar paseo")
        ):
            result = quota.check(self.run_dir, dsh_collector(True), EPOCH)
        self.assertEqual(result["action"], "wait")
        pause = result["dsh_pause"]
        cron = quota.cron_once_for(wake, quota.DEFAULT_TIMEZONE)
        self.assertEqual(pause["heartbeat_id"], "hb-1")
        self.assertEqual(pause["wake_at"], wake)
        self.assertEqual(pause["timezone"], "America/Sao_Paulo")
        self.assertEqual(pause["cron_once"], cron)
        self.assertEqual(pause["restore_cron"], "*/30 * * * *")
        self.assertEqual(
            pause["update_command"],
            f"paseo heartbeat update hb-1 --cron '{cron}' --timezone America/Sao_Paulo",
        )
        self.assertEqual(
            pause["restore_command"],
            "paseo heartbeat update hb-1 --cron '*/30 * * * *' --timezone America/Sao_Paulo",
        )
        saved = sk_state.load_state(self.run_dir)
        self.assertEqual(
            saved["recovery"]["quota_pause"],
            {
                "wake_at": wake,
                "restore_cron": "*/30 * * * *",
                "timezone": "America/Sao_Paulo",
            },
        )
        self.assertEqual(saved["quota"]["dsh_pause"], pause)
        self.assertEqual(saved["status"], "running")

    def test_check_respects_timezone_argument_and_recorded_restore_cron(self):
        data = dsh_state()
        data["recovery"]["heartbeat_cron"] = "*/20 * * * *"
        sk_state.save_state(self.run_dir, data)
        wake = EPOCH + 7200 + quota.HEARTBEAT_RESET_GRACE_SECONDS
        result = quota.check(self.run_dir, dsh_collector(True), EPOCH, timezone="UTC")
        pause = result["dsh_pause"]
        cron = quota.cron_once_for(wake, "UTC")
        self.assertEqual(pause["timezone"], "UTC")
        self.assertEqual(pause["cron_once"], cron)
        self.assertEqual(pause["restore_cron"], "*/20 * * * *")
        self.assertEqual(
            pause["update_command"],
            f"paseo heartbeat update hb-1 --cron '{cron}' --timezone UTC",
        )
        self.assertEqual(
            pause["restore_command"],
            "paseo heartbeat update hb-1 --cron '*/20 * * * *' --timezone UTC",
        )
        saved = sk_state.load_state(self.run_dir)
        self.assertEqual(saved["recovery"]["quota_pause"]["timezone"], "UTC")
        self.assertEqual(saved["recovery"]["quota_pause"]["restore_cron"], "*/20 * * * *")

    def test_cli_check_passes_timezone_argument(self):
        fake = {"action": "continue", "warnings": []}
        out = io.StringIO()
        with (
            patch.object(quota, "check", return_value=fake) as check,
            patch("sys.stdout", out),
        ):
            code = quota.main(
                ["check", "--run", str(self.run_dir), "--timezone", "UTC"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(check.call_args.kwargs["timezone"], "UTC")

    def test_release_clears_quota_pause(self):
        paused = quota.check(self.run_dir, dsh_collector(True), EPOCH)
        self.assertIn("quota_pause", sk_state.load_state(self.run_dir)["recovery"])
        wake = paused["dsh_pause"]["wake_at"]
        released = quota.check(self.run_dir, dsh_collector(False), wake)
        self.assertEqual(released["action"], "continue")
        self.assertNotIn("dsh_pause", released)
        self.assertEqual(released["dsh_restore"]["restore_cron"], "*/30 * * * *")
        self.assertIn(
            "paseo heartbeat update hb-1 --cron '*/30 * * * *' --timezone America/Sao_Paulo",
            released["dsh_restore"]["command"],
        )
        saved = sk_state.load_state(self.run_dir)
        self.assertNotIn("quota_pause", saved["recovery"])
        self.assertNotIn("dsh_pause", saved["quota"])

    def test_claim_before_wake_skips_quota_without_attempt_or_query(self):
        wake = EPOCH + 7200 + quota.HEARTBEAT_RESET_GRACE_SECONDS
        data = dsh_state()
        data["recovery"]["quota_pause"] = {
            "wake_at": wake,
            "restore_cron": "*/30 * * * *",
            "timezone": "America/Sao_Paulo",
        }
        data["quota"] = {"action": "wait", "paused": True, "blocked": [], "warnings": []}
        sk_state.save_state(self.run_dir, data)
        with patch.object(
            sk_state.sk_quota, "check", side_effect=AssertionError("não consultar")
        ):
            result = sk_state.claim(
                self.run_dir, "hb-1", wake - 1, mode="heartbeat", quota_only=False
            )
        self.assertEqual((result["action"], result["reason"]), ("skip", "quota"))
        saved = sk_state.load_state(self.run_dir)
        self.assertEqual(saved["status"], "running")
        self.assertEqual(saved["recovery"]["attempts"], 0)
        self.assertIsNone(saved["recovery"]["last_attempt_epoch"])
        self.assertEqual(saved["recovery"]["quota_pause"]["wake_at"], wake)

    def test_claim_at_wake_still_blocked_returns_new_pause_without_attempt(self):
        first = quota.check(self.run_dir, dsh_collector(True), EPOCH)
        wake = first["dsh_pause"]["wake_at"]
        check = quota.check

        def recheck(run_dir, *, epoch):
            return check(run_dir, dsh_collector(True), epoch)

        with patch.object(sk_state.sk_quota, "check", side_effect=recheck):
            result = sk_state.claim(
                self.run_dir, "hb-1", wake, mode="heartbeat", quota_only=False
            )
        self.assertEqual((result["action"], result["reason"]), ("skip", "quota"))
        self.assertIn("dsh_pause", result["quota"])
        self.assertGreater(result["quota"]["dsh_pause"]["wake_at"], wake)
        saved = sk_state.load_state(self.run_dir)
        self.assertEqual(saved["recovery"]["attempts"], 0)
        self.assertEqual(
            saved["recovery"]["quota_pause"]["wake_at"],
            result["quota"]["dsh_pause"]["wake_at"],
        )

    def test_claim_at_wake_released_returns_restore_instruction_and_clears_pause(self):
        first = quota.check(self.run_dir, dsh_collector(True), EPOCH)
        wake = first["dsh_pause"]["wake_at"]
        check = quota.check

        def recheck(run_dir, *, epoch):
            return check(run_dir, dsh_collector(False), epoch)

        with patch.object(sk_state.sk_quota, "check", side_effect=recheck):
            result = sk_state.claim(
                self.run_dir, "hb-1", wake, mode="heartbeat", quota_only=True
            )
        self.assertEqual(result["action"], "continue")
        self.assertEqual(
            result["dsh_restore"],
            {
                "heartbeat_id": "hb-1",
                "restore_cron": "*/30 * * * *",
                "timezone": "America/Sao_Paulo",
                "command": (
                    "paseo heartbeat update hb-1 --cron '*/30 * * * *' "
                    "--timezone America/Sao_Paulo"
                ),
            },
        )
        saved = sk_state.load_state(self.run_dir)
        self.assertNotIn("quota_pause", saved["recovery"])
        self.assertFalse(saved["quota"]["paused"])
        self.assertEqual(saved["recovery"]["attempts"], 0)

    def test_claim_release_clears_quota_pause_even_if_check_did_not(self):
        wake = EPOCH + 7200 + quota.HEARTBEAT_RESET_GRACE_SECONDS
        data = dsh_state()
        data["recovery"]["quota_pause"] = {
            "wake_at": wake,
            "restore_cron": "*/30 * * * *",
            "timezone": "America/Sao_Paulo",
        }
        sk_state.save_state(self.run_dir, data)
        with patch.object(
            sk_state.sk_quota,
            "check",
            return_value={"action": "continue", "warnings": []},
        ):
            result = sk_state.claim(
                self.run_dir, "hb-1", wake, mode="heartbeat", quota_only=True
            )
        self.assertEqual(result["action"], "continue")
        self.assertIn("dsh_restore", result)
        self.assertNotIn("quota_pause", sk_state.load_state(self.run_dir)["recovery"])

    def test_check_release_before_wake_keeps_pause_and_claim_at_wake_restores(self):
        first = quota.check(self.run_dir, dsh_collector(True), EPOCH)
        wake = first["dsh_pause"]["wake_at"]
        early = quota.check(self.run_dir, dsh_collector(False), EPOCH + 60)
        self.assertEqual(early["action"], "continue")
        self.assertIn("dsh_restore", early)
        saved = sk_state.load_state(self.run_dir)
        self.assertEqual(saved["recovery"]["quota_pause"]["wake_at"], wake)
        self.assertIn("restore_pending", saved["recovery"])
        check = quota.check

        def recheck(run_dir, *, epoch):
            return check(run_dir, dsh_collector(False), epoch)

        with patch.object(sk_state.sk_quota, "check", side_effect=recheck):
            result = sk_state.claim(
                self.run_dir, "hb-1", wake, mode="heartbeat", quota_only=True
            )
        self.assertEqual(result["action"], "continue")
        self.assertEqual(result["dsh_restore"]["restore_cron"], "*/30 * * * *")
        self.assertEqual(
            result["dsh_restore"]["command"],
            "paseo heartbeat update hb-1 --cron '*/30 * * * *' "
            "--timezone America/Sao_Paulo",
        )
        saved = sk_state.load_state(self.run_dir)
        self.assertNotIn("quota_pause", saved["recovery"])
        self.assertNotIn("restore_pending", saved["recovery"])

    def test_claim_before_wake_after_early_release_continues_and_restores(self):
        first = quota.check(self.run_dir, dsh_collector(True), EPOCH)
        wake = first["dsh_pause"]["wake_at"]
        early = quota.check(self.run_dir, dsh_collector(False), EPOCH + 60)
        self.assertEqual(early["action"], "continue")
        saved = sk_state.load_state(self.run_dir)
        self.assertFalse(saved["quota"]["paused"])
        self.assertIn("restore_pending", saved["recovery"])
        self.assertIn("quota_pause", saved["recovery"])
        with patch.object(
            sk_state.sk_quota,
            "check",
            return_value={"action": "continue", "warnings": []},
        ):
            result = sk_state.claim(
                self.run_dir, "hb-1", EPOCH + 120, mode="heartbeat", quota_only=True
            )
        self.assertEqual(result["action"], "continue")
        self.assertEqual(result["dsh_restore"]["restore_cron"], "*/30 * * * *")
        saved = sk_state.load_state(self.run_dir)
        self.assertNotIn("quota_pause", saved["recovery"])
        self.assertNotIn("restore_pending", saved["recovery"])

    def test_claim_after_autonomous_check_release_at_wake_restores_pending(self):
        first = quota.check(self.run_dir, dsh_collector(True), EPOCH)
        wake = first["dsh_pause"]["wake_at"]
        released = quota.check(self.run_dir, dsh_collector(False), wake)
        self.assertEqual(released["action"], "continue")
        self.assertIn("dsh_restore", released)
        saved = sk_state.load_state(self.run_dir)
        self.assertNotIn("quota_pause", saved["recovery"])
        self.assertIn("restore_pending", saved["recovery"])
        check = quota.check

        def recheck(run_dir, *, epoch):
            return check(run_dir, dsh_collector(False), epoch)

        with patch.object(sk_state.sk_quota, "check", side_effect=recheck):
            result = sk_state.claim(
                self.run_dir, "hb-1", wake + 60, mode="heartbeat", quota_only=True
            )
        self.assertEqual(result["action"], "continue")
        self.assertEqual(result["dsh_restore"]["restore_cron"], "*/30 * * * *")
        self.assertEqual(
            result["dsh_restore"]["command"],
            "paseo heartbeat update hb-1 --cron '*/30 * * * *' "
            "--timezone America/Sao_Paulo",
        )
        saved = sk_state.load_state(self.run_dir)
        self.assertNotIn("restore_pending", saved["recovery"])

    def test_claim_uses_restore_pending_and_ignores_quota_dsh_pause(self):
        wake = EPOCH + 60
        data = dsh_state()
        data["recovery"].pop("quota_pause", None)
        data["recovery"]["restore_pending"] = {
            "restore_cron": "*/20 * * * *",
            "timezone": "America/New_York",
            "heartbeat_id": "hb-pendente",
        }
        data["quota"] = {
            "action": "continue",
            "paused": False,
            "checked_at": EPOCH,
            "blocked": [],
            "warnings": [],
            "dsh_pause": {
                "heartbeat_id": "hb-antigo",
                "wake_at": wake,
                "timezone": "UTC",
                "cron_once": "0 0 1 1 *",
                "restore_cron": "*/10 * * * *",
            },
        }
        sk_state.save_state(self.run_dir, data)
        with patch.object(
            sk_state.sk_quota,
            "check",
            return_value={"action": "continue", "warnings": []},
        ):
            result = sk_state.claim(
                self.run_dir, "hb-1", wake, mode="heartbeat", quota_only=True
            )
        self.assertEqual(result["action"], "continue")
        self.assertEqual(
            result["dsh_restore"],
            {
                "heartbeat_id": "hb-pendente",
                "restore_cron": "*/20 * * * *",
                "timezone": "America/New_York",
                "command": (
                    "paseo heartbeat update hb-pendente --cron '*/20 * * * *' "
                    "--timezone America/New_York"
                ),
            },
        )
        saved = sk_state.load_state(self.run_dir)
        self.assertNotIn("restore_pending", saved["recovery"])
        self.assertNotIn("quota_pause", saved["recovery"])
        self.assertNotIn("dsh_pause", saved["quota"])

    def test_claim_before_wake_without_newer_reading_stays_cheap_skip(self):
        wake = EPOCH + 7200 + quota.HEARTBEAT_RESET_GRACE_SECONDS
        data = dsh_state()
        data["recovery"]["quota_pause"] = {
            "wake_at": wake,
            "restore_cron": "*/30 * * * *",
            "timezone": "America/Sao_Paulo",
        }
        sk_state.save_state(self.run_dir, data)
        with patch.object(
            sk_state.sk_quota, "check", side_effect=AssertionError("não consultar")
        ):
            result = sk_state.claim(
                self.run_dir, "hb-1", wake - 60, mode="heartbeat", quota_only=True
            )
        self.assertEqual((result["action"], result["reason"]), ("skip", "quota"))
        saved = sk_state.load_state(self.run_dir)
        self.assertIn("quota_pause", saved["recovery"])
        self.assertNotIn("restore_pending", saved["recovery"])

    def test_claim_resume_limit_keeps_restored_instruction(self):
        wake = EPOCH + 60
        data = dsh_state()
        data["last_heartbeat_epoch"] = EPOCH - 3600
        data["recovery"].update(
            quota_pause={
                "wake_at": wake,
                "restore_cron": "*/30 * * * *",
                "timezone": "America/Sao_Paulo",
            },
            attempts=3,
            heartbeat_seen=EPOCH - 3600,
            last_attempt_epoch=None,
        )
        sk_state.save_state(self.run_dir, data)
        with patch.object(
            sk_state.sk_quota,
            "check",
            return_value={"action": "continue", "warnings": []},
        ):
            result = sk_state.claim(
                self.run_dir, "hb-1", wake, mode="heartbeat", quota_only=False
            )
        self.assertEqual(result["action"], "stop")
        self.assertEqual(result["reason"], "resume_limit")
        self.assertEqual(result["dsh_restore"]["restore_cron"], "*/30 * * * *")
        self.assertIn("paseo heartbeat update hb-1", result["dsh_restore"]["command"])
        saved = sk_state.load_state(self.run_dir)
        self.assertEqual(saved["status"], "error")
        self.assertEqual(saved["error"]["step"], "watchdog_timeout")
        self.assertNotIn("quota_pause", saved["recovery"])

    def test_check_release_restore_branch_requires_dsh_harness(self):
        data = state("codex")
        data["recovery"]["quota_pause"] = {
            "wake_at": EPOCH + 60,
            "restore_cron": "*/30 * * * *",
            "timezone": "America/Sao_Paulo",
        }
        sk_state.save_state(self.run_dir, data)

        def low_collect(_run, provider, _state, epoch):
            return quota.normalize(
                provider,
                native(provider, short=10, weekly=10, reset=epoch + 3600),
                epoch,
            )

        released = quota.check(self.run_dir, low_collect, EPOCH + 120)
        self.assertEqual(released["action"], "continue")
        self.assertNotIn("dsh_restore", released)
        saved = sk_state.load_state(self.run_dir)
        self.assertEqual(saved["recovery"]["quota_pause"]["wake_at"], EPOCH + 60)


if __name__ == "__main__":
    unittest.main()
