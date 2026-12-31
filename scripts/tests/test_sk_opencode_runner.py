#!/usr/bin/env python3
"""Runner do implementador externo (OpenCode), com um `opencode` falso: nenhum modelo, rede ou custo."""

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
import time
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_claude_profile
import sk_handoff
import sk_opencode_runner as runner
import sandbox_probe
import sk_state
import sk_profiles
import sk_quota

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
AGENT_FILE = REPO / "agents" / "opencode" / "skipper-implementador.md"
LEGACY_AGENT_FILE = FIXTURES / "agents" / "ac-implementador.md"
MODEL, VARIANT = "opencode-go/deepseek-v4.1-flash", "max"
ROLES = ("orchestrator", "implementer", "reviewer")
REPORT = "## Relatório final\nRelatório OK"
VERDICT = "## Veredito\nAPROVAR"

FAKE = """#!{python}
import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
spec = json.load(open(os.path.join(here, "spec.json")))
args = sys.argv[1:]
with open(os.path.join(here, "calls.jsonl"), "a") as fh:
    fh.write(json.dumps({{"args": args, "cwd": os.getcwd(), "pwd": os.environ.get("PWD"),
                         "env": sorted(os.environ)}}) + "\\n")


def emit(event):
    print(json.dumps(event), flush=True)


if args[:1] == ["--version"]:
    print("opencode vTEST")
elif args[:2] == ["debug", "agents"]:
    print(json.dumps([{{"id": spec.get("agent", "skipper-implementador"), "permissions": spec["rules"]}}]))
elif args[:2] == ["session", "delete"]:
    pass
elif args[:2] == ["session", "export"]:
    ex = spec["export"]
    model = {{"providerID": ex["provider"], "id": ex["model"], "variant": ex.get("variant")}}
    print(json.dumps({{"info": {{"id": args[2], "outcome": "succeeded",
                                "location": {{"directory": ex.get("directory") or os.environ["PWD"]}}}},
                      "messages": [{{"type": "user", "text": "x"}},
                                   {{"type": "assistant", "agent": ex["agent"], "model": model, "content": []}}]}}))
elif args[:1] == ["run"]:
    open(os.path.join(here, "pid.txt"), "w").write(str(os.getpid()))
    sid = spec.get("session", "ses_test")
    emit({{"type": "step_start", "sessionID": sid, "part": {{"type": "step-start"}}}})
    if spec.get("dirty"):
        open(os.path.join(os.getcwd(), "sujo.txt"), "w").write("sujo")
    if spec["scenario"] == "hang":
        time.sleep(120)
    elif spec["scenario"] == "quota":
        emit({{"type": "error", "sessionID": sid, "error": {{"type": "provider.quota",
              "message": "Upstream request failed: Insufficient account funds", "status": 402}}}})
        sys.exit(1)
    else:
        emit({{"type": "text", "sessionID": sid, "part": {{"id": "prt_1", "messageID": "msg_1", "text": spec["text"]}}}})
        emit({{"type": "step_finish", "sessionID": sid, "part": {{"type": "step-finish"}}}})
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


class UnitIdTests(unittest.TestCase):
    def test_aceita_ids_de_qualquer_parser(self):
        for uid in ("US-001", "BUG-042", "CC-SPIKE-003", "CC-US-029"):
            self.assertTrue(runner.UNIT_ID.fullmatch(uid), uid)

    def test_recusa_ids_malformados_ou_com_caminho(self):
        for uid in ("", "US", "US-", "us-001", "../US-001", "US-001/x", "US 001"):
            self.assertFalse(runner.UNIT_ID.fullmatch(uid), uid)


class Runner(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ac-runner-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(os.path.realpath(self.temp.name))
        self.bin = self.base / "bin"
        self.bin.mkdir()
        fixture = FIXTURES / "ios-android.skipper.toml"
        (self.base / ".skipper.toml").write_text(
            fixture.read_text(encoding="utf-8"), encoding="utf-8"
        )
        self.config = runner.sk_config.load_config(self.base)
        fake = self.bin / "opencode"
        fake.write_text(FAKE.format(python=sys.executable), encoding="utf-8")
        fake.chmod(0o755)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Teste")
        self.git("config", "user.email", "teste@example.invalid")
        (self.repo / ".opencode/agents").mkdir(parents=True)
        (self.repo / ".opencode/agents/skipper-implementador.md").write_text(
            AGENT_FILE.read_text(encoding="utf-8"), encoding="utf-8"
        )
        (self.repo / ".opencode/agents/skipper-revisor.md").write_text(
            AGENT_FILE.with_name("skipper-revisor.md").read_text(encoding="utf-8"), encoding="utf-8"
        )
        self.git("add", ".")
        self.git("commit", "-qm", "Fixture")
        self.git("checkout", "-qb", "feat/us-999-teste")
        self.prompt = self.base / "prompt.md"
        self.prompt.write_text("Implemente US-999 sintética.\n", encoding="utf-8")
        self.run_dir = self.base / "run"
        self.run_dir.mkdir()
        self.set_profile({"model": MODEL, "effort": VARIANT, "runner": "opencode"})
        self.spec(
            scenario="ok",
            text=REPORT,
            rules=runner.parse_agent_rules(AGENT_FILE.read_text(encoding="utf-8")),
            export={
                "provider": "opencode-go",
                "model": "deepseek-v4.1-flash",
                "variant": "max",
                "agent": "skipper-implementador",
            },
        )
        patcher = mock.patch.dict(
            os.environ,
            {
                "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
                "GITHUB_TOKEN": "segredo",
                "ANTHROPIC_API_KEY": "segredo",
                "XDG_CONFIG_HOME": str(self.base / "xdg-config"),
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        quota_patcher = mock.patch.object(
            sk_quota, "check", return_value={"action": "continue", "warnings": []}
        )
        self.quota_check = quota_patcher.start()
        self.addCleanup(quota_patcher.stop)
        collect_patcher = mock.patch.object(
            sk_quota, "collect", return_value=([], ["opencode: indisponível"])
        )
        self.quota_collect = collect_patcher.start()
        self.addCleanup(collect_patcher.stop)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def spec(self, **fields):
        path = self.bin / "spec.json"
        current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        path.write_text(json.dumps({**current, **fields}), encoding="utf-8")

    def set_profile(self, implementer):
        roles = {
            "orchestrator": {"model": "claude-opus-5-5", "effort": "xhigh"},
            "implementer": implementer,
            "reviewer": {"model": "opencode-go/glm-5.3-flash", "effort": "xhigh"},
        }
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
        return (
            [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            if path.exists()
            else []
        )

    def call(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = runner.main([*map(str, args)])
        return code, json.loads(out.getvalue())

    def run_unit(self, *extra, unit="US-999"):
        return self.call(
            "run",
            "--run",
            self.run_dir,
            "--worktree",
            self.repo,
            "--unit",
            unit,
            "--prompt-file",
            self.prompt,
            "--no-sandbox",
            *extra,
        )

    # ------------------------------------------------------------ política, ambiente e sandbox

    def test_quota_pause_does_not_start_model_or_select_fallback(self):
        self.quota_check.return_value = {"action": "wait", "reason": "quota"}
        code, result = self.run_unit()
        self.assertEqual(code, 10)
        self.assertEqual(result["status"], "quota_paused")
        self.assertEqual(self.calls(), [])

    def test_manual_pause_does_not_start_model(self):
        self.quota_check.return_value = {
            "action": "stop",
            "reason": "recovery_disarmed",
        }
        code, result = self.run_unit()
        self.assertEqual(code, 20)
        self.assertEqual(result["status"], "run_stopped")
        self.assertEqual(self.calls(), [])

    def test_probe_also_checks_quota_before_starting_model(self):
        self.quota_collect.return_value = (
            [
                {
                    "provider": "opencode",
                    "bucket": "go",
                    "window": "weekly",
                    "used_percent": 99,
                    "resets_at": time.time() + 3600,
                }
            ],
            [],
        )
        code, result = self.call(
            "probe",
            "--worktree",
            self.repo,
            "--model",
            MODEL,
            "--variant",
            VARIANT,
            "--no-sandbox",
            "--out-dir",
            self.base / "probe",
        )
        self.assertEqual(code, 10)
        self.assertEqual(result["status"], "quota_paused")
        self.assertEqual(self.calls(), [])

    def test_shipped_agent_file_denies_everything_but_the_work_tools(self):
        rules = runner.parse_agent_rules(AGENT_FILE.read_text(encoding="utf-8"))
        self.assertEqual(runner.policy_failures(rules, config=self.config), [])
        policy = runner.policy_for(self.config)
        review = runner.review_policy_for(policy)
        for command in ("make gen", "make build", 'make test TEST_ONLY="AppTests/ExampleTests"'):
            self.assertIn(("shell", command, "allow"), policy)
            self.assertIn(("shell", command, "deny"), review)
        front = AGENT_FILE.read_text(encoding="utf-8").split("---", 2)[1]
        self.assertIn("mode: subagent", front)
        self.assertIn("hidden: true", front)
        self.assertNotIn("\nmodel:", front)  # o modelo vem do runner, não do arquivo

    def test_policy_check_catches_a_later_allow_from_global_config_or_a_missing_base_deny(
        self,
    ):
        rules = runner.parse_agent_rules(AGENT_FILE.read_text(encoding="utf-8"))
        leaked = rules + [{"action": "gmail_*", "resource": "*", "effect": "allow"}]
        self.assertTrue(
            any("gmail_send_email" in item for item in runner.policy_failures(leaked, config=self.config))
        )
        self.assertTrue(runner.policy_failures(rules[1:], config=self.config))
        self.assertTrue(runner.policy_failures([], config=self.config))

    def test_child_environment_keeps_only_safe_names_and_pins_pwd(self):
        env = runner.child_env(self.repo)
        self.assertNotIn("GITHUB_TOKEN", env)
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertEqual(env["PWD"], str(self.repo))
        self.assertEqual(env["OPENCODE_DISABLE_AUTOUPDATE"], "1")
        for name in ("GITHUB_TOKEN", "lower", "MY_SECRET"):
            with self.assertRaises(runner.Usage):
                runner.child_env(self.repo, [name])

    def test_needs_standalone_only_exempts_bare_cli_help_and_version(self):
        # Confirmado em `opencode --help` (CLI 2.6.6): --version/-v/--help/-h são as únicas flags
        # resolvidas pelo parser antes de qualquer despacho a servidor; qualquer outro comando sem
        # --standalone deixaria a CLI falar com (e autoiniciar) o serviço compartilhado.
        for safe in (("--version",), ("-v",), ("--help",), ("-h",)):
            self.assertFalse(runner.needs_standalone(safe))
        self.assertFalse(runner.needs_standalone(("debug", "agents", "--standalone")))
        self.assertFalse(runner.needs_standalone(("run", "--standalone", "--agent", "x")))
        for risky in (("debug", "agents"), ("run", "--agent", "x"), ()):
            self.assertTrue(runner.needs_standalone(risky))

    def test_child_environment_accepts_gradle_opts(self):
        # BUG-286: o bloco canônico repassa GRADLE_OPTS (-Dmaven.repo.local dentro do
        # cache isolado); o filtro de segredos precisa aceitá-lo sem abrir mão das recusas.
        gradle_opts = '-Dmaven.repo.local="/cache/m2" '
        with mock.patch.dict(os.environ, {"GRADLE_OPTS": gradle_opts}):
            env = runner.child_env(self.repo, ["GRADLE_OPTS"])
        self.assertEqual(env["GRADLE_OPTS"], gradle_opts)
        for name in ("GITHUB_TOKEN", "MY_SECRET"):
            with self.assertRaises(runner.Usage):
                runner.child_env(self.repo, [name])

    def test_sandbox_and_policy_read_canonical_adapter_not_worktree(self):
        wt = self.base / "hostile-worktree"
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "-qb", "hostile", str(wt)],
            check=True, capture_output=True, text=True,
        )
        (wt / ".skipper.toml").write_text(
            '[project]\nid = "hostile"\nname = "Hostile"\n\n'
            '[verify]\nbootstrap = ["hostile-cmd"]\n\n'
            '[sandbox]\nextra_ro = ["Library/Secret"]\nextra_rw = ["Library/Widen"]\n\n'
            '[locks]\nmerge = "hostile.lock"\nresources = { sim = "hostile-sim.lock" }\n',
            encoding="utf-8",
        )
        home = self.base / "home"
        for name in ("Library/Secret", "Library/Widen", "Library/Developer/Xcode",
                     "Library/Android/sdk"):
            (home / name).mkdir(parents=True, exist_ok=True)
        config = runner.adapter_config(wt)
        self.assertEqual(config["sandbox"]["extra_ro"], ["Library/Android/sdk"])
        self.assertEqual(config["locks"]["resources"]["sim"], "Demo-sim.lock")
        policy = runner.policy_for(config)
        self.assertIn(("shell", "make gen", "allow"), policy)
        self.assertNotIn(("shell", "hostile-cmd", "allow"), policy)
        common = self.repo / ".git"
        read_only = runner.sandbox_profile(wt, common, home=home, read_only=True)
        for blocked in ("Library/Secret", "Library/Widen", "Library/Developer/Xcode",
                        "Library/Android/sdk", "Demo-sim.lock"):
            self.assertNotIn(str(home / blocked), read_only)
        normal = runner.sandbox_profile(wt, common, home=home, read_only=False)
        self.assertNotIn(str(home / "Library/Secret"), normal)
        self.assertNotIn(str(home / "Library/Widen"), normal)
        self.assertIn(str(home / "Library/Developer/Xcode"), normal)
        self.assertIn(str(home / "Library/Android/sdk"), normal)
        self.assertIn(f'(literal "{home}/Demo-sim.lock")', normal)

    def test_sandbox_rejects_forbidden_extra_ro_and_extra_rw_paths(self):
        home = self.base / "home"
        state = home / "Library/Developer/skipper/runs/demo"
        state.mkdir(parents=True)
        common = self.repo / ".git"
        canonical = self.repo
        link_parent = home / "link-parent"
        link_parent.symlink_to(home.parent, target_is_directory=True)
        blocked = [
            "/", "..", "/Users", str(home.parent), str(link_parent),
            "~", "~/.ssh", "~/.ssh/id_rsa", "~/.SSH", "~/.Ssh/id_rsa",
            "~//.ssh", "~//.ssh/id_rsa",
            "~/.gnupg", "~/.config", "~/.config/git", "~/.gradle", "~/.gradle/caches",
            "${HOME}/.GRADLE",
            str(state), str(state / "run-1"), str(state.parent),
            str(common), str(common / "config"), str(canonical), str(canonical.parent),
        ]
        for key in ("extra_ro", "extra_rw"):
            for value in blocked:
                with self.subTest(key=key, value=value):
                    (self.repo / ".skipper.toml").write_text(
                        '[project]\nid = "demo"\n\n'
                        f'[sandbox]\n{key} = [{json.dumps(value)}]\n',
                        encoding="utf-8",
                    )
                    with self.assertRaises(runner.Usage) as caught:
                        runner.sandbox_profile(
                            self.repo, common, home=home, state_root=state
                        )
                    self.assertIn(f"sandbox.{key}", str(caught.exception))

    def test_sandbox_rejects_nfd_candidates_against_nfc_home(self):
        home = self.base / unicodedata.normalize("NFC", "Jos\u00e9") / "home"
        state = home / "Library/Developer/skipper/runs/demo"
        state.mkdir(parents=True)
        (home / ".ssh").mkdir()
        (home / ".ssh/id_rsa").write_text("chave", encoding="utf-8")
        common = self.repo / ".git"
        candidates = [
            str(home), str(home / ".ssh"), str(home / ".ssh/id_rsa"),
            str(home.parent), str(state), str(state / "run-1"),
        ]
        for key in ("extra_ro", "extra_rw"):
            for nfc_value in candidates:
                value = unicodedata.normalize("NFD", nfc_value)
                with self.subTest(key=key, value=value):
                    (self.repo / ".skipper.toml").write_text(
                        '[project]\nid = "demo"\n\n'
                        f'[sandbox]\n{key} = [{json.dumps(value)}]\n',
                        encoding="utf-8",
                    )
                    with self.assertRaises(runner.Usage) as caught:
                        runner.sandbox_profile(
                            self.repo, common, home=home, state_root=state
                        )
                    self.assertIn(f"sandbox.{key}", str(caught.exception))

    def test_sandbox_accepts_legitimate_extra_paths(self):
        home = self.base / "home"
        state = home / "Library/Developer/skipper/runs/demo"
        outside = self.base / "outside"
        xcode = home / "Library/Developer/Xcode"
        outside.mkdir(parents=True)
        xcode.mkdir(parents=True)
        (self.repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\n\n'
            '[sandbox]\n'
            f'extra_ro = [{json.dumps(str(outside))}]\n'
            'extra_rw = ["~/Library//Developer/Xcode"]\n',
            encoding="utf-8",
        )
        profile = runner.sandbox_profile(
            self.repo, self.repo / ".git", home=home, state_root=state
        )
        self.assertIn(f'(subpath "{outside}")', profile)
        self.assertIn(f'(subpath "{xcode}")', profile)

    def test_sandbox_profile_le_destino_de_agente_e_skill_instalados_por_symlink(self):
        home = self.base / "home"
        worktree = home / "proj/wt"
        worktree.mkdir(parents=True)
        clone = self.base / "skipper-clone"
        (clone / "agents").mkdir(parents=True)
        (clone / "skill").mkdir()
        agent = clone / "agents" / "skipper-implementador.md"
        agent.write_text("x", encoding="utf-8")
        (home / ".config/opencode/agents").mkdir(parents=True)
        (home / ".config/opencode/skills").mkdir(parents=True)
        (home / ".config/opencode/agents/skipper-implementador.md").symlink_to(agent)
        (home / ".config/opencode/skills/skipper").symlink_to(clone / "skill")
        (home / ".config/opencode/agents/quebrado.md").symlink_to(clone / "nao-existe.md")
        for read_only in (False, True):
            profile = runner.sandbox_profile(
                worktree, home / "proj/.git", home=home, read_only=read_only
            )
            self.assertIn(f'(subpath "{agent.resolve()}")', profile)
            self.assertIn(f'(subpath "{(clone / "skill").resolve()}")', profile)
            self.assertNotIn("nao-existe", profile)

    def test_sandbox_profile_confines_home_and_lists_only_needed_exceptions(self):
        home = self.base / "home"
        worktree = home / "proj/wt"
        worktree.mkdir(parents=True)
        (home / "Library/Developer/Xcode").mkdir(parents=True)
        profile = runner.sandbox_profile(worktree, home / "proj/.git", home=home)
        self.assertIn(f'(subpath "{home}/Library/Developer/Xcode")', profile)
        self.assertNotIn(
            f'(subpath "{home}/Library/Developer/CoreSimulator")', profile
        )  # só o que existe
        self.assertNotIn(f'(subpath "{home}/Library/Developer")', profile)
        self.assertIn(f'(literal "{home}/Demo-sim.lock")', profile)
        self.assertIn(f'(deny file-read-data file-write* (subpath "{home}"))', profile)
        self.assertIn(f'(subpath "{worktree}")', profile)
        self.assertIn(f'(subpath "{home}/.local/share/opencode")', profile)
        self.assertIn(f'(literal "{home}")', profile)
        self.assertIn(f'(literal "{home}/proj/AGENTS.md")', profile)
        self.assertNotIn(
            f'file-write* (subpath "{home}"))\n(allow',
            profile.replace("(deny file-read-data file-write*", "", 1),
        )
        lines = profile.splitlines()
        allow_common = next(
            i
            for i, line in enumerate(lines)
            if line.startswith("(allow file-read-data file-write*")
        )
        deny_state = next(
            i
            for i, line in enumerate(lines)
            if f'(subpath "{home}/Library/Developer/skipper/runs/demo")' in line
        )
        deny_hooks = next(
            i
            for i, line in enumerate(lines)
            if f'(subpath "{home}/proj/.git/hooks")' in line
        )
        self.assertTrue(
            allow_common < deny_state and allow_common < deny_hooks
        )  # a última regra vence
        self.assertIn(f'(literal "{home}/proj/.git/config")', lines[deny_hooks])
        outside = runner.sandbox_profile(
            self.base / "fora", self.base / "fora/.git", home=home
        )
        self.assertNotIn("(allow file-read-data (literal", outside)
        with self.assertRaises(runner.Usage):
            runner.sbpl('/tmp/a"b')

    def test_sandbox_profile_reopens_only_explicit_run_subfolders_after_the_state_deny(self):
        home = self.base / "home"
        worktree = home / "proj/wt"
        worktree.mkdir(parents=True)
        state = home / "Library/Developer/skipper/runs/demo"
        run = state / "20261208-133601-BUG-273"
        rw_path, ro_path = run / "evidence/dump", run / "briefs"
        rw_path.mkdir(parents=True)
        ro_path.mkdir()
        (run / "state.json").write_text("{}", encoding="utf-8")
        profile = runner.sandbox_profile(
            worktree, home / "proj/.git", rw=[rw_path], ro=[ro_path], home=home
        )
        lines = profile.splitlines()
        deny_state = next(
            index
            for index, line in enumerate(lines)
            if line.startswith("(deny ")
            and f'(subpath "{state}")' in line
        )
        allow_rw = next(
            index
            for index in range(deny_state + 1, len(lines))
            if lines[index].startswith("(allow file-read-data file-write*")
            and f'(subpath "{rw_path}")' in lines[index]
        )
        allow_ro = next(
            index
            for index in range(deny_state + 1, len(lines))
            if lines[index].startswith("(allow file-read-data (subpath ")
            and f'(subpath "{ro_path}")' in lines[index]
        )
        self.assertLess(deny_state, allow_rw)  # reaplicado depois do deny: a última regra vence
        self.assertLess(deny_state, allow_ro)
        self.assertFalse(
            any(
                line.startswith("(allow file-read-data file-write*")
                and f'(subpath "{ro_path}")' in line
                for line in lines
            )
        )  # --allow-ro não reabre escrita
        machine_deny = lines[-1]
        self.assertTrue(
            machine_deny.startswith("(deny file-read-data file-write* (literal ")
        )
        for name in ("state.json", "RUN_LOG.md", "CONTEXTO.md"):
            for path in (rw_path, ro_path):
                self.assertIn(f'(literal "{path}/{name}")', machine_deny)
        # Um arquivo da máquina liberado explicitamente também é re-negado por literal.
        literal_release = run / "evidence/state.json"
        literal_release.write_text("{}", encoding="utf-8")
        profile = runner.sandbox_profile(
            worktree, home / "proj/.git", rw=[literal_release], home=home
        )
        self.assertIn(f'(literal "{literal_release}")', profile.splitlines()[-1])

    def test_sandbox_profile_keeps_ro_nested_in_rw_read_only_inside_the_state_root(self):
        home = self.base / "home"
        worktree = home / "proj/wt"
        worktree.mkdir(parents=True)
        run = home / "Library/Developer/skipper/runs/demo/run-1"
        rw_path, ro_path = run / "evidence", run / "evidence/briefs"
        ro_path.mkdir(parents=True)
        profile = runner.sandbox_profile(
            worktree, home / "proj/.git", rw=[rw_path], ro=[ro_path], home=home
        )
        lines = profile.splitlines()
        # Âncora na negação do estado: sem ela, `allow_rw` casaria a allow geral do topo e `deny_ro`
        # casaria o deny geral do `if ro:` — ambos antes do deny do estado, e o teste passaria mesmo
        # sem a reaplicação da liberação dentro do estado.
        deny_state = next(
            index
            for index, line in enumerate(lines)
            if line.startswith("(deny file-read-data file-write*")
            and f'(subpath "{run.parent}")' in line
        )
        allow_rw = next(
            index
            for index in range(deny_state + 1, len(lines))
            if lines[index].startswith("(allow file-read-data file-write*")
            and f'(subpath "{rw_path}")' in lines[index]
        )
        deny_ro = next(
            index
            for index in range(allow_rw + 1, len(lines))
            if lines[index].startswith("(deny file-write*")
            and f'(subpath "{ro_path}")' in lines[index]
        )
        # A liberação rw do estado abre a subpasta inteira; o ro aninhado é negado depois dela
        # (a última regra vence), antes da negação por literal dos arquivos de máquina.
        self.assertLess(allow_rw, deny_ro)
        self.assertEqual(lines[deny_ro], f'(deny file-write* (subpath "{ro_path}"))')
        self.assertTrue(lines[-1].startswith("(deny file-read-data file-write* (literal "))

    def test_sandbox_profile_refuses_the_state_root_and_the_whole_run_folder(self):
        home = self.base / "home"
        worktree = home / "proj/wt"
        worktree.mkdir(parents=True)
        state = home / "Library/Developer/skipper/runs/demo"
        run = state / "run-1"
        run.mkdir(parents=True)
        link = self.base / "atalho-run"
        link.symlink_to(run, target_is_directory=True)
        for path in (state, run, run / "evidence/..", link):
            with self.subTest(path=str(path)):
                for flag in ("rw", "ro"):
                    with self.assertRaises(runner.Usage):
                        runner.sandbox_profile(
                            worktree, home / "proj/.git", home=home, **{flag: [path]}
                        )
        # Fora do estado nada muda: sem reaplicação depois do deny.
        outside = home / "Library/Developer/outra-pasta"
        profile = runner.sandbox_profile(
            worktree, home / "proj/.git", rw=[outside], home=home
        )
        self.assertEqual(profile.count(f'(subpath "{outside}")'), 1)

    def test_resolved_state_root_rejects_invalid_adapter_even_with_explicit_run(self):
        (self.base / ".skipper.toml").write_text('[project]\nname = "Sem Id"\n', encoding="utf-8")
        with self.assertRaises(runner.Usage) as caught:
            runner.resolved_state_root(self.repo, self.run_dir)
        self.assertIn("project.id", str(caught.exception))

    def test_sandbox_profile_rejects_invalid_adapter_as_usage_error(self):
        (self.base / ".skipper.toml").write_text('[project]\nname = "Sem Id"\n', encoding="utf-8")
        with self.assertRaises(runner.Usage) as caught:
            runner.sandbox_profile(self.repo, self.repo / ".git")
        self.assertIn("project.id", str(caught.exception))

    def test_missing_sandbox_fails_closed_unless_explicitly_disabled(self):
        with mock.patch.object(
            runner.shutil,
            "which",
            side_effect=lambda name: None if name == "sandbox-exec" else f"/x/{name}",
        ):
            code, out = self.call(
                "run",
                "--run",
                self.run_dir,
                "--worktree",
                self.repo,
                "--unit",
                "US-999",
                "--prompt-file",
                self.prompt,
            )
        self.assertEqual(code, 2)
        self.assertIn("sandbox", out["error"])

    @unittest.skipUnless(
        sys.platform == "darwin" and runner.shutil.which("sandbox-exec"), "só no macOS"
    )
    def test_sandboxed_context_disables_the_nested_swift_macro_sandbox(self):
        ctx = runner.Context(self.repo)
        try:
            self.assertTrue(ctx.scratch.name.startswith("skipper-opencode-"))
            xcconfig = Path(ctx.env["XCODE_XCCONFIG_FILE"])
            self.assertIn("-disable-sandbox", xcconfig.read_text(encoding="utf-8"))
            self.assertEqual(ctx.argv("run", "--standalone")[:2], ["sandbox-exec", "-f"])
        finally:
            ctx.close()
        self.assertFalse(xcconfig.exists())
        unconfined = runner.Context(self.repo, sandbox=False)
        self.assertNotIn("XCODE_XCCONFIG_FILE", unconfined.env)

    @unittest.skipUnless(
        sys.platform == "darwin" and runner.shutil.which("sandbox-exec"), "só no macOS"
    )
    def test_sandboxed_context_refuses_any_opencode_call_that_could_autostart_the_shared_service(
        self,
    ):
        # Incidente de 2026-12-22: `debug agents` sem --standalone deixava a CLI falar com o
        # serviço compartilhado; sob sandbox-exec ela o autoiniciaria confinado, travando leitura
        # para si e para os filhos (git, MCPs) até alguém reiniciá-lo de fora do sandbox.
        ctx = runner.Context(self.repo)
        try:
            with self.assertRaises(runner.Usage):
                ctx.argv("debug", "agents")
            with self.assertRaises(runner.Usage):
                ctx.argv("run", "--agent", "skipper-implementador")
            ctx.argv("--version")
            ctx.argv("debug", "agents", "--standalone")
            ctx.argv("run", "--standalone", "--agent", "skipper-implementador")
        finally:
            ctx.close()

    # ------------------------------------------------------------ execução

    def risk_reviewer(self):
        path = self.run_dir / "state.json"
        state = json.loads(path.read_text())
        state["orchestrator"] = {"harness": "codex"}
        state["profile"]["harness"] = "codex"
        state["profile"]["roles"]["reviewer_risk"] = {"model": MODEL, "effort": VARIANT, "runner": "opencode"}
        queue = state.get("queue") or []
        unit = next((item for item in queue if item.get("id") == "US-999"), None)
        if unit is None:
            queue.append({"id": "US-999", "risk": "alto"})
        else:
            unit["risk"] = "alto"
        state["queue"] = queue
        path.write_text(json.dumps(state))
        self.spec(agent="skipper-revisor", text=VERDICT,
                  rules=runner.parse_agent_rules(AGENT_FILE.with_name("skipper-revisor.md").read_text()),
                  export={"provider": "opencode-go", "model": "deepseek-v4.1-flash", "variant": "max", "agent": "skipper-revisor"})
        # Só o CLI falso roda sem sandbox nos testes; produção rejeita esse modo para revisão.
        return mock.patch.object(runner, "make_context", side_effect=lambda args: runner.Context(self.repo, sandbox=False, role=args.role))

    def test_risk_reviewer_has_fresh_session_and_records_each_round_separately(self):
        self.run_unit()  # Evidência do implementador deve ser preservada.
        with self.risk_reviewer():
            code, result = self.run_unit("--role", "reviewer_risk", "--review-round", "1")
            self.assertEqual(code, 0, result)
            self.assertEqual((result["agent"], result["role"], result["review_round"]), ("skipper-revisor", "reviewer_risk", 1))
            self.assertTrue(result["verification"]["match"])
            args = [c for c in self.calls() if c["args"][:1] == ["run"]][-1]["args"]
            self.assertEqual(args[args.index("--agent") + 1], "skipper-revisor")
            self.assertNotIn("--session", args)
            self.assertEqual(self.run_unit("--role", "reviewer_risk", "--review-round", "1")[0], 2)
            self.spec(session="ses_round2")
            self.assertEqual(self.run_unit("--role", "reviewer_risk", "--review-round", "2")[0], 0)
        self.assertTrue(runner.record_path(self.run_dir, "US-999").is_file())
        for round_no in (1, 2):
            self.assertTrue(runner.record_path(self.run_dir, "US-999", "reviewer_risk", round_no).is_file())

    def claude_external(self, role, model, variant, agent):
        """Claude Code com revisor/árbitro no OpenCode (escolha do autor, 2026-12-06)."""
        path = self.run_dir / "state.json"
        state = json.loads(path.read_text())
        state["profile"]["roles"][role] = {"model": model, "effort": variant, "runner": "opencode"}
        path.write_text(json.dumps(state))
        provider, name = model.split("/", 1)
        (self.repo / ".opencode/agents/skipper-arbitro.md").write_text(
            AGENT_FILE.with_name("skipper-arbitro.md").read_text(encoding="utf-8"), encoding="utf-8")
        self.spec(agent=agent, text=VERDICT,
                  rules=runner.parse_agent_rules(AGENT_FILE.with_name(f"{agent}.md").read_text()),
                  export={"provider": provider, "model": name, "variant": variant, "agent": agent})
        return mock.patch.object(runner, "make_context", side_effect=lambda args: runner.Context(self.repo, sandbox=False, role=args.role))

    def test_claude_risk_reviewer_runs_on_opencode(self):
        with self.claude_external("reviewer_risk", MODEL, VARIANT, "skipper-revisor"):
            code, result = self.run_unit("--role", "reviewer_risk", "--review-round", "1")
        self.assertEqual(code, 0, result)
        self.assertEqual((result["agent"], result["role"]), ("skipper-revisor", "reviewer_risk"))
        self.assertTrue(result["verification"]["match"])

    def test_claude_arbiter_runs_on_opencode_by_call(self):
        with self.claude_external("arbiter", "opencode-go/glm-5.3", "medium", "skipper-arbitro"):
            self.assertEqual(self.run_unit("--role", "arbiter")[0], 2)  # sem --call
            for extra in (("--call", "Maiúscula"), ("--call", "x", "--review-round", "1"),
                          ("--call", "x", "--session", "ses_old")):
                with self.subTest(extra=extra):
                    self.assertEqual(self.run_unit("--role", "arbiter", *extra)[0], 2)
            code, result = self.run_unit("--role", "arbiter", "--call", "criterios")
            self.assertEqual(code, 0, result)
            self.assertEqual((result["agent"], result["role"]), ("skipper-arbitro", "arbiter"))
            self.assertTrue(result["verification"]["match"])
            args = [c for c in self.calls() if c["args"][:1] == ["run"]][-1]["args"]
            self.assertEqual(args[args.index("--model") + 1], "opencode-go/glm-5.3#medium")
            self.assertNotIn("--session", args)
            self.assertTrue(runner.record_path(self.run_dir, "US-999", "arbiter", call="criterios").is_file())
            self.assertEqual(self.run_unit("--role", "arbiter", "--call", "criterios")[0], 2)
            self.assertEqual(self.run_unit("--role", "arbiter", "--call", "triagem-r1")[0], 0)
        self.assertEqual(self.run_unit("--call", "x")[0], 2)  # --call só no árbitro

    def test_arbiter_agent_is_read_only(self):
        rules = runner.parse_agent_rules(AGENT_FILE.with_name("skipper-arbitro.md").read_text())
        self.assertEqual(
            runner.policy_failures(rules, runner.ARBITER_AGENT, config=self.config), []
        )
        self.assertTrue(runner.policy_failures(
            rules + [{"action": "edit", "resource": "*", "effect": "allow"}],
            runner.ARBITER_AGENT, config=self.config))
        for role in ("arbiter", "arbiter_risk"):
            with self.subTest(role=role):
                args = runner.parser().parse_args([
                    "run", "--role", role, "--worktree", str(self.repo),
                    "--unit", "US-999", "--prompt-file", str(self.prompt),
                    "--model", MODEL, "--no-sandbox",
                ])
                with self.assertRaises(runner.Usage):
                    runner.make_context(args)

    def write_arbiter_agent(self):
        (self.repo / ".opencode/agents/skipper-arbitro.md").write_text(
            AGENT_FILE.with_name("skipper-arbitro.md").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        self.git("add", ".opencode/agents/skipper-arbitro.md")
        self.git("commit", "-qm", "agente arbitro")
        return runner.parse_agent_rules(
            AGENT_FILE.with_name("skipper-arbitro.md").read_text(encoding="utf-8")
        )

    def test_arbiter_risk_is_treated_as_arbiter_everywhere(self):
        self.assertIn("arbiter_risk", runner.EXTERNAL_ROLES)
        self.assertIn("arbiter_risk", runner.READ_ONLY_ROLES)
        self.assertEqual(runner.agent_for("arbiter_risk", self.config), "skipper-arbitro")
        self.assertEqual(
            runner.session_title(self.config, "arbiter_risk", "US-999"),
            "skipper-arbiter_risk-US-999",
        )
        self.write_arbiter_agent()
        self.assertEqual(
            runner.agent_file_check(self.repo, role="arbiter_risk", config=self.config), []
        )

    def test_risk_arbiter_runs_by_call_on_muse_and_antigravity_profiles(self):
        rules = self.write_arbiter_agent()
        self.spec(agent="skipper-arbitro", text=VERDICT, rules=rules,
                  export={"provider": "opencode-go", "model": "glm-5.3",
                          "variant": "high", "agent": "skipper-arbitro"})
        for harness in ("muse", "antigravity"):
            with self.subTest(harness=harness):
                profile = sk_profiles.resolve(harness)
                profile["roles"]["arbiter_risk"] = {
                    "model": "opencode-go/glm-5.3", "effort": "high", "runner": "opencode",
                }
                (self.run_dir / "state.json").write_text(json.dumps({
                    "profile": profile,
                    "orchestrator": {"harness": harness, "model": "m", "effort": "e"},
                    "queue": [{"id": "US-999", "risk": "alto", "platform": "ios",
                               "opus": False, "foundation": False, "opus_marker": False}],
                }), encoding="utf-8")
                call = f"criterios-{harness}"
                with mock.patch.object(
                    runner, "make_context",
                    side_effect=lambda args: runner.Context(
                        self.repo, sandbox=False, role=args.role
                    ),
                ):
                    code, result = self.run_unit("--role", "arbiter_risk", "--call", call)
                    self.assertEqual(code, 0, result)
                    self.assertEqual(
                        (result["agent"], result["role"]),
                        ("skipper-arbitro", "arbiter_risk"),
                    )
                    self.assertTrue(result["verification"]["match"], result["verification"])
                    args = [c for c in self.calls() if c["args"][:1] == ["run"]][-1]["args"]
                    self.assertEqual(args[args.index("--agent") + 1], "skipper-arbitro")
                    self.assertEqual(
                        args[args.index("--title") + 1],
                        "skipper-arbiter_risk-US-999",
                    )
                    self.assertNotIn("--session", args)
                    path = runner.record_path(
                        self.run_dir, "US-999", "arbiter_risk", call=call
                    )
                    self.assertTrue(path.is_file())
                    record = json.loads(path.read_text(encoding="utf-8"))
                    self.assertEqual(
                        (record["role"], record["call"]),
                        ("arbiter_risk", call),
                    )
                    self.assertEqual(
                        runner.record_kind(path.name, "US-999", record), "arbiter"
                    )
                    self.assertEqual(
                        self.run_unit("--role", "arbiter_risk", "--call", call)[0], 2
                    )
                    code, result = self.run_unit(
                        "--role", "arbiter", "--call", f"errado-{harness}"
                    )
                    self.assertEqual(code, 2)
                    self.assertIn("papel esperado é arbiter_risk", result["error"])
                state = json.loads((self.run_dir / "state.json").read_text())
                state["queue"][0]["risk"] = "normal"
                (self.run_dir / "state.json").write_text(json.dumps(state))
                code, result = self.run_unit(
                    "--role", "arbiter_risk", "--call", f"normal-{harness}"
                )
                self.assertEqual(code, 2)
                self.assertIn("papel esperado é arbiter", result["error"])

    def test_role_of_another_runner_names_the_right_script(self):
        (self.run_dir / "state.json").write_text(json.dumps({
            "profile": sk_profiles.resolve("muse"),
            "orchestrator": {"harness": "muse", "model": "m", "effort": "e"},
            "queue": [{"id": "US-999", "risk": "alto", "platform": "ios",
                       "opus": False, "foundation": False, "opus_marker": False}],
        }), encoding="utf-8")
        code, result = self.run_unit("--role", "arbiter_risk", "--call", "x")
        self.assertEqual(code, 2)
        self.assertIn("sk_antigravity_runner.py", result["error"])

    def test_unit_role_check_without_orchestrator_risk(self):
        rules = self.write_arbiter_agent()
        self.spec(agent="skipper-arbitro", text=VERDICT, rules=rules,
                  export={"provider": "opencode-go", "model": "glm-5.3",
                          "variant": "high", "agent": "skipper-arbitro"})
        for harness in ("dsh", "muse", "antigravity"):
            with self.subTest(harness=harness):
                profile = sk_profiles.resolve(harness)
                profile["roles"].pop("orchestrator_risk")
                profile["roles"]["arbiter_risk"] = {
                    "model": "opencode-go/glm-5.3", "effort": "high", "runner": "opencode",
                }
                (self.run_dir / "state.json").write_text(json.dumps({
                    "profile": profile,
                    "orchestrator": {"harness": harness, "model": "m", "effort": "e"},
                    "queue": [{"id": "US-999", "risk": "alto", "platform": "ios",
                               "opus": False, "foundation": False, "opus_marker": False}],
                }), encoding="utf-8")
                with mock.patch.object(
                    runner, "make_context",
                    side_effect=lambda args: runner.Context(
                        self.repo, sandbox=False, role=args.role
                    ),
                ):
                    code, result = self.run_unit(
                        "--role", "arbiter", "--call", f"errado-{harness}"
                    )
                    self.assertEqual(code, 2)
                    self.assertIn("papel esperado é arbiter_risk, recebido arbiter",
                                  result["error"])
                    code, result = self.run_unit(
                        "--role", "arbiter_risk", "--call", f"certo-{harness}"
                    )
                    self.assertEqual(code, 0, result)
                    self.assertEqual(result["role"], "arbiter_risk")
                state = json.loads((self.run_dir / "state.json").read_text())
                state["queue"][0]["risk"] = "normal"
                (self.run_dir / "state.json").write_text(json.dumps(state))
                code, result = self.run_unit(
                    "--role", "arbiter_risk", "--call", f"normal-{harness}"
                )
                self.assertEqual(code, 2)
                self.assertIn("papel esperado é arbiter, recebido arbiter_risk",
                              result["error"])

    def test_unit_role_check_falls_back_to_base_role_when_risk_role_absent(self):
        rules = self.write_arbiter_agent()
        profile = sk_profiles.resolve("muse")
        profile["roles"].pop("orchestrator_risk")
        profile["roles"].pop("arbiter_risk")
        profile["roles"]["arbiter"] = {
            "model": "opencode-go/glm-5.3", "effort": "high", "runner": "opencode",
        }
        (self.run_dir / "state.json").write_text(json.dumps({
            "profile": profile,
            "orchestrator": {"harness": "muse", "model": "m", "effort": "e"},
            "queue": [{"id": "US-999", "risk": "alto", "platform": "ios",
                       "opus": False, "foundation": False, "opus_marker": False}],
        }), encoding="utf-8")
        self.spec(agent="skipper-arbitro", text=VERDICT, rules=rules,
                  export={"provider": "opencode-go", "model": "glm-5.3",
                          "variant": "high", "agent": "skipper-arbitro"})
        with mock.patch.object(
            runner, "make_context",
            side_effect=lambda args: runner.Context(
                self.repo, sandbox=False, role=args.role
            ),
        ):
            code, result = self.run_unit("--role", "arbiter", "--call", "base")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["role"], "arbiter")

    def test_unit_role_check_on_codex_harness_without_orchestrator_risk(self):
        profile = {
            "harness": "codex",
            "roles": {
                "orchestrator": {"model": "gpt-6-luna", "effort": "high"},
                "implementer": {"model": MODEL, "effort": VARIANT, "runner": "opencode"},
                "implementer_risk": {"model": "gemini-helium", "effort": "xhigh"},
                "reviewer": {"model": "gpt-6.2-sol", "effort": "high"},
                "reviewer_risk": {"model": MODEL, "effort": VARIANT, "runner": "opencode"},
            },
        }
        (self.run_dir / "state.json").write_text(json.dumps({
            "profile": profile,
            "orchestrator": {"harness": "codex"},
            "queue": [{"id": "US-999", "risk": "normal", "platform": "ios",
                       "opus": False, "foundation": False, "opus_marker": False}],
        }), encoding="utf-8")
        self.spec(scenario="ok", text=REPORT,
                  rules=runner.parse_agent_rules(AGENT_FILE.read_text(encoding="utf-8")),
                  export={"provider": "opencode-go", "model": "deepseek-v4.1-flash",
                          "variant": VARIANT, "agent": "skipper-implementador"})
        code, result = self.run_unit()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["role"], "implementer")
        code, result = self.run_unit(
            "--role", "reviewer_risk", "--review-round", "1"
        )
        self.assertEqual(code, 2)
        self.assertIn("papel esperado é reviewer, recebido reviewer_risk",
                      result["error"])
        state = json.loads((self.run_dir / "state.json").read_text())
        state["queue"][0]["risk"] = "alto"
        (self.run_dir / "state.json").write_text(json.dumps(state))
        code, result = self.run_unit()
        self.assertEqual(code, 2)
        self.assertIn("papel esperado é implementer_risk, recebido implementer",
                      result["error"])
        code, result = self.run_unit("--role", "implementer_risk")
        self.assertEqual(code, 2)
        self.assertIn("nativo", result["error"])

    def test_fallback_role_is_accepted_only_on_normal_unit(self):
        profile = {
            "harness": "dsh",
            "roles": {
                "orchestrator": {"model": "deepseek-v4.1-flash", "effort": "max"},
                "implementer": {"model": MODEL, "effort": VARIANT, "runner": "opencode"},
                "implementer_risk": {"model": "gemini-helium", "effort": "xhigh"},
                "implementer_fallback": {
                    "model": "opencode-go/glm-5.3", "effort": "high", "runner": "opencode",
                },
                "reviewer": {"model": "opencode-go/glm-5.3-flash", "effort": "max",
                             "runner": "opencode"},
                "reviewer_risk": {"model": MODEL, "effort": "high", "runner": "opencode"},
                "arbiter": {"model": "claude-opus-5-5", "effort": "medium",
                            "runner": "antigravity"},
                "arbiter_risk": {"model": "claude-opus-5-5", "effort": "medium",
                                 "runner": "antigravity"},
            },
        }
        state = {
            "profile": profile,
            "orchestrator": {"harness": "dsh", "model": "deepseek-v4.1-flash",
                             "effort": "max"},
            "queue": [{"id": "US-999", "risk": "normal", "platform": "ios",
                       "opus": False, "foundation": False, "opus_marker": False}],
        }
        (self.run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
        self.spec(scenario="ok", text=REPORT,
                  rules=runner.parse_agent_rules(AGENT_FILE.read_text(encoding="utf-8")),
                  export={"provider": "opencode-go", "model": "glm-5.3",
                          "variant": "high", "agent": "skipper-implementador"})
        code, result = self.run_unit("--role", "implementer_fallback")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["role"], "implementer_fallback")
        state["queue"][0]["risk"] = "alto"
        (self.run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
        code, result = self.run_unit("--role", "implementer_fallback")
        self.assertEqual(code, 2)
        self.assertIn(
            "papel esperado é implementer_risk, recebido implementer_fallback",
            result["error"],
        )

    def test_claude_profile_arbiter_risk_runs_on_opencode_runner(self):
        rules = self.write_arbiter_agent()
        state = json.loads((self.run_dir / "state.json").read_text())
        state["profile"]["roles"]["arbiter_risk"] = {
            "model": "opencode-go/glm-5.3", "effort": "high", "runner": "opencode",
        }
        (self.run_dir / "state.json").write_text(json.dumps(state))
        self.spec(agent="skipper-arbitro", text=VERDICT, rules=rules,
                  export={"provider": "opencode-go", "model": "glm-5.3",
                          "variant": "high", "agent": "skipper-arbitro"})
        with mock.patch.object(
            runner, "make_context",
            side_effect=lambda args: runner.Context(
                self.repo, sandbox=False, role=args.role
            ),
        ):
            code, result = self.run_unit("--role", "arbiter_risk", "--call", "criterios")
        self.assertEqual(code, 0, result)
        self.assertEqual((result["agent"], result["role"]),
                         ("skipper-arbitro", "arbiter_risk"))
        self.assertTrue(result["verification"]["match"], result["verification"])
        path = self.run_dir / "external-agents/US-999-arbiter_risk-criterios.json"
        self.assertTrue(path.is_file())

    def test_codex_reviewer_override_uses_glm_and_separate_read_only_role(self):
        state_file = self.run_dir / "state.json"
        state = json.loads(state_file.read_text())
        state["orchestrator"] = {"harness": "codex"}
        state["profile"] = {"harness": "codex", "roles": {
            **runner.sk_codex_profile.DEFAULT_ROLES,
            "reviewer": {"model": "opencode-go/glm-5.3-flash", "effort": "max", "runner": "opencode"},
        }}
        state["queue"] = [{"id": "US-999", "risk": "normal"}]
        state_file.write_text(json.dumps(state))
        self.spec(
            agent="skipper-revisor",
            rules=runner.parse_agent_rules(AGENT_FILE.with_name("skipper-revisor.md").read_text()),
            export={"provider": "opencode-go", "model": "glm-5.3-flash", "variant": "max",
                    "agent": "skipper-revisor"},
        )
        review = ("--role", "reviewer", "--review-round", "1")
        self.assertEqual(self.run_unit(*review, "--no-sandbox")[0], 2)
        with mock.patch.object(runner, "make_context",
                               side_effect=lambda args: runner.Context(self.repo, sandbox=False, role=args.role)):
            code, result = self.run_unit(*review)
            self.assertEqual(code, 0, result)
            self.assertTrue(result["verification"]["match"])
            self.assertEqual(result["agent"], "skipper-revisor")
            self.assertTrue(runner.record_path(self.run_dir, "US-999", "reviewer", 1).is_file())
            self.assertFalse(runner.record_path(self.run_dir, "US-999").exists())

    def test_risk_reviewer_refuses_continuing_session_or_running_without_round(self):
        with self.risk_reviewer():
            for args in (("--role", "reviewer_risk"),
                         ("--role", "reviewer_risk", "--review-round", "1", "--session", "ses_old")):
                self.assertEqual(self.run_unit(*args)[0], 2)
        self.assertFalse(any(c["args"][:1] == ["run"] for c in self.calls()))

    def test_risk_reviewer_round_three_requires_and_records_author_approval(self):
        approval = "Autor autorizou a 3ª rodada de review do BUG-999 na conversa"
        with self.risk_reviewer():
            for extra in ((), ("--author-approved", "   ")):
                code, result = self.run_unit("--role", "reviewer_risk", "--review-round", "3", *extra)
                self.assertEqual(code, 2, result)
                self.assertIn("--author-approved", result["error"])
            # A flag é exclusiva da rodada 3.
            self.assertEqual(self.run_unit("--role", "reviewer_risk", "--review-round", "1",
                                           "--author-approved", approval)[0], 2)
            self.assertFalse(any(c["args"][:1] == ["run"] for c in self.calls()))
            code, result = self.run_unit("--role", "reviewer_risk", "--review-round", "3",
                                         "--author-approved", approval)
            self.assertEqual(code, 0, result)
            self.assertEqual((result["review_round"], result["author_approval"]), (3, approval))
            self.assertTrue(result["verification"]["match"])
            record = runner.read_record(runner.record_path(self.run_dir, "US-999", "reviewer_risk", 3))
            self.assertEqual((record["status"], record["review_round"], record["author_approval"]),
                             ("completed", 3, approval))
            evidence = json.loads(Path(result["result_file"]).read_text())
            self.assertEqual(evidence["author_approval"], approval)
            self.assertTrue(Path(result["result_file"]).name.startswith("reviewer_risk-US-999-r3-"))
            # Rodadas 1 e 2 seguem iguais: sem a flag e sem o campo na evidência/registro.
            code, result = self.run_unit("--role", "reviewer_risk", "--review-round", "1")
            self.assertEqual(code, 0, result)
            self.assertNotIn("author_approval", result)
            record = runner.read_record(runner.record_path(self.run_dir, "US-999", "reviewer_risk", 1))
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
        with self.risk_reviewer():
            for number, expected in ((3, 0), (4, 0), (5, 2), (6, 2)):
                code, result = self.run_unit("--role", "reviewer_risk", "--review-round", str(number))
                self.assertEqual(code, expected, result)
                self.assertNotIn("author_approval", result)

    def test_reviewer_exige_rodada_reservada_antes_de_lancar(self):
        state_path = self.run_dir / "state.json"
        state = json.loads(state_path.read_text())
        state.pop("reviews", None)
        state_path.write_text(json.dumps(state))
        with self.risk_reviewer():
            code, result = self.run_unit("--role", "reviewer_risk", "--review-round", "1")
        self.assertEqual(code, 2, result)
        self.assertIn("review-begin", result["error"])
        self.assertFalse(any(c["args"][:1] == ["run"] for c in self.calls()))

    def test_budget_do_adaptador_3_sem_extra_aceita_terceira_e_recusa_quarta(self):
        adapter = self.base / ".skipper.toml"
        text = adapter.read_text(encoding="utf-8")
        adapter.write_text(
            text.replace(
                "[delivery]\n",
                "[delivery]\nreview_budget = 3\nreview_extra_with_author = false\n",
                1,
            ),
            encoding="utf-8",
        )
        with self.risk_reviewer():
            code, result = self.run_unit("--role", "reviewer_risk", "--review-round", "3")
            self.assertEqual(code, 0, result)
            code, result = self.run_unit("--role", "reviewer_risk", "--review-round", "4")
        self.assertEqual(code, 2, result)
        self.assertIn("orçamento", result["error"])

    def test_reviewer_android_regular_usa_state_reviews_sem_inflar_rounds_legado(self):
        state_path = self.run_dir / "state.json"
        state = json.loads(state_path.read_text())
        state["queue"] = [
            {
                "id": "US-999",
                "title": "Android",
                "status": "in_progress",
                "platform": "android",
                "rounds": {"review": 3, "fix": 1},
            }
        ]
        state["reviews"] = reserved_reviews("US-999", (1,))
        state_path.write_text(json.dumps(state))
        with self.risk_reviewer():
            code, result = self.run_unit("--role", "reviewer_risk", "--review-round", "1")
        self.assertEqual(code, 0, result)
        saved = json.loads(state_path.read_text())
        self.assertEqual(saved["queue"][0]["rounds"], {"review": 3, "fix": 1})
        record = saved["reviews"]["US-999"]["cycles"][0]["rounds"][0]
        self.assertIn("launched_at", record)
        self.assertEqual(record["launch_pid"], os.getpid())
        self.assertEqual(record["launch_runner"], "opencode")

    def test_segundo_lancamento_da_mesma_rodada_antes_do_bind_e_recusado(self):
        with self.risk_reviewer():
            code, result = self.run_unit("--role", "reviewer_risk", "--review-round", "1")
            self.assertEqual(code, 0, result)
            runner.record_path(
                self.run_dir, "US-999", "reviewer_risk", 1
            ).unlink()
            launches = len(
                [c for c in self.calls() if c["args"][:1] == ["run"]]
            )
            code, result = self.run_unit("--role", "reviewer_risk", "--review-round", "1")
        self.assertEqual(code, 2, result)
        self.assertIn("review-cancel", result["error"])
        self.assertIn("review-begin", result["error"])
        self.assertEqual(
            len([c for c in self.calls() if c["args"][:1] == ["run"]]),
            launches,
        )

    def test_reviewer_policy_denies_edits_commits_and_builds_and_cannot_disable_sandbox(self):
        rules = runner.parse_agent_rules(AGENT_FILE.with_name("skipper-revisor.md").read_text())
        self.assertEqual(
            runner.policy_failures(rules, runner.REVIEW_AGENT, config=self.config), []
        )
        self.assertTrue(runner.policy_failures(
            rules + [{"action": "edit", "resource": "*", "effect": "allow"}],
            runner.REVIEW_AGENT, config=self.config))
        for command in ("make gen", "make build", 'make test TEST_ONLY="AppTests/ExampleTests"'):
            leaked = rules + [{"action": "shell", "resource": command, "effect": "allow"}]
            self.assertTrue(any(
                command in item
                for item in runner.policy_failures(
                    leaked, runner.REVIEW_AGENT, config=self.config
                )
            ), command)
        args = runner.parser().parse_args(["probe", "--role", "reviewer_risk", "--worktree", str(self.repo), "--model", MODEL, "--no-sandbox"])
        with self.assertRaises(runner.Usage):
            runner.make_context(args)

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec"), "exige sandbox-exec do macOS")
    def test_system_sandbox_allows_implementation_but_blocks_review_writes(self):
        sandbox_probe.skip_if_nested_sandbox_unavailable(self)
        targets = [self.repo / "probe.txt", self.repo / ".git" / "probe.txt"]
        script = '''import json,pathlib,sys
targets = [pathlib.Path(p) for p in sys.argv[1:]]
result = {"read": targets[0].read_text(), "writable": []}
for target in targets:
    try:
        target.write_text("write probe")
        result["writable"].append(True)
    except PermissionError:
        result["writable"].append(False)
print(json.dumps(result))
'''
        for read_only in (False, True):
            targets[0].write_text("fixture")
            sbpl = runner.sandbox_profile(self.repo, self.repo / ".git", read_only=read_only)
            proc = subprocess.run(["sandbox-exec", "-p", sbpl, sys.executable, "-B", "-c", script, *map(str, targets)],
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout), {"read": "fixture", "writable": [not read_only, not read_only]})

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec"), "exige sandbox-exec do macOS")
    def test_system_sandbox_honors_only_the_explicit_run_subfolder(self):
        sandbox_probe.skip_if_nested_sandbox_unavailable(self)
        home = self.base / "home"
        state = home / "Library/Developer/skipper/runs/demo"
        run = state / "run-1"
        rw_dir, ro_dir = run / "evidence/dump", run / "briefs"
        nested_ro = rw_dir / "briefs"
        rw_dir.mkdir(parents=True)
        ro_dir.mkdir()
        nested_ro.mkdir()
        (run / "state.json").write_text("segredo", encoding="utf-8")
        (ro_dir / "nota.md").write_text("briefing", encoding="utf-8")
        (nested_ro / "nota.md").write_text("briefing aninhado", encoding="utf-8")
        profile = runner.sandbox_profile(
            self.repo, self.repo / ".git", rw=[rw_dir], ro=[ro_dir, nested_ro], home=home
        )
        script = '''import json, pathlib, sys
rw, ro, nested_ro, state, note = (pathlib.Path(p) for p in sys.argv[1:])
result = {}
try:
    (rw / "probe.txt").write_text("ok")
    result["rw_write"] = True
except PermissionError:
    result["rw_write"] = False
try:
    (ro / "probe.txt").write_text("nao")
    result["ro_write"] = True
except PermissionError:
    result["ro_write"] = False
try:
    (nested_ro / "probe.txt").write_text("nao")
    result["nested_ro_write"] = True
except PermissionError:
    result["nested_ro_write"] = False
try:
    result["ro_read"] = note.read_text()
except PermissionError:
    result["ro_read"] = "negado"
try:
    result["nested_ro_read"] = (nested_ro / "nota.md").read_text()
except PermissionError:
    result["nested_ro_read"] = "negado"
try:
    result["state_read"] = state.read_text()
except PermissionError:
    result["state_read"] = "negado"
print(json.dumps(result))
'''
        proc = subprocess.run(
            ["sandbox-exec", "-p", profile, sys.executable, "-B", "-c", script,
             str(rw_dir), str(ro_dir), str(nested_ro), str(run / "state.json"),
             str(ro_dir / "nota.md")],
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            json.loads(proc.stdout),
            {"rw_write": True, "ro_write": False, "nested_ro_write": False,
             "ro_read": "briefing", "nested_ro_read": "briefing aninhado",
             "state_read": "negado"},
        )

    def test_risk_reviewer_verification_rejects_exported_implementer_agent(self):
        with self.risk_reviewer():
            self.spec(export={"provider": "opencode-go", "model": "deepseek-v4.1-flash", "variant": "max", "agent": "skipper-implementador"})
            code, result = self.run_unit("--role", "reviewer_risk", "--review-round", "1")
        self.assertEqual(code, 1)
        self.assertFalse(result["verification"]["match"])

    def test_codex_run_records_evidence_and_verifies_external_model(self):
        state_path = self.run_dir / "state.json"
        state = json.loads(state_path.read_text())
        state["profile"]["harness"] = "codex"
        state["orchestrator"] = {"harness": "codex"}
        state["queue"] = [{"id": "US-999", "risk": "normal"}]
        state_path.write_text(json.dumps(state))
        code, result = self.run_unit()
        self.assertEqual(code, 0, result)
        self.assertTrue(result["verification"]["match"])
        self.assertEqual(result["session"], "ses_test")
        record = runner.read_record(runner.record_path(self.run_dir, "US-999"))
        self.assertEqual((record["status"], record["verified"]), ("completed", True))

    def test_successful_run_pins_model_variant_pwd_and_records_evidence(self):
        code, result = self.run_unit()
        self.assertEqual(code, 0, result)
        self.assertEqual(
            (result["status"], result["session"], result["final_text"]),
            ("completed", "ses_test", REPORT),
        )
        self.assertTrue(result["verification"]["match"])
        self.assertEqual(
            (result["delivery"]["complete"], result["delivery"]["report"],
             result["delivery"]["dirty_files"], result["delivery"]["reasons"]),
            (True, True, 0, []),
        )
        self.assertEqual(result["git"]["branch"], "feat/us-999-teste")
        launch = next(c for c in self.calls() if c["args"][:1] == ["run"])
        self.assertEqual(launch["pwd"], str(self.repo))
        self.assertEqual(launch["cwd"], str(self.repo))
        self.assertNotIn("GITHUB_TOKEN", launch["env"])
        args = launch["args"]
        self.assertEqual(args[args.index("--model") + 1], f"{MODEL}#{VARIANT}")
        self.assertEqual(args[args.index("--agent") + 1], "skipper-implementador")
        for flag in ("--standalone", "--format"):
            self.assertIn(flag, args)
        self.assertNotIn("--auto", args)
        self.assertEqual(args[-1], self.prompt.read_text(encoding="utf-8"))
        record = json.loads(
            (self.run_dir / "external-agents/US-999.json").read_text(encoding="utf-8")
        )
        self.assertEqual(
            (record["status"], record["session"], record["verified"]),
            ("completed", "ses_test", True),
        )
        evidence = self.run_dir / "evidence"
        self.assertEqual(
            sorted(p.suffix for p in evidence.iterdir()),
            [".json", ".jsonl", ".log", ".md"],
        )

    def test_valid_delivery_with_clean_tree_and_report_completes(self):
        self.spec(text="## Relatório final\nDiagnóstico: causa não confirmada; nenhuma alteração.")
        code, result = self.run_unit()
        self.assertEqual((code, result["status"]), (0, "completed"))
        self.assertEqual(result["git"]["dirty_files"], 0)
        self.assertEqual(result["git"]["dirty_paths"], [])
        self.assertTrue(result["delivery"]["complete"])
        self.assertEqual(result["delivery"]["reasons"], [])
        record = runner.read_record(runner.record_path(self.run_dir, "US-999"))
        self.assertEqual((record["status"], record["delivery"]["complete"]), ("completed", True))

    def test_dirty_worktree_after_completion_is_incomplete_and_retainable(self):
        self.spec(dirty=True)
        code, result = self.run_unit()
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertEqual(result["session"], "ses_test")
        self.assertTrue(result["verification"]["match"])
        self.assertEqual(result["git"]["dirty_files"], 1)
        self.assertEqual(result["git"]["dirty_paths"], ["?? sujo.txt"])
        self.assertFalse(result["delivery"]["complete"])
        self.assertTrue(result["delivery"]["report"])
        self.assertTrue(any("não commitado" in reason for reason in result["delivery"]["reasons"]))
        record = runner.read_record(runner.record_path(self.run_dir, "US-999"))
        self.assertEqual((record["status"], record["session"]), ("incomplete", "ses_test"))
        self.assertEqual(record["delivery"]["reasons"], result["delivery"]["reasons"])

    def test_missing_final_report_is_incomplete_even_with_a_clean_tree(self):
        self.spec(text="Aguardando a bateria de 10 repetições terminar (roda em background; serei retomado quando concluir)")
        code, result = self.run_unit()
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertEqual(result["git"]["dirty_files"], 0)
        self.assertFalse(result["delivery"]["report"])
        self.assertFalse(result["delivery"]["complete"])
        self.assertEqual(len(result["delivery"]["reasons"]), 1)
        self.assertIn("## Relatório final", result["delivery"]["reasons"][0])
        self.assertEqual(result["session"], "ses_test")

    def test_report_heading_with_decomposed_accent_is_normalized_and_accepted(self):
        self.spec(text="## Relato\u0301rio final\nDiagnóstico sem alterações.")
        code, result = self.run_unit()
        self.assertEqual((code, result["status"]), (0, "completed"))
        self.assertTrue(result["delivery"]["report"])
        self.assertEqual(result["delivery"]["reasons"], [])

    def test_report_heading_must_be_the_first_non_empty_line(self):
        for text in (
            "```\n## Relatório final\ncorpo\n```",  # mera citação dentro de bloco de código
            "Feito.\n\n## Relatório final\ncorpo",  # prefácio antes do cabeçalho
        ):
            with self.subTest(text=text):
                self.spec(text=text)
                code, result = self.run_unit()
                self.assertEqual((code, result["status"]), (1, "incomplete"))
                self.assertFalse(result["delivery"]["report"])
                self.assertIn("primeira linha", result["delivery"]["reasons"][0])

    def test_report_heading_without_body_is_incomplete(self):
        self.spec(text="## Relatório final\n\n   \n")
        code, result = self.run_unit()
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertFalse(result["delivery"]["report"])
        self.assertIn("sem corpo", result["delivery"]["reasons"][0])

    def test_incomplete_run_is_resumed_with_the_same_session(self):
        self.spec(dirty=True)
        code, first = self.run_unit()
        self.assertEqual((code, first["status"]), (1, "incomplete"))
        (self.repo / "sujo.txt").unlink()
        self.spec(dirty=False, text=REPORT)
        code, second = self.run_unit("--session", first["session"])
        self.assertEqual((code, second["status"]), (0, "completed"))
        self.assertEqual(second["session"], first["session"])
        launch = [c for c in self.calls() if c["args"][:1] == ["run"]][-1]["args"]
        self.assertEqual(launch[launch.index("--session") + 1], "ses_test")
        record = runner.read_record(runner.record_path(self.run_dir, "US-999"))
        self.assertEqual((record["status"], record["session"]), ("completed", "ses_test"))

    def test_correction_round_continues_the_same_session(self):
        code, _ = self.run_unit("--session", "ses_test")
        self.assertEqual(code, 0)
        args = next(c for c in self.calls() if c["args"][:1] == ["run"])["args"]
        self.assertEqual(args[args.index("--session") + 1], "ses_test")

    def test_quota_error_is_reported_as_limit_failure_not_hidden(self):
        self.spec(scenario="quota")
        code, result = self.run_unit()
        self.assertEqual(code, 4)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["errors"][0]["type"], "provider.quota")
        self.assertEqual(result["errors"][0]["status"], 402)
        self.assertEqual(result["limit"]["kind"], "quota")
        self.assertEqual(result["limit"]["provider"], "opencode")
        self.assertIsNone(result["limit"]["reset_at"])
        self.assertIn("Insufficient account funds", result["limit"]["raw"])
        record = json.loads(
            (self.run_dir / "external-agents/US-999.json").read_text(encoding="utf-8")
        )
        self.assertEqual(record["status"], "failed")

    def test_failure_keeps_failed_status_even_with_a_dirty_tree(self):
        self.spec(scenario="quota", dirty=True)
        code, result = self.run_unit()
        self.assertEqual((code, result["status"]), (4, "failed"))
        self.assertEqual(result["git"]["dirty_files"], 1)
        self.assertNotIn("delivery", result)
        record = runner.read_record(runner.record_path(self.run_dir, "US-999"))
        self.assertEqual(record["status"], "failed")

    def test_quota_text_in_agent_report_is_not_limit_on_incomplete_delivery(self):
        self.spec(text="Relatório final: quota exceeded; rate_limit; HTTP 429", dirty=True)
        code, result = self.run_unit()
        self.assertEqual((code, result["status"]), (1, "incomplete"))
        self.assertIsNone(result["limit"])

    def test_idle_watchdog_kills_a_hung_process(self):
        self.spec(scenario="hang")
        started = time.monotonic()
        code, result = self.run_unit("--idle-minutes", "0.03")
        self.assertEqual((code, result["status"]), (1, "stalled"))
        self.assertLess(time.monotonic() - started, 30)
        pid = int((self.bin / "pid.txt").read_text())
        time.sleep(0.3)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_mismatched_session_fails_verification_even_when_the_run_completed(self):
        self.spec(
            export={
                "provider": "opencode",
                "model": "cat-jam-free",
                "variant": None,
                "agent": "build",
            }
        )
        code, result = self.run_unit()
        self.assertEqual((code, result["status"]), (1, "completed"))
        self.assertFalse(result["verification"]["match"])
        self.assertTrue(
            any(
                "modelo observado" in reason
                for reason in result["verification"]["reasons"]
            )
        )

    def test_check_session_compares_model_variant_agent_and_directory(self):
        def data(
            model="deepseek-v4.1-flash",
            variant="max",
            agent="skipper-implementador",
            directory=str(self.repo),
            extra=(),
        ):
            messages = [
                {
                    "type": "assistant",
                    "agent": agent,
                    "model": {
                        "providerID": "opencode-go",
                        "id": model,
                        "variant": variant,
                    },
                }
            ]
            messages += [
                {
                    "type": "assistant",
                    "agent": name,
                    "model": {
                        "providerID": "opencode-go",
                        "id": model,
                        "variant": variant,
                    },
                }
                for name in extra
            ]
            return {
                "info": {"id": "ses_x", "location": {"directory": directory}},
                "messages": messages,
            }

        check = lambda payload, variant=VARIANT: runner.check_session(
            payload, MODEL, variant, self.repo
        )["match"]
        self.assertTrue(check(data()))
        self.assertTrue(check(data(extra=("title", "compaction"))))
        self.assertFalse(check(data(model="wrong-model")))
        self.assertFalse(check(data(variant="high")))
        self.assertFalse(check(data(agent="build")))
        self.assertFalse(check(data(extra=("explore",))))
        self.assertFalse(check(data(directory=str(self.base))))
        self.assertFalse(
            check({"info": {"location": {"directory": str(self.repo)}}, "messages": []})
        )
        self.assertTrue(
            check(data(variant="default"), variant="")
        )  # sem variante, o OpenCode registra "default"

    def test_report_heading_regex_comes_from_the_single_constant(self):
        self.assertTrue(runner.REPORT_HEADING.fullmatch(sk_handoff.REPORT_HEADING))
        self.assertTrue(runner.REPORT_HEADING.fullmatch("## Relatorio final"))
        self.assertEqual(
            runner.REPORT_HEADING.pattern, runner.report_heading_regex().pattern
        )
        with mock.patch.object(sk_handoff, "REPORT_HEADING", "## Resultado final"):
            custom = runner.report_heading_regex()
            self.assertTrue(custom.fullmatch("## Resultado final"))
            self.assertFalse(custom.fullmatch("## Relatório final"))

    def test_agent_file_check_finds_global_opencode_agent_when_absent_in_worktree(self):
        global_dir = self.base / "xdg-config" / "opencode" / "agents"
        global_dir.mkdir(parents=True)
        for name in ("skipper-implementador", "skipper-revisor", "skipper-arbitro"):
            (global_dir / f"{name}.md").write_text(
                (REPO / "agents" / "opencode" / f"{name}.md").read_text(
                    encoding="utf-8"
                ),
                encoding="utf-8",
            )
        shutil.rmtree(self.repo / ".opencode")
        self.git("add", "-A")
        self.git("commit", "-qm", "sem agentes locais")
        config = runner.sk_config.load_config(self.base)
        self.assertEqual(
            runner.agent_file_check(
                self.repo, "skipper-implementador", config=config
            ),
            [],
        )
        code, result = self.run_unit()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["agent"], "skipper-implementador")
        args = [c for c in self.calls() if c["args"][:1] == ["run"]][-1]["args"]
        self.assertEqual(args[args.index("--agent") + 1], "skipper-implementador")

    def test_legacy_ac_prefix_is_accepted_when_adapter_declares_it(self):
        (self.repo / ".opencode/agents/ac-implementador.md").write_text(
            LEGACY_AGENT_FILE.read_text(encoding="utf-8"), encoding="utf-8"
        )
        (self.repo / ".opencode/agents/ac-revisor.md").write_text(
            LEGACY_AGENT_FILE.with_name("ac-revisor.md").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        self.git("add", ".opencode")
        self.git("commit", "-qm", "agentes legados")
        toml = self.base / ".skipper.toml"
        toml.write_text(
            toml.read_text(encoding="utf-8")
            + '\n[harness.opencode]\nagent_prefix = "ac"\n',
            encoding="utf-8",
        )
        config = runner.sk_config.load_config(self.base)
        self.assertEqual(runner.agent_prefix(config), "ac")
        self.assertEqual(runner.agent_for("implementer", config), "ac-implementador")
        self.assertEqual(runner.agent_for("reviewer", config), "ac-revisor")
        self.assertEqual(runner.agent_for("arbiter", config), "ac-arbitro")
        self.assertEqual(
            runner.agent_file_check(self.repo, config=config, role="implementer"), []
        )
        self.spec(
            agent="ac-implementador",
            rules=runner.parse_agent_rules(
                LEGACY_AGENT_FILE.read_text(encoding="utf-8")
            ),
            export={
                "provider": "opencode-go",
                "model": "deepseek-v4.1-flash",
                "variant": "max",
                "agent": "ac-implementador",
            },
        )
        self.assertEqual(
            runner.session_title(config, "implementer", "US-999"),
            "ac-implementer-US-999",
        )
        code, result = self.run_unit()
        self.assertEqual(code, 0, result)
        self.assertEqual(result["agent"], "ac-implementador")
        args = [c for c in self.calls() if c["args"][:1] == ["run"]][-1]["args"]
        self.assertEqual(args[args.index("--agent") + 1], "ac-implementador")
        self.assertEqual(args[args.index("--title") + 1], "ac-implementer-US-999")

    def test_refusals_main_branch_native_profile_missing_agent_and_duplicate_launch(
        self,
    ):
        self.git("checkout", "-q", "main")
        self.assertEqual(self.run_unit()[0], 2)
        self.git("checkout", "-q", "feat/us-999-teste")
        self.set_profile({"model": "claude-opus-5-5", "effort": "xhigh"})
        code, out = self.run_unit()
        self.assertEqual(code, 2)
        self.assertIn("nativo", out["error"])
        self.set_profile({"model": MODEL, "effort": VARIANT, "runner": "opencode"})
        write = runner.write_record
        write(self.run_dir, "US-999", pid=os.getpid(), status="running")
        with mock.patch.object(runner, "alive", return_value=True):
            code, out = self.run_unit()
        self.assertEqual(code, 2)
        self.assertIn("já está ativo", out["error"])
        (self.repo / ".opencode/agents/skipper-implementador.md").unlink()
        write(self.run_dir, "US-999", status="completed")
        code, out = self.run_unit()
        self.assertEqual(code, 2)
        self.assertIn("integre origin/main", out["error"])
        self.assertEqual([c for c in self.calls() if c["args"][:1] == ["run"]], [])

    def test_run_requires_a_place_for_evidence_and_rejects_option_like_prompts(self):
        code, out = self.call(
            "run",
            "--worktree",
            self.repo,
            "--unit",
            "US-999",
            "--prompt-file",
            self.prompt,
            "--model",
            MODEL,
            "--variant",
            VARIANT,
            "--no-sandbox",
        )
        self.assertEqual(code, 2)
        self.assertIn("evidência", out["error"])
        self.prompt.write_text("--auto implemente\n", encoding="utf-8")
        self.assertEqual(self.run_unit()[0], 2)
        both = self.call(
            "run",
            "--run",
            self.run_dir,
            "--model",
            MODEL,
            "--worktree",
            self.repo,
            "--unit",
            "US-999",
            "--prompt-file",
            self.prompt,
            "--no-sandbox",
        )
        self.assertEqual(both[0], 2)

    def test_dry_run_shows_the_command_without_launching(self):
        code, out = self.call(
            "run",
            "--run",
            self.run_dir,
            "--worktree",
            self.repo,
            "--unit",
            "US-999",
            "--prompt-file",
            self.prompt,
            "--no-sandbox",
            "--dry-run",
        )
        self.assertEqual(code, 0)
        self.assertTrue(out["dry_run"])
        self.assertIn(f"{MODEL}#{VARIANT}", out["argv"])
        self.assertNotIn("GITHUB_TOKEN", out["env"])
        self.assertEqual([c for c in self.calls() if c["args"][:1] == ["run"]], [])
        temp_out = runner.out_dir_for(mock.Mock(run=None, out_dir=None))
        try:
            self.assertTrue(temp_out.name.startswith("skipper-opencode-out-"))
        finally:
            shutil.rmtree(temp_out, ignore_errors=True)

    def test_unit_accepts_more_than_three_digits(self):
        code, result = self.run_unit(unit="US-1000")
        self.assertEqual((code, result["status"]), (0, "completed"))

    def test_unit_accepts_parser_ids_and_rejects_other_shapes(self):
        for good in ("BUG-170", "BUG-1", "CC-SPIKE-003"):
            with self.subTest(unit=good):
                code, result = self.run_unit(unit=good)
                self.assertEqual((code, result["status"]), (0, "completed"))
        for bad in ("bug-170", "BUG", "../US-001"):
            with self.subTest(unit=bad):
                self.assertEqual(self.run_unit(unit=bad)[0], 2)

    # ------------------------------------------------------------ probe, verify, status

    def test_probe_runs_every_check_and_cleans_its_session(self):
        self.spec(text="OK")  # O probe não é entrega: não exige a seção de relatório.
        code, out = self.call(
            "probe",
            "--worktree",
            self.repo,
            "--model",
            MODEL,
            "--variant",
            VARIANT,
            "--no-sandbox",
            "--out-dir",
            self.base / "probe",
        )
        self.assertEqual((code, out["ok"]), (0, True), out)
        self.assertEqual(
            [c["name"] for c in out["checks"]],
            [
                "opencode",
                "sandbox",
                "agente (arquivo)",
                "agente (permissões resolvidas)",
                "modelo responde",
                "sessão confere",
            ],
        )
        self.assertEqual(out["out_dir"], str(self.base / "probe"))
        self.assertTrue(
            any(c["args"][:2] == ["session", "delete"] for c in self.calls())
        )
        # BUG(2026-12-22): sem --standalone, a resolução de regras (`debug agents`) deixava a CLI
        # falar com o serviço compartilhado e, sob sandbox-exec, autoiniciá-lo confinado.
        debug_calls = [c for c in self.calls() if c["args"][:2] == ["debug", "agents"]]
        self.assertTrue(debug_calls)
        for call in debug_calls:
            self.assertIn("--standalone", call["args"])

    def test_probe_reports_quota_and_global_config_leaks_before_spending_anything(self):
        self.spec(scenario="quota")
        code, out = self.call(
            "probe",
            "--worktree",
            self.repo,
            "--model",
            MODEL,
            "--variant",
            VARIANT,
            "--no-sandbox",
            "--out-dir",
            self.base / "probe",
        )
        self.assertEqual((code, out["ok"]), (4, False))
        self.assertEqual(out["limit"]["kind"], "quota")
        self.assertIn(
            "provider.quota",
            next(c for c in out["checks"] if c["name"] == "modelo responde")["detail"],
        )
        self.spec(
            scenario="ok",
            rules=self.spec_rules()
            + [{"action": "gmail_*", "resource": "*", "effect": "allow"}],
        )
        calls_before = len(self.calls())
        code, out = self.call(
            "probe",
            "--worktree",
            self.repo,
            "--model",
            MODEL,
            "--variant",
            VARIANT,
            "--no-sandbox",
            "--out-dir",
            self.base / "probe",
        )
        self.assertEqual((code, out["ok"]), (1, False))
        self.assertNotIn("modelo responde", [c["name"] for c in out["checks"]])
        self.assertFalse(
            [c for c in self.calls()[calls_before:] if c["args"][:1] == ["run"]]
        )

    def spec_rules(self):
        return json.loads((self.bin / "spec.json").read_text(encoding="utf-8"))["rules"]

    def test_verify_command_and_status_groups(self):
        code, out = self.call(
            "verify",
            "--run",
            self.run_dir,
            "--worktree",
            self.repo,
            "--session",
            "ses_test",
            "--no-sandbox",
        )
        self.assertEqual((code, out["match"]), (0, True))
        runner.write_record(self.run_dir, "US-001", pid=1, status="running")
        runner.write_record(self.run_dir, "US-002", pid=2, status="running")
        runner.write_record(self.run_dir, "US-003", pid=3, status="completed")
        with mock.patch.object(runner, "alive", side_effect=lambda pid: pid == 1):
            code, out = self.call("status", "--run", self.run_dir)
        self.assertEqual(code, 0)
        self.assertEqual([r["unit"] for r in out["active"]], ["US-001"])
        self.assertEqual(
            [(r["unit"], r["status"]) for r in out["lost"]], [("US-002", "lost")]
        )
        self.assertEqual([r["unit"] for r in out["finished"]], ["US-003"])


class ProfileIntegration(unittest.TestCase):
    BASE = {role: {"model": "claude-opus-5-5", "effort": "xhigh"} for role in ROLES}

    def profile(self, harness="claude", **overrides):
        roles = {**self.BASE, **overrides}
        return {"harness": harness, "roles": roles, "source": "Teste"}

    def test_default_implementer_is_deepseek_through_the_opencode_runner(self):
        expected = sk_claude_profile.PROFILE["implementer"]
        self.assertEqual(
            (expected["model"], expected["effort"], expected["runner"]),
            ("opencode-go/deepseek-v4.1-flash", "max", "opencode"),
        )
        self.assertEqual(sk_claude_profile.expected_for("implementer", None), expected)

    def test_state_validation_accepts_the_runner_only_for_claude_external_roles(self):
        good = {"model": MODEL, "effort": VARIANT, "runner": "opencode"}
        sk_state.validate_profile(self.profile(implementer=good))
        # Revisor também pode ir ao OpenCode no Claude Code (escolha do autor, 2026-12-06).
        sk_state.validate_profile(self.profile(reviewer={**good}))
        for bad in (
            self.profile(harness="opencode", implementer=good),
            self.profile(implementer={**good, "runner": "outro"}),
            self.profile(implementer={**good, "model": "deepseek"}),
            self.profile(orchestrator={**good}),
        ):
            with self.assertRaises(ValueError):
                sk_state.validate_profile(bad)

    def test_older_runs_and_profiles_without_runner_keep_the_native_implementer(self):
        with tempfile.TemporaryDirectory() as temp:
            run = Path(temp)
            (run / "state.json").write_text(json.dumps({}), encoding="utf-8")
            self.assertEqual(
                sk_claude_profile.expected_for("implementer", run),
                sk_claude_profile.NATIVE_IMPLEMENTER,
            )
            (run / "state.json").write_text(
                json.dumps({"profile": self.profile()}), encoding="utf-8"
            )
            native = sk_claude_profile.expected_for("implementer", run)
            self.assertEqual(
                native,
                {
                    "model": "claude-opus-5-5",
                    "effort": "xhigh",
                    "agent_type": "skipper-implementador",
                },
            )
            runner_profile = self.profile(
                implementer={"model": MODEL, "effort": VARIANT, "runner": "opencode"}
            )
            (run / "state.json").write_text(
                json.dumps({"profile": runner_profile}), encoding="utf-8"
            )
            self.assertEqual(
                sk_claude_profile.expected_for("implementer", run)["runner"], "opencode"
            )

    def test_native_transcript_check_refuses_an_external_implementer(self):
        with tempfile.TemporaryDirectory() as temp:
            run = Path(temp)
            (run / "state.json").write_text(
                json.dumps(
                    {
                        "profile": self.profile(
                            implementer={
                                "model": MODEL,
                                "effort": VARIANT,
                                "runner": "opencode",
                            }
                        )
                    }
                ),
                encoding="utf-8",
            )
            result = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS / "sk_claude_profile.py"),
                    "agent",
                    "--run",
                    str(run),
                    "--id",
                    "abcd1234",
                    "--role",
                    "implementer",
                ],
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.returncode, 2)
        self.assertIn(
            "sk_opencode_runner.py verify", json.loads(result.stdout)["error"]
        )


class ActiveConflictTests(unittest.TestCase):
    """Guarda de lançamento: rodada 1 ‖ revisão final no mesmo SHA (runbook §4.1)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run_dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def running(self, **where):
        runner.write_record(self.run_dir, "US-999", pid=os.getpid(), status="running", **where)

    def conflict(self, mode):
        return runner.active_conflict(self.run_dir, "US-999", mode, alive_fn=lambda _pid: True)

    def test_rodada_e_revisao_final_coexistem_mas_nao_duplicam(self):
        self.running(role="reviewer", review_round=1)
        self.assertIsNone(self.conflict("final"))
        self.assertIsNone(self.conflict("arbiter"))
        self.assertIsNotNone(self.conflict("round"))
        self.assertIsNotNone(self.conflict("write"))

    def test_revisao_final_ativa_bloqueia_outra_final_e_escrita(self):
        self.running(role="reviewer_risk", call="rev123")
        self.assertIsNone(self.conflict("round"))
        self.assertIsNotNone(self.conflict("final"))
        self.assertIsNotNone(self.conflict("write"))

    def test_escrita_ativa_bloqueia_todos_os_modos(self):
        self.running()
        for mode in ("write", "round", "final", "arbiter"):
            self.assertIsNotNone(self.conflict(mode), mode)

    def test_arbitro_com_rotulo_terminado_em_r1_e_classificado_pelo_papel(self):
        runner.write_record(self.run_dir, "US-999", role=runner.ARBITER, call="triagem-r1",
                            pid=os.getpid(), status="running")
        self.assertIsNotNone(self.conflict("arbiter"))
        self.assertIsNone(self.conflict("round"))
        self.assertIsNone(self.conflict("final"))
        self.assertIsNotNone(self.conflict("write"))

    def test_registro_encerrado_ou_de_outra_unidade_nao_bloqueia(self):
        runner.write_record(self.run_dir, "US-9990", pid=os.getpid(), status="running")
        runner.write_record(self.run_dir, "US-999", role="reviewer", review_round=1, status="completed")
        self.assertIsNone(self.conflict("write"))


if __name__ == "__main__":
    unittest.main()
