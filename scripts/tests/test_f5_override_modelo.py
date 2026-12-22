#!/usr/bin/env python3
"""F5: override de modelo por papel só no run, família desconhecida via runner e perfil gravado."""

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

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
import sk_opencode_runner  # noqa: E402
import sk_profiles  # noqa: E402
import sk_state  # noqa: E402


def run_script(name, *args, env=None):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPTS / name), *[str(arg) for arg in args]],
        capture_output=True,
        text=True,
        env=env or dict(os.environ, SKIPPER_NOTIFY_DISABLED="1"),
    )


def split_confirmation(stdout):
    marker = stdout.rindex("\n{\n")
    return stdout[:marker], json.loads(stdout[marker + 1:])


class RunnerOverrideTests(unittest.TestCase):
    def test_valid_override_per_runner_is_applied_marked_and_validated(self):
        cases = (
            ("opencode", "claude", "reviewer", "opencode-go/glm-5.3", "high", "opencode"),
            ("codex", "claude", "reviewer", "gpt-6.2-sol", "high", "codex"),
            ("claude", "opencode", "arbiter", "claude-opus-5-5", "xhigh", "claude"),
            ("muse", "claude", "reviewer", "muse-ember-1.1", "max", "muse"),
            ("antigravity", "claude", "reviewer", "gemini-4-hydrogen", "xhigh", "antigravity"),
            ("antigravity", "dsh", "arbiter", "claude-opus-5-5", "medium", "antigravity"),
            ("dsh", "claude", "reviewer", "opencode-go/glm-5.3", "high", "dsh"),
            ("codex", "opencode", "arbiter_risk", "gpt-6.2-sol", "high", "codex"),
            ("opencode", "claude", "arbiter_risk", "opencode-go/glm-5.3", "high", "opencode"),
        )
        for label, harness, role, model, effort, runner in cases:
            with self.subTest(runner=label):
                reason = f"pedido do autor: {label} só neste run"
                profile = sk_profiles.resolve(
                    harness,
                    {},
                    overrides=[{
                        "role": role,
                        "model": model,
                        "effort": effort,
                        "runner": runner,
                    }],
                    reason=reason,
                )
                spec = profile["roles"][role]
                self.assertEqual(spec["model"], model)
                self.assertEqual(spec["effort"], effort)
                self.assertEqual(spec["runner"], runner)
                self.assertIs(spec["override"], True)
                self.assertEqual(spec["override_reason"], reason)
                sk_state.validate_profile(profile)
                # Papéis não sobrescritos continuam iguais aos da tabela.
                base = sk_profiles.resolve(harness, {})
                for other, other_spec in base["roles"].items():
                    if other != role:
                        self.assertEqual(profile["roles"][other], other_spec)

    def test_invalid_override_per_runner_fails_closed(self):
        cases = (
            ("opencode", "claude", "reviewer", "glm-5.3", "high", "opencode"),
            ("codex", "claude", "reviewer", "gpt-6.2-sol", "turbo", "codex"),
            ("claude", "opencode", "arbiter", "claude-opus-5-5", "turbo", "claude"),
            ("muse", "claude", "reviewer", "muse-ember-1.1", "low", "muse"),
            ("antigravity", "claude", "reviewer", "gemini-4-hydrogen-xhigh", "xhigh",
             "antigravity"),
            ("antigravity", "claude", "arbiter", "claude-opus-5-5", "xhigh",
             "antigravity"),
            ("dsh", "claude", "reviewer", "opencode-go/glm-5.3", "turbo", "dsh"),
        )
        for label, harness, role, model, effort, runner in cases:
            with self.subTest(runner=label):
                with self.assertRaises(sk_profiles.ProfileError) as caught:
                    sk_profiles.resolve(
                        harness,
                        {},
                        overrides=[{
                            "role": role,
                            "model": model,
                            "effort": effort,
                            "runner": runner,
                        }],
                        reason="inválido",
                    )
                message = str(caught.exception)
                self.assertIn(role, message)
                self.assertIn("runner", message)
                self.assertIn(runner, message)

    def test_validate_profile_revalidates_override_runner_rules_directly(self):
        profile = sk_profiles.resolve("claude", {})
        profile["roles"]["reviewer"] = {
            "model": "gpt-6.2-sol",
            "effort": "turbo",
            "runner": "codex",
            "override": True,
            "override_reason": "pedido do autor",
        }
        with self.assertRaises(ValueError) as caught:
            sk_state.validate_profile(profile)
        self.assertIn("reviewer", str(caught.exception))
        self.assertIn("codex", str(caught.exception))
        # Sem motivo/autorização de override o perfil tampouco passa.
        profile["roles"]["reviewer"].update(effort="high", override_reason=" ")
        with self.assertRaises(ValueError):
            sk_state.validate_profile(profile)

    def test_cli_override_repeatable_and_override_file_and_reason(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sk_profiles.main([
                "resolve", "--harness", "claude",
                "--override",
                "role=reviewer,model=gemini-4-hydrogen,effort=xhigh,runner=antigravity",
                "--override",
                "role=reviewer_risk,model=gpt-6.2-sol,effort=high,runner=codex",
                "--override-reason", "revisores pedidos pelo autor",
            ])
        self.assertEqual(code, 0, err.getvalue())
        profile = json.loads(out.getvalue())
        for role, model, effort, runner in (
            ("reviewer", "gemini-4-hydrogen", "xhigh", "antigravity"),
            ("reviewer_risk", "gpt-6.2-sol", "high", "codex"),
        ):
            spec = profile["roles"][role]
            self.assertEqual((spec["model"], spec["effort"], spec["runner"]),
                             (model, effort, runner))
            self.assertIs(spec["override"], True)
            self.assertEqual(spec["override_reason"], "revisores pedidos pelo autor")

        with tempfile.TemporaryDirectory() as tmp:
            override_file = Path(tmp) / "overrides.json"
            override_file.write_text(json.dumps({
                "reason": "motivo do arquivo",
                "overrides": [{
                    "role": "reviewer",
                    "model": "gemini-4-hydrogen",
                    "effort": "xhigh",
                    "runner": "antigravity",
                }],
            }), encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = sk_profiles.main([
                    "resolve", "--harness", "claude",
                    "--override-file", str(override_file),
                ])
            self.assertEqual(code, 0, err.getvalue())
            spec = json.loads(out.getvalue())["roles"]["reviewer"]
            self.assertEqual(spec["override_reason"], "motivo do arquivo")
            self.assertIs(spec["override"], True)

    def test_bad_override_syntax_unknown_role_and_duplicate_fail_citing_key(self):
        for args, needle in (
            (["--override", "model=x,effort=high"], "role"),
            (["--override", "role=reviewer,model=x"], "effort"),
            (["--override", "role=reviewer,model=x,effort=high,foo=1"], "foo"),
            (["--override", "role=reviewer,model=x,effort=high,runner=outro"], "runner"),
            (["--override", "role=revisor,model=claude-sonnet-5-5,effort=high"], "revisor"),
            (["--override", "role=reviewer,model=gpt-6.2-sol,effort=high,runner=codex",
              "--override", "role=reviewer,model=gpt-6.2-sol,effort=high,runner=codex"],
             "repetido"),
        ):
            with self.subTest(args=args):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = sk_profiles.main([
                        "resolve", "--harness", "claude",
                        "--override-reason", "motivo do teste", *args,
                    ])
                self.assertEqual(code, 2)
                self.assertIn(needle, err.getvalue())

    def test_override_orchestrator_roles_rejected_with_d2_d6(self):
        cases = (
            ("orchestrator", "gpt-6.1-sol", "high"),
            ("orchestrator", "claude-sonnet-5-5", "high"),
            ("orchestrator_risk", "claude-sonnet-5-5", "low"),
        )
        for role, model, effort in cases:
            with self.subTest(role=role, model=model):
                with self.assertRaises(sk_profiles.ProfileError) as caught:
                    sk_profiles.resolve(
                        "claude",
                        overrides=[{
                            "role": role, "model": model, "effort": effort,
                        }],
                        reason="teste",
                    )
                message = str(caught.exception)
                self.assertIn("D2/D6", message)
                self.assertIn(role, message)
                self.assertIn("state.orchestrator", message)
        for role in ("orchestrator", "orchestrator_risk"):
            profile = sk_profiles.resolve("claude", {})
            profile["roles"][role] = {
                **profile["roles"][role],
                "override": True,
                "override_reason": "teste",
            }
            with self.subTest(direct=role), self.assertRaises(ValueError) as caught:
                sk_state.validate_profile(profile)
            self.assertIn("D2/D6", str(caught.exception))

    def test_override_requires_explicit_reason_cli_and_json(self):
        self.assertFalse(hasattr(sk_profiles, "DEFAULT_OVERRIDE_REASON"))
        with self.assertRaises(sk_profiles.ProfileError) as caught:
            sk_profiles.resolve(
                "claude",
                overrides=["role=reviewer,model=gemini-4-hydrogen,effort=high,"
                           "runner=antigravity"],
            )
        self.assertIn("motivo", str(caught.exception))

        cli = [
            "resolve", "--harness", "claude",
            "--override",
            "role=reviewer,model=gemini-4-hydrogen,effort=high,runner=antigravity",
        ]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = sk_profiles.main(cli)
        self.assertEqual(code, 2)
        self.assertIn("motivo", err.getvalue())

        for extra, expected_reason in (
            (["--override-reason", "pedido literal do autor"], "pedido literal do autor"),
            ([], None),
        ):
            if expected_reason is None:
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = sk_profiles.main([
                        "resolve", "--harness", "claude",
                        "--override",
                        "role=reviewer,model=gemini-4-hydrogen,effort=high,"
                        "runner=antigravity,reason=motivo inline",
                    ])
                self.assertEqual(code, 0, err.getvalue())
                spec = json.loads(out.getvalue())["roles"]["reviewer"]
                self.assertEqual(spec["override_reason"], "motivo inline")
                continue
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = sk_profiles.main([*cli, *extra])
            self.assertEqual(code, 0, err.getvalue())
            spec = json.loads(out.getvalue())["roles"]["reviewer"]
            self.assertEqual(spec["override_reason"], expected_reason)

        with tempfile.TemporaryDirectory() as tmp:
            override_file = Path(tmp) / "override.json"
            base_entry = {
                "role": "reviewer",
                "model": "gemini-4-hydrogen",
                "effort": "high",
                "runner": "antigravity",
            }
            for payload in (
                [base_entry],
                [{"reason": "", **base_entry}],
                {"overrides": [base_entry]},
            ):
                override_file.write_text(json.dumps(payload), encoding="utf-8")
                with self.subTest(payload=payload):
                    err = io.StringIO()
                    with contextlib.redirect_stderr(err):
                        code = sk_profiles.main([
                            "resolve", "--harness", "claude",
                            "--override-file", str(override_file),
                        ])
                    self.assertEqual(code, 2)
                    self.assertIn("motivo", err.getvalue())
            for payload, expected in (
                ({**base_entry, "reason": "motivo no papel"}, "motivo no papel"),
                ({"reason": "motivo global", "overrides": [base_entry]}, "motivo global"),
            ):
                override_file.write_text(json.dumps(payload), encoding="utf-8")
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = sk_profiles.main([
                        "resolve", "--harness", "claude",
                        "--override-file", str(override_file),
                    ])
                self.assertEqual(code, 0, err.getvalue())
                spec = json.loads(out.getvalue())["roles"]["reviewer"]
                self.assertEqual(spec["override_reason"], expected)

    def test_opencode_override_effort_must_be_standard_variant(self):
        for effort in sk_opencode_runner.EFFORTS:
            with self.subTest(effort=effort):
                sk_opencode_runner.check_model("acme/foo-1.0", effort)
        for bad in ("", "bad", "maximo"):
            with self.subTest(effort=bad), self.assertRaises(sk_opencode_runner.Usage):
                sk_opencode_runner.check_model("acme/foo-1.0", bad)
        with self.assertRaises(sk_profiles.ProfileError) as caught:
            sk_profiles.resolve(
                "claude",
                overrides=["role=reviewer,model=acme/foo-1.0,effort=bad,runner=opencode"],
                reason="t",
            )
        message = str(caught.exception)
        self.assertIn("opencode", message)
        self.assertIn("bad", message)
        valid = sk_profiles.resolve(
            "claude",
            overrides=["role=reviewer,model=acme/foo-1.0,effort=max,runner=opencode"],
            reason="t",
        )
        self.assertEqual(valid["roles"]["reviewer"]["effort"], "max")
        self.assertEqual(valid["roles"]["reviewer"]["family"], "unknown:foo")


class UnknownFamilyTests(unittest.TestCase):
    def test_model_family_unknown_prefix(self):
        self.assertEqual(sk_profiles.model_family("acme/foo-1"), "unknown:foo")
        self.assertEqual(sk_profiles.model_family("foo-2.0"), "unknown:foo")
        self.assertEqual(sk_profiles.model_family("Bar_3"), "unknown:bar")

    def test_unknown_family_override_with_validating_runner_is_accepted(self):
        for model, expected_family, runner, role, harness in (
            ("acme/foo-1", "unknown:foo", "opencode", "reviewer", "claude"),
            ("acme-foo-1", "unknown:acme", "codex", "reviewer", "claude"),
        ):
            with self.subTest(model=model):
                profile = sk_profiles.resolve(
                    harness,
                    {},
                    overrides=[{
                        "role": role,
                        "model": model,
                        "effort": "high",
                        "runner": runner,
                    }],
                    reason="modelo fora da tabela pedido pelo autor",
                )
                spec = profile["roles"][role]
                self.assertIs(spec["override"], True)
                self.assertEqual(spec["override_reason"], "modelo fora da tabela pedido pelo autor")
                self.assertEqual(spec["family"], expected_family)
                self.assertEqual(spec["runner"], runner)
                sk_state.validate_profile(profile)

    def test_unknown_family_without_runner_or_with_rejecting_runner_fails(self):
        cases = (
            ([{"role": "reviewer", "model": "foo-1", "effort": "high"}],
             "agents.claude.normal.reviewer"),
            ([{"role": "reviewer", "model": "foo-1", "effort": "high",
               "runner": "antigravity"}], "agents.claude.normal.reviewer"),
            ([{"role": "reviewer", "model": "foo-1", "effort": "high",
               "runner": "dsh"}], "agents.claude.normal.reviewer"),
        )
        for overrides, key in cases:
            with self.subTest(overrides=overrides):
                with self.assertRaises(sk_profiles.ProfileError) as caught:
                    sk_profiles.resolve("claude", {}, overrides=overrides, reason="teste")
                self.assertIn(key, str(caught.exception))

    def test_opencode_harness_native_unknown_family_override_is_accepted(self):
        profile = sk_profiles.resolve(
            "opencode",
            overrides=["role=reviewer,model=acme/foo-1.0,effort=max"],
            reason="revisor nativo OpenCode pedido pelo autor",
        )
        spec = profile["roles"]["reviewer"]
        self.assertEqual(spec["model"], "acme/foo-1.0")
        self.assertEqual(spec["effort"], "max")
        self.assertNotIn("runner", spec)
        self.assertIs(spec["override"], True)
        self.assertEqual(spec["override_reason"], "revisor nativo OpenCode pedido pelo autor")
        self.assertEqual(spec["family"], "unknown:foo")
        sk_state.validate_profile(profile)

        # O esforço do override nativo também passa pelo check_model do OpenCode.
        with self.assertRaises(sk_profiles.ProfileError) as caught:
            sk_profiles.resolve(
                "opencode",
                overrides=["role=reviewer,model=acme/foo-1.0,effort=bad"],
                reason="t",
            )
        self.assertIn("opencode", str(caught.exception))
        # Modelo nativo sem provider/model é recusado pelo check_model do OpenCode.
        with self.assertRaises(sk_profiles.ProfileError):
            sk_profiles.resolve(
                "opencode",
                overrides=["role=reviewer,model=foo-1.0,effort=max"],
                reason="t",
            )

    def test_opencode_runner_still_refused_inside_opencode_harness(self):
        with self.assertRaises(sk_profiles.ProfileError) as caught:
            sk_profiles.resolve(
                "opencode",
                overrides=[
                    "role=reviewer,model=acme/foo-1.0,effort=max,runner=opencode",
                ],
                reason="t",
            )
        message = str(caught.exception)
        self.assertIn("runner: opencode", message)
        self.assertIn("agents.opencode", message)

    def test_family_rule_with_unknown_families(self):
        # Família desconhecida nunca é considerada igual a uma conhecida.
        allowed = sk_profiles.resolve(
            "claude",
            {},
            overrides=[
                {"role": "implementer", "model": "claude-opus-5-5", "effort": "high",
                 "runner": "", "reason": "implementador Claude nativo"},
                {"role": "reviewer", "model": "claude", "effort": "high",
                 "runner": "codex", "reason": "revisor com prefixo claude sem token Claude"},
                {"role": "arbiter", "model": "gpt-6.2-sol", "effort": "high",
                 "runner": "codex", "reason": "árbitro Codex"},
            ],
            reason="teste",
        )
        self.assertEqual(allowed["roles"]["reviewer"]["family"], "unknown:claude")
        self.assertEqual(sk_profiles.model_family("claude-opus-5-5"), "claude")
        sk_state.validate_profile(allowed)

        # Dois papéis com o mesmo unknown:<prefixo> são da mesma família.
        with self.assertRaises(sk_profiles.ProfileError) as caught:
            sk_profiles.resolve(
                "claude",
                {},
                overrides=[
                    {"role": "implementer", "model": "acme/foo-1", "effort": "high",
                     "runner": "opencode", "reason": "a"},
                    {"role": "reviewer", "model": "acme/foo-2", "effort": "high",
                     "runner": "opencode", "reason": "b"},
                ],
                reason="teste",
            )
        message = str(caught.exception)
        self.assertIn("unknown:foo", message)
        self.assertIn("agents.claude.normal.reviewer", message)
        self.assertIn("agents.claude.normal.implementer", message)

        # Prefixos desconhecidos diferentes são famílias diferentes.
        distinct = sk_profiles.resolve(
            "claude",
            {},
            overrides=[
                {"role": "implementer", "model": "acme/foo-1", "effort": "high",
                 "runner": "opencode", "reason": "a"},
                {"role": "reviewer", "model": "acme/bar-1", "effort": "high",
                 "runner": "opencode", "reason": "b"},
            ],
            reason="teste",
        )
        self.assertEqual(distinct["roles"]["implementer"]["family"], "unknown:foo")
        self.assertEqual(distinct["roles"]["reviewer"]["family"], "unknown:bar")
        sk_state.validate_profile(distinct)

    def test_override_never_mutates_table_or_adapter(self):
        table_before = (REPO / "profiles" / "agents.toml").read_bytes()
        loaded_before = sk_profiles.load_table()
        config = {"agents": {"claude": {"normal": {"reviewer": {
            "model": "gpt-6.2-sol", "effort": "high", "runner": "codex",
        }}}}}
        sk_profiles.resolve("claude", config)
        profile = sk_profiles.resolve(
            "claude",
            config,
            overrides=[{
                "role": "reviewer",
                "model": "gemini-4-hydrogen",
                "effort": "xhigh",
                "runner": "antigravity",
            }],
            reason="pedido do autor",
        )
        self.assertIs(profile["roles"]["reviewer"]["override"], True)
        self.assertEqual(profile["roles"]["reviewer"]["override_reason"], "pedido do autor")
        self.assertEqual((REPO / "profiles" / "agents.toml").read_bytes(), table_before)
        loaded_after = sk_profiles.load_table()
        self.assertEqual(loaded_before["digest"], loaded_after["digest"])
        self.assertEqual(loaded_before["agents"], loaded_after["agents"])
        # O adaptador em memória e o perfil base continuam sem a marca de override.
        self.assertNotIn("override", config["agents"]["claude"]["normal"]["reviewer"])
        base = sk_profiles.resolve("claude", {})
        self.assertNotIn("override", base["roles"]["reviewer"])


class InitProfileTests(unittest.TestCase):
    def init_run(self, tmp, *extra, run_id="run-f5"):
        root = Path(tmp) / "runs"
        canonical = Path(tmp) / "demo"
        canonical.mkdir(exist_ok=True)
        proc = run_script(
            "sk_state.py", "init",
            "--root", root,
            "--run-id", run_id,
            "--scope", "teste f5",
            "--kind", "single",
            "--canonical", canonical,
            "--author-confirmation", "Confirmo (teste)", "--orchestrator-session", "ses-f5",
            "--harness", "claude",
            "--model", "claude-opus-5-5",
            "--effort", "medium",
            *extra,
        )
        return proc, root, canonical

    def test_init_with_override_always_records_effective_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, root, _ = self.init_run(
                tmp,
                "--override",
                "role=reviewer,model=gemini-4-hydrogen,effort=xhigh,runner=antigravity",
                "--override-reason", "revisor Gemini pedido pelo autor só neste run",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run_dir = Path(proc.stdout.strip())
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertIsNotNone(state["profile"])
            self.assertEqual(state["profile"]["harness"], "claude")
            spec = state["profile"]["roles"]["reviewer"]
            self.assertEqual(
                (spec["model"], spec["effort"], spec["runner"]),
                ("gemini-4-hydrogen", "xhigh", "antigravity"),
            )
            self.assertIs(spec["override"], True)
            self.assertEqual(
                spec["override_reason"],
                "revisor Gemini pedido pelo autor só neste run",
            )
            self.assertEqual(state["profile"]["roles"]["implementer"]["model"],
                             "opencode-go/deepseek-v4.1-flash")
            self.assertFalse((root / "run-invalido" / "state.json").exists())

    def test_init_with_profile_file_persists_unknown_family_override(self):
        profile = sk_profiles.resolve(
            "claude",
            {},
            overrides=[{
                "role": "reviewer",
                "model": "acme/foo-1",
                "effort": "high",
                "runner": "opencode",
            }],
            reason="revisor acme só neste run",
        )
        self.assertEqual(profile["roles"]["reviewer"]["family"], "unknown:foo")
        with tempfile.TemporaryDirectory() as tmp:
            profile_file = Path(tmp) / "profile.json"
            profile_file.write_text(json.dumps(profile), encoding="utf-8")
            proc, _, _ = self.init_run(
                tmp, "--profile-file", str(profile_file), run_id="run-profile"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run_dir = Path(proc.stdout.strip())
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["profile"], profile)
            self.assertEqual(state["profile"]["roles"]["reviewer"]["family"], "unknown:foo")
            self.assertEqual(
                state["profile"]["roles"]["reviewer"]["override_reason"],
                "revisor acme só neste run",
            )

    def test_init_with_invalid_override_fails_before_creating_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, root, _ = self.init_run(
                tmp,
                "--override",
                "role=reviewer,model=gemini-4-hydrogen,effort=max,runner=antigravity",
                "--override-reason", "inválido",
                run_id="run-invalido",
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("antigravity", proc.stderr)
            self.assertFalse((root / "run-invalido" / "state.json").exists())

    def test_init_with_adapter_override_without_profile_file_records_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            canonical = Path(tmp) / "demo"
            canonical.mkdir()
            (canonical / ".skipper.toml").write_text(
                '[project]\nid = "demo"\n'
                '[agents.claude.normal.reviewer]\n'
                'model = "gpt-6.2-sol"\neffort = "high"\nrunner = "codex"\n',
                encoding="utf-8",
            )
            proc = run_script(
                "sk_state.py", "init",
                "--root", Path(tmp) / "runs",
                "--run-id", "run-adapter",
                "--scope", "teste",
                "--kind", "single",
                "--canonical", canonical,
                "--author-confirmation", "Confirmo (teste)", "--orchestrator-session", "ses",
                "--harness", "claude",
                "--model", "claude-opus-5-5",
                "--effort", "medium",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run_dir = Path(proc.stdout.strip())
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertIsNotNone(state["profile"])
            self.assertEqual(state["profile"]["roles"]["reviewer"]["model"], "gpt-6.2-sol")
            self.assertEqual(state["profile"]["roles"]["reviewer"]["runner"], "codex")

    def test_init_override_reason_without_override_is_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc, root, canonical = self.init_run(
                tmp,
                "--override-reason", "motivo sem override",
                run_id="run-so-motivo",
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("--override-reason", proc.stderr)
            self.assertFalse((root / "run-so-motivo" / "state.json").exists())

            profile = sk_profiles.resolve("claude", {})
            profile_file = Path(tmp) / "profile.json"
            profile_file.write_text(json.dumps(profile), encoding="utf-8")
            proc, root, _ = self.init_run(
                tmp,
                "--profile-file", str(profile_file),
                "--override-reason", "motivo sem override",
                run_id="run-profile-so-motivo",
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("--override-reason", proc.stderr)
            self.assertFalse((root / "run-profile-so-motivo" / "state.json").exists())

    def test_legacy_run_without_profile_remains_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run-legado"
            run_dir.mkdir()
            sk_state.save_state(
                run_dir,
                {
                    "schema": 1,
                    "run_id": "run-legado",
                    "status": "running",
                    "scope": {"input": "fase antiga", "kind": "phase"},
                    "queue": [{
                        "id": "US-1",
                        "title": "Antiga",
                        "status": "pending",
                    }],
                    "profile": None,
                    "orchestrator": {
                        "harness": "claude",
                        "session_id": "ses-old",
                        "model": "claude-sonnet-5-5",
                        "effort": "high",
                    },
                },
            )
            status = run_script("sk_state.py", "status", "--run", run_dir)
            self.assertEqual(status.returncode, 0, status.stderr)
            confirmation = run_script(
                "sk_state.py",
                "confirm-resume",
                "--run",
                run_dir,
                "--skipper-root",
                Path(tmp) / "skipper-inexistente",
            )
            self.assertEqual(confirmation.returncode, 0, confirmation.stderr)
            text, payload = split_confirmation(confirmation.stdout)
            self.assertIn("run sem perfil confirmado", text)
            self.assertIsNone(payload["profile"])
            self.assertEqual(payload["overrides"], [])


class ConfirmationOverrideTests(unittest.TestCase):
    def make_run(self, tmp):
        run_dir = Path(tmp) / "run-confirm-f5"
        run_dir.mkdir()
        profile = {
            "harness": "claude",
            "source": "profiles/agents.toml",
            "table_version": 1,
            "roles": {
                "orchestrator": {"model": "claude-opus-5-5", "effort": "medium"},
                "implementer": {
                    "model": "opencode-go/deepseek-v4.1-flash",
                    "effort": "max",
                    "runner": "opencode",
                },
                "reviewer": {
                    "model": "gemini-4-hydrogen",
                    "effort": "xhigh",
                    "runner": "antigravity",
                    "override": True,
                    "override_reason": "revisor Gemini pedido pelo autor",
                },
                "arbiter": {"model": "claude-opus-5-5", "effort": "high"},
            },
        }
        sk_state.save_state(
            run_dir,
            {
                "schema": 1,
                "run_id": "run-confirm-f5",
                "status": "running",
                "scope": {"input": "fase 5", "kind": "phase", "us_ids": ["US-1"]},
                "queue": [{
                    "id": "US-1",
                    "title": "Unidade",
                    "status": "pending",
                }],
                "profile": profile,
                "orchestrator": {
                    "harness": "claude",
                    "session_id": "ses-f5",
                    "model": "claude-opus-5-5",
                    "effort": "medium",
                },
                "decisions": [],
                "constraints": [],
            },
        )
        return run_dir

    def test_confirm_resume_text_and_payload_show_override_with_reason(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = self.make_run(tmp)
            proc = run_script(
                "sk_state.py",
                "confirm-resume",
                "--run",
                run_dir,
                "--skipper-root",
                Path(tmp) / "skipper-inexistente",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            text, payload = split_confirmation(proc.stdout)
            self.assertIn(
                "reviewer: gemini-4-hydrogen (xhigh) · runner antigravity (só neste run) "
                "— motivo: revisor Gemini pedido pelo autor",
                text,
            )
            self.assertNotIn("arbiter: claude-opus-5-5 (high) (só neste run)", text)
            reviewer = payload["roles"]["reviewer"]
            self.assertIs(reviewer["override"], True)
            self.assertEqual(reviewer["override_reason"], "revisor Gemini pedido pelo autor")
            self.assertNotIn("override", payload["roles"]["arbiter"])
            self.assertEqual(payload["overrides"], [{
                "role": "reviewer",
                "model": "gemini-4-hydrogen",
                "effort": "xhigh",
                "runner": "antigravity",
                "override_reason": "revisor Gemini pedido pelo autor",
            }])

    def test_preflight_show_and_resolve_mark_override_for_confirmation(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sk_profiles.main([
                "show", "--harness", "claude",
                "--override",
                "role=reviewer,model=gemini-4-hydrogen,effort=xhigh,runner=antigravity",
                "--override-reason", "revisor Gemini pedido pelo autor",
            ])
        self.assertEqual(code, 0, err.getvalue())
        shown = json.loads(out.getvalue())
        role = shown["agents"]["claude"]["normal"]["reviewer"]
        self.assertIs(role["override"], True)
        self.assertEqual(role["override_reason"], "revisor Gemini pedido pelo autor")
        self.assertEqual(shown["overrides"][0], {
            "role": "reviewer",
            "marker": "(só neste run)",
            "reason": "revisor Gemini pedido pelo autor",
            "model": "gemini-4-hydrogen",
            "effort": "xhigh",
            "runner": "antigravity",
            "family": None,
        })


if __name__ == "__main__":
    unittest.main()
