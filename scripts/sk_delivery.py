#!/usr/bin/env python3
"""Máquina de entrega Android. Transições puras; git, rede e persistência ficam nos adaptadores.

Uma revisão final é uma tentativa identificada, independente das rodadas de correção.
Evidências históricas nunca são promovidas implicitamente ao candidato corrente.
"""
from __future__ import annotations

import copy
import hashlib
import json
import uuid

import sk_review


class DeliveryError(Exception):
    def __init__(self, check, detail):
        super().__init__(detail)
        self.check, self.detail = check, detail


def identifier():
    return uuid.uuid4().hex


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def initial():
    return {"version": 1, "revision": 0, "phase": "review_required", "candidate": None,
            "history": [], "reviews": [], "active_review_id": None,
            "design_requests": [], "qa_requests": [], "qa_required": False, "merge": None}


def candidate_id(state):
    return (state.get("candidate") or {}).get("id")


def touch(state):
    state["revision"] += 1


def synchronize(state, identity, now, qa_required=False):
    """Cria candidato após publicação/PR/sync. Mesmo conteúdo invalidado ganha outro ID (ABA)."""
    if qa_required and not state["qa_required"]:
        state["qa_required"] = True
        touch(state)
    old = state.get("candidate")
    if old and old["identity"] == identity and not state.get("invalidated_reason"):
        return old
    if old:
        state["history"].append({"candidate": copy.deepcopy(old),
                                 "reason": state.get("invalidated_reason") or "identity_changed",
                                 "closed_at": now, "merge": copy.deepcopy(state.get("merge"))})
    state["candidate"] = {"id": identifier(), "identity": copy.deepcopy(identity), "created_at": now}
    state["invalidated_reason"] = None
    state["active_review_id"] = None
    state["merge"] = None
    state["phase"] = "review_required"
    touch(state)
    return state["candidate"]


def invalidate(state, reason, phase="editing"):
    if state.get("invalidated_reason") == reason and state["phase"] == phase:
        return
    state["invalidated_reason"] = reason
    state["phase"] = phase
    touch(state)


def require_candidate(state):
    if state.get("version") != 1:
        raise DeliveryError("delivery_version", "versão de delivery não suportada; não migre evidências implicitamente")
    if not state.get("candidate") or state.get("invalidated_reason"):
        raise DeliveryError("candidate_stale", "candidato ausente/invalidado; sincronize e publique antes de revisar")
    return state["candidate"]


def active_review(state):
    require_candidate(state)
    review = next((r for r in state["reviews"] if r["id"] == state["active_review_id"]), None)
    if not review or review["candidate_id"] != candidate_id(state):
        raise DeliveryError("review_pending", "nenhuma revisão final registrada para este candidato")
    if review["status"] != "completed" or not review.get("verified"):
        raise DeliveryError("review_pending", "a tentativa final vigente não foi concluída/verificada")
    if review.get("verdict") != "APROVAR":
        raise DeliveryError("review_changes", "a revisão final vigente pede mudanças")
    if state.get("needs_correction") == review["id"]:
        raise DeliveryError("review_changes", "a rodada 1 pareada com esta revisão final teve achados aceitos")
    return review


def round_approval(review_round, approval):
    """Uma única política para runners e revisão nativa; triagem tem autorização própria."""
    text = (approval or "").strip()
    if review_round is None or review_round < 3:
        if text:
            raise DeliveryError("review_scope", "--author-approved só vale a partir da rodada de correção 3")
        return None
    if not text:
        raise DeliveryError("review_limit", f"a rodada {review_round} exige --author-approved com a aprovação literal do autor")
    return text


def correction_limit(state):
    """3 rodadas de correção (a 3ª com autorização) + extensões abertas por diagnóstico."""
    return 3 + len(state.get("correction_extensions") or [])


def grant_extension(state, fingerprint, now):
    """Abre +1 rodada de correção da revisão final depois de um resume review_limit com diagnóstico."""
    pending = state.get("needs_correction")
    if not pending or state.get("correction_round", 1) < correction_limit(state):
        return False
    extensions = state.setdefault("correction_extensions", [])
    if any(item.get("fingerprint") == fingerprint for item in extensions):
        return False
    extensions.append({"fingerprint": fingerprint, "review_id": pending, "granted_at": now})
    touch(state)
    return True


def record_external_merge(state, approval, now):
    """Merge feito fora do motor com autorização literal do autor: registra intenção auditável."""
    text = (approval or "").strip()
    if not text:
        raise DeliveryError("merge_untracked", "merge externo exige --author-approved com a autorização literal do autor")
    if state.get("merge") and state["merge"]["candidate"] == state.get("candidate"):
        return
    require_candidate(state)
    state["merge"] = {"id": identifier(), "candidate": copy.deepcopy(state["candidate"]),
                      "evidence": {"external": True, "author_approved": text},
                      "requested_at": now, "status": "pending"}
    touch(state)


def import_budget(state, legacy_round):
    # Só migração inicial. Depois, begin_review é o único consumidor do orçamento.
    if "budget_import" not in state:
        existing = state.get("correction_round")
        recorded_final = existing is not None and bool(state.get("reviews"))
        state["correction_round"] = existing if recorded_final else max(existing or 1, legacy_round or 0)
        state["budget_import"] = {"legacy_review_round": legacy_round or 0,
                                  "source": "recorded_delivery" if recorded_final else "legacy"}
        touch(state)


def begin_review(
    state,
    now,
    correction_round=None,
    author_approval=None,
    *,
    approval_state=None,
    approval_unit=None,
    approval_key=None,
):
    require_candidate(state)
    author_approval = round_approval(correction_round, author_approval)
    previous = next((r for r in state["reviews"] if r["id"] == state["active_review_id"]), None)
    if previous and previous["status"] == "running":
        raise DeliveryError("review_running", "revisão final em andamento; conclua ou cancele a tentativa identificada")
    pending = state.get("needs_correction")
    approval_question_id = None
    if pending:
        previous_review = next(r for r in state["reviews"] if r["id"] == pending)
        if not previous_review.get("triage"):
            raise DeliveryError("triage_required", "trie os achados da revisão final antes de corrigir/revisar")
        if previous_review["head_sha"] == state["candidate"]["identity"]["head_sha"]:
            raise DeliveryError("changes_required", "corrija e publique outro SHA antes da revisão final")
        expected = state.get("correction_round", 1) + 1
        if expected > correction_limit(state) or correction_round != expected:
            raise DeliveryError("review_limit", f"correção exige rodada {expected}; limite 2, terceira só com autorização, além disso só após resume com diagnóstico")
        if correction_round >= 3 and author_approval and approval_state is not None and approval_unit:
            try:
                validated = sk_review.validate_extra_approval(
                    approval_state,
                    approval_unit,
                    correction_round,
                    author_approval,
                    key=approval_key or approval_unit,
                )
            except sk_review.ReviewError as exc:
                raise DeliveryError(exc.check, exc.detail) from exc
            approval_question_id = validated["question_id"]
        state["correction_round"] = expected
        state["needs_correction"] = None
    elif correction_round is not None or author_approval:
        raise DeliveryError("review_scope", "sincronização/tentativa final não autoriza nem consome correção")
    review = {"id": identifier(), "candidate_id": candidate_id(state),
              "head_sha": state["candidate"]["identity"]["head_sha"], "status": "running",
              "started_at": now, "verified": False, "verdict": None}
    if pending:
        review.update(correction_of=pending, correction_round=correction_round, author_approval=author_approval)
        if approval_question_id:
            review.update(
                author_approval_question_id=approval_question_id,
                question_id=approval_question_id,
            )
    state["reviews"].append(review)
    state["active_review_id"] = review["id"]
    state["phase"] = "review_running"
    touch(state)
    return copy.deepcopy(review)


def finish_review(state, review_id, proof, now):
    review = next((r for r in state["reviews"] if r["id"] == review_id), None)
    if not review or review["candidate_id"] != candidate_id(state) or review_id != state["active_review_id"]:
        raise DeliveryError("review_stale", "resultado pertence a outra tentativa/candidato")
    if review["status"] != "running":
        if review.get("proof_digest") == proof.get("proof_digest"):
            return
        raise DeliveryError("review_finished", "tentativa já encerrada; evidência não pode ser substituída")
    require_candidate(state)
    review.update(copy.deepcopy(proof), ended_at=now)
    if proof.get("verdict") == "MUDANÇAS NECESSÁRIAS":
        state["needs_correction"] = review_id
    state["phase"] = ("changes_required" if proof.get("verdict") == "MUDANÇAS NECESSÁRIAS"
                       else "review_required")
    touch(state)


def triage_review(state, review_id, findings, author_approval, now, paired=False):
    """Triagem da revisão final. `paired`: achados da rodada 1 que correu no mesmo SHA de uma revisão
    final que aprovou (runbook §4, bloco Android); com aceitos, a correção consome o orçamento como qualquer outra."""
    review = next((r for r in state["reviews"] if r["id"] == review_id), None)
    if paired:
        if (not review or review_id != state.get("active_review_id") or review["candidate_id"] != candidate_id(state)
                or review.get("status") != "completed" or not review.get("verified")
                or review.get("verdict") != "APROVAR"):
            raise DeliveryError("triage_stale", "triagem pareada exige a revisão final APROVAR vigente do candidato")
    elif not review or state.get("needs_correction") != review_id:
        raise DeliveryError("triage_stale", "triagem não corresponde à revisão final com mudanças pendentes")
    if not isinstance(findings, list) or not findings:
        raise DeliveryError("triage_required", "triagem exige achados identificados e decisões explícitas")
    for item in findings:
        if (not isinstance(item, dict) or item.get("severity") not in ("blocker", "major", "minor", "nit")
                or item.get("verdict") not in ("aceito", "rejeitado") or not item.get("ref") or not item.get("motivo")):
            raise DeliveryError("triage_required", "cada achado exige severity/ref/verdict(aceito|rejeitado)/motivo")
        if item["verdict"] == "rejeitado" and item["severity"] == "blocker" and not (author_approval or "").strip():
            raise DeliveryError("triage_approval", "rejeitar blocker exige resposta literal do autor")
    if review.get("triage"):
        if review["triage"]["findings"] == findings:
            return
        raise DeliveryError("triage_finished", "triagem já registrada; não sobrescreva decisões históricas")
    review["triage"] = {"findings": copy.deepcopy(findings), "author_approval": author_approval, "recorded_at": now,
                        **({"paired_round": 1} if paired else {})}
    if paired:
        if any(item["verdict"] == "aceito" for item in findings):
            state["needs_correction"] = review_id
            state["phase"] = "changes_required"
        touch(state)
        return
    if not any(item["verdict"] == "aceito" for item in findings):
        # Uma revisão pode estar errada: rejeição explícita permite nova avaliação sem commit fictício.
        # A revisão negativa não vira APROVAR; pedidos/merge continuam bloqueados até outra conclusão.
        state["needs_correction"] = None
        state["active_review_id"] = None
        state["phase"] = "review_required"
    touch(state)


def cancel_review(state, review_id, reason, now):
    review = next((r for r in state["reviews"] if r["id"] == review_id), None)
    if not review or review["status"] != "running":
        raise DeliveryError("review_finished", "tentativa ausente ou já encerrada")
    review.update(status="cancelled", ended_at=now, reason=reason)
    if review_id == state["active_review_id"]:
        state["phase"] = "review_required"
    touch(state)


def request(state, kind, now, checklist=None, question=None):
    review = active_review(state)
    records = state[f"{kind}_requests"]
    payload = {"candidate_id": candidate_id(state), "review_id": review["id"]}
    if kind == "qa":
        if not checklist:
            raise DeliveryError("qa_checklist", "QA exige checklist não vazio")
        state["qa_required"] = True
        payload.update(checklist=copy.deepcopy(checklist), checklist_digest=digest(checklist))
    else:
        payload["question"] = question
    if records and all(records[-1].get(k) == v for k, v in payload.items()):
        return copy.deepcopy(records[-1]), True
    item = {"id": identifier(), **payload, "requested_at": now, "approved": False}
    records.append(item)
    state["phase"] = f"{kind}_pending"
    touch(state)
    return copy.deepcopy(item), False


def current_request(state, kind):
    review = active_review(state)
    records = state[f"{kind}_requests"]
    item = records[-1] if records else None
    if not item or item["candidate_id"] != candidate_id(state) or item["review_id"] != review["id"]:
        raise DeliveryError(f"{kind}_pending", f"pedido de {kind} ausente ou de outro candidato/revisão")
    if kind == "qa" and digest(item["checklist"]) != item["checklist_digest"]:
        raise DeliveryError("qa_pending", "checklist divergiu do pedido de QA")
    return item


def approve(state, kind, request_id, reply, expected_revision, now):
    """CAS: a resposta nunca migra de um pedido validado para outro criado concorrentemente."""
    if not request_id or not reply.strip():
        raise DeliveryError("approval_missing", "informe o ID do pedido e a resposta literal do autor")
    if state["revision"] != expected_revision:
        raise DeliveryError("delivery_changed", "estado mudou durante a validação; reconcilie o pedido antes de responder")
    item = current_request(state, kind)
    if item["id"] != request_id:
        raise DeliveryError("request_changed", "a resposta é de outro pedido; apresente o pedido vigente ao autor")
    if item["approved"]:
        return
    item.update(approved=True, approval=reply.strip(), approved_at=now)
    touch(state)


def record_test_gate(state, record):
    require_candidate(state)
    if record.get("candidate_id") != candidate_id(state):
        raise DeliveryError("candidate_stale", "o gate do candidato rodou em outro candidato")
    state["test_gate"] = copy.deepcopy(record)
    state.setdefault("test_gate_attempts", []).append(copy.deepcopy(record))
    touch(state)


def require_test_gate(state):
    """D-065: com o PR aberto antes do gate, o merge exige o verde no SHA do candidato."""
    if not state.get("test_gate_required"):
        return
    gate = state.get("test_gate") or {}
    if (gate.get("candidate_id") != candidate_id(state) or gate.get("passed") is not True
            or gate.get("head_sha") != state["candidate"]["identity"]["head_sha"]):
        raise DeliveryError("test_gate_pending", "gate do candidato verde no SHA pendente (sk_unit.py test-gate)")


def eligibility(state, foundation):
    active_review(state)
    if foundation and not current_request(state, "design").get("approved"):
        raise DeliveryError("design_pending", "aprovação D-029 pendente para o pedido vigente")
    if state["qa_required"] and not current_request(state, "qa").get("approved"):
        raise DeliveryError("qa_pending", "verde de QA pendente para o pedido vigente")
    require_test_gate(state)
    return {"candidate_id": candidate_id(state), "review_id": state["active_review_id"],
            "design_request_id": current_request(state, "design")["id"] if foundation else None,
            "qa_request_id": current_request(state, "qa")["id"] if state["qa_required"] else None}


def refresh_phase(state, foundation):
    if state.get("invalidated_reason") or state["phase"] in ("merging", "merged", "merged_pending_validation"):
        return
    try:
        eligibility(state, foundation)
    except DeliveryError as exc:
        state["phase"] = {"review_pending": "review_required", "review_changes": "changes_required",
                          "design_pending": "design_pending", "qa_pending": "qa_pending",
                          "test_gate_pending": "test_gate_pending"}.get(exc.check, state["phase"])
        running = next((r for r in state["reviews"] if r["id"] == state["active_review_id"]), {})
        if running.get("status") == "running":
            state["phase"] = "review_running"
    else:
        state["phase"] = "merge_ready"


def begin_merge(state, foundation, now):
    evidence = eligibility(state, foundation)
    if state.get("merge") and state["merge"]["evidence"] == evidence:
        return copy.deepcopy(state["merge"])
    state["merge"] = {"id": identifier(), "candidate": copy.deepcopy(state["candidate"]),
                      "evidence": evidence, "requested_at": now, "status": "pending"}
    state["phase"] = "merging"
    touch(state)
    return copy.deepcopy(state["merge"])


def confirm_merge(state, identity, receipt, now):
    candidate = state.get("candidate")
    if not candidate or candidate["identity"] != identity:
        raise DeliveryError("merge_identity", "PR mesclado não corresponde ao candidato registrado")
    if not state.get("merge") or state["merge"]["candidate"] != candidate:
        raise DeliveryError("merge_untracked", "merge externo/legado sem intenção registrada; requer reconciliação explícita")
    state["merge"].update(status="confirmed", receipt=copy.deepcopy(receipt), confirmed_at=now)
    state["invalidated_reason"] = None
    state["phase"] = "merged"
    touch(state)


def reconcile_receipt(state, identity, receipt, now):
    """Head exato, mas base concorrente: registra o merge sem atestar a integração."""
    candidate = state.get("candidate")
    if not candidate or identity != candidate["identity"]:
        raise DeliveryError("merge_identity", "recibo não corresponde ao PR/head registrados")
    intent = state.get("merge")
    if not intent or intent["candidate"] != candidate:
        raise DeliveryError("merge_untracked", "PR mesclado sem intenção compatível; reconcilie explicitamente")
    if intent.get("receipt"):
        if intent["receipt"] != receipt:
            raise DeliveryError("merge_receipt", "recibo divergiu do merge já registrado")
        return
    if receipt["base_sha"] == identity["base_sha"]:
        confirm_merge(state, identity, receipt, now)
        return
    intent.update(status="integration_pending", receipt=copy.deepcopy(receipt), observed_at=now)
    state["integration"] = {"id": identifier(), "merge_commit": receipt["merge_commit"],
                            "base_sha": receipt["base_sha"], "created_at": now,
                            "worktree": None, "branch": None, "validation": None}
    state["phase"] = "merged_pending_validation"
    touch(state)


def complete_integration(state, foundation, now):
    if state["phase"] != "merged_pending_validation":
        raise DeliveryError("integration_not_pending", "não há integração concorrente pendente")
    integration = state["integration"]
    validation = integration.get("validation")
    if not validation:
        raise DeliveryError("integration_prepare_required", "prepare a worktree do merge efetivo")
    evidence = eligibility(validation, foundation)
    state["merge"].update(status="confirmed", integration_evidence=evidence, confirmed_at=now)
    integration["completed_at"] = now
    state["phase"] = "merged"
    state["invalidated_reason"] = None
    touch(state)


def guard_manual_update(before, after):
    """`sk_state set/push` configura o run, mas não fabrica evidências Android."""
    old_units = {u["id"]: u for u in before.get("queue", [])}
    new_units = {u["id"]: u for u in after.get("queue", [])}
    for unit_id in old_units.keys() | new_units.keys():
        old, new = old_units.get(unit_id, {}), new_units.get(unit_id, {})
        if old.get("platform") != "android" and new.get("platform") != "android":
            continue
        for key in ("delivery", "design_review", "qa_green_head"):
            if old.get(key) != new.get(key):
                raise DeliveryError("protected_evidence", f"{unit_id}.{key}: use sk_unit, não set/push")
        if (old.get("delivery") or {}).get("candidate") and any(old.get(k) != new.get(k) for k in ("platform", "foundation", "user_test")):
            raise DeliveryError("protected_evidence", f"{unit_id}: política/QA de candidato existente só muda por sk_unit")
        if old.get("status") != new.get("status") and (
                (old.get("delivery") or {}).get("candidate")
                or new.get("status") in {"merged", "skipped", "qa_queued", "awaiting_user_qa"}):
            raise DeliveryError("protected_evidence", f"{unit_id}.status: projeção de delivery; use sk_unit")
        if (old.get("delivery") or {}).get("candidate") and old.get("pr") != new.get("pr"):
            raise DeliveryError("protected_evidence", f"{unit_id}.pr: use pr --replace-closed com motivo")
        test = new.get("user_test") or {}
        if old.get("user_test") != new.get("user_test") and set(test) - {"needed", "checklist"}:
            raise DeliveryError("protected_evidence", "user_test: configuração aceita apenas needed/checklist; respostas usam qa-green")


def delivered(unit):
    delivery = unit.get("delivery") or {}
    if unit.get("platform") == "android" and delivery:
        merge = delivery.get("merge") or {}
        return delivery.get("phase") == "merged" and merge.get("status") == "confirmed" and bool(merge.get("receipt"))
    return unit.get("status") == "merged"


def validate_projection(state):
    """Persistência não aceita entrega/encerramento contraditório, inclusive por outros helpers."""
    for unit in state.get("queue", []):
        if unit.get("platform") != "android":
            continue
        delivery = unit.get("delivery") or {}
        phase = delivery.get("phase")
        if delivery and ((unit.get("status") == "merged") != (phase == "merged")):
            raise DeliveryError("delivery_status", f"{unit['id']}: status de entrega diverge de delivery")
        if phase == "merged" and not delivered(unit):
            raise DeliveryError("delivery_receipt", f"{unit['id']}: entrega exige recibo confirmado")
        if delivery and unit.get("status") in {"skipped", "qa_queued"}:
            raise DeliveryError("delivery_status", f"{unit['id']}: status legado não pode contornar delivery")
        if state.get("status") == "completed" and not (delivered(unit) or (not delivery and unit.get("status") == "skipped")):
            raise DeliveryError("delivery_pending", f"{unit['id']}: run não pode terminar com entrega Android pendente")
