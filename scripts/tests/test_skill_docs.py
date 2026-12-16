#!/usr/bin/env python3
"""Valida o contrato documental da skill: frontmatter, referências e comandos citados."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import re
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"
SKILL_DIR = REPO / "skill"
REFERENCES = SKILL_DIR / "references"
SKILL_MD = SKILL_DIR / "SKILL.md"

# Referências de harness/runner planejadas para a S6d; podem ser citadas no
# SKILL.md desde que marcadas com "(S6d)" na linha da citação.
PENDING_S6D = {
    "harness-e-modelos.md",
    "harness-claude.md",
    "harness-codex.md",
    "harness-opencode.md",
    "harness-dsh.md",
    "runner-opencode.md",
    "runner-codex.md",
    "runner-claude.md",
    "runner-muse.md",
}

REFERENCE_RE = re.compile(r"references/([A-Za-z0-9_.-]+\.md)\b")
SCRIPT_SUBCOMMAND_RE = re.compile(
    r"(?<![A-Za-z0-9_])(sk_[a-z0-9_]+\.py)[\"']?\s+([a-z][a-z0-9-]*)\b"
)
SCRIPT_NAME_RE = re.compile(r"(?<![A-Za-z0-9_])(sk_[a-z0-9_]+\.py)\b")


def unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def parse_frontmatter(text: str):
    if not text.startswith("---\n"):
        raise AssertionError("SKILL.md sem frontmatter '---' inicial")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise AssertionError("frontmatter sem delimitador '---' de fechamento")
    raw = text[4:end]
    top = {}
    metadata = {}
    section = None
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0] in (" ", "\t"):
            if section != "metadata":
                raise AssertionError(f"linha indentada fora de metadata: {line!r}")
            key, sep, value = line.strip().partition(":")
            if not sep:
                raise AssertionError(f"linha de metadata inválida: {line!r}")
            metadata[key.strip()] = unquote(value)
            continue
        key, sep, value = line.partition(":")
        if not sep:
            raise AssertionError(f"linha de frontmatter inválida: {line!r}")
        key = key.strip()
        value = value.strip()
        if key == "metadata" and not value:
            section = "metadata"
            continue
        section = None
        top[key] = unquote(value)
    return top, metadata, text[end + len("\n---\n"):]


def doc_files():
    files = [SKILL_MD]
    files.extend(sorted(REFERENCES.glob("*.md")))
    return [path for path in files if path.is_file()]


class FrontmatterTests(unittest.TestCase):
    def setUp(self):
        self.text = SKILL_MD.read_text(encoding="utf-8")
        self.top, self.metadata, self.body = parse_frontmatter(self.text)

    def test_frontmatter_contract(self):
        self.assertEqual(self.top.get("name"), "skipper")
        self.assertEqual(self.metadata.get("opencode/autoinvoke"), "false")
        description = self.top.get("description", "")
        for token in (
            "fila de unidades",
            "user stories",
            "bugs",
            "itens de backlog",
            ".skipper.toml",
            "Claude Code",
            "Codex",
            "OpenCode",
            "DSH",
            "Muse",
            "SOMENTE",
            "/skipper",
            "$skipper",
            "@skipper",
        ):
            with self.subTest(token=token):
                self.assertIn(token, description)
        self.assertTrue(self.body.lstrip().startswith("# "), "corpo deve começar no título")
        self.assertIn("SKIPPER_DIR", self.body)
        self.assertIn("realpath", self.body)


class ReferenceTests(unittest.TestCase):
    def test_every_reference_cited_in_skill_exists_or_is_tagged_s6d(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        cited = set()
        problems = []
        for number, line in enumerate(text.splitlines(), 1):
            for name in REFERENCE_RE.findall(line):
                cited.add(name)
                if (REFERENCES / name).is_file():
                    continue
                if name in PENDING_S6D and "(S6d)" in line:
                    continue
                problems.append(f"linha {number}: references/{name} não existe ou não está marcada (S6d)")
        self.assertEqual(problems, [])
        self.assertTrue(cited)

    def test_every_existing_reference_is_cited_in_skill(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        cited = set(REFERENCE_RE.findall(text))
        existing = {path.name for path in REFERENCES.glob("*.md")}
        self.assertEqual(sorted(existing - cited), [])
        self.assertIn("handoff-templates.md", cited)
        self.assertIn("contrato-saida.md", cited)

    def test_pending_s6d_list_only_contains_known_harness_runner_files(self):
        for name in PENDING_S6D:
            self.assertRegex(name, r"^(harness|runner)-[a-z0-9-]+\.md$")


class CliCitationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cache = {}

    def script_exists(self, script_name: str):
        return (SCRIPTS / script_name).is_file()

    def subcommand_help(self, script_name: str, token: str):
        key = (script_name, token)
        if key in self.cache:
            return self.cache[key]
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / script_name), token, "--help"],
            cwd=str(SCRIPTS),
            capture_output=True,
            text=True,
            timeout=30,
        )
        ok = proc.returncode == 0 and "usage:" in (proc.stdout or "")
        self.cache[key] = ok
        return ok

    def test_every_sk_script_cited_exists(self):
        problems = []
        for path in doc_files():
            text = path.read_text(encoding="utf-8")
            for name in sorted(set(SCRIPT_NAME_RE.findall(text))):
                if not (SCRIPTS / name).is_file():
                    problems.append(f"{path.relative_to(REPO)}: {name} não existe em scripts/")
        self.assertEqual(problems, [])

    def test_every_script_subcommand_cited_exists_in_argparse_help(self):
        problems = []
        seen = set()
        for path in doc_files():
            text = path.read_text(encoding="utf-8")
            for script_name, token in SCRIPT_SUBCOMMAND_RE.findall(text):
                key = (script_name, token)
                if key in seen:
                    continue
                seen.add(key)
                if not self.script_exists(script_name):
                    problems.append(
                        f"{path.relative_to(REPO)}: {script_name} {token} (script inexistente)"
                    )
                elif not self.subcommand_help(script_name, token):
                    problems.append(
                        f"{path.relative_to(REPO)}: {script_name} {token} "
                        "não é subcomando/uso aceito pelo argparse do script"
                    )
        self.assertEqual(problems, [])


if __name__ == "__main__":
    unittest.main()
