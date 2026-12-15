#!/usr/bin/env python3
"""Golden local e opt-in contra o template original do adaptador legado.

Só roda quando as duas envs apontam para arquivos fora do repo:
  SKIPPER_GOLDEN_SOURCE=<caminho do handoff-templates.md original>
  SKIPPER_GOLDEN_CONFIG=<caminho do .skipper.toml temporário do adaptador original>

O teste extrai cada bloco do arquivo original em tempo de execução (nenhum texto do projeto
legado fica versionado aqui), aplica a tabela de trocas de nomes e as únicas diferenças
estruturais pedidas na S3a (IDs reais -> <ID>, marcadores explícitos de briefing e nome do
runbook de bug), e compara com o render. Qualquer outra diferença falha com diff unificado.
"""

import difflib
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_config
import sk_handoff

NAME_SWAPS = (
    ("ac-executar-fase", "skipper"),
    ("ac_unit.py", "sk_unit.py"),
    ("ac_metrics.py", "sk_metrics.py"),
    ("ac_opencode_runner.py", "sk_opencode_runner.py"),
)
HAS_ENVS = bool(
    os.environ.get("SKIPPER_GOLDEN_SOURCE") and os.environ.get("SKIPPER_GOLDEN_CONFIG")
)
ROLE_ANCHORS = {
    "implementer": ("## 1. Coder", "text"),
    "reviewer": ("## 2. Reviewer", "text"),
    "fixer": ("## 3. Fixer", "text"),
    "arbiter_triage": ("### 4.1 Triagem contestada", "text"),
    "arbiter_criteria": ("### 4.2 Verificação de critérios", "text"),
    "arbiter_briefing": ("### 4.3 Briefing do pré-voo", "text"),
    "pr_body": ("## 5. Corpo do PR", "markdown"),
    "run_report": ("## 6. Relatório final do run", "markdown"),
}


def fenced_after(source: str, anchor: str, lang: str = "text") -> str:
    start = source.index(anchor)
    match = re.search(r"```" + re.escape(lang) + r"\n(.*?)\n```", source[start:], re.S)
    if not match:
        raise AssertionError(f"bloco não encontrado após {anchor!r}")
    return match.group(1)


def swap_names(text: str) -> str:
    for old, new in NAME_SWAPS:
        text = text.replace(old, new)
    return text


def normalize_legacy_placeholders(text: str, role: str) -> str:
    text = swap_names(text)
    # IDs reais de exemplo saem do núcleo e viram <ID>.
    text = re.sub(r"\b(?:US|BUG|D)-\d+\b", "<ID>", text)
    # O runbook de registro de bug é uma referência do adaptador, não do núcleo.
    text = re.sub(r"RUNBOOK_[A-Z0-9_]+\.md", "<runbook>", text)
    if role in ("implementer", "implementer_bug"):
        text = re.sub(
            r"(Briefing do orquestrador:\n)(?:- .*\n)+",
            r"\1<<BRIEFING: campos 1–8>>\n",
            text,
        )
    if role in ("reviewer", "reviewer_round", "final_review"):
        text = re.sub(
            r"(Onde um defeito mais provavelmente se esconderia nesta unidade "
            r"\(comece por aqui, não pare aqui\):\n)<campo 9 do briefing>",
            r"\1<<CAMPO 9>>",
            text,
        )
    return text


def extract_expected(source: str) -> dict[str, str]:
    blocks = {}
    for role, (anchor, lang) in ROLE_ANCHORS.items():
        blocks[role] = fenced_after(source, anchor, lang)
    addendum = fenced_after(source, "## 2.1 Revisão final Android", "text")
    blocks["final_review"] = blocks["reviewer"] + "\n\n" + addendum
    narrow_match = re.search(
        r"\*\*Rodada 2/3 \(escopo estreito\)\.\*\*.*?```text\n(.*?)\n```",
        source,
        re.S,
    )
    if not narrow_match:
        raise AssertionError("bloco da rodada 2/3 não encontrado")
    blocks["reviewer_round"] = re.sub(
        r"Audite:\n1\. Cada critério.*?Regra viva só na US\?",
        "Audite:\n" + narrow_match.group(1),
        blocks["reviewer"],
        flags=re.S,
    )
    return blocks


@unittest.skipUnless(HAS_ENVS, "golden local opt-in: defina SKIPPER_GOLDEN_SOURCE e SKIPPER_GOLDEN_CONFIG")
class GoldenLocalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source_path = Path(os.environ["SKIPPER_GOLDEN_SOURCE"]).expanduser()
        cls.config_path = Path(os.environ["SKIPPER_GOLDEN_CONFIG"]).expanduser()
        if not cls.source_path.is_file():
            raise AssertionError(f"SKIPPER_GOLDEN_SOURCE não existe: {cls.source_path}")
        if not cls.config_path.is_file():
            raise AssertionError(f"SKIPPER_GOLDEN_CONFIG não existe: {cls.config_path}")
        cls.source = cls.source_path.read_text(encoding="utf-8")
        cls.config = sk_config.load_config(config=cls.config_path)
        cls.expected_blocks = extract_expected(cls.source)

    def assert_same_block(self, role):
        expected = normalize_legacy_placeholders(self.expected_blocks[role], role).rstrip("\n")
        rendered = sk_handoff.render_handoff(self.config, role).rstrip("\n")
        if expected != rendered:
            diff = "\n".join(
                difflib.unified_diff(
                    expected.splitlines(),
                    rendered.splitlines(),
                    fromfile=f"original/{role}",
                    tofile=f"render/{role}",
                    lineterm="",
                )
            )
            self.fail(f"golden divergente para {role}:\n{diff}")

    def test_implementer_matches_original_block(self):
        self.assert_same_block("implementer")

    def test_reviewer_matches_original_block(self):
        self.assert_same_block("reviewer")

    def test_reviewer_round_matches_original_narrow_block(self):
        self.assert_same_block("reviewer_round")

    def test_fixer_matches_original_block(self):
        self.assert_same_block("fixer")

    def test_arbiter_triage_matches_original_block(self):
        self.assert_same_block("arbiter_triage")

    def test_arbiter_criteria_matches_original_block(self):
        self.assert_same_block("arbiter_criteria")

    def test_arbiter_briefing_matches_original_block(self):
        self.assert_same_block("arbiter_briefing")

    def test_final_review_matches_original_block_plus_addendum(self):
        self.assert_same_block("final_review")

    def test_pr_body_matches_original_block(self):
        self.assert_same_block("pr_body")

    def test_run_report_matches_original_block(self):
        self.assert_same_block("run_report")

    def test_implementer_bug_contains_original_bug_variant_rules(self):
        marker = "**Fila de bugs.**"
        if marker not in self.source:
            self.skipTest("origem sem a seção de fila de bugs")
        paragraph = self.source.split(marker, 1)[1].split("\n\n", 1)[0]
        inline = re.findall(r"`([^`]+)`", paragraph)
        quoted = re.findall(r'"([^"]+)"', paragraph)
        rendered = swap_names(sk_handoff.render_handoff(self.config, "implementer_bug"))
        collapsed = re.sub(r"\s+", " ", rendered)
        for literal in [*inline, *quoted]:
            if literal == "Critério aberto → implementação":
                continue
            expected = re.sub(r"\s+", " ", swap_names(literal))
            with self.subTest(literal=literal):
                self.assertIn(expected, collapsed)


if __name__ == "__main__":
    unittest.main()
