#!/usr/bin/env python3
"""Parser `plan_table`: unidades numa tabela Markdown de um plano."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import sk_doctor  # noqa: E402
import sk_done  # noqa: E402
import sk_queue  # noqa: E402
from queue_parsers import plan_table  # noqa: E402

PLAN = """# Plano

| Marco | Sentido |
|---|---|
| **M1** | tabela sem as colunas de unidade é ignorada |

| WP | Marco | Depende de | Entrega | Aceite | Estado |
|---|---|---|---|---|---|
| WP-01 | M1 | nada | [Base](base.md) | A \\| B | Concluído (#1) |
| WP-02 | M1 | 01 | Segunda | ok | Pendente |
| WP-03 | M2 | 02 + aprovação do dono | Terceira | ok | Bloqueado |
| WP-04 | M2 | WP-01, 02 | Quarta | ok | Em andamento |
"""


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        (self.repo / "docs").mkdir()
        self.write(PLAN)

    def write(self, text):
        (self.repo / "docs/plan.md").write_text(text, encoding="utf-8")

    def resolve(self, **selector):
        envelope = plan_table.resolve(self.repo, "", {}, selector)
        return sk_queue.validate_envelope(envelope)


class ResolveTests(Base):
    def test_range_orders_by_dependencies_and_maps_states(self):
        units = self.resolve(kind="range", **{"from": "WP-01", "to": "wp4"})["units"]
        self.assertEqual([u["id"] for u in units], ["WP-01", "WP-02", "WP-03", "WP-04"])
        self.assertEqual(
            [u["status"] for u in units], ["delivered", "ready", "todo", "in_progress"]
        )
        self.assertEqual(units[0]["title"], "Base")
        self.assertEqual(units[2]["decision_gates"], ["aprovação do dono"])
        self.assertEqual(units[3]["depends_on"], ["WP-01", "WP-02"])
        self.assertEqual(units[0]["source_path"], "docs/plan.md")

    def test_only_pending_dependencies_outside_scope_are_external(self):
        unit = self.resolve(kind="single", id="WP-04")["units"][0]
        self.assertEqual([d["id"] for d in unit["external_dependencies"]], ["WP-02"])

    def test_include_deps_brings_pending_prerequisites(self):
        envelope = self.resolve(kind="single", id="WP-03", include_deps=True)
        self.assertEqual(envelope["scope"]["unit_ids"], ["WP-02", "WP-03"])

    def test_milestone_and_show(self):
        self.assertEqual(
            self.resolve(kind="milestone", phase="m2")["scope"]["unit_ids"], ["WP-03", "WP-04"]
        )
        text = plan_table.show(self.repo, "", {}, "2")
        self.assertIn("| WP | Marco |", text)
        self.assertIn("| WP-02 |", text)
        self.assertNotIn("WP-03", text)

    def test_custom_columns_and_prefix(self):
        self.write(
            "| ID | Depends | Title | Done when | Status |\n|---|---|---|---|---|\n"
            "| T-7 | - | Seventh | ok | Todo |\n"
        )
        options = {
            "id_prefix": "T",
            "id_column": "ID",
            "title_column": "Title",
            "depends_column": "Depends",
            "acceptance_column": "Done when",
            "status_column": "Status",
            "ready_states": ["todo"],
        }
        envelope = plan_table.resolve(self.repo, "", options, {"kind": "single", "id": "T-7"})
        self.assertEqual(sk_queue.validate_envelope(envelope)["units"][0]["status"], "ready")


class LenientFormatTests(Base):
    def test_ids_are_normalized_to_the_engine_format(self):
        self.write(PLAN.replace("| WP-02 |", "| WP02 |").replace("| WP-04 |", "| [wp 04](x.md) |"))
        ids = [u["id"] for u in self.resolve(kind="units", units="2,4")["units"]]
        self.assertEqual(ids, ["WP-02", "WP-04"])

    def test_row_without_outer_pipes_belongs_to_the_table(self):
        self.write(PLAN.replace("| WP-02 | M1 |", "WP-02 | M1 |"))
        self.assertEqual(self.resolve(kind="single", id="WP-02")["units"][0]["status"], "ready")

    def test_commented_and_fenced_tables_are_ignored(self):
        hidden = PLAN.replace("WP-0", "WP-1")
        self.write(f"<!--\n{hidden}-->\n````md\n```\n{hidden}```\n````\n{PLAN}")
        with self.assertRaisesRegex(ValueError, "não encontrado"):
            self.resolve(kind="single", id="WP-11")

    def test_empty_acceptance_is_not_ready(self):
        self.write(PLAN.replace("| Segunda | ok |", "| Segunda | - |"))
        unit = self.resolve(kind="single", id="WP-02")["units"][0]
        self.assertEqual((unit["status"], unit["runnable"]), ("todo", False))
        self.assertIn("Aceite", unit["extra"]["not_ready_reason"])


class FailClosedTests(Base):
    def assert_fails(self, old, new, message):
        self.write(PLAN.replace(old, new))
        with self.assertRaisesRegex(ValueError, message):
            self.resolve(kind="single", id="WP-01")

    def test_unknown_state(self):
        self.assert_fails("| Pendente |", "| Talvez |", "estado não reconhecido")

    def test_unknown_dependency_text(self):
        self.assert_fails("| 01 |", "| depois |", "dependência não reconhecida")

    def test_missing_dependency(self):
        self.assert_fails("| 01 |", "| 09 |", "dependência inexistente")

    def test_unescaped_pipe(self):
        self.assert_fails("A \\| B", "A | B", "sem escape")

    def test_duplicate_id(self):
        self.assert_fails("| WP-02 |", "| WP-01 |", "duplicada")

    def test_cycle(self):
        self.write(PLAN.replace("| nada |", "| 02 |"))
        with self.assertRaisesRegex(ValueError, "ciclo"):
            self.resolve(kind="range", **{"from": "WP-01", "to": "WP-02"})

    def test_row_after_blank_line_is_not_dropped(self):
        self.assert_fails("| WP-02 |", "\n| WP-02 |", "fora de uma tabela válida")

    def test_header_without_separator(self):
        self.write("\n".join(PLAN.splitlines()[:7] + PLAN.splitlines()[8:]))
        with self.assertRaisesRegex(ValueError, "fora de uma tabela válida"):
            self.resolve(kind="single", id="WP-01")

    def test_unit_only_in_a_table_without_the_columns(self):
        extra = "\n| WP | Estado |\n|---|---|\n| {} | Pendente |\n"
        self.write(PLAN + extra.format("WP-09"))
        with self.assertRaisesRegex(ValueError, "cita WP-9"):
            self.resolve(kind="single", id="WP-01")
        self.write(PLAN + extra.format("WP-02"))
        self.assertEqual(len(self.resolve(kind="milestone", phase="M1")["units"]), 2)

    def test_state_with_trailing_words(self):
        for state in ("Concluído parcialmente", "Pendente de aprovação do dono"):
            self.assert_fails("| Pendente |", f"| {state} |", "estado não reconhecido")

    def test_state_in_two_lists(self):
        with self.assertRaisesRegex(ValueError, "está em done_states e em ready_states"):
            plan_table.parser_options({"done_states": ["pendente"]})

    def test_repeated_column(self):
        self.write(
            "| WP | Depende de | Entrega | Aceite | Estado | Estado |\n|---|---|---|---|---|---|\n"
            "| WP-01 | - | X | ok | Pendente | Concluído |\n"
        )
        with self.assertRaisesRegex(ValueError, "repetida"):
            self.resolve(kind="single", id="WP-01")

    def test_empty_title(self):
        self.assert_fails("| Segunda |", "| |", "'Entrega' vazia")

    def test_unclosed_fence(self):
        self.assert_fails("# Plano", "# Plano\n```", "sem fechamento")

    def test_unknown_option(self):
        with self.assertRaisesRegex(ValueError, "desconhecida"):
            plan_table.parser_options({"outra": "x"})


class OnDoneTests(Base):
    def git(self, *args):
        subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True)

    def test_markdown_before_pr_accepts_the_marked_row(self):
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.test")
        self.git("config", "user.name", "t")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.git("branch", "base")
        config = {"queue": {"parser": "plan_table", "on_done": "markdown_before_pr", "options": {}}}
        with self.assertRaises(sk_done.DoneError):
            sk_done.check_unit("WP-02", self.repo, config, base="base")
        self.write(PLAN.replace("| Pendente |", "| Concluído |"))
        self.git("commit", "-qam", "entrega")
        result = sk_done.check_unit("WP-02", self.repo, config, base="base")
        self.assertEqual(result["source_path"], "docs/plan.md")


class DoctorTests(Base):
    def setUp(self):
        super().setUp()
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)

    def add(self):
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)

    def init(self):
        self.add()
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "sk_doctor.py"), "init", "--repo", str(self.repo), "--json"],
            capture_output=True,
            text=True,
        )
        return json.loads(proc.stdout)["toml"]

    def question(self):
        self.add()
        bundle = sk_doctor._detect_repo(self.repo)
        return bundle, sk_doctor._build_question("queue", self.repo, bundle, None)

    def apply(self, bundle, answer):
        # Mesma base do `apply` sem adaptador: a proposta do init.
        text = sk_doctor._apply_answers(
            bundle["proposal_text"], {"queue": answer}, self.repo, bundle,
            bundle["proposal_dict"], False,
        )[0]
        return tomllib.loads(text)

    def test_init_detects_the_table(self):
        toml = self.init()
        self.assertIn('parser = "plan_table"', toml)
        self.assertIn('plan_file = "docs/plan.md"\n', toml)

    def test_two_plans_become_a_choice(self):
        (self.repo / "docs/old-plan.md").write_text(PLAN, encoding="utf-8")
        self.assertRegex(self.init(), r'plan_file = "docs/old-plan.md"\s+# CONFIRMAR')
        bundle, question = self.question()
        values = [item["value"] for item in question["options"]]
        self.assertEqual(
            values,
            [
                "plan_table:markdown_before_pr:docs/old-plan.md",
                "plan_table:markdown_before_pr:docs/plan.md",
            ],
        )
        self.assertIn(question["recommendation"], values)
        applied = self.apply(bundle, values[1])
        self.assertEqual(applied["queue"]["options"]["plan_file"], "docs/plan.md")
        self.assertEqual(applied["docs"]["stories"], "docs/plan.md")
        with self.assertRaisesRegex(sk_doctor.InputError, "informe plan_file"):
            self.apply(bundle, "plan_table:markdown_before_pr")

    def test_selector_accepts_linked_id(self):
        self.write(PLAN.replace("| WP-01 |", "| [WP-01](wp/01.md) |"))
        selector = sk_doctor._queue_selector(self.repo, "", "plan_table", {}, plan_table)
        self.assertEqual(selector, {"kind": "single", "id": "WP-01"})


if __name__ == "__main__":
    unittest.main()
