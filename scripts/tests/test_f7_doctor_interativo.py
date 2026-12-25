#!/usr/bin/env python3
"""F7: /skipper doctor interativo — plan (detecção/perguntas) e apply (diff, validação, escrita)."""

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
import tomllib
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
DOCTOR = SCRIPTS / "sk_doctor.py"
sys.path.insert(0, str(SCRIPTS))
import sk_profiles  # noqa: E402

VALID_TOML = '''schema = 1

[project]
id = "valido"
name = "Valido"
main_branch = "main"

[branches]
story = "feat/us-{num}-{slug}"
bug = "fix/bug-{num}-{slug}"
task = "chore/task-{num}-{slug}"
spike = "spike/{slug}"
docs = "docs/{slug}"

[docs]
agent_rules = "AGENTS.md"
spec = "SPEC.md"
spec_read_protocol = "Leia o índice e só as seções indicadas"
canonical = ["SPEC.md", "AGENTS.md", "docs/QUAL.md"]
quality_reuse_rule = "docs/QUAL.md §2"
stories = "STORIES.md"
bugs = "BUG_REPORTS.md"
quality = "docs/QUAL.md"

[guardrails]
source = "AGENTS.md"
reviewer_checks = ["sem dados de cliente em exemplos", "testes deterministicos"]

[commit]
lang = "pt-BR"
trailer_template = "Co-Authored-By: {model} <{email}>"

[queue]
parser = "stories_md"
ref = "origin/main"
on_done = "markdown_before_pr"

[queue.options]
stories_file = "STORIES.md"
bugs_file = "BUG_REPORTS.md"
spec_file = "SPEC.md"
phase_section = "16"
default_platform = "ios"
platforms = ["ios", "android"]
include_phase_bugs = true

[verify]
bootstrap = ["make gen"]
build = "make build"
focused = 'make test TESTS="{tests}"'
full = "make test-shards"
docs_checks = ["make test"]

[verify.map]
"src/**" = ["Tests"]
'''


def clean_env(home, **extra):
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL")
        and not key.startswith(("SKIPPER_", "ACHEI_", "MUSE_", "DSH_"))
    }
    env["HOME"] = str(home)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env.update({key: str(value) for key, value in extra.items()})
    return env


def run_doctor(args, home, **extra):
    return subprocess.run(
        [sys.executable, "-B", str(DOCTOR), *args],
        env=clean_env(home, **extra),
        capture_output=True,
        text=True,
    )


def git(repo, home, *args):
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=clean_env(home),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {args} falhou: {proc.stderr}")
    return proc.stdout


def write_files(repo, files):
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def init_git(repo, home, *, origin_head=True):
    git(repo, home, "init", "-q")
    git(repo, home, "add", ".")
    git(
        repo, home, "-c", "user.name=Teste",
        "-c", "user.email=teste@example.test", "commit", "-qm", "inicial",
    )
    git(repo, home, "update-ref", "refs/remotes/origin/main", "HEAD")
    if origin_head:
        git(
            repo, home, "symbolic-ref",
            "refs/remotes/origin/HEAD", "refs/remotes/origin/main",
        )


def base_files():
    return {
        "AGENTS.md": (
            "# Regras\n\n## Guardrails\n\n"
            "- sem dados de cliente em exemplos\n"
            "- testes deterministicos\n\n"
            "Em divergência entre a unidade e SPEC.md, SPEC.md vence.\n"
        ),
        "SPEC.md": "# Spec\n\n## 16. Fases\n",
        "README.md": "# Projeto\n\nFluxo de git: PR e merge na main.\n",
        "STORIES.md": (
            "# Historias\n\n## US-001 — Base\n\n**Fase** 1\n"
            "**Plataformas:** ios\n\n- [ ] criterio\n"
        ),
        "BUG_REPORTS.md": "# Bugs\n",
        "docs/QUAL.md": "# Qualidade\n\n§2 reuso.\n",
        "docs/HIST.md": "# Historico\n",
        "src/app.py": "print(1)\n",
        "Makefile": (
            "gen:\n\t@true\nbuild:\n\t@true\ntest:\n\t@true\n"
            "check-all:\n\t@true\ntest-shards:\n\t@true\n"
            "TEST_ONLY ?=\n"
        ),
        "package.json": json.dumps({"scripts": {"build": "tsc", "test": "vitest"}}),
        "android/settings.gradle": "// sintetico\n",
        ".github/workflows/ci.yml": "name: ci\non: push\n",
    }


def make_new_repo(base, *, name="demo", origin_head=True):
    home = base / "home"
    home.mkdir(exist_ok=True)
    repo = base / name
    repo.mkdir()
    write_files(repo, base_files())
    init_git(repo, home, origin_head=origin_head)
    return repo, home


def make_valid_repo(base, *, name="valido"):
    home = base / "home"
    home.mkdir(exist_ok=True)
    repo = base / name
    repo.mkdir()
    files = base_files()
    files[".skipper.toml"] = VALID_TOML
    write_files(repo, files)
    init_git(repo, home)
    return repo, home


def question_map(payload):
    return {item["id"]: item for item in payload["questions"]}


def default_answers():
    return {
        "schema": 1,
        "answers": {
            "queue": "stories_md:markdown_before_pr",
            "platforms": {
                "by_platform": {
                    "ios": "standard", "android": "android_candidate", "": "standard",
                },
                "platforms": ["ios", "android"],
                "default_platform": "ios",
                "android": {
                    "each_sha": ["make test", "make build"],
                    "candidate": ["make check-all"],
                    "integration": ["make test"],
                    "device": "make build",
                    "build": "make build",
                    "device_lock_script": "tools/run_android.sh",
                },
            },
            "verify": {
                "bootstrap": ["make gen"],
                "build": "make build",
                "focused": 'make test TESTS="{tests}"',
                "full": "make test-shards",
                "docs_checks": ["make test"],
                "map": {"src/**": ["Tests"]},
            },
            "docs": "detected",
            "delivery": "auto_merge",
            "profile": "global",
            "risk": "parser-markers",
            "commit_trailer": "Co-Authored-By: {model} <{email}>",
            "notifications": "off",
            "paths": "default",
        },
    }


def write_answers(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


class PlanNewRepoTests(unittest.TestCase):
    def test_plan_new_repo_detects_and_asks_only_non_deducible(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_new_repo(Path(tmp))
            result = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["command"], "plan")
            self.assertEqual(payload["schema"], 1)
            self.assertFalse(payload["configured"])
            self.assertFalse(payload["adapter"]["exists"])
            self.assertIsNone(payload["adapter"]["valid"])
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["exit_code"], 0)
            detected = payload["detected"]
            self.assertIn("makefile", detected["stack"])
            self.assertIn("package.json", detected["stack"])
            self.assertTrue(detected["platforms"]["android"])
            self.assertTrue(detected["platforms"]["web"])
            self.assertEqual(detected["platforms"]["kind"], "mista")
            self.assertEqual(detected["queue"]["parser"], "stories_md")
            self.assertEqual(
                detected["queue"]["on_done_suggested"], "markdown_before_pr"
            )
            self.assertEqual(detected["verify"]["build"], "make build")
            self.assertIn("{tests}", detected["verify"]["focused"])
            self.assertEqual(detected["docs"]["agent_rules"], "AGENTS.md")
            self.assertEqual(detected["docs"]["spec"], "SPEC.md")
            self.assertIn("docs/QUAL.md", detected["docs"]["canonical"])
            self.assertTrue(detected["docs"]["divergence_rule"]["found"])
            self.assertIn(
                "SPEC.md vence", detected["docs"]["divergence_rule"]["text"]
            )
            self.assertTrue(detected["docs"]["guardrails"]["found"])
            self.assertEqual(
                len(detected["docs"]["guardrails"]["reviewer_checks"]), 2
            )
            self.assertEqual(detected["ci"]["workflows"], ["ci.yml"])
            self.assertEqual(detected["git"]["main_branch"], "main")
            self.assertEqual(detected["git"]["origin_head"], "origin/main")
            self.assertTrue(detected["git"]["has_git_flow_doc"])

            questions = question_map(payload)
            self.assertEqual(
                set(questions),
                {
                    "queue", "platforms", "verify", "docs", "delivery",
                    "risk", "commit_trailer",
                    "notifications", "paths",
                },
            )
            for ident, question in questions.items():
                with self.subTest(question=ident):
                    self.assertEqual(question["id"], ident)
                    self.assertTrue(question["text"])
                    self.assertTrue(question["field"])
                    self.assertTrue(question["fields"])
                    self.assertTrue(question["reason"])
                    self.assertTrue(question["options"])
                    values = [option["value"] for option in question["options"]]
                    self.assertIn(question["recommendation"], values)
                    for option in question["options"]:
                        self.assertIsInstance(option, dict)
                        self.assertIn("value", option)
                        self.assertIn("label", option)
            self.assertEqual(
                questions["queue"]["recommendation"],
                "stories_md:markdown_before_pr",
            )
            self.assertEqual(questions["platforms"]["recommendation"], "android_candidate")
            self.assertEqual(questions["risk"]["recommendation"], "parser-markers")
            self.assertIn("{model}", questions["commit_trailer"]["recommendation"])
            self.assertIn("queue.options", questions["queue"]["fields"])
            self.assertIn("delivery.by_platform", questions["platforms"]["fields"])
            self.assertIn("guardrails.reviewer_checks", questions["docs"]["fields"])
            review = payload["review_mode"]
            self.assertEqual((review["value"], review["source"]), ("convergence", "default"))
            self.assertIn("é só pedir", review["message"])
            self.assertEqual(
                [opt["value"] for opt in review["options"]],
                ["convergence", "budget", "shadow"],
            )
            agents = payload["agents"]
            self.assertIn("é só pedir", agents["message"])
            self.assertEqual({row["level"] for row in agents["rows"]}, {"normal", "complexo"})
            self.assertEqual(
                {row["harness"] for row in agents["rows"]},
                {"claude", "codex", "opencode", "dsh", "muse", "antigravity"},
            )
            self.assertFalse((repo / ".skipper.toml").exists())
            self.assertFalse((home / "Library").exists())

    def test_plan_ignores_precedente_and_returns_complete_divergence_sentence(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_new_repo(Path(tmp))
            agents = repo / "AGENTS.md"
            agents.write_text(
                "# Regras\n\n## Guardrails\n\n"
                "- sem dados de cliente em exemplos\n"
                "- testes deterministicos\n",
                encoding="utf-8",
            )
            (repo / "docs" / "QUAL.md").write_text(
                "# Qualidade\n\n§2 reuso.\n\n"
                "bloco anterior. Precedente: `AndroidSeedBlockBehaviourTests` em\n",
                encoding="utf-8",
            )
            result = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            rule = payload["detected"]["docs"]["divergence_rule"]
            self.assertFalse(rule["found"])
            self.assertEqual(rule["source"], "default")
            self.assertNotIn("Precedente", rule["text"])

            agents.write_text(
                "# Regras\n\n## Guardrails\n\n"
                "- sem dados de cliente em exemplos\n"
                "- testes deterministicos\n\n"
                "Texto inicial. Em divergência entre a unidade e\n"
                "SPEC.md, SPEC.md vence. Frase final.\n",
                encoding="utf-8",
            )
            result = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            rule = payload["detected"]["docs"]["divergence_rule"]
            self.assertTrue(rule["found"])
            self.assertEqual(
                rule["text"],
                "Em divergência entre a unidade e SPEC.md, SPEC.md vence.",
            )
            self.assertNotIn("Texto inicial", rule["text"])
            self.assertNotIn("Frase final", rule["text"])

    def test_plan_new_repo_without_origin_head_asks_git_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_new_repo(Path(tmp), origin_head=False)
            result = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertFalse(payload["detected"]["git"]["main_branch_confident"])
            self.assertIsNone(payload["detected"]["git"]["origin_head"])
            questions = question_map(payload)
            self.assertIn("git_flow", questions)
            self.assertEqual(questions["git_flow"]["field"], "project.main_branch")
            values = [option["value"] for option in questions["git_flow"]["options"]]
            self.assertIn("main", values)
            self.assertIn("custom", values)
            self.assertIn(questions["git_flow"]["recommendation"], values)

    def test_plan_missing_repo_is_exit_2_with_stable_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            result = run_doctor(
                ["plan", "--repo", str(Path(tmp) / "sumiu"), "--json"], home
            )
            self.assertEqual(result.returncode, 2)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["command"], "plan")
            self.assertEqual(payload["exit_code"], 2)
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["error"])


class PlanConfiguredTests(unittest.TestCase):
    def test_valid_adapter_asks_nothing_and_informs_agents_and_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            result = run_doctor(
                ["plan", "--repo", str(repo), "--harness", "claude", "--json"], home
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertTrue(payload["configured"])
            self.assertTrue(payload["adapter"]["valid"])
            self.assertIsNone(payload["adapter"]["error"])
            self.assertEqual(payload["questions"], [])
            self.assertEqual(payload["auto_fixes"], [])
            self.assertEqual(payload["counts"]["questions"], 0)
            self.assertEqual(payload["counts"]["fail"], 0)
            self.assertEqual(payload["toml"], VALID_TOML)
            agents = payload["agents"]
            self.assertEqual(agents["harness"], "claude")
            self.assertEqual({row["harness"] for row in agents["rows"]}, {"claude"})
            self.assertEqual({row["source"] for row in agents["rows"]}, {"table"})
            self.assertIn(
                ("normal", "implementer_fallback"),
                {(row["level"], row["role"]) for row in agents["rows"]},
            )

    def test_agents_table_marks_adapter_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            (repo / ".skipper.toml").write_text(
                VALID_TOML + '\n[agents.claude.normal.reviewer]\neffort = "max"\n',
                encoding="utf-8",
            )
            args = ["plan", "--repo", str(repo), "--harness", "claude"]
            result = run_doctor(args + ["--json"], home)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = json.loads(result.stdout)["agents"]["rows"]
            changed = [row for row in rows if row["source"] == "adapter"]
            self.assertEqual(
                [(row["level"], row["role"], row["effort"]) for row in changed],
                [("normal", "reviewer", "max")],
            )
            human = run_doctor(args, home)
            self.assertIn("claude · normal · reviewer", human.stdout)
            self.assertIn("é só pedir aqui mesmo", human.stdout)

    def test_configured_repo_tells_review_mode_in_use_and_options(self):
        cases = (
            (None, "convergence", "default", "padrão do Skipper"),
            ("convergence", "convergence", "adapter", "definido em .skipper.toml"),
            ("budget", "budget", "adapter", "definido em .skipper.toml"),
            ("shadow", "shadow", "adapter", "definido em .skipper.toml"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            for configured, value, source, origin in cases:
                with self.subTest(configured=configured):
                    extra = f'\n[delivery]\nreview_mode = "{configured}"\n' if configured else ""
                    (repo / ".skipper.toml").write_text(VALID_TOML + extra, encoding="utf-8")
                    result = run_doctor(["plan", "--repo", str(repo), "--json"], home)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    payload = json.loads(result.stdout)
                    self.assertEqual(payload["questions"], [])
                    review = payload["review_mode"]
                    self.assertEqual(
                        (review["value"], review["source"], review["valid"]), (value, source, True)
                    )
                    self.assertIn(f"em uso: {value}", review["message"])
                    self.assertIn(origin, review["message"])
                    self.assertEqual(
                        [o["value"] for o in review["options"] if o["in_use"]], [value]
                    )
            human = run_doctor(["plan", "--repo", str(repo)], home)
            self.assertIn("Tipo de code review em uso: shadow", human.stdout)

    def test_invalid_review_mode_is_reported_without_question(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            (repo / ".skipper.toml").write_text(
                VALID_TOML + '\n[delivery]\nreview_mode = "rapido"\n', encoding="utf-8"
            )
            result = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["questions"], [])
            self.assertFalse(payload["review_mode"]["valid"])
            self.assertIn("inválido", payload["review_mode"]["message"])

    def test_invalid_adapter_asks_only_the_invalid_question(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            (repo / ".skipper.toml").write_text(
                VALID_TOML.replace(
                    'on_done = "markdown_before_pr"',
                    'on_done = "estrategia-invalida"',
                ),
                encoding="utf-8",
            )
            result = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            self.assertFalse(payload["adapter"]["valid"])
            self.assertIn("queue.on_done", payload["adapter"]["error"])
            self.assertEqual(
                [question["id"] for question in payload["questions"]], ["queue"]
            )
            self.assertEqual(payload["counts"]["fail"], 1)

    def test_invalid_delivery_platform_asks_platforms_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            (repo / ".skipper.toml").write_text(
                VALID_TOML
                + '\n[delivery]\nby_platform = { ios = "perfil-desconhecido" }\n',
                encoding="utf-8",
            )
            result = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            self.assertEqual(
                [question["id"] for question in payload["questions"]],
                ["platforms"],
            )
            self.assertIn("delivery.by_platform", payload["adapter"]["error"])

    def test_partial_adapter_asks_only_missing_or_invalid_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            broken = (
                VALID_TOML
                .replace('source = "AGENTS.md"', 'source = ""')
                .replace(
                    'reviewer_checks = ["sem dados de cliente em exemplos", "testes deterministicos"]',
                    "reviewer_checks = []",
                )
                .replace(
                    'trailer_template = "Co-Authored-By: {model} <{email}>"',
                    'trailer_template = ""',
                )
                .replace('build = "make build"', 'build = "make alvo-inexistente"')
            )
            (repo / ".skipper.toml").write_text(broken, encoding="utf-8")
            result = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            self.assertEqual(
                {question["id"] for question in payload["questions"]},
                {"verify", "docs", "commit_trailer"},
            )
            for absent in (
                "queue", "platforms", "delivery", "profile", "risk",
                "notifications", "paths",
            ):
                self.assertNotIn(absent, question_map(payload))

    def test_minimal_partial_adapter_does_not_get_full_questionnaire(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            minimal = '''schema = 1

[project]
id = "parcial"
name = "Parcial"

[queue]
parser = "stories_md"
ref = "origin/main"
on_done = "markdown_before_pr"

[queue.options]
stories_file = "STORIES.md"
bugs_file = "BUG_REPORTS.md"
spec_file = "SPEC.md"
phase_section = "16"
default_platform = "ios"
platforms = ["ios", "android"]
include_phase_bugs = true
'''
            (repo / ".skipper.toml").write_text(minimal, encoding="utf-8")
            result = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            ids = {question["id"] for question in payload["questions"]}
            self.assertTrue(ids)
            self.assertIn("docs", ids)
            for absent in (
                "queue", "platforms", "delivery", "profile", "risk",
                "notifications", "paths",
            ):
                self.assertNotIn(absent, ids)
            for question in payload["questions"]:
                self.assertTrue(question["text"])
                self.assertTrue(question["options"])
                self.assertIn(
                    question["recommendation"],
                    [option["value"] for option in question["options"]],
                )


class TrailerEmailPlanTests(unittest.TestCase):
    def test_plan_migra_email_fixo_sem_perguntar(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            fixed = VALID_TOML.replace("<{email}>", "<noreply@deepseek.com>")
            self.assertNotEqual(fixed, VALID_TOML)
            (repo / ".skipper.toml").write_text(fixed, encoding="utf-8")
            result = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["questions"], [])
            self.assertEqual(payload["counts"]["questions"], 0)
            self.assertEqual(len(payload["auto_fixes"]), 1)
            fix = payload["auto_fixes"][0]
            self.assertEqual(fix["id"], "commit_trailer")
            self.assertEqual(fix["field"], "commit.trailer_template")
            self.assertEqual(
                fix["current"], "Co-Authored-By: {model} <noreply@deepseek.com>"
            )
            self.assertEqual(fix["value"], "Co-Authored-By: {model} <{email}>")
            self.assertTrue(fix["reason"])

            answers = write_answers(
                Path(tmp) / "answers.json", {"schema": 1, "answers": {}},
            )
            applied = run_doctor([
                "apply", "--repo", str(repo), "--answers", str(answers), "--json",
            ], home)
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            applied_payload = json.loads(applied.stdout)
            self.assertEqual(applied_payload["answers"]["auto"], ["commit_trailer"])
            self.assertEqual(applied_payload["answers"]["provided"], [])
            self.assertIn("<{email}>", applied_payload["toml"])
            self.assertFalse(applied_payload["written"])
            self.assertEqual(
                (repo / ".skipper.toml").read_text(encoding="utf-8"), fixed
            )

    def test_email_fixo_customizado_nao_e_migrado(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            custom = VALID_TOML.replace("<{email}>", "<equipe@exemplo.test>")
            (repo / ".skipper.toml").write_text(custom, encoding="utf-8")
            result = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["questions"], [])
            self.assertEqual(payload["auto_fixes"], [])

    def test_apply_write_migra_trailer_e_check_volta_ok(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            fixed = VALID_TOML.replace(
                "Co-Authored-By: {model}", "Co-Authored-By: DSH {model}"
            ).replace("<{email}>", "<noreply@deepseek.com>")
            (repo / ".skipper.toml").write_text(fixed, encoding="utf-8")
            answers = write_answers(
                Path(tmp) / "answers.json", {"schema": 1, "answers": {}},
            )
            applied = run_doctor([
                "apply", "--repo", str(repo), "--answers", str(answers),
                "--write", "--replace", "--json",
            ], home)
            self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
            applied_payload = json.loads(applied.stdout)
            self.assertTrue(applied_payload["written"])
            self.assertEqual(
                applied_payload["answers"]["auto"], ["commit_trailer"]
            )
            self.assertIn(
                'trailer_template = "Co-Authored-By: {model} <{email}>"',
                (repo / ".skipper.toml").read_text(encoding="utf-8"),
            )
            check = run_doctor(["check", "--repo", str(repo), "--json"], home)
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            items = {
                item["id"]: item for item in json.loads(check.stdout)["items"]
            }
            self.assertEqual(items["commit_trailer"]["status"], "ok")


class ApplyTests(unittest.TestCase):
    def test_apply_profile_can_clear_inherited_runner_for_native_codex_roles(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_new_repo(Path(tmp))
            adapter = VALID_TOML + '''
[agents.codex.normal.reviewer]
model = "opencode-go/glm-5.3-flash"
effort = "max"
runner = "opencode"

[agents.codex.complexo.implementer]
model = "opencode-go/glm-5.3"
effort = "high"
runner = "opencode"
'''
            (repo / ".skipper.toml").write_text(adapter, encoding="utf-8")
            answers = write_answers(Path(tmp) / "answers.json", {
                "schema": 1,
                "answers": {
                    "profile": {
                        "overrides": {
                            "codex": {
                                "normal": {
                                    "reviewer": {
                                        "model": "gpt-6-luna",
                                        "effort": "high",
                                        "runner": "",
                                    },
                                },
                                "complexo": {
                                    "implementer": {
                                        "model": "gpt-6.2-sol",
                                        "effort": "high",
                                        "runner": "",
                                    },
                                },
                            },
                        },
                    },
                },
            })
            result = run_doctor(
                ["apply", "--repo", str(repo), "--answers", str(answers), "--json"],
                home,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["validation"]["ok"])
            self.assertTrue(payload["preflight"]["ok"])
            data = tomllib.loads(payload["toml"])
            self.assertEqual(
                data["agents"]["codex"]["normal"]["reviewer"],
                {"model": "gpt-6-luna", "effort": "high", "runner": ""},
            )
            self.assertEqual(
                data["agents"]["codex"]["complexo"]["implementer"],
                {"model": "gpt-6.2-sol", "effort": "high", "runner": ""},
            )
            resolved = sk_profiles.resolve("codex", data)
            self.assertEqual(
                resolved["roles"]["reviewer"],
                {"model": "gpt-6-luna", "effort": "high"},
            )
            self.assertEqual(
                resolved["roles"]["implementer_risk"],
                {"model": "gpt-6.2-sol", "effort": "high"},
            )
            self.assertFalse(payload["written"])

    def test_apply_new_without_write_validates_and_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_new_repo(Path(tmp))
            answers = write_answers(Path(tmp) / "answers.json", default_answers())
            result = run_doctor(
                ["apply", "--repo", str(repo), "--answers", str(answers), "--json"],
                home,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["command"], "apply")
            self.assertEqual(payload["schema"], 1)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["exit_code"], 0)
            self.assertFalse(payload["written"])
            self.assertFalse(payload["replaced"])
            self.assertFalse(payload["configured_before"])
            self.assertTrue(payload["changed"])
            self.assertIsNone(payload["diff"])
            self.assertTrue(payload["validation"]["ok"])
            self.assertTrue(payload["preflight"]["ok"])
            self.assertTrue(payload["preflight"]["dry_run"])
            self.assertFalse(payload["preflight"]["run_created"])
            self.assertEqual(payload["validation"]["queue"]["units"], 1)
            self.assertFalse((repo / ".skipper.toml").exists())
            self.assertFalse((home / "Library").exists())
            data = tomllib.loads(payload["toml"])
            self.assertEqual(data["queue"]["parser"], "stories_md")
            self.assertEqual(data["queue"]["on_done"], "markdown_before_pr")
            self.assertEqual(data["docs"]["agent_rules"], "AGENTS.md")
            self.assertTrue(data["docs"]["spec_read_protocol"])
            self.assertIn("diverg", data["docs"]["spec_read_protocol"].lower())
            self.assertEqual(
                data["guardrails"]["reviewer_checks"],
                ["sem dados de cliente em exemplos", "testes deterministicos"],
            )
            self.assertEqual(data["delivery"]["auto_merge"], True)
            self.assertEqual(
                data["delivery"]["by_platform"]["android"], "android_candidate"
            )
            self.assertEqual(
                data["delivery"]["android"]["each_sha"],
                ["make test", "make build"],
            )
            self.assertEqual(data["verify"]["full"], "make test-shards")
            self.assertEqual(data["verify"]["map"], {"src/**": ["Tests"]})
            self.assertEqual(data["commit"]["trailer_template"],
                             "Co-Authored-By: {model} <{email}>")
            self.assertEqual(data["notify"]["events"], [])
            self.assertEqual(data["risk"]["seed"], "parser-markers")
            self.assertEqual(
                data["paths"]["worktree_root"],
                "{repo_parent}/{repo}-worktrees/{run_id}",
            )
            self.assertEqual(
                data["paths"]["state_root"],
                "~/Library/Developer/skipper/runs/demo",
            )
            # Nenhum arquivo de run ou worktree foi criado.
            self.assertFalse(list(Path(tmp).rglob("state.json")))

    def test_apply_write_creates_with_o_excl_and_result_is_valid(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_new_repo(Path(tmp))
            answers = write_answers(Path(tmp) / "answers.json", default_answers())
            result = run_doctor(
                [
                    "apply", "--repo", str(repo), "--answers", str(answers),
                    "--write", "--json",
                ],
                home,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertTrue(payload["written"])
            self.assertFalse(payload["replaced"])
            self.assertTrue((repo / ".skipper.toml").is_file())
            self.assertFalse((repo / ".skipper.toml").is_symlink())
            self.assertEqual(
                (repo / ".skipper.toml").read_text(encoding="utf-8"),
                payload["toml"],
            )
            check = run_doctor(["check", "--repo", str(repo), "--json"], home)
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
            check_payload = json.loads(check.stdout)
            self.assertEqual(check_payload["counts"]["fail"], 0)
            plan = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(plan.returncode, 0, plan.stdout + plan.stderr)
            self.assertEqual(
                [q["id"] for q in json.loads(plan.stdout)["questions"]], []
            )

    def test_apply_existing_needs_replace_shows_diff_and_empty_answers_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            answers = write_answers(
                Path(tmp) / "answers.json",
                {"commit_trailer": "Co-Authored-By: {model} <novo@example.test>"},
            )
            before = (repo / ".skipper.toml").read_text(encoding="utf-8")
            dry = run_doctor(
                ["apply", "--repo", str(repo), "--answers", str(answers), "--json"],
                home,
            )
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            dry_payload = json.loads(dry.stdout)
            self.assertTrue(dry_payload["changed"])
            self.assertIn("-trailer_template", dry_payload["diff"])
            self.assertIn("+trailer_template", dry_payload["diff"])
            self.assertIn("novo@example.test", dry_payload["diff"])
            self.assertFalse(dry_payload["written"])
            self.assertEqual(
                (repo / ".skipper.toml").read_text(encoding="utf-8"), before
            )

            refused = run_doctor(
                [
                    "apply", "--repo", str(repo), "--answers", str(answers),
                    "--write", "--json",
                ],
                home,
            )
            self.assertEqual(refused.returncode, 1)
            refused_payload = json.loads(refused.stdout)
            self.assertFalse(refused_payload["written"])
            self.assertTrue(refused_payload["diff"])
            self.assertEqual(
                (repo / ".skipper.toml").read_text(encoding="utf-8"), before
            )
            failed = [item for item in refused_payload["items"] if item["status"] == "fail"]
            self.assertEqual([item["id"] for item in failed], ["arquivo"])
            self.assertIn("--write --replace", failed[0]["fix"])
            self.assertTrue(failed[0]["fix"].startswith("python3 /"))

            replaced = run_doctor(
                [
                    "apply", "--repo", str(repo), "--answers", str(answers),
                    "--write", "--replace", "--json",
                ],
                home,
            )
            self.assertEqual(replaced.returncode, 0, replaced.stdout + replaced.stderr)
            replaced_payload = json.loads(replaced.stdout)
            self.assertTrue(replaced_payload["written"])
            self.assertTrue(replaced_payload["replaced"])
            self.assertTrue(replaced_payload["changed"])
            after = (repo / ".skipper.toml").read_text(encoding="utf-8")
            self.assertIn("novo@example.test", after)
            self.assertTrue(replaced_payload["diff"])
            self.assertEqual(after, replaced_payload["toml"])
            self.assertTrue(replaced_payload["validation"]["ok"])

            empty = write_answers(Path(tmp) / "empty.json", {})
            noop = run_doctor(
                [
                    "apply", "--repo", str(repo), "--answers", str(empty),
                    "--write", "--json",
                ],
                home,
            )
            self.assertEqual(noop.returncode, 0, noop.stdout + noop.stderr)
            noop_payload = json.loads(noop.stdout)
            self.assertFalse(noop_payload["changed"])
            self.assertFalse(noop_payload["written"])
            self.assertEqual(noop_payload["diff"], "")
            self.assertEqual(
                (repo / ".skipper.toml").read_text(encoding="utf-8"), after
            )

    def test_apply_refuses_existing_symlink_with_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            victim = Path(tmp) / "victima.toml"
            victim.write_text(VALID_TOML, encoding="utf-8")
            (repo / ".skipper.toml").unlink()
            (repo / ".skipper.toml").symlink_to(victim)
            answers = write_answers(
                Path(tmp) / "answers.json",
                {"commit_trailer": "Co-Authored-By: {model} <sintetico@example.test>"},
            )
            for extra in ([], ["--write"], ["--write", "--replace"]):
                with self.subTest(extra=extra):
                    result = run_doctor(
                        [
                            "apply", "--repo", str(repo), "--answers", str(answers),
                            "--json", *extra,
                        ],
                        home,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout)
                    payload = json.loads(result.stdout)
                    self.assertFalse(payload["written"])
                    self.assertIn("symlink", payload["error"])
                    self.assertIn("recusa", payload["error"])
                    self.assertFalse(payload["ok"])
                    failed = [item for item in payload["items"] if item["status"] == "fail"]
                    self.assertEqual([item["id"] for item in failed], ["arquivo"])
                    self.assertIn("symlink", failed[0]["message"])
                    self.assertTrue(failed[0]["fix"].startswith("ls -l /"))
                    self.assertTrue((repo / ".skipper.toml").is_symlink())
                    self.assertEqual(victim.read_text(encoding="utf-8"), VALID_TOML)
                    self.assertNotIn(
                        "sintetico@example.test", victim.read_text(encoding="utf-8")
                    )

    def test_apply_normalizes_trailing_newline_before_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            original = VALID_TOML.rstrip("\n")
            (repo / ".skipper.toml").write_text(original, encoding="utf-8")
            answers = write_answers(Path(tmp) / "empty.json", {})
            dry = run_doctor(
                ["apply", "--repo", str(repo), "--answers", str(answers), "--json"],
                home,
            )
            self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
            dry_payload = json.loads(dry.stdout)
            self.assertTrue(dry_payload["changed"])
            self.assertTrue(dry_payload["toml"].endswith("\n"))
            self.assertTrue(dry_payload["diff"])
            self.assertEqual(
                (repo / ".skipper.toml").read_text(encoding="utf-8"), original
            )
            written = run_doctor(
                [
                    "apply", "--repo", str(repo), "--answers", str(answers),
                    "--write", "--replace", "--json",
                ],
                home,
            )
            self.assertEqual(written.returncode, 0, written.stdout + written.stderr)
            written_payload = json.loads(written.stdout)
            self.assertTrue(written_payload["changed"])
            self.assertTrue(written_payload["written"])
            self.assertTrue(written_payload["replaced"])
            self.assertEqual(
                (repo / ".skipper.toml").read_text(encoding="utf-8"),
                written_payload["toml"],
            )
            self.assertTrue(
                (repo / ".skipper.toml").read_text(encoding="utf-8").endswith("\n")
            )

    def test_apply_validation_failure_does_not_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_new_repo(Path(tmp))
            payload = default_answers()
            payload["answers"]["verify"]["build"] = "make alvo-inexistente"
            answers = write_answers(Path(tmp) / "answers.json", payload)
            result = run_doctor(
                [
                    "apply", "--repo", str(repo), "--answers", str(answers),
                    "--write", "--json",
                ],
                home,
            )
            self.assertEqual(result.returncode, 1)
            data = json.loads(result.stdout)
            self.assertFalse(data["written"])
            self.assertFalse(data["validation"]["ok"])
            self.assertFalse(data["preflight"]["ok"])
            self.assertFalse((repo / ".skipper.toml").exists())
            failed = {
                item["id"]: item
                for item in data["validation"]["items"]
                if item["status"] == "fail"
            }
            self.assertIn("verify_commands", failed)
            self.assertIn("alvo-inexistente", failed["verify_commands"]["message"])

    def test_apply_input_errors_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_new_repo(Path(tmp))
            malformed = Path(tmp) / "malformed.json"
            malformed.write_text("{", encoding="utf-8")
            cases = [
                ("missing", Path(tmp) / "nao-existe.json"),
                ("malformed", malformed),
            ]
            for label, answers in cases:
                with self.subTest(case=label):
                    result = run_doctor(
                        ["apply", "--repo", str(repo), "--answers", str(answers), "--json"],
                        home,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout)
                    payload = json.loads(result.stdout)
                    self.assertEqual(payload["exit_code"], 2)
                    self.assertFalse(payload["ok"])
                    self.assertTrue(payload["error"])
                    self.assertFalse((repo / ".skipper.toml").exists())

            bad_payloads = {
                "unknown_question": {"nao_existe": "x"},
                "unknown_option": {"queue": "stories_md:inexistente"},
                "trailer_without_model": {
                    "commit_trailer": "Co-Authored-By: Fulano <x@example.test>"
                },
                "custom_without_object": {"verify": "custom"},
                "unknown_answer_key": {
                    "queue": {"parser": "stories_md", "on_done": "markdown_before_pr",
                              "inventada": 1}
                },
                "unknown_top_level": {"answers": {}, "extra": 1},
            }
            for label, answer_payload in bad_payloads.items():
                with self.subTest(case=label):
                    answers = write_answers(Path(tmp) / f"{label}.json", answer_payload)
                    result = run_doctor(
                        ["apply", "--repo", str(repo), "--answers", str(answers), "--json"],
                        home,
                    )
                    self.assertEqual(result.returncode, 2, result.stdout)
                    self.assertEqual(json.loads(result.stdout)["exit_code"], 2)
                    self.assertFalse((repo / ".skipper.toml").exists())

            valid_answers = write_answers(Path(tmp) / "ok.json", {})
            replace_only = run_doctor(
                [
                    "apply", "--repo", str(repo), "--answers", str(valid_answers),
                    "--replace", "--json",
                ],
                home,
            )
            self.assertEqual(replace_only.returncode, 2)
            self.assertIn("--replace exige --write", replace_only.stdout)
            missing_repo = run_doctor(
                [
                    "apply", "--repo", str(Path(tmp) / "sumiu"), "--answers",
                    str(valid_answers), "--json",
                ],
                home,
            )
            self.assertEqual(missing_repo.returncode, 2)
            self.assertEqual(json.loads(missing_repo.stdout)["exit_code"], 2)

    def test_apply_object_answers_for_profile_notifications_paths_and_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_new_repo(Path(tmp))
            answers = default_answers()
            answers["answers"].update({
                "profile": {
                    "harness": "claude", "level": "normal", "role": "reviewer",
                    "model": "claude-sonnet-5-5", "effort": "high",
                },
                "notifications": {
                    "mode": "telegram", "chat": "42",
                    "events": ["needs_user", "error"],
                },
                "paths": {
                    "state_root": "~/skippertest/runs",
                    "worktree_root": "{repo_parent}/skippertest-wt/{run_id}",
                },
                "delivery": {
                    "mode": "qa", "merge": "label", "merge_label": "verde",
                    "ci": "reconcile",
                },
                "risk": {"seed": "pre_voo", "labels": ["prioridade-alta"]},
            })
            path = write_answers(Path(tmp) / "answers.json", answers)
            result = run_doctor(
                ["apply", "--repo", str(repo), "--answers", str(path), "--json"],
                home,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertFalse(payload["written"])
            self.assertTrue(payload["validation"]["ok"])
            data = tomllib.loads(payload["toml"])
            self.assertEqual(
                data["agents"]["claude"]["normal"]["reviewer"],
                {"model": "claude-sonnet-5-5", "effort": "high"},
            )
            self.assertEqual(data["notify"]["telegram_thread_id"], 42)
            self.assertEqual(data["notify"]["events"], ["needs_user", "error"])
            self.assertEqual(data["paths"]["state_root"], "~/skippertest/runs")
            self.assertEqual(
                data["paths"]["worktree_root"],
                "{repo_parent}/skippertest-wt/{run_id}",
            )
            self.assertFalse(data["delivery"]["auto_merge"])
            self.assertEqual(data["delivery"]["merge"], "label")
            self.assertEqual(data["delivery"]["merge_label"], "verde")
            self.assertEqual(data["delivery"]["ci"], "reconcile")
            self.assertEqual(data["risk"]["seed"], "pre_voo")
            self.assertEqual(data["risk"]["complexo_when"], ["prioridade-alta"])

    def test_apply_fixes_partial_existing_adapter(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            broken = (
                VALID_TOML
                .replace('source = "AGENTS.md"', 'source = ""')
                .replace(
                    'reviewer_checks = ["sem dados de cliente em exemplos", "testes deterministicos"]',
                    "reviewer_checks = []",
                )
                .replace(
                    'trailer_template = "Co-Authored-By: {model} <{email}>"',
                    'trailer_template = ""',
                )
                .replace('build = "make build"', 'build = "make alvo-inexistente"')
            )
            (repo / ".skipper.toml").write_text(broken, encoding="utf-8")
            answers = write_answers(
                Path(tmp) / "answers.json",
                {
                    "verify": {"build": "make build"},
                    "docs": {
                        "guardrails": {
                            "source": "AGENTS.md",
                            "reviewer_checks": [
                                "sem dados de cliente em exemplos",
                                "testes deterministicos",
                            ],
                        },
                    },
                    "commit_trailer": "Co-Authored-By: {model} <{email}>",
                },
            )
            result = run_doctor(
                [
                    "apply", "--repo", str(repo), "--answers", str(answers),
                    "--write", "--replace", "--json",
                ],
                home,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertTrue(payload["written"])
            self.assertTrue(payload["replaced"])
            self.assertTrue(payload["validation"]["ok"])
            data = tomllib.loads((repo / ".skipper.toml").read_text(encoding="utf-8"))
            self.assertEqual(data["verify"]["build"], "make build")
            self.assertEqual(data["guardrails"]["source"], "AGENTS.md")
            self.assertEqual(len(data["guardrails"]["reviewer_checks"]), 2)
            check = run_doctor(["check", "--repo", str(repo), "--json"], home)
            self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_apply_failure_in_preflight_sets_exit_code_1(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = make_valid_repo(Path(tmp))
            answers = write_answers(Path(tmp) / "empty.json", {})
            import sk_doctor

            with mock.patch.object(
                sk_doctor,
                "_validate_candidate",
                return_value=(
                    [sk_doctor._ok("adapter", "proposta válida")],
                    [sk_doctor._fail("preflight_simulado", "falha simulada no pré-voo")],
                    None,
                ),
            ), redirect_stdout(io.StringIO()) as output:
                code = sk_doctor.main(
                    [
                        "apply", "--repo", str(repo), "--answers",
                        str(answers), "--json",
                    ]
                )
            self.assertEqual(code, 1, output.getvalue())
            payload = json.loads(output.getvalue())
            self.assertEqual(payload["exit_code"], 1)
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["validation"]["ok"])
            self.assertFalse(payload["preflight"]["ok"])
            self.assertFalse(payload["written"])

    def test_apply_human_output_prints_toml_and_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, home = make_valid_repo(Path(tmp))
            answers = write_answers(
                Path(tmp) / "answers.json",
                {"commit_trailer": "Co-Authored-By: {model} <humano@example.test>"},
            )
            result = run_doctor(
                ["apply", "--repo", str(repo), "--answers", str(answers)],
                home,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("schema = 1", result.stdout)
            self.assertIn("humano@example.test", result.stdout)
            self.assertIn("+trailer_template", result.stderr)
            self.assertIn("✓ arquivo:", result.stderr)
            self.assertFalse(
                "humano@example.test"
                in (repo / ".skipper.toml").read_text(encoding="utf-8")
            )

    def test_review_mode_is_informed_for_new_repo_and_applies_on_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            home = root / "home"
            repo.mkdir()
            home.mkdir()
            (repo / "README.md").write_text("# Demo\n", encoding="utf-8")
            (repo / "AGENTS.md").write_text("# Regras\n", encoding="utf-8")
            subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
            plan = run_doctor(["plan", "--repo", str(repo), "--json"], home)
            self.assertEqual(plan.returncode, 0, plan.stderr)
            payload = json.loads(plan.stdout)
            self.assertNotIn("review_mode", question_map(payload))
            self.assertNotIn("profile", question_map(payload))
            self.assertIn("review inteligente", payload["review_mode"]["message"].lower())
            for chosen in ("convergence", "budget", "shadow"):
                valid_base = root / f"valid-{chosen}"
                valid_base.mkdir()
                valid_repo, valid_home = make_valid_repo(valid_base)
                answers = write_answers(root / f"ans-{chosen}.json", {"review_mode": chosen})
                res = run_doctor(
                    ["apply", "--repo", str(valid_repo), "--answers", str(answers), "--write", "--replace"],
                    valid_home,
                )
                self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
                parsed = tomllib.loads((valid_repo / ".skipper.toml").read_text(encoding="utf-8"))
                self.assertEqual(parsed["delivery"]["review_mode"], chosen)


if __name__ == "__main__":
    unittest.main()
