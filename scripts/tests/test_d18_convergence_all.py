#!/usr/bin/env python3
"""D18: convergence universal — Android (android_candidate) e etapas de bug (execution_plan)."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sk_config
import sk_delivery
import sk_handoff
import sk_metrics
import sk_review
import sk_state
import sk_unit
from test_sk_unit import Base, sh


def structured_report(verdict, findings):
    return (
        f"## Veredito\n{verdict}\n\n"
        "## Achados\n"
        + (
            "\n".join(
                f"{i}. [{f['id']}][{f['severity']}] {f['file']}:{f['line']} — x"
                for i, f in enumerate(findings, 1)
            )
            if findings
            else "Nenhum."
        )
        + "\n\n## Achados (estruturado)\n```json\n"
        + json.dumps(findings, ensure_ascii=False, indent=2)
        + "\n```\n"
    )


def f_item(
    fid,
    severity="major",
    file="a.kt",
    line=10,
    tags=None,
    parent=None,
    out_of_scope=False,
    **extra,
):
    item = {
        "id": fid,
        "severity": severity,
        "file": file,
        "line": line,
        "tags": list(tags or []),
        "parent": parent,
        "out_of_scope": out_of_scope,
    }
    item.update(extra)
    return item


def _call_state(args, expect_ok=True):
    parsed = sk_state.build_parser().parse_args(list(args))
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        if expect_ok:
            code = parsed.func(parsed)
            assert code == 0, err.getvalue()
            return json.loads(out.getvalue()) if out.getvalue().strip() else None
        try:
            code = parsed.func(parsed)
        except SystemExit as exc:
            return exc.code, err.getvalue()
        return code, err.getvalue()


class AndroidConvergenceTests(Base):
    def setUp(self):
        super().setUp()
        cfg = self.can / ".skipper.toml"
        text = cfg.read_text(encoding="utf-8")
        text = text.replace('review_mode = "budget"', 'review_mode = "convergence"')
        cfg.write_text(text, encoding="utf-8")
        self.wt = self.android_with_pr(foundation=False)
        self._set_profile(with_arbiter=True)

    def _set_profile(self, with_arbiter=True):
        roles = {
            "implementer": {"model": "m", "effort": "high"},
            "reviewer": {"model": "r", "effort": "high"},
        }
        if with_arbiter:
            roles["arbiter"] = {"model": "a", "effort": "high"}
        state = sk_state.load_state(self.run_dir)
        state["profile"] = {"harness": "opencode", "roles": roles}
        sk_state.save_state(self.run_dir, state)

    def _run_final(self, *args):
        return self.call("review-final", "US-001", *args)

    def _finish_text(self, rid, text):
        src = self.root / f"final-{rid}.md"
        src.write_text(text, encoding="utf-8")
        return self._run_final("--finish", rid, "--text-file", str(src))

    def _triage(self, rid, findings, paired=False):
        tpath = self.root / f"tri-{rid}.json"
        tpath.write_text(json.dumps(findings, ensure_ascii=False), encoding="utf-8")
        extra = ("--paired-round1",) if paired else ()
        return self._run_final("--triage", rid, "--findings-file", str(tpath), *extra)

    def _commit_new(self, filename, content):
        Path(self.wt, filename).write_text(content, encoding="utf-8")
        sh(self.wt, "git", "add", filename)
        sh(self.wt, "git", "commit", "-qm", f"fix {filename}")
        self.ok("publish")

    def _two_rounds(self):
        s1 = self.ok("review-final", "US-001", "--start")
        r1 = [f_item("R1-1", "major", "a.kt", 1), f_item("R1-2", "major", "b.kt", 2)]
        code, out = self._finish_text(s1["review_id"], structured_report("MUDANÇAS NECESSÁRIAS", r1))
        self.assertEqual(code, 0, out)
        code, out = self._triage(
            s1["review_id"],
            [
                {"severity": "major", "ref": "a.kt:1", "verdict": "aceito", "motivo": "real"},
                {"severity": "major", "ref": "b.kt:2", "verdict": "aceito", "motivo": "real"},
            ],
        )
        self.assertEqual(code, 0, out)
        self._commit_new("a.kt", "fix1\n")
        s2 = self.ok("review-final", "US-001", "--start", "--correction-round", "2")
        r2 = [f_item("R2-1", "major", "c.kt", 3, tags=["novo"])]
        code, out = self._finish_text(s2["review_id"], structured_report("MUDANÇAS NECESSÁRIAS", r2))
        self.assertEqual(code, 0, out)
        code, out = self._triage(
            s2["review_id"],
            [{"severity": "major", "ref": "c.kt:3", "verdict": "aceito", "motivo": "real"}],
        )
        self.assertEqual(code, 0, out)
        self._commit_new("c.kt", "fix2\n")
        return s1, s2

    # ------------------------------------------------ troca de modo no meio da unidade

    def _set_mode(self, mode):
        cfg = self.can / ".skipper.toml"
        text = cfg.read_text(encoding="utf-8")
        for old in ("budget", "convergence"):
            text = text.replace(f'review_mode = "{old}"', f'review_mode = "{mode}"')
        cfg.write_text(text, encoding="utf-8")

    def _budget_round(self, number, filename, triage=True):
        extra = ("--correction-round", str(number)) if number > 1 else ()
        started = self.ok("review-final", "US-001", "--start", *extra)
        code, out = self._finish_text(
            started["review_id"], "## Veredito\nMUDANÇAS NECESSÁRIAS\n"
        )
        self.assertEqual(code, 0, out)
        if triage:
            code, out = self._triage(started["review_id"], [
                {"severity": "major", "ref": f"{filename}:1", "verdict": "aceito", "motivo": "real"},
            ])
            self.assertEqual(code, 0, out)
            self._commit_new(filename, f"fix{number}\n")
        return started["review_id"]

    def _legacy_cycle(self):
        state = sk_state.load_state(self.run_dir)
        return state["reviews"]["US-001#final"]["cycles"][-1]

    def test_troca_budget_convergence_preserva_orcamento_com_arbitro(self):
        self._set_mode("budget")
        self._budget_round(1, "a.kt")
        self._budget_round(2, "c.kt")
        self.assertNotIn("US-001#final", sk_state.load_state(self.run_dir).get("reviews") or {})
        # Estado de versão anterior: as tentativas não gravavam `review_mode`.
        state = sk_state.load_state(self.run_dir)
        for review in state["queue"][0]["delivery"]["reviews"]:
            review.pop("review_mode")
        sk_state.save_state(self.run_dir, state)
        self._set_mode("convergence")
        code, out = self._run_final("--start", "--correction-round", "3")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["failed"]["check"], "review_breaker_open")
        self.assertEqual(self._legacy_cycle()["legacy_rounds"], 2)
        _call_state([
            "review-structural-verdict", "--run", str(self.run_dir),
            "--unit", "US-001#final", "--verdict", "LOCAL", "--evidence", "ok",
        ])
        s3 = self.ok("review-final", "US-001", "--start", "--correction-round", "3")
        review = self.state()["delivery"]["reviews"][-1]
        self.assertEqual((review["cycle_round"], review["review_mode"]), (3, "convergence"))
        code, out = self._finish_text(
            s3["review_id"],
            structured_report("MUDANÇAS NECESSÁRIAS", [f_item("R3-1", "major", "d.kt", 1, tags=["novo"])]),
        )
        self.assertEqual(code, 0, out)
        code, out = self._triage(s3["review_id"], [
            {"severity": "major", "ref": "d.kt:1", "verdict": "aceito", "motivo": "real"},
        ])
        self.assertEqual(code, 0, out)
        self._commit_new("d.kt", "fix3\n")
        code, out = self._run_final("--start", "--correction-round", "4")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["failed"]["check"], "review_breaker_open")

    def test_troca_budget_convergence_sem_arbitro_exige_autor(self):
        self._set_profile(with_arbiter=False)
        self._set_mode("budget")
        self._budget_round(1, "a.kt")
        self._budget_round(2, "c.kt")
        self._set_mode("convergence")
        code, out = self._run_final("--start", "--correction-round", "3")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["failed"]["check"], "review_approval_required")

    def test_troca_de_modo_antes_da_triagem_nao_conta_duas_vezes(self):
        self._set_mode("budget")
        self._budget_round(1, "a.kt")
        rid = self._budget_round(2, "c.kt", triage=False)
        self._set_mode("convergence")
        code, out = self._triage(rid, [
            {"severity": "major", "ref": "c.kt:1", "verdict": "aceito", "motivo": "real"},
        ])
        self.assertEqual(code, 0, out)
        cycle = self._legacy_cycle()
        self.assertEqual(cycle["legacy_rounds"], 1)
        self.assertEqual([r["round"] for r in cycle["rounds"]], [2])
        self._commit_new("c.kt", "fix2\n")
        code, out = self._run_final("--start", "--correction-round", "3")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["failed"]["check"], "review_breaker_open")

    def test_start_recusado_antes_da_triagem_nao_conta_rodada_em_dobro(self):
        self._set_mode("budget")
        rid = self._budget_round(1, "a.kt", triage=False)
        self._set_mode("convergence")
        code, out = self._run_final("--start")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["failed"]["check"], "triage_required")
        code, out = self._triage(rid, [
            {"severity": "major", "ref": "a.kt:1", "verdict": "aceito", "motivo": "real"},
        ])
        self.assertEqual(code, 0, out)
        self._commit_new("a.kt", "fix1\n")
        self.ok("review-final", "US-001", "--start", "--correction-round", "2")
        self.assertEqual(self._legacy_cycle()["legacy_rounds"], 0)

    def test_troca_de_modo_com_revisao_em_andamento_conclui_como_budget(self):
        self._set_mode("budget")
        started = self.ok("review-final", "US-001", "--start")
        self._set_mode("convergence")
        code, out = self._finish_text(started["review_id"], "## Veredito\nAPROVAR\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["delivery"]["reviews"][-1]["verdict"], "APROVAR")

    def test_tentativa_cancelada_em_budget_nao_consome_rodada(self):
        self._set_mode("budget")
        started = self.ok("review-final", "US-001", "--start")
        code, out = self._run_final("--cancel", started["review_id"], "--reason", "queda")
        self.assertEqual(code, 0, out)
        self._set_mode("convergence")
        self.ok("review-final", "US-001", "--start")
        self.assertEqual(self.state()["delivery"]["reviews"][-1]["cycle_round"], 1)

    def test_handoff_apos_troca_pede_rodada_certa_e_leva_achados(self):
        self._set_mode("budget")
        self._budget_round(1, "a.kt")
        self._set_mode("convergence")
        fixture = Path(__file__).resolve().parent / "fixtures" / "handoff-exemplo-android.skipper.toml"
        cfg = sk_config.load_config(config=fixture)
        cfg["delivery"]["review_mode"] = "convergence"
        for _ in range(2):  # antes e depois do --start
            text = sk_handoff.render_handoff(
                cfg, "final_review", run_dir=self.run_dir, unit_id="US-001",
                vars={"run.brief_excerpt": "Brief sintético"},
            )
            self.assertIn("R2-<k>", text)
            self.assertIn("a.kt:1", text)
            if (self.state()["delivery"]["reviews"][-1]["status"]) != "running":
                self.ok("review-final", "US-001", "--start", "--correction-round", "2")

    def test_status_da_unidade_acompanha_a_revisao_final(self):
        started = self.ok("review-final", "US-001", "--start")
        self.assertEqual(self.state()["status"], "review")
        code, out = self._finish_text(
            started["review_id"],
            structured_report("MUDANÇAS NECESSÁRIAS", [f_item("R1-1", "major", "a.kt", 1)]),
        )
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["status"], "fixing")

    def test_rodada_extra_em_budget_usa_a_chave_da_unidade(self):
        self._set_mode("budget")
        self._budget_round(1, "a.kt")
        self._budget_round(2, "c.kt")
        _call_state([
            "ask-extra-round", "--run", str(self.run_dir), "--unit", "US-001", "--round", "3",
        ])
        ans = self.root / "ans-budget.txt"
        ans.write_text("autorizo rodada 3", encoding="utf-8")
        _call_state(["resume", "--run", str(self.run_dir), "--answer-file", str(ans)])
        self.ok(
            "review-final", "US-001", "--start",
            "--correction-round", "3", "--author-approved", "autorizo rodada 3",
        )

    def test_metricas_nao_contam_revisao_final_em_dobro(self):
        self._two_rounds()
        state = sk_state.load_state(self.run_dir)
        rounds = sk_metrics.unit_rounds(state, state["queue"][0])
        self.assertEqual(rounds["review"], 2)
        derived = sk_metrics.derived_review_agents(state, state["queue"][0], self.run_dir)
        self.assertEqual(len(derived), 2)

    def test_finish_exige_bloco_estruturado_em_convergence(self):
        started = self.ok("review-final", "US-001", "--start")
        code, out = self._finish_text(started["review_id"], "## Veredito\nAPROVAR\n")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["failed"]["check"], "review_findings")

    def test_rodada3_sem_ticket_abre_b4_e_local_fecha_via_comando(self):
        self._two_rounds()
        code, out = self._run_final("--start", "--correction-round", "3")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["failed"]["check"], "review_breaker_open")
        st = sk_state.load_state(self.run_dir)
        cycle = st["reviews"]["US-001#final"]["cycles"][-1]
        self.assertIn("B4", cycle["breakers"][-1]["signals"])
        verdict = _call_state([
            "review-structural-verdict",
            "--run", str(self.run_dir),
            "--unit", "US-001#final",
            "--verdict", "LOCAL",
            "--evidence", "ajuste local",
        ])
        self.assertEqual(verdict["status"], "running")
        self.assertTrue(verdict["closed"])
        s3 = self.ok("review-final", "US-001", "--start", "--correction-round", "3")
        self.assertTrue(s3["review_id"])
        rev = self.state()["delivery"]["reviews"][-1]
        self.assertTrue(rev["released_by_local"])
        self.assertIsNone(rev["author_approval"])

    def test_ticket_convergencia_libera_rodada_3_sem_autor(self):
        self._two_rounds()
        conv = _call_state([
            "converge", "--run", str(self.run_dir), "--unit", "US-001#final",
        ])
        self.assertTrue(conv["converge"], conv)
        s3 = self.ok("review-final", "US-001", "--start", "--correction-round", "3")
        self.assertTrue(s3["review_id"])
        rev = self.state()["delivery"]["reviews"][-1]
        self.assertTrue(rev["released_by_convergence"])
        self.assertIsNone(rev["author_approval"])

    def test_triagem_sem_id_prefixo_rodada1_idempotente_e_parent_r2(self):
        s1 = self.ok("review-final", "US-001", "--start")
        r1 = [f_item("R1-1", "major", "a.kt", 1)]
        code, out = self._finish_text(s1["review_id"], structured_report("MUDANÇAS NECESSÁRIAS", r1))
        self.assertEqual(code, 0, out)
        # Triagem sem `id`, com duplicata `rodada 1:` e um blocker `test-gate:`.
        payload = [
            {"severity": "minor", "ref": "a.kt:1", "verdict": "aceito", "motivo": "real"},
            {"severity": "major", "ref": "rodada 1: a.kt:1", "verdict": "aceito", "motivo": "dup"},
            {"severity": "blocker", "ref": "test-gate:run.log", "verdict": "aceito", "motivo": "gate"},
        ]
        code, out = self._triage(s1["review_id"], payload)
        self.assertEqual(code, 0, out)
        st = sk_state.load_state(self.run_dir)
        round1 = st["reviews"]["US-001#final"]["cycles"][-1]["rounds"][0]
        tri_r1 = round1["triage"]["findings"]
        # `a.kt:1` casou com R1-1 (preservando reported_severity=major) e deduplicou a cópia `rodada 1:`.
        self.assertEqual(len(tri_r1), 2)
        item_r1 = next(x for x in tri_r1 if x["id"] == "R1-1")
        self.assertEqual(item_r1["reported_severity"], "major")
        self.assertEqual(item_r1["severity"], "minor")
        # Chamada dupla direta de record_final_triage é idempotente (não duplica test-gate:).
        res2 = sk_review.record_final_triage(
            st, "US-001", sk_config.load_config(self.can), 1, payload,
            round1["head_sha"], sk_state.now_local(), key="US-001#final",
        )
        self.assertTrue(res2.get("idempotent"))
        self.assertEqual(
            len([x for x in round1["findings_structured"] if x["file"] == "test-gate:run.log"]),
            1,
        )
        # Rodada 2 referenciando `parent: "R1-1"` é aceita!
        self._commit_new("a.kt", "fix1\n")
        s2 = self.ok("review-final", "US-001", "--start", "--correction-round", "2")
        r2 = [f_item("R2-1", "major", "a.kt", 1, tags=["nao_fechado"], parent="R1-1")]
        code, out = self._finish_text(s2["review_id"], structured_report("MUDANÇAS NECESSÁRIAS", r2))
        self.assertEqual(code, 0, out)

    def test_reavaliacao_mesmo_sha_nao_bypassa_disjuntor_nem_perde_triagem(self):
        # Caso 1: major [estrutural] rejeitado -> sem pending -> retry ainda bloqueia B1.
        s1 = self.ok("review-final", "US-001", "--start")
        r1 = [f_item(
            "R1-1", "major", "a.kt", 1, tags=["estrutural"],
            structural_signal="estado_duplicado",
            why_patch_fails="duplica estado",
            alternative="store único",
        )]
        code, out = self._finish_text(s1["review_id"], structured_report("MUDANÇAS NECESSÁRIAS", r1))
        self.assertEqual(code, 0, out)
        code, out = self._triage(
            s1["review_id"],
            [{"severity": "major", "ref": "a.kt:1", "verdict": "rejeitado", "motivo": "falso positivo"}],
        )
        self.assertEqual(code, 0, out)
        code, out = self._run_final("--start")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["failed"]["check"], "review_breaker_open")

        # Caso 2: fecha B1 com LOCAL, reavalia no mesmo SHA -> ganha cycle_round=2 e preserva triagem da R1.
        _call_state([
            "review-structural-verdict", "--run", str(self.run_dir),
            "--unit", "US-001#final", "--verdict", "LOCAL", "--evidence", "ok",
        ])
        s2 = self.ok("review-final", "US-001", "--start")
        code, out = self._finish_text(s2["review_id"], structured_report("APROVAR", []))
        self.assertEqual(code, 0, out)
        st = sk_state.load_state(self.run_dir)
        rounds = st["reviews"]["US-001#final"]["cycles"][-1]["rounds"]
        self.assertEqual([r["round"] for r in rounds], [1, 2])
        self.assertTrue(rounds[0].get("triage"))

    def test_d7_sem_arbitro_em_convergence_e_pergunta_legada(self):
        self._set_profile(with_arbiter=False)
        self._two_rounds()
        code, out = self._run_final("--start", "--correction-round", "3")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["failed"]["check"], "review_approval_required")
        # ask-extra-round aceita US-001#final diretamente.
        _call_state([
            "ask-extra-round", "--run", str(self.run_dir),
            "--unit", "US-001#final", "--round", "3",
        ])
        ans = self.root / "ans-d7.txt"
        ans.write_text("autorizo rodada 3", encoding="utf-8")
        _call_state(["resume", "--run", str(self.run_dir), "--answer-file", str(ans)])
        s3 = self.ok(
            "review-final", "US-001", "--start",
            "--correction-round", "3", "--author-approved", "autorizo rodada 3",
        )
        self.assertTrue(s3["review_id"])
        # Pergunta legada REAL gravada por `ask-extra-round` antigo tem `review_key="US-001"`.
        st = sk_state.load_state(self.run_dir)
        st.setdefault("questions", []).append({
            "question_id": "q-legada",
            "reason": "review_extra",
            "status": "answered",
            "unit": "US-001",
            "review_key": "US-001",
            "round": 4,
            "answer": "autorizo legada",
        })
        q = sk_review.validate_extra_approval(
            st, "US-001", 4, "autorizo legada", key="US-001#final",
        )
        self.assertEqual(q["question_id"], "q-legada")

    def test_drift_com_e_sem_arbitro_vai_para_waiting_user(self):
        for with_arbiter in (True, False):
            with self.subTest(with_arbiter=with_arbiter):
                self._set_profile(with_arbiter=with_arbiter)
                st = sk_state.load_state(self.run_dir)
                st["status"] = "running"
                st["waiting"] = None
                st["reviews"] = {}
                st["queue"][0]["delivery"]["reviews"] = []
                st["queue"][0]["delivery"]["active_review_id"] = None
                st["queue"][0]["delivery"]["needs_correction"] = False
                st["queue"][0]["delivery"]["correction_round"] = 1
                sk_state.save_state(self.run_dir, st)
                s1 = self.ok("review-final", "US-001", "--start")
                r1 = [f_item(
                    "R1-1", "major", "a.kt", 1, tags=["estrutural"],
                    structural_signal="estado_duplicado",
                    why_patch_fails="x",
                    alternative="y",
                )]
                code, out = self._finish_text(s1["review_id"], structured_report("MUDANÇAS NECESSÁRIAS", r1))
                self.assertEqual(code, 0, out)
                # Avança HEAD com disjuntor B1 aberto -> drift!
                self._commit_new(f"drift-{with_arbiter}.kt", "drift\n")
                code, out = self._run_final("--start")
                self.assertNotEqual(code, 0)
                self.assertEqual(out["failed"]["check"], "review_breaker_open")
                st_after = sk_state.load_state(self.run_dir)
                self.assertEqual(st_after["status"], "waiting_user")
                self.assertEqual(st_after["waiting"]["reason"], "structural")
                self.assertTrue(st_after["waiting"]["head_drifted"])

    def test_estrutural_novo_ciclo_comeca_r1_sem_ticket_e_grant_extension(self):
        s1 = self.ok("review-final", "US-001", "--start")
        r1 = [f_item(
            "R1-1", "major", "a.kt", 1, tags=["estrutural"],
            structural_signal="estado_duplicado",
            why_patch_fails="duas cópias divergem",
            alternative="um único store",
        )]
        code, out = self._finish_text(s1["review_id"], structured_report("MUDANÇAS NECESSÁRIAS", r1))
        self.assertEqual(code, 0, out)
        code, out = self._triage(
            s1["review_id"],
            [{"severity": "major", "ref": "a.kt:1", "verdict": "aceito", "motivo": "real"}],
        )
        self.assertEqual(code, 0, out)
        diag = self.root / "diag.json"
        diag.write_text(json.dumps({
            "unit": "US-001#final",
            "cause": "estado duplicado",
            "corrective_action": "unificar",
            "evidence": "a.kt:1",
            "approach": "store único",
            "return_point": None,
        }), encoding="utf-8")
        verdict = _call_state([
            "review-structural-verdict", "--run", str(self.run_dir),
            "--unit", "US-001#final", "--verdict", "ESTRUTURAL",
            "--evidence", "desenho quebrado", "--diagnosis-file", str(diag),
        ])
        self.assertEqual(verdict["status"], "waiting_user")
        answer = self.root / "ans.txt"
        answer.write_text("ESTRUTURAL", encoding="utf-8")
        _call_state([
            "resume", "--run", str(self.run_dir),
            "--answer-file", str(answer), "--diagnosis-file", str(diag),
        ])
        st_after = sk_state.load_state(self.run_dir)
        self.assertEqual(len(st_after["reviews"]["US-001#final"]["cycles"]), 2)
        self.assertEqual(len(self.state()["delivery"].get("correction_extensions") or []), 1)
        # Primeiro round do ciclo 2 não exige ticket, grava cycle_round=1,
        # e o prompt `final_review` renderiza `R1-<k>` (não `R2-<k>` do correction_round global).
        self._commit_new("refactor.kt", "unified store\n")
        s_new = self.ok("review-final", "US-001", "--start", "--correction-round", "2")
        rec = self.state()["delivery"]["reviews"][-1]
        self.assertEqual(rec["cycle_round"], 1)
        self.assertFalse(rec.get("released_by_convergence"))
        self.assertTrue(s_new["review_id"])
        fixture = Path(__file__).resolve().parent / "fixtures" / "handoff-exemplo-android.skipper.toml"
        cfg = sk_config.load_config(config=fixture)
        cfg["delivery"]["review_mode"] = "convergence"
        brief = self.root / "brief-c2.md"
        brief.write_text("Brief ciclo 2.\n", encoding="utf-8")
        self.ok("artifacts", "US-001", "--brief", str(brief))
        rendered_c2 = sk_handoff.render_handoff(
            cfg, "final_review", run_dir=self.run_dir, unit_id="US-001",
            vars={"run.brief_excerpt": "Brief ciclo 2"},
        )
        self.assertIn("R1-<k>", rendered_c2)
        self.assertNotIn("R2-<k>", rendered_c2)
        code, out = self._finish_text(
            s_new["review_id"],
            structured_report("MUDANÇAS NECESSÁRIAS", [f_item("R1-1", "minor", "refactor.kt", 1)]),
        )
        self.assertEqual(code, 0, out)

    def test_pergunta_explicita_final_nao_autoriza_regular_nem_integracao(self):
        st = sk_state.load_state(self.run_dir)
        st.setdefault("questions", []).append({
            "question_id": "q-final-only",
            "reason": "review_extra",
            "status": "answered",
            "unit": "US-001",
            "review_key": "US-001#final",
            "round": 3,
            "answer": "autorizo so final",
        })
        with self.assertRaises(sk_review.ReviewError):
            sk_review.validate_extra_approval(st, "US-001", 3, "autorizo so final")
        with self.assertRaises(sk_review.ReviewError):
            sk_review.validate_extra_approval(
                st, "US-001", 3, "autorizo so final", key="US-001#final@int-42"
            )
        q_ok = sk_review.validate_extra_approval(
            st, "US-001", 3, "autorizo so final", key="US-001#final"
        )
        self.assertEqual(q_ok["question_id"], "q-final-only")

    def test_triagem_rodada2_test_gate_idempotente(self):
        self._two_rounds()
        st = sk_state.load_state(self.run_dir)
        round2 = st["reviews"]["US-001#final"]["cycles"][-1]["rounds"][1]
        payload = [
            {"severity": "major", "ref": "c.kt:3", "verdict": "aceito", "motivo": "real"},
            {"severity": "blocker", "ref": "test-gate:r2.log", "verdict": "aceito", "motivo": "falhou"},
        ]
        res1 = sk_review.record_final_triage(
            st, "US-001", sk_config.load_config(self.can), 2, payload,
            round2["head_sha"], sk_state.now_local(), key="US-001#final",
        )
        res2 = sk_review.record_final_triage(
            st, "US-001", sk_config.load_config(self.can), 2, payload,
            round2["head_sha"], sk_state.now_local(), key="US-001#final",
        )
        self.assertTrue(res2.get("idempotent"), (res1, res2))
        tg = [x for x in res1["findings"] if x["ref"] == "test-gate:r2.log"]
        self.assertEqual(tg[0]["tags"], ["novo"])

    def test_review_limit_real_em_start_grava_error_e_resume_abre_ciclo(self):
        cfg_path = self.can / ".skipper.toml"
        txt = cfg_path.read_text(encoding="utf-8")
        txt = txt.replace("[delivery]\n", "[delivery]\nreview_hard_cap = 2\nreview_total_cap = 4\n", 1)
        cfg_path.write_text(txt, encoding="utf-8")
        self._two_rounds()
        code, out = self._run_final("--start", "--correction-round", "3")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["failed"]["check"], "review_limit")
        st_err = sk_state.load_state(self.run_dir)
        self.assertEqual(st_err["status"], "error")
        self.assertEqual(st_err["error"]["step"], "review_limit")
        self.assertEqual(st_err["error"]["unit"], "US-001#final")
        ans = self.root / "ans-rl-real.txt"
        ans.write_text("ESTRUTURAL", encoding="utf-8")
        diag = self.root / "diag-rl-real.json"
        diag.write_text(json.dumps({
            "unit": "US-001#final",
            "cause": "teto real",
            "corrective_action": "redesenhar",
            "evidence": "c.kt:3",
        }), encoding="utf-8")
        _call_state([
            "resume", "--run", str(self.run_dir),
            "--answer-file", str(ans), "--diagnosis-file", str(diag),
        ])
        st_after = sk_state.load_state(self.run_dir)
        self.assertEqual(st_after["status"], "running")
        self.assertEqual(len(st_after["reviews"]["US-001#final"]["cycles"]), 2)

    def test_resume_review_limit_android_abre_ciclo_na_chave_final(self):
        st = sk_state.load_state(self.run_dir)
        st["status"] = "error"
        st["error"] = {"step": "review_limit", "unit": "US-001#final", "reason": "teto"}
        sk_state.save_state(self.run_dir, st)
        ans = self.root / "ans-lim.txt"
        ans.write_text("ESTRUTURAL", encoding="utf-8")
        diag = self.root / "diag-lim.json"
        diag.write_text(json.dumps({
            "unit": "US-001#final",
            "cause": "teto atingido",
            "corrective_action": "simplificar",
            "evidence": "a.kt:1",
        }), encoding="utf-8")
        _call_state([
            "resume", "--run", str(self.run_dir),
            "--answer-file", str(ans), "--diagnosis-file", str(diag),
        ])
        st_after = sk_state.load_state(self.run_dir)
        self.assertIn("US-001#final", st_after["reviews"])
        self.assertNotIn("US-001", st_after["reviews"])
        self.assertEqual(len(self.state()["delivery"].get("correction_extensions") or []), 1)

    def test_merged_pending_validation_isolada_em_final_at_integration(self):
        int_wt = self.root / "int-wt"
        sh(self.wt, "git", "worktree", "add", "-b", "int-42", str(int_wt), "HEAD")
        Path(int_wt, "int.kt").write_text("integration commit\n", encoding="utf-8")
        sh(int_wt, "git", "add", "int.kt")
        sh(int_wt, "git", "commit", "-qm", "integration head")
        int_head = sh(int_wt, "git", "rev-parse", "HEAD")

        st = sk_state.load_state(self.run_dir)
        outer = st["queue"][0]["delivery"]
        inner = copy.deepcopy(outer)
        inner["candidate"]["id"] = "cand-int-42"
        inner["candidate"]["identity"]["integration_id"] = "int-42"
        inner["candidate"]["identity"]["branch"] = "int-42"
        inner["candidate"]["identity"]["head_sha"] = int_head
        inner["reviews"] = []
        inner["active_review_id"] = None
        inner["needs_correction"] = False
        inner["verification"] = {"candidate_id": inner["candidate"]["id"], "passed": True, "commands": []}
        merge_head = int_head
        receipt = {"merged": True, "merge_commit": merge_head, "merged_at": "2026-12-21T00:00:00-03:00"}
        outer["merge"] = {"receipt": receipt}
        outer["phase"] = "merged_pending_validation"
        outer["integration"] = {
            "validation": inner,
            "worktree": str(int_wt),
            "branch": "int-42",
            "merge_commit": merge_head,
        }
        st["reviews"] = {"US-001#final": {"unit": "US-001", "cycles": [{"cycle": 1, "rounds": [], "breakers": []}]}}
        sk_state.save_state(self.run_dir, st)

        from unittest import mock
        from delivery_profiles import android_candidate as ac
        with mock.patch.object(ac, "observe_integration", return_value=inner["candidate"]["identity"]), \
             mock.patch.object(ac.AndroidCandidateProfile, "review_worktree", return_value=int_wt):
            s1 = self.ok("review-final", "US-001", "--start")
            r1 = [f_item(
                "R1-1", "major", "a.kt", 1, tags=["estrutural"],
                structural_signal="estado_duplicado",
                why_patch_fails="x",
                alternative="y",
            )]
            code, out = self._finish_text(s1["review_id"], structured_report("MUDANÇAS NECESSÁRIAS", r1))
            self.assertEqual(code, 0, out)
        st_mid = sk_state.load_state(self.run_dir)
        self.assertIn("US-001#final@int-42", st_mid["reviews"])
        self.assertEqual(st_mid["reviews"]["US-001#final"]["cycles"][0]["rounds"], [])
        self.assertEqual(st_mid["reviews"]["US-001#final@int-42"]["worktree"], str(int_wt))
        fixture = Path(__file__).resolve().parent / "fixtures" / "handoff-exemplo-android.skipper.toml"
        cfg = sk_config.load_config(config=fixture)
        cfg["delivery"]["review_mode"] = "convergence"
        rendered_fr = sk_handoff.render_handoff(
            cfg, "final_review", run_dir=self.run_dir, unit_id="US-001",
            vars={"run.brief_excerpt": "Brief int"},
        )
        self.assertIn("cand-int-42", rendered_fr)
        self.assertIn(int_head, rendered_fr)
        self.assertIn("Branch: int-42", rendered_fr)
        rendered_arb = sk_handoff.render_handoff(
            cfg, "arbiter_structural", run_dir=self.run_dir, unit_id="US-001#final@int-42",
        )
        self.assertIn(str(int_wt), rendered_arb)
        diag = self.root / "diag-int.json"
        diag.write_text(json.dumps({
            "unit": "US-001#final@int-42",
            "cause": "integração",
            "corrective_action": "corrigir",
            "evidence": "a.kt:1",
            "approach": "isolar integração",
            "return_point": int_head,
        }), encoding="utf-8")
        verdict = _call_state([
            "review-structural-verdict", "--run", str(self.run_dir),
            "--unit", "US-001#final@int-42", "--verdict", "ESTRUTURAL",
            "--evidence", "falha integração", "--diagnosis-file", str(diag),
        ])
        self.assertFalse(verdict.get("head_drifted"))
        ans = self.root / "ans-int.txt"
        ans.write_text("ESTRUTURAL", encoding="utf-8")
        _call_state([
            "resume", "--run", str(self.run_dir),
            "--answer-file", str(ans), "--diagnosis-file", str(diag),
        ])
        outer_after = self.state()["delivery"]
        self.assertEqual(len(outer_after.get("correction_extensions") or []), 0)
        self.assertEqual(
            len(outer_after["integration"]["validation"].get("correction_extensions") or []),
            1,
        )

    def test_final_review_renderizado_do_estado_round1_e_round2(self):
        brief = self.root / "brief.md"
        brief.write_text("Brief sintético Android.\n", encoding="utf-8")
        self.ok("artifacts", "US-001", "--brief", str(brief))
        fixture = Path(__file__).resolve().parent / "fixtures" / "handoff-exemplo-android.skipper.toml"
        cfg = sk_config.load_config(config=fixture)
        cfg["delivery"]["review_mode"] = "convergence"
        rendered_r1 = sk_handoff.render_handoff(
            cfg, "final_review", run_dir=self.run_dir, unit_id="US-001",
            vars={"run.brief_excerpt": "Brief sintético"},
        )
        self.assertIn("R1-<k>", rendered_r1)
        self.assertNotIn("Rrevisão final", rendered_r1)
        # Completa R1 e renderiza R2: precisa pedir nao_fechado/novo e listar achados anteriores.
        s1 = self.ok("review-final", "US-001", "--start")
        r1 = [f_item("R1-1", "major", "a.kt", 1)]
        code, out = self._finish_text(s1["review_id"], structured_report("MUDANÇAS NECESSÁRIAS", r1))
        self.assertEqual(code, 0, out)
        code, out = self._triage(
            s1["review_id"],
            [{"severity": "major", "ref": "a.kt:1", "verdict": "aceito", "motivo": "real"}],
        )
        self.assertEqual(code, 0, out)
        rendered_r2 = sk_handoff.render_handoff(
            cfg, "final_review", run_dir=self.run_dir, unit_id="US-001",
            vars={"run.brief_excerpt": "Brief sintético"},
        )
        self.assertIn("R2-<k>", rendered_r2)
        self.assertIn("nao_fechado", rendered_r2)
        self.assertIn("R1-1", rendered_r2)

    def test_test_gate_blocker_entra_em_findings_structured(self):
        s1 = self.ok("review-final", "US-001", "--start")
        code, out = self._finish_text(s1["review_id"], structured_report("APROVAR", []))
        self.assertEqual(code, 0, out)
        code, out = self._triage(
            s1["review_id"],
            [{"severity": "blocker", "ref": "test-gate:run.log", "verdict": "aceito", "motivo": "falhou"}],
            paired=True,
        )
        self.assertEqual(code, 0, out)
        st = sk_state.load_state(self.run_dir)
        round_rec = st["reviews"]["US-001#final"]["cycles"][-1]["rounds"][-1]
        self.assertTrue(any(f["file"] == "test-gate:run.log" for f in round_rec["findings_structured"]))

    def test_final_review_template_inclui_estruturado_em_convergence(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "handoff-exemplo-android.skipper.toml"
        cfg = sk_config.load_config(config=fixture)
        cfg["delivery"]["review_mode"] = "convergence"
        rendered = sk_handoff.render_handoff(cfg, "final_review")
        self.assertIn("Abordagem primeiro", rendered)
        self.assertIn("## Achados (estruturado)", rendered)


class BugStepsConvergenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "-b", "main", str(self.repo)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "t@t.local"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Test"], check=True)
        (self.repo / "src.txt").write_text("base\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "src.txt"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", "base"], check=True)
        self.head = subprocess.check_output(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True
        ).strip()
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        unit = sk_state.queue_from_resolved([{"id": "BUG-001"}])[0]
        unit["worktree"] = str(self.repo)
        unit["branch"] = "main"
        self.state = {
            "status": "running",
            "scope": {"kind": "bugs"},
            "current_us": None,
            "repo": {"canonical_dir": str(self.repo)},
            "profile": {
                "harness": "opencode",
                "roles": {
                    "implementer": {"model": "m", "effort": "high"},
                    "reviewer": {"model": "r", "effort": "high"},
                    "arbiter": {"model": "a", "effort": "high"},
                },
            },
            "queue": [unit],
        }
        sk_state.save_state(self.run_dir, self.state)
        plan = self.root / "plan.json"
        plan.write_text(json.dumps([{"id": "E1", "title": "Etapa 1", "briefing": "Critério"}]))
        self._state_ok("steps-plan", "--run", str(self.run_dir), "--unit", "BUG-001", "--file", str(plan))

    def _state_ok(self, *args):
        return _call_state(args, expect_ok=True)

    def _state_fail(self, *args):
        _, err = _call_state(args, expect_ok=False)
        return err

    def test_etapa_reserva_antes_triage_protegida_e_disjuntor_bloqueia_fix(self):
        self._state_ok(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001",
            "--step", "E1", "--action", "start", "--commit", self.head,
        )
        self._state_ok("review-begin", "--run", str(self.run_dir), "--unit", "BUG-001#E1")
        self._state_ok(
            "review-bind", "--run", str(self.run_dir), "--unit", "BUG-001#E1",
            "--round", "1", "--reviewer-id", "rev-e1-1",
        )
        report_src = self.root / "rep1.md"
        report_src.write_text(
            structured_report("MUDANÇAS NECESSÁRIAS", [
                f_item(
                    "R1-1", "major", "src.txt", 1, tags=["estrutural"],
                    structural_signal="fallback_silencioso",
                    why_patch_fails="esconde erro",
                    alternative="retornar erro explícito",
                ),
            ]),
            encoding="utf-8",
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            code = sk_unit.main([
                "review-report", "--run", str(self.run_dir), "--unit", "BUG-001",
                "--step", "E1", "--round", "1", "--text-file", str(report_src),
            ])
        self.assertEqual(code, 0)
        rep_out = json.loads(buf.getvalue())
        self.assertIn("BUG-001_u23_E1-c1-r1.md", rep_out["report_path"])
        self._state_ok(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001", "--step", "E1",
            "--action", "review", "--reviewer-id", "rev-e1-1",
            "--report", rep_out["report_path"], "--review-result", "changes",
        )
        st = sk_state.load_state(self.run_dir)
        self.assertEqual(len(st["reviews"]["BUG-001#E1"]["cycles"][0]["rounds"]), 1)
        err = self._state_fail(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001",
            "--step", "E1", "--action", "fix",
        )
        self.assertIn("review_breaker_open", err)
        tri = self.root / "tri.json"
        tri.write_text(json.dumps([{"id": "R1-1", "verdict": "aceito", "motivo": "real"}]))
        self._state_ok(
            "review-triage", "--run", str(self.run_dir), "--unit", "BUG-001#E1",
            "--round", "1", "--findings-file", str(tri),
        )
        st = sk_state.load_state(self.run_dir)
        step_findings = st["queue"][0]["execution_plan"]["steps"][0]["findings"]
        self.assertEqual(step_findings[0]["id"], "R1-1")
        err = self._state_fail(
            "set", "--run", str(self.run_dir),
            "queue.0.execution_plan.steps.0.findings", "[]",
        )
        self.assertIn("campo protegido", err)

    def test_step_fix_persiste_b4_com_arbitro(self):
        self._state_ok(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001",
            "--step", "E1", "--action", "start", "--commit", self.head,
        )
        for rno in (1, 2):
            rep = self.root / f"fix-r{rno}.md"
            findings = [f_item(f"R{rno}-1", "major", "src.txt", 1, tags=(["novo"] if rno == 2 else []))]
            rep.write_text(structured_report("MUDANÇAS NECESSÁRIAS", findings), encoding="utf-8")
            self._state_ok(
                "step", "--run", str(self.run_dir), "--unit", "BUG-001", "--step", "E1",
                "--action", "review", "--reviewer-id", f"rev-{rno}",
                "--report", str(rep), "--review-result", "changes",
            )
            if rno == 1:
                self._state_ok(
                    "step", "--run", str(self.run_dir), "--unit", "BUG-001",
                    "--step", "E1", "--action", "fix",
                )
        err = self._state_fail(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001",
            "--step", "E1", "--action", "fix",
        )
        self.assertIn("review_breaker_open", err)
        st = sk_state.load_state(self.run_dir)
        breakers = st["reviews"]["BUG-001#E1"]["cycles"][-1]["breakers"]
        self.assertTrue(any("B4" in b["signals"] for b in breakers))

    def test_step_review_recusa_revisor_divergente_e_relatorio_nao_estruturado(self):
        self._state_ok(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001",
            "--step", "E1", "--action", "start", "--commit", self.head,
        )
        self._state_ok("review-begin", "--run", str(self.run_dir), "--unit", "BUG-001#E1")
        self._state_ok(
            "review-bind", "--run", str(self.run_dir), "--unit", "BUG-001#E1",
            "--round", "1", "--reviewer-id", "rev-bound",
        )
        bad_rep = self.root / "bad.md"
        bad_rep.write_text("## Veredito\nAPROVAR\n", encoding="utf-8")
        err = self._state_fail(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001", "--step", "E1",
            "--action", "review", "--reviewer-id", "rev-outro",
            "--report", str(bad_rep), "--review-result", "approved",
        )
        self.assertIn("reviewer_mismatch", err)
        err2 = self._state_fail(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001", "--step", "E1",
            "--action", "review", "--reviewer-id", "rev-bound",
            "--report", str(bad_rep), "--review-result", "approved",
        )
        self.assertIn("review_findings", err2)

    def test_step_review_direto_abre_b1_e_recusa_veredito_divergente(self):
        self._state_ok(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001",
            "--step", "E1", "--action", "start", "--commit", self.head,
        )
        rep = self.root / "step-b1.md"
        rep.write_text(
            structured_report("MUDANÇAS NECESSÁRIAS", [
                f_item(
                    "R1-1", "major", "src.txt", 1, tags=["estrutural"],
                    structural_signal="estado_duplicado",
                    why_patch_fails="duplica estado",
                    alternative="fonte única",
                ),
            ]),
            encoding="utf-8",
        )
        err_div = self._state_fail(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001", "--step", "E1",
            "--action", "review", "--reviewer-id", "rev-div",
            "--report", str(rep), "--review-result", "approved",
        )
        self.assertIn("diverge", err_div)
        self._state_ok(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001", "--step", "E1",
            "--action", "review", "--reviewer-id", "rev-b1",
            "--report", str(rep), "--review-result", "changes",
        )
        st = sk_state.load_state(self.run_dir)
        cycle = st["reviews"]["BUG-001#E1"]["cycles"][-1]
        self.assertTrue(any("B1" in b["signals"] for b in cycle["breakers"]))
        err_fix = self._state_fail(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001",
            "--step", "E1", "--action", "fix",
        )
        self.assertIn("review_breaker_open", err_fix)

    def test_shadow_com_etapa_de_bug_grava_na_chave_certa(self):
        (self.repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n\n[delivery]\nreview_mode = "shadow"\n',
            encoding="utf-8",
        )
        st = sk_state.load_state(self.run_dir)
        st["review_mode_override"] = "shadow"
        sk_state.save_state(self.run_dir, st)
        for rno in (1, 2):
            self._state_ok("review-begin", "--run", str(self.run_dir), "--unit", "BUG-001#E1")
            self._state_ok(
                "review-bind", "--run", str(self.run_dir), "--unit", "BUG-001#E1",
                "--round", str(rno), "--reviewer-id", f"sh-rev-{rno}",
            )
            rep = self.root / f"sh-{rno}.md"
            rep.write_text(structured_report("APROVAR", []), encoding="utf-8")
            self._state_ok(
                "review-complete", "--run", str(self.run_dir), "--unit", "BUG-001#E1",
                "--round", str(rno), "--report", str(rep), "--result", "approved",
            )
        _call_state([
            "ask-extra-round", "--run", str(self.run_dir),
            "--unit", "BUG-001", "--step", "E1", "--round", "3",
        ])
        ans = self.root / "ans-sh.txt"
        ans.write_text("autorizo shadow", encoding="utf-8")
        _call_state(["resume", "--run", str(self.run_dir), "--answer-file", str(ans)])
        self._state_ok(
            "review-begin", "--run", str(self.run_dir), "--unit", "BUG-001#E1",
            "--author-approved", "autorizo shadow",
        )
        st_after = sk_state.load_state(self.run_dir)
        self.assertNotIn("BUG-001", st_after["reviews"])
        cycle = st_after["reviews"]["BUG-001#E1"]["cycles"][-1]
        self.assertTrue(any("B4" in b["signals"] for b in cycle.get("shadow_breakers") or []))

    def test_handoff_etapa_reviewer_round_e_arbiter_structural(self):
        self._state_ok(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001",
            "--step", "E1", "--action", "start", "--commit", self.head,
        )
        rep = self.root / "h-r1.md"
        rep.write_text(
            structured_report("MUDANÇAS NECESSÁRIAS", [
                f_item(
                    "R1-1", "major", "src.txt", 1, tags=["estrutural"],
                    structural_signal="estado_duplicado",
                    why_patch_fails="x",
                    alternative="y",
                )
            ]),
            encoding="utf-8",
        )
        self._state_ok(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001", "--step", "E1",
            "--action", "review", "--reviewer-id", "h-rev-1",
            "--report", str(rep), "--review-result", "changes",
        )
        tri = self.root / "h-tri.json"
        tri.write_text(json.dumps([{"id": "R1-1", "verdict": "aceito", "motivo": "real"}]))
        self._state_ok(
            "review-triage", "--run", str(self.run_dir), "--unit", "BUG-001#E1",
            "--round", "1", "--findings-file", str(tri),
        )
        out_rr = io.StringIO()
        err_rr = io.StringIO()
        fixture = Path(__file__).resolve().parent / "fixtures" / "handoff-exemplo.skipper.toml"
        with contextlib.redirect_stdout(out_rr), contextlib.redirect_stderr(err_rr):
            code = sk_handoff.main([
                "render", "--config", str(fixture), "--run", str(self.run_dir),
                "--role", "reviewer_round", "--unit", "BUG-001", "--step", "E1", "--round", "2",
                "--var", "unit.block=BUG-001 E1",
            ])
        self.assertEqual(code, 0, err_rr.getvalue())
        self.assertIn("rodada 2", out_rr.getvalue().casefold())
        out_arb = io.StringIO()
        err_arb = io.StringIO()
        with contextlib.redirect_stdout(out_arb), contextlib.redirect_stderr(err_arb):
            code = sk_handoff.main([
                "render", "--config", str(fixture), "--run", str(self.run_dir),
                "--role", "arbiter_structural", "--unit", "BUG-001#E1",
                "--var", "unit.block=BUG-001 E1",
            ])
        self.assertEqual(code, 0, err_arb.getvalue())
        self.assertIn("B1", out_arb.getvalue())


if __name__ == "__main__":
    unittest.main()
