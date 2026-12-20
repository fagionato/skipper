#!/usr/bin/env python3
"""Parser `cc_plan`: frontmatter JSON estrito, DAG, `plan-order-v1`, seleção e `next_unit`."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sk_queue
import sk_state
from queue_parsers import cc_plan
from queue_helpers import (
    commit_all,
    copy_fixture,
    git,
    git_repo_from_fixture,
    resolve_cli,
    run_script,
    write_file,
)


class CcPlanTestBase(unittest.TestCase):
    def fixture_repo(self, tmp):
        return copy_fixture("cc_plan", Path(tmp) / "repo")

    def resolve(self, repo, selector, options=None, ref=""):
        envelope = cc_plan.resolve(str(repo), ref, options, selector)
        sk_queue.validate_envelope(envelope)
        return envelope

    def by_id(self, envelope):
        return {unit["id"]: unit for unit in envelope["units"]}

    def unit_file(self, repo, ident):
        folder = "spikes" if "SPIKE" in ident else "units"
        return repo / f"docs/execution/{folder}/{ident}.md"


class ResolveAndOrderingTests(CcPlanTestBase):
    def test_execution_dir_derives_plan_and_unit_paths_by_default(self):
        opts = cc_plan.parser_options({"execution_dir": "docs/plano"})
        self.assertEqual(opts["plan_file"], "docs/plano/plan.md")
        self.assertEqual(opts["units_dir"], "docs/plano/units")
        self.assertEqual(opts["spikes_dir"], "docs/plano/spikes")
        explicit = cc_plan.parser_options(
            {"execution_dir": "docs/plano", "plan_file": "outro/p.md"}
        )
        self.assertEqual(explicit["plan_file"], "outro/p.md")
        self.assertEqual(explicit["units_dir"], "docs/plano/units")

    def test_milestone_resolve_order_external_deps_and_include_deps(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            data = self.resolve(repo, {"kind": "milestone", "phase": "M-DESIGN"})
            self.assertEqual(data["selector"]["kind"], "milestone")
            self.assertFalse(data["selector"]["include_deps"])
            self.assertEqual(data["scope"]["unit_ids"], ["CC-US-003", "CC-US-004"])
            self.assertEqual(data["scope"]["requested_ids"], ["CC-US-003", "CC-US-004"])
            by_id = self.by_id(data)
            self.assertEqual(by_id["CC-US-004"]["depends_on"], ["CC-US-002"])
            self.assertEqual(
                by_id["CC-US-004"]["external_dependencies"],
                [
                    {
                        "id": "CC-US-002",
                        "declared_status": "ready",
                        "path": "docs/execution/units/CC-US-002.md",
                    }
                ],
            )
            self.assertEqual(by_id["CC-US-004"]["status"], "todo")
            self.assertFalse(by_id["CC-US-004"]["runnable"])
            self.assertEqual(by_id["CC-US-003"]["status"], "ready")
            self.assertEqual(by_id["CC-US-003"]["facets"]["milestone"], "M-DESIGN")
            self.assertEqual(by_id["CC-US-003"]["facets"]["workstream"], "WS-DESIGN")
            self.assertEqual(data["ordering"]["policy"], "plan-order-v1")

            expanded = self.resolve(
                repo,
                {"kind": "milestone", "phase": "M-DESIGN", "include_deps": True},
            )
            self.assertTrue(expanded["selector"]["include_deps"])
            self.assertEqual(
                expanded["scope"]["requested_ids"], ["CC-US-003", "CC-US-004"]
            )
            self.assertEqual(
                expanded["scope"]["unit_ids"],
                ["CC-US-003", "CC-US-001", "CC-US-002", "CC-US-004"],
            )
            order = expanded["scope"]["unit_ids"]
            for unit in expanded["units"]:
                for dep in unit["depends_on"]:
                    self.assertLess(order.index(dep), order.index(unit["id"]))
            self.assertEqual(
                expanded["ordering"]["priority_ids"],
                ["CC-US-003", "CC-US-004", "CC-US-001", "CC-US-002"],
            )
            self.assertEqual(self.by_id(expanded)["CC-US-004"]["external_dependencies"], [])

    def test_status_mapping_kind_facets_and_risk(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            delivered = self.resolve(repo, {"kind": "single", "unit": "US 1"})
            unit = delivered["units"][0]
            self.assertEqual(unit["id"], "CC-US-001")
            self.assertEqual(unit["status"], "implemented")
            self.assertFalse(unit["done"])
            self.assertFalse(unit["runnable"])
            self.assertEqual(unit["source_status"], "delivered")
            self.assertEqual(unit["checks"], {"total": 1, "open": 1})
            self.assertEqual(unit["extra"]["checks"], ["AC-001"])
            self.assertTrue(unit["extra"]["delivery_proof_required"])
            self.assertEqual(unit["kind"], "story")
            self.assertEqual(
                unit["risk"], {"level": "normal", "source": "pre_voo", "reasons": []}
            )
            expected_text = self.unit_file(repo, "CC-US-001").read_text(encoding="utf-8")
            self.assertEqual(
                unit["definition_digest"],
                hashlib.sha256(expected_text.encode("utf-8")).hexdigest(),
            )
            expected_blob = hashlib.sha1(
                f"blob {len(expected_text.encode('utf-8'))}\0".encode("ascii")
                + expected_text.encode("utf-8")
            ).hexdigest()
            self.assertEqual(unit["extra"]["definition_blob"], expected_blob)

            spike = self.resolve(repo, {"kind": "single", "unit": "SPIKE 1"})["units"][0]
            self.assertEqual(spike["id"], "CC-SPIKE-001")
            self.assertEqual(spike["kind"], "spike")
            self.assertEqual(spike["decision_gates"], ["DEC-002"])
            self.assertEqual(spike["status"], "ready")
            self.assertEqual(spike["checks"], {"total": 1, "open": 1})

            blocked = self.resolve(repo, {"kind": "single", "unit": "CC-US-004"})["units"][0]
            self.assertEqual(blocked["status"], "todo")
            self.assertEqual(blocked["source_status"], "blocked")
            proposed = self.resolve(repo, {"kind": "single", "unit": "CC-US-005"})["units"][0]
            self.assertEqual(proposed["status"], "todo")
            self.assertEqual(proposed["source_status"], "proposed")
            gates = self.resolve(repo, {"kind": "single", "unit": "CC-US-002"})["units"][0]
            self.assertEqual(gates["decision_gates"], ["DEC-001"])
            self.assertEqual(gates["depends_on"], ["CC-US-001"])

    def test_milestone_shorthand_workstream_range_and_ties(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            one = self.resolve(repo, {"kind": "milestone", "phase": "1"})
            named = self.resolve(repo, {"kind": "milestone", "phase": "M1"})
            self.assertEqual(
                one["scope"]["unit_ids"],
                ["CC-US-001", "CC-US-002", "CC-SPIKE-001"],
            )
            self.assertEqual(one["scope"]["unit_ids"], named["scope"]["unit_ids"])
            for unit in one["units"]:
                for dep in unit["depends_on"]:
                    self.assertLess(
                        one["scope"]["unit_ids"].index(dep),
                        one["scope"]["unit_ids"].index(unit["id"]),
                    )
            ws = self.resolve(repo, {"kind": "workstream", "workstream": "ws-design"})
            self.assertEqual(ws["scope"]["unit_ids"], ["CC-US-003", "CC-US-004"])
            rng = self.resolve(
                repo, {"kind": "range", "from": "CC-US-003", "to": "CC-US-004"}
            )
            self.assertEqual(rng["selector"]["kind"], "range")
            self.assertEqual(rng["scope"]["unit_ids"], ["CC-US-003", "CC-US-004"])
            for selector in (
                {"kind": "milestone", "phase": "12"},
                {"kind": "single", "unit": "CC-US-999"},
                {"kind": "range", "from": "CC-US-004", "to": "CC-US-001"},
                {"kind": "range", "from": "CC-US-001", "to": "CC-SPIKE-001"},
            ):
                with self.subTest(selector=selector), self.assertRaises(ValueError):
                    self.resolve(repo, selector)

    def test_id_normalization_and_custom_prefix(self):
        self.assertEqual(cc_plan.normalize("US 4"), "CC-US-004")
        self.assertEqual(cc_plan.normalize("US004"), "CC-US-004")
        self.assertEqual(cc_plan.normalize("CC-US-4"), "CC-US-004")
        self.assertEqual(cc_plan.normalize("cc-us-04"), "CC-US-004")
        self.assertEqual(cc_plan.normalize("SPIKE 7"), "CC-SPIKE-007")
        for bad in ("XX-1", "CC-US-000", "CC-US-1000", "US"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                cc_plan.normalize(bad)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            write_file(
                repo / "docs/execution/plan.md",
                "| Marco | Capacidade | Unidades/gate |\n"
                "|---|---|---|\n"
                "| M1 base | c | ZZ-US-001–002; spikes 001 |\n",
            )
            for ident, deps, status in (
                ("ZZ-US-001", "[]", "ready"),
                ("ZZ-US-002", '["ZZ-US-001"]', "ready"),
                ("ZZ-SPIKE-001", "[]", "ready"),
            ):
                folder = "spikes" if "SPIKE" in ident else "units"
                write_file(
                    repo / f"docs/execution/{folder}/{ident}.md",
                    "---\n"
                    f'id: "{ident}"\n'
                    'type: "engineering-task"\n'
                    f'status: "{status}"\n'
                    'workstream: "WS-A"\n'
                    "implements: []\n"
                    f"depends_on: {deps}\n"
                    "decisions: []\n"
                    "checks: []\n"
                    "---\n"
                    f"# {ident} — Prefixo customizado\n",
                )
            options = {"id_prefix": "ZZ"}
            data = self.resolve(
                repo,
                {"kind": "range", "from": "ZZ-US-1", "to": "ZZ-US-2"},
                options,
            )
            self.assertEqual(data["scope"]["unit_ids"], ["ZZ-US-001", "ZZ-US-002"])
            spike = self.resolve(repo, {"kind": "single", "unit": "SPIKE 1"}, options)
            self.assertEqual(spike["units"][0]["id"], "ZZ-SPIKE-001")
            phase = self.resolve(repo, {"kind": "milestone", "phase": "M1"}, options)
            self.assertEqual(
                phase["scope"]["unit_ids"],
                ["ZZ-US-001", "ZZ-US-002", "ZZ-SPIKE-001"],
            )
            with self.assertRaises(ValueError):
                self.resolve(repo, {"kind": "single", "unit": "CC-US-001"}, options)

    def test_include_deps_only_selector_matters(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            without_flag = self.resolve(
                repo,
                {"kind": "milestone", "phase": "M-DESIGN"},
            )
            self.assertFalse(without_flag["selector"]["include_deps"])
            self.assertEqual(without_flag["scope"]["unit_ids"], ["CC-US-003", "CC-US-004"])
            with_flag = self.resolve(
                repo,
                {"kind": "milestone", "phase": "M-DESIGN", "include_deps": True},
            )
            self.assertTrue(with_flag["selector"]["include_deps"])
            self.assertEqual(len(with_flag["scope"]["unit_ids"]), 4)

    def test_mixed_spike_members_keep_documentary_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            plan = repo / "docs/execution/plan.md"
            plan.write_text(
                plan.read_text(encoding="utf-8").replace(
                    "CC-US-001–002; spikes 001", "spike 001; CC-US-001–002"
                ),
                encoding="utf-8",
            )
            order = self.resolve(repo, {"kind": "milestone", "phase": "M1"})[
                "scope"
            ]["unit_ids"]
            self.assertLess(order.index("CC-SPIKE-001"), order.index("CC-US-001"))

    def test_catalog_refuses_missing_priority_duplicate_members_and_retired_dependencies(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            plan = repo / "docs/execution/plan.md"
            original = plan.read_text(encoding="utf-8")
            for content in (
                original.replace("CC-US-003–004", "CC-US-003"),
                original.replace("CC-US-003–004", "CC-US-003–004; CC-US-003"),
                original.replace("CC-US-003–004", "CC-US-003–004; CC-US-099"),
                original.replace("CC-US-001–002; spikes 001", ""),
                original.replace(
                    "| M4 release | prova | CC-US-005 |",
                    "| M4 release | prova | CC-US-005 |\n| M4 release | prova | CC-US-005 |",
                ),
            ):
                plan.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    cc_plan.catalog(str(repo), "", {})
            plan.write_text(original, encoding="utf-8")
            path = self.unit_file(repo, "CC-US-001")
            path.write_text(
                path.read_text(encoding="utf-8").replace('"delivered"', '"retired"'),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as caught:
                cc_plan.catalog(str(repo), "", {})
            self.assertIn("dependência retirada", str(caught.exception))

    def test_strict_frontmatter_identity_and_dag_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            path = self.unit_file(repo, "CC-US-003")
            original = path.read_text(encoding="utf-8")
            mutations = (
                (original.replace("---\n", "", 1), "frontmatter"),
                (original.replace('status: "ready"', "status ready"), "frontmatter inválido"),
                (original.replace('status: "ready"', 'status: "ready"\nstatus: "ready"'), "duplicado"),
                (original.replace('status: "ready"\n', ""), "metadados"),
                (original.replace('status: "ready"', 'status: "done"'), "metadados"),
                (original.replace('type: "engineering-task"', 'type: ""'), "metadados"),
                (original.replace("depends_on: []", 'depends_on: "CC-US-001"'), "depends_on"),
                (original.replace("depends_on: []", 'depends_on: ["CC-US-001", "CC-US-001"]'), "duplicados"),
                (original.replace('id: "CC-US-003"', 'id: "CC-US-099"'), "identidade"),
                (original.replace("# CC-US-003 — Terceira unidade sintética\n", ""), "título"),
                (original.replace("implements: [\"REQ-003\"]", "implements: [REQ-003]"), "implements"),
            )
            for index, (text, needle) in enumerate(mutations):
                path.write_text(text, encoding="utf-8")
                with self.subTest(case=index), self.assertRaises(ValueError) as caught:
                    cc_plan.catalog(str(repo), "", {})
                self.assertTrue(str(caught.exception), needle)
            path.write_text(original, encoding="utf-8")

            # Dependência inexistente.
            path.write_text(
                original.replace("depends_on: []", 'depends_on: ["CC-US-999"]'),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as caught:
                cc_plan.catalog(str(repo), "", {})
            self.assertIn("dependência inexistente", str(caught.exception))
            path.write_text(original, encoding="utf-8")

            # Ciclo.
            first = self.unit_file(repo, "CC-US-001")
            first_original = first.read_text(encoding="utf-8")
            path.write_text(
                original.replace("depends_on: []", 'depends_on: ["CC-US-001"]'),
                encoding="utf-8",
            )
            first.write_text(
                first_original.replace("depends_on: []", 'depends_on: ["CC-US-003"]'),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as caught:
                cc_plan.catalog(str(repo), "", {})
            self.assertIn("ciclo", str(caught.exception))
            first.write_text(first_original, encoding="utf-8")

            # Unidade retirada no escopo pedido é erro, sem renumerar nem criar unidade.
            path.write_text(
                original.replace('status: "ready"', 'status: "retired"'),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as caught:
                self.resolve(repo, {"kind": "single", "unit": "CC-US-003"})
            self.assertIn("retirada", str(caught.exception))
            before = set(cc_plan.catalog(str(repo), "", {})["units"])
            self.assertEqual(before, {"CC-US-001", "CC-US-002", "CC-US-003", "CC-US-004", "CC-US-005", "CC-SPIKE-001"})


class GitRefAndNextTests(CcPlanTestBase):
    def test_reads_from_git_ref_and_ignores_dirty_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = git_repo_from_fixture("cc_plan", tmp)
            data = self.resolve(repo, {"kind": "single", "unit": "CC-US-002"}, ref="main")
            self.assertEqual(data["source_ref"], "main")
            self.assertEqual(len(data["source_sha"]), 40)
            unit = data["units"][0]
            self.assertEqual(unit["title"], "Segunda unidade sintética")
            self.assertEqual(len(unit["extra"]["definition_blob"]), 40)
            original_text = self.unit_file(repo, "CC-US-002").read_text(encoding="utf-8")
            import hashlib

            self.assertEqual(
                unit["definition_digest"],
                hashlib.sha256(original_text.encode("utf-8")).hexdigest(),
            )
            path = self.unit_file(repo, "CC-US-002")
            path.write_text(
                original_text.replace("Segunda unidade sintética", "Alterada"),
                encoding="utf-8",
            )
            still = self.resolve(repo, {"kind": "single", "unit": "CC-US-002"}, ref="main")
            self.assertEqual(still["units"][0]["title"], "Segunda unidade sintética")
            dirty = self.resolve(repo, {"kind": "single", "unit": "CC-US-002"}, ref="")
            self.assertEqual(dirty["units"][0]["title"], "Alterada")
            self.assertEqual(dirty["source_sha"], "")
            self.assertIn("Segunda unidade sintética", cc_plan.show(str(repo), "main", {}, "CC-US-002"))

    def test_ordering_digest_changes_with_dag_and_definition_digest_changes_with_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = self.fixture_repo(tmp)
            before = self.resolve(
                repo,
                {"kind": "range", "from": "CC-US-001", "to": "CC-US-005"},
            )
            path = self.unit_file(repo, "CC-US-003")
            path.write_text(path.read_text(encoding="utf-8") + "\nnota sintética\n", encoding="utf-8")
            after = self.resolve(
                repo,
                {"kind": "range", "from": "CC-US-001", "to": "CC-US-005"},
            )
            self.assertEqual(
                before["ordering"]["digest"], after["ordering"]["digest"]
            )
            before_by_id = self.by_id(before)
            after_by_id = self.by_id(after)
            self.assertNotEqual(
                before_by_id["CC-US-003"]["definition_digest"],
                after_by_id["CC-US-003"]["definition_digest"],
            )
            path.write_text(
                path.read_text(encoding="utf-8").replace(
                    "depends_on: []", 'depends_on: ["CC-US-001"]'
                ),
                encoding="utf-8",
            )
            changed = self.resolve(
                repo,
                {"kind": "range", "from": "CC-US-001", "to": "CC-US-005"},
            )
            self.assertNotEqual(
                before["ordering"]["digest"], changed["ordering"]["digest"]
            )

    def test_next_unit_reads_sk_state_state_and_envelope_ordering(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = git_repo_from_fixture("cc_plan", tmp)
            envelope = resolve_cli(repo, "--phase", "M-DESIGN", ref="main")
            base = Path(tmp)
            queue_file = base / "queue.json"
            queue_file.write_text(json.dumps(envelope), encoding="utf-8")
            root = base / "runs"
            proc = run_script(
                "sk_state.py",
                "init",
                "--root",
                root,
                "--run-id",
                "run-cc",
                "--scope",
                "M-DESIGN",
                "--kind",
                "phase",
                "--queue-file",
                queue_file,
                "--canonical",
                repo,
                "--author-confirmation", "Confirmo (teste)", "--orchestrator-session",
                "ses-teste",
                "--effort",
                "high",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            state_path = root / "run-cc" / "state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(state["queue_source"]["parser"], "cc_plan")
            self.assertEqual(state["queue_source"]["source_sha"], envelope["source_sha"])
            self.assertEqual(
                state["queue_source"]["ordering"], envelope["ordering"]
            )
            self.assertEqual(state["scope"]["us_ids"], ["CC-US-003", "CC-US-004"])
            source = cc_plan.catalog(str(repo), "main", {})
            ids = state["scope"]["us_ids"]
            order = cc_plan.ordering(source, ids, {})
            assessment = {
                "schema": 1,
                "source_sha": source["sha"],
                "scope_ids": ids,
                "order_digest": order["digest"],
                "reconciliation_note": "motivo sintético de reconciliação",
                "resume_evidence": "nenhuma sessão anterior ativa",
                "units": {
                    ident: {
                        "definition_blob": source["units"][ident]["definition_blob"],
                        "ownership": "clear",
                        "blockers": [],
                        "gates": [
                            {
                                "id": gate,
                                "disposition": "not_applicable",
                                "evidence": "recorte sintético sem decisão real",
                            }
                            for gate in source["units"][ident]["decision_gates"]
                        ],
                    }
                    for ident in ids
                },
                "deliveries": {},
            }
            decision = cc_plan.next_unit(state, str(repo), "main", assessment)
            self.assertFalse(decision["schedule_changed"])
            self.assertEqual(decision["action"], "start")
            self.assertEqual(decision["unit"], "CC-US-003")
            self.assertEqual(decision["scope_ids"], ["CC-US-003", "CC-US-004"])

    def test_next_unit_selection_token_is_read_only_and_proven_delivery_validates_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = git_repo_from_fixture("cc_plan", tmp)
            common = cc_plan.git(
                repo, "rev-parse", "--path-format=absolute", "--git-common-dir"
            )
            source = cc_plan.catalog(str(repo), "main", {})
            ids = ["CC-US-003", "CC-US-004"]
            state = {
                "status": "running",
                "repo": {"common_dir": str(Path(common).resolve())},
                "scope": {"unit_ids": ids},
                "queue": [
                    {
                        "id": ident,
                        "stage": "pending",
                        "agents": [],
                        "rounds": {"review": 0},
                        "blockers": [],
                        "documentation_synced": False,
                        "delivery_evidence": None,
                    }
                    for ident in ids
                ],
                "ordering": None,
            }
            before = {
                path.name: path.read_bytes()
                for path in repo.rglob("*")
                if path.is_file()
            }
            decision = cc_plan.next_unit(state, str(repo), "main")
            self.assertEqual(decision["action"], "blocked")
            self.assertEqual(decision["reason"], "assessment_required")
            self.assertEqual(len(decision["selection_token"]), 64)
            again = cc_plan.next_unit(state, str(repo), "main")
            self.assertEqual(decision["selection_token"], again["selection_token"])
            with self.assertRaises(ValueError):
                cc_plan.next_unit(state, str(repo), "feature-x")
            after = {
                path.name: path.read_bytes()
                for path in repo.rglob("*")
                if path.is_file()
            }
            self.assertEqual(before, after)
            order = cc_plan.ordering(source, ids, {})
            assessment = {
                "schema": 1,
                "source_sha": source["sha"],
                "scope_ids": ids,
                "order_digest": order["digest"],
                "reconciliation_note": "motivo sintético de reconciliação",
                "resume_evidence": "nenhuma sessão anterior ativa",
                "units": {
                    ident: {
                        "definition_blob": source["units"][ident]["definition_blob"],
                        "ownership": "clear",
                        "blockers": [],
                        "gates": [
                            {
                                "id": gate,
                                "disposition": "not_applicable",
                                "evidence": "recorte sintético sem decisão real",
                            }
                            for gate in source["units"][ident]["decision_gates"]
                        ],
                    }
                    for ident in ids
                },
                "deliveries": {},
            }
            started = cc_plan.next_unit(state, str(repo), "main", assessment)
            self.assertEqual(started["action"], "start")
            self.assertEqual(started["unit"], "CC-US-003")
            stale = dict(assessment, source_sha="0" * 40)
            with self.assertRaises(ValueError):
                cc_plan.next_unit(state, str(repo), "main", stale)

            head = cc_plan.git(repo, "rev-parse", "main")
            proof = {"main_sha": head, "evidence": "prova sintética na main"}
            self.assertTrue(
                cc_plan.delivery_proven(str(repo), source, "CC-US-001", proof)
            )
            self.assertFalse(
                cc_plan.delivery_proven(
                    str(repo), source, "CC-US-001", {**proof, "main_sha": "invalid"}
                )
            )
            self.assertFalse(
                cc_plan.delivery_proven(
                    str(repo), source, "CC-US-001", {**proof, "evidence": " "}
                )
            )
            self.assertFalse(
                cc_plan.delivery_proven(str(repo), source, "CC-US-003", proof)
            )
            cc_plan.git(repo, "switch", "-qc", "ramo-sintetico")
            write_file(repo / "extra.txt", "somente ramo")
            commit_all(repo, "ramo sintético")
            branch_sha = cc_plan.git(repo, "rev-parse", "HEAD")
            cc_plan.git(repo, "switch", "-q", "main")
            self.assertFalse(
                cc_plan.delivery_proven(
                    str(repo), source, "CC-US-001", {**proof, "main_sha": branch_sha}
                )
            )


if __name__ == "__main__":
    unittest.main()
