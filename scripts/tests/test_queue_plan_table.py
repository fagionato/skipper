#!/usr/bin/env python3
"""Parser `plan_table`: unidades numa tabela Markdown de um plano."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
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
from queue_parsers import plan_table, plan_table_mapping  # noqa: E402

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


NO_COLUMNS = """| WP | Entrega | Estado |
|---|---|---|
| WP-02 | Segunda | Pendente |
| WP-01 | Base | Pendente |
"""
ABSENT = {"depends_column": "", "acceptance_column": ""}


class OptionalColumnTests(Base):
    def resolve_with(self, options, **selector):
        envelope = plan_table.resolve(self.repo, "", options, selector)
        return sk_queue.validate_envelope(envelope)

    def test_absence_is_never_inferred(self):
        self.write(NO_COLUMNS)
        for options in ({}, {"depends_column": ""}, {"acceptance_column": ""}):
            with self.assertRaises(ValueError):
                self.resolve_with(options, kind="single", id="WP-01")

    def test_explicit_absence_uses_row_order_and_reports_the_gap(self):
        self.write(NO_COLUMNS)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            envelope = self.resolve_with(ABSENT, kind="units", units="1,2", include_deps=True)
        self.assertEqual(envelope["scope"]["unit_ids"], ["WP-02", "WP-01"])
        self.assertFalse(envelope["selector"]["include_deps"])
        self.assertIn("include_deps", err.getvalue())
        unit = envelope["units"][0]
        self.assertTrue(unit["runnable"])
        self.assertEqual(unit["extra"]["undeclared"], ["depends_on", "acceptance"])

    def test_empty_option_with_the_column_present_is_an_error(self):
        for key, column in (("depends_column", "Depende de"), ("acceptance_column", "Aceite")):
            with self.assertRaisesRegex(ValueError, f"tem a coluna '{column}'"):
                self.resolve_with({key: ""}, kind="single", id="WP-01")

    def test_other_columns_stay_mandatory(self):
        for key in ("id_column", "title_column", "status_column"):
            with self.assertRaisesRegex(ValueError, key):
                plan_table.parser_options({key: ""})


class MappingTests(Base):
    ENGLISH = (
        "| Key | Title | Blocked by | Status | Phase |\n|---|---|---|---|---|\n"
        "| T-1 | First | - | ✅ Done (#3) | Alpha |\n| T-2 | Second | T-1 | Todo | Alpha |\n"
    )

    def test_canonical_table_needs_no_options(self):
        suggestion = plan_table_mapping.suggest(PLAN)
        self.assertEqual((suggestion["options"], suggestion["notes"]), ({}, []))
        self.assertTrue(suggestion["canonical"])

    def test_suggested_options_resolve_the_queue(self):
        suggestion = plan_table_mapping.suggest(self.ENGLISH)
        options = suggestion["options"]
        self.assertEqual(options["id_prefix"], "T")
        self.assertEqual(options["depends_column"], "Blocked by")
        self.assertEqual(options["acceptance_column"], "")
        self.assertEqual(options["milestone_column"], "Phase")
        self.assertIn("✅ done", options["done_states"])
        self.assertIn("tabela sem coluna de aceite", suggestion["notes"])
        self.write(self.ENGLISH)
        envelope = plan_table.resolve(self.repo, "", options, {"kind": "milestone", "phase": "alpha"})
        units = sk_queue.validate_envelope(envelope)["units"]
        self.assertEqual([u["status"] for u in units], ["delivered", "ready"])
        self.assertEqual(units[1]["depends_on"], ["T-1"])

    def test_unknown_state_is_reported_not_guessed(self):
        suggestion = plan_table_mapping.suggest(self.ENGLISH.replace("Todo", "Limbo"))
        self.assertIn("limbo", " ".join(suggestion["notes"]))
        self.assertNotIn("limbo", str(suggestion["options"]))

    def suggest(self, header, *rows):
        lines = [header, "|" + "---|" * (header.count("|") - 1), *rows]
        return plan_table_mapping.suggest("\n".join(lines) + "\n")

    def test_canonical_table_wins_over_an_earlier_lookalike(self):
        risks = "| ID | Descrição | Status |\n|---|---|---|\n| R-1 | Atraso | Aberto |\n\n"
        self.assertEqual(plan_table_mapping.suggest(risks + PLAN)["options"], {})

    def test_column_names_with_plural_and_long_forms(self):
        options = self.suggest(
            "| ID | Título | Dependência(s) | Critério de aceitação | Status |",
            "| T-1 | A | T-2 | ok | Todo |", "| T-2 | B | None | ok | Todo |",
        )["options"]
        self.assertEqual(options["depends_column"], "Dependência(s)")
        self.assertEqual(options["acceptance_column"], "Critério de aceitação")

    def test_phase_is_not_the_id_and_due_date_is_not_the_title(self):
        options = self.suggest(
            "| Fase | ID | Entrega | Tarefa | Status |",
            "| F1 | T-1 | 2026-01-10 | Login | Todo |", "| F2 | T-2 | - | Logout | Todo |",
        )["options"]
        self.assertEqual(options["id_column"], "ID")
        self.assertEqual(options["title_column"], "Tarefa")

    def test_ambiguity_and_unmapped_columns_are_reported(self):
        notes = " ".join(self.suggest(
            "| ID | Title | Description | Needs | Status |", "| T-1 | A | x | T-1 | Todo |"
        )["notes"])
        self.assertIn("mais de uma coluna para título", notes)
        self.assertIn("Needs", notes)

    def test_tables_with_different_headers_share_the_states(self):
        base = "| ID | Title | Status |\n|---|---|---|\n| T-1 | A | Todo |\n\n"
        extra = "| ID | Title | Status | {} |\n|---|---|---|---|\n| T-2 | B | Done | x |\n"
        suggestion = plan_table_mapping.suggest(base + extra.format("Notes"))
        self.assertIn("done", suggestion["options"]["done_states"])
        refused = plan_table_mapping.suggest(base + extra.format("Depends on"))
        self.assertIn("o parser ainda recusa o plano", " ".join(refused["notes"]))

    def test_table_of_another_prefix_stays_out_with_a_warning(self):
        head = "| ID | Title | Status |\n|---|---|---|\n"
        text = f"{head}| US-1 | A | Todo |\n\n{head}| BUG-1 | B | Todo |\n"
        suggestion = plan_table_mapping.suggest(text)
        self.assertIn("BUG-NN", " ".join(suggestion["notes"]))
        opts = plan_table.parser_options(suggestion["options"])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            units = plan_table.parse_units(text, opts)
        self.assertEqual([u["id"] for u in units.values()], ["US-1"])
        self.assertIn("BUG-NN", err.getvalue())
        with self.assertRaisesRegex(ValueError, "ID inválido 'BUG-1'"):
            plan_table.parse_units(f"{head}| US-1 | A | Todo |\n| BUG-1 | B | Todo |\n", opts)

    def test_readable_table_wins_over_one_with_unknown_states(self):
        text = (
            "| ID | Descrição | Status |\n|---|---|---|\n| R-1 | Atraso | Mitigado |\n\n"
            "| ID | Title | Status |\n|---|---|---|\n| T-1 | Login | Todo |\n"
        )
        self.assertEqual(plan_table_mapping.suggest(text)["options"]["id_prefix"], "T")

    def test_snake_case_dependency_and_unrelated_acceptance_date(self):
        options = self.suggest(
            "| ID | Title | depends_on | Data de aceite | Status |",
            "| T-1 | A | T-2 | - | Todo |", "| T-2 | B | - | - | Todo |",
        )["options"]
        self.assertEqual(options["depends_column"], "depends_on")
        self.assertEqual(options["acceptance_column"], "")

    def test_unmapped_column_that_cites_units_is_flagged(self):
        notes = self.suggest(
            "| ID | Title | Needs | Status |",
            "| T-1 | A | T-2 | Todo |", "| T-2 | B | x | Todo |",
        )["notes"]
        self.assertIn("parece ser de dependências", " ".join(notes))

    def test_one_blank_title_does_not_hide_the_column(self):
        suggestion = self.suggest(
            "| ID | Title | Status |", "| T-1 | A | Todo |", "| T-2 | - | Todo |"
        )
        self.assertEqual(suggestion["options"]["title_column"], "Title")
        self.assertIn("'Title' vazia", " ".join(suggestion["notes"]))

    def test_states_not_used_yet_are_proposed_too(self):
        options = self.suggest("| ID | Title | Status |", "| T-1 | A | Todo |")["options"]
        self.assertIn("done", options["done_states"])
        self.assertIn("in progress", options["in_progress_states"])
        plan_table.parser_options(options)

    def test_id_column_beats_epic(self):
        suggestion = self.suggest(
            "| Epic | ID | Title | Status |",
            "| E-1 | T-1 | A | Todo |", "| E-2 | T-2 | B | Todo |",
        )
        self.assertEqual(suggestion["options"]["id_prefix"], "T")
        self.assertIn("mais de uma coluna para ID", " ".join(suggestion["notes"]))

    def test_tables_that_are_not_a_queue(self):
        for text in (
            "| Risco | Status |\n|---|---|\n| Atraso | Open |\n",
            "| ID | Title |\n|---|---|\n| T-1 | Sem estado |\n",
            "| ID | Title | Status |\n|---|---|---|\n| T-1 | A | Todo |\n| B-2 | B | Todo |\n",
        ):
            self.assertIsNone(plan_table_mapping.suggest(text), text)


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

    def test_mapping_is_proposed_for_confirmation_and_applied(self):
        self.write(MappingTests.ENGLISH)
        toml = self.init()
        self.assertRegex(toml, r'title_column = "Title"\s+# CONFIRMAR')
        self.assertRegex(toml, r'acceptance_column = ""\s+# CONFIRMAR: coluna ausente')
        bundle, question = self.question()
        self.assertIn("sem aceite", question["options"][0]["label"])
        applied = self.apply(bundle, question["recommendation"])["queue"]["options"]
        self.assertEqual(plan_table.parser_options(applied)["id_prefix"], "T")
        self.assertEqual(applied["acceptance_column"], "")

    def test_each_plan_brings_its_own_mapping(self):
        (self.repo / "docs/a-plan.md").write_text(MappingTests.ENGLISH, encoding="utf-8")
        self.write(MappingTests.ENGLISH.replace("Key", "ID").replace("T-", "K-"))
        bundle, _ = self.question()
        applied = self.apply(bundle, "plan_table:markdown_before_pr:docs/plan.md")
        self.assertEqual(applied["queue"]["options"]["id_prefix"], "K")
        answer = {
            "parser": "plan_table",
            "plan_file": "docs/a-plan.md",
            "options": {"milestone_column": "Marco"},
        }
        options = self.apply(bundle, answer)["queue"]["options"]
        self.assertEqual((options["id_column"], options["milestone_column"]), ("Key", "Marco"))

    def reapply(self, options, answer):
        """`apply` sobre um adaptador que já existe."""
        self.add()
        bundle = sk_doctor._detect_repo(self.repo)
        text = 'schema = 1\n\n[project]\nid = "x"\n\n[queue]\nparser = "plan_table"\n\n[queue.options]\n'
        text += "".join(f"{key} = {json.dumps(value)}\n" for key, value in options.items())
        raw = tomllib.loads(text)
        label = sk_doctor._build_question("queue", self.repo, bundle, raw, raw)["options"][0]["label"]
        out = sk_doctor._apply_answers(text, {"queue": answer}, self.repo, bundle, raw, True)[0]
        return label, tomllib.loads(out)["queue"]["options"]

    def test_configured_adapter_gets_the_mapping_shown_in_the_label(self):
        self.write(MappingTests.ENGLISH)
        label, options = self.reapply({"plan_file": "docs/plan.md"}, "plan_table:markdown_before_pr")
        self.assertIn("ID=Key", label)
        self.assertEqual(options["id_column"], "Key")

    def test_configured_mapping_survives_when_it_reads_the_plan(self):
        custom = {
            "plan_file": "docs/plan.md", "id_prefix": "T", "id_column": "ID",
            "title_column": "Assunto", "status_column": "Andamento",
            "depends_column": "", "acceptance_column": "",
        }
        text = "| ID | Assunto | Andamento |\n|---|---|---|\n| T-1 | A | Pendente |\n"
        self.write(text)
        (self.repo / "docs/v2.md").write_text(text, encoding="utf-8")
        answer = {"parser": "plan_table", "plan_file": "docs/v2.md"}
        self.assertEqual(self.reapply(custom, answer)[1], {**custom, "plan_file": "docs/v2.md"})

    def test_a_bad_row_never_discards_the_custom_mapping(self):
        custom = {
            "plan_file": "docs/plan.md", "id_prefix": "T", "id_column": "ID",
            "title_column": "Title", "status_column": "Status", "depends_column": "",
            "acceptance_column": "", "ready_states": ["na fila"],
        }
        self.write(
            "| ID | Title | Status |\n|---|---|---|\n| T-1 | A | Na fila |\n| T-2 | B | Homologando |\n"
        )
        label, options = self.reapply(custom, "plan_table:markdown_before_pr")
        self.assertIn("homologando", label.casefold())
        self.assertEqual(options, custom)
        answer = {"parser": "plan_table", "options": {"in_progress_states": ["homologando"]}}
        for extra in ({}, {"plan_file": "docs/plan.md"}):
            self.assertEqual(
                self.reapply(custom, {**answer, **extra})[1],
                {**custom, "in_progress_states": ["homologando"]},
            )

    def test_remapping_keeps_the_author_states(self):
        self.write(MappingTests.ENGLISH)
        stale = {"plan_file": "docs/plan.md", "not_ready_states": ["todo"]}
        options = self.reapply(stale, "plan_table:markdown_before_pr")[1]
        self.assertEqual(options["id_column"], "Key")
        self.assertIn("todo", options["not_ready_states"])
        self.assertNotIn("todo", options["ready_states"])

    def test_configured_plan_is_never_swapped_by_the_detected_one(self):
        (self.repo / "docs/roadmap.md").write_text(PLAN.replace("Pendente", "?"), encoding="utf-8")
        label, options = self.reapply({"plan_file": "docs/roadmap.md"}, "plan_table:markdown_before_pr")
        self.assertIn("docs/roadmap.md", label)
        self.assertEqual(options, {"plan_file": "docs/roadmap.md"})

    def test_canonical_plan_is_not_ambiguous_with_a_lookalike(self):
        (self.repo / "docs/a-test-plan.md").write_text(MappingTests.ENGLISH, encoding="utf-8")
        self.assertIn('plan_file = "docs/plan.md"\n', self.init())

    def test_plan_file_must_be_text(self):
        bundle, _ = self.question()
        with self.assertRaises(sk_doctor.InputError):
            self.apply(bundle, {"parser": "plan_table", "plan_file": ["docs/plan.md"]})

    def test_mapping_by_similarity_yields_to_a_dedicated_format(self):
        self.write(MappingTests.ENGLISH)
        (self.repo / "STORIES.md").write_text("# Stories\n", encoding="utf-8")
        self.add()
        self.assertEqual(sk_doctor._detect_queue(self.repo)[1], ["stories_md"])
        self.write(PLAN)
        self.assertEqual(sk_doctor._detect_queue(self.repo)[1], ["stories_md", "plan_table"])

    def test_selector_accepts_linked_id(self):
        self.write(PLAN.replace("| WP-01 |", "| [WP-01](wp/01.md) |"))
        selector = sk_doctor._queue_selector(self.repo, "", "plan_table", {}, plan_table)
        self.assertEqual(selector, {"kind": "single", "id": "WP-01"})


if __name__ == "__main__":
    unittest.main()
