#!/usr/bin/env python3
"""Runner do árbitro no Claude, com um `claude` falso: nenhum modelo, rede ou custo."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_claude_runner as runner
import sk_opencode_runner
import sk_quota
import sk_state

MODEL, EFFORT = "claude-sonnet-5-5", "high"
RISK_MODEL = "claude-opus-5-5"

FAKE = """#!{python}
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
spec = json.load(open(os.path.join(here, "spec.json")))
args = sys.argv[1:]
stdin = "" if args[:1] == ["--version"] else sys.stdin.read()
with open(os.path.join(here, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps({{"args": args, "cwd": os.getcwd(), "stdin": stdin,
                         "env": sorted(os.environ)}}) + "\\n")


def emit(event):
    print(json.dumps(event), flush=True)


def opt(flag):
    return args[args.index(flag) + 1]


if args[:1] == ["--version"]:
    print("1.0.0 (Claude Code)")
    sys.exit(0)

sid = opt("--session-id")
cwd = os.getcwd()
project = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", "-fake-worktree")
os.makedirs(project, exist_ok=True)
model = spec.get("model", opt("--model"))
effort = spec.get("effort", opt("--effort"))
emit({{"type": "system", "subtype": "init", "session_id": sid, "cwd": cwd, "model": model,
       "permissionMode": "default", "tools": spec.get("tools", ["Glob", "Grep", "Read"]),
       "mcp_servers": spec.get("mcp", [])}})
emit({{"type": "system", "subtype": "thinking_tokens", "session_id": sid}})
if spec["scenario"] == "touch":
    open(os.path.join(cwd, "intruso.txt"), "w").write("x")
if spec["scenario"] == "touch-tracked":
    open(os.path.join(cwd, "README.md"), "a").write("edit")
with open(os.path.join(project, sid + ".jsonl"), "w") as fh:
    fh.write(json.dumps({{"type": "assistant", "sessionId": sid, "effort": effort, "cwd": cwd,
                          "message": {{"model": model}}}}) + "\\n")
if spec["scenario"] == "silent":
    sys.exit(0)
if spec["scenario"] == "limit":
    emit({{"type": "result", "session_id": sid, "result": "Agent terminated early due to an API error: You've hit your 5-hour limit · resets 4:40pm (America/Sao_Paulo) (error type rate_limit, HTTP 429, request id req_000, model sent to the API: claude-sonnet-5-5)", "is_error": True, "terminal_reason": "api_error", "modelUsage": {{}}, "permission_denials": []}})
    sys.exit(1)
if spec["scenario"] == "max_turns":
    emit({{"type": "result", "session_id": sid, "result": spec.get("text", "Relatório final: quota exceeded; rate_limit; HTTP 429"), "is_error": True, "terminal_reason": "max_turns", "modelUsage": {{}}, "permission_denials": []}})
    sys.exit(1)
if spec["scenario"] == "error":
    emit({{"type": "result", "session_id": sid, "result": "modelo desconhecido", "is_error": True,
           "terminal_reason": "api_error", "modelUsage": {{}}, "permission_denials": []}})
    sys.exit(1)
if spec["scenario"] == "denial":
    emit({{"type": "result", "session_id": sid, "result": spec.get("text", "ok"), "is_error": False,
           "terminal_reason": "completed", "modelUsage": {{model: {{}}}},
           "permission_denials": [{{"tool_name": "Write"}}]}})
    sys.exit(0)
emit({{"type": "assistant", "message": {{"model": model}}}})
emit({{"type": "result", "session_id": sid, "result": spec.get("text", "ok"), "is_error": False,
       "terminal_reason": "completed", "modelUsage": {{model: {{}}}}, "permission_denials": []}})
"""


class ClaudeRunner(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ac-claude-runner-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(os.path.realpath(self.temp.name))
        self.bin = self.base / "bin"
        self.bin.mkdir()
        fake = self.bin / "claude"
        fake.write_text(FAKE.format(python=sys.executable), encoding="utf-8")
        fake.chmod(0o755)
        self.config = self.base / "claude-home"
        (self.config / "projects").mkdir(parents=True)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Teste")
        self.git("config", "user.email", "teste@example.invalid")
        (self.repo / "README.md").write_text("fixture\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "Fixture")
        self.git("checkout", "-qb", "feat/us-999-teste")
        (self.repo / "README.md").write_text("fixture\nmudança da unidade\n", encoding="utf-8")
        self.git("commit", "-qam", "Mudança da unidade")
        self.git("update-ref", "refs/remotes/origin/main", self.git("rev-parse", "main"))
        self.prompt = self.base / "prompt.md"
        self.prompt.write_text("Você é o árbitro da US-999.\n\nDiff: `git -C <WT> diff origin/main...HEAD`\n",
                               encoding="utf-8")
        self.run_dir = self.base / "run"
        self.run_dir.mkdir()
        self.set_profile({"model": MODEL, "effort": EFFORT, "runner": "claude"})
        self.spec(scenario="ok", text="## Decisões\n1. ACEITAR")
        patcher = mock.patch.dict(os.environ, {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "CLAUDE_CONFIG_DIR": str(self.config),
            "OPENAI_API_KEY": "segredo",
            "GITHUB_TOKEN": "segredo",
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        quota = mock.patch.object(sk_quota, "check", return_value={"action": "continue", "warnings": []})
        self.quota_check = quota.start()
        self.addCleanup(quota.stop)
        collect = mock.patch.object(sk_quota, "collect", return_value=([], ["claude: indisponível"]))
        collect.start()
        self.addCleanup(collect.stop)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True,
                              text=True, check=True).stdout.strip()

    def spec(self, **fields):
        path = self.bin / "spec.json"
        current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        path.write_text(json.dumps({**current, **fields}), encoding="utf-8")

    def set_profile(self, arbiter, harness="opencode", arbiter_risk=None):
        roles = {role: {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"}
                 for role in ("orchestrator", "implementer", "reviewer")}
        roles["arbiter"] = arbiter
        if arbiter_risk is not None:
            roles["arbiter_risk"] = arbiter_risk
        (self.run_dir / "state.json").write_text(
            json.dumps({"profile": {"harness": harness, "roles": roles, "source": "Teste"}}),
            encoding="utf-8")

    def calls(self):
        path = self.bin / "calls.jsonl"
        return ([json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()]
                if path.exists() else [])

    def call(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = runner.main([*map(str, args)])
        return code, json.loads(out.getvalue())

    def arbitrate(self, *extra, call="triagem-r1"):
        return self.call("run", "--run", self.run_dir, "--worktree", self.repo, "--unit", "US-999",
                         "--role", "arbiter", "--call", call, "--prompt-file", self.prompt, *extra)

    # ------------------------------------------------------------ execução e conferência

    def test_arbiter_runs_restricted_and_verifies_transcript(self):
        code, result = self.arbitrate()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["verification"]["match"], result["verification"])
        self.assertEqual((result["role"], result["call"], result["runner"]),
                         ("arbiter", "triagem-r1", "claude"))
        self.assertIn("ACEITAR", result["final_text"])
        args = self.calls()[-1]["args"]
        for flag in ("--restricted", "--strict-mcp-config"):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index("--setting-sources") + 1], "")
        self.assertEqual(args[args.index("--model") + 1], MODEL)
        self.assertEqual(args[args.index("--effort") + 1], EFFORT)
        self.assertEqual(args[args.index("--allowedTools") + 1], ",".join(runner.ALLOW_TOOLS))
        denied = args[args.index("--disallowedTools") + 1]
        for tool in ("Write", "Edit", "NotebookEdit", "Bash", "WebFetch"):
            self.assertIn(tool, denied)
        # O pacote de leitura substitui o shell: o prompt aponta o diff preparado pelo runner.
        call = self.calls()[-1]
        self.assertIn("Material somente-leitura", call["stdin"])
        self.assertIn("diff.txt", call["stdin"])
        material = Path(result["material"])
        self.assertIn("diff --git", (material / "diff.txt").read_text(encoding="utf-8"))
        self.assertIn("status.txt", "".join(p.name for p in material.iterdir()))
        self.assertNotIn("OPENAI_API_KEY", call["env"])
        self.assertNotIn("GITHUB_TOKEN", call["env"])
        self.assertIn("CLAUDE_CONFIG_DIR", call["env"])
        record = json.loads((self.run_dir / "external-agents/US-999-arbiter-triagem-r1.json").read_text())
        self.assertEqual((record["status"], record["runner"], record["verified"], record["call"]),
                         ("completed", "claude", True, "triagem-r1"))
        self.assertTrue(Path(result["result_file"]).name.startswith("arbiter-US-999-triagem-r1-"))

    def test_high_risk_uses_the_arbiter_risk_profile(self):
        self.set_profile({"model": MODEL, "effort": "high", "runner": "claude"},
                         arbiter_risk={"model": RISK_MODEL, "effort": "high", "runner": "claude"})
        code, result = self.arbitrate("--risk", "high")
        self.assertEqual(code, 0, result)
        self.assertEqual((result["profile_role"], result["model"], result["risk"]),
                         ("arbiter_risk", RISK_MODEL, "high"))
        args = self.calls()[-1]["args"]
        self.assertEqual(args[args.index("--model") + 1], RISK_MODEL)
        # Sem o papel no perfil, o risco alto não cai em silêncio no normal.
        self.set_profile({"model": MODEL, "effort": "high", "runner": "claude"})
        self.assertEqual(self.arbitrate("--risk", "high", call="criterios")[0], 2)

    def test_same_label_is_reconciled_and_other_label_runs(self):
        self.assertEqual(self.arbitrate()[0], 0)
        code, result = self.arbitrate()
        self.assertEqual(code, 2)
        self.assertIn("já tem resultado", result["error"])
        self.assertEqual(self.arbitrate(call="criterios")[0], 0)
        self.assertEqual(len(self.calls()), 2)

    def test_effort_divergence_fails_verification(self):
        self.spec(effort="medium")
        code, result = self.arbitrate()
        self.assertEqual(code, 1)
        self.assertFalse(result["verification"]["match"])
        self.assertTrue(any("efforts" in r for r in result["verification"]["reasons"]))

    def test_model_divergence_fails_verification(self):
        self.spec(model=RISK_MODEL)
        code, result = self.arbitrate()
        self.assertEqual(code, 1)
        self.assertTrue(any("models" in r for r in result["verification"]["reasons"]))

    def test_worktree_change_during_call_fails(self):
        self.spec(scenario="touch")
        code, result = self.arbitrate()
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errors"][-1]["type"], "worktree")

    def test_edit_of_tracked_file_fails(self):
        self.spec(scenario="touch-tracked")
        code, result = self.arbitrate()
        self.assertEqual((code, result["errors"][-1]["type"]), (1, "worktree"))

    def test_exit_without_result_fails(self):
        self.spec(scenario="silent")
        code, result = self.arbitrate()
        self.assertEqual((code, result["status"]), (1, "failed"))
        self.assertEqual(result["errors"][-1]["type"], "incomplete")

    def test_empty_answer_fails(self):
        self.spec(text="")
        code, result = self.arbitrate()
        self.assertEqual((code, result["status"]), (1, "failed"))

    def test_denied_tool_fails(self):
        self.spec(scenario="denial")
        code, result = self.arbitrate()
        self.assertEqual((code, result["errors"][-1]["type"]), (1, "tools"))

    def test_model_error_is_reported(self):
        self.spec(scenario="error")
        code, result = self.arbitrate()
        self.assertEqual(code, 1)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errors"][0]["type"], "result")

    def test_limit_error_exits_4_with_limit_evidence(self):
        from datetime import datetime

        self.spec(scenario="limit")
        code, result = self.arbitrate()
        self.assertEqual(code, 4, result)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["limit"]["kind"], "rate_limit")
        self.assertEqual(result["limit"]["provider"], "claude")
        self.assertIsNotNone(datetime.fromisoformat(result["limit"]["reset_at"]).tzinfo)
        evidence = json.loads(Path(result["result_file"]).read_text(encoding="utf-8"))
        self.assertEqual(evidence["status"], "failed")
        self.assertEqual(evidence["limit"], result["limit"])

    def test_quota_text_in_agent_report_on_max_turns_is_not_limit(self):
        self.spec(
            scenario="max_turns",
            text="Relatório final: quota exceeded; rate_limit; HTTP 429",
        )
        code, result = self.arbitrate()
        self.assertEqual(code, 1, result)
        self.assertEqual(result["status"], "failed")
        self.assertIsNone(result["limit"])
        self.assertNotIn("_provider_error_texts", result)
        evidence = json.loads(Path(result["result_file"]).read_text(encoding="utf-8"))
        self.assertIsNone(evidence["limit"])
        self.assertNotIn("_provider_error_texts", evidence)

    def test_dirty_worktree_is_refused_before_launch(self):
        (self.repo / "README.md").write_text("sujo\n", encoding="utf-8")
        code, result = self.arbitrate()
        self.assertEqual(code, 2)
        self.assertIn("não commitadas", result["error"])
        self.assertEqual(self.calls(), [])

    def test_main_branch_is_refused(self):
        self.git("checkout", "-q", "main")
        code, _ = self.arbitrate()
        self.assertEqual(code, 2)
        self.assertEqual(self.calls(), [])

    def test_quota_pause_does_not_start_model(self):
        self.quota_check.return_value = {"action": "wait", "reason": "quota"}
        code, result = self.arbitrate()
        self.assertEqual((code, result["status"]), (10, "quota_paused"))
        self.assertEqual(self.calls(), [])

    def test_label_is_validated(self):
        for label in ("Triagem", "a b", "x" * 33, "../x", ""):
            with self.subTest(label=label):
                self.assertEqual(self.arbitrate(call=label)[0], 2)
        self.assertEqual(self.arbitrate("--review-round", "1")[0], 2)
        self.assertEqual(self.calls(), [])

    # ------------------------------------------------------------ perfil e verificações

    def test_profile_must_use_claude_runner_on_opencode(self):
        for harness, profile in (
            ("opencode", {"model": "opencode/claude-sonnet-5-5", "effort": "high"}),
            ("opencode", {"model": MODEL, "effort": "high", "runner": "codex"}),
            ("claude", {"model": MODEL, "effort": "high", "runner": "claude"}),
        ):
            with self.subTest(harness=harness, profile=profile):
                self.set_profile(profile, harness=harness)
                self.assertEqual(self.arbitrate()[0], 2)
        self.assertEqual(self.calls(), [])

    def test_verify_by_session(self):
        self.assertEqual(self.arbitrate()[0], 0)
        session = self.calls()[0]["args"][self.calls()[0]["args"].index("--session-id") + 1]
        code, result = self.call("verify", "--run", self.run_dir, "--worktree", self.repo,
                                 "--session", session)
        self.assertEqual(code, 0, result)

    def test_probe_checks_version_model_tools_and_transcript(self):
        code, result = self.call("probe", "--model", MODEL, "--effort", EFFORT,
                                 "--worktree", self.repo, "--out-dir", self.base / "probe")
        self.assertEqual(code, 0, result)
        self.assertEqual([c["name"] for c in result["checks"]],
                         ["claude", "modelo responde", "ferramentas somente leitura", "sessão confere"])

    def test_probe_fails_when_tools_or_mcp_escape(self):
        self.spec(tools=["Bash", "Read"], mcp=["github"])
        code, result = self.call("probe", "--model", MODEL, "--effort", EFFORT,
                                 "--worktree", self.repo, "--out-dir", self.base / "probe")
        self.assertEqual(code, 1)
        self.assertFalse([c for c in result["checks"] if c["name"] == "ferramentas somente leitura"][0]["ok"])

    def test_preflight_without_run_uses_explicit_model_and_main_checkout(self):
        self.git("checkout", "-q", "main")
        out = self.base / "prevoo"
        code, result = self.call("run", "--worktree", self.repo, "--role", "arbiter", "--call", "prevoo",
                                 "--model", MODEL, "--effort", EFFORT, "--out-dir", out,
                                 "--prompt-file", self.prompt)
        self.assertEqual(code, 0, result)
        self.assertEqual((result["unit"], result["call"]), (None, "prevoo"))
        self.assertTrue(result["verification"]["match"], result["verification"])
        self.assertEqual(Path(result["result_file"]).parent, out)
        self.assertEqual(list(self.run_dir.glob("external-agents/*")), [])
        # Sem --run a unidade só é dispensada para o pré-voo; sem --out-dir não há onde guardar.
        self.assertEqual(self.call("run", "--worktree", self.repo, "--role", "arbiter", "--call", "prevoo",
                                   "--model", MODEL, "--effort", EFFORT,
                                   "--prompt-file", self.prompt)[0], 2)

    def test_status_of_shared_registry_lists_claude_arbiter(self):
        self.assertEqual(self.arbitrate()[0], 0)
        groups = sk_opencode_runner.cmd_status(mock.Mock(run=str(self.run_dir)))
        self.assertEqual([(r["role"], r["runner"]) for r in groups["finished"]],
                         [("arbiter", "claude")])


class ClaudeProfileValidation(unittest.TestCase):
    def profile(self, harness="opencode", **roles):
        base = {r: {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"}
                for r in ("orchestrator", "implementer", "reviewer")}
        return {"harness": harness, "roles": {**base, **roles}}

    def test_claude_runner_for_arbiter_only_on_opencode(self):
        spec = {"model": MODEL, "effort": "high", "runner": "claude"}
        sk_state.validate_profile(self.profile(arbiter=spec))
        sk_state.validate_profile(self.profile(
            arbiter=spec,
            arbiter_risk={"model": RISK_MODEL, "effort": "high", "runner": "claude"}))
        sk_state.validate_profile(self.profile(arbiter={**spec, "model": RISK_MODEL, "effort": "xhigh"}))
        for profile in (
            self.profile("claude", arbiter=spec),
            self.profile("codex", arbiter=spec),
            self.profile("claude", arbiter_risk=spec),
            self.profile(reviewer={**spec}),
            self.profile(arbiter={**spec, "model": "opencode/claude-sonnet-5-5"}),
            self.profile(arbiter={**spec, "effort": "maximo"}),
        ):
            with self.subTest(profile=profile), self.assertRaises(ValueError):
                sk_state.validate_profile(profile)

    def test_claude_models_never_run_on_opencode_provider(self):
        for role in ("arbiter", "arbiter_risk", "reviewer", "implementer"):
            for model in ("opencode/claude-sonnet-5-5", "opencode-go/claude-haiku-5-5",
                          MODEL):
                with self.subTest(role=role, model=model), self.assertRaises(ValueError) as caught:
                    sk_state.validate_profile(self.profile(**{
                        role: {"model": model, "effort": "high"}}))
                self.assertIn("Claude", str(caught.exception))
        # No Claude Code e no Codex o modelo Claude nativo continua valendo.
        sk_state.validate_profile(self.profile(
            "claude", reviewer={"model": MODEL, "effort": "high"}))
        sk_state.validate_profile(self.profile(
            "codex", reviewer={"model": "gpt-6.1-sol", "effort": "high"}))

    def test_quota_sources_include_claude_arbiter_on_opencode(self):
        state = {"orchestrator": {"harness": "opencode"},
                 "profile": self.profile(arbiter={"model": MODEL, "effort": "high",
                                                  "runner": "claude"})}
        self.assertEqual(sk_quota.sources_for(state), ["claude", "opencode"])


if __name__ == "__main__":
    unittest.main()
