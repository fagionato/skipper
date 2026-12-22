#!/usr/bin/env python3
"""Runner Codex (implementador, revisor, árbitro), com um `codex` falso: nenhum modelo, rede ou custo."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_codex_runner as runner
import sk_handoff
import sk_opencode_runner
import sandbox_probe
import sk_quota
import sk_state

SESSION = "01a1d5f7-5551-7c53-95e8-f6776905c1e5"
MODEL, EFFORT = "gpt-6.1-sol", "xhigh"

FAKE = """#!{python}
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
spec = json.load(open(os.path.join(here, "spec.json")))
args = sys.argv[1:]
stdin = sys.stdin.read() if args[:1] == ["exec"] else ""
with open(os.path.join(here, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps({{"args": args, "cwd": os.getcwd(), "stdin": stdin,
                         "env": sorted(os.environ)}}) + "\\n")


def emit(event):
    print(json.dumps(event), flush=True)


def opt(flag):
    return args[args.index(flag) + 1]


if args[:1] == ["--version"]:
    print("codex-cli 0.0-test")
elif args[:2] == ["login", "status"]:
    print("Logged in using ChatGPT")
elif args[:1] == ["exec"]:
    configs = dict(c.split("=", 1) for c in [args[i + 1] for i, a in enumerate(args) if a == "-c"])
    effort = json.loads(configs["model_reasoning_effort"])
    full = "--dangerously-bypass-approvals-and-sandbox" in args
    cwd = opt("-C") if "-C" in args else os.getcwd()
    sid = spec.get("session", "{session}")
    day = os.path.join(os.environ["CODEX_HOME"], "sessions", "2026", "11", "13")
    os.makedirs(day, exist_ok=True)
    turn = {{"model": spec.get("model", opt("-m")), "effort": spec.get("effort", effort),
             "cwd": cwd, "approval_policy": "never",
             "sandbox_policy": {{"type": spec.get("sandbox", "danger-full-access" if full else opt("-s"))}}}}
    with open(os.path.join(day, "rollout-2026-11-13T00-00-00-" + sid + ".jsonl"), "w") as fh:
        fh.write(json.dumps({{"type": "session_meta", "payload": {{"id": sid, "cwd": cwd,
                             "originator": "codex_exec"}}}}) + "\\n")
        fh.write(json.dumps({{"type": "turn_context", "payload": turn}}) + "\\n")
    emit({{"type": "thread.started", "thread_id": sid}})
    emit({{"type": "turn.started"}})
    if spec["scenario"] == "touch":
        open(os.path.join(cwd, "intruso.txt"), "w").write("x")
    if spec["scenario"] == "error":
        emit({{"type": "turn.failed", "error": {{"message": "Invalid value"}}}})
        sys.exit(1)
    if spec["scenario"] == "limit":
        emit({{"type": "turn.failed", "error": {{"message": "You've hit your usage limit. Try again at 4:40pm (America/Sao_Paulo)."}}}})
        sys.exit(1)
    if spec["scenario"] == "silent":
        sys.exit(0)
    if spec["scenario"] in ("deliver", "switch", "rewrite"):
        import subprocess

        def git(*a):
            subprocess.run(["git", "-C", cwd, *a], check=True, capture_output=True)

        if spec["scenario"] == "switch":
            git("checkout", "-qb", "outra")
        if spec["scenario"] == "rewrite":
            git("commit", "-q", "--amend", "-m", "reescrito")
        else:
            open(os.path.join(cwd, "entrega.txt"), "a").write("x")
            git("add", "entrega.txt")
            git("commit", "-qm", "Entrega")
        push = subprocess.run(["git", "-C", cwd, "push", "https://example.invalid/r.git", "HEAD"],
                              capture_output=True, text=True)
        open(os.path.join(here, "push.json"), "w").write(json.dumps(
            {{"code": push.returncode, "stderr": push.stderr}}))
    if spec["scenario"] == "touch-tracked":
        open(os.path.join(cwd, "README.md"), "a").write("edit")
    emit({{"type": "item.completed", "item": {{"id": "item_0", "type": "agent_message",
                                             "text": spec["text"]}}}})
    open(opt("-o"), "w").write(spec["text"])
    emit({{"type": "turn.completed", "usage": {{}}}})
"""


def reserved_reviews(unit="US-999", rounds=(1, 2, 3)):
    return {
        unit: {
            "unit": unit,
            "key": unit,
            "cycles": [
                {
                    "cycle": 1,
                    "legacy_rounds": 0,
                    "rounds": [
                        {
                            "round": number,
                            "cycle": 1,
                            "status": "reserved",
                            "reviewer_id": None,
                        }
                        for number in rounds
                    ],
                }
            ],
            "diagnoses": [],
        }
    }


class CodexRunnerBase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ac-codex-runner-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(os.path.realpath(self.temp.name))
        (self.base / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            '[docs]\nagent_rules = "GUIA.md"\nspec = "docs/ESPEC.md"\n'
            'stories = "docs/HISTORIAS.md"\nbugs = "docs/DEFEITOS.md"\n\n'
            '[commit]\nlang = "pt-BR"\n'
            'trailer_template = "Co-Authored-By: {model} <noreply@exemplo.test>"\n\n'
            '[verify]\nbuild = "comando build"\nfocused = "comando test {tests}"\n',
            encoding="utf-8",
        )
        self.bin = self.base / "bin"
        self.bin.mkdir()
        fake = self.bin / "codex"
        fake.write_text(FAKE.format(python=sys.executable, session=SESSION), encoding="utf-8")
        fake.chmod(0o755)
        self.codex_home = self.base / "codex-home"
        self.codex_home.mkdir()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Teste")
        self.git("config", "user.email", "teste@example.invalid")
        (self.repo / "README.md").write_text("fixture\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "Fixture")
        self.git("checkout", "-qb", "feat/us-999-teste")
        self.prompt = self.base / "prompt.md"
        self.prompt.write_text("-- Revise a US-999 sintética.\n", encoding="utf-8")
        self.run_dir = self.base / "run"
        self.run_dir.mkdir()
        self.set_profile({"model": MODEL, "effort": EFFORT, "runner": "codex"})
        self.spec(scenario="ok", text="## Veredito\nAPROVAR")
        patcher = mock.patch.dict(os.environ, {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "CODEX_HOME": str(self.codex_home),
            "OPENAI_API_KEY": "segredo",
            "GITHUB_TOKEN": "segredo",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        quota = mock.patch.object(sk_quota, "check", return_value={"action": "continue", "warnings": []})
        self.quota_check = quota.start()
        self.addCleanup(quota.stop)
        collect = mock.patch.object(sk_quota, "collect", return_value=([], ["codex: indisponível"]))
        collect.start()
        self.addCleanup(collect.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True,
                              text=True, check=True).stdout.strip()

    def spec(self, **fields):
        path = self.bin / "spec.json"
        current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        path.write_text(json.dumps({**current, **fields}), encoding="utf-8")

    def set_profile(self, reviewer_risk):
        roles = {
            "orchestrator": {"model": "claude-opus-5-5", "effort": "xhigh"},
            "implementer": {
                "model": "opencode-go/deepseek-v4.1-flash", "effort": "max",
                "runner": "opencode",
            },
            "reviewer": {"model": "claude-sonnet-5-5", "effort": "high"},
        }
        roles["reviewer_risk"] = reviewer_risk
        (self.run_dir / "state.json").write_text(
            json.dumps(
                {
                    "profile": {"harness": "claude", "roles": roles, "source": "Teste"},
                    "orchestrator": {"harness": "claude"},
                    "reviews": reserved_reviews(),
                }
            ),
            encoding="utf-8",
        )

    def calls(self):
        path = self.bin / "calls.jsonl"
        return ([json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]
                if path.exists() else [])

    def call(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = runner.main([*map(str, args)])
        return code, json.loads(out.getvalue())

    def review(self, *extra, review_round=1):
        return self.call("run", "--run", self.run_dir, "--worktree", self.repo, "--unit", "US-999",
                         "--review-round", review_round, "--prompt-file", self.prompt, *extra)


class CodexRunner(CodexRunnerBase):
    # ------------------------------------------------------------ execução e conferência

    def test_review_runs_read_only_without_user_config_and_verifies_transcript(self):
        code, result = self.review()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["verification"]["match"], result["verification"])
        self.assertEqual(result["session"], SESSION)
        self.assertIn("APROVAR", result["final_text"])
        call = self.calls()[-1]
        args = call["args"]
        for flag in ("--ignore-user-config", "--ignore-rules", "--strict-config", "--json"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("-s") + 1], "read-only")
        self.assertEqual(args[args.index("-m") + 1], MODEL)
        self.assertIn('model_reasoning_effort="xhigh"', args)
        self.assertIn('web_search="disabled"', args)
        self.assertIn('approval_policy="never"', args)
        # Prompt pelo stdin: começa com "--" e mesmo assim não vira opção; vem depois do preâmbulo.
        self.assertEqual(args[-1], "-")
        self.assertIn("-- Revise", call["stdin"])
        self.assertIn("Você é o revisor adversarial", call["stdin"])
        self.assertNotIn(sk_handoff.REPORT_HEADING, call["stdin"])
        self.assertIn("começando pelo primeiro heading dele", call["stdin"])
        self.assertIn("sem cabeçalho adicional", call["stdin"])
        self.assertLess(
            call["stdin"].index("Você é o revisor adversarial"),
            call["stdin"].index("-- Revise"),
        )
        self.assertNotIn("OPENAI_API_KEY", call["env"])
        self.assertNotIn("GITHUB_TOKEN", call["env"])
        self.assertIn("CODEX_HOME", call["env"])
        record = json.loads((self.run_dir / "external-agents/US-999-reviewer_risk-r1.json").read_text())
        self.assertEqual((record["status"], record["runner"], record["verified"]),
                         ("completed", "codex", True))

    def test_effort_divergence_fails_verification(self):
        self.spec(effort="high")
        code, result = self.review()
        self.assertEqual(code, 1)
        self.assertFalse(result["verification"]["match"])
        self.assertTrue(any("efforts" in r for r in result["verification"]["reasons"]))

    def test_sandbox_divergence_fails_verification(self):
        self.spec(sandbox="workspace-write")
        code, result = self.review()
        self.assertEqual(code, 1)
        self.assertTrue(any("sandboxes" in r for r in result["verification"]["reasons"]))

    def test_worktree_change_during_review_fails(self):
        self.spec(scenario="touch")
        code, result = self.review()
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errors"][-1]["type"], "worktree")

    def test_exit_without_turn_completion_or_answer_fails(self):
        self.spec(scenario="silent")
        code, result = self.review()
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errors"][-1]["type"], "incomplete")
        record = json.loads((self.run_dir / "external-agents/US-999-reviewer_risk-r1.json").read_text())
        self.assertEqual(record["status"], "failed")

    def test_empty_answer_fails(self):
        self.spec(text="")
        code, result = self.review()
        self.assertEqual((code, result["status"]), (1, "failed"))

    def test_edit_of_tracked_file_fails(self):
        self.spec(scenario="touch-tracked")
        code, result = self.review()
        self.assertEqual((code, result["errors"][-1]["type"]), (1, "worktree"))

    def test_reviewer_exige_rodada_reservada_antes_de_lancar(self):
        state_path = self.run_dir / "state.json"
        state = json.loads(state_path.read_text())
        state.pop("reviews", None)
        state_path.write_text(json.dumps(state))
        code, result = self.review()
        self.assertEqual(code, 2, result)
        self.assertIn("review-begin", result["error"])
        self.assertEqual(self.calls(), [])

    def test_budget_do_adaptador_3_sem_extra_aceita_terceira_sem_aprovacao(self):
        adapter = self.base / ".skipper.toml"
        adapter.write_text(
            adapter.read_text(encoding="utf-8")
            + "\n[delivery]\nreview_budget = 3\nreview_extra_with_author = false\n",
            encoding="utf-8",
        )
        code, result = self.review(review_round=3)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["review_round"], 3)
        self.assertNotIn("author_approval", result)

    def test_dirty_worktree_is_refused_before_launch(self):
        (self.repo / "README.md").write_text("sujo\n", encoding="utf-8")
        code, result = self.review()
        self.assertEqual(code, 2)
        self.assertIn("não commitadas", result["error"])
        self.assertEqual(self.calls(), [])

    def test_model_error_is_reported(self):
        self.spec(scenario="error")
        code, result = self.review()
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errors"][0]["type"], "turn.failed")

    def test_limit_error_exits_4_with_limit_evidence(self):
        from datetime import datetime

        self.spec(scenario="limit")
        code, result = self.review()
        self.assertEqual(code, 4, result)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["limit"]["kind"], "rate_limit")
        self.assertEqual(result["limit"]["provider"], "codex")
        self.assertIsNotNone(datetime.fromisoformat(result["limit"]["reset_at"]).tzinfo)
        evidence = json.loads(Path(result["result_file"]).read_text(encoding="utf-8"))
        self.assertEqual(evidence["status"], "failed")
        self.assertEqual(evidence["limit"], result["limit"])

    def test_quota_text_in_agent_report_with_local_error_is_not_limit(self):
        self.spec(scenario="touch", text="Relatório: quota exceeded; rate_limit; HTTP 429")
        code, result = self.review()
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["limit"])

    def test_completed_round_is_not_relaunched(self):
        self.assertEqual(self.review()[0], 0)
        code, result = self.review()
        self.assertEqual(code, 2)
        self.assertIn("já tem resultado", result["error"])
        self.assertEqual(self.review(review_round=2)[0], 0)

    def test_round_three_requires_and_records_author_approval(self):
        code, result = self.review(review_round=3)
        self.assertEqual(code, 2)
        self.assertIn("--author-approved", result["error"])
        self.assertEqual(self.review("--author-approved", "   ", review_round=3)[0], 2)
        # A flag é exclusiva da rodada 3.
        self.assertEqual(self.review("--author-approved", "aprovo")[0], 2)
        self.assertEqual(self.calls(), [])
        approval = "Autor autorizou a 3ª rodada de review do BUG-999 na conversa"
        code, result = self.review("--author-approved", approval, review_round=3)
        self.assertEqual(code, 0, result)
        self.assertEqual((result["review_round"], result["author_approval"]), (3, approval))
        record = json.loads(
            (self.run_dir / "external-agents/US-999-reviewer_risk-r3.json").read_text())
        self.assertEqual((record["status"], record["review_round"], record["author_approval"]),
                         ("completed", 3, approval))
        evidence = json.loads(Path(result["result_file"]).read_text())
        self.assertEqual(evidence["author_approval"], approval)
        self.assertTrue(Path(result["result_file"]).name.startswith("reviewer_risk-US-999-r3-"))
        # Rodadas 1 e 2 seguem iguais: sem a flag e sem o campo na evidência/registro.
        code, result = self.review()
        self.assertEqual(code, 0, result)
        self.assertNotIn("author_approval", result)
        record = json.loads(
            (self.run_dir / "external-agents/US-999-reviewer_risk-r1.json").read_text())
        self.assertNotIn("author_approval", record)

    def test_rodada_liberada_pelo_motor_em_convergence_dispensa_autor(self):
        state_path = self.run_dir / "state.json"
        state = json.loads(state_path.read_text())
        state["reviews"] = reserved_reviews("US-999", (3, 4, 5, 6))
        rounds = state["reviews"]["US-999"]["cycles"][0]["rounds"]
        rounds[0].update(review_mode="convergence", released_by_local=True)
        rounds[1].update(review_mode="convergence", released_by_convergence=True)
        rounds[2].update(review_mode="convergence", released_by_local=False)
        rounds[3].update(review_mode="budget", released_by_local=True)
        state_path.write_text(json.dumps(state))
        # Aprovação do autor não se mistura com liberação do motor.
        code, result = self.review("--author-approved", "aprovo", review_round=3)
        self.assertEqual(code, 2, result)
        for number in (3, 4):
            code, result = self.review(review_round=number)
            self.assertEqual(code, 0, result)
            self.assertNotIn("author_approval", result)
        launched = len(self.calls())
        # Sem a marca do motor (ou fora de convergence) a trava continua.
        for number in (5, 6):
            self.assertEqual(self.review(review_round=number)[0], 2)
        self.assertEqual(len(self.calls()), launched)

    def test_native_reviewer_risk_profile_is_refused(self):
        self.set_profile({"model": "claude-opus-5-5", "effort": "xhigh"})
        code, result = self.review()
        self.assertEqual(code, 2)
        self.assertEqual(self.calls(), [])

    def test_main_branch_is_refused(self):
        self.git("checkout", "-q", "main")
        code, _ = self.review()
        self.assertEqual(code, 2)
        self.assertEqual(self.calls(), [])

    def test_arbiter_preflight_respects_codex_quota(self):
        with mock.patch.object(sk_quota, "collect", return_value=(
                [{"provider": "codex", "bucket": "codex", "window": "short",
                  "used_percent": 95, "resets_at": 2e9}], [])):
            code, result = self.call("run", "--worktree", self.repo, "--role", "arbiter", "--call", "prevoo",
                                     "--model", MODEL, "--effort", "high", "--out-dir", self.base / "o",
                                     "--prompt-file", self.prompt)
        self.assertEqual((code, result["status"]), (10, "quota_paused"), result)
        self.assertEqual(self.calls(), [])

    def test_quota_pause_does_not_start_model(self):
        self.quota_check.return_value = {"action": "wait", "reason": "quota"}
        code, result = self.review()
        self.assertEqual((code, result["status"]), (10, "quota_paused"))
        self.assertEqual(self.calls(), [])

    def test_probe_checks_login_model_and_transcript(self):
        code, result = self.call("probe", "--model", MODEL, "--effort", EFFORT,
                                 "--worktree", self.repo, "--out-dir", self.base / "probe")
        self.assertEqual(code, 0, result)
        self.assertEqual([c["name"] for c in result["checks"]],
                         ["codex", "login", "modelo responde", "sessão confere"])

    def test_verify_by_session(self):
        self.review()
        code, result = self.call("verify", "--run", self.run_dir, "--worktree", self.repo,
                                 "--session", SESSION)
        self.assertEqual(code, 0, result)

    def test_status_of_shared_registry_lists_codex_review(self):
        self.review()
        groups = sk_opencode_runner.cmd_status(mock.Mock(run=str(self.run_dir)))
        self.assertEqual([r["runner"] for r in groups["finished"]], ["codex"])

    # ------------------------------------------------------------ árbitro (OpenCode)

    def set_arbiter_profile(self, arbiter=None, harness="opencode"):
        roles = {
            "orchestrator": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"},
            "implementer": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"},
            "reviewer": {"model": "opencode-go/glm-5.3-flash", "effort": "max"},
        }
        if arbiter is not None:
            roles["arbiter"] = arbiter
        (self.run_dir / "state.json").write_text(
            json.dumps({"profile": {"harness": harness, "roles": roles, "source": "Teste"},
                        "orchestrator": {"harness": harness},
                        "reviews": reserved_reviews()}),
            encoding="utf-8")

    def arbitrate(self, *extra, call="triagem-r1"):
        return self.call("run", "--run", self.run_dir, "--worktree", self.repo, "--unit", "US-999",
                         "--role", "arbiter", "--call", call, "--prompt-file", self.prompt, *extra)

    def test_arbiter_runs_with_opencode_profile_and_records_by_call(self):
        self.set_arbiter_profile({"model": MODEL, "effort": "high", "runner": "codex"})
        self.spec(effort="high")
        code, result = self.arbitrate()
        self.assertEqual(code, 0, result)
        self.assertTrue(result["verification"]["match"], result["verification"])
        self.assertEqual((result["role"], result["call"], result["effort"]),
                         ("arbiter", "triagem-r1", "high"))
        args = self.calls()[-1]["args"]
        self.assertEqual(args[args.index("-s") + 1], "read-only")
        self.assertIn('model_reasoning_effort="high"', args)
        record = json.loads((self.run_dir / "external-agents/US-999-arbiter-triagem-r1.json").read_text())
        self.assertEqual((record["status"], record["runner"], record["verified"], record["role"],
                          record["call"]), ("completed", "codex", True, "arbiter", "triagem-r1"))
        self.assertTrue(Path(result["result_file"]).name.startswith("arbiter-US-999-triagem-r1-"))
        groups = sk_opencode_runner.cmd_status(mock.Mock(run=str(self.run_dir)))
        self.assertEqual([r["role"] for r in groups["finished"]], ["arbiter"])
        # Outro rótulo é outra chamada; o mesmo rótulo concluído é reconciliado, não relançado.
        self.assertEqual(self.arbitrate(call="criterios")[0], 0)
        code, result = self.arbitrate()
        self.assertEqual(code, 2)
        self.assertIn("já tem resultado", result["error"])
        self.assertEqual(len(self.calls()), 2)

    def test_arbiter_label_and_round_flags_are_validated(self):
        self.set_arbiter_profile({"model": MODEL, "effort": "high", "runner": "codex"})
        for label in ("Triagem", "a b", "x" * 33, "../x"):
            with self.subTest(label=label):
                self.assertEqual(self.arbitrate(call=label)[0], 2)
        code, result = self.arbitrate("--review-round", "1")
        self.assertEqual(code, 2)
        self.assertIn("--call", result["error"])
        code, _ = self.call("run", "--run", self.run_dir, "--worktree", self.repo, "--unit", "US-999",
                            "--role", "arbiter", "--prompt-file", self.prompt)
        self.assertEqual(code, 2)
        # --call fora do árbitro, e revisão sem rodada.
        self.assertEqual(self.review("--call", "x")[0], 2)
        self.assertEqual(self.call("run", "--run", self.run_dir, "--worktree", self.repo,
                                   "--unit", "US-999", "--prompt-file", self.prompt)[0], 2)
        self.assertEqual(self.calls(), [])

    def test_arbiter_profile_must_exist_and_use_codex_runner(self):
        for profile in (
            dict(arbiter=None),
            dict(arbiter={"model": "opencode/claude-sonnet-5-5", "effort": "max"}),
            dict(arbiter={"model": MODEL, "effort": "high", "runner": "codex"}, harness="codex"),
        ):
            with self.subTest(profile=profile):
                self.set_arbiter_profile(**profile)
                self.assertEqual(self.arbitrate()[0], 2)
        self.assertEqual(self.calls(), [])

    def test_arbiter_profile_effort_divergence_fails_verification(self):
        self.set_arbiter_profile({"model": MODEL, "effort": "high", "runner": "codex"})
        self.spec(effort="medium")
        code, result = self.arbitrate()
        self.assertEqual(code, 1)
        self.assertTrue(any("efforts" in r for r in result["verification"]["reasons"]))

    def test_arbiter_verify_and_probe_by_role(self):
        self.set_arbiter_profile({"model": MODEL, "effort": "high", "runner": "codex"})
        self.spec(effort="high")
        self.arbitrate()
        code, result = self.call("verify", "--run", self.run_dir, "--role", "arbiter",
                                 "--worktree", self.repo, "--session", SESSION)
        self.assertEqual(code, 0, result)
        code, result = self.call("probe", "--run", self.run_dir, "--role", "arbiter",
                                 "--worktree", self.repo, "--out-dir", self.base / "probe")
        self.assertEqual((code, result["effort"]), (0, "high"), result)

    def test_arbiter_preflight_without_run_uses_explicit_model_and_main_checkout(self):
        self.git("checkout", "-q", "main")
        self.spec(effort="high")
        out = self.base / "prevoo"
        code, result = self.call("run", "--worktree", self.repo, "--role", "arbiter", "--call", "prevoo",
                                 "--model", MODEL, "--effort", "high", "--out-dir", out,
                                 "--prompt-file", self.prompt)
        self.assertEqual(code, 0, result)
        self.assertEqual((result["unit"], result["call"]), (None, "prevoo"))
        self.assertTrue(result["verification"]["match"], result["verification"])
        self.assertTrue(Path(result["result_file"]).parent == out)
        self.assertEqual(list(self.run_dir.glob("external-agents/*")), [])
        # Sem --run, a unidade só é dispensada para o árbitro; sem --out-dir não há onde guardar.
        self.assertEqual(self.call("run", "--worktree", self.repo, "--role", "arbiter", "--call", "prevoo",
                                   "--model", MODEL, "--effort", "high",
                                   "--prompt-file", self.prompt)[0], 2)
        self.assertEqual(self.call("run", "--worktree", self.repo, "--call", "x", "--model", MODEL,
                                   "--effort", "high", "--out-dir", out,
                                   "--prompt-file", self.prompt)[0], 2)

    def test_reviewer_and_arbiter_receive_the_common_preamble(self):
        code, result = self.review()
        self.assertEqual(code, 0, result)
        review_stdin = self.calls()[-1]["stdin"]
        self.assertIn("Você é o revisor adversarial", review_stdin)
        self.assertNotIn(sk_handoff.REPORT_HEADING, review_stdin)
        self.assertIn("começando pelo primeiro heading dele", review_stdin)
        self.assertIn("sem cabeçalho adicional", review_stdin)
        self.assertIn("Não rode build nem testes", review_stdin)
        self.assertIn("-- Revise", review_stdin)

        self.set_arbiter_profile({"model": MODEL, "effort": "high", "runner": "codex"})
        self.spec(effort="high")
        code, result = self.arbitrate(call="prevoo")
        self.assertEqual(code, 0, result)
        arbiter_stdin = self.calls()[-1]["stdin"]
        self.assertIn("Você é o árbitro", arbiter_stdin)
        self.assertNotIn(sk_handoff.REPORT_HEADING, arbiter_stdin)
        self.assertIn("começando pelo primeiro heading dele", arbiter_stdin)
        self.assertIn("sem cabeçalho adicional", arbiter_stdin)
        self.assertIn("Não rode build nem testes", arbiter_stdin)
        self.assertIn("-- Revise", arbiter_stdin)

    def test_legacy_reviewer_calls_still_work_without_role(self):
        self.set_arbiter_profile({"model": MODEL, "effort": "high", "runner": "codex"})
        self.set_profile({"model": MODEL, "effort": EFFORT, "runner": "codex"})
        code, result = self.review()
        self.assertEqual((code, result["role"], result["call"]), (0, "reviewer_risk", None), result)
        self.assertTrue((self.run_dir / "external-agents/US-999-reviewer_risk-r1.json").is_file())


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec"), "exige sandbox-exec")
class CodexImplementer(CodexRunnerBase):
    def set_role(self, role="implementer", model="gpt-6-luna", effort="high"):
        roles = {
            "orchestrator": {"model": "claude-opus-5-5", "effort": "xhigh"},
            "implementer": {
                "model": "opencode-go/deepseek-v4.1-flash", "effort": "max",
                "runner": "opencode",
            },
            "reviewer": {"model": "claude-sonnet-5-5", "effort": "high"},
        }
        roles[role] = {"model": model, "effort": effort, "runner": "codex"}
        (self.run_dir / "state.json").write_text(
            json.dumps({"profile": {"harness": "claude", "roles": roles, "source": "Teste"},
                        "orchestrator": {"harness": "claude"},
                        "reviews": reserved_reviews()}),
            encoding="utf-8")

    def implement(self, *extra, role="implementer", probe=True):
        # BUG-294 (sonda estreitada na review #783): só os papéis de IMPLEMENTER_ROLES embrulham
        # o processo em sandbox-exec; revisor/árbitro rodam o codex direto e as recusas/quota
        # são pré-lançamento — esses testes rodam em qualquer ambiente. `probe=False` é para o
        # teste de quota, cuja recusa também é pré-lançamento.
        if probe and "--dry-run" not in extra and role in runner.IMPLEMENTER_ROLES:
            sandbox_probe.skip_if_nested_sandbox_unavailable(self)
        return self.call("run", "--run", self.run_dir, "--worktree", self.repo, "--unit", "US-999",
                         "--role", role, "--prompt-file", self.prompt, *extra)

    def setUp(self):
        super().setUp()
        self.set_role()
        self.spec(scenario="deliver", text="## Relatório final\nEntreguei.")

    def test_scratch_uses_skipper_prefix(self):
        ctx = runner.Context(self.repo, write=True)
        try:
            self.assertTrue(ctx.scratch.name.startswith("skipper-codex-"))
        finally:
            ctx.close()

    def test_full_access_runs_inside_the_skill_sandbox_and_delivers(self):
        code, result = self.implement()
        self.assertEqual(code, 0, result)
        self.assertTrue(result["verification"]["match"], result["verification"])
        self.assertEqual(result["verification"]["expected"]["sandbox"], "danger-full-access")
        self.assertTrue(result["delivery"]["complete"])
        call = self.calls()[-1]
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", call["args"])
        self.assertIn("--ignore-rules", call["args"])
        self.assertNotIn("-s", call["args"])
        self.assertIn("Você é o implementador", call["stdin"])
        self.assertIn(sk_handoff.REPORT_HEADING, call["stdin"])
        self.assertIn("docs/HISTORIAS.md", call["stdin"])
        self.assertIn("comando build", call["stdin"])
        self.assertIn(
            "Co-Authored-By: gpt-6-luna <noreply@exemplo.test>", call["stdin"]
        )
        self.assertNotIn("GITHUB_TOKEN", call["env"])
        self.assertEqual(Path(result["result_file"]).parent, self.run_dir / "evidence")
        record = json.loads((self.run_dir / "external-agents/US-999.json").read_text())
        self.assertEqual((record["status"], record["runner"], record["role"], record["verified"]),
                         ("completed", "codex", "implementer", True))

    def test_push_is_blocked_by_the_git_environment(self):
        self.assertEqual(self.implement()[0], 0)
        push = json.loads((self.bin / "push.json").read_text())
        self.assertNotEqual(push["code"], 0)
        self.assertIn("/dev/null", push["stderr"])

    def test_invalid_adapter_without_project_name_returns_json_usage_error(self):
        (self.base / ".skipper.toml").write_text('[project]\nname = "Sem Id"\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {"SKIPPER_EXEC_ROOT": str(self.base / "runs")}):
            code, result = self.implement(probe=False)
        self.assertEqual(code, 2, result)
        self.assertIn("project.id", result["error"])

    def test_profile_denies_writes_to_codex_config_and_other_agents(self):
        code, result = self.implement("--dry-run")
        self.assertEqual(code, 0, result)
        profile = result["sandbox_profile"]
        self.assertEqual(result["argv"][:2], ["sandbox-exec", "-f"])
        deny = profile.strip().splitlines()[-1]
        self.assertTrue(deny.startswith("(deny file-write*"), deny)
        for name in ("config.toml", "hooks.json", "rules", "skills", "AGENTS.md"):
            self.assertIn(f'{self.codex_home}/{name}"', deny)
        self.assertNotIn(".local/share/opencode", profile)

    def test_resume_continues_the_session(self):
        code, result = self.implement("--session", SESSION)
        self.assertEqual(code, 0, result)
        args = self.calls()[-1]["args"]
        self.assertEqual(args[:2], ["exec", "resume"])
        self.assertEqual(args[-2:], [SESSION, "-"])
        self.assertNotIn("-C", args)
        self.assertEqual(self.implement("--session", "ultima")[0], 2)

    def test_missing_report_or_dirty_tree_is_incomplete(self):
        self.spec(text="pronto")
        code, result = self.implement()
        self.assertEqual((code, result["status"]), (1, "incomplete"), result)

    def test_branch_switch_and_history_rewrite_fail(self):
        for scenario, kind in (("rewrite", "history"), ("switch", "branch")):
            with self.subTest(scenario=scenario):
                self.spec(scenario=scenario)
                code, result = self.implement()
                self.assertEqual((code, result["status"]), (1, "failed"), result)
                self.assertIn(kind, [e["type"] for e in result["errors"]])
                self.git("checkout", "-q", "feat/us-999-teste")

    def test_risk_and_fallback_roles_are_accepted(self):
        for role in ("implementer_risk", "implementer_fallback"):
            with self.subTest(role=role):
                self.set_role(role)
                code, result = self.implement(role=role)
                self.assertEqual((code, result["role"]), (0, role), result)

    def test_normal_reviewer_runs_read_only(self):
        self.set_role("reviewer", "gpt-6.1-sol")
        self.spec(scenario="ok", text="## Veredito\nAPROVAR")
        code, result = self.implement("--review-round", "1", role="reviewer")
        self.assertEqual(code, 0, result)
        args = self.calls()[-1]["args"]
        self.assertEqual(args[args.index("-s") + 1], "read-only")
        self.assertTrue((self.run_dir / "external-agents/US-999-reviewer-r1.json").is_file())

    def test_arbiter_runs_on_claude_profile(self):
        self.set_role("arbiter", "gpt-6.1-sol")
        self.spec(scenario="ok", text="## Decisão\nmanter")
        code, result = self.implement("--call", "triagem-r1", role="arbiter")
        self.assertEqual(code, 0, result)

    def test_risk_arbiter_runs_read_only_and_records_as_arbiter(self):
        self.set_role("arbiter_risk", "gpt-6.1-sol")
        self.spec(scenario="ok", text="## Decisão\nmanter")
        self.assertEqual(self.implement(role="arbiter_risk")[0], 2)  # exige --call
        code, result = self.implement("--call", "criterios", role="arbiter_risk")
        self.assertEqual((code, result["role"]), (0, "arbiter_risk"), result)
        args = self.calls()[-1]["args"]
        self.assertEqual(args[args.index("-s") + 1], "read-only")
        path = self.run_dir / "external-agents/US-999-arbiter_risk-criterios.json"
        record = json.loads(path.read_text())
        self.assertEqual(sk_opencode_runner.record_kind(path.name, "US-999", record), "arbiter")
        code, result = self.implement("--call", "criterios", role="arbiter_risk")
        self.assertEqual(code, 2)
        self.assertIn("já tem resultado", result["error"])

    def set_unit_profile(self, harness, risk):
        roles = {
            "orchestrator": {"model": "claude-opus-5-5", "effort": "medium"},
            "orchestrator_risk": {"model": "claude-opus-5-5", "effort": "high"},
            "implementer": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"},
            "implementer_risk": {"model": "gemini-helium", "effort": "xhigh"},
            "reviewer": {"model": "opencode-go/glm-5.3", "effort": "high"},
            "reviewer_risk": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"},
            "arbiter": {"model": MODEL, "effort": "high", "runner": "codex"},
            "arbiter_risk": {"model": MODEL, "effort": "high", "runner": "codex"},
        }
        (self.run_dir / "state.json").write_text(json.dumps({
            "profile": {"harness": harness, "roles": roles},
            "orchestrator": {"harness": harness, "session_id": "sess",
                             "model": "m", "effort": "e"},
            "queue": [{"id": "US-999", "risk": risk, "platform": "ios",
                       "opus": False, "foundation": False, "opus_marker": False}],
            "reviews": reserved_reviews(),
        }), encoding="utf-8")

    def test_dsh_muse_antigravity_roles_follow_unit_level(self):
        self.spec(scenario="ok", text="## Decisão\nmanter")
        for harness in ("dsh", "muse", "antigravity"):
            with self.subTest(harness=harness, level="normal"):
                self.set_unit_profile(harness, "normal")
                code, result = self.call(
                    "run", "--run", self.run_dir, "--worktree", self.repo,
                    "--unit", "US-999", "--role", "arbiter",
                    "--call", f"n-{harness}", "--prompt-file", self.prompt,
                )
                self.assertEqual(code, 0, result)
                self.assertEqual(result["role"], "arbiter")
                code, result = self.call(
                    "run", "--run", self.run_dir, "--worktree", self.repo,
                    "--unit", "US-999", "--role", "arbiter_risk",
                    "--call", f"rn-{harness}", "--prompt-file", self.prompt,
                )
                self.assertEqual(code, 2)
                self.assertIn("papel esperado é arbiter, recebido arbiter_risk",
                              result["error"])
                code, result = self.call(
                    "run", "--run", self.run_dir, "--worktree", self.repo,
                    "--unit", "US-999", "--role", "reviewer_risk",
                    "--review-round", "1", "--prompt-file", self.prompt,
                )
                self.assertEqual(code, 2)
                self.assertIn("papel esperado é reviewer, recebido reviewer_risk",
                              result["error"])
                code, result = self.call(
                    "run", "--run", self.run_dir, "--worktree", self.repo,
                    "--unit", "US-999", "--role", "implementer_risk",
                    "--prompt-file", self.prompt,
                )
                self.assertEqual(code, 2)
                self.assertIn("papel esperado é implementer, recebido implementer_risk",
                              result["error"])
            with self.subTest(harness=harness, level="complexo"):
                self.set_unit_profile(harness, "alto")
                code, result = self.call(
                    "run", "--run", self.run_dir, "--worktree", self.repo,
                    "--unit", "US-999", "--role", "arbiter_risk",
                    "--call", f"c-{harness}", "--prompt-file", self.prompt,
                )
                self.assertEqual(code, 0, result)
                self.assertEqual(result["role"], "arbiter_risk")
                code, result = self.call(
                    "run", "--run", self.run_dir, "--worktree", self.repo,
                    "--unit", "US-999", "--role", "arbiter",
                    "--call", f"rc-{harness}", "--prompt-file", self.prompt,
                )
                self.assertEqual(code, 2)
                self.assertIn("papel esperado é arbiter_risk, recebido arbiter",
                              result["error"])
                code, result = self.call(
                    "run", "--run", self.run_dir, "--worktree", self.repo,
                    "--unit", "US-999", "--role", "reviewer",
                    "--review-round", "1", "--prompt-file", self.prompt,
                )
                self.assertEqual(code, 2)
                self.assertIn("papel esperado é reviewer_risk, recebido reviewer",
                              result["error"])

    def test_unit_role_check_without_orchestrator_risk(self):
        self.spec(scenario="ok", text="## Decisão\nmanter")
        for harness in ("dsh", "muse", "antigravity"):
            with self.subTest(harness=harness):
                self.set_unit_profile(harness, "normal")
                state_path = self.run_dir / "state.json"
                state = json.loads(state_path.read_text())
                state["profile"]["roles"].pop("orchestrator_risk")
                state_path.write_text(json.dumps(state), encoding="utf-8")
                code, result = self.call(
                    "run", "--run", self.run_dir, "--worktree", self.repo,
                    "--unit", "US-999", "--role", "arbiter",
                    "--call", f"n-{harness}", "--prompt-file", self.prompt,
                )
                self.assertEqual(code, 0, result)
                code, result = self.call(
                    "run", "--run", self.run_dir, "--worktree", self.repo,
                    "--unit", "US-999", "--role", "arbiter_risk",
                    "--call", f"rn-{harness}", "--prompt-file", self.prompt,
                )
                self.assertEqual(code, 2)
                self.assertIn("papel esperado é arbiter, recebido arbiter_risk",
                              result["error"])
                state["queue"][0]["risk"] = "alto"
                state_path.write_text(json.dumps(state), encoding="utf-8")
                code, result = self.call(
                    "run", "--run", self.run_dir, "--worktree", self.repo,
                    "--unit", "US-999", "--role", "arbiter",
                    "--call", f"c-{harness}", "--prompt-file", self.prompt,
                )
                self.assertEqual(code, 2)
                self.assertIn("papel esperado é arbiter_risk, recebido arbiter",
                              result["error"])
                code, result = self.call(
                    "run", "--run", self.run_dir, "--worktree", self.repo,
                    "--unit", "US-999", "--role", "arbiter_risk",
                    "--call", f"cr-{harness}", "--prompt-file", self.prompt,
                )
                self.assertEqual(code, 0, result)
                self.assertEqual(result["role"], "arbiter_risk")

    def test_unit_role_check_uses_base_role_when_risk_role_absent(self):
        self.spec(scenario="ok", text="## Decisão\nmanter")
        self.set_unit_profile("dsh", "alto")
        state_path = self.run_dir / "state.json"
        state = json.loads(state_path.read_text())
        state["profile"]["roles"].pop("orchestrator_risk", None)
        state["profile"]["roles"].pop("arbiter_risk")
        state_path.write_text(json.dumps(state), encoding="utf-8")
        code, result = self.call(
            "run", "--run", self.run_dir, "--worktree", self.repo,
            "--unit", "US-999", "--role", "arbiter",
            "--call", "base", "--prompt-file", self.prompt,
        )
        self.assertEqual(code, 0, result)
        code, result = self.call(
            "run", "--run", self.run_dir, "--worktree", self.repo,
            "--unit", "US-999", "--role", "arbiter_risk",
            "--call", "risk", "--prompt-file", self.prompt,
        )
        self.assertEqual(code, 2)
        self.assertIn("papel esperado é arbiter, recebido arbiter_risk",
                      result["error"])

    def test_fallback_role_is_accepted_only_on_normal_unit(self):
        for harness in ("dsh", "muse", "antigravity"):
            with self.subTest(harness=harness):
                self.set_unit_profile(harness, "normal")
                state_path = self.run_dir / "state.json"
                state = json.loads(state_path.read_text())
                state["profile"]["roles"].pop("orchestrator_risk")
                state["profile"]["roles"]["implementer_fallback"] = {
                    "model": MODEL, "effort": "high", "runner": "codex",
                }
                state_path.write_text(json.dumps(state), encoding="utf-8")
                args = SimpleNamespace(run=self.run_dir, model=None, unit="US-999",
                                       role="implementer_fallback")
                self.assertEqual(runner.resolve_profile(args), (MODEL, "high"))
                state["queue"][0]["risk"] = "alto"
                state_path.write_text(json.dumps(state), encoding="utf-8")
                with self.assertRaises(runner.Usage) as caught:
                    runner.resolve_profile(args)
                self.assertIn(
                    "papel esperado é implementer_risk, recebido implementer_fallback",
                    str(caught.exception),
                )
                code, result = self.call(
                    "run", "--run", self.run_dir, "--worktree", self.repo,
                    "--unit", "US-999", "--role", "implementer_fallback",
                    "--prompt-file", self.prompt,
                )
                self.assertEqual(code, 2)
                self.assertIn(
                    "papel esperado é implementer_risk, recebido implementer_fallback",
                    result["error"],
                )

    def test_opencode_profile_runs_risk_arbiter_without_unit_role_gate(self):
        roles = {
            "orchestrator": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"},
            "implementer": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"},
            "reviewer": {"model": "opencode-go/glm-5.3-flash", "effort": "max"},
            "arbiter": {"model": MODEL, "effort": "high", "runner": "codex"},
            "arbiter_risk": {"model": MODEL, "effort": "high", "runner": "codex"},
        }
        (self.run_dir / "state.json").write_text(json.dumps({
            "profile": {"harness": "opencode", "roles": roles, "source": "Teste"},
            "orchestrator": {"harness": "opencode"},
            "reviews": reserved_reviews(),
        }), encoding="utf-8")
        self.spec(scenario="ok", effort="high", text="## Decisão\nmanter")
        code, result = self.call(
            "run", "--run", self.run_dir, "--worktree", self.repo,
            "--unit", "US-999", "--role", "arbiter_risk",
            "--call", "criterios", "--prompt-file", self.prompt,
        )
        self.assertEqual(code, 0, result)
        self.assertEqual(result["role"], "arbiter_risk")

    def test_read_only_roles_refuse_session_and_extra_access(self):
        self.set_role("reviewer", "gpt-6.1-sol")
        for extra in (["--session", SESSION], ["--allow-rw", str(self.base)]):
            with self.subTest(extra=extra):
                self.assertEqual(self.implement("--review-round", "1", *extra, role="reviewer")[0], 2)
        self.assertEqual(self.calls(), [])

    def test_quota_pause_does_not_start_implementer(self):
        self.quota_check.return_value = {"action": "wait", "reason": "quota"}
        code, result = self.implement(probe=False)
        self.assertEqual((code, result["status"]), (10, "quota_paused"))
        self.assertEqual(self.calls(), [])


class CodexProfileValidation(unittest.TestCase):
    def profile(self, harness="claude", **roles):
        base = {r: {"model": "claude-opus-5-5", "effort": "xhigh"}
                for r in ("orchestrator", "implementer", "reviewer")}
        return {"harness": harness, "roles": {**base, **roles}}

    def test_codex_runner_for_every_claude_role_but_the_orchestrator(self):
        sol = {"model": "gpt-6.1-sol", "effort": "high", "runner": "codex"}
        self.assertIn("arbiter_risk", sk_state.CLAUDE_CODEX_ROLES)
        for role in sk_state.CLAUDE_CODEX_ROLES:
            with self.subTest(role=role):
                sk_state.validate_profile(self.profile(**{role: sol}))
        for profile in (
            self.profile(orchestrator=sol),
            self.profile(implementer={"model": "claude-opus-5-5", "effort": "high", "runner": "codex"}),
            self.profile("codex", reviewer_risk={"model": "gpt-6.1-sol", "effort": "xhigh",
                                                 "runner": "codex"}),
            self.profile(reviewer_risk={"model": "openai/gpt-6.1-sol", "effort": "xhigh",
                                        "runner": "codex"}),
        ):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                sk_state.validate_profile(profile)

    def test_openai_models_never_run_on_opencode(self):
        for model in ("opencode-go/gpt-6-luna", "opencode/gpt-6.1-sol"):
            with self.subTest(model=model), self.assertRaises(ValueError) as caught:
                sk_state.validate_profile(self.profile(
                    implementer={"model": model, "effort": "high", "runner": "opencode"}))
            self.assertIn("Codex", str(caught.exception))
        sk_state.validate_profile(self.profile(
            implementer={"model": "opencode-go/deepseek-v4.1-flash", "effort": "max",
                         "runner": "opencode"}))
        with self.assertRaises(ValueError):
            sk_state.validate_profile(self.profile(
                "opencode", reviewer={"model": "opencode-go/gpt-6-luna", "effort": "high"}))
        # No Codex, GPT nativo é o próprio Codex.
        sk_state.validate_profile(self.profile(
            "codex", **{r: {"model": "gpt-6.1-sol", "effort": "high"}
                        for r in ("orchestrator", "implementer", "reviewer")}))

    def test_codex_runner_for_arbiter_on_claude_and_opencode(self):
        sol = {"model": "gpt-6.1-sol", "effort": "high", "runner": "codex"}
        opencode = {role: {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"}
                    for role in ("orchestrator", "implementer", "reviewer")}
        sk_state.validate_profile(
            {"harness": "opencode", "roles": {**opencode, "arbiter": sol}})
        sk_state.validate_profile(
            {"harness": "opencode", "roles": {**opencode, "arbiter_risk": sol}})
        sk_state.validate_profile(self.profile(arbiter=sol))
        sk_state.validate_profile(self.profile(arbiter_risk=sol))
        with self.assertRaises(ValueError) as caught:
            sk_state.validate_profile(self.profile("codex", arbiter=sol))
        self.assertIn("arbiter/arbiter_risk", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            sk_state.validate_profile(self.profile("codex", arbiter_risk=sol))
        self.assertIn("arbiter/arbiter_risk", str(caught.exception))

    def test_quota_sources_include_codex_arbiter_on_opencode(self):
        state = {"orchestrator": {"harness": "opencode"},
                 "profile": self.profile("opencode", arbiter={"model": "gpt-6.1-sol", "effort": "high",
                                                              "runner": "codex"})}
        self.assertEqual(sk_quota.sources_for(state), ["codex", "opencode"])

    def test_codex_above_90_percent_pauses_a_claude_run_with_codex_implementer(self):
        state = {"orchestrator": {"harness": "claude"},
                 "profile": self.profile(implementer={"model": "gpt-6-luna", "effort": "high",
                                                      "runner": "codex"})}
        self.assertEqual(sk_quota.sources_for(state), ["claude", "codex"])
        row = {"provider": "codex", "bucket": "codex", "window": "short", "resets_at": 2e9}
        for used, action in ((90, "continue"), (91, "wait")):
            with self.subTest(used=used):
                self.assertEqual(
                    sk_quota.evaluate({}, [{**row, "used_percent": used}], [])["action"], action)

    def test_quota_sources_include_codex_runner(self):
        state = {"orchestrator": {"harness": "claude"},
                 "profile": self.profile(reviewer_risk={"model": "gpt-6.1-sol", "effort": "xhigh",
                                                        "runner": "codex"})}
        self.assertEqual(sk_quota.sources_for(state), ["claude", "codex"])


if __name__ == "__main__":
    unittest.main()
