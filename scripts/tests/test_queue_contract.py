#!/usr/bin/env python3
"""Contrato único de fila: CLI `sk_queue.py`, envelope `schema: 1` e leitura por ref Git."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sk_queue
from queue_helpers import (
    FIXTURES,
    SCRIPTS,
    copy_fixture,
    git,
    git_repo_from_fixture,
    resolve_cli,
    run_script,
    write_file,
)


class ContractEnvelopeTests(unittest.TestCase):
    def assert_valid(self, envelope, parser):
        self.assertIs(sk_queue.validate_envelope(envelope), envelope)
        self.assertEqual(envelope["schema"], 1)
        self.assertEqual(envelope["parser"], parser)
        self.assertEqual(
            set(envelope),
            {
                "schema",
                "repo",
                "parser",
                "source_ref",
                "source_sha",
                "selector",
                "scope",
                "ordering",
                "units",
            },
        )
        ids = [unit["id"] for unit in envelope["units"]]
        self.assertEqual(envelope["scope"]["unit_ids"], ids)
        unit_keys = {
            "id",
            "kind",
            "title",
            "source_path",
            "source_status",
            "status",
            "done",
            "dropped",
            "runnable",
            "checks",
            "depends_on",
            "decision_gates",
            "external_dependencies",
            "risk",
            "facets",
            "definition_digest",
            "extra",
        }
        for unit in envelope["units"]:
            self.assertEqual(set(unit), unit_keys)
            self.assertEqual(unit["done"], unit["status"] == "delivered")
            self.assertEqual(unit["dropped"], unit["status"] in {"dropped", "retired"})
            self.assertEqual(unit["runnable"], unit["status"] in {"ready", "in_progress"})
            self.assertIn(unit["risk"]["level"], {"normal", "complexo"})
            self.assertIn(unit["risk"]["source"], {"parser", "pre_voo", "override"})
            self.assertEqual(len(unit["definition_digest"]), 64)
            self.assertIn("foundation", unit["facets"])

    def test_three_parsers_emit_the_same_valid_envelope_shape(self):
        stories = resolve_cli(FIXTURES / "stories_md", "--phase", "10", ref="")
        backlog = resolve_cli(FIXTURES / "backlog_dir", "--epic", "EP-001", ref="")
        cc = resolve_cli(FIXTURES / "cc_plan", "--phase", "M-DESIGN", ref="")
        self.assert_valid(stories, "stories_md")
        self.assert_valid(backlog, "backlog_dir")
        self.assert_valid(cc, "cc_plan")
        self.assertEqual(stories["source_ref"], "")
        self.assertEqual(stories["source_sha"], "")
        self.assertEqual(stories["scope"]["unit_ids"], ["US-001", "US-002", "US-003", "BUG-002"])
        self.assertEqual(
            backlog["scope"]["unit_ids"],
            ["US-003", "US-001", "US-002", "US-005", "TASK-001", "TASK-002"],
        )
        self.assertEqual(cc["scope"]["unit_ids"], ["CC-US-003", "CC-US-004"])
        self.assertEqual(cc["ordering"]["policy"], "plan-order-v1")
        self.assertEqual(stories["ordering"]["policy"], "document-order-v1")
        self.assertEqual(backlog["ordering"]["policy"], "backlog-order-v1")

    def test_show_uses_the_same_parser_and_source(self):
        stories = run_script(
            "sk_queue.py",
            "show",
            "--repo",
            FIXTURES / "stories_md",
            "--ref",
            "",
            "--unit",
            "US-002",
        )
        self.assertEqual(stories.returncode, 0, stories.stderr)
        self.assertIn("## US-002 — Núcleo Android", stories.stdout)
        bug = run_script(
            "sk_queue.py",
            "show",
            "--repo",
            FIXTURES / "stories_md",
            "--ref",
            "",
            "--unit",
            "BUG-002",
        )
        self.assertEqual(bug.returncode, 0, bug.stderr)
        self.assertIn("## BUG-002", bug.stdout)
        backlog = run_script(
            "sk_queue.py",
            "show",
            "--repo",
            FIXTURES / "backlog_dir",
            "--ref",
            "",
            "--unit",
            "US-004",
        )
        self.assertEqual(backlog.returncode, 0, backlog.stderr)
        self.assertIn("title: Sem épico", backlog.stdout)
        cc = run_script(
            "sk_queue.py",
            "show",
            "--repo",
            FIXTURES / "cc_plan",
            "--ref",
            "",
            "--unit",
            "US 4",
        )
        self.assertEqual(cc.returncode, 0, cc.stderr)
        self.assertIn("# CC-US-004 — Quarta unidade sintética", cc.stdout)


class GitRefIsolationTests(unittest.TestCase):
    def test_all_parsers_read_the_git_ref_and_ignore_dirty_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = [
                ("stories_md", ("--phase", "10"), "STORIES.md", "US-001", "Base iOS"),
                ("backlog_dir", ("--epic", "EP-001"), "docs/product/backlog/stories/US-002-segunda.md", "US-002", "Segunda"),
                ("cc_plan", ("--phase", "M1"), "docs/execution/units/CC-US-002.md", "CC-US-002", "Segunda unidade sintética"),
            ]
            for index, (parser, selector, rel, unit_id, original_title) in enumerate(cases):
                with self.subTest(parser=parser):
                    repo = git_repo_from_fixture(parser, Path(tmp) / f"case-{index}", default_ref="origin/main")
                    target = repo / rel
                    text = target.read_text(encoding="utf-8")
                    target.write_text(
                        text.replace(original_title, "Título alterado na árvore"), encoding="utf-8"
                    )
                    # Sem --ref: usa [queue] ref = origin/main (default do adaptador).
                    envelope = resolve_cli(repo, *selector)
                    self.assertEqual(envelope["source_ref"], "origin/main")
                    self.assertEqual(len(envelope["source_sha"]), 40)
                    unit = next(item for item in envelope["units"] if item["id"] == unit_id)
                    self.assertEqual(unit["title"], original_title)
                    # Com --ref "": lê o diretório e enxerga a mutação.
                    dirty = resolve_cli(repo, *selector, ref="")
                    dirty_unit = next(u for u in dirty["units"] if u["id"] == unit_id)
                    self.assertEqual(dirty_unit["title"], "Título alterado na árvore")
                    self.assertEqual(dirty["source_ref"], "")
                    self.assertEqual(dirty["source_sha"], "")

    def test_show_also_reads_the_git_ref_not_the_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = git_repo_from_fixture("backlog_dir", tmp, default_ref="origin/main")
            path = repo / "docs/product/backlog/stories/US-002-segunda.md"
            path.write_text(
                "---\nid: US-002\ntitle: Alterada\nstate: done\nepic: EP-001\n---\n",
                encoding="utf-8",
            )
            proc = run_script(
                "sk_queue.py", "show", "--repo", repo, "--unit", "US-002"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("title: Segunda", proc.stdout)
            self.assertNotIn("Alterada", proc.stdout)


class ExplicitConfigTests(unittest.TestCase):
    def test_explicit_config_file_outside_repo_selects_parser_and_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "adapter.skipper.toml"
            config.write_text(
                "[project]\nid = \"demo\"\n\n"
                "[queue]\nparser = \"stories-md\"\nref = \"\"\n\n"
                "[queue.options]\nstories_file = \"STORIES.md\"\n"
                "bugs_file = \"BUG_REPORTS.md\"\nspec_file = \"SPEC.md\"\n"
                "include_phase_bugs = false\n",
                encoding="utf-8",
            )
            envelope = resolve_cli(FIXTURES / "stories_md", "--phase", "10", config=config)
            self.assertEqual(envelope["parser"], "stories_md")
            self.assertEqual(envelope["scope"]["unit_ids"], ["US-001", "US-002", "US-003"])
            self.assertNotIn("BUG-002", envelope["scope"]["unit_ids"])

    def test_missing_explicit_config_and_unknown_parser_fail_clearly(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nao-existe.toml"
            proc = run_script(
                "sk_queue.py",
                "resolve",
                "--repo",
                FIXTURES / "stories_md",
                "--config",
                missing,
                "--phase",
                "10",
                "--ref",
                "",
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("adaptador", proc.stderr)
            bad = Path(tmp) / "bad.toml"
            bad.write_text(
                "[project]\nid = \"demo\"\n[queue]\nparser = \"desconhecido\"\nref = \"\"\n",
                encoding="utf-8",
            )
            proc = run_script(
                "sk_queue.py",
                "resolve",
                "--repo",
                FIXTURES / "stories_md",
                "--config",
                bad,
                "--phase",
                "10",
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("parser", proc.stderr)

    def test_unknown_queue_options_are_rejected_citing_the_key_for_all_parsers(self):
        from queue_parsers import backlog_dir, cc_plan, stories_md

        cases = (
            (stories_md, FIXTURES / "stories_md", {"kind": "phase", "phase": "10"}),
            (backlog_dir, FIXTURES / "backlog_dir", {"kind": "epic", "epic": "EP-001"}),
            (cc_plan, FIXTURES / "cc_plan", {"kind": "milestone", "phase": "M-DESIGN"}),
        )
        for module, repo, selector in cases:
            with self.subTest(parser=module.__name__), self.assertRaises(ValueError) as caught:
                module.resolve(str(repo), "", {"opcao_desconhecida": True}, selector)
            self.assertIn("opcao_desconhecida", str(caught.exception))

    def test_repository_config_default_ref_is_origin_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = git_repo_from_fixture("backlog_dir", tmp, default_ref="origin/main")
            envelope = resolve_cli(repo, "--units", "US-002")
            self.assertEqual(envelope["source_ref"], "origin/main")
            self.assertEqual(len(envelope["source_sha"]), 40)


class ValidateEnvelopeTests(unittest.TestCase):
    def setUp(self):
        self.envelope = resolve_cli(
            FIXTURES / "stories_md", "--phase", "10", ref=""
        )

    def test_rejects_broken_top_level_and_types(self):
        bad_cases = []
        for key in ("schema", "repo", "parser", "source_sha", "units"):
            broken = copy.deepcopy(self.envelope)
            del broken[key]
            bad_cases.append(broken)
        broken = copy.deepcopy(self.envelope)
        broken["schema"] = 2
        bad_cases.append(broken)
        broken = copy.deepcopy(self.envelope)
        broken["parser"] = "outro"
        bad_cases.append(broken)
        broken = copy.deepcopy(self.envelope)
        broken["sobra"] = 1
        bad_cases.append(broken)
        broken = copy.deepcopy(self.envelope)
        broken["selector"]["kind"] = "tudo"
        bad_cases.append(broken)
        broken = copy.deepcopy(self.envelope)
        broken["selector"]["include_deps"] = 1
        bad_cases.append(broken)
        broken = copy.deepcopy(self.envelope)
        broken["scope"]["unit_ids"] = []
        bad_cases.append(broken)
        broken = copy.deepcopy(self.envelope)
        broken["ordering"]["digest"] = "xyz"
        bad_cases.append(broken)
        for broken in bad_cases:
            with self.subTest(broken=broken.get("schema")):
                with self.assertRaises(ValueError):
                    sk_queue.validate_envelope(broken)

    def test_rejects_tampered_ordering_digest_and_priority_facts(self):
        broken = copy.deepcopy(self.envelope)
        broken["ordering"]["digest"] = "0" * 64
        with self.assertRaises(ValueError):
            sk_queue.validate_envelope(broken)
        broken = copy.deepcopy(self.envelope)
        broken["ordering"]["priority_ids"] = list(
            reversed(broken["ordering"]["priority_ids"])
        )
        with self.assertRaises(ValueError):
            sk_queue.validate_envelope(broken)
        broken = copy.deepcopy(self.envelope)
        broken["units"][0]["depends_on"] = ["US-999"]
        with self.assertRaises(ValueError):
            sk_queue.validate_envelope(broken)

    def test_rejects_inconsistent_units(self):
        broken = copy.deepcopy(self.envelope)
        broken["units"][0]["done"] = True
        with self.assertRaises(ValueError):
            sk_queue.validate_envelope(broken)
        broken = copy.deepcopy(self.envelope)
        broken["units"][0]["id"] = broken["units"][1]["id"]
        with self.assertRaises(ValueError):
            sk_queue.validate_envelope(broken)
        broken = copy.deepcopy(self.envelope)
        broken["units"][0]["status"] = "feito"
        with self.assertRaises(ValueError):
            sk_queue.validate_envelope(broken)
        broken = copy.deepcopy(self.envelope)
        broken["units"][0]["checks"]["open"] = 9
        with self.assertRaises(ValueError):
            sk_queue.validate_envelope(broken)
        broken = copy.deepcopy(self.envelope)
        broken["units"][0]["risk"]["level"] = "alto"
        with self.assertRaises(ValueError):
            sk_queue.validate_envelope(broken)
        broken = copy.deepcopy(self.envelope)
        broken["units"][0]["definition_digest"] = "sha1"
        with self.assertRaises(ValueError):
            sk_queue.validate_envelope(broken)
        broken = copy.deepcopy(self.envelope)
        broken["scope"]["unit_ids"] = list(reversed(broken["scope"]["unit_ids"]))
        with self.assertRaises(ValueError):
            sk_queue.validate_envelope(broken)


if __name__ == "__main__":
    unittest.main()
