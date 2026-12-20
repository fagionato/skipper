#!/usr/bin/env python3
"""Golden local e opt-in contra o template original do adaptador legado.

Só roda quando as duas envs apontam para arquivos fora do repo:
  SKIPPER_GOLDEN_SOURCE=<caminho do handoff-templates.md original>
  SKIPPER_GOLDEN_CONFIG=<caminho do .skipper.toml temporário do adaptador original>

O teste extrai cada bloco do arquivo original em tempo de execução (nenhum texto do projeto
legado fica versionado aqui), aplica a tabela de trocas de nomes e as únicas diferenças
estruturais pedidas na S3a (IDs reais -> <ID>, marcadores explícitos de briefing e nome do
runbook de bug), e compara com o render. Textos que o núcleo deixou genéricos (taxonomia de
perfis do PR e contexto do brief Android) entram por `--var` a partir do original. Qualquer
outra diferença falha com diff unificado.
"""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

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
        if role == "reviewer_round":
            text = text.replace(
                "Esta é a rodada <n> (2 ou 3). A rodada anterior teve estes achados ACEITOS pelo orquestrador: <lista com ref>.\n"
                "Audite SOMENTE: 1) cada achado aceito foi fechado (evidência no diff dos commits novos:\n"
                "`git -C <WT> diff <sha da rodada anterior>..HEAD`); 2) a correção não quebrou nada nem saiu do escopo.\n"
                "Não reabra achados rejeitados nem faça nova auditoria geral.",
                "Esta é a rodada <n> (2 ou 3). A rodada anterior teve estes achados ACEITOS pelo orquestrador:\n"
                "<lista com ref>\n"
                "Achados REJEITADOS na rodada anterior (não reabra nem reporte de novo):\n"
                "<achados rejeitados da rodada anterior com motivo>\n"
                "Commits de correção desde a rodada anterior (`git -C <WT> log --oneline <sha da rodada anterior>..HEAD`):\n"
                "<commits de correção desde a rodada anterior>\n"
                "Audite SOMENTE: 1) cada achado aceito foi fechado (evidência no diff dos commits novos:\n"
                "`git diff <sha da rodada anterior>..HEAD`, na worktree com `git -C <WT> diff <sha da rodada anterior>..HEAD`);\n"
                "2) a correção não quebrou nada nem saiu do escopo.\n"
                "Não reabra achados rejeitados nem faça nova auditoria geral.",
            )
        text = text.replace(
            "Formato da resposta (obrigatório):\n"
            "## Veredito\n"
            "APROVAR | MUDANÇAS NECESSÁRIAS\n"
            "## Achados",
            "Responda com o relatório completo no formato exato abaixo, sem resumo nem texto fora dele; o\n"
            "orquestrador grava a resposta do subagente nativo com `sk_unit.py review-report` em\n"
            "`report-reviewer-<n>.md`.\n"
            "Formato da resposta (obrigatório):\n"
            "## Veredito\n"
            "APROVAR\n"
            "ou\n"
            "## Veredito\n"
            "MUDANÇAS NECESSÁRIAS\n"
            "## Achados",
        )
        text = text.replace(
            "## Guardrails e testes\n- <checagem> → ok / problema (detalhe)\n\nSeveridade:",
            "## Guardrails e testes\n- <checagem> → ok / problema (detalhe)\n\n"
            "Na linha seguinte a `## Veredito`, escreva só `APROVAR` ou só `MUDANÇAS NECESSÁRIAS` (não use\n"
            "`APROVAR | MUDANÇAS NECESSÁRIAS` na mesma linha); é esse texto que o motor reconhece no relatório\n"
            "e em `final_text`.\n\nSeveridade:",
        )
        if role == "final_review":
            text = text.replace(
                "Use o brief <conteúdo/trecho do brief compilado>.\n"
                "Retorne o veredito e relatório do template §2. Não aprove com evidência incompleta.",
                "Brief: <conteúdo/trecho do brief compilado>\n"
                "Retorne o veredito e relatório do template §2, com `## Veredito` em linha própria seguido, na linha\n"
                "seguinte, de `APROVAR` ou de `MUDANÇAS NECESSÁRIAS` (formato reconhecido pelo motor).\n"
                "Não aprove com evidência incompleta.",
            )
    return text


def extract_expected(source: str) -> dict[str, str]:
    blocks = {}
    for role, (anchor, lang) in ROLE_ANCHORS.items():
        blocks[role] = fenced_after(source, anchor, lang)
    addendum = fenced_after(source, "## 2.1 Revisão final Android", "text")
    blocks["final_review"] = blocks["reviewer"] + "\n\n" + addendum
    blocks["final_review_correction"] = fenced_after(
        source, "Depois de uma correção", "text"
    )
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
        context_match = re.search(
            r"contra ele e (.+?), sem exigir leitura",
            cls.expected_blocks["reviewer"],
        )
        cls.android_brief_context = swap_names(context_match.group(1)) if context_match else None

    def assert_same_block(self, role, expected=None, vars_map=None):
        if expected is None:
            expected = self.expected_blocks[role]
        expected = normalize_legacy_placeholders(expected, role).rstrip("\n")
        rendered = sk_handoff.render_handoff(
            self.config, role, vars=vars_map
        ).rstrip("\n")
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

    def _vars_for(self, role, expected=None):
        vars_map = {}
        if role in ("reviewer", "reviewer_round", "final_review"):
            if self.android_brief_context:
                vars_map["run.android_brief_context"] = self.android_brief_context
        if role == "pr_body":
            block = expected or self.expected_blocks[role]
            normalized = normalize_legacy_placeholders(block, role)
            match = re.search(
                r"### Implementação\n- (.*?)\n\n### Review adversarial",
                normalized,
                re.S,
            )
            if not match:
                raise AssertionError("bloco de implementação do PR não encontrado")
            vars_map["run.implementation_summary"] = match.group(1)
        return vars_map

    def test_implementer_matches_original_block(self):
        self.assert_same_block("implementer")

    def test_reviewer_matches_original_block(self):
        self.assert_same_block(
            "reviewer", vars_map=self._vars_for("reviewer")
        )

    def test_reviewer_round_matches_original_narrow_block(self):
        self.assert_same_block(
            "reviewer_round", vars_map=self._vars_for("reviewer_round")
        )

    def test_fixer_matches_original_block(self):
        self.assert_same_block("fixer")

    def test_arbiter_triage_matches_original_block(self):
        self.assert_same_block("arbiter_triage")

    def test_arbiter_criteria_matches_original_block(self):
        self.assert_same_block("arbiter_criteria")

    def test_arbiter_briefing_matches_original_block(self):
        self.assert_same_block("arbiter_briefing")

    def test_final_review_matches_original_block_plus_addendum(self):
        self.assert_same_block(
            "final_review", vars_map=self._vars_for("final_review")
        )

    def test_pr_body_matches_original_block(self):
        self.assert_same_block("pr_body", vars_map=self._vars_for("pr_body"))

    def test_run_report_matches_original_block(self):
        self.assert_same_block("run_report")

    def _bug_variant_expected(self):
        paragraph = self.source.split("**Fila de bugs.**", 1)[1].split("\n\n", 1)[0]
        inline = re.findall(r"`([^`]+)`", paragraph)
        quoted = re.findall(r'"([^"]+)"', paragraph)
        bug_header = swap_names(
            next(item for item in inline if item.startswith("Você é o implementador da correção"))
        )
        branch_span = swap_names(next(item for item in inline if item.startswith("Branch:")))
        branch = branch_span.split(":", 1)[1].strip()
        bug_span = swap_names(next(item for item in inline if item.startswith("Bug:")))
        bug_content = bug_span.split(":", 1)[1].lstrip()
        def collapse(text):
            return re.sub(r"\s+", " ", swap_names(text)).strip()

        scope_quote = collapse(
            next(item for item in quoted if item.startswith("Escopo:"))
        )
        old_criterion = collapse(
            next(item for item in quoted if item.startswith("Critério aberto"))
        )
        new_criterion = collapse(
            next(item for item in quoted if item.startswith("sintoma →"))
        )
        fields_match = re.search(
            r"texto de `([^`]+)` e\s*`([^`]+)`", paragraph
        )
        if not fields_match:
            raise AssertionError("campos de fechamento do bug não encontrados")
        resolution_raw, regression_raw = fields_match.groups()
        docs = self.config["docs"]
        stories = docs["stories"]
        bugs = docs["bugs"]

        expected = normalize_legacy_placeholders(
            self.expected_blocks["implementer"], "implementer"
        )
        expected = re.sub(
            r"(?m)^Você é o implementador da .*? do app ",
            bug_header + " do app ",
            expected,
            count=1,
        )
        expected = re.sub(
            r"(?m)^(  Branch:   )\S+( \()",
            lambda match: match.group(1) + branch + match.group(2),
            expected,
            count=1,
        )
        lines = expected.splitlines()
        for index, line in enumerate(lines):
            if line.startswith("  US:       "):
                tail_match = re.search(r"(\s+\|\s+Fase .*)$", line)
                if not tail_match:
                    raise AssertionError("linha US sem Fase/Refs")
                lines[index] = "  Bug:      " + bug_content + tail_match.group(1)
            elif line.startswith("Bloco da unidade ("):
                lines[index] = line.replace("Bloco da unidade (", "Bloco do bug (", 1)
            elif line == f"<bloco da US colado literal de {stories}, com casos de borda e notas>":
                lines[index] = f"<bloco do bug colado literal de {bugs}>"
        expected = "\n".join(lines)
        expected = expected.replace(
            "Escopo: implemente exatamente os critérios abertos acima.",
            scope_quote + ".",
        )
        expected = expected.replace(
            "Em divergência entre US e", "Em divergência entre o bug e"
        )
        expected = expected.replace(
            "Casos de borda da US", "Casos de borda do bug"
        )
        diagnostic = swap_names(
            fenced_after(self.source, "**Modo diagnóstico primeiro**", "text")
        )
        marker = "\n\nObrigatório:"
        if marker not in expected:
            raise AssertionError("seção Obrigatório não encontrada no implementador")
        expected = expected.replace(
            marker, "\n\n" + diagnostic + marker, 1
        )
        expected = expected.replace(
            f"marcar critérios em {stories}",
            f"marcar o bug resolvido em {bugs}",
            1,
        )
        prohibited_end = "tocar no checkout principal."
        if prohibited_end not in expected:
            raise AssertionError("linha Proibido do implementador não encontrada")
        expected = expected.replace(
            prohibited_end,
            prohibited_end
            + f"\nProibido também: editar {bugs} (o orquestrador fecha o report; "
            + f"proponha no relatório o texto de `{resolution_raw}` e\n`{regression_raw}`).",
            1,
        )
        expected = re.sub(
            r"(?m)^- " + re.escape(old_criterion) + r".*$",
            "- " + new_criterion + ".",
            expected,
            count=1,
        )
        return expected.rstrip("\n")

    def test_implementer_bug_matches_assembled_variant_and_diagnostic_block(self):
        expected = self._bug_variant_expected()
        rendered = sk_handoff.render_handoff(
            self.config,
            "implementer_bug",
            vars={"run.diagnostic": "1"},
        ).rstrip("\n")
        if expected != rendered:
            diff = "\n".join(
                difflib.unified_diff(
                    expected.splitlines(),
                    rendered.splitlines(),
                    fromfile="original/implementer_bug",
                    tofile="render/implementer_bug",
                    lineterm="",
                )
            )
            self.fail(f"golden divergente para implementer_bug:\n{diff}")

    def test_final_review_correction_matches_original_second_block(self):
        expected = (
            self.expected_blocks["final_review"]
            + "\n\n"
            + self.expected_blocks["final_review_correction"]
        )
        vars_map = self._vars_for("final_review", self.expected_blocks["final_review"])
        vars_map["run.final_review_correction"] = "1"
        self.assert_same_block(
            "final_review", expected=expected, vars_map=vars_map
        )


if __name__ == "__main__":
    unittest.main()
