#!/usr/bin/env python3
"""Orçamento persistente de revisão (DESIGN §3.7 / cc C5), chamado pelo `sk_state.py`.

O ciclo de revisão de cada unidade vive em `state["reviews"][unit_id]`:

- `review-begin` reserva a rodada antes de o revisor ser lançado e recusa se o orçamento
  (`delivery.review_budget`, com `delivery.review_extra_with_author`) acabou;
- `review-bind` vincula um revisor novo (`reviewer_id` distinto dos anteriores da unidade);
- `review-complete` guarda o SHA-256 do relatório e o resultado imutável
  (`approved`/`changes`);
- `resume` de um `error` com `step = review_limit` exige diagnóstico estruturado
  `{unit, cause, corrective_action, evidence}` e abre um novo ciclo; diagnóstico com o
  mesmo fingerprint é recusado.

O caminho Android (`sk_delivery.py`) continua com o próprio `review_limit` e orçamento
de correção (2 + 3ª com aprovação do autor). Este módulo não altera nem substitui a
máquina de entrega Android: comandos `review-*` atuam sobre o ciclo de revisão do estado
do run (unidades não Android e/ou revisões de implementação do orquestrador), enquanto o
`sk_delivery` só é exercitado por `review-final`/`test-gate`/`merge` Android. Os dois
usam contadores e chaves de erro próprios (`state["reviews"]` × `queue[i].delivery`),
então não disputam orçamento nem sobrescrevem um ao outro.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

DIAGNOSIS_KEYS = ("unit", "cause", "corrective_action", "evidence")
RESULTS = ("approved", "changes")
DEFAULT_BUDGET = 2
DEFAULT_EXTRA_WITH_AUTHOR = True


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


def _unit(state: dict, unit_id: str) -> dict:
    for unit in state.get("queue", []):
        if isinstance(unit, dict) and unit.get("id") == unit_id:
            return unit
    raise ReviewError("review_unit", f"unidade {unit_id} não pertence à fila do run")


def _entry(state: dict, unit_id: str, now: str):
    unit = _unit(state, unit_id)
    reviews = state.setdefault("reviews", {})
    if not isinstance(reviews, dict):
        raise ReviewError("review_state", "state.reviews deve ser objeto")
    entry = reviews.get(unit_id)
    if not isinstance(entry, dict):
        legacy = (unit.get("rounds") or {}).get("review", 0)
        if isinstance(legacy, bool) or not isinstance(legacy, int) or legacy < 0:
            legacy = 0
        entry = {
            "unit": unit_id,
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
        reviews[unit_id] = entry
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


def begin(state: dict, unit_id: str, config, now: str, author_approval=None) -> dict:
    """Reserva a próxima rodada antes do lançamento do revisor."""
    unit, entry = _entry(state, unit_id, now)
    budget, extra = budget_settings(config)
    cycle = _cycle(entry)
    open_round = next(
        (
            item
            for item in cycle.get("rounds", [])
            if item.get("status") in {"reserved", "bound"}
        ),
        None,
    )
    if open_round:
        raise ReviewError(
            "review_open",
            f"rodada {open_round['round']} ainda aberta (status {open_round['status']}); "
            "conclua ou cancele antes de reservar outra",
        )
    used = _used(cycle)
    approval = (author_approval or "").strip()
    evidence = {
        "budget": budget,
        "extra_with_author": extra,
        "used": used,
        "cycle": cycle["cycle"],
    }
    if used < budget:
        if approval:
            raise ReviewError(
                "review_scope",
                "aprovação do autor só vale para a rodada extra depois do orçamento",
            )
        extra_author = False
    elif used == budget and extra:
        if not approval:
            raise ReviewError(
                "review_limit",
                f"orçamento de revisão esgotado ({budget} rodadas); a rodada extra exige "
                "aprovação literal do autor",
                evidence={**evidence, "requires_author_approval": True},
            )
        extra_author = True
    else:
        suffix = " + extra com autor" if extra else ""
        raise ReviewError(
            "review_limit",
            f"orçamento de revisão esgotado ({budget}{suffix}); novo ciclo exige "
            "resume com diagnóstico estruturado",
            evidence=evidence,
        )
    round_no = used + 1
    record = {
        "round": round_no,
        "cycle": cycle["cycle"],
        "status": "reserved",
        "reserved_at": now,
        "reviewer_id": None,
        "bound_at": None,
        "report_sha256": None,
        "report": None,
        "result": None,
        "completed_at": None,
        "extra_author": extra_author,
        "author_approval": approval if extra_author else None,
    }
    cycle.setdefault("rounds", []).append(record)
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
        "cycle": cycle["cycle"],
        "round": round_no,
        "budget": budget,
        "extra_with_author": extra,
        "used": used + 1,
        "extra_author_round": extra_author,
    }


def bind(state: dict, unit_id: str, round_no: int, reviewer_id: str, now: str) -> dict:
    """Exige um revisor novo para a rodada reservada."""
    _, entry = _entry(state, unit_id, now)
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
    _, entry = _entry(state, unit_id, now)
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
        "cycle": cycle["cycle"],
        "round": round_no,
        "result": result,
        "report_sha256": digest,
        "already_completed": False,
    }


def validate_diagnosis(diagnosis, expected_unit: str | None = None):
    if not isinstance(diagnosis, dict):
        raise ReviewError(
            "review_diagnosis",
            "diagnóstico deve ser objeto JSON com unit, cause, corrective_action e evidence",
        )
    normalized = {}
    for key in DIAGNOSIS_KEYS:
        value = diagnosis.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ReviewError(
                "review_diagnosis", f"diagnóstico exige '{key}' como texto não vazio"
            )
        normalized[key] = value.strip()
    if expected_unit is not None and normalized["unit"] != expected_unit:
        raise ReviewError(
            "review_diagnosis",
            f"diagnóstico.unit {normalized['unit']!r} difere da unidade em erro "
            f"{expected_unit!r}",
        )
    canonical = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return normalized, fingerprint


def apply_diagnosis(state: dict, unit_id: str, diagnosis, now: str) -> dict:
    """Valida o diagnóstico e abre um novo ciclo, recusando fingerprint repetido."""
    _, entry = _entry(state, unit_id, now)
    normalized, fingerprint = validate_diagnosis(diagnosis, expected_unit=unit_id)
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
        "unit": unit_id,
        "cycle": new_cycle["cycle"],
        "fingerprint": fingerprint,
        "diagnosis": normalized,
    }
