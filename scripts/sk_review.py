#!/usr/bin/env python3
"""Orçamento persistente de revisão (DESIGN §3.7 / cc C5), chamado pelo `sk_state.py`.

O ciclo de revisão vive em `state["reviews"][chave]`, onde a chave é o id da unidade
(`US-001`) ou, nos bugs com plano de etapas, `unidade#etapa` (`BUG-224#E1`): cada etapa
tem o próprio ciclo/orçamento, como no desenho original de bugs em etapas.

- `review-begin` reserva a rodada antes de o revisor ser lançado e recusa se o orçamento
  (`delivery.review_budget`, com `delivery.review_extra_with_author`) acabou;
- `review-bind` vincula um revisor novo (`reviewer_id` distinto dos anteriores da chave);
- `review-complete` guarda o SHA-256 do relatório e o resultado imutável
  (`approved`/`changes`);
- `review-cancel` libera uma reserva ainda não vinculada sem consumir orçamento; se o
  revisor já foi vinculado, o cancelamento consome a rodada;
- o primeiro lançamento de uma rodada reservada grava `launched_at`/pid/runner; um
  segundo lançamento antes do bind é recusado, e relançar exige `review-cancel` (reserva
  sem vínculo) + novo `review-begin`;
- `resume` de um `error` com `step = review_limit` exige diagnóstico estruturado
  `{unit, cause, corrective_action, evidence}` (campos extras entram no fingerprint; o
  objeto inteiro normalizado; `evidence` precisa ser texto/lista/objeto não vazio — bool,
  número, nulo e contêiner vazio são recusados) e abre um novo ciclo; o mesmo fingerprint
  é recusado.
- A rodada extra (`review_budget + 1`) só existe com `review_extra_with_author = true` e
  aprovação literal do autor. Faltar essa aprovação recusa a reserva sem gravar `error`
  (é pergunta ao autor); `error/review_limit` só ocorre quando o orçamento inteiro,
  inclusive a extra quando habilitada, já foi esgotado.

O caminho Android (`sk_delivery.py`) continua com o próprio `review_limit` e orçamento
de correção (2 + 3ª com aprovação do autor). Este módulo não altera nem substitui a
máquina de entrega Android: comandos `review-*` valem também para a unidade Android
regular (rodada 1 em paralelo à revisão final), mas para ela NUNCA leem nem incrementam
`queue.*.rounds.review` — esse campo é a semente legada do `import_budget` do
`sk_delivery` e o orçamento regular Android vive só em `state["reviews"]`. O caminho
`--final-review`/`test-gate`/`merge` Android segue no `sk_delivery`, com contadores
próprios (`queue[i].delivery`), sem disputar orçamento com este módulo.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import subprocess
import sys
import unicodedata
from datetime import datetime
from pathlib import Path

import sk_scope

DIAGNOSIS_KEYS = ("unit", "cause", "corrective_action", "evidence")
RESULTS = ("approved", "changes")
DEFAULT_BUDGET = 2
DEFAULT_EXTRA_WITH_AUTHOR = True
DEFAULT_REVIEW_MODE = "convergence"
REVIEW_MODES = ("budget", "shadow", "convergence")
DEFAULT_HARD_CAP = 5
DEFAULT_TOTAL_CAP = 8
FINDING_SEVERITIES = ("blocker", "major", "minor", "nit")
STRUCTURAL_SIGNALS = (
    "estado_duplicado",
    "fallback_silencioso",
    "caso_especial_em_vez_de_invariante",
    "wrapper_sobre_contrato_quebrado",
    "vazamento_entre_subsistemas",
    "contradiz_contrato_ou_decisao",
)
FINDING_TAGS = ("estrutural", "nao_fechado", "novo")
FINDING_REQUIRED_KEYS = ("id", "severity", "file", "line", "tags", "parent", "out_of_scope")
FINDING_OPTIONAL_KEYS = (
    "structural_signal",
    "why_patch_fails",
    "alternative",
)
FINDING_ALLOWED_KEYS = set(FINDING_REQUIRED_KEYS) | set(FINDING_OPTIONAL_KEYS)
TRIAGE_VERDICTS = ("aceito", "rejeitado")
TRIAGE_ALLOWED_KEYS = {
    "id",
    "verdict",
    "motivo",
    "severity",
    "arbiter",
    "tags",
} | set(FINDING_OPTIONAL_KEYS)
STRUCTURED_HEADING_RE = re.compile(r"(?m)^##[ \t]+Achados \(estruturado\)[ \t]*$")


def safe_review_key(value) -> str:
    """Converte a chave de revisão em slug seguro e injetivo para nome de arquivo.

    Somente `[A-Za-z0-9.-]` fica literal; qualquer outro caractere (inclusive `_`, `#` e
    separadores) vira `_u<hex>_`. Como `_` literal é sempre escapado, duas chaves distintas
    nunca produzem o mesmo arquivo (ex.: `BUG-001#E1` -> `BUG-001_u23_E1`).
    """
    text = str(value or "").strip()
    if not text:
        raise ReviewError("review_key", "chave de revisão vazia")
    parts = []
    for char in text:
        if char.isascii() and (char.isalnum() or char in ".-"):
            parts.append(char)
        else:
            parts.append(f"_u{ord(char):x}_")
    return "".join(parts)


def report_filename(key, cycle: int, round_no: int) -> str:
    """Nome versionado do relatório: `report-reviewer-<chave>-c<ciclo>-r<rodada>.md`."""
    return f"report-reviewer-{safe_review_key(key)}-c{int(cycle)}-r{int(round_no)}.md"


def report_path(run_dir, key, cycle: int, round_no: int) -> Path:
    return Path(run_dir) / report_filename(key, cycle, round_no)


def legacy_report_path(run_dir, round_no: int) -> Path:
    """Nome legado (sem chave/ciclo) lido apenas em runs antigos quando o novo não existe."""
    return Path(run_dir) / f"report-reviewer-{int(round_no)}.md"


def resolve_report_path(run_dir, key, cycle: int, round_no: int):
    """Resolve o relatório existente: nome versionado primeiro, legado como fallback."""
    new = report_path(run_dir, key, cycle, round_no)
    if new.is_file():
        return new
    legacy = legacy_report_path(run_dir, round_no)
    if legacy.is_file():
        return legacy
    return None
# D7: retomar ("continue", "pode seguir") nunca é aprovação de rodada extra.
CONTINUATION_ANSWERS = {
    "continue",
    "continuar",
    "continua",
    "pode seguir",
    "segue",
    "segue o jogo",
    "siga",
    "prossiga",
    "prosseguir",
    "pode continuar",
    "pode retomar",
    "retome",
    "retomar",
    "vai",
}


class ReviewError(Exception):
    """Recusa de operação de revisão (exit 2 no `sk_state.py`)."""

    def __init__(self, check: str, detail: str, **extra):
        super().__init__(detail)
        self.check = check
        self.detail = detail
        self.extra = extra


def budget_settings(config) -> tuple[int, bool]:
    delivery = (config or {}).get("delivery") or {}
    budget = delivery.get("review_budget", DEFAULT_BUDGET)
    extra = delivery.get("review_extra_with_author", DEFAULT_EXTRA_WITH_AUTHOR)
    if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
        raise ReviewError(
            "review_config", "delivery.review_budget deve ser inteiro positivo"
        )
    if type(extra) is not bool:
        raise ReviewError(
            "review_config", "delivery.review_extra_with_author deve ser booleano"
        )
    return budget, extra


def review_settings(config) -> dict:
    """Configuração efetiva de revisão (`[delivery]`), validada fail closed."""
    delivery = (config or {}).get("delivery") or {}
    budget, extra = budget_settings(config)
    mode = delivery.get("review_mode", DEFAULT_REVIEW_MODE)
    if not isinstance(mode, str) or mode.strip() not in REVIEW_MODES:
        raise ReviewError(
            "review_config",
            "delivery.review_mode deve ser um de " + ", ".join(REVIEW_MODES),
        )
    mode = mode.strip()
    hard_cap = delivery.get("review_hard_cap", DEFAULT_HARD_CAP)
    total_cap = delivery.get("review_total_cap", DEFAULT_TOTAL_CAP)
    for name, value in (("review_hard_cap", hard_cap), ("review_total_cap", total_cap)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ReviewError(
                "review_config", f"delivery.{name} deve ser inteiro positivo"
            )
    explicit = "review_hard_cap" in delivery or "review_total_cap" in delivery
    if mode != "budget" or explicit:
        if hard_cap < budget:
            raise ReviewError(
                "review_config",
                f"delivery.review_hard_cap ({hard_cap}) deve ser >= delivery.review_budget "
                f"({budget})",
            )
        if total_cap < hard_cap:
            raise ReviewError(
                "review_config",
                f"delivery.review_total_cap ({total_cap}) deve ser >= "
                f"delivery.review_hard_cap ({hard_cap})",
            )
    return {
        "mode": mode,
        "budget": budget,
        "extra_with_author": extra,
        "hard_cap": hard_cap,
        "total_cap": total_cap,
    }


def review_mode(config) -> str:
    return review_settings(config)["mode"]


def apply_state_mode(config: dict | None, state: dict | None) -> dict:
    """Aplica `state.review_mode_override` (fallback implícito de D18) à config."""
    base = config if isinstance(config, dict) else {}
    override = (
        state.get("review_mode_override") if isinstance(state, dict) else None
    )
    if override in REVIEW_MODES:
        merged = dict(base)
        delivery = dict(base.get("delivery") or {})
        delivery["review_mode"] = override
        merged["delivery"] = delivery
        return merged
    return base


def allowed_rounds(config) -> tuple[int, ...]:
    budget, extra = budget_settings(config)
    return tuple(range(1, budget + (1 if extra else 0) + 1))


def engine_released_round(state, unit_id, review_round) -> bool:
    """A rodada foi reservada pelo motor em `convergence`, por `LOCAL` ou ticket válido?

    Só o `review-begin` grava essas marcas; quem lança o revisor ainda confere a reserva com
    `require_reserved`. Sem reserva, sem marca ou noutro modo devolve `False` (fail closed).
    """
    reviews = state.get("reviews") if isinstance(state, dict) else None
    entry = reviews.get(unit_id) if isinstance(reviews, dict) else None
    cycles = entry.get("cycles") if isinstance(entry, dict) else None
    if not isinstance(cycles, list) or not cycles or not isinstance(cycles[-1], dict):
        return False
    record = _find_round(cycles[-1], review_round)
    if not isinstance(record, dict) or record.get("status") != "reserved":
        return False
    return record.get("review_mode") == "convergence" and (
        record.get("released_by_local") is True
        or record.get("released_by_convergence") is True
    )


def check_round_approval(review_round, approval, config=None):
    """Valida aprovação da rodada conforme o orçamento do adaptador.

    O caminho Android `--final-review` não usa esta função: continua no
    `sk_delivery.round_approval`.
    """
    budget, extra = budget_settings(config)
    text = approval.strip() if isinstance(approval, str) else ""
    if review_round is None:
        if text:
            raise ReviewError(
                "review_scope",
                "--author-approved só vale para a rodada extra depois do orçamento",
            )
        return None
    if isinstance(review_round, bool) or not isinstance(review_round, int) or review_round < 1:
        raise ReviewError("review_round", f"rodada inválida: {review_round!r}")
    if review_round <= budget:
        if text:
            raise ReviewError(
                "review_scope",
                f"--author-approved só vale para a rodada extra depois do orçamento "
                f"({budget})",
            )
        return None
    if review_round == budget + 1 and extra:
        if not text:
            raise ReviewError(
                "review_approval_required",
                f"a rodada {review_round} é a rodada extra do orçamento ({budget} + 1) "
                "e exige --author-approved com a aprovação literal do autor",
            )
        return text
    suffix = f"{budget} + 1 extra com autor" if extra else f"{budget} sem extra"
    raise ReviewError(
        "review_limit",
        f"orçamento de revisão esgotado ({suffix}); rodada {review_round} não é permitida",
    )


def _plain_answer(text) -> str:
    norm = unicodedata.normalize("NFKD", str(text or ""))
    ascii_text = norm.encode("ascii", "ignore").decode("ascii").casefold()
    return re.sub(r"[^a-z0-9]+", " ", ascii_text).strip()


def is_continuation_answer(text) -> bool:
    """True para retomadas genéricas que nunca valem como aprovação de rodada extra."""
    return _plain_answer(text) in CONTINUATION_ANSWERS


# ---------------------------------------------------------------- achados estruturados e triagem


def _structured_section(report_text: str) -> str:
    match = STRUCTURED_HEADING_RE.search(report_text or "")
    if not match:
        raise ReviewError(
            "review_findings",
            "relatório sem a seção obrigatória `## Achados (estruturado)`",
        )
    rest = report_text[match.end():]
    next_heading = re.search(r"(?m)^##[ \t]+\S", rest)
    return rest[: next_heading.start()] if next_heading else rest


def parse_structured_findings(report_text: str):
    """Extrai o bloco JSON da seção `## Achados (estruturado)` (fenced ou JSON puro)."""
    section = _structured_section(report_text)
    fenced = list(
        re.finditer(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", section, re.S)
    )
    if len(fenced) > 1:
        raise ReviewError(
            "review_findings",
            "`## Achados (estruturado)` deve conter exatamente um bloco JSON",
        )
    if fenced:
        raw_json = fenced[0].group(1)
    else:
        stripped = section.strip()
        if not stripped:
            raise ReviewError(
                "review_findings",
                "`## Achados (estruturado)` vazia: esperado bloco JSON",
            )
        raw_json = stripped
    try:
        data = json.loads(raw_json)
    except (ValueError, TypeError) as exc:
        raise ReviewError(
            "review_findings",
            f"JSON inválido em `## Achados (estruturado)`: {exc}",
        ) from exc
    if not isinstance(data, list):
        raise ReviewError(
            "review_findings",
            "`## Achados (estruturado)` deve ser uma lista de objetos JSON",
        )
    return data


def _string_list_tags(value, finding_id: str) -> list[str]:
    if not isinstance(value, list):
        raise ReviewError(
            "review_findings", f"{finding_id}: 'tags' deve ser uma lista"
        )
    tags = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ReviewError(
                "review_findings", f"{finding_id}: tag inválida {item!r}"
            )
        tag = item.strip()
        if tag not in FINDING_TAGS:
            raise ReviewError(
                "review_findings",
                f"{finding_id}: tag desconhecida {tag!r} (esperado: {', '.join(FINDING_TAGS)})",
            )
        if tag in tags:
            raise ReviewError(
                "review_findings", f"{finding_id}: tag duplicada {tag!r}"
            )
        tags.append(tag)
    return tags


def validate_findings_block(
    report_text: str,
    round_no: int,
    *,
    verdict: str | None = None,
    previous_findings=None,
    accepted_ids=None,
) -> list[dict]:
    """Valida `## Achados (estruturado)` contra o schema da proposta v3 (fail closed)."""
    if isinstance(round_no, bool) or not isinstance(round_no, int) or round_no < 1:
        raise ReviewError("review_findings", f"rodada inválida: {round_no!r}")
    data = parse_structured_findings(report_text)
    previous_list = [item for item in (previous_findings or []) if isinstance(item, dict)]
    previous_by_id = {
        str(item.get("id")): item for item in previous_list if item.get("id")
    }
    if accepted_ids is None:
        derived = set()
        for item in previous_list:
            verdict_value = str(item.get("verdict") or "").strip().lower()
            if verdict_value.startswith("aceit") or item.get("accepted") is True:
                derived.add(str(item.get("id")))
        accepted_ids = derived
    accepted = {str(item) for item in accepted_ids or ()}
    id_re = re.compile(rf"^R{round_no}-([1-9]\d*)$")
    seen_ids = set()
    normalized = []
    for index, item in enumerate(data):
        where = f"achado #{index + 1}"
        if not isinstance(item, dict):
            raise ReviewError(
                "review_findings", f"{where}: cada achado deve ser um objeto JSON"
            )
        missing = [key for key in FINDING_REQUIRED_KEYS if key not in item]
        if missing:
            raise ReviewError(
                "review_findings",
                f"{where}: campo(s) obrigatório(s) ausente(s): {', '.join(missing)}",
            )
        unknown = sorted(set(item) - FINDING_ALLOWED_KEYS)
        if unknown:
            raise ReviewError(
                "review_findings",
                f"{where}: campo(s) desconhecido(s): {', '.join(unknown)}",
            )
        finding_id = item.get("id")
        if not isinstance(finding_id, str) or not finding_id.strip():
            raise ReviewError("review_findings", f"{where}: 'id' deve ser texto não vazio")
        finding_id = finding_id.strip()
        if not id_re.fullmatch(finding_id):
            raise ReviewError(
                "review_findings",
                f"{where}: id {finding_id!r} deve seguir R{round_no}-<k> (k >= 1)",
            )
        if finding_id in seen_ids:
            raise ReviewError(
                "review_findings", f"id duplicado na rodada: {finding_id}"
            )
        seen_ids.add(finding_id)
        severity = item.get("severity")
        if not isinstance(severity, str) or severity not in FINDING_SEVERITIES:
            raise ReviewError(
                "review_findings",
                f"{finding_id}: severity inválida {severity!r} "
                f"(esperado: {', '.join(FINDING_SEVERITIES)})",
            )
        file_value = item.get("file")
        if not isinstance(file_value, str) or not file_value.strip():
            raise ReviewError(
                "review_findings", f"{finding_id}: 'file' deve ser texto não vazio"
            )
        line_value = item.get("line")
        if (
            isinstance(line_value, bool)
            or not isinstance(line_value, int)
            or line_value <= 0
        ):
            raise ReviewError(
                "review_findings", f"{finding_id}: 'line' deve ser inteiro positivo"
            )
        if type(item.get("out_of_scope")) is not bool:
            raise ReviewError(
                "review_findings", f"{finding_id}: 'out_of_scope' deve ser booleano"
            )
        tags = _string_list_tags(item.get("tags"), finding_id)
        parent = item.get("parent")
        if parent is not None and (not isinstance(parent, str) or not parent.strip()):
            raise ReviewError(
                "review_findings",
                f"{finding_id}: 'parent' deve ser null ou id de achado",
            )
        parent = parent.strip() if isinstance(parent, str) else None
        if round_no == 1:
            if "nao_fechado" in tags:
                raise ReviewError(
                    "review_findings",
                    f"{finding_id}: rodada 1 não aceita tag 'nao_fechado'",
                )
            if parent is not None:
                raise ReviewError(
                    "review_findings",
                    f"{finding_id}: rodada 1 exige parent null",
                )
        else:
            has_closed = "nao_fechado" in tags
            has_new = "novo" in tags
            if has_closed == has_new:
                raise ReviewError(
                    "review_findings",
                    f"{finding_id}: rodada {round_no} exige exatamente uma tag entre "
                    "'nao_fechado' e 'novo'",
                )
            if has_new and parent is not None:
                raise ReviewError(
                    "review_findings",
                    f"{finding_id}: achado 'novo' exige parent null",
                )
            if has_closed:
                if not parent:
                    raise ReviewError(
                        "review_findings",
                        f"{finding_id}: 'nao_fechado' exige parent de achado aceito da rodada "
                        f"{round_no - 1}",
                    )
                if parent not in previous_by_id:
                    raise ReviewError(
                        "review_findings",
                        f"{finding_id}: parent {parent!r} inexistente na rodada {round_no - 1}",
                    )
                if parent not in accepted:
                    raise ReviewError(
                        "review_findings",
                        f"{finding_id}: parent {parent!r} não foi aceito na rodada {round_no - 1}",
                    )
        structural = "estrutural" in tags
        if structural:
            missing_structural = []
            signal = item.get("structural_signal")
            if not isinstance(signal, str) or signal.strip() not in STRUCTURAL_SIGNALS:
                missing_structural.append("structural_signal")
            for key in ("why_patch_fails", "alternative"):
                value = item.get(key)
                if not isinstance(value, str) or not value.strip():
                    missing_structural.append(key)
            if missing_structural:
                raise ReviewError(
                    "review_findings",
                    f"{finding_id}: achado [estrutural] exige "
                    + ", ".join(missing_structural)
                    + " válidos/não vazios",
                    structural_rejection=True,
                    finding_id=finding_id,
                    missing_fields=missing_structural,
                )
        if (
            isinstance(verdict, str)
            and verdict.strip().upper() == "APROVAR"
            and severity in ("blocker", "major")
            and item.get("out_of_scope") is False
        ):
            raise ReviewError(
                "review_findings",
                f"veredito APROVAR incoerente com achado {finding_id} "
                f"{severity} no escopo",
            )
        entry = {
            "id": finding_id,
            "severity": severity,
            "file": file_value.strip(),
            "line": line_value,
            "tags": tags,
            "parent": parent,
            "out_of_scope": item["out_of_scope"],
        }
        if structural:
            entry.update(
                structural_signal=item["structural_signal"].strip(),
                why_patch_fails=item["why_patch_fails"].strip(),
                alternative=item["alternative"].strip(),
            )
        normalized.append(entry)
    return normalized


def round_counts(findings, round_no: int | None = None) -> dict:
    """Contagens brutas da rodada (reported_severity; exclui só out_of_scope=true)."""
    blockers = majors = new = minors = 0
    for item in findings or []:
        if not isinstance(item, dict) or item.get("out_of_scope") is True:
            continue
        severity = str(
            item.get("reported_severity") or item.get("severity") or ""
        ).strip().lower()
        if severity == "blocker":
            blockers += 1
        elif severity == "major":
            majors += 1
        elif severity == "minor":
            minors += 1
        tags = item.get("tags") if isinstance(item.get("tags"), list) else []
        is_new = "novo" in tags or (round_no == 1 and "nao_fechado" not in tags)
        if is_new:
            new += 1
    return {
        "blockers": blockers,
        "majors": majors,
        "new": new,
        "minors": minors,
    }


def _record_structural_rejection(
    state: dict, unit_id: str, round_no: int, now: str, *, key=None, detail=None, finding_id=None
) -> None:
    _, entry = _entry(state, unit_id, now, key=key)
    cycle = _cycle(entry)
    rejections = cycle.setdefault("structural_rejections", [])
    if not isinstance(rejections, list):
        rejections = []
        cycle["structural_rejections"] = rejections
    rejections.append(
        {
            "round": round_no,
            "cycle": cycle.get("cycle"),
            "reason": "missing_evidence",
            "finding_id": finding_id,
            "detail": detail,
            "at": now,
        }
    )


def record_structural_rejection(
    state: dict, unit_id: str, round_no: int, now: str, *, key=None, detail=None, finding_id=None
) -> None:
    _record_structural_rejection(
        state, unit_id, round_no, now, key=key, detail=detail, finding_id=finding_id
    )


def _breaker_list(cycle: dict, shadow: bool = False) -> list:
    name = "shadow_breakers" if shadow else "breakers"
    value = cycle.get(name)
    if not isinstance(value, list):
        value = []
        cycle[name] = value
    return value


def open_breakers(cycle: dict) -> list[dict]:
    """Disjuntores abertos do ciclo (persistidos em `cycles[].breakers`)."""
    if not isinstance(cycle, dict):
        return []
    return [
        item
        for item in cycle.get("breakers") or []
        if isinstance(item, dict) and not item.get("closed_at") and not item.get("closed_by")
    ]


def record_breaker_signal(
    state: dict,
    unit_id: str,
    config,
    signal: str,
    round_no: int,
    now: str,
    *,
    key=None,
    head_sha=None,
    finding_ids=None,
    detail=None,
) -> dict | None:
    """Registra sinal de disjuntor: abre em `convergence`, só avisa em `shadow`."""
    mode = review_mode(config)
    if mode == "budget":
        return None
    _, entry = _entry(state, unit_id, now, key=key)
    cycle = _cycle(entry)
    shadow = mode == "shadow"
    breakers = _breaker_list(cycle, shadow=shadow)
    head = str(head_sha).strip() if isinstance(head_sha, str) and head_sha.strip() else None
    record = None
    for item in breakers:
        if (
            isinstance(item, dict)
            and not item.get("closed_at")
            and item.get("round") == round_no
            and item.get("head_sha") == head
        ):
            record = item
            break
    if record is None:
        signals = [signal]
        record = {
            "id": f"brk-{signal}-r{round_no}-c{cycle.get('cycle')}-{len(breakers) + 1}",
            "round": round_no,
            "signals": signals,
            "head_sha": head,
            "opened_at": now,
            "verdict": None,
            "closed_by": None,
            "closed_at": None,
        }
        if shadow:
            record["shadow"] = True
        if finding_ids:
            record["finding_ids"] = sorted(set(str(item) for item in finding_ids))
        breakers.append(record)
    else:
        signals = record.setdefault("signals", [])
        if signal not in signals:
            signals.append(signal)
        if finding_ids:
            ids = set(record.get("finding_ids") or [])
            ids.update(str(item) for item in finding_ids)
            record["finding_ids"] = sorted(ids)
    if shadow:
        warnings = cycle.setdefault("convergence_warnings", [])
        if not isinstance(warnings, list):
            warnings = []
            cycle["convergence_warnings"] = warnings
        warnings.append(
            {
                "signal": signal,
                "round": round_no,
                "at": now,
                "head_sha": head,
                "finding_ids": sorted(set(str(item) for item in finding_ids or ())),
                "detail": detail,
            }
        )
    if detail:
        record["detail"] = detail
    return record


def _findings_from_record(record) -> list:
    if not isinstance(record, dict):
        return []
    findings = record.get("findings_structured")
    return findings if isinstance(findings, list) else []


def _previous_round_record(cycle: dict, round_no: int):
    return _find_round(cycle, round_no - 1)


def _accepted_ids_from_triage(record) -> set:
    if not isinstance(record, dict):
        return set()
    triage = record.get("triage")
    if isinstance(triage, dict):
        items = triage.get("findings")
    elif isinstance(triage, list):
        items = triage
    else:
        items = None
    accepted = set()
    for item in items or []:
        if isinstance(item, dict) and str(item.get("verdict") or "").strip().lower() == "aceito":
            if item.get("id"):
                accepted.add(str(item["id"]))
    return accepted


def validate_triage_entries(findings_structured, raw) -> list[dict]:
    if isinstance(raw, dict) and "findings" in raw:
        raw = raw.get("findings")
    if not isinstance(raw, list):
        raise ReviewError(
            "review_triage", "--findings-file deve conter uma lista JSON de triagens"
        )
    structured_by_id = {
        str(item.get("id")): item
        for item in findings_structured or []
        if isinstance(item, dict) and item.get("id")
    }
    if not structured_by_id:
        raise ReviewError(
            "review_triage",
            "rodada sem achados estruturados; rode review-report no modo novo antes da triagem",
        )
    seen = set()
    normalized = []
    for index, item in enumerate(raw):
        where = f"triagem #{index + 1}"
        if not isinstance(item, dict):
            raise ReviewError("review_triage", f"{where}: deve ser objeto JSON")
        unknown_keys = sorted(set(item) - TRIAGE_ALLOWED_KEYS)
        if unknown_keys:
            raise ReviewError(
                "review_triage",
                f"{where}: campo(s) desconhecido(s): {', '.join(unknown_keys)}",
            )
        finding_id = item.get("id")
        if not isinstance(finding_id, str) or not finding_id.strip():
            raise ReviewError("review_triage", f"{where}: 'id' obrigatório")
        finding_id = finding_id.strip()
        if finding_id not in structured_by_id:
            raise ReviewError(
                "review_triage",
                f"{where}: id {finding_id!r} não existe no bloco estruturado da rodada",
            )
        if finding_id in seen:
            raise ReviewError(
                "review_triage", f"id duplicado na triagem: {finding_id}"
            )
        seen.add(finding_id)
        verdict = item.get("verdict")
        if not isinstance(verdict, str) or verdict.strip() not in TRIAGE_VERDICTS:
            raise ReviewError(
                "review_triage",
                f"{finding_id}: verdict deve ser aceito ou rejeitado",
            )
        verdict = verdict.strip()
        motivo = item.get("motivo")
        if not isinstance(motivo, str) or not motivo.strip():
            raise ReviewError(
                "review_triage", f"{finding_id}: 'motivo' deve ser texto não vazio"
            )
        reported = structured_by_id[finding_id].get("severity")
        severity = item.get("severity", reported)
        if not isinstance(severity, str) or severity not in FINDING_SEVERITIES:
            raise ReviewError(
                "review_triage",
                f"{finding_id}: severity inválida {severity!r}",
            )
        reviewer_tags = list(structured_by_id[finding_id].get("tags") or [])
        input_tags = item.get("tags", [])
        if input_tags is None:
            input_tags = []
        if not isinstance(input_tags, list) or not all(
            isinstance(tag, str) and tag.strip() for tag in input_tags
        ):
            raise ReviewError(
                "review_triage", f"{finding_id}: 'tags' deve ser lista de textos"
            )
        extra_tags = []
        for tag in input_tags:
            tag = tag.strip()
            if tag not in FINDING_TAGS:
                raise ReviewError(
                    "review_triage", f"{finding_id}: tag desconhecida {tag!r}"
                )
            if tag in reviewer_tags or tag == "estrutural":
                if tag not in reviewer_tags and tag == "estrutural":
                    extra_tags.append(tag)
            else:
                raise ReviewError(
                    "review_triage",
                    f"{finding_id}: triagem só pode acrescentar 'estrutural' (não pode "
                    "remover nem trocar tags do revisor)",
                )
        tags = list(reviewer_tags)
        for tag in extra_tags:
            if tag not in tags:
                tags.append(tag)
        entry = {
            "id": finding_id,
            "verdict": verdict,
            "motivo": motivo.strip(),
            "severity": severity,
            "reported_severity": reported,
            "tags": tags,
        }
        if "arbiter" in item:
            entry["arbiter"] = item["arbiter"]
        for key in FINDING_OPTIONAL_KEYS:
            if key in item and key not in structured_by_id[finding_id]:
                value = item[key]
                if key == "structural_signal":
                    if not isinstance(value, str) or value not in STRUCTURAL_SIGNALS:
                        raise ReviewError(
                            "review_triage",
                            f"{finding_id}: structural_signal inválido {value!r}",
                        )
                elif not isinstance(value, str) or not value.strip():
                    raise ReviewError(
                        "review_triage", f"{finding_id}: {key} deve ser texto não vazio"
                    )
                entry[key] = value.strip() if isinstance(value, str) else value
        normalized.append(entry)
    missing = sorted(set(structured_by_id) - seen)
    if missing:
        raise ReviewError(
            "review_triage",
            "todo achado do revisor precisa de veredito; faltando: " + ", ".join(missing),
        )
    by_id = {item["id"]: item for item in normalized}
    ordered = []
    for finding_id in structured_by_id:
        ordered.append(by_id[finding_id])
    return ordered


def _recurrence_ids(cycle: dict, round_no: int, findings) -> list[str]:
    if round_no < 2:
        return []
    prev = _previous_round_record(cycle, round_no)
    prev_map = {
        str(item.get("id")): item
        for item in _findings_from_record(prev)
        if isinstance(item, dict) and item.get("id")
    }
    recurrences = []
    for item in findings or []:
        if not isinstance(item, dict):
            continue
        parent = item.get("parent")
        if not parent:
            continue
        prev_item = prev_map.get(str(parent))
        if prev_item and "nao_fechado" in (prev_item.get("tags") or []):
            recurrences.append(str(item.get("id") or parent))
    return recurrences


def recurrence_finding_ids(cycle: dict, round_no: int, findings) -> list[str]:
    """Ids de achados `nao_fechado` cujo parent já era `nao_fechado` na rodada anterior (B3)."""
    return _recurrence_ids(cycle, round_no, findings)


def apply_triage(
    state: dict,
    unit_id: str,
    round_no: int,
    raw_findings,
    config,
    now: str,
    *,
    key=None,
) -> dict:
    unit, entry = _entry(state, unit_id, now, key=key)
    review_key = key or unit_id
    cycle = _cycle(entry)
    record = _find_round(cycle, round_no)
    if record is None:
        raise ReviewError(
            "review_triage",
            f"rodada {round_no} não existe no ciclo {cycle.get('cycle')} de {review_key}",
        )
    structured = _findings_from_record(record)
    if not isinstance(record.get("findings_structured"), list):
        raise ReviewError(
            "review_triage",
            f"rodada {round_no} sem findings_structured; rode review-report antes",
        )
    triaged = validate_triage_entries(structured, raw_findings)
    structured_by_id = {item["id"]: item for item in structured}
    projected = []
    for item in triaged:
        source = structured_by_id[item["id"]]
        entry_out = {
            "id": item["id"],
            "round": round_no,
            "cycle": cycle.get("cycle"),
            "reported_severity": source.get("severity"),
            "severity": item["severity"],
            "ref": f"{source['file']}:{source['line']}",
            "file": source["file"],
            "line": source["line"],
            "verdict": item["verdict"],
            "motivo": item["motivo"],
            "tags": item["tags"],
            "parent": source.get("parent"),
            "out_of_scope": source.get("out_of_scope"),
            "source": "review-triage",
        }
        if "arbiter" in item:
            entry_out["arbiter"] = item["arbiter"]
        for extra_key in FINDING_OPTIONAL_KEYS:
            if extra_key in source:
                entry_out[extra_key] = source[extra_key]
            elif extra_key in item:
                entry_out[extra_key] = item[extra_key]
        projected.append(entry_out)

    def triage_signals():
        found = []
        if [
            item for item in projected
            if "estrutural" in (item.get("tags") or [])
            and item.get("severity") in ("blocker", "major")
        ]:
            found.append("B1")
        if _recurrence_ids(cycle, round_no, structured):
            found.append("B3")
        return found

    existing_triage = record.get("triage")
    if isinstance(existing_triage, dict):
        existing_findings = existing_triage.get("findings")
    elif isinstance(existing_triage, list):
        existing_findings = existing_triage
    else:
        existing_findings = None
    if existing_findings is not None:
        same = json.dumps(
            existing_findings, ensure_ascii=False, sort_keys=True
        ) == json.dumps(projected, ensure_ascii=False, sort_keys=True)
        if same:
            return {
                "unit": unit_id,
                "key": review_key,
                "cycle": cycle.get("cycle"),
                "round": round_no,
                "findings": projected,
                "signals": triage_signals(),
                "triage": existing_triage,
                "idempotent": True,
            }
        later = [
            item
            for item in cycle.get("rounds") or []
            if isinstance(item, dict)
            and isinstance(item.get("round"), int)
            and not isinstance(item.get("round"), bool)
            and item.get("round") > round_no
            and item.get("status") in {"reserved", "bound", "completed"}
        ]
        if later:
            raise ReviewError(
                "review_immutable",
                f"triagem da rodada {round_no} já registrada e há rodada posterior "
                f"({later[-1].get('round')} {later[-1].get('status')}); não altere a triagem",
            )
    record["triage"] = {
        "round": round_no,
        "cycle": cycle.get("cycle"),
        "triaged_at": now,
        "findings": projected,
    }
    findings = unit.get("findings")
    if not isinstance(findings, list):
        findings = []
        unit["findings"] = findings
    ids = {item["id"] for item in projected}
    findings[:] = [
        existing
        for existing in findings
        if not (
            isinstance(existing, dict)
            and existing.get("round") == round_no
            and str(existing.get("id")) in ids
        )
    ]
    findings.extend(copy.deepcopy(projected))
    if "#" in review_key:
        step_id = review_key.split("#", 1)[1]
        plan = unit.get("execution_plan") if isinstance(unit, dict) else None
        steps = plan.get("steps") if isinstance(plan, dict) else None
        step_item = next(
            (s for s in steps or [] if isinstance(s, dict) and s.get("id") == step_id),
            None,
        )
        if step_item is not None:
            step_findings = step_item.get("findings")
            if not isinstance(step_findings, list):
                step_findings = []
                step_item["findings"] = step_findings
            step_findings[:] = [
                existing
                for existing in step_findings
                if not (
                    isinstance(existing, dict)
                    and existing.get("round") == round_no
                    and str(existing.get("id")) in ids
                )
            ]
            step_findings.extend(copy.deepcopy(projected))
    signals = []
    structural = [
        item
        for item in projected
        if "estrutural" in (item.get("tags") or [])
        and item.get("severity") in ("blocker", "major")
    ]
    if structural:
        signals.append("B1")
        record_breaker_signal(
            state,
            unit_id,
            config,
            "B1",
            round_no,
            now,
            key=key,
            head_sha=record.get("head_sha"),
            finding_ids=[item["id"] for item in structural],
            detail="achado blocker/major [estrutural] acrescentado pela triagem",
        )
    recurrences = _recurrence_ids(cycle, round_no, structured)
    if recurrences:
        signals.append("B3")
        record_breaker_signal(
            state,
            unit_id,
            config,
            "B3",
            round_no,
            now,
            key=key,
            head_sha=record.get("head_sha"),
            finding_ids=recurrences,
            detail="recorrência de achado nao_fechado cujo parent já era nao_fechado",
        )
    return {
        "unit": unit_id,
        "key": review_key,
        "cycle": cycle.get("cycle"),
        "round": round_no,
        "findings": projected,
        "signals": signals,
        "triage": record["triage"],
    }


def _extra_questions(state: dict) -> list:
    questions = state.get("questions") if isinstance(state, dict) else None
    if questions is None:
        return []
    if not isinstance(questions, list):
        raise ReviewError("review_questions", "state.questions deve ser uma lista")
    return [item for item in questions if isinstance(item, dict)]


def current_cycle(state: dict, unit_id: str, key: str | None = None) -> int:
    """Ciclo de revisão atual da chave (`state.reviews[key]`); 1 quando ainda não há ciclo."""
    review_key = key or unit_id
    reviews = state.get("reviews") if isinstance(state, dict) else None
    entry = reviews.get(review_key) if isinstance(reviews, dict) else None
    if isinstance(entry, dict):
        cycles = entry.get("cycles")
        if isinstance(cycles, list) and cycles and isinstance(cycles[-1], dict):
            value = cycles[-1].get("cycle")
            if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
                return value
    return 1


# Veredito canônico aceito em relatórios de revisão (fonte única p/ sk_unit e sk_state).
REVIEW_VERDICT_RE = re.compile(
    r"(?im)^##\s*Veredito\s*$\s*(APROVAR|MUDANÇAS NECESSÁRIAS)\b"
)


def _question_matches(
    question: dict,
    unit_id: str,
    review_round: int,
    target_key: str,
    cycle: int | None = None,
) -> bool:
    if question.get("reason") != "review_extra" and question.get("kind") != "review_extra":
        return False
    if question.get("round") != review_round:
        return False
    if cycle is not None:
        question_cycle = question.get("cycle", 1)
        if (
            isinstance(question_cycle, bool)
            or not isinstance(question_cycle, int)
            or question_cycle != cycle
        ):
            return False
    is_final_target = (
        target_key == f"{unit_id}#final"
        or target_key.startswith(f"{unit_id}#final@")
    )
    q_rkey = str(question.get("review_key") or "").strip()
    if q_rkey:
        if q_rkey == target_key:
            return True
        # Compatibilidade legada: `ask-extra-round` antigo gravava `review_key = <ID>` (sem `#final`).
        return is_final_target and q_rkey == unit_id
    q_unit = str(question.get("unit") or "").strip()
    if not q_unit:
        return False
    if q_unit == target_key:
        return True
    return q_unit == unit_id and (target_key == unit_id or is_final_target)


def validate_extra_approval(
    state: dict,
    unit_id: str,
    review_round: int,
    approval,
    *,
    key: str | None = None,
    question_id: str | None = None,
    cycle: int | None = None,
) -> dict:
    """D7: aprovação de rodada extra só vale como resposta registrada da pergunta review_extra.

    Exige pergunta `reason: review_extra` da unidade/rodada/ciclo respondida via `resume`; o texto
    `--author-approved` precisa ser igual à resposta gravada. Retomadas genéricas nunca valem.
    """
    target_key = key or unit_id
    expected_cycle = cycle
    if expected_cycle is None:
        expected_cycle = current_cycle(state, unit_id, target_key)
    if (
        isinstance(expected_cycle, bool)
        or not isinstance(expected_cycle, int)
        or expected_cycle < 1
    ):
        raise ReviewError("review_cycle", f"ciclo de revisão inválido: {expected_cycle!r}")
    text = approval.strip() if isinstance(approval, str) else ""
    base = unit_id
    if "#" in target_key:
        base = target_key.split("#", 1)[0]
    if not text:
        raise ReviewError(
            "review_approval_required",
            f"a rodada {review_round} de {target_key} é a rodada extra do orçamento e exige "
            "--author-approved com a resposta literal do autor à pergunta dedicada "
            "review_extra (sk_state.py ask-extra-round + resume --answer-file)",
        )
    if is_continuation_answer(text):
        raise ReviewError(
            "review_approval_required",
            f"--author-approved {text!r} é apenas retomada (continue/pode seguir), não "
            f"aprovação da rodada {review_round} de {target_key}; abra a pergunta dedicada "
            "review_extra (sk_state.py ask-extra-round) e responda via resume --answer-file",
        )
    matching = [
        question
        for question in _extra_questions(state)
        if _question_matches(
            question, unit_id, review_round, target_key, expected_cycle
        )
        and (
            not question_id
            or question.get("question_id") == question_id
            or question.get("id") == question_id
        )
    ]
    if not matching:
        raise ReviewError(
            "review_approval_required",
            f"a rodada {review_round} (ciclo {expected_cycle}) de {target_key} exige pergunta "
            "dedicada review_extra respondida via resume; --author-approved isolado não vale "
            f"(use `sk_state.py ask-extra-round --run D --unit {base} --round {review_round}`)",
        )
    answered = [
        question
        for question in matching
        if str(question.get("status") or "") == "answered"
        and isinstance(question.get("answer"), str)
        and question["answer"].strip()
    ]
    if not answered:
        raise ReviewError(
            "review_approval_required",
            f"a pergunta review_extra da rodada {review_round} (ciclo {expected_cycle}) de "
            f"{target_key} ainda não foi respondida via resume --answer-file",
        )
    same = [question for question in answered if question["answer"].strip() == text]
    if not same:
        chosen = answered[-1]
        qid = chosen.get("question_id") or chosen.get("id") or "?"
        raise ReviewError(
            "review_approval_required",
            f"--author-approved não corresponde à resposta registrada da pergunta {qid} "
            f"(rodada {review_round}, ciclo {expected_cycle} de {target_key}); use o texto "
            "literal respondido via resume",
        )
    chosen = same[-1]
    return {
        "question_id": chosen.get("question_id") or chosen.get("id"),
        "answer": chosen["answer"].strip(),
        "cycle": expected_cycle,
    }


def _unit(state: dict, unit_id: str) -> dict:
    for unit in state.get("queue", []):
        if isinstance(unit, dict) and unit.get("id") == unit_id:
            return unit
    raise ReviewError("review_unit", f"unidade {unit_id} não pertence à fila do run")


def _is_android(unit: dict) -> bool:
    return str(unit.get("platform") or "").strip().lower() == "android"


def final_rounds_consumed(delivery, *, before: str | None = None) -> int:
    """Rodadas de correção que a revisão final já consumiu em `delivery.reviews`.

    Mede como o modo `budget`: tentativa cancelada/falha ou reavaliação da mesma rodada não
    soma. `before` ignora a revisão indicada e as posteriores (ela vira rodada estruturada).
    """
    if not isinstance(delivery, dict):
        return 0
    imported = delivery.get("budget_import") or {}
    current = 1
    if imported.get("source") == "legacy":
        current = max(1, int(imported.get("legacy_review_round") or 0))
    consumed = 0
    for review in delivery.get("reviews") or []:
        if not isinstance(review, dict):
            continue
        if before and review.get("id") == before:
            break
        current = max(current, int(review.get("correction_round") or 0))
        if review.get("status") == "completed":
            consumed = current
    return consumed


def _final_delivery(unit: dict, review_key: str):
    """Delivery que guarda as revisões da chave `<ID>#final[@<integração>]` (ou None)."""
    base = f"{unit.get('id')}#final"
    delivery = unit.get("delivery") if isinstance(unit.get("delivery"), dict) else {}
    if review_key == base:
        return delivery
    if review_key.startswith(base + "@"):
        return (delivery.get("integration") or {}).get("validation")
    return None


def _entry(
    state: dict,
    unit_id: str,
    now: str,
    *,
    key: str | None = None,
    legacy_rounds: int | None = None,
    meta: dict | None = None,
    before_review: str | None = None,
):
    unit = _unit(state, unit_id)
    review_key = key or unit_id
    reviews = state.setdefault("reviews", {})
    if not isinstance(reviews, dict):
        raise ReviewError("review_state", "state.reviews deve ser objeto")
    entry = reviews.get(review_key)
    if not isinstance(entry, dict):
        if legacy_rounds is None:
            final_delivery = _final_delivery(unit, review_key)
            if final_delivery is not None:
                # Revisões feitas antes de a chave existir (ex.: em `budget`) contam no teto.
                legacy = final_rounds_consumed(final_delivery, before=before_review)
            elif _is_android(unit) or review_key != unit_id:
                legacy = 0
            else:
                legacy = (unit.get("rounds") or {}).get("review", 0)
        else:
            legacy = legacy_rounds
        if isinstance(legacy, bool) or not isinstance(legacy, int) or legacy < 0:
            legacy = 0
        entry = {
            "unit": unit_id,
            "key": review_key,
            "cycles": [
                {
                    "cycle": 1,
                    "opened_at": now,
                    "legacy_rounds": legacy,
                    "rounds": [],
                    "diagnosis": None,
                    "fingerprint": None,
                    "breakers": [],
                    "convergence_tickets": [],
                    "convergence_warnings": [],
                }
            ],
            "diagnoses": [],
        }
        if meta:
            entry.update(meta)
        reviews[review_key] = entry
    if not isinstance(entry.get("cycles"), list) or not entry["cycles"]:
        entry["cycles"] = [
            {
                "cycle": 1,
                "opened_at": now,
                "legacy_rounds": 0,
                "rounds": [],
                "diagnosis": None,
                "fingerprint": None,
                "breakers": [],
                "convergence_tickets": [],
                "convergence_warnings": [],
            }
        ]
    if not isinstance(entry.get("diagnoses"), list):
        entry["diagnoses"] = []
    return unit, entry


def _cycle(entry: dict) -> dict:
    return entry["cycles"][-1]


def _used(cycle: dict) -> int:
    return int(cycle.get("legacy_rounds") or 0) + len(cycle.get("rounds") or [])


def _find_round(cycle: dict, round_no: int) -> dict | None:
    return next(
        (item for item in cycle.get("rounds", []) if item.get("round") == round_no),
        None,
    )


def _open_round(cycle: dict):
    return next(
        (
            item
            for item in cycle.get("rounds", [])
            if item.get("status") in {"reserved", "bound"}
        ),
        None,
    )


def _plan_round(cycle: dict, budget: int, extra: bool, approval: str, evidence: dict):
    used = _used(cycle)
    if used < budget:
        if approval:
            raise ReviewError(
                "review_scope",
                "aprovação do autor só vale para a rodada extra depois do orçamento",
            )
        return used + 1, False, approval
    if used == budget and extra:
        if not approval:
            raise ReviewError(
                "review_approval_required",
                f"a rodada {used + 1} é a rodada extra do orçamento ({budget} + 1) e "
                "exige --author-approved com a aprovação literal do autor",
                evidence={**evidence, "requires_author_approval": True},
            )
        return used + 1, True, approval
    suffix = " + extra com autor" if extra else ""
    raise ReviewError(
        "review_limit",
        f"orçamento de revisão esgotado ({budget}{suffix}); novo ciclo exige "
        "resume com diagnóstico estruturado",
        evidence=evidence,
    )


STRUCTURAL_OPTIONS = (
    "1. Reimplementar em branch nova a partir da base, com o diagnóstico no briefing "
    "(recomendado; tentativa anterior preservada intacta na branch antiga)",
    "2. Reimplementar a partir de um SHA da própria unidade (ancestral do HEAD e posterior à base)",
    "3. Seguir corrigindo (converte em LOCAL; vale como uma rodada de auditoria completa)",
    "4. Ajustar a unidade/critério e voltar ao pré-voo",
)


def profile_has_arbiter(state: dict) -> bool:
    profile = state.get("profile") if isinstance(state, dict) else None
    roles = profile.get("roles") if isinstance(profile, dict) else None
    if not isinstance(roles, dict):
        return False
    return any(isinstance(roles.get(name), dict) for name in ("arbiter", "arbiter_risk"))


def structural_waiting(
    unit_key: str,
    cycle: dict | None,
    *,
    breaker: dict | None = None,
    question: str | None = None,
    diagnosis=None,
    now: str | None = None,
    extra=None,
) -> dict:
    diagnosis_text = (
        json.dumps(diagnosis, ensure_ascii=False) if diagnosis is not None else "sem diagnóstico"
    )
    text = question or (
        f"Disjuntor estrutural aberto em {unit_key} (ciclo "
        f"{(cycle or {}).get('cycle')}). Decida explicitamente: LOCAL (fechar e liberar +1 rodada "
        f"de auditoria completa), ESTRUTURAL (reimplementar em novo ciclo; exige "
        f"--diagnosis-file no resume) ou ABORT. Diagnóstico: {diagnosis_text}. Opções: "
        + "; ".join(STRUCTURAL_OPTIONS)
        + ". Nada de reset --hard, force-push ou troca automática de modelo."
    )
    waiting = {
        "reason": "structural",
        "questions": [text],
        "checklist": [],
        "options": list(STRUCTURAL_OPTIONS),
        "unit": unit_key,
        "cycle": (cycle or {}).get("cycle"),
        "breaker_id": breaker.get("id") if isinstance(breaker, dict) else None,
        "since": now,
    }
    if diagnosis is not None:
        waiting["diagnosis"] = diagnosis
    if extra:
        waiting.update(extra)
    return waiting


def _actual_head_for_unit(state: dict, unit_id: str, worktree: str | None = None):
    unit = None
    for item in state.get("queue", []):
        if isinstance(item, dict) and item.get("id") == unit_id:
            unit = item
            break
    wt = worktree or ((unit or {}).get("worktree"))
    if not isinstance(wt, str) or not wt.strip() or not Path(wt).is_dir():
        return None
    proc = _git_proc(wt, "rev-parse", "HEAD")
    if proc is None or proc.returncode != 0:
        return None
    value = (proc.stdout or "").strip()
    return value or None


def _mark_head_drift(breaker: dict, actual_head: str | None, now: str) -> bool:
    if not isinstance(breaker, dict):
        return False
    recorded = breaker.get("head_sha")
    if not actual_head or not recorded:
        return bool(breaker.get("head_drifted"))
    if actual_head != recorded:
        if not breaker.get("head_drifted"):
            breaker["head_drifted"] = True
            breaker["head_drifted_at"] = now
            breaker["head_at_drift"] = actual_head
        return True
    return bool(breaker.get("head_drifted"))


def _local_grant_for(cycle: dict, round_no: int):
    grants = cycle.get("local_grants") if isinstance(cycle, dict) else None
    if not isinstance(grants, list):
        return None
    for grant in grants:
        if (
            isinstance(grant, dict)
            and grant.get("round") == round_no
            and not grant.get("used")
        ):
            return grant
    return None


def _valid_convergence_ticket(cycle: dict, next_round: int, head: str | None):
    if not head:
        return None
    tickets = cycle.get("convergence_tickets") if isinstance(cycle, dict) else None
    if not isinstance(tickets, list):
        return None
    used = _used(cycle)
    for ticket in reversed(tickets):
        if not isinstance(ticket, dict):
            continue
        if ticket.get("converge") is not True or ticket.get("head_sha") != head:
            continue
        if ticket.get("next_round") == next_round:
            return ticket
        if ticket.get("next_round") is None and ticket.get("round") == used:
            return ticket
    return None


def _plan_round_convergence(
    state: dict,
    unit_id: str,
    entry: dict,
    cycle: dict,
    config,
    settings: dict,
    now: str,
    *,
    key: str,
    author_approval,
    head_sha,
    mutate: bool,
) -> dict:
    review_key = key or unit_id
    budget = settings["budget"]
    extra = settings["extra_with_author"]
    hard_cap = settings["hard_cap"]
    total_cap = settings["total_cap"]
    used = _used(cycle)
    next_round = used + 1
    total_used = sum(_used(item) for item in entry.get("cycles", []) if isinstance(item, dict))
    evidence = {
        "budget": budget,
        "extra_with_author": extra,
        "used": used,
        "cycle": cycle["cycle"],
        "review_mode": "convergence",
        "review_hard_cap": hard_cap,
        "review_total_cap": total_cap,
        "total_used_key": total_used,
    }
    if next_round > hard_cap or total_used >= total_cap:
        raise ReviewError(
            "review_limit",
            f"teto de revisão esgotado em convergence (rodada {next_round} > hard_cap "
            f"{hard_cap} ou chave {total_used + 1} > total_cap {total_cap}); novo ciclo "
            "exige resume com diagnóstico estruturado",
            evidence=evidence,
        )
    approval = (author_approval or "").strip()
    actual_head = head_sha or _actual_head_for_unit(state, unit_id)
    arbiter = profile_has_arbiter(state)
    open_breakers_list = open_breakers(cycle)
    if open_breakers_list:
        breaker = open_breakers_list[-1]
        drifted = _mark_head_drift(breaker, actual_head, now)
        if drifted and not mutate:
            breaker = dict(breaker)
            breaker["head_drifted"] = True
        signals = ",".join(breaker.get("signals") or [])
        if drifted:
            waiting = structural_waiting(
                review_key,
                cycle,
                breaker=breaker,
                now=now,
                question=(
                    f"Disjuntor {breaker.get('id')} aberto em {review_key} e o HEAD andou "
                    f"desde {breaker.get('head_sha')}: fechamento exige decisão do autor "
                    "(LOCAL | ESTRUTURAL | ABORT); árbitro LOCAL não fecha. Opções: "
                    + "; ".join(STRUCTURAL_OPTIONS)
                ),
                extra={"head_drifted": True},
            )
            raise ReviewError(
                "review_breaker_open",
                f"{review_key}: disjuntor aberto ({signals}) e HEAD andou; aguardando decisão "
                "do autor",
                waiting_structural=True,
                waiting=waiting,
                breaker_id=breaker.get("id"),
                head_drifted=True,
                persist_state=True,
            )
        if not arbiter:
            waiting = structural_waiting(
                review_key, cycle, breaker=breaker, now=now
            )
            raise ReviewError(
                "review_breaker_open",
                f"{review_key}: disjuntor aberto ({signals}) sem árbitro no perfil; "
                "aguardando decisão do autor",
                waiting_structural=True,
                waiting=waiting,
                breaker_id=breaker.get("id"),
                persist_state=True,
            )
        raise ReviewError(
            "review_breaker_open",
            f"{review_key}: disjuntor aberto ({signals}); rode a revisão estrutural "
            "(arbiter_structural) e registre o veredito LOCAL|ESTRUTURAL|AUTOR antes de "
            "reservar a rodada",
            structural_review=True,
            breaker_id=breaker.get("id"),
            persist_state=True,
        )

    grant = _local_grant_for(cycle, next_round)
    if grant is not None:
        return {
            "round": next_round,
            "extra_author": False,
            "author_approval": None,
            "question_id": None,
            "released_by_local": True,
            "forced_audit_mode": "full",
            "grant": grant,
            "released_by_convergence": False,
            "convergence_ticket_id": None,
            "review_mode": "convergence",
        }

    if next_round <= budget:
        if approval:
            raise ReviewError(
                "review_scope",
                "aprovação do autor só vale para rodada além do orçamento",
            )
        return {
            "round": next_round,
            "extra_author": False,
            "author_approval": None,
            "question_id": None,
            "released_by_local": False,
            "forced_audit_mode": None,
            "grant": None,
            "released_by_convergence": False,
            "convergence_ticket_id": None,
            "review_mode": "convergence",
        }

    if not arbiter:
        if extra:
            if not approval:
                raise ReviewError(
                    "review_approval_required",
                    f"a rodada {next_round} de {review_key} está além do orçamento ({budget}) "
                    "e exige pergunta dedicada review_extra respondida via resume "
                    "(--author-approved com o texto literal da resposta)",
                    evidence={**evidence, "requires_author_approval": True},
                )
            validated = validate_extra_approval(
                state,
                unit_id,
                next_round,
                approval,
                key=review_key,
                cycle=cycle["cycle"],
            )
            return {
                "round": next_round,
                "extra_author": True,
                "author_approval": approval,
                "question_id": validated["question_id"],
                "released_by_local": False,
                "forced_audit_mode": None,
                "grant": None,
                "released_by_convergence": False,
                "convergence_ticket_id": None,
                "review_mode": "convergence",
            }
        raise ReviewError(
            "review_limit",
            f"orçamento de revisão esgotado ({budget} sem extra); rodada {next_round} "
            "não é permitida",
            evidence=evidence,
        )

    ticket = _valid_convergence_ticket(cycle, next_round, actual_head)
    if (
        ticket is None
        and mutate
        and not any(
            item.get("round") == next_round
            and any(sig == "B4" for sig in item.get("signals") or [])
            for item in cycle.get("breakers") or []
            if isinstance(item, dict)
        )
    ):
        record_breaker_signal(
            state,
            unit_id,
            config,
            "B4",
            next_round,
            now,
            key=key,
            head_sha=actual_head,
            detail=(
                f"rodada {next_round} além do orçamento sem convergência válida para o "
                f"HEAD {str(actual_head or '?')[:12]}"
            ),
        )
    if ticket is not None:
        if approval:
            raise ReviewError(
                "review_scope",
                "rodada liberada por convergência não usa --author-approved",
            )
        return {
            "round": next_round,
            "extra_author": False,
            "author_approval": None,
            "question_id": None,
            "released_by_local": False,
            "forced_audit_mode": None,
            "grant": None,
            "released_by_convergence": True,
            "convergence_ticket_id": ticket.get("ticket_id"),
            "review_mode": "convergence",
        }
    open_now = open_breakers(cycle)
    breaker = open_now[-1] if open_now else None
    raise ReviewError(
        "review_breaker_open",
        f"{review_key}: rodada {next_round} além do orçamento sem ticket de convergência "
        f"válido para o HEAD {str(actual_head or '?')[:12]}; B4 aberto — revisão estrutural "
        "necessária",
        structural_review=True,
        signal="B4",
        breaker_id=breaker.get("id") if isinstance(breaker, dict) else None,
        persist_state=mutate,
        convergence_ticket=None,
    )


def _plan_round_dispatch(
    state,
    unit_id,
    entry,
    cycle,
    config,
    now,
    *,
    key,
    author_approval,
    head_sha,
    mutate,
):
    settings = review_settings(config)
    if settings["mode"] == "convergence":
        return _plan_round_convergence(
            state,
            unit_id,
            entry,
            cycle,
            config,
            settings,
            now,
            key=key,
            author_approval=author_approval,
            head_sha=head_sha,
            mutate=mutate,
        )
    budget = settings["budget"]
    extra = settings["extra_with_author"]
    approval = (author_approval or "").strip()
    used = _used(cycle)
    evidence = {
        "budget": budget,
        "extra_with_author": extra,
        "used": used,
        "cycle": cycle["cycle"],
    }
    round_no, extra_author, approval = _plan_round(
        cycle, budget, extra, approval, evidence
    )
    question_id = None
    if extra_author:
        validated = validate_extra_approval(
            state,
            unit_id,
            round_no,
            approval,
            key=key or unit_id,
            cycle=cycle["cycle"],
        )
        question_id = validated["question_id"]
    return {
        "round": round_no,
        "extra_author": extra_author,
        "author_approval": approval if extra_author else None,
        "question_id": question_id,
        "released_by_local": False,
        "forced_audit_mode": None,
        "grant": None,
        "released_by_convergence": False,
        "convergence_ticket_id": None,
        "review_mode": settings["mode"],
    }


def precheck(
    state: dict,
    unit_id: str,
    config,
    now: str,
    *,
    key: str | None = None,
    legacy_rounds: int | None = None,
    author_approval=None,
    meta: dict | None = None,
) -> dict:
    """Confere se a próxima rodada seria permitida sem reservá-la."""
    _, entry = _entry(
        state, unit_id, now, key=key, legacy_rounds=legacy_rounds, meta=meta
    )
    settings = review_settings(config)
    cycle = _cycle(entry)
    open_round = _open_round(cycle)
    if open_round:
        raise ReviewError(
            "review_open",
            f"rodada {open_round['round']} ainda aberta (status {open_round['status']}); "
            "conclua ou cancele antes de reservar outra",
        )
    used = _used(cycle)
    review_key = key or unit_id
    plan = _plan_round_dispatch(
        state,
        unit_id,
        entry,
        cycle,
        config,
        now,
        key=review_key,
        author_approval=author_approval,
        head_sha=None,
        mutate=False,
    )
    return {
        "unit": unit_id,
        "key": review_key,
        "cycle": cycle["cycle"],
        "round": plan["round"],
        "budget": settings["budget"],
        "extra_with_author": settings["extra_with_author"],
        "used": used,
        "extra_author_round": plan["extra_author"],
        "author_approval": plan["author_approval"],
        "author_approval_question_id": plan["question_id"],
        "released_by_local": plan["released_by_local"],
        "forced_audit_mode": plan["forced_audit_mode"],
        "released_by_convergence": plan["released_by_convergence"],
        "convergence_ticket_id": plan["convergence_ticket_id"],
        "review_mode": plan["review_mode"],
    }


def begin(
    state: dict,
    unit_id: str,
    config,
    now: str,
    author_approval=None,
    *,
    key: str | None = None,
    legacy_rounds: int | None = None,
    meta: dict | None = None,
    head_sha: str | None = None,
) -> dict:
    """Reserva a próxima rodada antes do lançamento do revisor."""
    unit, entry = _entry(
        state, unit_id, now, key=key, legacy_rounds=legacy_rounds, meta=meta
    )
    review_key = key or unit_id
    settings = review_settings(config)
    cycle = _cycle(entry)
    open_round = _open_round(cycle)
    if open_round:
        raise ReviewError(
            "review_open",
            f"rodada {open_round['round']} ainda aberta (status {open_round['status']}); "
            "conclua ou cancele antes de reservar outra",
        )
    used = _used(cycle)
    plan = _plan_round_dispatch(
        state,
        unit_id,
        entry,
        cycle,
        config,
        now,
        key=review_key,
        author_approval=author_approval,
        head_sha=head_sha,
        mutate=True,
    )
    round_no = plan["round"]
    extra_author = plan["extra_author"]
    approval = plan["author_approval"]
    question_id = plan["question_id"]
    grant = plan.get("grant")
    if isinstance(grant, dict):
        grant["used"] = True
        grant["used_at"] = now
        grant["round_used"] = round_no
    record = {
        "round": round_no,
        "cycle": cycle["cycle"],
        "status": "reserved",
        "reserved_at": now,
        "head_sha": str(head_sha).strip() if isinstance(head_sha, str) and head_sha.strip() else None,
        "reviewer_id": None,
        "bound_at": None,
        "report_sha256": None,
        "report": None,
        "result": None,
        "completed_at": None,
        "extra_author": extra_author,
        "author_approval": approval if extra_author else None,
        "author_approval_question_id": question_id,
        "question_id": question_id,
        "released_by_local": bool(plan.get("released_by_local")),
        "forced_audit_mode": plan.get("forced_audit_mode"),
        "released_by_convergence": bool(plan.get("released_by_convergence")),
        "convergence_ticket_id": plan.get("convergence_ticket_id"),
        "review_mode": settings["mode"],
    }
    cycle.setdefault("rounds", []).append(record)
    # O contador legado da unidade só vale para a revisão regular não Android; etapas
    # de bug mantêm contadores próprios e a unidade Android usa só state["reviews"].
    if review_key == unit_id and not _is_android(unit):
        rounds = unit.setdefault("rounds", {})
        if not isinstance(rounds, dict):
            rounds = {"review": 0, "fix": 0}
            unit["rounds"] = rounds
        previous = rounds.get("review", 0)
        if isinstance(previous, bool) or not isinstance(previous, int) or previous < 0:
            previous = 0
        rounds["review"] = previous + 1
    return {
        "unit": unit_id,
        "key": review_key,
        "cycle": cycle["cycle"],
        "round": round_no,
        "budget": settings["budget"],
        "extra_with_author": settings["extra_with_author"],
        "used": used + 1,
        "extra_author_round": extra_author,
        "author_approval_question_id": question_id,
        "released_by_local": bool(plan.get("released_by_local")),
        "forced_audit_mode": plan.get("forced_audit_mode"),
        "released_by_convergence": bool(plan.get("released_by_convergence")),
        "convergence_ticket_id": plan.get("convergence_ticket_id"),
        "review_mode": settings["mode"],
    }


def bind(
    state: dict,
    unit_id: str,
    round_no: int,
    reviewer_id: str,
    now: str,
    *,
    key: str | None = None,
) -> dict:
    """Exige um revisor novo para a rodada reservada."""
    _, entry = _entry(state, unit_id, now, key=key)
    reviewer = str(reviewer_id or "").strip()
    if not reviewer:
        raise ReviewError("review_bind", "informe --reviewer-id não vazio")
    cycle = _cycle(entry)
    record = _find_round(cycle, round_no)
    if record is None:
        raise ReviewError(
            "review_round",
            f"rodada {round_no} não reservada no ciclo {cycle['cycle']}",
        )
    if record.get("status") != "reserved":
        raise ReviewError(
            "review_bind",
            f"rodada {round_no} já está {record.get('status')}; reserve outra rodada",
        )
    for past_cycle in entry.get("cycles", []):
        for past in past_cycle.get("rounds", []):
            if past.get("reviewer_id") == reviewer:
                raise ReviewError(
                    "reviewer_reused",
                    f"revisor {reviewer!r} já atuou nesta unidade (ciclo "
                    f"{past_cycle.get('cycle')}, rodada {past.get('round')}); use um revisor novo",
                    reviewer_id=reviewer,
                )
    record.update(reviewer_id=reviewer, status="bound", bound_at=now)
    return {
        "unit": unit_id,
        "key": key or unit_id,
        "cycle": cycle["cycle"],
        "round": round_no,
        "reviewer_id": reviewer,
        "status": "bound",
    }


def complete(
    state: dict,
    unit_id: str,
    round_no: int,
    report_path,
    result: str,
    now: str,
    *,
    key: str | None = None,
) -> dict:
    """Guarda SHA-256 e resultado imutável da rodada."""
    if result not in RESULTS:
        raise ReviewError(
            "review_result",
            f"resultado inválido: {result!r} (esperado: {', '.join(RESULTS)})",
        )
    path = Path(report_path).expanduser()
    if not path.is_file():
        raise ReviewError("review_report", f"relatório inexistente: {path}")
    data = path.read_bytes()
    if not data.strip():
        raise ReviewError("review_report", f"relatório vazio: {path}")
    digest = hashlib.sha256(data).hexdigest()
    _, entry = _entry(state, unit_id, now, key=key)
    cycle = _cycle(entry)
    record = _find_round(cycle, round_no)
    if record is None:
        raise ReviewError(
            "review_round",
            f"rodada {round_no} não reservada no ciclo {cycle['cycle']}",
        )
    if record.get("status") == "completed":
        if record.get("result") == result and record.get("report_sha256") == digest:
            return {
                "unit": unit_id,
                "key": key or unit_id,
                "cycle": cycle["cycle"],
                "round": round_no,
                "result": result,
                "report_sha256": digest,
                "already_completed": True,
            }
        raise ReviewError(
            "review_immutable",
            f"resultado da rodada {round_no} já registrado como "
            f"{record.get('result')!r} ({record.get('report_sha256')}); é imutável",
        )
    if record.get("status") != "bound":
        raise ReviewError(
            "review_complete",
            f"rodada {round_no} sem revisor vinculado; use review-bind antes de concluir",
        )
    record.update(
        result=result,
        report_sha256=digest,
        report=str(path.resolve()),
        status="completed",
        completed_at=now,
    )
    return {
        "unit": unit_id,
        "key": key or unit_id,
        "cycle": cycle["cycle"],
        "round": round_no,
        "result": result,
        "report_sha256": digest,
        "already_completed": False,
    }


def cancel(
    state: dict,
    unit_id: str,
    round_no: int,
    now: str,
    *,
    key: str | None = None,
    reason: str | None = None,
) -> dict:
    """Cancela rodada reservada/vinculada.

    Reserva ainda sem revisor não consome orçamento (refund); rodada já vinculada
    consome normalmente, pois o revisor foi lançado/pago.
    """
    unit, entry = _entry(state, unit_id, now, key=key)
    review_key = key or unit_id
    cycle = _cycle(entry)
    record = _find_round(cycle, round_no)
    if record is None:
        raise ReviewError(
            "review_round",
            f"rodada {round_no} não reservada no ciclo {cycle['cycle']}",
        )
    status = record.get("status")
    if status not in {"reserved", "bound"}:
        raise ReviewError(
            "review_cancel",
            f"rodada {round_no} está {status!r}; só reservada ou vinculada pode ser cancelada",
        )
    reason_text = str(reason or "").strip() or "cancelada pelo orquestrador"
    consumed = bool(record.get("reviewer_id")) or status == "bound"
    if not consumed:
        cycle["rounds"] = [item for item in cycle.get("rounds", []) if item is not record]
        cycle.setdefault("cancelled", []).append(
            {
                "round": round_no,
                "cycle": cycle["cycle"],
                "status": "cancelled",
                "reviewer_id": None,
                "cancelled_at": now,
                "reason": reason_text,
                "consumed": False,
            }
        )
        if review_key == unit_id and not _is_android(unit):
            rounds = unit.get("rounds")
            if isinstance(rounds, dict):
                previous = rounds.get("review", 0)
                if (
                    not isinstance(previous, bool)
                    and isinstance(previous, int)
                    and previous > 0
                ):
                    rounds["review"] = previous - 1
    else:
        record.update(
            status="cancelled",
            cancelled_at=now,
            cancel_reason=reason_text,
            consumed_budget=True,
        )
    return {
        "unit": unit_id,
        "key": review_key,
        "cycle": cycle["cycle"],
        "round": round_no,
        "status": "cancelled",
        "reviewer_id": record.get("reviewer_id") if consumed else None,
        "consumed": consumed,
        "refunded": not consumed,
        "reason": reason_text,
    }


def require_reserved(
    state: dict,
    unit_id: str,
    round_no: int,
    *,
    key: str | None = None,
    now: str | None = None,
    pid: int | None = None,
    runner: str | None = None,
    mark: bool = True,
) -> dict:
    """Confere a reserva e, por padrão, registra `launched_at` na rodada.

    Uma mesma rodada não pode ser lançada duas vezes antes do bind; para relançar é
    preciso `review-cancel` (reserva ainda sem vínculo) e novo `review-begin`.
    """
    review_key = key or unit_id
    reviews = state.get("reviews") if isinstance(state, dict) else None
    entry = reviews.get(review_key) if isinstance(reviews, dict) else None
    if not isinstance(entry, dict):
        raise ReviewError(
            "review_reservation",
            f"{review_key}: nenhuma rodada reservada; rode `review-begin --unit {unit_id}` "
            "antes de lançar o revisor",
        )
    cycles = entry.get("cycles")
    if not isinstance(cycles, list) or not cycles:
        raise ReviewError(
            "review_reservation",
            f"{review_key}: revisão sem ciclo; rode review-begin antes de lançar o revisor",
        )
    cycle = cycles[-1]
    record = _find_round(cycle, round_no)
    if record is None:
        raise ReviewError(
            "review_reservation",
            f"{review_key}: rodada {round_no} não reservada no ciclo {cycle.get('cycle')}; "
            f"rode `review-begin --unit {unit_id}` antes de lançar o revisor",
        )
    if record.get("status") != "reserved" or record.get("reviewer_id"):
        raise ReviewError(
            "review_reservation",
            f"{review_key}: rodada {round_no} está {record.get('status')!r}; "
            "só uma rodada reservada e ainda sem revisor é vinculável",
        )
    if record.get("launched_at"):
        raise ReviewError(
            "review_relaunch",
            f"{review_key}: rodada {round_no} já foi lançada em {record['launched_at']}"
            + (
                f" (pid {record.get('launch_pid')})"
                if record.get("launch_pid") is not None
                else ""
            )
            + "; para relançar use `review-cancel` e novo `review-begin`",
        )
    launched_at = None
    if mark:
        launched_at = now or datetime.now().astimezone().isoformat(
            timespec="seconds"
        )
        record["launched_at"] = launched_at
        if pid is not None:
            record["launch_pid"] = pid
        if runner:
            record["launch_runner"] = runner
    return {
        "unit": unit_id,
        "key": review_key,
        "cycle": cycle.get("cycle"),
        "round": round_no,
        "launched_at": launched_at,
    }


def _nonempty_evidence(value) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return False


def validate_diagnosis(diagnosis, expected_unit: str | None = None):
    if not isinstance(diagnosis, dict):
        raise ReviewError(
            "review_diagnosis",
            "diagnóstico deve ser objeto JSON com unit, cause, corrective_action e evidence",
        )
    normalized = dict(diagnosis)
    for key in ("unit", "cause", "corrective_action"):
        value = diagnosis.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ReviewError(
                "review_diagnosis", f"diagnóstico exige '{key}' como texto não vazio"
            )
        normalized[key] = value.strip()
    if not _nonempty_evidence(diagnosis.get("evidence")):
        raise ReviewError(
            "review_diagnosis",
            "diagnóstico exige 'evidence' JSON não vazio (texto, objeto ou lista)",
        )
    if isinstance(normalized.get("evidence"), str):
        normalized["evidence"] = normalized["evidence"].strip()
    if expected_unit is not None and normalized["unit"] != expected_unit:
        raise ReviewError(
            "review_diagnosis",
            f"diagnóstico.unit {normalized['unit']!r} difere da unidade em erro "
            f"{expected_unit!r}",
        )
    # O objeto inteiro (inclusive chaves extras e evidence estruturada) entra no
    # fingerprint: diagnósticos diferentes não podem colidir como repetidos.
    canonical = json.dumps(
        normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return normalized, fingerprint


def apply_diagnosis(
    state: dict,
    unit_id: str,
    diagnosis,
    now: str,
    *,
    key: str | None = None,
    legacy_rounds: int | None = None,
    meta: dict | None = None,
) -> dict:
    """Valida o diagnóstico e abre um novo ciclo, recusando fingerprint repetido."""
    _, entry = _entry(
        state, unit_id, now, key=key, legacy_rounds=legacy_rounds, meta=meta
    )
    review_key = key or unit_id
    normalized, fingerprint = validate_diagnosis(diagnosis, expected_unit=review_key)
    if fingerprint in entry.get("diagnoses", []):
        raise ReviewError(
            "diagnosis_repeated",
            "diagnóstico repetido: o mesmo fingerprint já foi usado nesta unidade",
            fingerprint=fingerprint,
        )
    entry["diagnoses"].append(fingerprint)
    new_cycle = {
        "cycle": len(entry["cycles"]) + 1,
        "opened_at": now,
        "legacy_rounds": 0,
        "rounds": [],
        "diagnosis": normalized,
        "fingerprint": fingerprint,
        "breakers": [],
        "convergence_tickets": [],
        "convergence_warnings": [],
    }
    entry["cycles"].append(new_cycle)
    return {
        "unit": review_key,
        "key": review_key,
        "cycle": new_cycle["cycle"],
        "fingerprint": fingerprint,
        "diagnosis": normalized,
    }


# ---------------------------------------------------------------- convergência e disjuntores


def _git_proc(worktree, *args):
    try:
        return subprocess.run(
            ["git", "-C", str(worktree), *args],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _completed_rounds(cycle: dict) -> list[dict]:
    return sorted(
        (
            item
            for item in (cycle or {}).get("rounds") or []
            if isinstance(item, dict)
            and item.get("status") == "completed"
            and isinstance(item.get("round"), int)
            and not isinstance(item.get("round"), bool)
        ),
        key=lambda item: item["round"],
    )


def _validate_round_data(record: dict, label: str):
    """Confere os dados mínimos de uma rodada para convergência (fail closed -> motivo)."""
    if not isinstance(record, dict):
        return "record_missing"
    if not isinstance(record.get("findings_structured"), list):
        return f"{label}_missing_findings_structured"
    for item in record["findings_structured"]:
        if not isinstance(item, dict):
            return f"{label}_invalid_findings_structured"
    if record.get("audit_mode") not in ("full", "narrow"):
        return f"{label}_missing_audit_mode"
    head = record.get("head_sha")
    if not isinstance(head, str) or not head.strip():
        return f"{label}_missing_head_sha"
    return None


def _diff_stats(worktree, base: str, head: str, config) -> dict:
    proc = _git_proc(worktree, "diff", "--numstat", f"{base}..{head}")
    if proc is None or proc.returncode != 0:
        detail = ""
        if proc is not None:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            detail = detail[-1] if detail else ""
        raise ReviewError(
            "converge_git",
            f"git diff --numstat {base}..{head} falhou"
            + (f": {detail}" if detail else ""),
        )
    entries = []
    files = []
    for line in (proc.stdout or "").splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) != 3:
            raise ReviewError("converge_git", f"linha numstat inválida: {line!r}")
        added, deleted, path = parts
        try:
            add_n = 0 if added == "-" else int(added)
            del_n = 0 if deleted == "-" else int(deleted)
        except ValueError as exc:
            raise ReviewError("converge_git", f"numstat não numérico: {line!r}") from exc
        entries.append({"path": path, "insertions": add_n, "deletions": del_n})
        files.append(path)
    verify = (config or {}).get("verify") or {}
    docs_globs = verify.get("docs_globs")
    if docs_globs is None:
        import sk_config

        docs_globs = list(sk_config.DEFAULT_VERIFY_DOCS_GLOBS)
    code_extensions = verify.get("code_extensions")
    if code_extensions is None:
        import sk_config

        code_extensions = list(sk_config.DEFAULT_VERIFY_CODE_EXTENSIONS)
    code_basenames = verify.get("code_basenames")
    if code_basenames is None:
        import sk_config

        code_basenames = list(sk_config.DEFAULT_VERIFY_CODE_BASENAMES)
    classified = sk_scope.classify_files(
        files, docs_globs, code_extensions, code_basenames
    )
    code_set = set(classified["code_files"])

    def bucket(is_code):
        picked = [item for item in entries if (item["path"] in code_set) == is_code]
        return {
            "files": sorted(item["path"] for item in picked),
            "insertions": sum(item["insertions"] for item in picked),
            "deletions": sum(item["deletions"] for item in picked),
        }

    return {
        "base_sha": base,
        "head_sha": head,
        "docs": bucket(False),
        "code": bucket(True),
    }


def converge(
    state: dict,
    unit_id: str,
    config,
    now: str,
    *,
    key: str | None = None,
    worktree: str | None = None,
    head_sha: str | None = None,
) -> dict:
    """Avalia convergência e grava ticket protegido em `cycles[].convergence_tickets`."""
    review_key = key or unit_id
    unit = _unit(state, unit_id)
    settings = review_settings(config)
    entry = (state.get("reviews") or {}).get(review_key)
    cycle = None
    if isinstance(entry, dict):
        cycles = entry.get("cycles") or []
        if cycles and isinstance(cycles[-1], dict):
            cycle = cycles[-1]
    result = {
        "unit": unit_id,
        "key": review_key,
        "cycle": cycle.get("cycle") if isinstance(cycle, dict) else None,
        "round": None,
        "next_round": None,
        "head_sha": None,
        "converge": False,
        "reasons": [],
        "checks": {"C1": False, "C2": False, "C3": False},
        "counts": None,
        "reference": None,
        "scope_transition": False,
        "naive_would_open_b4": False,
        "informatives": {},
        "review_mode": settings["mode"],
    }

    def finish(result_obj):
        if isinstance(cycle, dict):
            tickets = cycle.setdefault("convergence_tickets", [])
            if not isinstance(tickets, list):
                tickets = []
                cycle["convergence_tickets"] = tickets
            seed = json.dumps(
                {
                    "unit": unit_id,
                    "key": review_key,
                    "cycle": cycle.get("cycle"),
                    "round": result_obj.get("round"),
                    "next_round": result_obj.get("next_round"),
                    "head_sha": result_obj.get("head_sha"),
                    "converge": bool(result_obj.get("converge")),
                    "index": len(tickets),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            ticket_id = "conv-" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
            ticket = {
                "ticket_id": ticket_id,
                "created_at": now,
                "unit": unit_id,
                "key": review_key,
                "cycle": result_obj.get("cycle"),
                "round": result_obj.get("round"),
                "next_round": result_obj.get("next_round"),
                "head_sha": result_obj.get("head_sha"),
                "converge": bool(result_obj.get("converge")),
                "reasons": list(result_obj.get("reasons") or []),
                "checks": dict(result_obj.get("checks") or {}),
                "counts": copy.deepcopy(result_obj.get("counts")),
                "reference": copy.deepcopy(result_obj.get("reference")),
                "scope_transition": bool(result_obj.get("scope_transition")),
                "naive_would_open_b4": bool(result_obj.get("naive_would_open_b4")),
                "informatives": copy.deepcopy(result_obj.get("informatives")),
                "review_mode": result_obj.get("review_mode"),
            }
            tickets.append(ticket)
            result_obj["ticket_id"] = ticket_id
        return result_obj

    def fail(reason):
        result["converge"] = False
        result["reasons"].append(reason)
        return finish(result)

    if not isinstance(entry, dict) or not isinstance(cycle, dict):
        return fail("no_reviews")
    completed = _completed_rounds(cycle)
    if len(completed) < 2:
        return fail("insufficient_rounds")
    current = completed[-1]
    previous = completed[-2]
    round_no = current["round"]
    result["round"] = round_no
    result["next_round"] = round_no + 1
    if previous["round"] != round_no - 1:
        return fail("missing_previous_round")
    for label, record in (("current", current), ("previous", previous)):
        problem = _validate_round_data(record, label)
        if problem:
            return fail(problem)
    worktree_path = worktree or (entry.get("worktree") if isinstance(entry, dict) else None) or unit.get("worktree")
    if not isinstance(worktree_path, str) or not worktree_path.strip():
        return fail("worktree_missing")
    if not Path(worktree_path).is_dir():
        return fail("worktree_unavailable")
    head_proc = _git_proc(worktree_path, "rev-parse", "HEAD")
    if head_proc is None or head_proc.returncode != 0:
        return fail("git_failed")
    actual_head = (head_proc.stdout or "").strip()
    if not actual_head:
        return fail("git_failed")
    if head_sha is not None and str(head_sha).strip() != actual_head:
        return fail("head_sha_mismatch")
    result["head_sha"] = actual_head

    findings_n = current["findings_structured"]
    counts_n = round_counts(findings_n, round_no)
    counts_prev = round_counts(previous["findings_structured"], previous["round"])
    result["counts"] = counts_n
    checks = result["checks"]
    reasons = result["reasons"]

    # C3: nenhum disjuntor aberto no ciclo.
    cycle_open = open_breakers(cycle)
    checks["C3"] = not cycle_open
    if cycle_open:
        reasons.append(
            "breaker_open:" + ",".join(
                ",".join(item.get("signals") or []) for item in cycle_open
            )
        )

    transition = (
        current["audit_mode"] == "full" and previous["audit_mode"] == "narrow"
    )
    result["scope_transition"] = transition
    naive_would_open = False
    if transition:
        last_full = next(
            (
                item
                for item in reversed(completed[:-1])
                if item.get("audit_mode") == "full"
                and not (item.get("round") == 1 and item.get("short_circuit") is True)
            ),
            None,
        )
        full_ok = True
        full_reference = None
        if last_full is not None:
            full_problem = _validate_round_data(last_full, "last_full")
            if full_problem:
                return fail(full_problem)
            counts_full = round_counts(
                last_full["findings_structured"], last_full["round"]
            )
            full_reference = {
                "round": last_full["round"],
                "head_sha": last_full["head_sha"],
                "counts": counts_full,
            }
            full_ok = (
                counts_n["blockers"] <= counts_full["blockers"]
                and counts_n["blockers"] + counts_n["majors"]
                < counts_full["blockers"] + counts_full["majors"]
            )
        diff_base_record = last_full
        if diff_base_record is None:
            diff_base_record = next(
                (
                    item
                    for item in reversed(completed[:-1])
                    if item.get("audit_mode") == "full"
                ),
                previous,
            )
        base_sha = str(diff_base_record.get("head_sha") or "").strip()
        if not base_sha:
            return fail("missing_diff_base_sha")
        touched_proc = _git_proc(
            worktree_path, "diff", "--name-only", f"{base_sha}..{actual_head}"
        )
        if touched_proc is None or touched_proc.returncode != 0:
            return fail("git_failed")
        touched = {
            line.strip()
            for line in (touched_proc.stdout or "").splitlines()
            if line.strip()
        }
        delta_findings = [
            item
            for item in findings_n
            if item.get("out_of_scope") is not True
            and (
                "nao_fechado" in (item.get("tags") or [])
                or item.get("file") in touched
            )
        ]
        counts_delta = round_counts(delta_findings, round_no)
        delta_c1 = (
            counts_delta["blockers"] <= counts_prev["blockers"]
            and counts_delta["blockers"] + counts_delta["majors"]
            < counts_prev["blockers"] + counts_prev["majors"]
        )
        delta_c2 = counts_delta["new"] <= counts_prev["new"]
        checks["C1"] = bool(full_ok and delta_c1)
        checks["C2"] = bool(delta_c2)
        if not full_ok and last_full is not None:
            reasons.append("C1_full_not_converging")
        if not delta_c1:
            reasons.append("C1_delta_not_converging")
        if not delta_c2:
            reasons.append("C2_delta_new_grew")
        naive_ok = (
            counts_n["blockers"] <= counts_prev["blockers"]
            and counts_n["blockers"] + counts_n["majors"]
            < counts_prev["blockers"] + counts_prev["majors"]
            and counts_n["new"] <= counts_prev["new"]
        )
        naive_would_open = bool(not naive_ok and checks["C1"] and checks["C2"])
        result["reference"] = {
            "kind": "scope_transition",
            "round": previous["round"],
            "previous_counts": counts_prev,
            "last_full": full_reference,
            "delta_counts": counts_delta,
            "touched_files": sorted(touched),
            "naive_counts": counts_n,
        }
    else:
        checks["C1"] = bool(
            counts_n["blockers"] <= counts_prev["blockers"]
            and counts_n["blockers"] + counts_n["majors"]
            < counts_prev["blockers"] + counts_prev["majors"]
        )
        checks["C2"] = bool(counts_n["new"] <= counts_prev["new"])
        if not checks["C1"]:
            reasons.append("C1_not_converging")
        if not checks["C2"]:
            reasons.append("C2_new_grew")
        result["reference"] = {
            "kind": "previous",
            "round": previous["round"],
            "counts": counts_prev,
            "audit_mode": previous["audit_mode"],
        }
    result["naive_would_open_b4"] = naive_would_open

    # Informativos (só registram; nunca bloqueiam).
    try:
        diff_stats = _diff_stats(
            worktree_path, current["head_sha"], actual_head, config
        )
    except ReviewError:
        return fail("git_failed")
    prev_files = {
        str(item.get("file"))
        for item in previous.get("findings_structured") or []
        if isinstance(item, dict) and item.get("file")
    }
    same_file = {}
    for item in findings_n:
        tags = item.get("tags") or []
        if ("novo" in tags or round_no == 1) and item.get("file") in prev_files:
            same_file.setdefault(str(item.get("file")), []).append(str(item.get("id")))
    informatives = {
        "diff": diff_stats,
        "same_file_new_findings": [
            {"file": file_value, "ids": ids}
            for file_value, ids in sorted(same_file.items())
        ],
        "minor_count": counts_n.get("minors", 0),
        "naive_would_open_b4": naive_would_open,
    }
    if transition:
        informatives["delta_counts"] = result["reference"]["delta_counts"]
    result["informatives"] = informatives

    result["converge"] = bool(
        checks["C1"] and checks["C2"] and checks["C3"]
    )
    return finish(result)


def structural_block(
    state: dict,
    unit_id: str,
    config,
    round_no: int,
    now: str,
    *,
    payload=None,
    key: str | None = None,
    worktree: str | None = None,
) -> dict:
    """B2: `BLOQUEIO ESTRUTURAL` do corretor, só com árvore limpa e HEAD da rodada."""
    mode = review_mode(config)
    if mode not in ("shadow", "convergence"):
        raise ReviewError(
            "review_mode",
            "BLOQUEIO ESTRUTURAL (B2) só existe nos modos shadow/convergence",
        )
    if isinstance(round_no, bool) or not isinstance(round_no, int) or round_no < 1:
        raise ReviewError("structural_block", f"rodada inválida: {round_no!r}")
    unit = _unit(state, unit_id)
    review_key = key or unit_id
    entry = (state.get("reviews") or {}).get(review_key)
    if not isinstance(entry, dict) or not entry.get("cycles"):
        raise ReviewError(
            "structural_block", f"{review_key}: nenhuma rodada registrada"
        )
    cycle = entry["cycles"][-1]
    record = _find_round(cycle, round_no)
    if record is None:
        raise ReviewError(
            "structural_block",
            f"{review_key}: rodada {round_no} não encontrada no ciclo atual",
        )
    round_head = record.get("head_sha")
    if not isinstance(round_head, str) or not round_head.strip():
        raise ReviewError(
            "structural_block",
            f"{review_key}: rodada {round_no} sem head_sha registrado",
        )
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ReviewError(
            "structural_block", "payload do BLOQUEIO ESTRUTURAL deve ser objeto JSON"
        )
    for field in ("finding_id", "why_patch_fails", "alternative"):
        if field in payload:
            value = payload.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ReviewError(
                    "structural_block",
                    f"payload.{field} deve ser texto não vazio",
                )
    worktree_path = worktree or (entry.get("worktree") if isinstance(entry, dict) else None) or unit.get("worktree")
    if not isinstance(worktree_path, str) or not worktree_path.strip():
        raise ReviewError("structural_block", f"{unit_id}: worktree ausente no estado")
    if not Path(worktree_path).is_dir():
        raise ReviewError(
            "structural_block", f"worktree inexistente: {worktree_path}"
        )
    status_proc = _git_proc(worktree_path, "status", "--porcelain")
    if status_proc is None or status_proc.returncode != 0:
        raise ReviewError("structural_block", "git status falhou na worktree")
    dirty = [
        line for line in (status_proc.stdout or "").splitlines() if line.strip()
    ]
    if dirty:
        raise ReviewError(
            "structural_block_dirty",
            "árvore suja: BLOQUEIO ESTRUTURAL exige árvore limpa (sem edição parcial)",
            files=dirty,
        )
    head_proc = _git_proc(worktree_path, "rev-parse", "HEAD")
    if head_proc is None or head_proc.returncode != 0:
        raise ReviewError("structural_block", "git rev-parse HEAD falhou")
    head = (head_proc.stdout or "").strip()
    if head != round_head.strip():
        raise ReviewError(
            "structural_block_head",
            f"HEAD atual ({head[:12]}) difere do head_sha da rodada {round_no} "
            f"({round_head[:12]}); BLOQUEIO ESTRUTURAL recusado",
        )
    finding_id = payload.get("finding_id")
    structured = record.get("findings_structured")
    if finding_id and isinstance(structured, list):
        known_ids = {
            str(item.get("id"))
            for item in structured
            if isinstance(item, dict) and item.get("id")
        }
        if str(finding_id) not in known_ids:
            raise ReviewError(
                "structural_block",
                f"finding_id {finding_id!r} não existe no bloco estruturado da rodada "
                f"{round_no}",
            )
    record_breaker_signal(
        state,
        unit_id,
        config,
        "B2",
        round_no,
        now,
        key=key,
        head_sha=head,
        finding_ids=[finding_id] if finding_id else None,
        detail=payload.get("why_patch_fails") or "BLOQUEIO ESTRUTURAL do corretor",
    )
    breakers = cycle.get("breakers" if mode == "convergence" else "shadow_breakers") or []
    return {
        "unit": unit_id,
        "key": review_key,
        "cycle": cycle.get("cycle"),
        "round": round_no,
        "head_sha": head,
        "signal": "B2",
        "mode": mode,
        "breaker": breakers[-1] if breakers else None,
        "payload": payload,
    }


def parse_arbiter_verdict_text(text: str):
    raw = (text or "").strip()
    if not raw:
        raise ReviewError("arbiter_verdict_malformed", "saída do árbitro vazia")
    try:
        data = json.loads(raw)
    except ValueError:
        fenced = re.search(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", raw, re.S)
        candidate = fenced.group(1) if fenced else raw
        if not fenced:
            start = candidate.find("{")
            end = candidate.rfind("}")
            if start >= 0 and end > start:
                candidate = candidate[start : end + 1]
        try:
            data = json.loads(candidate)
        except ValueError as exc:
            raise ReviewError(
                "arbiter_verdict_malformed",
                f"JSON do árbitro inválido: {exc}",
            ) from exc
    if not isinstance(data, dict):
        raise ReviewError(
            "arbiter_verdict_malformed",
            "resposta do árbitro deve ser um objeto JSON",
        )
    return data


def _arbiter_evidence(value) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, dict)):
        return bool(value)
    return False


def validate_arbiter_verdict(payload, requested: str | None = None) -> dict:
    if not isinstance(payload, dict):
        raise ReviewError(
            "arbiter_verdict_malformed",
            "veredito do árbitro deve ser um objeto JSON",
        )
    raw = payload.get("verdict", payload.get("veredito"))
    if not isinstance(raw, str):
        raise ReviewError(
            "arbiter_verdict_malformed",
            "veredito do árbitro sem campo 'verdict' (LOCAL|ESTRUTURAL|AUTOR)",
        )
    verdict = raw.strip().upper()
    if verdict not in ("LOCAL", "ESTRUTURAL", "AUTOR"):
        raise ReviewError(
            "arbiter_verdict_malformed",
            f"veredito do árbitro inválido: {raw!r} (esperado LOCAL|ESTRUTURAL|AUTOR)",
        )
    if requested:
        requested_norm = str(requested).strip().upper()
        if requested_norm != verdict:
            raise ReviewError(
                "arbiter_verdict_malformed",
                f"--verdict {requested_norm} difere do JSON do árbitro ({verdict})",
            )
    evidence = payload.get("evidence")
    if verdict == "ESTRUTURAL":
        diagnosis = payload.get("diagnosis")
        if not isinstance(diagnosis, dict):
            diagnosis = payload
        normalized_diag = {}
        for field in ("cause", "corrective_action", "approach"):
            value = diagnosis.get(field, payload.get(field))
            if not isinstance(value, str) or not value.strip():
                raise ReviewError(
                    "arbiter_verdict_malformed",
                    f"veredito ESTRUTURAL exige diagnóstico.{field} como texto não vazio",
                )
            normalized_diag[field] = value.strip()
        diag_evidence = diagnosis.get("evidence", evidence)
        if not _arbiter_evidence(diag_evidence):
            raise ReviewError(
                "arbiter_verdict_malformed",
                "veredito ESTRUTURAL exige diagnóstico.evidence não vazio",
            )
        if isinstance(diag_evidence, str):
            diag_evidence = diag_evidence.strip()
        normalized_diag["evidence"] = diag_evidence
        return_point = diagnosis.get("return_point", payload.get("return_point"))
        if return_point is not None:
            if not isinstance(return_point, str) or not return_point.strip():
                raise ReviewError(
                    "arbiter_verdict_malformed",
                    "diagnóstico.return_point deve ser texto não vazio ou null",
                )
            normalized_diag["return_point"] = return_point.strip()
        return {
            "verdict": verdict,
            "evidence": (
                evidence.strip() if isinstance(evidence, str) else diag_evidence
            ),
            "diagnosis": normalized_diag,
        }
    if not _arbiter_evidence(evidence):
        raise ReviewError(
            "arbiter_verdict_malformed",
            f"veredito {verdict} exige 'evidence' não vazio",
        )
    return {
        "verdict": verdict,
        "evidence": evidence.strip() if isinstance(evidence, str) else evidence,
    }


def apply_structural_verdict(
    state: dict,
    unit_id: str,
    config,
    payload,
    now: str,
    *,
    key: str | None = None,
    worktree: str | None = None,
    breaker_id: str | None = None,
    requested: str | None = None,
) -> dict:
    mode = review_mode(config)
    if mode not in ("shadow", "convergence"):
        raise ReviewError(
            "review_mode",
            "veredito estrutural do árbitro só existe nos modos shadow/convergence",
        )
    normalized = validate_arbiter_verdict(payload, requested)
    unit = _unit(state, unit_id)
    review_key = key or unit_id
    entry = (state.get("reviews") or {}).get(review_key)
    if not isinstance(entry, dict) or not entry.get("cycles"):
        raise ReviewError(
            "review_breaker", f"{review_key}: nenhum ciclo de revisão registrado"
        )
    cycle = entry["cycles"][-1]
    shadow = mode == "shadow"
    breakers = (
        cycle.get("shadow_breakers") if shadow else cycle.get("breakers")
    )
    open_list = [
        item
        for item in breakers or []
        if isinstance(item, dict)
        and not item.get("closed_at")
        and not item.get("closed_by")
    ]
    if breaker_id:
        matching = [item for item in open_list if item.get("id") == breaker_id]
        if not matching:
            all_matching = [
                item for item in breakers or []
                if isinstance(item, dict) and item.get("id") == breaker_id
            ]
            if all_matching:
                raise ReviewError(
                    "review_breaker",
                    f"disjuntor {breaker_id} não está aberto",
                )
            raise ReviewError(
                "review_breaker", f"disjuntor {breaker_id!r} não existe no ciclo"
            )
        breaker = matching[-1]
    else:
        if not open_list:
            raise ReviewError(
                "review_breaker",
                f"{review_key}: nenhum disjuntor aberto no ciclo {cycle.get('cycle')}",
            )
        breaker = open_list[-1]
    effective_wt = worktree or (entry.get("worktree") if isinstance(entry, dict) else None)
    actual_head = _actual_head_for_unit(state, unit_id, effective_wt)
    drifted = _mark_head_drift(breaker, actual_head, now)
    verdict = normalized["verdict"]
    breaker["arbiter_evidence"] = normalized.get("evidence")
    breaker["arbiter_verdict_at"] = now
    if shadow:
        breaker["verdict"] = verdict
        if verdict == "LOCAL":
            breaker["closed_by"] = "arbiter"
            breaker["closed_at"] = now
        elif verdict == "ESTRUTURAL":
            breaker["diagnosis"] = normalized["diagnosis"]
        return {
            "unit": unit_id,
            "key": review_key,
            "cycle": cycle.get("cycle"),
            "breaker_id": breaker.get("id"),
            "verdict": verdict,
            "closed": verdict == "LOCAL",
            "mode": "shadow",
            "status": "running",
            "shadow": True,
        }
    if verdict == "LOCAL":
        if drifted:
            breaker["verdict"] = "LOCAL"
            breaker["requires_author"] = True
            waiting = structural_waiting(
                review_key,
                cycle,
                breaker=breaker,
                now=now,
                question=(
                    f"HEAD andou desde o disjuntor {breaker.get('id')} em {review_key}: "
                    "árbitro LOCAL não fecha; decisão do autor necessária (LOCAL | ESTRUTURAL | "
                    "ABORT). Opções: " + "; ".join(STRUCTURAL_OPTIONS)
                ),
                extra={"head_drifted": True},
            )
            return {
                "unit": unit_id,
                "key": review_key,
                "cycle": cycle.get("cycle"),
                "breaker_id": breaker.get("id"),
                "verdict": "LOCAL",
                "closed": False,
                "head_drifted": True,
                "status": "waiting_user",
                "waiting": waiting,
            }
        prior = [
            item
            for item in cycle.get("breakers") or []
            if isinstance(item, dict)
            and item is not breaker
            and not item.get("r1_local_exempt")
            and (item.get("closed_at") or item.get("closed_by"))
        ]
        round_record = _find_round(cycle, breaker.get("round"))
        already_exempt = any(
            item.get("r1_local_exempt")
            for item in cycle.get("breakers") or []
            if isinstance(item, dict)
        )
        is_b1_round1 = (
            "B1" in (breaker.get("signals") or [])
            and breaker.get("round") == 1
        )
        second_b1_r1 = bool(already_exempt and is_b1_round1)
        exempt = bool(
            not prior
            and is_b1_round1
            and isinstance(round_record, dict)
            and round_record.get("short_circuit") is True
            and not already_exempt
        )
        if prior or second_b1_r1:
            breaker["verdict"] = "LOCAL"
            breaker["requires_author"] = True
            waiting = structural_waiting(
                review_key,
                cycle,
                breaker=breaker,
                now=now,
                question=(
                    f"Segundo disjuntor no ciclo {cycle.get('cycle')} de {review_key} "
                    f"({','.join(breaker.get('signals') or [])}): LOCAL não fecha sozinho; "
                    "decisão do autor necessária (LOCAL | ESTRUTURAL | ABORT). Opções: "
                    + "; ".join(STRUCTURAL_OPTIONS)
                ),
            )
            return {
                "unit": unit_id,
                "key": review_key,
                "cycle": cycle.get("cycle"),
                "breaker_id": breaker.get("id"),
                "verdict": "LOCAL",
                "closed": False,
                "requires_author": True,
                "status": "waiting_user",
                "waiting": waiting,
            }
        breaker.update(
            verdict="LOCAL", closed_by="arbiter", closed_at=now
        )
        if exempt:
            breaker["r1_local_exempt"] = True
        grant_round = _used(cycle) + 1
        grants = cycle.setdefault("local_grants", [])
        if not isinstance(grants, list):
            grants = []
            cycle["local_grants"] = grants
        grants.append(
            {
                "round": grant_round,
                "breaker_id": breaker.get("id"),
                "granted_by": "arbiter",
                "granted_at": now,
                "used": False,
            }
        )
        breaker["grant_round"] = grant_round
        return {
            "unit": unit_id,
            "key": review_key,
            "cycle": cycle.get("cycle"),
            "breaker_id": breaker.get("id"),
            "verdict": "LOCAL",
            "closed": True,
            "closed_by": "arbiter",
            "r1_local_exempt": exempt,
            "grant_round": grant_round,
            "release_full_round": True,
            "status": "running",
        }
    if verdict == "ESTRUTURAL":
        diagnosis = normalized["diagnosis"]
        breaker["verdict"] = "ESTRUTURAL"
        breaker["diagnosis"] = diagnosis
        diagnoses = cycle.setdefault("structural_diagnoses", [])
        if not isinstance(diagnoses, list):
            diagnoses = []
            cycle["structural_diagnoses"] = diagnoses
        diagnoses.append(
            {
                "breaker_id": breaker.get("id"),
                "round": breaker.get("round"),
                "diagnosis": diagnosis,
                "at": now,
            }
        )
        waiting = structural_waiting(
            review_key,
            cycle,
            breaker=breaker,
            diagnosis=diagnosis,
            now=now,
            extra={"arbiter_verdict": "ESTRUTURAL"},
        )
        return {
            "unit": unit_id,
            "key": review_key,
            "cycle": cycle.get("cycle"),
            "breaker_id": breaker.get("id"),
            "verdict": "ESTRUTURAL",
            "closed": False,
            "diagnosis": diagnosis,
            "status": "waiting_user",
            "waiting": waiting,
        }
    breaker["verdict"] = "AUTOR"
    waiting = structural_waiting(
        review_key,
        cycle,
        breaker=breaker,
        now=now,
        question=(
            f"Árbitro estrutural devolveu AUTOR em {review_key} (disjuntor "
            f"{breaker.get('id')}): decisão do autor necessária (LOCAL | ESTRUTURAL | ABORT). "
            f"Análise do árbitro: {normalized.get('evidence')}. Opções: "
            + "; ".join(STRUCTURAL_OPTIONS)
        ),
        extra={
            "arbiter_verdict": "AUTOR",
            "arbiter_evidence": normalized.get("evidence"),
        },
    )
    return {
        "unit": unit_id,
        "key": review_key,
        "cycle": cycle.get("cycle"),
        "breaker_id": breaker.get("id"),
        "verdict": "AUTOR",
        "closed": False,
        "status": "waiting_user",
        "waiting": waiting,
        "arbiter_evidence": normalized.get("evidence"),
    }


def parse_author_structural_decision(text: str) -> dict:
    raw = (text or "").strip()
    if not raw:
        raise ReviewError("review_structural", "resposta do autor vazia")
    payload = None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            payload = parsed
    except ValueError:
        payload = None
    candidate = None
    if payload is not None:
        for key in ("decision", "verdict", "answer", "option", "action"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                candidate = value.strip().upper()
                break
    if candidate is None:
        matches = set(
            re.findall(r"\b(LOCAL|ESTRUTURAL|ABORT)\b", raw.upper())
        )
        if not matches:
            raise ReviewError(
                "review_structural",
                "resposta do autor deve conter decisão explícita LOCAL, ESTRUTURAL ou ABORT",
            )
        if len(matches) > 1:
            raise ReviewError(
                "review_structural",
                "resposta do autor ambígua: cite exatamente uma de LOCAL, ESTRUTURAL ou ABORT",
            )
        candidate = next(iter(matches))
    if candidate not in ("LOCAL", "ESTRUTURAL", "ABORT"):
        raise ReviewError(
            "review_structural",
            f"decisão inválida do autor: {candidate!r} (esperado LOCAL|ESTRUTURAL|ABORT)",
        )
    return {
        "decision": candidate,
        "payload": payload or {},
        "raw": raw,
    }


def validate_return_point(
    state: dict,
    unit_id: str,
    return_point: str,
    *,
    worktree: str | None = None,
) -> str:
    value = str(return_point or "").strip()
    if not value:
        raise ReviewError(
            "review_structural", "return_point vazio na decisão do autor"
        )
    unit = None
    for item in state.get("queue", []):
        if isinstance(item, dict) and item.get("id") == unit_id:
            unit = item
            break
    wt = worktree or ((unit or {}).get("worktree"))
    if not isinstance(wt, str) or not wt.strip() or not Path(wt).is_dir():
        raise ReviewError(
            "review_structural", f"{unit_id}: worktree ausente para validar return_point"
        )
    base = str((unit or {}).get("base_main") or "").strip()
    if not base:
        origin = _git_proc(wt, "rev-parse", "--verify", "-q", "origin/main")
        if origin is not None and origin.returncode == 0:
            base = "origin/main"
    base_sha = None
    if base:
        base_proc = _git_proc(wt, "rev-parse", "--verify", "-q", f"{base}^{{commit}}")
        if base_proc is not None and base_proc.returncode == 0:
            base_sha = (base_proc.stdout or "").strip()
    if value.lower() == "base":
        if not base_sha:
            raise ReviewError(
                "review_structural",
                "return_point 'base' informado, mas base da unidade não pôde ser resolvida",
            )
        sha = base_sha
    else:
        resolve = _git_proc(wt, "rev-parse", "--verify", "-q", f"{value}^{{commit}}")
        if resolve is None or resolve.returncode != 0:
            raise ReviewError(
                "review_structural", f"return_point {value!r} não é um commit válido"
            )
        sha = (resolve.stdout or "").strip()
    head_proc = _git_proc(wt, "rev-parse", "HEAD")
    if head_proc is None or head_proc.returncode != 0:
        raise ReviewError("review_structural", "git rev-parse HEAD falhou")
    head = (head_proc.stdout or "").strip()
    anc = _git_proc(wt, "merge-base", "--is-ancestor", sha, head)
    if anc is None or anc.returncode != 0:
        raise ReviewError(
            "review_structural",
            f"return_point {value!r} não é ancestral do HEAD da unidade",
        )
    if base and base_sha:
        if sha != base_sha:
            after = _git_proc(wt, "merge-base", "--is-ancestor", base_sha, sha)
            if after is None or after.returncode != 0:
                raise ReviewError(
                    "review_structural",
                    f"return_point {value!r} é anterior à base da unidade ({base})",
                )
    return sha


def resume_structural(
    state: dict,
    unit_id: str,
    review_key: str,
    answer_text: str,
    diagnosis,
    now: str,
    *,
    worktree: str | None = None,
    diagnosis_raw=None,
) -> dict:
    """Aplica a decisão do autor (LOCAL|ESTRUTURAL|ABORT) e fecha o disjuntor."""
    decision = parse_author_structural_decision(answer_text)
    verdict = decision["decision"]
    entry = (state.get("reviews") or {}).get(review_key)
    if not isinstance(entry, dict) or not entry.get("cycles"):
        raise ReviewError(
            "review_structural", f"{review_key}: nenhum ciclo de revisão registrado"
        )
    cycle = entry["cycles"][-1]
    open_list = open_breakers(cycle)
    if not open_list:
        raise ReviewError(
            "review_structural", f"{review_key}: nenhum disjuntor aberto para fechar"
        )
    breaker = open_list[-1]
    if verdict == "LOCAL":
        breaker.update(
            verdict="LOCAL", closed_by="author", closed_at=now
        )
        grant_round = _used(cycle) + 1
        grants = cycle.setdefault("local_grants", [])
        if not isinstance(grants, list):
            grants = []
            cycle["local_grants"] = grants
        grants.append(
            {
                "round": grant_round,
                "breaker_id": breaker.get("id"),
                "granted_by": "author",
                "granted_at": now,
                "used": False,
            }
        )
        breaker["grant_round"] = grant_round
        return {
            "decision": "LOCAL",
            "status": "running",
            "breaker_id": breaker.get("id"),
            "closed_by": "author",
            "grant_round": grant_round,
            "diagnosis": None,
            "fingerprint": None,
            "review_cycle": cycle.get("cycle"),
        }
    if verdict == "ESTRUTURAL":
        if diagnosis is None:
            raise ReviewError(
                "review_structural",
                "decisão ESTRUTURAL exige --diagnosis-file com diagnóstico estruturado",
            )
        return_point = None
        if isinstance(diagnosis, dict):
            return_point = diagnosis.get("return_point")
        if return_point is None:
            return_point = decision["payload"].get("return_point")
        if return_point is not None:
            effective_wt = worktree or (entry.get("worktree") if isinstance(entry, dict) else None)
            validate_return_point(
                state, unit_id, return_point, worktree=effective_wt
            )
        result = apply_diagnosis(
            state, unit_id, diagnosis, now, key=review_key
        )
        breaker.update(
            verdict="ESTRUTURAL", closed_by="author", closed_at=now
        )
        if isinstance(diagnosis, dict) and "return_point" in diagnosis:
            breaker["return_point"] = diagnosis.get("return_point")
        elif return_point is not None:
            breaker["return_point"] = return_point
        return {
            "decision": "ESTRUTURAL",
            "status": "running",
            "breaker_id": breaker.get("id"),
            "closed_by": "author",
            "grant_round": None,
            "diagnosis": result["diagnosis"],
            "fingerprint": result["fingerprint"],
            "review_cycle": result["cycle"],
        }
    breaker.update(verdict="ABORT", closed_by="author", closed_at=now)
    return {
        "decision": "ABORT",
        "status": "aborted",
        "breaker_id": breaker.get("id"),
        "closed_by": "author",
        "grant_round": None,
        "diagnosis": None,
        "fingerprint": None,
        "review_cycle": cycle.get("cycle"),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sk_review.py", description="Revisão e convergência")
    sub = parser.add_subparsers(dest="cmd", required=True)
    item = sub.add_parser("converge", help="avalia convergência e grava ticket protegido")
    item.add_argument("--run", required=True)
    item.add_argument("--unit", required=True)
    item.add_argument("--key")
    return parser


def _normalize_final_ref(ref: str) -> tuple[str, str]:
    """Remove prefixo `rodada 1:` / `final:` mantendo a origem para id determinístico."""
    raw = str(ref or "").strip()
    low = raw.casefold()
    for prefix, tag in (("rodada 1:", "paired_r1"), ("final:", "final")):
        if low.startswith(prefix):
            return raw[len(prefix):].strip(), tag
    return raw, "final"


def _stable_extra_id(prefix: str, ref: str, severity: str) -> str:
    seed = f"{prefix}:{ref.strip().casefold()}:{severity.strip().casefold()}"
    return f"{prefix}-{hashlib.sha256(seed.encode('utf-8')).hexdigest()[:8]}"


def record_final_review(
    state: dict,
    unit_id: str,
    config,
    round_no: int,
    verdict: str,
    findings_structured: list[dict],
    head_sha: str | None,
    now: str,
    *,
    key: str | None = None,
    review_id: str | None = None,
    short_circuit: bool = False,
) -> dict:
    """Registra uma revisão final Android concluída em `state['reviews'][key]`."""
    review_key = key or f"{unit_id}#final"
    _, entry = _entry(state, unit_id, now, key=review_key, before_review=review_id)
    cycle = _cycle(entry)
    record = _find_round(cycle, round_no)
    if record is not None:
        if (
            record.get("status") == "completed"
            and review_id
            and record.get("review_id")
            and record.get("review_id") != review_id
        ):
            raise ReviewError(
                "review_immutable",
                f"rodada {round_no} de {review_key} já registrada para outra tentativa "
                f"({record.get('review_id')}); não sobrescreva",
            )
        record.update(
            status="completed",
            completed_at=now,
            head_sha=head_sha or record.get("head_sha"),
            result="approved" if verdict == "APROVAR" else "changes",
            verdict=verdict,
            audit_mode="full",
            short_circuit=bool(short_circuit),
            findings_structured=copy.deepcopy(findings_structured),
            review_id=review_id or record.get("review_id"),
        )
    else:
        record = {
            "round": round_no,
            "cycle": cycle["cycle"],
            "status": "completed",
            "reserved_at": now,
            "bound_at": now,
            "completed_at": now,
            "reviewer_id": f"final-{review_id}" if review_id else f"final-r{round_no}",
            "head_sha": head_sha,
            "result": "approved" if verdict == "APROVAR" else "changes",
            "verdict": verdict,
            "audit_mode": "full",
            "short_circuit": bool(short_circuit),
            "findings_structured": copy.deepcopy(findings_structured),
            "review_mode": review_mode(config),
            "review_id": review_id,
        }
        cycle.setdefault("rounds", []).append(record)
    signals = []
    structural = [
        item["id"]
        for item in findings_structured
        if "estrutural" in (item.get("tags") or [])
        and item.get("severity") in ("blocker", "major")
    ]
    if structural:
        signals.append("B1")
        record_breaker_signal(
            state,
            unit_id,
            config,
            "B1",
            round_no,
            now,
            key=review_key,
            head_sha=head_sha,
            finding_ids=structural,
            detail="achado blocker/major [estrutural] na revisão final Android",
        )
    recurrences = _recurrence_ids(cycle, round_no, findings_structured)
    if recurrences:
        signals.append("B3")
        record_breaker_signal(
            state,
            unit_id,
            config,
            "B3",
            round_no,
            now,
            key=review_key,
            head_sha=head_sha,
            finding_ids=recurrences,
            detail="recorrência de nao_fechado com parent nao_fechado na revisão final Android",
        )
    record["breaker_signals"] = sorted(signals)
    return {
        "key": review_key,
        "cycle": cycle["cycle"],
        "round": round_no,
        "signals": signals,
        "audit_mode": "full",
    }


def record_final_triage(
    state: dict,
    unit_id: str,
    config,
    round_no: int,
    findings: list[dict],
    head_sha: str | None,
    now: str,
    *,
    key: str | None = None,
    paired: bool = False,
    review_id: str | None = None,
) -> dict:
    """Espelha a triagem única Android (final + rodada 1 + test-gate) deduplicada em `key`."""
    review_key = key or f"{unit_id}#final"
    _, entry = _entry(state, unit_id, now, key=review_key, before_review=review_id)
    cycle = _cycle(entry)
    record = _find_round(cycle, round_no)
    if record is None:
        # Um `--start` recusado antes desta triagem pode já ter importado a rodada como legada.
        if int(cycle.get("legacy_rounds") or 0) >= round_no:
            cycle["legacy_rounds"] = round_no - 1
        record = {
            "round": round_no,
            "cycle": cycle["cycle"],
            "status": "completed",
            "reserved_at": now,
            "bound_at": now,
            "completed_at": now,
            "head_sha": head_sha,
            "audit_mode": "full",
            "findings_structured": [],
            "review_mode": review_mode(config),
        }
        cycle.setdefault("rounds", []).append(record)
    structured = list(record.get("findings_structured") or [])
    structured_by_id = {
        str(item.get("id")): item for item in structured if isinstance(item, dict) and item.get("id")
    }
    structured_by_ref = {}
    by_file_only = {}
    for item in structured:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        fref = f"{item.get('file')}:{item.get('line')}"
        structured_by_ref.setdefault(fref, []).append(str(item["id"]))
        by_file_only.setdefault(str(item.get("file")), []).append(str(item["id"]))
    for fname, cids in by_file_only.items():
        if fname not in structured_by_ref and len(cids) == 1:
            structured_by_ref[fname] = cids
    projected = []
    projected_by_id = {}
    matched_structured = set()
    extras_to_append = {}
    for idx, item in enumerate(findings or []):
        if not isinstance(item, dict):
            raise ReviewError("review_triage", f"triagem #{idx + 1}: deve ser objeto JSON")
        raw_ref = str(item.get("ref") or "").strip()
        norm_ref, source_kind = _normalize_final_ref(raw_ref)
        severity = str(item.get("severity") or "").strip().lower()
        if severity not in FINDING_SEVERITIES:
            raise ReviewError(
                "review_triage",
                f"triagem #{idx + 1}: severity inválida {severity!r}",
            )
        verdict = str(item.get("verdict") or "").strip()
        if verdict not in TRIAGE_VERDICTS:
            raise ReviewError(
                "review_triage",
                f"triagem #{idx + 1}: verdict deve ser aceito ou rejeitado",
            )
        motivo = str(item.get("motivo") or "").strip()
        if not motivo:
            raise ReviewError(
                "review_triage",
                f"triagem #{idx + 1}: 'motivo' deve ser texto não vazio",
            )
        if "out_of_scope" in item and type(item.get("out_of_scope")) is not bool:
            raise ReviewError(
                "review_triage",
                f"triagem #{idx + 1}: 'out_of_scope' deve ser booleano",
            )
        raw_tags = item.get("tags")
        if raw_tags is None:
            input_tags = []
        else:
            if not isinstance(raw_tags, list) or not all(
                isinstance(t, str) and t.strip() for t in raw_tags
            ):
                raise ReviewError(
                    "review_triage",
                    f"triagem #{idx + 1}: 'tags' deve ser lista de textos",
                )
            input_tags = [t.strip() for t in raw_tags]
            for tag in input_tags:
                if tag not in FINDING_TAGS:
                    raise ReviewError(
                        "review_triage",
                        f"triagem #{idx + 1}: tag desconhecida {tag!r}",
                    )
        # Resolve o ID estruturado: exato, ou por ref normalizado (`rodada 1:` / `final:`).
        explicit_id = str(item.get("id") or "").strip()
        matched_id = None
        if explicit_id:
            if explicit_id in structured_by_id:
                matched_id = explicit_id
        if matched_id is None and norm_ref in structured_by_ref:
            candidates = structured_by_ref[norm_ref]
            # Prefere candidato ainda não casado; senão o primeiro (deduplicação).
            unmatched = [cid for cid in candidates if cid not in matched_structured]
            matched_id = unmatched[0] if unmatched else candidates[0]
        if matched_id is not None:
            matched_structured.add(matched_id)
            if norm_ref.startswith("test-gate:"):
                source_kind = "test_gate"
            elif matched_id.startswith("P1-"):
                source_kind = "paired_r1"
            source = structured_by_id[matched_id]
            reviewer_tags = list(source.get("tags") or [])
            extra_tags = []
            for tag in input_tags:
                if tag in reviewer_tags:
                    continue
                if tag == "estrutural":
                    extra_tags.append(tag)
                else:
                    raise ReviewError(
                        "review_triage",
                        f"{matched_id}: triagem só pode acrescentar 'estrutural'",
                    )
            tags = list(reviewer_tags) + extra_tags
            reported = source.get("severity")
            out_of_scope = bool(source.get("out_of_scope", False))
            parent = source.get("parent")
            fid = matched_id
        else:
            if norm_ref.startswith("test-gate:"):
                fid = explicit_id or _stable_extra_id("TG", norm_ref, severity)
                source_kind = "test_gate"
            elif source_kind == "paired_r1" or paired:
                fid = explicit_id or _stable_extra_id("P1", norm_ref, severity)
                source_kind = "paired_r1"
            else:
                fid = explicit_id or _stable_extra_id("EX", norm_ref, severity)
            tags = list(dict.fromkeys(input_tags))
            if not tags and round_no >= 2:
                tags = ["novo"]
            reported = severity
            out_of_scope = bool(item.get("out_of_scope", False))
            parent = item.get("parent")
            if fid not in structured_by_id and fid not in extras_to_append:
                if norm_ref.startswith("test-gate:"):
                    f_file, f_line = norm_ref, 1
                elif ":" in norm_ref:
                    file_part, line_part = norm_ref.rsplit(":", 1)
                    f_file = file_part.strip() or norm_ref
                    f_line = int(line_part) if line_part.isdigit() and int(line_part) > 0 else 1
                else:
                    f_file, f_line = norm_ref, 1
                extras_to_append[fid] = {
                    "id": fid,
                    "severity": severity,
                    "file": f_file,
                    "line": f_line,
                    "tags": list(tags),
                    "parent": parent,
                    "out_of_scope": out_of_scope,
                }
        # Deduplica por ID estável dentro da própria triagem.
        if fid in projected_by_id:
            continue
        entry_out = {
            "id": fid,
            "round": round_no,
            "cycle": cycle["cycle"],
            "reported_severity": reported,
            "severity": severity,
            "ref": raw_ref,
            "verdict": verdict,
            "motivo": motivo,
            "tags": tags,
            "parent": parent,
            "out_of_scope": out_of_scope,
            "source": f"review-final-triage:{source_kind}",
        }
        if "arbiter" in item:
            entry_out["arbiter"] = item["arbiter"]
        projected_by_id[fid] = entry_out
        projected.append(entry_out)
    # Cobertura: em triagem não pareada, todo achado estruturado da final precisa de veredito.
    if not paired and structured_by_id:
        missing = sorted(set(structured_by_id) - matched_structured)
        if missing:
            raise ReviewError(
                "review_triage",
                "todo achado estruturado da revisão final precisa de veredito; faltando: "
                + ", ".join(missing),
            )
    if extras_to_append:
        structured.extend(extras_to_append.values())
    record["findings_structured"] = structured
    existing_triage = record.get("triage")
    if isinstance(existing_triage, dict):
        same = json.dumps(
            existing_triage.get("findings") or [], ensure_ascii=False, sort_keys=True
        ) == json.dumps(projected, ensure_ascii=False, sort_keys=True)
        if same:
            return {
                "key": review_key,
                "cycle": cycle["cycle"],
                "round": round_no,
                "findings": projected,
                "signals": [],
                "idempotent": True,
            }
    record["triage"] = {
        "round": round_no,
        "cycle": cycle["cycle"],
        "triaged_at": now,
        "findings": projected,
    }
    signals = []
    structural = [
        item["id"]
        for item in projected
        if "estrutural" in (item.get("tags") or [])
        and item.get("severity") in ("blocker", "major")
    ]
    if structural:
        signals.append("B1")
        record_breaker_signal(
            state,
            unit_id,
            config,
            "B1",
            round_no,
            now,
            key=review_key,
            head_sha=head_sha,
            finding_ids=structural,
            detail="achado blocker/major [estrutural] na triagem final Android",
        )
    recurrences = _recurrence_ids(cycle, round_no, structured)
    if recurrences:
        signals.append("B3")
        record_breaker_signal(
            state,
            unit_id,
            config,
            "B3",
            round_no,
            now,
            key=review_key,
            head_sha=head_sha,
            finding_ids=recurrences,
            detail="recorrência na triagem final Android",
        )
    return {
        "key": review_key,
        "cycle": cycle["cycle"],
        "round": round_no,
        "findings": projected,
        "signals": signals,
    }


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd != "converge":
        return 2
    import sk_config
    import sk_state

    run_dir = Path(args.run).expanduser().resolve()
    try:
        with sk_state.notify_batch(), sk_state.file_lock(run_dir):
            state = sk_state.load_state(run_dir)
            canonical = ((state.get("repo") or {}) if isinstance(state.get("repo"), dict) else {}).get(
                "canonical_dir"
            )
            loaded = sk_config.try_load(canonical) if canonical else None
            config = loaded if loaded is not None else sk_config.default_sections()
            result = converge(
                state,
                args.unit.strip(),
                config,
                sk_state.now_local(),
                key=(args.key.strip() if args.key else None),
            )
            sk_state.save_state(run_dir, state)
        sk_state.log_line(
            run_dir,
            "review",
            f"{args.unit}: converge={str(result['converge']).lower()} "
            f"(rodada {result.get('round')} -> {result.get('next_round')}; "
            f"head {str(result.get('head_sha') or '?')[:12]})",
        )
    except (sk_config.ConfigError, ReviewError) as exc:
        print(f"sk_review: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
