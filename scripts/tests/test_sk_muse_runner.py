#!/usr/bin/env python3
"""Runner Muse opcional no Codex, com um `muse` falso: nenhum modelo, rede ou custo."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_codex_profile
import sk_handoff
import sk_metrics
import sk_muse_runner as runner
import sk_quota
import sk_state

MODEL, EFFORT = "muse-ember-1.1", "high"
MUSE_SPEC = {"model": MODEL, "effort": EFFORT, "runner": "muse"}
MUSE_MAX_SPEC = {"model": MODEL, "effort": "max", "runner": "muse"}

FAKE = """#!{python}
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
spec = json.load(open(os.path.join(here, "spec.json")))
args = sys.argv[1:]
with open(os.path.join(here, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps({{"args": args, "cwd": os.getcwd(),
                         "env": sorted(os.environ)}}) + "\\n")


def opt(flag):
    return args[args.index(flag) + 1]


if args[:1] == ["--version"]:
    print("Muse Code 1.4.28 (fake)")
    sys.exit(0)
if args[:1] == ["export"]:
    sid = opt("--session")
    record = json.load(open(os.path.join(here, "sessions", sid + ".json")))
    doc = {{"sessions": [{{"session_id": sid, "step_count": record["steps"]}}],
            "events": [{{"payload": {{"model": spec.get("export_model", record["model"]),
                                      "reasoning_effort": spec.get("export_effort", "high"),
                                      "workspace": record["workspace"]}}}}]}}
    with open(opt("--out"), "w") as fh:
        json.dump(doc, fh)
    sys.exit(0)
sid = opt("--session-id")
workspace = opt("--workspace")
os.makedirs(os.path.join(here, "sessions"), exist_ok=True)
with open(os.path.join(here, "sessions", sid + ".json"), "w") as fh:
    json.dump({{"workspace": workspace,
                "model": spec.get("export_model", opt("--model")),
                "steps": spec.get("steps", 3)}}, fh)
if spec["scenario"] == "touch":
    open(os.path.join(workspace, "intruso.txt"), "w").write("x")
if spec["scenario"] == "silent":
    sys.exit(0)
if spec["scenario"] == "error":
    print(json.dumps({{"type": "result", "session_id": sid,
                       "result": "falha simulada", "is_error": True,
                       "terminal_reason": "api_error"}}), flush=True)
    sys.exit(1)
if spec["scenario"] == "limit":
    print(json.dumps({{"type": "result", "session_id": sid,
                       "result": "rate limit reached; resets 4:40pm (America/Sao_Paulo)",
                       "is_error": True, "terminal_reason": "api_error"}}), flush=True)
    sys.exit(1)
if spec["scenario"] == "max_turns":
    print(json.dumps({{"type": "result", "session_id": sid,
                       "result": "Relatório final: quota exceeded; rate_limit; HTTP 429",
                       "is_error": True, "terminal_reason": "max_turns"}}), flush=True)
    sys.exit(1)
print(json.dumps({{"type": "result", "session_id": sid, "is_error": False,
                   "terminal_reason": "completed",
                   "result": spec.get("text", "OK")}}), flush=True)
"""

EXPECTED_DEFAULT_ROLES = {
    "orchestrator": {"model": "gpt-6-luna", "effort": "high"},
    "orchestrator_risk": {"model": "gpt-6.2-sol", "effort": "medium"},
    "implementer": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max", "runner": "opencode"},
    "implementer_risk": {"model": "opencode-go/glm-5.3", "effort": "high", "runner": "opencode"},
    "reviewer": {"model": "opencode-go/glm-5.3-flash", "effort": "max", "runner": "opencode"},
    "reviewer_risk": {"model": "gpt-6.2-sol", "effort": "high"},
    "arbiter": {"model": "gpt-6.2-sol", "effort": "medium"},
    "arbiter_risk": {"model": "gpt-6.2-sol", "effort": "high"},
}
FORBIDDEN_FLAGS = ("--yolo", "--disable-sandbox", "--disable-approval", "--trust-workspace")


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


class MuseRunner(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ac-muse-runner-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(os.path.realpath(self.temp.name))
        self.bin = self.base / "bin"
        self.bin.mkdir()
        fake = self.bin / "muse"
        fake.write_text(FAKE.format(python=sys.executable), encoding="utf-8")
        fake.chmod(0o755)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Teste")
        self.git("config", "user.email", "teste@example.invalid")
        (self.repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            '[docs]\nagent_rules = "GUIA.md"\nspec = "docs/ESPEC.md"\n'
            'stories = "docs/HISTORIAS.md"\nbugs = "docs/DEFEITOS.md"\n\n'
            '[commit]\nlang = "pt-BR"\n'
            'trailer_template = "Co-Authored-By: {model} <noreply@exemplo.test>"\n\n'
            '[verify]\nbuild = "comando build"\nfocused = "comando test {tests}"\n',
            encoding="utf-8",
        )
        (self.repo / "README.md").write_text("fixture\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "Fixture")
        self.git("checkout", "-qb", "feat/us-999-teste")
        (self.repo / "README.md").write_text("fixture\nmudança da unidade\n", encoding="utf-8")
        self.git("commit", "-qam", "Mudança da unidade")
        self.prompt = self.base / "prompt.md"
        self.prompt.write_text("Trabalhe na US-999.\n", encoding="utf-8")
        self.run_dir = self.base / "run"
        self.run_dir.mkdir()
        self.set_profile()
        self.spec(scenario="ok", text="## Relatório final\nEntrega simulada.")
        patcher = mock.patch.dict(os.environ, {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "OPENAI_API_KEY": "segredo",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        quota = mock.patch.object(
            sk_quota, "check", return_value={"action": "continue", "warnings": []}
        )
        quota.start()
        self.addCleanup(quota.stop)
        collect = mock.patch.object(
            sk_quota, "collect", return_value=([], ["muse: indisponível"])
        )
        collect.start()
        self.addCleanup(collect.stop)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    def spec(self, **fields):
        path = self.bin / "spec.json"
        current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        path.write_text(json.dumps({**current, **fields}), encoding="utf-8")

    def roles(self, **overrides):
        roles = copy.deepcopy(sk_codex_profile.DEFAULT_ROLES)
        roles.update(overrides)
        return roles

    def claude_roles(self, **overrides):
        roles = {
            "orchestrator": {"model": "claude-opus-5-5", "effort": "medium"},
            "implementer": {
                "model": "opencode-go/deepseek-v4.1-flash",
                "effort": "max",
                "runner": "opencode",
            },
            "reviewer": {"model": "claude-sonnet-5-5", "effort": "high"},
            "arbiter": {"model": "claude-opus-5-5", "effort": "high"},
            "implementer_risk": {"model": "claude-opus-5-5", "effort": "xhigh"},
            "reviewer_risk": {
                "model": "gpt-6.1-sol", "effort": "xhigh", "runner": "codex",
            },
            "implementer_fallback": {"model": "claude-sonnet-5-5", "effort": "high"},
        }
        roles.update(overrides)
        return roles

    def set_profile(self, roles=None, harness="codex"):
        if roles is None:
            raised = (
                lambda: self.claude_roles(reviewer=dict(MUSE_MAX_SPEC))
                if harness == "claude"
                else self.roles(implementer=dict(MUSE_SPEC))
            )
            roles = raised()
        state = {
            "profile": {"harness": harness, "roles": roles},
            "orchestrator": {
                "harness": harness,
                "session_id": "01a2607f-f8f7-7af1-a74a-4f77099e101e",
            },
            "queue": [{
                "id": "US-999", "platform": "ios", "risk": "normal",
                "opus": False, "foundation": False, "opus_marker": False,
            }],
            "reviews": reserved_reviews(),
        }
        (self.run_dir / "state.json").write_text(
            json.dumps(state), encoding="utf-8"
        )

    def calls(self):
        path = self.bin / "calls.jsonl"
        return (
            [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]
            if path.exists() else []
        )

    def exec_argvs(self):
        return [c["args"] for c in self.calls() if c["args"][:1] == ["exec"]]

    def cli(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = runner.main(argv)
        return code, json.loads(out.getvalue())

    def assert_exact_headless_argv(self, argv, read_only=False, effort=EFFORT):
        expected = [
            "exec", "--model", MODEL, "--reasoning-effort", effort,
            "--approval-mode", "never", "--workspace", str(self.repo),
            "--prompt-file",
        ]
        self.assertEqual(argv[: len(expected)], expected)
        for flag in FORBIDDEN_FLAGS:
            self.assertNotIn(flag, argv)
        if read_only:
            self.assertIn("--disable-write", argv)
            self.assertIn("--disable-shell", argv)
        else:
            self.assertNotIn("--disable-write", argv)

    def run_implementer(self, *extra):
        argv = [
            "run", "--run", str(self.run_dir), "--worktree", str(self.repo),
            "--unit", "US-999", "--role", "implementer",
            "--prompt-file", str(self.prompt), *extra,
        ]
        return self.cli(argv)

    def test_probe_ok(self):
        code, result = self.cli([
            "probe", "--worktree", str(self.repo), "--model", MODEL,
            "--out-dir", str(self.base / "out"),
        ])
        self.assertEqual(code, 0, result)
        self.assertTrue(result["ok"])
        self.assertEqual(result["model"], MODEL)
        self.assertEqual(result["effort"], EFFORT)
        self.assertTrue(all(c["ok"] for c in result["checks"]))
        self.assertEqual(len(self.exec_argvs()), 1)
        self.assert_exact_headless_argv(self.exec_argvs()[0], read_only=True)

    def test_implementer_delivery_ok_and_record(self):
        code, result = self.run_implementer()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["delivery"]["complete"])
        self.assertTrue(result["verification"]["match"])
        self.assertEqual(result["verification"]["observed"]["models"], [MODEL])
        self.assertEqual(result["verification"]["observed"]["steps"], 3)
        self.assert_exact_headless_argv(self.exec_argvs()[0])
        record = json.loads(
            (self.run_dir / "external-agents" / "US-999.json").read_text(encoding="utf-8")
        )
        self.assertEqual(record["runner"], "muse")
        self.assertEqual(record["status"], "completed")
        self.assertEqual(record["session"], result["session"])
        evidence = json.loads(Path(result["result_file"]).read_text(encoding="utf-8"))
        self.assertEqual(evidence["runner"], "muse")
        self.assertEqual(evidence["model"], MODEL)

    def test_limit_error_exits_4_with_limit_evidence(self):
        from datetime import datetime

        self.spec(scenario="limit")
        code, result = self.run_implementer()
        self.assertEqual(code, 4, result)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["limit"]["kind"], "rate_limit")
        self.assertEqual(result["limit"]["provider"], "muse")
        self.assertIsNotNone(datetime.fromisoformat(result["limit"]["reset_at"]).tzinfo)
        evidence = json.loads(Path(result["result_file"]).read_text(encoding="utf-8"))
        self.assertEqual(evidence["status"], "failed")
        self.assertEqual(evidence["limit"], result["limit"])

    def test_quota_text_in_agent_report_on_max_turns_is_not_limit(self):
        self.spec(scenario="max_turns")
        code, result = self.run_implementer()
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["limit"])
        self.assertNotIn("_provider_error_texts", result)
        evidence = json.loads(Path(result["result_file"]).read_text(encoding="utf-8"))
        self.assertIsNone(evidence["limit"])
        self.assertNotIn("_provider_error_texts", evidence)

    def prompt_text(self, result):
        path = Path(result["result_file"])
        prompt = path.with_name(path.name.replace(".result.json", ".prompt.md"))
        return prompt.read_text(encoding="utf-8")

    def test_implementer_prompt_file_receives_the_common_preamble(self):
        code, result = self.run_implementer()
        self.assertEqual(code, 0, result)
        text = self.prompt_text(result)
        self.assertIn("Você é o implementador", text)
        self.assertIn(sk_handoff.REPORT_HEADING, text)
        self.assertIn("docs/HISTORIAS.md", text)
        self.assertIn("Co-Authored-By: muse-ember-1.1 <noreply@exemplo.test>", text)
        self.assertIn("Trabalhe na US-999.", text)
        self.assertLess(
            text.index("Você é o implementador"), text.index("Trabalhe na US-999.")
        )

    def test_reviewer_prompt_file_receives_read_only_preamble(self):
        self.spec(text="Parecer da rodada.")
        self.set_profile(self.roles(reviewer=dict(MUSE_SPEC)))
        code, result = self.cli([
            "run", "--run", str(self.run_dir), "--worktree", str(self.repo),
            "--unit", "US-999", "--role", "reviewer", "--review-round", "1",
            "--prompt-file", str(self.prompt),
        ])
        self.assertEqual(code, 0, result)
        text = self.prompt_text(result)
        self.assertIn("Você é o revisor adversarial", text)
        self.assertNotIn(sk_handoff.REPORT_HEADING, text)
        self.assertIn("começando pelo primeiro heading dele", text)
        self.assertIn("sem cabeçalho adicional", text)
        self.assertIn("Não rode build nem testes", text)
        self.assertIn("Trabalhe na US-999.", text)

    def test_missing_adapter_keys_fail_closed_before_launch(self):
        (self.repo / ".skipper.toml").unlink()
        code, result = self.run_implementer()
        self.assertEqual(code, 2, result)
        self.assertIn("docs.stories", result["error"])
        self.assertEqual(self.exec_argvs(), [])

    def test_implementer_dirty_tree_is_incomplete(self):
        self.spec(scenario="touch")
        code, result = self.run_implementer()
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "incomplete")
        self.assertFalse(result["delivery"]["complete"])

    def test_silent_turn_is_incomplete(self):
        self.spec(scenario="silent")
        code, result = self.run_implementer()
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "failed")
        self.assertIn("incomplete", [e["type"] for e in result["errors"]])

    def test_reviewer_exige_rodada_reservada_antes_de_lancar(self):
        self.set_profile(self.roles(reviewer=dict(MUSE_SPEC)))
        state_path = self.run_dir / "state.json"
        state = json.loads(state_path.read_text())
        state.pop("reviews", None)
        state_path.write_text(json.dumps(state))
        code, result = self.cli([
            "run", "--run", str(self.run_dir), "--worktree", str(self.repo),
            "--unit", "US-999", "--role", "reviewer", "--review-round", "1",
            "--prompt-file", str(self.prompt),
        ])
        self.assertEqual(code, 2, result)
        self.assertIn("review-begin", result["error"])
        self.assertEqual(self.exec_argvs(), [])

    def test_budget_do_adaptador_3_sem_extra_aceita_terceira_sem_aprovacao(self):
        self.spec(text="Parecer da rodada.")
        self.set_profile(self.roles(reviewer=dict(MUSE_SPEC)))
        (self.repo / ".skipper.toml").write_text(
            (self.repo / ".skipper.toml").read_text(encoding="utf-8")
            + "\n[delivery]\nreview_budget = 3\nreview_extra_with_author = false\n",
            encoding="utf-8",
        )
        self.git("add", ".skipper.toml")
        self.git("commit", "-qm", "budget de revisão")
        code, result = self.cli([
            "run", "--run", str(self.run_dir), "--worktree", str(self.repo),
            "--unit", "US-999", "--role", "reviewer", "--review-round", "3",
            "--prompt-file", str(self.prompt),
        ])
        self.assertEqual(code, 0, result)
        self.assertEqual(result["review_round"], 3)
        self.assertNotIn("author_approval", result)

    def test_reviewer_read_only_new_round_each_time(self):
        self.spec(text="Parecer da rodada.")
        self.set_profile(self.roles(reviewer=dict(MUSE_SPEC)))
        argv = [
            "run", "--run", str(self.run_dir), "--worktree", str(self.repo),
            "--unit", "US-999", "--role", "reviewer", "--review-round", "1",
            "--prompt-file", str(self.prompt),
        ]
        code, result = self.cli(argv)
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["verification"]["match"])
        self.assert_exact_headless_argv(self.exec_argvs()[0], read_only=True)
        # Rodada repetida não roda de novo: reconciliar antes.
        code2, result2 = self.cli(argv)
        self.assertEqual(code2, 2, result2)
        self.assertIn("já tem resultado", result2["error"])
        argv_r2 = [a if a != "1" else "2" for a in argv]
        code3, result3 = self.cli(argv_r2)
        self.assertEqual(code3, 0, result3)

    def test_reviewer_touching_worktree_fails(self):
        self.spec(scenario="touch", text="Parecer.")
        self.set_profile(self.roles(reviewer=dict(MUSE_SPEC)))
        code, result = self.cli([
            "run", "--run", str(self.run_dir), "--worktree", str(self.repo),
            "--unit", "US-999", "--role", "reviewer", "--review-round", "1",
            "--prompt-file", str(self.prompt),
        ])
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "failed")

    def test_reviewer_requires_round(self):
        code, result = self.cli([
            "run", "--run", str(self.run_dir), "--worktree", str(self.repo),
            "--unit", "US-999", "--role", "reviewer",
            "--prompt-file", str(self.prompt),
        ])
        self.assertEqual(code, 2, result)
        self.assertIn("--review-round", result["error"])
        self.assertEqual(self.exec_argvs(), [])

    def test_verify_uses_skipper_temp_prefix(self):
        import tempfile as _tempfile
        with mock.patch.object(
            runner.tempfile, "mkstemp", wraps=_tempfile.mkstemp
        ) as mkstemp:
            runner.verify_session(
                "01a2607f-f8f7-7af1-a74a-4f77099e101e",
                runner.MODEL,
                runner.EFFORT,
                self.repo,
            )
        self.assertEqual(mkstemp.call_args.kwargs.get("prefix"), "skipper-muse-export-")

    def test_verify_rechecks_export_model(self):
        _, result = self.run_implementer()
        session = result["session"]
        code, checked = self.cli([
            "verify", "--run", str(self.run_dir), "--role", "implementer",
            "--session", session, "--worktree", str(self.repo),
        ])
        self.assertEqual(code, 0, checked)
        self.assertTrue(checked["match"])
        self.spec(export_model="modelo-errado")
        code2, checked2 = self.cli([
            "verify", "--run", str(self.run_dir), "--role", "implementer",
            "--session", session, "--worktree", str(self.repo),
        ])
        self.assertEqual(code2, 1, checked2)
        self.assertFalse(checked2["match"])
        self.assertTrue(any("modelo" in r for r in checked2["reasons"]))

    def test_wrong_selected_role_for_unit_is_refused(self):
        code, result = self.cli([
            "run", "--run", str(self.run_dir), "--worktree", str(self.repo),
            "--unit", "US-999", "--role", "reviewer_risk", "--review-round", "1",
            "--prompt-file", str(self.prompt),
        ])
        self.assertEqual(code, 2, result)
        self.assertIn("papel esperado", result["error"])

    def test_dry_run_shows_exact_argv_without_calling(self):
        code, result = self.run_implementer("--dry-run")
        self.assertEqual(code, 0, result)
        self.assertTrue(result["dry_run"])
        self.assert_exact_headless_argv(result["argv"][1:])
        self.assertEqual(self.exec_argvs(), [])

    def test_resolve_profile_explicit_accepts_high_and_max_and_rejects_invalid(self):
        for effort in ("high", "max"):
            with self.subTest(effort=effort):
                self.assertEqual(
                    runner.resolve_profile(SimpleNamespace(
                        run=None, model=MODEL, effort=effort,
                    )),
                    (MODEL, effort),
                )
        self.assertEqual(
            runner.resolve_profile(SimpleNamespace(
                run=None, model=MODEL, effort=None,
            )),
            (MODEL, "high"),
        )
        for model, effort in ((MODEL, "medium"), (MODEL, "low"), ("outro", "max")):
            with self.subTest(model=model, effort=effort):
                with self.assertRaises(runner.Usage):
                    runner.resolve_profile(SimpleNamespace(
                        run=None, model=model, effort=effort,
                    ))

    def test_reviewer_claude_profile_uses_muse_max_effort(self):
        self.spec(text="Parecer da rodada.", export_effort="max")
        self.set_profile(harness="claude")
        code, result = self.cli([
            "run", "--run", str(self.run_dir), "--worktree", str(self.repo),
            "--unit", "US-999", "--role", "reviewer", "--review-round", "1",
            "--prompt-file", str(self.prompt),
        ])
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "completed")
        self.assertEqual((result["model"], result["effort"]), (MODEL, "max"))
        self.assertTrue(result["verification"]["match"])
        self.assert_exact_headless_argv(
            self.exec_argvs()[0], read_only=True, effort="max",
        )
        record = json.loads(
            (self.run_dir / "external-agents" / "US-999-reviewer-r1.json")
            .read_text(encoding="utf-8")
        )
        self.assertEqual(record["runner"], "muse")
        self.assertEqual((record["model"], record["variant"]), (MODEL, "max"))

    def test_runner_recusa_perfil_claude_sem_runner_muse(self):
        self.set_profile(self.claude_roles(), harness="claude")
        code, result = self.cli([
            "run", "--run", str(self.run_dir), "--worktree", str(self.repo),
            "--unit", "US-999", "--role", "reviewer", "--review-round", "1",
            "--prompt-file", str(self.prompt),
        ])
        self.assertEqual(code, 2, result)
        self.assertIn("não usa o runner Muse", result["error"])
        self.assertEqual(self.exec_argvs(), [])

    def test_check_export_confers_effective_effort(self):
        session = "01a2607f-f8f7-7af1-a74a-4f77099e101e"
        def export(effort):
            return {
                "sessions": [{"session_id": session, "step_count": 2}],
                "events": [{"payload": {
                    "model": MODEL, "reasoning_effort": effort,
                    "workspace": str(self.repo),
                }}],
            }
        checked = runner.check_export(
            export("max"), session, MODEL, "max", self.repo,
        )
        self.assertTrue(checked["match"], checked)
        mismatch = runner.check_export(
            export("high"), session, MODEL, "max", self.repo,
        )
        self.assertFalse(mismatch["match"])
        self.assertTrue(any("esforço" in reason for reason in mismatch["reasons"]))

    def test_check_export_ignora_esforco_do_roster_de_agentes_auxiliares(self):
        session = "01a2607f-f8f7-7af1-a74a-4f77099e101e"
        data = {
            "sessions": [{"session_id": session, "step_count": 2}],
            "events": [
                {"payload": {"model": MODEL, "workspace": str(self.repo)}},
                {"envelope": {"payload": {"event": {"reminder_roster": {"agents": [
                    {"model": "outro-modelo", "reasoning_effort": "high"},
                ]}}}}},
            ],
        }
        checked = runner.check_export(data, session, MODEL, "max", self.repo)
        self.assertTrue(checked["match"], checked)
        self.assertEqual(checked["observed"]["efforts"], [])

    @staticmethod
    def _blank_result():
        return {"session": None, "final_text": "", "errors": [], "events_seen": 0,
                "result_seen": False, "is_error": None}

    def test_absorb_reconhece_fim_do_stream_com_envelope(self):
        result = self._blank_result()
        runner.absorb(json.dumps({"record_type": "status", "payload_type": "run.output.delta",
                                  "payload": {"text": "parcial"}}), result)
        runner.absorb(json.dumps({"record_type": "event", "payload_type": "run.terminal.completed",
                                  "payload": {"terminal": "completed", "reason": None,
                                              "text": "## Veredito\nAPROVAR"}}), result)
        self.assertTrue(result["result_seen"])
        self.assertFalse(result["is_error"])
        self.assertEqual(result["final_text"], "## Veredito\nAPROVAR")
        self.assertEqual(result["errors"], [])

    def test_absorb_terminal_nao_concluido_vira_erro(self):
        result = self._blank_result()
        runner.absorb(json.dumps({"payload_type": "run.terminal.completed",
                                  "payload": {"terminal": "failed", "reason": "max_steps"}}), result)
        self.assertTrue(result["result_seen"])
        self.assertTrue(result["is_error"])
        self.assertIn("failed: max_steps", result["errors"][0]["message"])

    def test_status_groups_muse_records_only(self):
        directory = self.run_dir / "external-agents"
        directory.mkdir()
        (directory / "US-999.json").write_text(json.dumps({
            "unit": "US-999", "runner": "muse", "status": "running", "pid": 999999999,
        }), encoding="utf-8")
        (directory / "US-998.json").write_text(json.dumps({
            "unit": "US-998", "runner": "opencode", "status": "running", "pid": 999999999,
        }), encoding="utf-8")
        code, result = self.cli(["status", "--run", str(self.run_dir)])
        self.assertEqual(code, 0, result)
        self.assertEqual([r["unit"] for r in result["lost"]], ["US-999"])
        self.assertEqual(result["active"], [])
        self.assertEqual(result["finished"], [])


class MuseProfileValidation(unittest.TestCase):
    def codex_profile(self, **overrides):
        roles = copy.deepcopy(sk_codex_profile.DEFAULT_ROLES)
        roles.update(overrides)
        return {"harness": "codex", "roles": roles}

    def claude_profile(self, **overrides):
        roles = {
            "orchestrator": {"model": "claude-opus-5-5", "effort": "medium"},
            "implementer": {
                "model": "opencode-go/deepseek-v4.1-flash",
                "effort": "max",
                "runner": "opencode",
            },
            "reviewer": {"model": "claude-sonnet-5-5", "effort": "high"},
            "arbiter": {"model": "claude-opus-5-5", "effort": "high"},
            "implementer_risk": {"model": "claude-opus-5-5", "effort": "xhigh"},
            "reviewer_risk": {
                "model": "gpt-6.1-sol", "effort": "xhigh", "runner": "codex",
            },
            "implementer_fallback": {"model": "claude-sonnet-5-5", "effort": "high"},
        }
        roles.update(overrides)
        return {"harness": "claude", "roles": roles}

    def test_default_roles_unchanged(self):
        self.assertEqual(sk_codex_profile.DEFAULT_ROLES, EXPECTED_DEFAULT_ROLES)
        sk_state.validate_profile({"harness": "codex", "roles": copy.deepcopy(EXPECTED_DEFAULT_ROLES)})

    def test_muse_implementer_accepted(self):
        sk_state.validate_profile(self.codex_profile(implementer=dict(MUSE_SPEC)))

    def test_muse_reviewer_and_risk_roles_in_per_risk_profile(self):
        sk_state.validate_profile(self.codex_profile(
            implementer_risk=dict(MUSE_SPEC), reviewer=dict(MUSE_SPEC),
        ))

    def test_muse_rejected_outside_external_codex_roles(self):
        for role in ("orchestrator", "orchestrator_risk", "arbiter", "arbiter_risk"):
            with self.subTest(role=role):
                with self.assertRaises(ValueError):
                    sk_state.validate_profile(self.codex_profile(**{role: dict(MUSE_SPEC)}))

    def test_muse_rejected_in_other_harnesses(self):
        for harness in ("opencode", "dsh", "muse"):
            with self.subTest(harness=harness):
                profile = self.codex_profile(implementer=dict(MUSE_SPEC))
                profile["harness"] = harness
                with self.assertRaises(ValueError):
                    sk_state.validate_profile(profile)

    def test_claude_muse_reviewer_accepts_high_and_max(self):
        for effort in ("high", "max"):
            with self.subTest(effort=effort):
                spec = {"model": MODEL, "effort": effort, "runner": "muse"}
                sk_state.validate_profile(self.claude_profile(reviewer=dict(spec)))
                sk_state.validate_profile(self.claude_profile(reviewer_risk=dict(spec)))
                sk_state.validate_profile(self.claude_profile(implementer=dict(spec)))
                sk_state.validate_profile(self.claude_profile(implementer_risk=dict(spec)))

    def test_claude_muse_rejected_with_wrong_model_effort_or_role(self):
        for spec in (
            {"model": "outro", "effort": "max", "runner": "muse"},
            {"model": MODEL, "effort": "medium", "runner": "muse"},
            {"model": MODEL, "effort": "low", "runner": "muse"},
            {"model": MODEL, "effort": "xhigh", "runner": "muse"},
        ):
            with self.subTest(spec=spec):
                with self.assertRaises(ValueError):
                    sk_state.validate_profile(
                        self.claude_profile(reviewer=dict(spec))
                    )
        for role in ("orchestrator", "arbiter", "arbiter_risk", "implementer_fallback"):
            with self.subTest(role=role):
                with self.assertRaises(ValueError):
                    sk_state.validate_profile(
                        self.claude_profile(**{role: dict(MUSE_MAX_SPEC)})
                    )

    def test_claude_muse_rejects_repeated_family_between_reviewer_and_implementer(self):
        with self.assertRaises(ValueError):
            sk_state.validate_profile(self.claude_profile(
                implementer=dict(MUSE_SPEC), reviewer=dict(MUSE_MAX_SPEC),
            ))
        with self.assertRaises(ValueError):
            sk_state.validate_profile(self.claude_profile(
                implementer_risk=dict(MUSE_SPEC),
                reviewer_risk=dict(MUSE_MAX_SPEC),
            ))

    def test_codex_muse_accepts_max_and_rejects_invalid_effort(self):
        sk_state.validate_profile(self.codex_profile(
            implementer={"model": MODEL, "effort": "max", "runner": "muse"},
        ))
        for effort in ("medium", "low", "xhigh"):
            with self.subTest(effort=effort):
                with self.assertRaises(ValueError):
                    sk_state.validate_profile(self.codex_profile(
                        implementer={"model": MODEL, "effort": effort, "runner": "muse"},
                    ))

    def test_muse_rejected_with_wrong_model_or_effort(self):
        with self.assertRaises(ValueError):
            sk_state.validate_profile(self.codex_profile(
                implementer={"model": "outro", "effort": "high", "runner": "muse"}))
        with self.assertRaises(ValueError):
            sk_state.validate_profile(self.codex_profile(
                implementer={"model": MODEL, "effort": "medium", "runner": "muse"}))

    def test_muse_reviewer_rejected_in_legacy_profile_without_risk_roles(self):
        profile = self.codex_profile(reviewer=dict(MUSE_SPEC))
        del profile["roles"]["orchestrator_risk"]
        del profile["roles"]["implementer_risk"]
        del profile["roles"]["reviewer_risk"]
        del profile["roles"]["arbiter_risk"]
        with self.assertRaises(ValueError):
            sk_state.validate_profile(profile)
        # Nos papéis sempre externos do legado, o runner Muse vale.
        profile["roles"]["implementer"] = dict(MUSE_SPEC)
        profile["roles"]["reviewer"] = {"model": "gpt-6.2-sol", "effort": "high"}
        profile["roles"]["reviewer_risk"] = dict(MUSE_SPEC)
        sk_state.validate_profile(profile)


if __name__ == "__main__":
    unittest.main()
