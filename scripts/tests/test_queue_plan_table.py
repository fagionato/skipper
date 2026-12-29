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
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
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
    def test_init_detects_the_table(self):
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "sk_doctor.py"), "init", "--repo", str(self.repo), "--json"],
            capture_output=True,
            text=True,
        )
        payload = json.loads(proc.stdout)
        self.assertIn('parser = "plan_table"', payload["toml"])
        self.assertIn('plan_file = "docs/plan.md"', payload["toml"])


if __name__ == "__main__":
    unittest.main()
