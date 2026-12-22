#!/usr/bin/env python3
"""Runner DSH headless com um `dsh` falso: nenhum modelo, rede ou custo."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

import sk_dsh_runner as dr
import sk_profiles
import sk_state

SID = "session-11111111-1111-1111-1111-111111111111"
MODEL = "opencode-go/deepseek-v4.1-flash"
REVIEW_MODEL = "opencode-go/glm-5.3"

FAKE_DSH = r'''#!/bin/sh
if [ -n "$FAKE_DSH_LOG" ]; then
  {
    echo "CALL"
    for arg in "$@"; do printf '%s\n' "$arg"; done
  } >> "$FAKE_DSH_LOG"
fi
prompt="$(cat)"
if [ -n "$FAKE_DSH_PROMPT_LOG" ]; then printf '%s' "$prompt" > "$FAKE_DSH_PROMPT_LOG"; fi
sid="$FAKE_DSH_SESSION_ID"
prev=""
for arg in "$@"; do
  if [ "$prev" = "--session-id" ]; then sid="$arg"; fi
  prev="$arg"
done
if [ "$FAKE_DSH_SESSION_FIRST" = "1" ]; then
  printf '{"type":"session","sessionId":"%s","cwd":"%s"}\n' "$sid" "$PWD"
fi
if [ -n "$FAKE_DSH_SLEEP" ]; then sleep "$FAKE_DSH_SLEEP"; fi
if [ "$FAKE_DSH_LIMIT" = "1" ]; then
  printf '{"type":"final","sessionId":"%s","reason":{"kind":"failed","message":"rate limit reached; resets 4:40pm (America/Sao_Paulo)"},"text":""}\n' "$sid"
  exit 1
fi
if [ "$FAKE_DSH_REPORT_QUOTA" = "1" ]; then
  printf '{"type":"status","phase":"step_end","error":"quota exceeded; rate_limit; HTTP 429"}\n'
  printf '{"type":"final","sessionId":"%s","reason":{"kind":"tool_error","message":"tool failed"},"text":"Relatório final: quota exceeded; rate_limit; HTTP 429"}\n' "$sid"
  exit 1
fi
if [ "$FAKE_DSH_NO_FINAL" = "1" ]; then
  if [ "$FAKE_DSH_SESSION_FIRST" != "1" ]; then
    printf '{"type":"session","sessionId":"%s","cwd":"%s"}\n' "$sid" "$PWD"
  fi
  exit 0
fi
if [ "$FAKE_DSH_WRITE" = "1" ]; then printf 'x\n' > "$PWD/sujou.txt"; fi
if [ -n "$FAKE_DSH_TOUCH_FILE" ]; then printf 'y\n' >> "$PWD/$FAKE_DSH_TOUCH_FILE"; fi
if [ "${FAKE_DSH_EMPTY:-0}" = "1" ]; then
  text=""
else
  text="${FAKE_DSH_FINAL_TEXT:-Relatório final: ok}"
fi
key="${FAKE_DSH_TEXT_KEY:-text}"
if [ "${FAKE_DSH_NO_REASON:-0}" = "1" ]; then
  reason_json=""
else
  reason_json="\"reason\":{\"kind\":\"${FAKE_DSH_REASON_KIND:-completed}\"},"
fi
if [ "${FAKE_DSH_CONTENT_BLOCKS:-0}" = "1" ]; then
  payload_json="\"content\":[{\"type\":\"text\",\"text\":\"${text}\"},{\"type\":\"tool_use\",\"text\":\"ignorado\"},{\"type\":\"text\",\"text\":\" final\"}]"
else
  payload_json="\"${key}\":\"${text}\""
fi
if [ "$FAKE_DSH_NO_SESSION" = "1" ]; then
  printf '{"type":"final",%s%s}\n' "$reason_json" "$payload_json"
else
  if [ "$FAKE_DSH_SESSION_FIRST" != "1" ]; then
    printf '{"type":"session","sessionId":"%s","cwd":"%s"}\n' "$sid" "$PWD"
  fi
  printf '{"type":"final","sessionId":"%s",%s%s}\n' "$sid" "$reason_json" "$payload_json"
fi
printf '{"type":"status","phase":"step_end","turn":1,"step":1,"usage":{"inputTokens":10,"outputTokens":2,"cacheReadTokens":5,"cacheWriteTokens":1}}\n'
if [ "${FAKE_DSH_EXIT:-0}" != "0" ]; then exit "$FAKE_DSH_EXIT"; fi
exit 0
'''


class RunnerTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.calls_log = self.tmp / "calls.log"
        self.prompt_log = self.tmp / "prompt.log"
        fake = self.tmp / "dsh"
        fake.write_text(FAKE_DSH, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.fake = fake
        self.wt = self.tmp / "wt"
        self.wt.mkdir()
        for cmd in (["init", "-q"], ["-c", "user.email=a@b", "-c", "user.name=a",
                                     "commit", "-q", "--allow-empty", "-m", "init"]):
            subprocess.run(["git", "-C", str(self.wt), *cmd], check=True)
        self.prompt = self.tmp / "prompt.md"
        self.prompt.write_text("implemente a unidade", encoding="utf-8")
        self.patch = self.tmp / "model.patch.yml"
        self.patch.write_text("[]\n", encoding="utf-8")
        os.environ["SKIPPER_DSH"] = str(fake)
        os.environ["FAKE_DSH_LOG"] = str(self.calls_log)
        os.environ["FAKE_DSH_SESSION_ID"] = SID
        os.environ["FAKE_DSH_PROMPT_LOG"] = str(self.prompt_log)

    def tearDown(self):
        for key in [k for k in os.environ if k.startswith("FAKE_DSH_")]:
            os.environ.pop(key, None)
        os.environ.pop("SKIPPER_DSH", None)

    def calls(self):
        if not self.calls_log.exists():
            return []
        calls = []
        for line in self.calls_log.read_text(encoding="utf-8").splitlines():
            if line == "CALL":
                calls.append([])
            else:
                calls[-1].append(line)
        return calls

    def call(self, subcommand, *args):
        out = StringIO()
        with redirect_stdout(out):
            code = dr.main([subcommand, *args])
        text = out.getvalue().strip()
        return code, json.loads(text) if text else None

    def run_args(self, role="implementer", out_dir=None, model=MODEL, effort="max", *extra):
        argv = [
            "--role", role, "--unit", "US-001", "--worktree", str(self.wt),
            "--prompt-file", str(self.prompt),
            "--out-dir", str(out_dir or (self.tmp / "evidence")),
        ]
        if model is not None:
            argv += ["--model", model, "--effort", effort]
        if "--patch" not in extra:
            argv += ["--patch", str(self.patch)]
        argv += list(extra)
        return self.call("run", *argv)


class ImplementerTests(RunnerTestBase):
    def test_implementer_creates_session_and_correction_reuses_session_id(self):
        patch = self.tmp / "model.patch.yml"
        patch.write_text("[]\n", encoding="utf-8")
        extra_dir = self.tmp / "extra"
        extra_dir.mkdir()
        out_dir = self.tmp / "evidence"
        common = subprocess.run(
            ["git", "-C", str(self.wt), "rev-parse", "--path-format=absolute",
             "--git-common-dir"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        code, out = self.run_args("implementer", out_dir, MODEL, "max",
                                  "--patch", str(patch), "--add-dir", str(extra_dir))
        self.assertEqual(code, 0, out)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(ev["sessionId"], SID)
        self.assertEqual(ev["status"], "completed")
        self.assertEqual(ev["model_requested"], MODEL)
        self.assertEqual(ev["effort_requested"], "max")
        self.assertEqual(ev["mode"], "workspace-write")
        self.assertTrue(ev["verification"]["match"])
        self.assertEqual(ev["problems"], [])
        self.assertIn(common, ev["argv"])
        self.assertIn(str(extra_dir), ev["argv"])
        self.assertEqual(ev["argv"][ev["argv"].index("--patch") + 1], str(patch))
        self.assertEqual(
            ev["argv"][ev["argv"].index("--permission-mode") + 1], "workspace-write"
        )
        self.assertEqual(ev["argv"][ev["argv"].index("--approval-policy") + 1], "never")
        self.assertNotIn("--session-id", ev["argv"])
        self.assertNotIn("implemente a unidade", " ".join(ev["argv"]))
        self.assertEqual(ev["usage"], {
            "input": 10, "output": 2, "cache_read": 5, "cache_write": 1, "reasoning": None,
        })
        self.assertEqual(ev["git_before"]["head"], ev["git"]["head"])
        self.assertIn("head", ev["git_before"])
        self.assertEqual(Path(out["report"]).read_text(encoding="utf-8"),
                         "Relatório final: ok")
        events = Path(out["events"])
        self.assertTrue(events.is_file())
        self.assertTrue(events.name.endswith(".jsonl"))
        self.assertIn('"type":"session"', events.read_text(encoding="utf-8"))
        self.assertEqual(self.prompt_log.read_text(encoding="utf-8"),
                         "implemente a unidade")
        calls = self.calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][calls[0].index("--profile") + 1], "headless")
        self.assertIn("--json", calls[0])

        fixer = self.tmp / "fixer.md"
        fixer.write_text("corrija os achados", encoding="utf-8")
        self.prompt = fixer
        code, out = self.run_args("implementer", out_dir, MODEL, "max",
                                  "--patch", str(patch), "--session-id", SID)
        self.assertEqual(code, 0, out)
        ev2 = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(ev2["sessionId"], SID)
        self.assertEqual(len(list(out_dir.glob("dsh-US-001-implementer-*.json"))), 2)
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertIn("--session-id", calls[1])
        self.assertEqual(calls[1][calls[1].index("--session-id") + 1], SID)
        self.assertEqual(self.prompt_log.read_text(encoding="utf-8"),
                         "corrija os achados")

    def test_dry_run_does_not_execute_or_write_evidence(self):
        out_dir = self.tmp / "dry"
        code, out = self.run_args("implementer", out_dir, MODEL, "max", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.calls(), [])
        self.assertFalse(out_dir.exists())
        self.assertIn("--permission-mode", out["argv"])
        self.assertEqual(out["argv"][out["argv"].index("--patch") + 1], str(self.patch))
        self.assertNotIn("implemente a unidade", " ".join(out["argv"]))

    def test_invalid_explicit_model_effort_and_patch_fail_usage(self):
        cases = (
            (MODEL, "turbo", ["--patch", str(self.patch)]),
            ("muse-ember-1.1", "max", ["--patch", str(self.patch)]),
            (None, "max", ["--patch", str(self.patch)]),
            (MODEL, "max", ["--patch", str(self.tmp / "nao-existe.yml")]),
        )
        for model, effort, extra in cases:
            with self.subTest(model=model, effort=effort, extra=extra):
                argv = [
                    "--role", "implementer", "--unit", "US-001", "--worktree", str(self.wt),
                    "--prompt-file", str(self.prompt), "--out-dir", str(self.tmp / "ev"),
                ]
                if model is not None:
                    argv += ["--model", model, "--effort", effort]
                argv += extra
                code, out = self.call("run", *argv)
                self.assertEqual(code, 2)
                self.assertEqual(out["status"], "usage")
                self.assertEqual(self.calls(), [])


class ReadOnlyTests(RunnerTestBase):
    def test_reviewer_refuses_session_and_read_only_mode(self):
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high",
                                  "--session-id", SID)
        self.assertEqual(code, 2)
        self.assertEqual(out["status"], "usage")
        self.assertEqual(self.calls(), [])

        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 0, out)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(ev["mode"], "read-only")
        self.assertEqual(ev["argv"][ev["argv"].index("--permission-mode") + 1], "read-only")
        self.assertEqual(ev["argv"][ev["argv"].index("--approval-policy") + 1], "never")
        self.assertNotIn("--session-id", ev["argv"])
        self.assertNotIn("--add-dir", ev["argv"])
        common = subprocess.run(
            ["git", "-C", str(self.wt), "rev-parse", "--path-format=absolute",
             "--git-common-dir"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertNotIn(common, ev["argv"])
        self.assertEqual(ev["sessionId"], SID)
        self.assertEqual(ev["status"], "completed")

        code, out = self.run_args("arbiter_risk", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 0, out)
        self.assertEqual(
            json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))["mode"],
            "read-only",
        )

    def test_reviewer_fails_when_worktree_changes(self):
        os.environ["FAKE_DSH_WRITE"] = "1"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 1)
        self.assertTrue(out["worktree_changed"])
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(ev["status"], "failed")
        self.assertFalse(ev["verification"]["match"])
        self.assertTrue(any("somente leitura" in p for p in ev["problems"]))
        self.assertEqual(ev["git_before"]["dirty_files"], 0)
        self.assertGreater(ev["git"]["dirty_files"], 0)

    def test_reviewer_rejects_add_dir_and_detects_edit_in_already_dirty_file(self):
        extra_dir = self.tmp / "extra"
        extra_dir.mkdir()
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high",
                                  "--add-dir", str(extra_dir))
        self.assertEqual(code, 2)
        self.assertEqual(out["status"], "usage")
        self.assertIn("--add-dir", out["error"])
        self.assertEqual(self.calls(), [])

        tracked = self.wt / "foo.txt"
        tracked.write_text("um\n", encoding="utf-8")
        git = ["git", "-C", str(self.wt), "-c", "user.email=a@b", "-c", "user.name=a"]
        subprocess.run([*git, "add", "foo.txt"], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "foo"], check=True)
        tracked.write_text("dois\n", encoding="utf-8")
        os.environ["FAKE_DSH_TOUCH_FILE"] = "foo.txt"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 1, out)
        self.assertTrue(out["worktree_changed"])
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(ev["git_before"]["dirty_files"], 1)
        self.assertEqual(ev["git"]["dirty_files"], 1)
        self.assertEqual(ev["git_before"]["dirty_paths"], ev["git"]["dirty_paths"])
        self.assertNotEqual(ev["git_before"]["dirty_hashes"],
                            ev["git"]["dirty_hashes"])
        self.assertTrue(any("somente leitura" in p for p in ev["problems"]))


class FailureTests(RunnerTestBase):
    def test_missing_final_event_fails(self):
        os.environ["FAKE_DSH_NO_FINAL"] = "1"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 1)
        self.assertEqual(out["status"], "failed")
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(ev["status"], "failed")
        self.assertTrue(any("sem evento final" in p for p in ev["problems"]))
        self.assertTrue(Path(out["events"]).is_file())
        self.assertEqual(Path(out["report"]).read_text(encoding="utf-8"), "")

    def test_empty_report_fails_and_content_field_is_accepted(self):
        os.environ["FAKE_DSH_EMPTY"] = "1"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 1)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(ev["status"], "failed")
        self.assertTrue(any("vazio" in p for p in ev["problems"]))

        os.environ.pop("FAKE_DSH_EMPTY")
        os.environ["FAKE_DSH_TEXT_KEY"] = "content"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 0, out)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(ev["final_text"], "Relatório final: ok")
        self.assertEqual(Path(out["report"]).read_text(encoding="utf-8"),
                         "Relatório final: ok")

    def test_nonzero_exit_fails_even_with_final_event(self):
        os.environ["FAKE_DSH_EXIT"] = "7"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 1)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertTrue(any("código 7" in p for p in ev["problems"]))

    def test_missing_session_id_fails(self):
        os.environ["FAKE_DSH_NO_SESSION"] = "1"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 1)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertIsNone(ev["sessionId"])
        self.assertTrue(any("sessionId" in p for p in ev["problems"]))

    def test_final_requires_reason_kind_completed(self):
        os.environ["FAKE_DSH_REASON_KIND"] = "cancelled"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 1)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertFalse(ev["verification"]["match"])
        self.assertTrue(any("reason.kind='cancelled'" in p for p in ev["problems"]))

        os.environ.pop("FAKE_DSH_REASON_KIND")
        os.environ["FAKE_DSH_NO_REASON"] = "1"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 1)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertFalse(ev["verification"]["match"])
        self.assertTrue(any("reason.kind=None" in p for p in ev["problems"]))

    def test_timeout_preserves_partial_stream_and_fails(self):
        os.environ["FAKE_DSH_SESSION_FIRST"] = "1"
        os.environ["FAKE_DSH_SLEEP"] = "2"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high",
                                  "--timeout-minutes", "0.01")
        self.assertEqual(code, 1, out)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(ev["status"], "failed")
        self.assertEqual(ev["sessionId"], SID)
        self.assertFalse(ev["verification"]["match"])
        self.assertTrue(any("timeout" in p for p in ev["problems"]))
        self.assertTrue(any("sem evento final" in p for p in ev["problems"]))
        events = Path(out["events"]).read_text(encoding="utf-8")
        self.assertIn('"type":"session"', events)
        self.assertNotIn('"type":"final"', events)
        self.assertEqual(Path(out["report"]).read_text(encoding="utf-8"), "")

    def test_final_content_as_text_blocks(self):
        os.environ["FAKE_DSH_CONTENT_BLOCKS"] = "1"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 0, out)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(ev["final_text"], "Relatório final: ok final")
        self.assertEqual(Path(out["report"]).read_text(encoding="utf-8"),
                         "Relatório final: ok final")

    def test_limit_error_exits_4_with_limit_evidence(self):
        from datetime import datetime

        os.environ["FAKE_DSH_LIMIT"] = "1"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 4, out)
        self.assertEqual(out["status"], "failed")
        self.assertEqual(out["limit"]["kind"], "rate_limit")
        self.assertEqual(out["limit"]["provider"], "dsh")
        self.assertIsNotNone(datetime.fromisoformat(out["limit"]["reset_at"]).tzinfo)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(ev["status"], "failed")
        self.assertEqual(ev["limit"], out["limit"])

    def test_quota_text_in_tool_error_report_is_not_limit(self):
        os.environ["FAKE_DSH_REPORT_QUOTA"] = "1"
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high")
        self.assertEqual(code, 1, out)
        self.assertEqual(out["status"], "failed")
        self.assertIsNone(out["limit"])
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertIsNone(ev["limit"])


class DeliveryAndProfileTests(RunnerTestBase):
    def test_delivery_file_outputs_final_result(self):
        delivery = self.tmp / "delivery.json"
        payload = {"review_id": "r1", "candidate": {"id": "cand-1"}}
        delivery.write_text(json.dumps(payload), encoding="utf-8")
        code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high",
                                  "--delivery-file", str(delivery))
        self.assertEqual(code, 0, out)
        self.assertIsNotNone(out["final_result"])
        result = json.loads(Path(out["final_result"]).read_text(encoding="utf-8"))
        self.assertEqual(result["delivery"], payload)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["verification"]["match"])
        self.assertIn("git_before", result)
        self.assertIn("git", result)
        self.assertEqual(result["final_text"], "Relatório final: ok")
        self.assertEqual(result["sessionId"], SID)

        before = len(self.calls())
        bad = self.tmp / "bad-delivery.json"
        bad.write_text("não é json", encoding="utf-8")
        bad_list = self.tmp / "list-delivery.json"
        bad_list.write_text("[1, 2]\n", encoding="utf-8")
        for path in (bad, bad_list, self.tmp / "missing-delivery.json"):
            with self.subTest(delivery=str(path)):
                code, out = self.run_args("reviewer", self.tmp / "ev", REVIEW_MODEL, "high",
                                          "--delivery-file", str(path))
                self.assertEqual(code, 2)
                self.assertEqual(out["status"], "usage")
                self.assertEqual(len(self.calls()), before)

    def test_profile_valid_invalid_and_family(self):
        self.assertIn("dsh", sk_profiles.RUNNERS)
        for harness in sk_profiles.HARNESSES:
            for role in dr.EXTERNAL_ROLES:
                with self.subTest(harness=harness, role=role):
                    sk_state.validate_profile({
                        "harness": harness,
                        "roles": {role: {
                            "model": REVIEW_MODEL, "effort": "high", "runner": "dsh",
                        }},
                    }, require_codex_roles=False)
        for effort in sk_state.DSH_EFFORTS:
            sk_state.validate_profile({
                "harness": "claude",
                "roles": {"reviewer": {
                    "model": REVIEW_MODEL, "effort": effort, "runner": "dsh",
                }},
            }, require_codex_roles=False)
        bad = (
            {"role": "orchestrator", "model": REVIEW_MODEL, "effort": "high"},
            {"role": "orchestrator_risk", "model": REVIEW_MODEL, "effort": "high"},
            {"role": "reviewer", "model": "muse-ember-1.1", "effort": "high"},
            {"role": "reviewer", "model": "gpt-6.2-sol", "effort": "high"},
            {"role": "reviewer", "model": REVIEW_MODEL, "effort": "turbo"},
            {"role": "reviewer", "model": REVIEW_MODEL, "effort": "none"},
        )
        for case in bad:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    sk_state.validate_profile({
                        "harness": "claude",
                        "roles": {case["role"]: {
                            "model": case["model"], "effort": case["effort"],
                            "runner": "dsh",
                        }},
                    }, require_codex_roles=False)
        same_family = {
            "harness": "claude", "table_version": 1,
            "roles": {
                "implementer": {"model": MODEL, "effort": "max", "runner": "dsh"},
                "reviewer": {"model": MODEL, "effort": "high", "runner": "dsh"},
            },
        }
        with self.assertRaises(ValueError):
            sk_state.validate_profile(same_family)

        config = {"agents": {"claude": {"normal": {"reviewer": {
            "model": REVIEW_MODEL, "effort": "high", "runner": "dsh",
        }}}}}
        resolved = sk_profiles.resolve("claude", config)
        self.assertEqual(resolved["roles"]["reviewer"]["runner"], "dsh")
        sk_state.validate_profile(resolved)

    def test_run_reads_profile_from_state_and_rejects_wrong_runner(self):
        profile = {
            "harness": "claude",
            "source": "test",
            "table_version": 1,
            "roles": {
                "orchestrator": {"model": "claude-opus-5-5", "effort": "medium"},
                "implementer": {"model": MODEL, "effort": "max", "runner": "dsh"},
                "reviewer": {"model": REVIEW_MODEL, "effort": "high", "runner": "dsh"},
                "arbiter": {"model": "claude-opus-5-5", "effort": "high"},
                "arbiter_risk": {"model": REVIEW_MODEL, "effort": "high", "runner": "dsh"},
            },
        }
        sk_state.validate_profile(profile)
        run = self.tmp / "run"
        run.mkdir()
        (run / "state.json").write_text(json.dumps({
            "profile": profile,
            "orchestrator": {
                "harness": "claude", "session_id": "s", "model": "claude-opus-5-5",
                "effort": "medium",
            },
        }), encoding="utf-8")
        code, out = self.run_args("reviewer", self.tmp / "ev", None, None,
                                  "--run", str(run))
        self.assertEqual(code, 0, out)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual(ev["model_requested"], REVIEW_MODEL)
        self.assertEqual(ev["effort_requested"], "high")

        code, out = self.run_args("arbiter", self.tmp / "ev", None, None,
                                  "--run", str(run))
        self.assertEqual(code, 2)
        self.assertEqual(out["status"], "usage")
        code, out = self.run_args("arbiter_risk", self.tmp / "ev", None, None,
                                  "--run", str(run))
        self.assertEqual(code, 0, out)
        ev = json.loads(Path(out["evidence"]).read_text(encoding="utf-8"))
        self.assertEqual((ev["role"], ev["model_requested"], ev["effort_requested"]),
                         ("arbiter_risk", REVIEW_MODEL, "high"))
        self.assertEqual(ev["mode"], "read-only")
        code, out = self.run_args("implementer", self.tmp / "ev", MODEL, "max",
                                  "--run", str(run))
        self.assertEqual(code, 2)
        self.assertEqual(out["status"], "usage")

        code, out = self.call("probe", "--run", str(run), "--role", "reviewer")
        self.assertEqual(code, 2)
        self.assertEqual(out["status"], "usage")
        self.assertIn("--patch", out["error"])
        code, out = self.call("probe", "--run", str(run), "--role", "reviewer",
                              "--patch", str(self.patch))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["status"], "ok")

    def test_patch_required_for_run_and_probe_with_model_or_effort(self):
        out_dir = self.tmp / "ev"
        base = [
            "run", "--role", "reviewer", "--unit", "US-001", "--worktree", str(self.wt),
            "--prompt-file", str(self.prompt), "--out-dir", str(out_dir),
            "--model", REVIEW_MODEL, "--effort", "high",
        ]
        code, out = self.call(*base)
        self.assertEqual(code, 2)
        self.assertEqual(out["status"], "usage")
        self.assertIn("--patch", out["error"])
        self.assertEqual(self.calls(), [])

        code, out = self.call("probe", "--model", MODEL, "--effort", "max")
        self.assertEqual(code, 2)
        self.assertEqual(out["status"], "usage")
        self.assertIn("--patch", out["error"])
        code, out = self.call("probe", "--effort", "max")
        self.assertEqual(code, 2)
        self.assertEqual(out["status"], "usage")
        self.assertEqual(self.calls(), [])

        code, out = self.call("probe")
        self.assertEqual(code, 0, out)
        self.assertEqual(out["status"], "ok")
        self.assertNotIn("--patch", self.calls()[0])

    def test_probe_checks_binary_and_minimal_execution(self):
        patch = self.tmp / "probe.patch.yml"
        patch.write_text("[]\n", encoding="utf-8")
        code, out = self.call("probe", "--model", MODEL, "--effort", "max",
                              "--patch", str(patch))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["status"], "ok")
        self.assertEqual(out["sessionId"], SID)
        self.assertEqual(out["final_text"], "Relatório final: ok")
        call = self.calls()[0]
        self.assertEqual(call[call.index("--profile") + 1], "headless")
        self.assertIn("--json", call)
        self.assertEqual(call[call.index("--permission-mode") + 1], "read-only")
        self.assertEqual(call[call.index("--approval-policy") + 1], "never")
        self.assertEqual(call[call.index("--patch") + 1], str(patch))
        self.assertEqual(self.prompt_log.read_text(encoding="utf-8"),
                         dr.PROBE_PROMPT)

        os.environ["FAKE_DSH_NO_FINAL"] = "1"
        code, out = self.call("probe", "--model", MODEL, "--effort", "max",
                              "--patch", str(patch))
        self.assertEqual(code, 1)
        self.assertEqual(out["status"], "failed")
        self.assertIn("sem evento final", out["error"])

        os.environ["SKIPPER_DSH"] = str(self.tmp / "missing-dsh")
        code, out = self.call("probe", "--model", MODEL, "--effort", "max",
                              "--patch", str(patch))
        self.assertEqual(code, 2)
        self.assertEqual(out["status"], "usage")

        code, out = self.call("probe", "--model", MODEL, "--effort", "turbo",
                              "--patch", str(patch))
        self.assertEqual(code, 2)
        self.assertEqual(out["status"], "usage")


if __name__ == "__main__":
    unittest.main()
