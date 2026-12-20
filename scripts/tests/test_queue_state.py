#!/usr/bin/env python3
"""`sk_state.py init` com o envelope `schema: 1` e mapeamento para o estado do run."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sk_state
from queue_helpers import FIXTURES, resolve_cli, run_script


class EnvelopeToStateTests(unittest.TestCase):
    def test_stories_envelope_maps_facets_risk_paths_and_statuses(self):
        envelope = resolve_cli(FIXTURES / "stories_md", "--phase", "10", ref="")
        queue = sk_state.queue_from_resolved(envelope)
        by_id = {item["id"]: item for item in queue}
        self.assertEqual(
            [(item["id"], item["status"]) for item in queue],
            [
                ("US-001", "partial"),
                ("US-002", "pending"),
                ("US-003", "merged"),
                ("BUG-002", "pending"),
            ],
        )
        self.assertEqual(by_id["US-001"]["platform"], "ios")
        self.assertEqual(by_id["US-001"]["open_criteria"], 1)
        self.assertEqual(by_id["US-001"]["kind"], "story")
        self.assertEqual(by_id["US-001"]["path"], "STORIES.md")
        self.assertEqual(by_id["US-001"]["risk"], "normal")
        self.assertEqual(by_id["US-001"]["phase"], "10.1")
        self.assertEqual(by_id["US-002"]["platform"], "android")
        self.assertTrue(by_id["US-002"]["foundation"])
        self.assertEqual(by_id["US-002"]["risk"], "alto")
        self.assertEqual(by_id["US-002"]["risk_source"], "parser")
        self.assertIn("[fundação]", by_id["US-002"]["risk_reasons"])
        self.assertTrue(by_id["US-002"]["runnable"])
        self.assertTrue(by_id["US-003"]["opus"])
        self.assertEqual(by_id["US-003"]["risk"], "alto")
        self.assertEqual(by_id["US-003"]["status"], "merged")
        self.assertIsNone(by_id["US-003"]["pr"])
        self.assertEqual(by_id["BUG-002"]["kind"], "bug")
        self.assertEqual(by_id["BUG-002"]["path"], "BUG_REPORTS.md")
        self.assertEqual(by_id["BUG-002"]["platform"], "android")

    def test_backlog_and_cc_envelopes_map_kinds_dependencies_and_dropped(self):
        backlog = sk_state.queue_from_resolved(
            resolve_cli(FIXTURES / "backlog_dir", "--epic", "EP-001", ref="")
        )
        by_id = {item["id"]: item for item in backlog}
        self.assertEqual(by_id["US-001"]["status"], "merged")
        self.assertEqual(by_id["TASK-002"]["status"], "skipped")
        self.assertEqual(by_id["TASK-001"]["kind"], "task")
        self.assertEqual(by_id["US-005"]["risk"], "normal")
        self.assertEqual(by_id["US-005"]["risk_source"], "pre_voo")
        self.assertEqual(by_id["US-005"]["platform"], "")
        self.assertEqual(by_id["US-002"]["phase"], "EP-001")
        self.assertEqual(by_id["US-002"]["path"], "docs/product/backlog/stories/US-002-segunda.md")
        self.assertFalse(by_id["TASK-002"]["runnable"])

        cc = sk_state.queue_from_resolved(
            resolve_cli(
                FIXTURES / "cc_plan",
                "--phase",
                "M-DESIGN",
                "--include-deps",
                ref="",
            )
        )
        cc_by_id = {item["id"]: item for item in cc}
        self.assertEqual(
            [item["id"] for item in cc],
            ["CC-US-003", "CC-US-001", "CC-US-002", "CC-US-004"],
        )
        # Declarado delivered sem prova vira implemented e o init não grava merged.
        self.assertEqual(cc_by_id["CC-US-001"]["status"], "pending")
        self.assertEqual(cc_by_id["CC-US-003"]["platform"], "")
        self.assertEqual(cc_by_id["CC-US-002"]["decision_gates"], ["DEC-001"])
        self.assertEqual(cc_by_id["CC-US-002"]["depends_on"], ["CC-US-001"])
        self.assertEqual(cc_by_id["CC-US-003"]["kind"], "story")
        self.assertEqual(cc_by_id["CC-US-003"]["risk"], "normal")
        self.assertEqual(cc_by_id["CC-US-003"]["risk_source"], "pre_voo")
        self.assertEqual(len(cc_by_id["CC-US-003"]["definition_digest"]), 64)
        self.assertEqual(cc_by_id["CC-US-003"]["phase"], "M-DESIGN")

    def test_envelope_with_ambos_is_refused_with_p5_1(self):
        envelope = resolve_cli(FIXTURES / "backlog_dir", "--units", "US-002", ref="")
        envelope["units"][0]["facets"]["platform"] = "ambos"
        with (
            self.assertRaises(SystemExit),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            sk_state.queue_from_resolved(envelope)
        self.assertIn("P5.1", err.getvalue())

    def test_init_accepts_envelope_and_rejects_invalid_envelope(self):
        envelope = resolve_cli(FIXTURES / "backlog_dir", "--units", "US-002", ref="")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "runs"
            queue_file = Path(tmp) / "queue.json"
            queue_file.write_text(json.dumps(envelope), encoding="utf-8")
            args = sk_state.build_parser().parse_args(
                [
                    "init",
                    "--root",
                    str(root),
                    "--run-id",
                    "run-envelope",
                    "--scope",
                    "US-002",
                    "--kind",
                    "single",
                    "--queue-file",
                    str(queue_file),
                    "--canonical",
                    str(FIXTURES / "backlog_dir"),
                    "--author-confirmation", "Confirmo (teste)", "--orchestrator-session",
                    "ses-teste",
                    "--effort",
                    "high",
                ]
            )
            with contextlib.redirect_stdout(io.StringIO()) as out:
                args.func(args)
            run_dir = Path(out.getvalue().strip())
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["scope"]["us_ids"], ["US-002"])
            item = state["queue"][0]
            self.assertEqual(
                (item["id"], item["kind"], item["phase"], item["risk"]),
                ("US-002", "story", "EP-001", "normal"),
            )
            self.assertEqual(
                item["path"], "docs/product/backlog/stories/US-002-segunda.md"
            )
            self.assertEqual(item["depends_on"], [])
            self.assertEqual(item["definition_digest"], envelope["units"][0]["definition_digest"])
            self.assertEqual(
                state["queue_source"],
                {
                    "parser": envelope["parser"],
                    "source_sha": envelope["source_sha"],
                    "ordering": envelope["ordering"],
                },
            )
            self.assertEqual(item["platform"], "")

            broken = dict(envelope)
            broken["units"] = []
            queue_file.write_text(json.dumps(broken), encoding="utf-8")
            bad_args = sk_state.build_parser().parse_args(
                [
                    "init",
                    "--root",
                    str(root),
                    "--run-id",
                    "run-broken",
                    "--scope",
                    "US-002",
                    "--kind",
                    "single",
                    "--queue-file",
                    str(queue_file),
                    "--canonical",
                    str(FIXTURES / "backlog_dir"),
                    "--author-confirmation", "Confirmo (teste)", "--orchestrator-session",
                    "ses-teste",
                    "--effort",
                    "high",
                ]
            )
            with (
                self.assertRaises(SystemExit),
                contextlib.redirect_stderr(io.StringIO()) as err,
            ):
                bad_args.func(bad_args)
            self.assertIn("envelope", err.getvalue())
            self.assertFalse((root / "run-broken" / "state.json").exists())

    def test_state_only_translates_envelope_risk_and_preserves_empty_platform(self):
        envelope = resolve_cli(FIXTURES / "stories_md", "--phase", "10", ref="")
        normal = json.loads(json.dumps(envelope))
        for unit in normal["units"]:
            if unit["id"] == "US-002":
                unit["facets"]["foundation"] = True
                unit["facets"]["opus_marker"] = True
                unit["facets"]["opus"] = False
                unit["facets"]["platform"] = "android"
                unit["risk"] = {"level": "normal", "source": "pre_voo", "reasons": []}
        queue = sk_state.queue_from_resolved(normal)
        by_id = {item["id"]: item for item in queue}
        self.assertEqual(by_id["US-002"]["risk"], "normal")
        complexo = json.loads(json.dumps(envelope))
        for unit in complexo["units"]:
            if unit["id"] == "US-001":
                unit["risk"] = {"level": "complexo", "source": "parser", "reasons": ["[Opus]"]}
        queue = sk_state.queue_from_resolved(complexo)
        by_id = {item["id"]: item for item in queue}
        self.assertEqual(by_id["US-001"]["risk"], "alto")
        self.assertEqual(by_id["US-001"]["risk_reasons"], ["[Opus]"])
        empty = resolve_cli(FIXTURES / "cc_plan", "--phase", "M1", ref="")
        platform_item = sk_state.queue_from_resolved(empty)[0]
        self.assertEqual(platform_item["platform"], "")

    def test_cc_declared_delivered_never_becomes_merged_at_init(self):
        envelope = resolve_cli(FIXTURES / "cc_plan", "--phase", "M1", ref="")
        queue = sk_state.queue_from_resolved(envelope)
        by_id = {item["id"]: item for item in queue}
        self.assertEqual(by_id["CC-US-001"]["status"], "pending")
        self.assertEqual(by_id["CC-US-001"]["notes"], "")
        self.assertTrue(by_id["CC-US-001"]["ready"] is False)

    def test_runtime_copy_includes_queue_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            (run_dir / "state.json").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "run_id": "run",
                        "status": "running",
                        "orchestrator": {"harness": "claude", "session_id": "ses"},
                    }
                ),
                encoding="utf-8",
            )
            proc = run_script(
                "sk_state.py",
                "arm",
                "--run",
                run_dir,
                "--cron-id",
                "cron-1",
                "--session",
                "ses",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            runtime = run_dir / "runtime"
            self.assertTrue((runtime / "queue_parsers" / "stories_md.py").is_file())
            self.assertTrue((runtime / "sk_queue.py").is_file())


class LegacyCompatibilityTests(unittest.TestCase):
    def test_legacy_us_list_still_works(self):
        queue = sk_state.queue_from_resolved(
            [
                {"id": "US-001", "platform": "ios", "open": 1, "total": 1},
                {"id": "US-002", "platform": "android", "foundation": True, "open": 1, "total": 1},
            ]
        )
        self.assertEqual(
            [(q["id"], q["status"], q["risk"]) for q in queue],
            [("US-001", "pending", "normal"), ("US-002", "pending", "alto")],
        )


if __name__ == "__main__":
    unittest.main()
