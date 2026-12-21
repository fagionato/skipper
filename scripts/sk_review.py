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

import hashlib
import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path

DIAGNOSIS_KEYS = ("unit", "cause", "corrective_action", "evidence")
RESULTS = ("approved", "changes")
DEFAULT_BUDGET = 2
DEFAULT_EXTRA_WITH_AUTHOR = True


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


def allowed_rounds(config) -> tuple[int, ...]:
    budget, extra = budget_settings(config)
    return tuple(range(1, budget + (1 if extra else 0) + 1))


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
    qkeys = {
        value
        for value in (question.get("review_key"), question.get("unit"))
        if isinstance(value, str) and value
    }
    return target_key in qkeys or (target_key == unit_id and unit_id in qkeys)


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


def _entry(
    state: dict,
    unit_id: str,
    now: str,
    *,
    key: str | None = None,
    legacy_rounds: int | None = None,
    meta: dict | None = None,
):
    unit = _unit(state, unit_id)
    review_key = key or unit_id
    reviews = state.setdefault("reviews", {})
    if not isinstance(reviews, dict):
        raise ReviewError("review_state", "state.reviews deve ser objeto")
    entry = reviews.get(review_key)
    if not isinstance(entry, dict):
        if legacy_rounds is None:
            if _is_android(unit) or review_key != unit_id:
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
    budget, extra = budget_settings(config)
    cycle = _cycle(entry)
    open_round = _open_round(cycle)
    if open_round:
        raise ReviewError(
            "review_open",
            f"rodada {open_round['round']} ainda aberta (status {open_round['status']}); "
            "conclua ou cancele antes de reservar outra",
        )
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
        "unit": unit_id,
        "key": key or unit_id,
        "cycle": cycle["cycle"],
        "round": round_no,
        "budget": budget,
        "extra_with_author": extra,
        "used": used,
        "extra_author_round": extra_author,
        "author_approval": approval if extra_author else None,
        "author_approval_question_id": question_id,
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
    budget, extra = budget_settings(config)
    cycle = _cycle(entry)
    open_round = _open_round(cycle)
    if open_round:
        raise ReviewError(
            "review_open",
            f"rodada {open_round['round']} ainda aberta (status {open_round['status']}); "
            "conclua ou cancele antes de reservar outra",
        )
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
            key=review_key,
            cycle=cycle["cycle"],
        )
        question_id = validated["question_id"]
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
        "budget": budget,
        "extra_with_author": extra,
        "used": used + 1,
        "extra_author_round": extra_author,
        "author_approval_question_id": question_id,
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
    }
    entry["cycles"].append(new_cycle)
    return {
        "unit": review_key,
        "key": review_key,
        "cycle": new_cycle["cycle"],
        "fingerprint": fingerprint,
        "diagnosis": normalized,
    }
