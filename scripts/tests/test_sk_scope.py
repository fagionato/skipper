#!/usr/bin/env python3
"""Classificação determinística docs × code e semântica de globs (fixtures sintéticas)."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_scope

SCRIPTS = Path(__file__).resolve().parents[1]


def sh(cwd, *args):
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.test",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.test",
    )
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class ScopeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.repo = self.root / "repo"
        self.repo.mkdir()
        sh(self.repo, "init", "-q", "-b", "main")
        write(self.repo / "README.md", "inicial\n")
        write(self.repo / "docs" / "guia.md", "inicial\n")
        write(self.repo / "src" / "app.py", "print('inicial')\n")
        sh(self.repo, "add", "-A")
        sh(self.repo, "commit", "-q", "-m", "init")
        self.base = sh(self.repo, "rev-parse", "HEAD")

    def commit_change(self, changes, message="mudanca"):
        for relative, content in changes.items():
            target = self.repo / relative
            if content is None:
                target.unlink()
            else:
                write(target, content)
        sh(self.repo, "add", "-A")
        sh(self.repo, "commit", "-q", "-m", message)
        return sh(self.repo, "rev-parse", "HEAD")

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "sk_scope.py"), *args],
            capture_output=True,
            text=True,
        )


class ClassifyTests(ScopeBase):
    def test_docs_only_in_root_markdown_and_under_docs(self):
        head = self.commit_change(
            {
                "README.md": "novo\n",
                "docs/sub/outro.md": "doc\n",
                "docs/data.json": "{}\n",
            }
        )
        proc = self.run_cli(
            "classify", "--repo", str(self.repo), "--base", self.base, "--head", head
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(payload["class"], "docs")
        self.assertEqual(payload["code_files"], [])
        self.assertEqual(
            set(payload["files"]),
            {"README.md", "docs/sub/outro.md", "docs/data.json"},
        )

    def test_any_code_file_makes_diff_code(self):
        head = self.commit_change(
            {"src/app.py": "print('mudou')\n", "docs/guia.md": "doc\n"}
        )
        payload = sk_scope.classify(self.repo, self.base, head)
        self.assertEqual(payload["class"], "code")
        self.assertEqual(payload["code_files"], ["src/app.py"])
        self.assertEqual(
            set(payload["files"]), {"src/app.py", "docs/guia.md"}
        )

    def test_code_under_docs_is_classified_as_code(self):
        head = self.commit_change(
            {
                "docs/tools/build.py": "print('tool')\n",
                "docs/notas.md": "nota\n",
            }
        )
        payload = sk_scope.classify(self.repo, self.base, head)
        self.assertEqual(payload["class"], "code")
        self.assertEqual(payload["code_files"], ["docs/tools/build.py"])
        self.assertIn("docs/notas.md", payload["files"])

    def test_root_markdown_glob_does_not_cover_nested_markdown_outside_docs(self):
        head = self.commit_change({"src/README.md": "doc fora de docs\n"})
        payload = sk_scope.classify(self.repo, self.base, head)
        self.assertEqual(payload["class"], "code")
        self.assertEqual(payload["code_files"], ["src/README.md"])

    def test_code_basenames_and_mk_extension_under_docs_are_code(self):
        head = self.commit_change(
            {
                "docs/Makefile": "all:\n",
                "docs/sub/Dockerfile": "FROM scratch\n",
                "docs/rules.mk": "all:\n",
            }
        )
        payload = sk_scope.classify(self.repo, self.base, head)
        self.assertEqual(payload["class"], "code")
        self.assertEqual(
            set(payload["code_files"]),
            {"docs/Makefile", "docs/sub/Dockerfile", "docs/rules.mk"},
        )
        config = self.root / "adapter-basenames.toml"
        write(
            config,
            '[project]\nid = "demo"\n\n'
            "[verify]\n"
            'code_basenames = ["Buildfile"]\n'
            'docs_globs = ["docs/**"]\n',
        )
        base2 = sh(self.repo, "rev-parse", "HEAD")
        head = self.commit_change({"docs/Buildfile": "x\n"}, "buildfile")
        payload = sk_scope.classify(
            self.repo, base2, head, config_path=config
        )
        self.assertEqual(payload["class"], "code")
        self.assertEqual(payload["code_files"], ["docs/Buildfile"])

    def test_rename_and_delete_commit_counts_both_sides_and_deletion(self):
        base2 = self.commit_change({"src/extra.py": "print('x')\n"}, "extra")
        sh(self.repo, "mv", "src/app.py", "docs/app.py")
        (self.repo / "src" / "extra.py").unlink()
        sh(self.repo, "add", "-A")
        sh(self.repo, "commit", "-q", "-m", "renomeia e apaga")
        head = sh(self.repo, "rev-parse", "HEAD")
        payload = sk_scope.classify(self.repo, base2, head)
        self.assertEqual(payload["class"], "code")
        self.assertEqual(
            set(payload["code_files"]),
            {"src/app.py", "docs/app.py", "src/extra.py"},
        )

    def test_empty_diff_is_docs_with_warning(self):
        err = io.StringIO()
        payload = sk_scope.classify(self.repo, self.base, self.base, stderr=err)
        self.assertEqual(
            payload, {"class": "docs", "files": [], "code_files": []}
        )
        self.assertIn("aviso", err.getvalue())
        proc = self.run_cli(
            "classify",
            "--repo",
            str(self.repo),
            "--base",
            self.base,
            "--head",
            self.base,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["class"], "docs")
        self.assertIn("aviso", proc.stderr)

    def test_custom_config_docs_globs_and_code_extensions(self):
        config = self.root / "adapter.toml"
        write(
            config,
            '[project]\nid = "demo"\n\n'
            "[verify]\n"
            'docs_globs = ["manual/**"]\n'
            'code_extensions = [".py", ".swift"]\n'
            'code_basenames = ["Buildfile"]\n',
        )
        head = self.commit_change({"manual/x.yaml": "a: 1\n"})
        payload = sk_scope.classify(
            self.repo, self.base, head, config_path=config
        )
        self.assertEqual(payload["class"], "docs")
        head = self.commit_change({"manual/tool.swift": "let x = 1\n"}, "swift")
        payload = sk_scope.classify(
            self.repo, self.base, head, config_path=config
        )
        self.assertEqual(payload["class"], "code")
        self.assertEqual(payload["code_files"], ["manual/tool.swift"])
        base2 = sh(self.repo, "rev-parse", "HEAD")
        head = self.commit_change({"docs/guia.md": "mudou\n"}, "doc fora")
        payload = sk_scope.classify(
            self.repo, base2, head, config_path=config
        )
        # docs/guia.md não casa o docs_globs custom; fora dele conta como code.
        self.assertEqual(payload["class"], "code")
        self.assertEqual(payload["code_files"], ["docs/guia.md"])


class GlobTests(unittest.TestCase):
    def test_double_star_and_root_semantics(self):
        cases = (
            ("docs/a.md", "docs/**", True),
            ("docs/x/y.md", "docs/**", True),
            ("docsx/a.md", "docs/**", False),
            ("README.md", "*.md", True),
            ("docs/README.md", "*.md", False),
            ("README.md", "**/*.md", True),
            ("docs/README.md", "**/*.md", True),
            ("a/b/c.md", "a/**/c.md", True),
            ("a/c.md", "a/**/c.md", True),
            ("a/x/c.txt", "a/**/c.md", False),
            ("src/x.kt", "src/*", True),
            ("src/sub/x.kt", "src/*", False),
            ("src/sub/x.kt", "src/**", True),
            ("src/a1.py", "src/a?.py", True),
            ("src/a12.py", "src/a?.py", False),
        )
        for path, pattern, expected in cases:
            with self.subTest(path=path, pattern=pattern):
                self.assertEqual(sk_scope.glob_match(path, pattern), expected)

    def test_double_star_only_special_as_whole_component_and_literals(self):
        cases = (
            ("foo/bar.py", "foo**", False),
            ("foobar.py", "foo**", True),
            ("docs/a.md", "**.md", False),
            ("a.md", "**.md", True),
            ("a[1].py", "a[1].py", True),
            ("a1.py", "a[1].py", False),
            ("a{1}.py", "a{1}.py", True),
            ("a1.py", "a{1}.py", False),
            ("docs/a\nb.md", "docs/**", True),
            ("docs/a\nb.md", "docs/*.md", True),
            ("docs/a\nb.md", "docs/*/*.md", False),
        )
        for path, pattern, expected in cases:
            with self.subTest(path=path, pattern=pattern):
                self.assertEqual(sk_scope.glob_match(path, pattern), expected)

    def test_nfc_normalization_in_path_and_pattern(self):
        nfc_path = "src/caf\u00e9.py"
        nfd_path = "src/cafe\u0301.py"
        nfc_pattern = "src/caf\u00e9.py"
        nfd_pattern = "src/cafe\u0301.py"
        self.assertEqual(nfd_path, "src/cafe\u0301.py")
        self.assertTrue(sk_scope.glob_match(nfd_path, nfc_pattern))
        self.assertTrue(sk_scope.glob_match(nfc_path, nfd_pattern))
        self.assertTrue(sk_scope.glob_match(nfd_path, "docs/**") is False)
        self.assertTrue(sk_scope.matches_any(nfd_path, ["**/caf\u00e9.py"]))

    def test_invalid_git_ref_is_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS / "sk_scope.py"),
                    "classify",
                    "--repo",
                    str(repo),
                    "--base",
                    "nao-existe",
                    "--head",
                    "HEAD",
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("sk_scope:", proc.stderr)


if __name__ == "__main__":
    unittest.main()
