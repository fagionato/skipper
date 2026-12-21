#!/usr/bin/env python3
"""D18: convergence universal — Android (android_candidate) e etapas de bug (execution_plan)."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sk_config
import sk_delivery
import sk_handoff
import sk_review
import sk_state
import sk_unit
from test_sk_unit import Base, sh


def structured_report(verdict, findings):
    return (
        f"## Veredito\n{verdict}\n\n"
        "## Achados\n"
        + ("\n".join(f"{i}. [{f['id']}][{f['severity']}] {f['file']}:{f['line']} — x"
                     for i, f in enumerate(findings, 1)) if findings else "Nenhum.")
        + "\n\n## Achados (estruturado)\n```json\n"
        + json.dumps(findings, ensure_ascii=False, indent=2)
        + "\n```\n"
    )


def f_item(fid, severity="major", file="a.kt", line=10, tags=None, parent=None,
           out_of_scope=False, **extra):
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


class AndroidConvergenceTests(Base):
    def setUp(self):
        super().setUp()
        # Ativa convergence (sem fallback) e perfil com arbiter.
        cfg = self.can / ".skipper.toml"
        text = cfg.read_text(encoding="utf-8")
        text = text.replace('review_mode = "budget"', 'review_mode = "convergence"')
        cfg.write_text(text, encoding="utf-8")
        self.wt = self.android_with_pr(foundation=False)
        state = sk_state.load_state(self.run_dir)
        state["profile"] = {
            "harness": "opencode",
            "roles": {
                "implementer": {"model": "m", "effort": "high"},
                "reviewer": {"model": "r", "effort": "high"},
                "arbiter": {"model": "a", "effort": "high"},
            },
        }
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

    def test_finish_exige_bloco_estruturado_em_convergence(self):
        started = self.ok("review-final", "US-001", "--start")
        code, out = self._finish_text(started["review_id"], "## Veredito\nAPROVAR\n")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["failed"]["check"], "review_findings")

    def test_convergencia_libera_rodada_3_sem_autor_e_bloqueia_sem_ticket(self):
        # Rodada 1: 2 majors.
        s1 = self.ok("review-final", "US-001", "--start")
        r1_findings = [f_item("R1-1", "major", "a.kt", 1), f_item("R1-2", "major", "b.kt", 2)]
        code, out = self._finish_text(
            s1["review_id"], structured_report("MUDANÇAS NECESSÁRIAS", r1_findings)
        )
        self.assertEqual(code, 0, out)
        code, out = self._triage(
            s1["review_id"],
            [
                {"id": "R1-1", "severity": "major", "ref": "a.kt:1", "verdict": "aceito", "motivo": "real"},
                {"id": "R1-2", "severity": "major", "ref": "b.kt:2", "verdict": "aceito", "motivo": "real"},
                # Duplicado da rodada 1 pareada deve ser deduplicado nas contagens.
                {"id": "R1-1", "severity": "major", "ref": "rodada 1: a.kt:1", "verdict": "aceito", "motivo": "dup"},
            ],
        )
        self.assertEqual(code, 0, out)
        # Rodada 2 (dentro do orçamento): 1 major novo.
        self._commit_new("a.kt", "fix1\n")
        s2 = self.ok("review-final", "US-001", "--start", "--correction-round", "2")
        r2_findings = [f_item("R2-1", "major", "c.kt", 3, tags=["novo"])]
        code, out = self._finish_text(
            s2["review_id"], structured_report("MUDANÇAS NECESSÁRIAS", r2_findings)
        )
        self.assertEqual(code, 0, out)
        code, out = self._triage(
            s2["review_id"],
            [{"id": "R2-1", "severity": "major", "ref": "c.kt:3", "verdict": "aceito", "motivo": "real", "tags": ["novo"]}],
        )
        self.assertEqual(code, 0, out)
        # Rodada 3 SEM ticket -> abre B4 e recusa.
        self._commit_new("c.kt", "fix2\n")
        code, out = self._run_final("--start", "--correction-round", "3")
        self.assertNotEqual(code, 0)
        self.assertEqual(out["failed"]["check"], "review_breaker_open")
        st = sk_state.load_state(self.run_dir)
        cycle = st["reviews"]["US-001#final"]["cycles"][-1]
        self.assertIn("B4", cycle["breakers"][-1]["signals"])
        # Fecha B4 manualmente via resume? Não — vamos testar novo caso com ticket válido!

        # Reseta disjuntor para validar liberação automática por ticket válido.
        cycle["breakers"] = []
        sk_state.save_state(self.run_dir, st)
        conv = sk_review.converge(
            st, "US-001", sk_config.load_config(self.can), sk_state.now_local(),
            key="US-001#final",
        )
        self.assertTrue(conv["converge"], conv)
        sk_state.save_state(self.run_dir, st)
        s3 = self.ok("review-final", "US-001", "--start", "--correction-round", "3")
        self.assertTrue(s3["review_id"])
        rev = self.state()["delivery"]["reviews"][-1]
        self.assertTrue(rev["released_by_convergence"])
        self.assertIsNone(rev["author_approval"])

    def test_estrutural_na_revisao_final_abre_b1_e_resume_concede_extensao(self):
        s1 = self.ok("review-final", "US-001", "--start")
        r1 = [f_item(
            "R1-1", "major", "a.kt", 1, tags=["estrutural"],
            structural_signal="estado_duplicado",
            why_patch_fails="duas cópias divergem",
            alternative="um único store",
        )]
        code, out = self._finish_text(
            s1["review_id"], structured_report("MUDANÇAS NECESSÁRIAS", r1)
        )
        self.assertEqual(code, 0, out)
        st = sk_state.load_state(self.run_dir)
        cycle = st["reviews"]["US-001#final"]["cycles"][-1]
        self.assertEqual(cycle["breakers"][0]["signals"], ["B1"])
        # Árbitro dá ESTRUTURAL -> waiting_user -> resume abre ciclo 2 e extensão Android.
        res = sk_review.apply_structural_verdict(
            st, "US-001", sk_config.load_config(self.can),
            {
                "verdict": "ESTRUTURAL",
                "evidence": "desenho quebrado",
                "diagnosis": {
                    "cause": "estado duplicado",
                    "corrective_action": "unificar",
                    "evidence": "a.kt:1",
                    "approach": "store único",
                    "return_point": None,
                },
            },
            sk_state.now_local(),
            key="US-001#final",
        )
        self.assertEqual(res["status"], "waiting_user")
        st["waiting"] = res["waiting"]
        st["status"] = "waiting_user"
        sk_state.save_state(self.run_dir, st)
        answer = self.root / "ans.txt"
        answer.write_text("ESTRUTURAL", encoding="utf-8")
        diag = self.root / "diag.json"
        diag.write_text(json.dumps({
            "unit": "US-001#final",
            "cause": "estado duplicado",
            "corrective_action": "unificar",
            "evidence": "a.kt:1",
        }), encoding="utf-8")
        parsed = sk_state.build_parser().parse_args([
            "resume", "--run", str(self.run_dir),
            "--answer-file", str(answer), "--diagnosis-file", str(diag),
        ])
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(parsed.func(parsed), 0)
        st_after = sk_state.load_state(self.run_dir)
        self.assertEqual(len(st_after["reviews"]["US-001#final"]["cycles"]), 2)
        self.assertEqual(len(self.state()["delivery"].get("correction_extensions") or []), 1)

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
        import subprocess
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
        parsed = sk_state.build_parser().parse_args(list(args))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            code = parsed.func(parsed)
        self.assertEqual(code, 0)
        return json.loads(buf.getvalue()) if buf.getvalue().strip() else None

    def _state_fail(self, *args):
        parsed = sk_state.build_parser().parse_args(list(args))
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit):
                parsed.func(parsed)
        return err.getvalue()

    def test_etapa_reserva_antes_triage_protegida_e_disjuntor_bloqueia_fix(self):
        self._state_ok(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001",
            "--step", "E1", "--action", "start", "--commit", self.head,
        )
        # Reserva com chave BUG-001#E1 ANTES de lançar o revisor.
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
        # step --action review reaproveita a rodada reservada sem consumir outra!
        self._state_ok(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001", "--step", "E1",
            "--action", "review", "--reviewer-id", "rev-e1-1",
            "--report", rep_out["report_path"], "--review-result", "changes",
        )
        st = sk_state.load_state(self.run_dir)
        self.assertEqual(len(st["reviews"]["BUG-001#E1"]["cycles"][0]["rounds"]), 1)
        # Disjuntor B1 está aberto -> bloqueia step --action fix!
        err = self._state_fail(
            "step", "--run", str(self.run_dir), "--unit", "BUG-001",
            "--step", "E1", "--action", "fix",
        )
        self.assertIn("review_breaker_open", err)
        # review-triage projeta em step["findings"].
        tri = self.root / "tri.json"
        tri.write_text(json.dumps([
            {"id": "R1-1", "verdict": "aceito", "motivo": "real"}
        ]))
        self._state_ok(
            "review-triage", "--run", str(self.run_dir), "--unit", "BUG-001#E1",
            "--round", "1", "--findings-file", str(tri),
        )
        st = sk_state.load_state(self.run_dir)
        step_findings = st["queue"][0]["execution_plan"]["steps"][0]["findings"]
        self.assertEqual(step_findings[0]["id"], "R1-1")
        # Edição manual de execution_plan.steps.0.findings é recusada (protected_evidence).
        err = self._state_fail(
            "set", "--run", str(self.run_dir),
            "queue.0.execution_plan.steps.0.findings", "[]",
        )
        self.assertIn("campo protegido", err)


if __name__ == "__main__":
    unittest.main()
