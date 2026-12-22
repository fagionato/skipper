#!/usr/bin/env python3
"""Doctor: init (detecção/scaffold), check (adaptador bom/ruim) e env isolado."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

import sk_doctor

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
DOCTOR = SCRIPTS / "sk_doctor.py"
INSTALL = REPO / "install.sh"
FIXTURES = SCRIPTS / "tests" / "fixtures" / "queues"


def clean_env(home, **extra):
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "CODEX_HOME")
        and not key.startswith(("SKIPPER_", "ACHEI_", "MUSE_", "DSH_"))
    }
    env["HOME"] = str(home)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env.update({key: str(value) for key, value in extra.items()})
    return env


def run_doctor(args, *, home, cwd=None, live=False, **extra):
    """Roda o doctor em processo (rápido); live=True usa o subprocesso real.

    Em processo: environ limpo via patch.dict, cwd restaurado no finally e
    SystemExit (argparse) normalizado para returncode, como o subprocesso faria.
    Os testes de fumaça com live=True cobrem o entrypoint CLI de verdade.
    """
    if live:
        return subprocess.run(
            [sys.executable, "-B", str(DOCTOR), *args],
            env=clean_env(home, **extra),
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
        )
    stdout, stderr = io.StringIO(), io.StringIO()
    code = 1
    previous_cwd = os.getcwd()
    try:
        with mock.patch.dict(os.environ, clean_env(home, **extra), clear=True):
            if cwd is not None:
                os.chdir(cwd)
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                try:
                    code = sk_doctor.main(list(args))
                except SystemExit as exc:
                    if exc.code is None:
                        code = 0
                    elif isinstance(exc.code, int):
                        code = exc.code
                    else:
                        code = 1
    finally:
        if cwd is not None:
            os.chdir(previous_cwd)
    return subprocess.CompletedProcess(
        list(args), code, stdout.getvalue(), stderr.getvalue()
    )


def git_repo(repo, home, *, origin_head=True):
    env = clean_env(home)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
    subprocess.run(
        [
            "git", "-C", str(repo), "-c", "user.name=Teste",
            "-c", "user.email=teste@example.test", "commit", "-qm", "inicial",
        ],
        env=env,
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(repo), "update-ref", "refs/remotes/origin/main", "HEAD"],
        env=env,
        check=True,
    )
    if origin_head:
        subprocess.run(
            [
                "git", "-C", str(repo), "symbolic-ref",
                "refs/remotes/origin/HEAD", "refs/remotes/origin/main",
            ],
            env=env,
            check=True,
        )


def common_files(repo, parser):
    (repo / "AGENTS.md").write_text("# Regras\n\nSem dados pessoais.\n", encoding="utf-8")
    (repo / "README.md").write_text("# Projeto\n", encoding="utf-8")
    (repo / "SPEC.md").write_text("# Spec\n\n## 16. Fases\n", encoding="utf-8")
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "QUAL.md").write_text("# Qualidade\n\n§2 reuso.\n", encoding="utf-8")
    (repo / "docs" / "HIST.md").write_text("# Histórico\n", encoding="utf-8")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    (repo / "Makefile").write_text(
        "setup:\n\t@true\ncompile:\n\t@true\ncheck:\n\t@true\ncheck-all:\n\t@true\n",
        encoding="utf-8",
    )
    if parser == "cc_plan":
        (repo / "BUGS.md").write_text("# Bugs\n", encoding="utf-8")


def good_config(parser, queue_extra=""):
    if parser == "stories_md":
        stories, bugs = "STORIES.md", "BUG_REPORTS.md"
    elif parser == "backlog_dir":
        stories = "docs/product/backlog/stories"
        bugs = "docs/product/backlog/bugs"
    else:
        stories, bugs = "docs/execution/plan.md", "BUGS.md"
    return f'''schema = 1

[project]
id = "proj"
name = "Projeto"
main_branch = "main"

[branches]
story = "feat/us-{{num}}-{{slug}}"
bug = "fix/bug-{{num}}-{{slug}}"
task = "chore/task-{{num}}-{{slug}}"
spike = "spike/{{slug}}"
docs = "docs/{{slug}}"

[docs]
agent_rules = "AGENTS.md"
spec = "SPEC.md"
spec_read_protocol = "Leia o índice e só as seções indicadas"
canonical = ["SPEC.md", "AGENTS.md", "docs/QUAL.md", "docs/HIST.md"]
quality_reuse_rule = "docs/QUAL.md §2"
stories = "{stories}"
bugs = "{bugs}"
quality = "docs/QUAL.md"
run_context = "docs/HIST.md"

[guardrails]
source = "AGENTS.md Regras"
reviewer_checks = ["sem dados pessoais"]

[commit]
lang = "pt-BR"
trailer_template = "Co-Authored-By: {{model}} <{{email}}>"

[queue]
parser = "{parser}"
{queue_extra}
[verify]
bootstrap = ["make setup"]
build = "make compile"
focused = 'make check TESTS="{{tests}}"'
full = "make check-all"

[verify.map]
"src/**" = ["CheckTests"]
'''


def make_good_repo(root, parser, *, home=None, name="proj"):
    repo = Path(root) / name
    shutil.copytree(FIXTURES / parser, repo)
    (repo / ".skipper.toml").unlink()
    common_files(repo, parser)
    (repo / ".skipper.toml").write_text(good_config(parser), encoding="utf-8")
    git_repo(repo, home or (Path(root) / "home"))
    return repo


def items_by_id(payload):
    return {item["id"]: item for item in payload["items"]}


class InitTests(unittest.TestCase):
    def test_init_detects_stories_md_makefile_docs_ci_and_origin_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            repo = root / "demo-app"
            repo.mkdir()
            common_files(repo, "stories_md")
            (repo / "STORIES.md").write_text(
                "# Histórias\n\n## US-001 — Base\n\n- [ ] critério\n",
                encoding="utf-8",
            )
            (repo / "BUG_REPORTS.md").write_text("# Bugs\n", encoding="utf-8")
            (repo / "project.yml").write_text("name: Demo\n", encoding="utf-8")
            workflows = repo / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "ci.yml").write_text("name: CI\n", encoding="utf-8")
            (repo / "Makefile").write_text(
                "gen:\n\t@true\nbuild:\n\t@true\n"
                "test:\n\tmake TEST_ONLY=foo\n"
                "test-shards:\n\t@true\n",
                encoding="utf-8",
            )
            git_repo(repo, home)
            before = run_doctor(["init", "--repo", str(repo)], home=home)
            self.assertEqual(before.returncode, 0, before.stderr)
            self.assertFalse((repo / ".skipper.toml").exists())
            self.assertIn("# CONFIRMAR", before.stdout)
            self.assertIn("stack detectada: makefile, xcodegen", before.stdout)
            self.assertIn("CI detectado: .github/workflows (1 workflow(s))", before.stdout)
            data = tomllib.loads(before.stdout)
            self.assertEqual(data["schema"], 1)
            self.assertEqual(data["project"]["id"], "demo-app")
            self.assertEqual(data["project"]["main_branch"], "main")
            self.assertEqual(data["queue"]["parser"], "stories_md")
            self.assertEqual(data["queue"]["ref"], "origin/main")
            self.assertEqual(data["verify"]["bootstrap"], ["make gen"])
            self.assertEqual(data["verify"]["build"], "make build")
            self.assertEqual(data["verify"]["full"], "make test-shards")
            self.assertIn("{tests}", data["verify"]["focused"])
            self.assertEqual(data["docs"]["agent_rules"], "AGENTS.md")
            self.assertEqual(data["docs"]["spec"], "SPEC.md")
            # main_branch veio de origin/HEAD: não deve pedir confirmação nessa linha.
            branch_line = next(
                line for line in before.stdout.splitlines()
                if line.startswith("main_branch =")
            )
            self.assertNotIn("CONFIRMAR", branch_line)

            written = run_doctor(["init", "--repo", str(repo), "--write", "--json"], home=home)
            self.assertEqual(written.returncode, 0, written.stderr)
            payload = json.loads(written.stdout)
            self.assertTrue(payload["written"])
            self.assertEqual(payload["path"], str((repo / ".skipper.toml").resolve()))
            self.assertTrue((repo / ".skipper.toml").is_file())
            original = (repo / ".skipper.toml").read_text(encoding="utf-8")
            refused = run_doctor(["init", "--repo", str(repo), "--write"], home=home)
            self.assertEqual(refused.returncode, 1)
            self.assertIn("já existe", refused.stdout)
            self.assertEqual((repo / ".skipper.toml").read_text(encoding="utf-8"), original)

    def test_init_detects_backlog_dir_with_package_json_without_origin_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "backlog-app"
            shutil.copytree(FIXTURES / "backlog_dir", repo)
            (repo / ".skipper.toml").unlink()
            (repo / "package.json").write_text(
                json.dumps({"name": "x", "scripts": {"build": "tsc", "test": "vitest"}}),
                encoding="utf-8",
            )
            (repo / "AGENTS.md").write_text("# Regras\n", encoding="utf-8")
            result = run_doctor(
                ["init", "--repo", str(repo), "--json"], home=root / "home", live=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["detected"]["queue"], "backlog_dir")
            self.assertIn("package.json", payload["detected"]["stack"])
            self.assertFalse(payload["detected"]["main_branch_confident"])
            data = tomllib.loads(payload["toml"])
            self.assertEqual(data["queue"]["parser"], "backlog_dir")
            self.assertEqual(data["queue"]["options"]["root"], "docs/product/backlog")
            self.assertEqual(data["verify"]["build"], "npm run build")
            self.assertEqual(data["verify"]["full"], "npm test")
            main_line = next(
                line for line in payload["toml"].splitlines()
                if line.startswith("main_branch =")
            )
            self.assertIn("CONFIRMAR", main_line)

    def test_init_detects_cc_plan_and_other_stacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "plan-app"
            shutil.copytree(FIXTURES / "cc_plan", repo)
            (repo / ".skipper.toml").unlink()
            (repo / "pyproject.toml").write_text(
                "[tool.pytest.ini_options]\n", encoding="utf-8"
            )
            (repo / "project.yml").write_text("name: Plan\n", encoding="utf-8")
            result = run_doctor(["init", "--repo", str(repo), "--json"], home=root / "home")
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["detected"]["queue"], "cc_plan")
            for stack in ("pyproject", "xcodegen"):
                self.assertIn(stack, payload["detected"]["stack"])
            data = tomllib.loads(payload["toml"])
            self.assertEqual(data["queue"]["parser"], "cc_plan")
            self.assertEqual(data["queue"]["options"]["id_prefix"], "CC")
            self.assertEqual(data["queue"]["options"]["execution_dir"], "docs/execution")
            self.assertEqual(data["verify"]["bootstrap"], ["xcodegen generate"])
            self.assertEqual(data["verify"]["full"], "pytest")

    def test_init_proposes_commands_for_each_stack(self):
        cases = {
            "makefile": (
                {
                    "Makefile": "gen:\n\t@true\nbuild:\n\t@true\n"
                    "test:\n\t@true\ncheck-all:\n\t@true\n"
                },
                {"build": "make build", "full": "make check-all"},
            ),
            "package.json": (
                {
                    "package.json": json.dumps({
                        "scripts": {"build": "tsc", "test": "vitest"}
                    }) + "\n"
                },
                {"build": "npm run build", "full": "npm test"},
            ),
            "pyproject": (
                {"pyproject.toml": "[tool.pytest.ini_options]\n"},
                {"full": "pytest"},
            ),
            "xcodegen": (
                {"project.yml": "name: App\n"},
                {"bootstrap": ["xcodegen generate"]},
            ),
            "gradle": (
                {"gradlew": "#!/bin/sh\n", "build.gradle": "plugins {}\n"},
                {"build": "./gradlew build", "full": "./gradlew test"},
            ),
            "maven": (
                {"pom.xml": "<project/>\n"},
                {"build": "mvn package", "full": "mvn test"},
            ),
        }
        for stack, (files, expected) in cases.items():
            with self.subTest(stack=stack), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp) / "app"
                repo.mkdir()
                for name, content in files.items():
                    (repo / name).write_text(content, encoding="utf-8")
                result = run_doctor(["init", "--repo", str(repo), "--json"], home=Path(tmp) / "home")
                self.assertEqual(result.returncode, 0, result.stderr)
                payload = json.loads(result.stdout)
                self.assertIn(stack, payload["detected"]["stack"])
                data = tomllib.loads(payload["toml"])
                for key, value in expected.items():
                    self.assertEqual(data["verify"][key], value)

    def test_init_missing_repo_fails_with_absolute_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nao-existe"
            result = run_doctor(["init", "--repo", str(missing), "--json"], home=tmp)
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            self.assertFalse(payload["ok"])
            item = items_by_id(payload)["repo"]
            self.assertEqual(item["status"], "fail")
            self.assertTrue(item["fix"].startswith("/") or str(missing) in item["fix"])

    def test_init_marks_heuristic_docs_lang_and_missing_cc_plan_stories(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "ambiguo"
            repo.mkdir()
            for name in (
                "README.md", "SPECIAL.md", "archive-notes.md", "device.md",
                "quality-of-life.md",
            ):
                (repo / name).write_text("# arquivo\n", encoding="utf-8")
            (repo / "docs" / "execution" / "units").mkdir(parents=True)
            result = run_doctor(["init", "--repo", str(repo), "--json"], home=root / "home")
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            data = tomllib.loads(payload["toml"])
            self.assertEqual(data["docs"]["agent_rules"], "README.md")
            self.assertEqual(data["docs"]["spec"], "SPECIAL.md")
            self.assertEqual(data["docs"]["architecture"], "archive-notes.md")
            self.assertEqual(data["docs"]["development"], "device.md")
            self.assertEqual(data["docs"]["quality"], "quality-of-life.md")
            self.assertEqual(data["docs"]["stories"], "docs/execution/plan.md")
            lines = payload["toml"].splitlines()
            expected = {
                "agent_rules =": "fallback README.md",
                "spec =": "prefixo spec*",
                "architecture =": "prefixo arch*/arq*",
                "development =": "prefixo dev*",
                "quality =": "prefixo qual*",
                "stories =": "plan.md ausente",
                "lang =": "idioma dos commits",
            }
            for prefix, reason in expected.items():
                with self.subTest(prefix=prefix):
                    line = next(line for line in lines if line.startswith(prefix))
                    self.assertIn("# CONFIRMAR", line)
                    self.assertIn(reason, line)

    def test_init_stories_md_spec_file_heuristic_is_confirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "stories"
            repo.mkdir()
            (repo / "STORIES.md").write_text("# Stories\n", encoding="utf-8")
            (repo / "SPECIAL.md").write_text("# arquivo\n", encoding="utf-8")
            result = run_doctor(["init", "--repo", str(repo), "--json"], home=root / "home")
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = json.loads(result.stdout)["toml"].splitlines()
            line = next(line for line in lines if line.startswith("spec_file ="))
            self.assertIn("# CONFIRMAR", line)
            self.assertIn("prefixo spec*", line)

    def test_check_does_not_require_run_context_in_repo(self):
        import sk_doctor
        paths = dict(sk_doctor._declared_doc_paths({"docs": {"spec": "SPEC.md", "run_context": "CONTEXTO.md"}}))
        self.assertIn("docs.spec", paths)
        self.assertNotIn("docs.run_context", paths)

    def test_check_branches_flags_invalid_pattern(self):
        import sk_doctor
        ok = sk_doctor._check_branches(Path("/r"), {"branches": {"story": "{harness}/feat/us-{num}-{slug}"}})
        self.assertEqual(ok["status"], "ok")
        bad = sk_doctor._check_branches(Path("/r"), {"branches": {"story": "feat/{slug!r}"}})
        self.assertEqual(bad["status"], "fail")
        self.assertIn("branches.story", bad["message"])

    def test_init_exact_canonical_docs_do_not_require_confirmation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "canonico"
            repo.mkdir()
            for name in ("AGENTS.md", "SPEC.md", "ARCHITECTURE.md"):
                (repo / name).write_text("# doc\n", encoding="utf-8")
            result = run_doctor(["init", "--repo", str(repo), "--json"], home=root / "home")
            self.assertEqual(result.returncode, 0, result.stderr)
            lines = json.loads(result.stdout)["toml"].splitlines()
            for prefix in ("agent_rules =", "spec =", "architecture ="):
                line = next(line for line in lines if line.startswith(prefix))
                self.assertNotIn("CONFIRMAR", line)

    def test_init_write_refuses_existing_symlink_without_following_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            repo = root / "sym"
            repo.mkdir()
            (repo / "STORIES.md").write_text("## US-001 — Base\n", encoding="utf-8")
            victim = root / "vitima.toml"
            victim.write_text("nao toque\n", encoding="utf-8")
            (repo / ".skipper.toml").symlink_to(victim)
            result = run_doctor(["init", "--repo", str(repo), "--write", "--json"], home=home)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(victim.read_text(encoding="utf-8"), "nao toque\n")
            self.assertTrue((repo / ".skipper.toml").is_symlink())
            self.assertEqual(items_by_id(json.loads(result.stdout))["arquivo"]["status"], "fail")


class PortableTrailerTests(unittest.TestCase):
    def test_tira_email_e_nome_de_harness_fixos(self):
        sys.path.insert(0, str(DOCTOR.parent))
        import sk_doctor

        standard = "Co-Authored-By: {model} <{email}>"
        for template in (
            "Co-Authored-By: {model} <noreply@deepseek.com>",
            "Co-Authored-By: DSH {model} <noreply@deepseek.com>",
            "Co-Authored-By: Claude Code {model} <{email}>",
            standard,
        ):
            with self.subTest(template=template):
                self.assertEqual(sk_doctor._portable_trailer(template), standard)
        custom = "Co-Authored-By: {model} <equipe@exemplo.test>"
        self.assertEqual(sk_doctor._portable_trailer(custom), custom)


class CheckTests(unittest.TestCase):
    def test_check_avisa_email_fixo_no_trailer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            repo = make_good_repo(root, "stories_md", home=home)
            adapter = repo / ".skipper.toml"
            good = adapter.read_text(encoding="utf-8")
            for email, status in (
                ("{email}", "ok"),
                ("noreply@deepseek.com", "warn"),
                ("noreply@example.test", "warn"),
                ("equipe@exemplo.test", "ok"),
            ):
                with self.subTest(email=email):
                    adapter.write_text(good.replace("<{email}>", f"<{email}>"), encoding="utf-8")
                    result = run_doctor(["check", "--repo", str(repo), "--json"], home=home)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    item = items_by_id(json.loads(result.stdout))["commit_trailer"]
                    self.assertEqual(item["status"], status)

    def test_check_good_adapters_for_all_queue_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            for parser in ("stories_md", "backlog_dir", "cc_plan"):
                with self.subTest(parser=parser):
                    repo = make_good_repo(root, parser, home=home, name=f"good-{parser}")
                    result = run_doctor(["check", "--repo", str(repo), "--json"], home=home)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    payload = json.loads(result.stdout)
                    self.assertTrue(payload["ok"])
                    by_id = items_by_id(payload)
                    self.assertEqual(by_id["adapter"]["status"], "ok")
                    self.assertEqual(by_id["queue"]["status"], "ok")
                    self.assertIn(parser, by_id["queue"]["message"])
                    self.assertEqual(by_id["paths"]["status"], "ok")
                    self.assertEqual(by_id["verify_commands"]["status"], "ok")
                    self.assertEqual(by_id["guardrails"]["status"], "ok")
                    self.assertEqual(by_id["verify_map"]["status"], "ok")
                    self.assertEqual(by_id["handoff_golden"]["status"], "ok")

    def test_check_human_output_uses_check_symbols(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = make_good_repo(root, "stories_md", name="human")
            result = run_doctor(["check", "--repo", str(repo)], home=root / "home")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("✓ adapter:", result.stdout)
            self.assertNotIn("✗", result.stdout)

    def test_check_reports_semantic_failures_and_warnings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            repo = make_good_repo(root, "stories_md", home=home, name="bad")
            bad = good_config("stories_md").replace(
                'source = "AGENTS.md Regras"\nreviewer_checks = ["sem dados pessoais"]',
                'source = ""\nreviewer_checks = []',
            ).replace(
                'agent_rules = "AGENTS.md"', 'agent_rules = "SUMIDO.md"'
            ).replace(
                'build = "make compile"', 'build = "make alvo-que-nao-existe"'
            ).replace(
                '"src/**" = ["CheckTests"]', '"lib/**" = ["Tests"]'
            ).replace(
                'trailer_template = "Co-Authored-By: {model} <{email}>"',
                'trailer_template = ""',
            )
            (repo / ".skipper.toml").write_text(bad, encoding="utf-8")
            result = run_doctor(["check", "--repo", str(repo), "--json"], home=home)
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            by_id = items_by_id(payload)
            self.assertEqual(by_id["adapter"]["status"], "ok")
            self.assertEqual(by_id["paths"]["status"], "fail")
            self.assertIn("SUMIDO.md", by_id["paths"]["message"])
            self.assertEqual(by_id["verify_commands"]["status"], "fail")
            self.assertIn("alvo-que-nao-existe", by_id["verify_commands"]["message"])
            self.assertEqual(by_id["guardrails"]["status"], "fail")
            self.assertIn("guardrails.source", by_id["guardrails"]["message"])
            self.assertEqual(by_id["verify_map"]["status"], "warn")
            self.assertIn("src", by_id["verify_map"]["message"])
            self.assertEqual(by_id["handoff_golden"]["status"], "fail")
            for item in payload["items"]:
                if item["fix"]:
                    self.assertNotIn("~", item["fix"])
                    self.assertNotIn(" ./", item["fix"])
                    self.assertTrue(item["fix"].startswith(("/", "bash /", "python3 /", "grep -n", "ls ", "test -e", "make ", "command -v", "sed ")))

    def test_check_invalid_schema_and_broken_queue_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            repo = make_good_repo(root, "stories_md", home=home, name="schema")
            text = (repo / ".skipper.toml").read_text(encoding="utf-8")
            (repo / ".skipper.toml").write_text(
                text.replace("[verify]\n", "[verify]\nchave_estranha = 1\n"),
                encoding="utf-8",
            )
            invalid = run_doctor(["check", "--repo", str(repo), "--json"], home=home)
            self.assertEqual(invalid.returncode, 1)
            payload = json.loads(invalid.stdout)
            self.assertEqual(items_by_id(payload)["adapter"]["status"], "fail")
            self.assertIn("chave_estranha", items_by_id(payload)["adapter"]["message"])

            (repo / ".skipper.toml").write_text(
                text.replace('parser = "stories_md"', 'parser = "stories_md"\nref = "origin/nao-existe"'),
                encoding="utf-8",
            )
            broken = run_doctor(["check", "--repo", str(repo), "--json"], home=home)
            self.assertEqual(broken.returncode, 1)
            payload = json.loads(broken.stdout)
            queue_item = items_by_id(payload)["queue"]
            self.assertEqual(queue_item["status"], "fail")
            self.assertIn("origin/nao-existe", queue_item["message"])
            self.assertIn("queue.ref", queue_item["message"])
            self.assertIn("for-each-ref", queue_item["fix"])
            self.assertIn(str(repo), queue_item["fix"])
            self.assertIn(str(repo / ".skipper.toml"), queue_item["fix"])
            self.assertNotIn("fetch origin", queue_item["fix"])

    def test_check_queue_fix_does_not_suggest_fetch_for_non_git_or_malicious_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            non_git = root / "sem-git"
            non_git.mkdir()
            common_files(non_git, "stories_md")
            (non_git / "STORIES.md").write_text(
                "## US-001 — Base\n\n- [ ] x\n", encoding="utf-8"
            )
            (non_git / "BUG_REPORTS.md").write_text("# Bugs\n", encoding="utf-8")
            (non_git / ".skipper.toml").write_text(
                good_config("stories_md"), encoding="utf-8"
            )
            result = run_doctor(["check", "--repo", str(non_git), "--json"], home=home)
            self.assertEqual(result.returncode, 1)
            item = items_by_id(json.loads(result.stdout))["queue"]
            self.assertEqual(item["status"], "fail")
            self.assertNotIn("fetch origin", item["fix"])
            self.assertIn(str(non_git), item["fix"])
            self.assertTrue("init" in item["fix"] or "clone" in item["fix"])

            repo = make_good_repo(root, "stories_md", home=home, name="malicioso")
            marker = root / "nao-criar.txt"
            text = good_config("stories_md").replace(
                'parser = "stories_md"',
                f'parser = "stories_md"\nref = "$(touch {marker})"',
            )
            (repo / ".skipper.toml").write_text(text, encoding="utf-8")
            bad = run_doctor(["check", "--repo", str(repo), "--json"], home=home)
            self.assertEqual(bad.returncode, 1)
            item = items_by_id(json.loads(bad.stdout))["queue"]
            self.assertEqual(item["status"], "fail")
            self.assertIn("for-each-ref", item["fix"])
            self.assertNotIn("fetch origin", item["fix"])
            self.assertFalse(marker.exists())

    def test_check_warns_on_scaffold_confirmations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "novo"
            repo.mkdir()
            (repo / "STORIES.md").write_text(
                "## US-001 — Base\n\n- [ ] x\n", encoding="utf-8"
            )
            written = run_doctor(["init", "--repo", str(repo), "--write"], home=root / "home")
            self.assertEqual(written.returncode, 0, written.stderr)
            result = run_doctor(["check", "--repo", str(repo), "--json"], home=root / "home")
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            by_id = items_by_id(payload)
            self.assertEqual(by_id["confirmacoes"]["status"], "warn")
            self.assertEqual(by_id["guardrails"]["status"], "fail")


def _fake_cli(path, name, *, auth_rc=0, log=None):
    extra = ""
    if log:
        extra += f'printf "%s\\n" "$*" >> "{log}"\n'
    if name == "gh":
        body = (
            'if [ "${1:-}" = "auth" ]; then\n'
            f"  exit {auth_rc}\n"
            "fi\n"
            f'echo "fake {name} 1.0"\n'
        )
    else:
        body = f'echo "fake {name} 1.0"\n'
    # O log registra argumentos para provar que probes Muse não rodam.
    script = "#!/bin/sh\n" + (extra if name == "muse" else "") + body
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def setup_env(root, *, auth_rc=0, telegram=True, hook=True, install=True):
    home = root / "home"
    home.mkdir(parents=True, exist_ok=True)
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    log_path = root / "cli.log"
    for name in ("gh", "opencode", "codex", "dsh", "agy", "muse", "paseo", "claude"):
        _fake_cli(bin_dir / name, name, auth_rc=auth_rc, log=log_path if name == "muse" else None)
    if install:
        result = subprocess.run(
            ["bash", str(INSTALL)],
            env=clean_env(home),
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr + result.stdout
    repo = root / "projeto"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "README.md").write_text("# projeto sintético\n", encoding="utf-8")
    git_repo(repo, home)
    if hook:
        hooks = home / ".codex" / "hooks.json"
        hooks.parent.mkdir(parents=True, exist_ok=True)
        script = REPO / "scripts" / "sk_codex_quota.py"
        hooks.write_text(
            json.dumps({
                "hooks": {
                    "Stop": [{
                        "hooks": [{
                            "type": "command",
                            "command": (
                                f'python3 -B "{script}" hook --wait-seconds 690000'
                            ),
                            "timeout": 691200,
                        }]
                    }]
                }
            }),
            encoding="utf-8",
        )
    if telegram:
        secret = home / ".config" / "secretaria"
        secret.mkdir(parents=True, exist_ok=True)
        token = secret / "telegram.teste.token"
        token.write_text("123:token-de-teste\n", encoding="utf-8")
        (secret / "skipper-notify.json").write_text(
            json.dumps({
                "telegram": {
                    "enabled": True,
                    "chat_id": "42",
                    "token_file": str(token),
                },
                "local": {"enabled": False},
            }),
            encoding="utf-8",
        )
    path = os.pathsep.join([
        str(bin_dir),
        os.path.dirname(sys.executable),
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    ])
    return home, bin_dir, path, log_path, repo


class EnvTests(unittest.TestCase):
    def test_env_good_environment_all_ok_and_muse_probes_not_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, log, repo = setup_env(root)
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
                live=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["counts"]["fail"], 0)
            self.assertTrue(payload["ok"])
            self.assertFalse(payload["probe"])
            by_id = items_by_id(payload)
            for name, item in by_id.items():
                self.assertEqual(item["status"], "ok", f"{name}: {item}")
            for ident in (
                "cli_git", "cli_dsh", "cli_agy", "cli_claude", "disk",
                "repo_git", "origin_head", "main_branch", "harness_resume",
            ):
                self.assertIn(ident, by_id)
            self.assertFalse(any(name.startswith("probe_") for name in by_id))
            self.assertIn("sk_muse_probe.py", by_id["muse_probes"]["message"])
            if log.exists():
                called = log.read_text(encoding="utf-8")
                self.assertIn("--version", called)
                for forbidden in ("usage", "exec", "model-profile", "session-message"):
                    self.assertNotIn(forbidden, called)

    def test_env_missing_cli_and_gh_unauthenticated_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, bin_dir, path, _, repo = setup_env(root, auth_rc=1)
            (bin_dir / "codex").unlink()
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
            )
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            by_id = items_by_id(payload)
            self.assertEqual(by_id["cli_gh"]["status"], "fail")
            self.assertIn("autenticado", by_id["cli_gh"]["message"])
            self.assertTrue(by_id["cli_gh"]["fix"].startswith("/"))
            self.assertEqual(by_id["cli_codex"]["status"], "fail")
            self.assertIn("codex", by_id["cli_codex"]["message"])

    def test_env_missing_symlink_and_divergent_agent_hash_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root)
            (home / ".codex" / "skills" / "skipper").unlink()
            agent = home / ".claude" / "agents" / "skipper-revisor.md"
            agent.unlink()
            agent.write_text("# versão trocada\n", encoding="utf-8")
            before = (REPO / "agents" / "claude" / "skipper-revisor.md").read_bytes()
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
            )
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            by_id = items_by_id(payload)
            self.assertEqual(by_id["skill_codex"]["status"], "fail")
            self.assertIn(str(INSTALL), by_id["skill_codex"]["fix"])
            self.assertEqual(by_id["agents_global_claude"]["status"], "fail")
            self.assertIn("skipper-revisor.md", by_id["agents_global_claude"]["message"])
            self.assertTrue(by_id["agents_global_claude"]["fix"].startswith("ls -l /"))
            self.assertNotIn(str(INSTALL), by_id["agents_global_claude"]["fix"])
            self.assertEqual(
                (REPO / "agents" / "claude" / "skipper-revisor.md").read_bytes(), before
            )

    def test_env_wrong_in_repo_targets_are_foreign_with_inspection_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root)
            skill = home / ".claude" / "skills" / "skipper"
            skill.unlink()
            skill.symlink_to(REPO / "README.md")
            agent = home / ".claude" / "agents" / "skipper-implementador.md"
            agent.unlink()
            agent.symlink_to(REPO / "README.md")
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
            )
            self.assertEqual(result.returncode, 1)
            by_id = items_by_id(json.loads(result.stdout))
            for ident, target in (
                ("skill_claude", skill),
                ("agents_global_claude", agent),
            ):
                with self.subTest(ident=ident):
                    item = by_id[ident]
                    self.assertEqual(item["status"], "fail")
                    self.assertEqual(item["fix"], f"ls -l {target}")
                    self.assertNotIn(str(INSTALL), item["fix"])

    def test_env_local_divergent_agent_is_warning_and_telegram_missing_warns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root, telegram=False)
            local = repo / ".opencode" / "agents"
            local.mkdir(parents=True)
            (local / "skipper-implementador.md").write_text(
                "# definição local divergente\n", encoding="utf-8"
            )
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            by_id = items_by_id(payload)
            self.assertEqual(by_id["agents_local"]["status"], "warn")
            self.assertIn("skipper-implementador.md", by_id["agents_local"]["message"])
            expected_global = home / ".config" / "opencode" / "agents" / "skipper-implementador.md"
            expected_local = (
                repo.resolve()
                / ".opencode"
                / "agents"
                / "skipper-implementador.md"
            )
            self.assertEqual(
                by_id["agents_local"]["fix"],
                f"diff -u {expected_global} {expected_local}",
            )
            self.assertNotIn("cp ", by_id["agents_local"]["fix"])
            self.assertEqual(by_id["telegram"]["status"], "warn")
            self.assertIn("notify.sh", by_id["telegram"]["fix"])

    def test_env_probe_runs_installed_runner_probes_only_with_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, bin_dir, path, _, repo = setup_env(root)
            (bin_dir / "dsh").unlink()
            env = clean_env(home, PATH=path, XDG_CONFIG_HOME=home / ".config")
            import sk_doctor

            calls = []

            def fake_probe(runner, script, repo_arg, out_dir, timeout=600):
                calls.append((runner, script, str(repo_arg), str(out_dir)))
                return sk_doctor._ok(f"probe_{runner}", f"probe {runner}: ok")

            with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(
                sk_doctor, "_probe_runner", side_effect=fake_probe
            ) as patched:
                items = sk_doctor.run_env(repo, probe=True)
                self.assertEqual(
                    sorted(call[0] for call in calls),
                    ["antigravity", "claude", "codex", "muse", "opencode"],
                )
                self.assertEqual(
                    sorted(script for _, script, _, _ in calls),
                    [
                        "sk_antigravity_runner.py", "sk_claude_runner.py",
                        "sk_codex_runner.py", "sk_muse_runner.py",
                        "sk_opencode_runner.py",
                    ],
                )
                by_id = {item["id"]: item for item in items}
                self.assertNotIn("probe_dsh", by_id)
                self.assertIn("probe_opencode", by_id)
                self.assertEqual(by_id["probe_opencode"]["status"], "ok")
                self.assertEqual(len(calls), 5)

                calls.clear()
                patched.reset_mock()
                default_items = sk_doctor.run_env(repo, probe=False)
                patched.assert_not_called()
                self.assertEqual(calls, [])
                self.assertFalse(
                    any(item["id"].startswith("probe_") for item in default_items)
                )

    def test_env_redacts_secrets_in_telegram_and_probe_errors(self):
        import sk_doctor

        token = "123456789:" + "A" * 35
        raw_error = (
            f"falha token={token} Authorization: Bearer supersecreto123 "
            "password=minhasenha"
        )
        with mock.patch.object(
            sk_doctor,
            "_run",
            return_value=subprocess.CompletedProcess(
                args=[], returncode=1, stdout="", stderr=raw_error
            ),
        ):
            telegram_item = sk_doctor._check_telegram()
        self.assertEqual(telegram_item["status"], "warn")
        self.assertIn("<REDACTED>", telegram_item["message"])
        for secret in (token, "supersecreto123", "minhasenha"):
            self.assertNotIn(secret, telegram_item["message"])

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "ev"
            with mock.patch.object(
                sk_doctor,
                "_run",
                return_value=subprocess.CompletedProcess(
                    args=[], returncode=1, stdout="", stderr=raw_error
                ),
            ):
                probe_item = sk_doctor._probe_runner(
                    "opencode", "sk_opencode_runner.py", None, out_dir
                )
            self.assertEqual(probe_item["status"], "fail")
            self.assertIn("<REDACTED>", probe_item["message"])
            for secret in (token, "supersecreto123", "minhasenha"):
                self.assertNotIn(secret, probe_item["message"])

            payload_error = json.dumps({"ok": False, "error": raw_error})
            with mock.patch.object(
                sk_doctor,
                "_run",
                return_value=subprocess.CompletedProcess(
                    args=[], returncode=1, stdout=payload_error, stderr=""
                ),
            ):
                payload_item = sk_doctor._probe_runner(
                    "codex", "sk_codex_runner.py", None, out_dir
                )
            self.assertEqual(payload_item["status"], "fail")
            self.assertIn("<REDACTED>", payload_item["message"])
            for secret in (token, "supersecreto123", "minhasenha"):
                self.assertNotIn(secret, payload_item["message"])

    def test_env_main_branch_mismatch_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root)
            (repo / ".skipper.toml").write_text(
                '[project]\nid = "projeto"\nname = "Projeto"\nmain_branch = "master"\n',
                encoding="utf-8",
            )
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
            )
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            item = items_by_id(payload)["main_branch"]
            self.assertEqual(item["status"], "fail")
            self.assertIn("master", item["message"])
            self.assertIn("main", item["message"])
            self.assertTrue("main_branch" in item["fix"])

    def test_env_origin_head_missing_warns_and_infers_main(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root)
            subprocess.run(
                ["git", "-C", str(repo), "symbolic-ref", "-d", "refs/remotes/origin/HEAD"],
                env=clean_env(home),
                check=True,
                capture_output=True,
            )
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            payload = json.loads(result.stdout)
            by_id = items_by_id(payload)
            self.assertEqual(by_id["origin_head"]["status"], "warn")
            self.assertEqual(by_id["repo_git"]["status"], "ok")
            self.assertEqual(by_id["main_branch"]["status"], "ok")
            self.assertIn("origin/HEAD", by_id["origin_head"]["message"])

    def test_env_missing_stop_hook_fails_with_absolute_script_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root, hook=False)
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
            )
            self.assertEqual(result.returncode, 1)
            payload = json.loads(result.stdout)
            item = items_by_id(payload)["codex_hook_stop"]
            self.assertEqual(item["status"], "fail")
            self.assertIn(str(REPO / "scripts" / "sk_codex_quota.py"), item["fix"])
            self.assertIn(str(home / ".codex" / "hooks.json"), item["fix"])
            self.assertNotIn(str(repo / ".codex"), item["fix"])

    def test_env_human_output_has_symbols_and_absolute_fixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root, telegram=False)
            result = run_doctor(
                ["env", "--repo", str(repo)],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("✓", result.stdout)
            self.assertIn("⚠ telegram:", result.stdout)
            self.assertIn("corrigir: bash /", result.stdout)

    def test_env_xdg_relative_falls_back_to_home_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root)
            rel = root / "cwd"
            rel.mkdir()
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                cwd=rel,
                PATH=path,
                XDG_CONFIG_HOME="relcfg",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            by_id = items_by_id(json.loads(result.stdout))
            self.assertEqual(by_id["skill_opencode"]["status"], "ok")
            self.assertEqual(by_id["skill_antigravity"]["status"], "ok")
            self.assertEqual(by_id["agents_global_opencode"]["status"], "ok")
            self.assertFalse((rel / "relcfg").exists())

    def test_env_optional_dir_expands_tilde_and_ignores_relative(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root)
            muse_dir = home / "muse-skills"
            muse_dir.mkdir()
            (muse_dir / "skipper").symlink_to(REPO / "skill")
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
                SKIPPER_MUSE_SKILLS_DIR="~/muse-skills",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            by_id = items_by_id(json.loads(result.stdout))
            self.assertEqual(by_id["skill_muse"]["status"], "ok")

            relative = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
                SKIPPER_MUSE_SKILLS_DIR="muse-skills-relativo",
            )
            self.assertEqual(relative.returncode, 0, relative.stderr)
            item = items_by_id(json.loads(relative.stdout))["skill_muse"]
            self.assertEqual(item["status"], "warn")
            self.assertIn("absoluto", item["message"])

    def test_env_stop_hook_fix_is_idempotent_and_preserves_other_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root, hook=False)
            hooks = home / ".codex" / "hooks.json"
            hooks.parent.mkdir(parents=True, exist_ok=True)
            hooks.write_text(
                json.dumps({
                    "hooks": {
                        "Stop": [{
                            "hooks": [{
                                "type": "command",
                                "command": "echo outro-hook",
                            }]
                        }]
                    }
                }),
                encoding="utf-8",
            )
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
            )
            self.assertEqual(result.returncode, 1)
            item = items_by_id(json.loads(result.stdout))["codex_hook_stop"]
            self.assertEqual(item["status"], "fail")
            self.assertIn("sk_codex_quota.py", item["fix"])
            env = clean_env(home, PATH=path, XDG_CONFIG_HOME=home / ".config")
            for _ in range(2):
                run = subprocess.run(
                    ["/bin/sh", "-c", item["fix"]],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(run.returncode, 0, run.stderr)
            data = json.loads(hooks.read_text(encoding="utf-8"))
            commands = [
                hook["command"]
                for entry in data["hooks"]["Stop"]
                for hook in entry.get("hooks", [])
            ]
            self.assertEqual(sum("sk_codex_quota.py" in cmd for cmd in commands), 1)
            self.assertEqual(sum("outro-hook" in cmd for cmd in commands), 1)
            after = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home,
                PATH=path,
                XDG_CONFIG_HOME=home / ".config",
            )
            self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
            self.assertEqual(
                items_by_id(json.loads(after.stdout))["codex_hook_stop"]["status"], "ok"
            )

    def test_env_stop_hook_only_in_project_warns_and_installs_global(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root)
            local = repo / ".codex" / "hooks.json"
            local.parent.mkdir(parents=True)
            (home / ".codex" / "hooks.json").rename(local)
            args = ["env", "--repo", str(repo), "--json"]
            env = {"PATH": path, "XDG_CONFIG_HOME": home / ".config"}
            result = run_doctor(args, home=home, **env)
            item = items_by_id(json.loads(result.stdout))["codex_hook_stop"]
            self.assertEqual(item["status"], "warn")
            subprocess.run(
                ["/bin/sh", "-c", item["fix"]], env=clean_env(home, **env), check=True,
            )
            after = run_doctor(args, home=home, **env)
            item = items_by_id(json.loads(after.stdout))["codex_hook_stop"]
            self.assertEqual(item["status"], "ok")

    def test_env_global_stop_hook_accepts_project_with_unrelated_hooks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root)
            local = repo / ".codex" / "hooks.json"
            local.parent.mkdir(parents=True)
            local.write_text(
                json.dumps({"hooks": {"Stop": [{"hooks": [
                    {"type": "command", "command": "echo outro-hook"},
                ]}]}}),
                encoding="utf-8",
            )
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home, PATH=path, XDG_CONFIG_HOME=home / ".config",
            )
            item = items_by_id(json.loads(result.stdout))["codex_hook_stop"]
            self.assertEqual(item["status"], "ok")

    def test_env_stop_hook_rejects_unusable_script_paths_and_fix_repairs_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root)
            args = ["env", "--repo", str(repo), "--json"]
            env = {"PATH": path, "XDG_CONFIG_HOME": home / ".config"}
            hooks = home / ".codex" / "hooks.json"
            for script in (
                "$SKIPPER_DIR/scripts/sk_codex_quota.py",
                "$(git rev-parse --show-toplevel)/scripts/sk_codex_quota.py",
                "./scripts/sk_codex_quota.py",
                str(root / "clone-apagado" / "sk_codex_quota.py"),
            ):
                with self.subTest(script=script):
                    command = f'python3 -B "{script}" hook --wait-seconds 690000'
                    hooks.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [
                        {"type": "command", "command": command},
                    ]}]}}), encoding="utf-8")
                    result = run_doctor(args, home=home, **env)
                    item = items_by_id(json.loads(result.stdout))["codex_hook_stop"]
                    self.assertEqual(item["status"], "warn")
                    subprocess.run(
                        ["/bin/sh", "-c", item["fix"]], env=clean_env(home, **env), check=True,
                    )
                    after = run_doctor(args, home=home, **env)
                    item = items_by_id(json.loads(after.stdout))["codex_hook_stop"]
                    self.assertEqual(item["status"], "ok")

    def test_env_stop_hook_invalid_structure_fails_without_overwriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, _, path, _, repo = setup_env(root)
            hooks = home / ".codex" / "hooks.json"
            for content in ("[]", '{"hooks": []}', '{"hooks": {"Stop": {}}}', "{"):
                with self.subTest(content=content):
                    hooks.write_text(content, encoding="utf-8")
                    result = run_doctor(
                        ["env", "--repo", str(repo), "--json"],
                        home=home, PATH=path, XDG_CONFIG_HOME=home / ".config",
                    )
                    item = items_by_id(json.loads(result.stdout))["codex_hook_stop"]
                    self.assertEqual(item["status"], "fail")
                    self.assertIn("inválid", item["message"])
                    self.assertIn("json.tool", item["fix"])

    def test_env_stop_hook_follows_relative_codex_home_as_absolute(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home, _, path, _, repo = setup_env(root, hook=False)
            result = run_doctor(
                ["env", "--repo", str(repo), "--json"],
                home=home, cwd=root, PATH=path, XDG_CONFIG_HOME=home / ".config",
                CODEX_HOME="codex-alt",
            )
            item = items_by_id(json.loads(result.stdout))["codex_hook_stop"]
            self.assertEqual(item["status"], "fail")
            self.assertIn(str(root / "codex-alt" / "hooks.json"), item["message"])


if __name__ == "__main__":
    unittest.main()
