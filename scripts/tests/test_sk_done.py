#!/usr/bin/env python3
"""Estratégias `queue.on_done` (`sk_done.py`): check, sync-docs e ganchos dos perfis."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sk_config  # noqa: E402
import sk_done  # noqa: E402
import sk_state  # noqa: E402
from queue_helpers import copy_fixture  # noqa: E402
from test_sk_unit import FAKE_GH, Base, sh  # noqa: E402

ACTIVITY = r'''
import argparse, re, sys
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--file", required=True)
parser.add_argument("--unit", required=True)
parser.add_argument("--status", required=True)
parser.add_argument("--fora")
args = parser.parse_args()
path = Path(args.file)
text = path.read_text(encoding="utf-8")
if path.name == "STORIES.md":
    lines = text.splitlines(True)
    out = []
    inside = False
    for line in lines:
        if line.startswith("## "):
            inside = line.startswith("## " + args.unit + " ")
        if inside:
            line = line.replace("- [ ]", "- [x]")
        out.append(line)
    text = "".join(out)
elif path.name == "BUG_REPORTS.md":
    lines = text.splitlines(True)
    out = []
    inside = False
    for line in lines:
        if line.startswith("## "):
            inside = line.strip() == "## " + args.unit
        if inside and line.strip().startswith("status:"):
            line = "status: resolved\n"
        out.append(line)
    text = "".join(out)
elif "docs/product/backlog" in path.as_posix():
    text = re.sub(r"(?m)^state:.*$", "state: done", text, count=1)
else:
    text = re.sub(r'(?m)^status:.*$', 'status: "delivered"', text, count=1)
path.write_text(text, encoding="utf-8")
if args.fora:
    Path(args.fora).write_text("fora do permitido\n", encoding="utf-8")
'''


def fake_gh_text():
    text = FAKE_GH
    text = text.replace(
        '    p["body"] = open(opt("--body-file")).read()\n    save()',
        '    if "--add-label" in a:\n'
        '        p.setdefault("labels", []).append(opt("--add-label"))\n'
        '    if "--body-file" in a:\n'
        '        p["body"] = open(opt("--body-file")).read()\n'
        '    save()',
    )
    text = text.replace(
        '"baseRefName": "main", "state": "OPEN",',
        '"baseRefName": opt("--base") or "main", "state": "OPEN",',
    )
    text = text.replace(
        '["git", "--git-dir", os.environ["FAKE_GH_ORIGIN"], "rev-parse", "main"]',
        '["git", "--git-dir", os.environ["FAKE_GH_ORIGIN"], "rev-parse", p.get("baseRefName", "main")]',
    )
    text = text.replace(
        '["push", "-q", "origin", "HEAD:main"]',
        '["push", "-q", "origin", "HEAD:" + p.get("baseRefName", "main")]',
    )
    return text


def git(repo, *args, check=True):
    proc = subprocess.run(
        ["git", "-C", str(repo), *[str(arg) for arg in args]],
        capture_output=True,
        text=True,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {args} falhou: {proc.stderr}")
    return proc.stdout.strip()


def git_env():
    return {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.test",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.test",
    }


def make_git_repo(tmp, parser_name, config, helper):
    root = Path(tmp)
    repo = copy_fixture(parser_name, root / "repo")
    (repo / ".skipper.toml").write_text(config, encoding="utf-8")
    bin_dir = root / "bin"
    bin_dir.mkdir()
    helper_path = root / "mark_unit.py"
    helper_path.write_text(ACTIVITY, encoding="utf-8")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "t")
    git(repo, "config", "user.email", "t@example.test")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base sintética")
    base = git(repo, "rev-parse", "HEAD")
    return repo, base, helper_path, bin_dir


def queue_config(parser, options, *, on_done, extra=""):
    return (
        '[project]\nid = "demo"\nname = "Demo"\n\n'
        "[queue]\n"
        f'parser = "{parser}"\n'
        'ref = "origin/main"\n'
        f'on_done = "{on_done}"\n\n'
        "[queue.options]\n"
        + options
        + "\n"
        + extra
    )


STORIES_OPTIONS = (
    'stories_file = "STORIES.md"\n'
    'bugs_file = "BUG_REPORTS.md"\n'
    'spec_file = "SPEC.md"\n'
    'phase_section = "16"\n'
    'default_platform = "ios"\n'
    'platforms = ["ios", "android"]\n'
    "include_phase_bugs = true\n"
)
BACKLOG_OPTIONS = (
    'root = "docs/product/backlog"\n'
    'kinds = ["EP", "US", "TASK", "BUG"]\n'
    'done_states = ["done"]\n'
    'dropped_states = ["dropped"]\n'
    'not_ready_states = ["backlog", ""]\n'
    "include_epic_body_refs = true\n"
)
CC_OPTIONS = (
    'execution_dir = "docs/execution"\n'
    'plan_file = "docs/execution/plan.md"\n'
    'units_dir = "docs/execution/units"\n'
    'spikes_dir = "docs/execution/spikes"\n'
    'id_prefix = "CC"\n'
    'order_policy = "plan-order-v1"\n'
)

class CheckStrategyTests(unittest.TestCase):
    def test_markdown_before_pr_verifica_parser_e_diff(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, _helper, _bin = make_git_repo(
                tmp,
                "stories_md",
                queue_config("stories_md", STORIES_OPTIONS, on_done="markdown_before_pr"),
                None,
            )
            # Antes de editar, falha fechado listando o que falta.
            with self.assertRaises(sk_done.DoneError) as caught:
                sk_done.check_unit(
                    "US-001",
                    repo,
                    config=sk_config.load_config(repo),
                    ref="HEAD",
                    base=base,
                )
            missing = caught.exception.missing
            self.assertTrue(any("não está entregue" in item for item in missing))
            self.assertTrue(any("não toca" in item for item in missing))
            # Edita os critérios no arquivo da unidade e commita.
            stories = repo / "STORIES.md"
            text = stories.read_text(encoding="utf-8")
            start = text.index("## US-001")
            end = text.index("## US-002")
            block = text[start:end].replace("- [ ]", "- [x]")
            stories.write_text(text[:start] + block + text[end:], encoding="utf-8")
            git(repo, "add", "STORIES.md")
            git(repo, "commit", "-qm", "marca US-001")
            out = sk_done.check_unit(
                "US-001",
                repo,
                config=sk_config.load_config(repo),
                ref="HEAD",
                base=base,
            )
            self.assertTrue(out["ok"])
            self.assertEqual(out["strategy"], "markdown_before_pr")
            self.assertEqual(out["source_path"], "STORIES.md")

    def test_frontmatter_before_pr_exige_secoes_por_tipo(self):
        with tempfile.TemporaryDirectory() as tmp:
            sections = (
                "\n[queue.on_done_sections]\n"
                'task = ["Evidência"]\n'
                'bug = ["Causa raiz", "Resolução", "Regressão"]\n'
            )
            repo, base, _helper, _bin = make_git_repo(
                tmp,
                "backlog_dir",
                queue_config(
                    "backlog_dir",
                    BACKLOG_OPTIONS,
                    on_done="frontmatter_before_pr",
                    extra=sections,
                ),
                None,
            )
            task = repo / "docs/product/backlog/tasks/TASK-001-tecnica.md"
            text = task.read_text(encoding="utf-8").replace("state: ready", "state: done")
            task.write_text(text, encoding="utf-8")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "marca TASK-001 sem seção")
            with self.assertRaises(sk_done.DoneError) as caught:
                sk_done.check_unit(
                    "TASK-001",
                    repo,
                    config=sk_config.load_config(repo),
                    ref="HEAD",
                    base=base,
                )
            self.assertIn("## Evidência", "; ".join(caught.exception.missing))
            task.write_text(text.rstrip() + "\n\n## Evidência\n\nTeste focado verde.\n", encoding="utf-8")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "adiciona evidência")
            out = sk_done.check_unit(
                "TASK-001",
                repo,
                config=sk_config.load_config(repo),
                ref="HEAD",
                base=base,
            )
            self.assertTrue(out["ok"])
            self.assertEqual(out["strategy"], "frontmatter_before_pr")

    def test_check_cc_plan_reconhece_delivered_declarado_com_diff_no_arquivo(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, _helper, _bin = make_git_repo(
                tmp,
                "cc_plan",
                queue_config(
                    "cc_plan",
                    CC_OPTIONS,
                    on_done="post_merge_docs_branch",
                    extra=(
                        "\n[branches]\n"
                        'docs = "docs/{slug}"\n\n'
                        "[delivery.post_merge]\n"
                        'allowed_paths = ["docs/execution/"]\n'
                        'gate = "light_ok"\n'
                    ),
                ),
                None,
            )
            unit_path = repo / "docs/execution/units/CC-US-003.md"
            text = unit_path.read_text(encoding="utf-8").replace(
                'status: "ready"', 'status: "delivered"'
            )
            unit_path.write_text(text, encoding="utf-8")
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "marca CC-US-003")
            out = sk_done.check_unit(
                "CC-US-003",
                repo,
                config=sk_config.load_config(repo),
                ref="HEAD",
                base=base,
            )
            self.assertTrue(out["ok"])

    def test_frontmatter_sem_secoes_para_o_tipo_falha_fechado(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, _helper, _bin = make_git_repo(
                tmp,
                "backlog_dir",
                queue_config(
                    "backlog_dir",
                    BACKLOG_OPTIONS,
                    on_done="frontmatter_before_pr",
                ),
                None,
            )
            task = repo / "docs/product/backlog/tasks/TASK-001-tecnica.md"
            task.write_text(
                task.read_text(encoding="utf-8").replace("state: ready", "state: done"),
                encoding="utf-8",
            )
            git(repo, "add", ".")
            git(repo, "commit", "-qm", "marca sem configurar seções")
            with self.assertRaises(sk_done.DoneError) as caught:
                sk_done.check_unit(
                    "TASK-001",
                    repo,
                    config=sk_config.load_config(repo),
                    ref="HEAD",
                    base=base,
                )
            self.assertIn(
                "queue.on_done_sections.task",
                "; ".join(caught.exception.missing),
            )

    def test_check_falha_quando_unidade_ja_constava_entregue_na_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, _helper, _bin = make_git_repo(
                tmp,
                "stories_md",
                queue_config("stories_md", STORIES_OPTIONS, on_done="markdown_before_pr"),
                None,
            )
            # Entrega na base, depois toca o arquivo de novo no HEAD.
            stories = repo / "STORIES.md"
            text = stories.read_text(encoding="utf-8")
            start = text.index("## US-001")
            end = text.index("## US-002")
            block = text[start:end].replace("- [ ]", "- [x]")
            stories.write_text(text[:start] + block + text[end:], encoding="utf-8")
            git(repo, "add", "STORIES.md")
            git(repo, "commit", "-qm", "entrega na base")
            delivered_base = git(repo, "rev-parse", "HEAD")
            stories.write_text(
                stories.read_text(encoding="utf-8") + "\n<!-- toque -->\n",
                encoding="utf-8",
            )
            git(repo, "add", "STORIES.md")
            git(repo, "commit", "-qm", "toque posterior")
            with self.assertRaises(sk_done.DoneError) as caught:
                sk_done.check_unit(
                    "US-001",
                    repo,
                    config=sk_config.load_config(repo),
                    ref="HEAD",
                    base=delivered_base,
                )
            self.assertTrue(
                any("já constava como entregue" in item for item in caught.exception.missing)
            )

    def test_check_cli_devolve_json_e_codigo(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, base, _helper, _bin = make_git_repo(
                tmp,
                "stories_md",
                queue_config("stories_md", STORIES_OPTIONS, on_done="markdown_before_pr"),
                None,
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS / "sk_done.py"),
                    "check",
                    "--unit",
                    "US-001",
                    "--worktree",
                    str(repo),
                    "--base",
                    base,
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["missing"])


class SyncDocsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        gh = self.bin_dir / "gh"
        gh.write_text(fake_gh_text(), encoding="utf-8")
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
        self.helper = self.root / "mark_unit.py"
        self.helper.write_text(ACTIVITY, encoding="utf-8")
        self.env_patcher = mock.patch.dict(
            os.environ,
            {
                "PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}",
                "FAKE_GH_DB": str(self.root / "gh.json"),
                "FAKE_GH_ORIGIN": str(self.root / "origin.git"),
                **git_env(),
            },
        )
        self.env_patcher.start()
        self.addCleanup(self.env_patcher.stop)

    def test_sync_docs_light_ok_nas_tres_familias(self):
        cases = (
            ("stories_md", "US-001", STORIES_OPTIONS, ["STORIES.md"], "- [x] critério a"),
            (
                "backlog_dir",
                "TASK-001",
                BACKLOG_OPTIONS,
                ["docs/product/backlog/"],
                "state: done",
            ),
            (
                "cc_plan",
                "CC-US-003",
                CC_OPTIONS,
                ["docs/execution/"],
                'status: "delivered"',
            ),
        )
        for parser_name, unit_id, options, allowed, marker in cases:
            with self.subTest(parser=parser_name):
                root = Path(tempfile.mkdtemp(dir=self.root))
                origin = root / "origin.git"
                repo = copy_fixture(parser_name, root / "repo")
                helper = self.helper
                command = (
                    f"python3 {helper} --file {{path}} --unit {{unit}} "
                    f"--status {{status}}"
                )
                config = (
                    '[project]\nid = "demo"\nname = "Demo"\n\n'
                    "[queue]\n"
                    f'parser = "{parser_name}"\n'
                    'ref = "origin/main"\n'
                    'on_done = "post_merge_docs_branch"\n\n'
                    "[queue.options]\n"
                    + options
                    + "\n[queue.on_done_edit]\n"
                    f'command = "{command}"\n\n'
                    "[branches]\n"
                    'docs = "docs/{slug}"\n\n'
                    "[commit]\n"
                    'lang = "pt-BR"\n'
                    'trailer_template = "Co-Authored-By: {model} <noreply@example.test>"\n\n'
                    "[delivery]\n"
                    'merge = "gh"\n\n'
                    "[delivery.post_merge]\n"
                    "allowed_paths = ["
                    + ", ".join(f'"{path}"' for path in allowed)
                    + "]\n"
                    'gate = "light_ok"\n'
                )
                (repo / ".skipper.toml").write_text(config, encoding="utf-8")
                git(repo, "init", "-q", "-b", "main")
                git(repo, "config", "user.name", "t")
                git(repo, "config", "user.email", "t@example.test")
                git(repo, "add", ".")
                git(repo, "commit", "-qm", "base")
                subprocess.run(
                    ["git", "init", "-q", "--bare", "-b", "main", str(origin)],
                    check=True,
                )
                git(repo, "remote", "add", "origin", str(origin))
                git(repo, "push", "-q", "origin", "main")
                git(repo, "fetch", "-q", "origin", "main")
                import sk_queue

                envelope = sk_queue.resolve_queue(
                    repo, {"kind": "single", "unit": unit_id}, ref="origin/main"
                )
                queue = sk_state.queue_from_resolved(envelope)
                run_dir = root / "run"
                run_dir.mkdir()
                queue[0]["status"] = "in_progress"
                queue[0]["pr"] = {
                    "number": 7,
                    "state": "MERGED",
                    "merged_at": "2026-01-02T03:04:05Z",
                }
                base_sha = git(repo, "rev-parse", "origin/main")
                state = {
                    "schema": 1,
                    "run_id": "run-docs",
                    "status": "running",
                    "queue": queue,
                    "repo": {
                        "canonical_dir": str(repo),
                        "worktrees_base": str(root / "wts" / "run"),
                    },
                    "orchestrator": {"harness": "codex", "model": "modelo-ficticio"},
                }
                sk_state.save_state(run_dir, state)
                with mock.patch.dict(
                    os.environ,
                    {
                        "FAKE_GH_DB": str(root / "gh.json"),
                        "FAKE_GH_ORIGIN": str(origin),
                    },
                ):
                    result = sk_done.sync_docs(
                        run_dir,
                        unit_id,
                        config=sk_config.load_config(repo),
                        lock_delivery=True,
                    )
                self.assertEqual(result["status"], "synced")
                self.assertTrue(result["documentation_synced"])
                self.assertFalse(result["needs_review"])
                saved = sk_state.load_state(run_dir)
                unit = saved["queue"][0]
                self.assertEqual(unit["status"], "merged")
                self.assertTrue(unit["documentation_synced"])
                evidence = unit["delivery_evidence"]
                self.assertEqual(evidence["main_sha"], base_sha)
                self.assertEqual(evidence["pr"], 7)
                self.assertEqual(evidence["merged_at"], "2026-01-02T03:04:05Z")
                # A branch documental foi mesclada na main do origin.
                self.assertIn(
                    marker, git(repo, "show", "origin/main:" + unit["path"])
                )
                self.assertFalse(
                    (root / "wts" / "run" / f"{unit_id}-docs").exists()
                )
                self.assertEqual(
                    git(repo, "ls-remote", "--heads", "origin", result["branch"]),
                    "",
                )

    def test_sync_docs_review_required_para_em_needs_review_sem_entregar(self):
        repo = copy_fixture("cc_plan", self.root / "repo")
        command = (
            f"python3 {self.helper} --file {{path}} --unit {{unit}} --status {{status}}"
        )
        config = (
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            "[queue]\n"
            'parser = "cc_plan"\n'
            'ref = "origin/main"\n'
            'on_done = "post_merge_docs_branch"\n\n'
            "[queue.options]\n"
            + CC_OPTIONS
            + "\n[queue.on_done_edit]\n"
            f'command = "{command}"\n\n'
            "[branches]\n"
            'docs = "docs/{slug}"\n\n'
            "[delivery]\n"
            'merge = "gh"\n\n'
            "[delivery.post_merge]\n"
            'allowed_paths = ["docs/execution/"]\n'
            'gate = "review_required"\n'
        )
        (repo / ".skipper.toml").write_text(config, encoding="utf-8")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.name", "t")
        git(repo, "config", "user.email", "t@example.test")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base")
        origin = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True
        )
        git(repo, "remote", "add", "origin", str(origin))
        git(repo, "push", "-q", "origin", "main")
        git(repo, "fetch", "-q", "origin", "main")
        import sk_queue

        envelope = sk_queue.resolve_queue(
            repo, {"kind": "single", "unit": "CC-US-003"}, ref="origin/main"
        )
        queue = sk_state.queue_from_resolved(envelope)
        run_dir = self.root / "run"
        run_dir.mkdir()
        queue[0]["status"] = "in_progress"
        queue[0]["pr"] = {
            "number": 8,
            "state": "MERGED",
            "merged_at": "2026-01-02T00:00:00Z",
        }
        sk_state.save_state(
            run_dir,
            {
                "schema": 1,
                "run_id": "run-review",
                "status": "running",
                "queue": queue,
                "repo": {
                    "canonical_dir": str(repo),
                    "worktrees_base": str(self.root / "wts" / "run"),
                },
                "orchestrator": {"harness": "codex", "model": "modelo-ficticio"},
            },
        )
        with mock.patch.dict(
            os.environ,
            {
                "FAKE_GH_DB": str(self.root / "gh.json"),
                "FAKE_GH_ORIGIN": str(origin),
            },
        ):
            result = sk_done.sync_docs(
                run_dir, "CC-US-003", config=sk_config.load_config(repo)
            )
        self.assertEqual(result["status"], "needs_review")
        self.assertTrue(result["needs_review"])
        self.assertFalse(result["documentation_synced"])
        saved = sk_state.load_state(run_dir)
        unit = saved["queue"][0]
        self.assertEqual(unit["status"], "implemented")
        self.assertFalse(unit["documentation_synced"])
        self.assertEqual(unit["documentation_sync"]["status"], "needs_review")
        self.assertTrue((Path(result["worktree"]) / unit["path"]).is_file())
        # Não criou PR nem mesclou nada no origin.
        self.assertFalse((self.root / "gh.json").exists())
        self.assertNotIn(
            "delivered", git(repo, "show", "origin/main:" + unit["path"])
        )

    def test_sync_docs_sync_gate_recusa_caminho_fora_de_allowed_paths(self):
        repo = copy_fixture("cc_plan", self.root / "repo")
        command = (
            f"python3 {self.helper} --file {{path}} --unit {{unit}} "
            f"--status {{status}} --fora fora.txt"
        )
        config = (
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            "[queue]\n"
            'parser = "cc_plan"\n'
            'ref = "origin/main"\n'
            'on_done = "post_merge_docs_branch"\n\n'
            "[queue.options]\n"
            + CC_OPTIONS
            + "\n[queue.on_done_edit]\n"
            f'command = "{command}"\n\n'
            "[branches]\n"
            'docs = "docs/{slug}"\n\n'
            "[delivery]\n"
            'merge = "gh"\n\n'
            "[delivery.post_merge]\n"
            'allowed_paths = ["docs/execution/"]\n'
            'gate = "light_ok"\n'
        )
        (repo / ".skipper.toml").write_text(config, encoding="utf-8")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.name", "t")
        git(repo, "config", "user.email", "t@example.test")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base")
        origin = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True
        )
        git(repo, "remote", "add", "origin", str(origin))
        git(repo, "push", "-q", "origin", "main")
        git(repo, "fetch", "-q", "origin", "main")
        import sk_queue

        envelope = sk_queue.resolve_queue(
            repo, {"kind": "single", "unit": "CC-US-003"}, ref="origin/main"
        )
        queue = sk_state.queue_from_resolved(envelope)
        run_dir = self.root / "run"
        run_dir.mkdir()
        queue[0]["status"] = "in_progress"
        queue[0]["pr"] = {
            "number": 9,
            "state": "MERGED",
            "merged_at": "2026-01-02T00:00:00Z",
        }
        sk_state.save_state(
            run_dir,
            {
                "schema": 1,
                "run_id": "run-gate",
                "status": "running",
                "queue": queue,
                "repo": {
                    "canonical_dir": str(repo),
                    "worktrees_base": str(self.root / "wts" / "run"),
                },
                "orchestrator": {"harness": "codex", "model": "modelo-ficticio"},
            },
        )
        with mock.patch.dict(
            os.environ,
            {
                "FAKE_GH_DB": str(self.root / "gh.json"),
                "FAKE_GH_ORIGIN": str(origin),
            },
        ):
            with self.assertRaises(sk_done.DoneError) as caught:
                sk_done.sync_docs(
                    run_dir, "CC-US-003", config=sk_config.load_config(repo)
                )
        self.assertEqual(caught.exception.check, "sync_gate")
        self.assertIn("fora.txt", caught.exception.missing)
        saved = sk_state.load_state(run_dir)
        unit = saved["queue"][0]
        self.assertEqual(unit["status"], "implemented")
        self.assertFalse(unit["documentation_synced"])
        self.assertEqual(unit["documentation_sync"]["status"], "failed")
        self.assertFalse((self.root / "gh.json").exists())
        self.assertNotIn(
            "delivered", git(repo, "show", "origin/main:" + unit["path"])
        )

    def test_sync_docs_cc_plan_usa_mark_delivered_do_parser_sem_edit_command(self):
        repo = copy_fixture("cc_plan", self.root / "repo")
        config = (
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            "[queue]\n"
            'parser = "cc_plan"\n'
            'ref = "origin/main"\n'
            'on_done = "post_merge_docs_branch"\n\n'
            "[queue.options]\n"
            + CC_OPTIONS
            + "\n[branches]\n"
            'docs = "docs/{slug}"\n\n'
            "[delivery.post_merge]\n"
            'allowed_paths = ["docs/execution/"]\n'
            'gate = "review_required"\n'
        )
        (repo / ".skipper.toml").write_text(config, encoding="utf-8")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.name", "t")
        git(repo, "config", "user.email", "t@example.test")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base")
        origin = self.root / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True
        )
        git(repo, "remote", "add", "origin", str(origin))
        git(repo, "push", "-q", "origin", "main")
        git(repo, "fetch", "-q", "origin", "main")
        import sk_queue

        envelope = sk_queue.resolve_queue(
            repo, {"kind": "single", "unit": "CC-US-003"}, ref="origin/main"
        )
        queue = sk_state.queue_from_resolved(envelope)
        run_dir = self.root / "run"
        run_dir.mkdir()
        queue[0]["status"] = "in_progress"
        queue[0]["pr"] = {
            "number": 10,
            "state": "MERGED",
            "merged_at": "2026-01-02T00:00:00Z",
        }
        sk_state.save_state(
            run_dir,
            {
                "schema": 1,
                "run_id": "run-builtin",
                "status": "running",
                "queue": queue,
                "repo": {
                    "canonical_dir": str(repo),
                    "worktrees_base": str(self.root / "wts" / "run"),
                },
                "orchestrator": {"harness": "codex", "model": "modelo-ficticio"},
            },
        )
        result = sk_done.sync_docs(
            run_dir, "CC-US-003", config=sk_config.load_config(repo)
        )
        self.assertEqual(result["status"], "needs_review")
        edited = Path(result["worktree"]) / queue[0]["path"]
        self.assertIn('status: "delivered"', edited.read_text(encoding="utf-8"))
        self.assertEqual(sk_state.load_state(run_dir)["queue"][0]["status"], "implemented")
        self.assertFalse(
            sk_state.load_state(run_dir)["queue"][0]["documentation_synced"]
        )

    def _setup_cc_run(
        self,
        sub,
        *,
        gate="light_ok",
        merge_mode="gh",
        main_branch="main",
        allowed=("docs/execution/",),
        with_edit=True,
        unit_id="CC-US-003",
        pr_number=7,
    ):
        root = self.root / sub
        root.mkdir(parents=True, exist_ok=True)
        repo = copy_fixture("cc_plan", root / "repo")
        command = (
            f"python3 {self.helper} --file {{path}} --unit {{unit}} "
            f"--status {{status}}"
        )
        edit_block = (
            f"\n[queue.on_done_edit]\ncommand = \"{command}\"\n"
            if with_edit
            else "\n"
        )
        config = (
            '[project]\nid = "demo"\nname = "Demo"\n'
            f'main_branch = "{main_branch}"\n\n'
            "[queue]\n"
            'parser = "cc_plan"\n'
            f'ref = "origin/{main_branch}"\n'
            'on_done = "post_merge_docs_branch"\n\n'
            "[queue.options]\n"
            + CC_OPTIONS
            + edit_block
            + "\n[branches]\ndocs = \"docs/{slug}\"\n\n"
            "[delivery]\n"
            f'merge = "{merge_mode}"\nmerge_label = "verde"\n\n'
            "[delivery.post_merge]\n"
            "allowed_paths = ["
            + ", ".join(f'"{path}"' for path in allowed)
            + "]\n"
            f'gate = "{gate}"\n'
        )
        (repo / ".skipper.toml").write_text(config, encoding="utf-8")
        git(repo, "init", "-q", "-b", main_branch)
        git(repo, "config", "user.name", "t")
        git(repo, "config", "user.email", "t@example.test")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base")
        origin = root / "origin.git"
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", main_branch, str(origin)],
            check=True,
        )
        git(repo, "remote", "add", "origin", str(origin))
        git(repo, "push", "-q", "origin", main_branch)
        git(repo, "fetch", "-q", "origin", main_branch)
        import sk_queue

        envelope = sk_queue.resolve_queue(
            repo, {"kind": "single", "unit": unit_id}
        )
        queue = sk_state.queue_from_resolved(envelope)
        queue[0]["status"] = "in_progress"
        queue[0]["pr"] = {
            "number": pr_number,
            "state": "MERGED",
            "merged_at": "2026-01-02T03:04:05Z",
        }
        run_dir = root / "run"
        run_dir.mkdir()
        sk_state.save_state(
            run_dir,
            {
                "schema": 1,
                "run_id": "run-docs",
                "status": "running",
                "queue": queue,
                "repo": {
                    "canonical_dir": str(repo),
                    "worktrees_base": str(root / "wts" / "run"),
                },
                "orchestrator": {"harness": "codex", "model": "modelo-ficticio"},
            },
        )
        base_sha = git(repo, "rev-parse", f"origin/{main_branch}")
        env_ctx = mock.patch.dict(
            os.environ,
            {
                "FAKE_GH_DB": str(root / "gh.json"),
                "FAKE_GH_ORIGIN": str(origin),
            },
        )
        return root, repo, origin, run_dir, env_ctx, base_sha

    def test_sync_docs_label_pending_reconcilia_merge_externo(self):
        root, repo, origin, run_dir, env_ctx, base_sha = self._setup_cc_run(
            "label-reconcile", merge_mode="label", gate="light_ok"
        )
        with env_ctx:
            first = sk_done.sync_docs(
                run_dir, "CC-US-003", config=sk_config.load_config(repo)
            )
            self.assertEqual(first["status"], "pending", first)
            self.assertFalse(first["needs_review"])
            self.assertFalse(first["documentation_synced"])
            unit = sk_state.load_state(run_dir)["queue"][0]
            self.assertEqual(unit["status"], "implemented")
            self.assertFalse(unit["documentation_synced"])
            self.assertEqual(unit["delivery_evidence"]["main_sha"], base_sha)
            db = json.loads((root / "gh.json").read_text(encoding="utf-8"))
            self.assertEqual((db[0]["state"], db[0]["labels"]), ("OPEN", ["verde"]))
            branch = first["branch"]
            self.assertTrue(Path(first["worktree"]).is_dir())
            env = {
                **os.environ,
                "FAKE_GH_DB": str(root / "gh.json"),
                "FAKE_GH_ORIGIN": str(origin),
            }
            merge = subprocess.run(
                [
                    str(self.bin_dir / "gh"),
                    "pr",
                    "merge",
                    str(db[0]["number"]),
                    "--merge",
                ],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(merge.returncode, 0, merge.stderr)
            second = sk_done.sync_docs(
                run_dir, "CC-US-003", config=sk_config.load_config(repo)
            )
        self.assertEqual(second["status"], "synced", second)
        self.assertTrue(second.get("reconciled"))
        self.assertTrue(second["documentation_synced"])
        self.assertFalse(second["needs_review"])
        state = sk_state.load_state(run_dir)
        unit = state["queue"][0]
        self.assertEqual(unit["status"], "merged")
        self.assertTrue(unit["documentation_synced"])
        self.assertFalse(Path(first["worktree"]).exists())
        self.assertEqual(git(repo, "ls-remote", "--heads", "origin", branch), "")
        self.assertIn(
            'status: "delivered"',
            git(repo, "show", f"origin/main:{unit['path']}"),
        )

    def test_sync_docs_reconcilia_crash_entre_merge_e_finish(self):
        root, repo, origin, run_dir, env_ctx, _base_sha = self._setup_cc_run(
            "crash-reconcile", gate="light_ok"
        )
        original = sk_done._mutate_state
        calls = {"n": 0}

        def flaky(rd, fn):
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("crash simulado antes de finalizar o estado")
            return original(rd, fn)

        with env_ctx, mock.patch.object(
            sk_done, "_mutate_state", side_effect=flaky
        ):
            with self.assertRaises(RuntimeError):
                sk_done.sync_docs(
                    run_dir, "CC-US-003", config=sk_config.load_config(repo)
                )
        state = sk_state.load_state(run_dir)
        unit = state["queue"][0]
        self.assertEqual(unit["status"], "implemented")
        self.assertFalse(unit["documentation_synced"])
        self.assertTrue(unit["delivery_evidence"])
        git(repo, "fetch", "-q", "origin", "main")
        self.assertIn(
            'status: "delivered"',
            git(repo, "show", f"origin/main:{unit['path']}"),
        )
        with env_ctx:
            result = sk_done.sync_docs(
                run_dir, "CC-US-003", config=sk_config.load_config(repo)
            )
        self.assertEqual(result["status"], "synced", result)
        self.assertTrue(result.get("reconciled"))
        state = sk_state.load_state(run_dir)
        unit = state["queue"][0]
        self.assertEqual(unit["status"], "merged")
        self.assertTrue(unit["documentation_synced"])

    def test_sync_gate_usa_merge_base_com_main_avancando(self):
        root, repo, origin, run_dir, env_ctx, _base_sha = self._setup_cc_run(
            "merge-base", gate="review_required", allowed=("docs/execution/",)
        )
        with env_ctx:
            first = sk_done.sync_docs(
                run_dir, "CC-US-003", config=sk_config.load_config(repo)
            )
        self.assertEqual(first["status"], "needs_review")
        other = root / "advance"
        subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True)
        git(other, "config", "user.name", "t")
        git(other, "config", "user.email", "t@example.test")
        (other / "fora.txt").write_text("mudança alheia\n", encoding="utf-8")
        git(other, "add", ".")
        git(other, "commit", "-qm", "main avança")
        git(other, "push", "-q", "origin", "HEAD:main")
        config_path = repo / ".skipper.toml"
        config_path.write_text(
            config_path.read_text(encoding="utf-8").replace(
                'gate = "review_required"', 'gate = "light_ok"'
            ),
            encoding="utf-8",
        )
        with env_ctx:
            second = sk_done.sync_docs(
                run_dir, "CC-US-003", config=sk_config.load_config(repo)
            )
        self.assertEqual(second["status"], "synced", second)
        self.assertNotIn("fora.txt", second["changed"])
        self.assertEqual(second["changed"], ["docs/execution/units/CC-US-003.md"])
        state = sk_state.load_state(run_dir)
        unit = state["queue"][0]
        self.assertEqual((unit["status"], unit["documentation_synced"]), ("merged", True))
        self.assertEqual(git(repo, "show", "origin/main:fora.txt").strip(), "mudança alheia")
        self.assertIn(
            'status: "delivered"',
            git(repo, "show", f"origin/main:{unit['path']}"),
        )

    def test_sync_docs_deriva_base_do_queue_ref_e_limpa_branch_remota(self):
        root, repo, origin, run_dir, env_ctx, _base_sha = self._setup_cc_run(
            "trunk", gate="light_ok", main_branch="trunk"
        )
        with env_ctx:
            result = sk_done.sync_docs(
                run_dir, "CC-US-003", config=sk_config.load_config(repo)
            )
        self.assertEqual(result["status"], "synced", result)
        db = json.loads((root / "gh.json").read_text(encoding="utf-8"))
        self.assertEqual(db[0]["baseRefName"], "trunk")
        self.assertEqual(git(repo, "ls-remote", "--heads", "origin", result["branch"]), "")
        state = sk_state.load_state(run_dir)
        unit = state["queue"][0]
        self.assertIn(
            'status: "delivered"',
            git(repo, "show", f"origin/trunk:{unit['path']}"),
        )

    def test_sync_docs_exige_merge_confirmado(self):
        repo = copy_fixture("cc_plan", self.root / "repo")
        config = (
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            "[queue]\n"
            'parser = "cc_plan"\n'
            'ref = "origin/main"\n'
            'on_done = "post_merge_docs_branch"\n\n'
            "[queue.options]\n" + CC_OPTIONS + "\n"
        )
        (repo / ".skipper.toml").write_text(config, encoding="utf-8")
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "user.name", "t")
        git(repo, "config", "user.email", "t@example.test")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "base")
        run_dir = self.root / "run"
        run_dir.mkdir()
        sk_state.save_state(
            run_dir,
            {
                "schema": 1,
                "run_id": "run-no-merge",
                "status": "running",
                "queue": [
                    {
                        "id": "CC-US-003",
                        "title": "Unidade",
                        "status": "in_progress",
                        "path": "docs/execution/units/CC-US-003.md",
                        "pr": {"number": 1, "state": "OPEN"},
                    }
                ],
                "repo": {"canonical_dir": str(repo)},
            },
        )
        with self.assertRaises(sk_done.DoneError) as caught:
            sk_done.sync_docs(
                run_dir, "CC-US-003", config=sk_config.load_config(repo)
            )
        self.assertEqual(caught.exception.check, "merge_not_confirmed")


class CommitMessageTests(unittest.TestCase):
    CONFIG = {"commit": {"trailer_template": "Co-Authored-By: {model} <{email}>"}}

    def test_email_do_trailer_segue_o_harness_do_orquestrador(self):
        state = {"orchestrator": {"harness": "codex", "model": "M"}}
        args = sk_done._commit_message(self.CONFIG, state, "US-001")
        self.assertEqual(args[-1], "Co-Authored-By: M <noreply@openai.com>")

    def test_harness_desconhecido_falha_fechado(self):
        with self.assertRaises(sk_done.DoneError):
            sk_done._commit_message(self.CONFIG, {}, "US-001")


class ProfileHookTests(Base):
    def setUp(self):
        super().setUp()

    def configure(self, parser="stories_md", on_done="markdown_before_pr", extra=""):
        fixture = (
            Path(__file__).resolve().parent / "fixtures" / "ios-android.skipper.toml"
        ).read_text(encoding="utf-8")
        options = (
            STORIES_OPTIONS
            if parser == "stories_md"
            else (
                BACKLOG_OPTIONS
                if parser == "backlog_dir"
                else CC_OPTIONS
            )
        )
        text = fixture.replace(
            "[verify]",
            "[queue]\n"
            f'parser = "{parser}"\n'
            'ref = "origin/main"\n'
            f'on_done = "{on_done}"\n\n'
            "[queue.options]\n"
            + options
            + "\n"
            + extra
            + "\n[verify]",
        )
        self.write_config(text)
        sh(self.can, "git", "add", ".skipper.toml")
        sh(self.can, "git", "commit", "-q", "-m", "config on_done")
        sh(self.can, "git", "push", "-q", "origin", "HEAD:main")
        sh(self.can, "git", "fetch", "-q", "origin", "main")

    def add_stories(self):
        (self.can / "STORIES.md").write_text(
            "# Demo\n\n## US-001 — Título Legal\n\n**Fase 1.1**\n"
            "**Plataformas:** ios\n\n- [ ] critério\n\n"
            "## US-002 — Outra\n\n**Fase 1.1**\n**Plataformas:** ios\n\n- [ ] c\n",
            encoding="utf-8",
        )
        (self.can / "BUG_REPORTS.md").write_text("# Bugs\n", encoding="utf-8")
        sh(self.can, "git", "add", "-A")
        sh(self.can, "git", "commit", "-q", "-m", "fila de teste")
        sh(self.can, "git", "push", "-q", "origin", "HEAD:main")
        sh(self.can, "git", "fetch", "-q", "origin", "main")

    def test_pr_extra_checks_chama_check_em_markdown_before_pr(self):
        self.configure()
        self.add_stories()
        wt = self.opened("US-001")
        self.commit(wt, "app.txt")
        self.ok("publish", "US-001")
        body = self.root / "body.md"
        body.write_text("corpo")
        out = self.fails(
            "pr", "on_done", "US-001", "--title", "t", "--body-file", str(body)
        )
        self.assertTrue(out["missing"])
        # Marca a unidade na branch e publica de novo.
        path = Path(wt) / "STORIES.md"
        text = path.read_text(encoding="utf-8")
        start = text.index("## US-001")
        end = text.index("## US-002")
        block = text[start:end].replace("- [ ]", "- [x]")
        path.write_text(text[:start] + block + text[end:], encoding="utf-8")
        sh(wt, "git", "add", "STORIES.md")
        sh(
            wt,
            "git",
            "commit",
            "-q",
            "-m",
            "marca US-001\n\nCo-Authored-By: Claude <noreply@anthropic.com>",
        )
        self.ok("publish", "US-001")
        out = self.ok("pr", "US-001", "--title", "t", "--body-file", str(body))
        self.assertIn("on_done", out["done"])
        self.assertEqual(out["on_done"]["unit"], "US-001")

    def test_merge_post_merge_chama_sync_docs_light_ok_e_marca_delivered(self):
        helper = self.root / "mark_unit.py"
        helper.write_text(ACTIVITY, encoding="utf-8")
        command = (
            f"python3 {helper} --file {{path}} --unit {{unit}} "
            f"--status {{status}}"
        )
        extra = (
            "[queue.on_done_edit]\n"
            f'command = "{command}"\n\n'
            "[branches]\n"
            'docs = "docs/{slug}"\n\n'
            "[commit]\n"
            'lang = "pt-BR"\n'
            'trailer_template = "Co-Authored-By: {model} <noreply@example.test>"\n\n'
            "[delivery.post_merge]\n"
            'allowed_paths = ["STORIES.md"]\n'
            'gate = "light_ok"\n'
        )
        self.configure(on_done="post_merge_docs_branch", extra=extra)
        self.add_stories()
        wt = self.opened("US-001")
        self.commit(wt, "app.txt")
        self.ok("publish", "US-001")
        body = self.root / "body.md"
        body.write_text("corpo")
        # O PR normal não exige on_done antes do merge na estratégia pós-merge.
        self.ok("pr", "US-001", "--title", "t", "--body-file", str(body))
        out = self.ok("merge", "US-001")
        self.assertTrue(out["documentation_synced"])
        self.assertFalse(out.get("needs_review", False))
        unit = self.state("US-001")
        self.assertEqual(unit["status"], "merged")
        self.assertTrue(unit["documentation_synced"])
        self.assertIn(
            "- [x]",
            sh(self.can, "git", "show", "origin/main:STORIES.md"),
        )

    def test_merge_post_merge_review_required_mantem_implemented(self):
        helper = self.root / "mark_unit.py"
        helper.write_text(ACTIVITY, encoding="utf-8")
        command = (
            f"python3 {helper} --file {{path}} --unit {{unit}} "
            f"--status {{status}}"
        )
        extra = (
            "[queue.on_done_edit]\n"
            f'command = "{command}"\n\n'
            "[branches]\n"
            'docs = "docs/{slug}"\n\n'
            "[delivery.post_merge]\n"
            'allowed_paths = ["STORIES.md"]\n'
            'gate = "review_required"\n'
        )
        self.configure(on_done="post_merge_docs_branch", extra=extra)
        self.add_stories()
        wt = self.opened("US-001")
        self.commit(wt, "app.txt")
        self.ok("publish", "US-001")
        body = self.root / "body.md"
        body.write_text("corpo")
        self.ok("pr", "US-001", "--title", "t", "--body-file", str(body))
        out = self.ok("merge", "US-001")
        self.assertTrue(out.get("needs_review"))
        self.assertFalse(out["documentation_synced"])
        unit = self.state("US-001")
        self.assertEqual(unit["status"], "implemented")
        self.assertFalse(unit["documentation_synced"])
        self.assertEqual(unit["documentation_sync"]["status"], "needs_review")


if __name__ == "__main__":
    unittest.main()
