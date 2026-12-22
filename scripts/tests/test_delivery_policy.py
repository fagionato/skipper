"""Invariantes compartilhadas pelos adaptadores nativos, runners e persistência."""
try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import copy
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_delivery as delivery
import sk_opencode_runner as runner
import sk_unit


class DeliveryPolicyTests(unittest.TestCase):
    def test_native_and_runner_round_authorization_agree(self):
        for round_, approval in ((None, None), (2, None), (3, "autorizo")):
            self.assertEqual(delivery.round_approval(round_, approval), runner.check_author_approval(round_, approval))
        for round_, approval in ((None, "extra"), (2, "extra"), (3, None), (3, " ")):
            with self.assertRaises(delivery.DeliveryError):
                delivery.round_approval(round_, approval)
            with self.assertRaises(runner.Usage):
                runner.check_author_approval(round_, approval)

    def test_final_review_delegates_to_engine_only_in_convergence(self):
        convergence = {"delivery": {"review_mode": "convergence"}}
        self.assertIsNone(runner.check_delivery_approval(3, None, convergence))
        self.assertEqual(runner.check_delivery_approval(3, " autorizo ", convergence), "autorizo")
        for mode in ("budget", "shadow"):
            with self.assertRaises(runner.Usage):
                runner.check_delivery_approval(3, None, {"delivery": {"review_mode": mode}})

    def test_legacy_import_never_restores_spent_budget_or_consumes_twice(self):
        for existing, legacy, expected in ((None, 3, 3), (3, 1, 3), (1, 2, 2)):
            state = delivery.initial()
            if existing is not None:
                state["correction_round"] = existing
            delivery.import_budget(state, legacy)
            self.assertEqual(state["correction_round"], expected)
            delivery.import_budget(state, 5)
            self.assertEqual(state["correction_round"], expected)

    def test_upgrade_with_recorded_final_does_not_reimport_generic_round(self):
        state = delivery.initial()
        state.update(correction_round=1, reviews=[{"id": "already-recorded"}])
        delivery.import_budget(state, 2)
        self.assertEqual(state["correction_round"], 1)
        self.assertEqual(state["budget_import"]["source"], "recorded_delivery")

    def test_progress_and_persistence_refuse_forged_or_incomplete_delivery(self):
        pending = delivery.initial()
        pending["phase"] = "merged_pending_validation"
        unit = {"id": "US-1", "platform": "android", "status": "merged", "delivery": pending}
        self.assertFalse(delivery.delivered(unit))
        with self.assertRaises(delivery.DeliveryError):
            delivery.validate_projection({"queue": [unit]})
        unit["status"] = "merged_pending_validation"
        delivery.validate_projection({"queue": [unit]})
        with self.assertRaises(delivery.DeliveryError):
            delivery.validate_projection({"status": "completed", "queue": [unit]})
        pending["phase"] = "merged"
        unit["status"] = "merged"
        self.assertFalse(delivery.delivered(unit))
        with self.assertRaises(delivery.DeliveryError):
            delivery.validate_projection({"queue": [unit]})
        pending["merge"] = {"status": "confirmed", "receipt": {"merge_commit": "abc"}}
        self.assertTrue(delivery.delivered(unit))
        delivery.validate_projection({"status": "completed", "queue": [unit]})

    def test_legacy_ios_status_remains_supported(self):
        unit = {"id": "US-2", "platform": "ios", "status": "merged"}
        self.assertTrue(delivery.delivered(unit))
        delivery.validate_projection({"status": "completed", "queue": [unit]})
        changed = copy.deepcopy(unit)
        changed["status"] = "qa_queued"
        delivery.guard_manual_update({"queue": [unit]}, {"queue": [changed]})

    def test_supersession_projection_clears_qa_approved_only_during_integration(self):
        outer = delivery.initial()
        outer.update(phase="merged_pending_validation", merge={"receipt": {"merged_at": "now"}},
                     integration={"previous_validation": {"qa_required": True}, "validation": None})
        unit = {"id": "US-3", "platform": "android", "pr": 3, "delivery": outer,
                "user_test": {"id": "old", "needed": True, "approved": True, "checklist": ["validar"]}}
        sk_unit.project_delivery(unit)
        self.assertEqual(unit["status"], "merged_pending_validation")
        self.assertTrue(unit["user_test"]["awaiting"])
        self.assertNotIn("id", unit["user_test"])
        self.assertIsNone(unit["user_test"]["prepared_head"])

class PairedRoundAndTestGateTests(unittest.TestCase):
    """Runbook §4.1 e D-065: rodada 1 pareada consome orçamento; merge exige test-all no SHA."""

    def candidate(self, state, head):
        delivery.synchronize(state, {"head_sha": head, "branch": "feat/x", "pr": 1}, "now")

    def final(self, state, verdict, correction_round=None, author=None):
        review = delivery.begin_review(state, "now", correction_round, author)
        delivery.finish_review(state, review["id"], {"status": "completed", "verified": True, "verdict": verdict,
                                                     "proof_digest": review["id"]}, "now")
        return review["id"]

    def accepted(self):
        return [{"severity": "major", "ref": "a.kt:1", "verdict": "aceito", "motivo": "rodada 1: defeito real"}]

    def test_rodada_1_pareada_com_aceitos_consome_a_correcao_e_bloqueia_gates(self):
        state = delivery.initial()
        self.candidate(state, "sha1")
        delivery.import_budget(state, 1)
        review = self.final(state, "APROVAR")
        delivery.triage_review(state, review, self.accepted(), None, "now", paired=True)
        with self.assertRaises(delivery.DeliveryError) as blocked:
            delivery.active_review(state)
        self.assertEqual(blocked.exception.check, "review_changes")
        with self.assertRaises(delivery.DeliveryError):
            delivery.begin_review(state, "now")  # mesmo SHA: corrija antes
        self.candidate(state, "sha2")
        with self.assertRaises(delivery.DeliveryError):
            delivery.begin_review(state, "now")  # sem a rodada de correção
        second = self.final(state, "MUDANÇAS NECESSÁRIAS", correction_round=2)
        delivery.triage_review(state, second, self.accepted(), None, "now")
        self.candidate(state, "sha3")
        for round_, author in ((2, None), (3, None)):
            with self.assertRaises(delivery.DeliveryError):
                delivery.begin_review(state, "now", round_, author)
        self.final(state, "APROVAR", correction_round=3, author="autorizo a terceira")
        self.assertEqual(state["correction_round"], 3)

    def exhaust_three_rounds(self):
        state = delivery.initial()
        self.candidate(state, "sha1")
        first = self.final(state, "MUDANÇAS NECESSÁRIAS")
        delivery.triage_review(state, first, self.accepted(), None, "now")
        self.candidate(state, "sha2")
        second = self.final(state, "MUDANÇAS NECESSÁRIAS", correction_round=2)
        delivery.triage_review(state, second, self.accepted(), None, "now")
        self.candidate(state, "sha3")
        third = self.final(state, "MUDANÇAS NECESSÁRIAS", correction_round=3, author="autorizo")
        delivery.triage_review(state, third, self.accepted(), None, "now")
        self.candidate(state, "sha4")
        return state

    def test_quarta_rodada_so_com_extensao_por_diagnostico_e_autorizacao(self):
        state = self.exhaust_three_rounds()
        with self.assertRaises(delivery.DeliveryError) as limit:
            delivery.begin_review(state, "now", 4, "sim")
        self.assertEqual(limit.exception.check, "review_limit")
        self.assertTrue(delivery.grant_extension(state, "fp-1", "now"))
        self.assertFalse(delivery.grant_extension(state, "fp-1", "now"))  # fingerprint repetido
        with self.assertRaises(delivery.DeliveryError):
            delivery.begin_review(state, "now", 4, None)  # extra sem autorização literal
        self.final(state, "APROVAR", correction_round=4, author="sim")
        self.assertEqual(state["correction_round"], 4)

    def test_extensao_nao_abre_sem_orcamento_esgotado(self):
        state = delivery.initial()
        self.candidate(state, "sha1")
        first = self.final(state, "MUDANÇAS NECESSÁRIAS")
        delivery.triage_review(state, first, self.accepted(), None, "now")
        self.assertFalse(delivery.grant_extension(state, "fp", "now"))

    def test_merge_externo_exige_autorizacao_literal_e_registra_intencao(self):
        state = delivery.initial()
        delivery.synchronize(state, {"head_sha": "sha1", "branch": "feat/x", "pr": 1, "base_sha": "b1"}, "now")
        with self.assertRaises(delivery.DeliveryError) as refused:
            delivery.record_external_merge(state, " ", "now")
        self.assertEqual(refused.exception.check, "merge_untracked")
        delivery.record_external_merge(state, "Pode", "now")
        self.assertEqual(state["merge"]["evidence"], {"external": True, "author_approved": "Pode"})
        identity = state["candidate"]["identity"]
        receipt = {"merge_commit": "m1", "base_sha": "b1", "merged_at": "now"}
        delivery.reconcile_receipt(state, identity, receipt, "now")
        self.assertEqual(state["merge"]["status"], "confirmed")

    def test_rodada_1_pareada_sem_aceitos_nao_muda_nada_e_exige_final_aprovar(self):
        state = delivery.initial()
        self.candidate(state, "sha1")
        review = self.final(state, "APROVAR")
        rejected = [{"severity": "nit", "ref": "a.kt:2", "verdict": "rejeitado", "motivo": "preferência"}]
        delivery.triage_review(state, review, rejected, None, "now", paired=True)
        self.assertEqual(delivery.active_review(state)["id"], review)
        changes = self.final_after_new_sha(state)
        with self.assertRaises(delivery.DeliveryError) as stale:
            delivery.triage_review(state, changes, self.accepted(), None, "now", paired=True)
        self.assertEqual(stale.exception.check, "triage_stale")

    def final_after_new_sha(self, state):
        self.candidate(state, "sha-mudancas")
        return self.final(state, "MUDANÇAS NECESSÁRIAS")

    def test_merge_exige_test_all_verde_no_sha_do_candidato(self):
        state = delivery.initial()
        self.candidate(state, "sha1")
        state["test_gate_required"] = True
        self.final(state, "APROVAR")
        with self.assertRaises(delivery.DeliveryError) as pending:
            delivery.eligibility(state, foundation=False)
        self.assertEqual(pending.exception.check, "test_gate_pending")
        delivery.record_test_gate(state, {"candidate_id": delivery.candidate_id(state), "head_sha": "sha1",
                                          "passed": False})
        with self.assertRaises(delivery.DeliveryError):
            delivery.eligibility(state, foundation=False)
        delivery.record_test_gate(state, {"candidate_id": delivery.candidate_id(state), "head_sha": "sha1",
                                          "passed": True})
        delivery.eligibility(state, foundation=False)
        self.candidate(state, "sha2")
        self.final(state, "APROVAR")
        with self.assertRaises(delivery.DeliveryError):
            delivery.eligibility(state, foundation=False)  # prova do SHA anterior não vale

    def test_prs_antigos_sem_a_exigencia_seguem_o_gate_anterior(self):
        state = delivery.initial()
        self.candidate(state, "sha1")
        self.final(state, "APROVAR")
        delivery.eligibility(state, foundation=False)
