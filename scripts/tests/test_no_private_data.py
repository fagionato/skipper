#!/usr/bin/env python3
"""Guarda de dados privados: nenhum arquivo versionado pode conter caminho pessoal ou segredo."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import re
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
# Sintéticos permitidos em exemplos de caminho de usuário: /Users/dev/...
SLASH_USERS = "/" + "Users/"
SYNTHETIC_HOME = SLASH_USERS + "dev/"
FORBIDDEN = (
    SLASH_USERS,
    "ander" + "son",
    "fagionato" + ".com",
    "@" + "fagionato",
)
TELEGRAM_TOKEN = re.compile(r"\d{8,10}:[A-Za-z0-9_-]{35}")
FIXTURE_FORBIDDEN = ("ac" + "hei", "conciliacart", "diarioapp", "templateapp")
PRIVATE_DECISION = re.compile(r"\bD-\d{2,}\b|§0 #\d+")


def tracked_files():
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO,
        capture_output=True,
        check=True,
    )
    return [name for name in result.stdout.decode("utf-8").split("\0") if name]


class NoPrivateDataTests(unittest.TestCase):
    def test_tracked_files_have_no_private_paths_names_or_tokens(self):
        files = tracked_files()
        self.assertTrue(files)
        problems = []
        for relative in files:
            path = REPO / relative
            text = path.read_bytes().decode("utf-8", "replace")
            lowered = text.lower()
            for needle in FORBIDDEN:
                if needle == SLASH_USERS:
                    for match in re.finditer(re.escape(needle), text):
                        if text.startswith(SYNTHETIC_HOME, match.start()):
                            continue
                        problems.append(f"{relative}: caminho de usuário")
                        break
                elif needle.lower() in lowered:
                    problems.append(f"{relative}: {needle}")
            if TELEGRAM_TOKEN.search(text):
                problems.append(f"{relative}: padrão de token do Telegram")
            if relative.startswith("scripts/tests/fixtures/"):
                for needle in FIXTURE_FORBIDDEN:
                    if needle in lowered:
                        problems.append(f"{relative}: menção proibida em fixture ({needle})")
        self.assertEqual(problems, [], "dados privados em arquivos versionados: " + "; ".join(problems))

    def test_skill_docs_have_no_private_data_or_app_specific_terms(self):
        skill_dir = REPO / "skill"
        self.assertTrue((skill_dir / "SKILL.md").is_file(), "skill/SKILL.md ausente")
        files = sorted(path for path in skill_dir.rglob("*") if path.is_file())
        self.assertTrue(files)
        problems = []
        for path in files:
            relative = str(path.relative_to(REPO))
            text = path.read_bytes().decode("utf-8", "replace")
            lowered = text.lower()
            for needle in FORBIDDEN:
                if needle == SLASH_USERS:
                    for match in re.finditer(re.escape(needle), text):
                        if text.startswith(SYNTHETIC_HOME, match.start()):
                            continue
                        problems.append(f"{relative}: caminho de usuário")
                        break
                elif needle.lower() in lowered:
                    problems.append(f"{relative}: {needle}")
            for needle in FIXTURE_FORBIDDEN:
                if needle in lowered:
                    problems.append(f"{relative}: termo de app privado ({needle})")
            if TELEGRAM_TOKEN.search(text):
                problems.append(f"{relative}: padrão de token do Telegram")
            if PRIVATE_DECISION.search(text):
                problems.append(f"{relative}: ID de decisão de projeto privado")
        self.assertEqual(problems, [], "dados privados em skill/: " + "; ".join(problems))

    def test_scripts_have_no_product_name_outside_compatibility_allowlist(self):
        files = [name for name in tracked_files() if name.startswith("scripts/")]
        self.assertTrue(files)
        product = re.compile("ac" + "hei", re.IGNORECASE)
        allowed = (
            re.compile(("AC" + "HEI") + r"_[A-Z0-9_]*"),
            re.compile(("ac" + "hei") + r"-execucao-notify\.json"),
            re.compile("telegram-" + ("ac" + "hei") + r"\.token"),
        )
        problems = []
        for relative in files:
            path = REPO / relative
            if not path.is_file():
                continue
            text = path.read_bytes().decode("utf-8", "replace")
            masked = text
            for pattern in allowed:
                masked = pattern.sub("", masked)
            if product.search(masked):
                problems.append(relative)
        self.assertEqual(problems, [], "nome do produto legado fora da allowlist: " + ", ".join(problems))


if __name__ == "__main__":
    unittest.main()
