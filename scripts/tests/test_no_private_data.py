#!/usr/bin/env python3
"""Guarda de dados privados: nenhum arquivo versionado pode conter caminho pessoal ou segredo."""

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
FIXTURE_FORBIDDEN = ("achei", "conciliacart", "diarioapp", "templateapp")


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


if __name__ == "__main__":
    unittest.main()
