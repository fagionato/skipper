#!/usr/bin/env python3
"""Parser `backlog_dir`: épico, faixa, lista mista e estados do frontmatter no envelope único."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import hashlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sk_queue
import sk_state
from queue_parsers import backlog_dir
from queue_helpers import (
    FIXTURES,
    commit_all,
    copy_fixture,
    git,
    run_script,
    write_file,
)


class BacklogDirTestBase(unittest.TestCase):
    def fixture_repo(self, tmp):
        return copy_fixture("backlog_dir", Path(tmp) / "repo")

    def resolve(self, repo, selector, options=None):
        envelope = backlog_dir.resolve(str(repo), "", options, selector)
        sk_queue.validate_envelope(envelope)
        return envelope

    def by_id(self, envelope):
        return {unit["id"]: unit for unit in envelope["units"]}


class QueueTests(BacklogDirTestBase):
    def test_epic_orders_cited_units_then_frontmatter_ones_stories_first(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            data = self.resolve(repo, {"kind": "epic", "epic": "ep-1"})
            self.assertEqual(data["selector"]["kind"], "epic")
            self.assertEqual(
                data["scope"]["unit_ids"],
                ["US-003", "US-001", "US-002", "US-005", "TASK-001", "TASK-002"],
            )
            by_id = self.by_id(data)
            self.assertEqual(by_id["US-001"]["status"], "delivered")
            self.assertTrue(by_id["US-001"]["done"])
            self.assertEqual(by_id["US-005"]["status"], "in_progress")
            self.assertEqual(by_id["TASK-002"]["status"], "dropped")
            self.assertTrue(by_id["TASK-002"]["dropped"])
            self.assertEqual(
                (by_id["US-002"]["facets"]["priority"], by_id["US-002"]["facets"]["epic"]),
                ("P1", "EP-001"),
            )
            self.assertEqual(by_id["TASK-001"]["kind"], "task")
            for unit in data["units"]:
                self.assertEqual(unit["risk"], {"level": "normal", "source": "pre_voo", "reasons": []})
            self.assertEqual(data["ordering"]["policy"], "backlog-order-v1")

    def test_units_keep_given_order_and_read_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            data = self.resolve(repo, {"kind": "units", "units": "BUG-2, bug-1"})
            self.assertEqual(data["selector"]["kind"], "bugs")
            self.assertEqual([u["id"] for u in data["units"]], ["BUG-002", "BUG-001"])
            by_id = self.by_id(data)
            self.assertTrue(by_id["BUG-002"]["dropped"])
            self.assertEqual(by_id["BUG-002"]["status"], "dropped")
            self.assertEqual(by_id["BUG-001"]["status"], "in_progress")
            self.assertTrue(by_id["BUG-001"]["runnable"])
            self.assertEqual(by_id["BUG-001"]["checks"], {"total": 1, "open": 1})
            single = self.resolve(repo, {"kind": "units", "units": "US-4"})
            self.assertEqual(single["selector"]["kind"], "single")
            self.assertEqual(single["units"][0]["status"], "todo")
            self.assertFalse(single["units"][0]["runnable"])
            mixed = self.resolve(repo, {"kind": "units", "units": "US-4,TASK-1"})
            self.assertEqual(mixed["selector"]["kind"], "units")
            self.assertEqual([u["kind"] for u in mixed["units"]], ["story", "task"])

    def test_range_is_numeric_and_of_one_type(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            data = self.resolve(repo, {"kind": "range", "from": "US-4", "to": "US-2"})
            self.assertEqual(
                [u["id"] for u in data["units"]], ["US-002", "US-003", "US-004"]
            )
            with self.assertRaises(ValueError):
                self.resolve(repo, {"kind": "range", "from": "US-1", "to": "TASK-1"})
            with self.assertRaises(ValueError):
                self.resolve(repo, {"kind": "range", "from": "US-001", "to": "US-099"})

    def test_missing_repeated_or_invalid_unit_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            for selector in (
                {"kind": "units", "units": "BUG-001,BUG-099"},
                {"kind": "units", "units": "BUG-001,BUG-1"},
                {"kind": "units", "units": "EP-001"},
                {"kind": "epic", "epic": "EP-009"},
                {"kind": "epic", "epic": "US-001"},
            ):
                with self.subTest(selector=selector), self.assertRaises(ValueError):
                    self.resolve(repo, selector)

    def test_state_queue_marks_done_as_merged_and_dropped_as_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            data = self.resolve(
                repo, {"kind": "units", "units": "BUG-001,BUG-002,US-001"}
            )
            queue = sk_state.queue_from_resolved(data)
            self.assertEqual(
                [(q["id"], q["status"]) for q in queue],
                [("BUG-001", "pending"), ("BUG-002", "skipped"), ("US-001", "merged")],
            )
            self.assertEqual(
                queue[0]["path"],
                "docs/product/backlog/bugs/BUG-001-quebra.md",
            )

    def test_custom_options_done_dropped_not_ready_and_epic_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            write_file(
                repo / "custom/epics/EP-001.md",
                "---\nid: EP-001\ntitle: E\nstate: open\n---\n\n- [US-002](/x)\n",
            )
            write_file(
                repo / "custom/stories/US-001.md",
                "---\nid: US-001\ntitle: A\nstate: closed\nepic: EP-001\n---\n",
            )
            write_file(
                repo / "custom/stories/US-002.md",
                "---\nid: US-002\ntitle: B\nstate: blocked\nepic: EP-001\n---\n",
            )
            write_file(
                repo / "custom/stories/US-003.md",
                "---\nid: US-003\ntitle: C\nstate: backlog\nepic: EP-001\n---\n",
            )
            options = {
                "root": "custom",
                "kinds": ["EP", "US"],
                "done_states": ["closed"],
                "dropped_states": ["cancelled"],
                "not_ready_states": ["blocked"],
                "include_epic_body_refs": False,
            }
            data = self.resolve(repo, {"kind": "epic", "epic": "EP-001"}, options)
            by_id = self.by_id(data)
            # Sem refs no corpo: só frontmatter, histórias por número.
            self.assertEqual(
                data["scope"]["unit_ids"], ["US-001", "US-002", "US-003"]
            )
            self.assertEqual(by_id["US-001"]["status"], "delivered")
            self.assertEqual(by_id["US-002"]["status"], "todo")
            self.assertFalse(by_id["US-002"]["runnable"])
            self.assertEqual(by_id["US-003"]["status"], "ready")

    def test_epic_with_foreign_ref_and_empty_epic_are_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            epic = repo / "docs/product/backlog/epics/EP-001-demo.md"
            story = repo / "docs/product/backlog/stories/US-002-segunda.md"
            story.write_text(
                story.read_text(encoding="utf-8").replace("epic: EP-001", "epic: EP-002"),
                encoding="utf-8",
            )
            epic.write_text(
                "---\nid: EP-001\ntitle: Épico sintético\nstate: in-progress\n---\n\n"
                "## Stories\n\n- [US-002](/x.md) — de outro épico\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as caught:
                self.resolve(repo, {"kind": "epic", "epic": "EP-001"})
            self.assertIn("outro épico", str(caught.exception))
            write_file(
                repo / "docs/product/backlog/epics/EP-003-vazio.md",
                "---\nid: EP-003\ntitle: Vazio\nstate: ready\n---\n",
            )
            with self.assertRaises(ValueError) as caught:
                self.resolve(repo, {"kind": "epic", "epic": "EP-003"})
            self.assertIn("vazio", str(caught.exception))

    def test_bug_never_enters_epic(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            write_file(
                repo / "docs/product/backlog/epics/EP-001.md",
                "---\nid: EP-001\ntitle: E\nstate: ready\n---\n\n- [BUG-001](/x)\n",
            )
            write_file(
                repo / "docs/product/backlog/stories/US-001.md",
                "---\nid: US-001\ntitle: A\nstate: ready\nepic: EP-001\n---\n",
            )
            write_file(
                repo / "docs/product/backlog/bugs/BUG-001.md",
                "---\nid: BUG-001\ntitle: B\nstate: ready\nepic: EP-001\n---\n",
            )
            data = self.resolve(repo, {"kind": "epic", "epic": "EP-001"})
            self.assertEqual(data["scope"]["unit_ids"], ["US-001"])

    def test_reads_from_git_ref_not_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "config", "user.name", "Fixture")
            git(repo, "config", "user.email", "fixture@example.invalid")
            commit_all(repo)
            path = repo / "docs/product/backlog/stories/US-002-segunda.md"
            path.write_text(
                "---\nid: US-002\ntitle: Alterada\nstate: done\nepic: EP-001\n---\n",
                encoding="utf-8",
            )
            data = backlog_dir.resolve(
                str(repo), "main", {}, {"kind": "units", "units": "US-002"}
            )
            unit = data["units"][0]
            self.assertEqual((unit["title"], unit["status"]), ("Segunda", "ready"))
            self.assertEqual(len(data["source_sha"]), 40)
            self.assertEqual(data["source_ref"], "main")
            dirty = backlog_dir.resolve(
                str(repo), "", {}, {"kind": "units", "units": "US-002"}
            )
            self.assertEqual(dirty["units"][0]["title"], "Alterada")

    def test_show_slug_and_definition_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            shown = backlog_dir.show(str(repo), "", {}, "US-002")
            self.assertIn("title: Segunda", shown)
            self.assertEqual(backlog_dir.slugify("Título da unidade"), "titulo-da-unidade")
            first = self.resolve(repo, {"kind": "units", "units": "US-002"})
            digest = first["units"][0]["definition_digest"]
            path = repo / "docs/product/backlog/stories/US-002-segunda.md"
            original_text = path.read_text(encoding="utf-8")
            self.assertEqual(
                digest, hashlib.sha256(original_text.encode("utf-8")).hexdigest()
            )
            path.write_text(original_text + "\nnota\n", encoding="utf-8")
            second = self.resolve(repo, {"kind": "units", "units": "US-002"})
            self.assertNotEqual(digest, second["units"][0]["definition_digest"])
            self.assertEqual(first["units"][0]["definition_digest"], digest)
            with self.assertRaises(ValueError):
                backlog_dir.show(str(repo), "", {}, "US-999")
            # O original recusa EP no show ("id inválido"), exit 2.
            with self.assertRaises(ValueError):
                backlog_dir.show(str(repo), "", {}, "EP-001")
            proc = run_script(
                "sk_queue.py", "show", "--repo", repo, "--ref", "", "--unit", "EP-001"
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("id inválido", proc.stderr)

    def test_selector_include_deps_is_false_with_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                envelope = backlog_dir.resolve(
                    str(repo),
                    "",
                    {},
                    {"kind": "units", "units": "US-002", "include_deps": True},
                )
            sk_queue.validate_envelope(envelope)
            self.assertFalse(envelope["selector"]["include_deps"])
            self.assertIn("include_deps", err.getvalue())
            self.assertEqual(envelope["units"][0]["depends_on"], [])


if __name__ == "__main__":
    unittest.main()
