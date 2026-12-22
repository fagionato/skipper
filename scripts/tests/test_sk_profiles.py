#!/usr/bin/env python3
"""Tabela global de perfis, overrides por repo, D1 e D2 (`sk_profiles.py`)."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_claude_profile
import sk_codex_profile
import sk_config
import sk_profiles
import sk_state

REPO = Path(__file__).resolve().parents[2]
DESIGN = REPO / "docs" / "DESIGN.md"
HARNESS_LABELS = {
    "Claude Code": "claude",
    "Codex": "codex",
    "OpenCode": "opencode",
    "DSH": "dsh",
    "Muse": "muse",
    "Antigravity": "antigravity",
}
MODEL_LABELS = {
    "Opus 5.5": "claude-opus-5-5",
    "Sonnet 5.5": "claude-sonnet-5-5",
    "DeepSeek V4.1 Flash": "opencode-go/deepseek-v4.1-flash",
    "GPT-6.1 Sol": "gpt-6.1-sol",
    "GPT-6.2 Sol": "gpt-6.2-sol",
    "GPT-6 Luna": "gpt-6-luna",
    "GLM-5.3": "opencode-go/glm-5.3",
    "Muse Ember 1.1": "muse-ember-1.1",
    "Gemini Helium": "gemini-helium",
}


def parse_design_table():
    text = DESIGN.read_text(encoding="utf-8")
    start = text.index("### 6.2")
    end = text.find("\n### ", start + 1)
    section = text[start:] if end == -1 else text[start:end]
    expected = {harness: {"normal": {}, "complexo": {}} for harness in sk_profiles.HARNESSES}
    current = None
    for line in section.splitlines():
        if not line.strip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 4:
            continue
        harness_cell, role_cell, normal_cell, complex_cell = cells[:4]
        role = None
        if role_cell.startswith("Orquestrador"):
            role = "orchestrator"
        elif role_cell == "Implementador":
            role = "implementer"
        elif role_cell == "Revisor":
            role = "reviewer"
        elif role_cell == "Árbitro":
            role = "arbiter"
        elif role_cell == "Fallback do implementador":
            role = "implementer_fallback"
        if role is None:
            continue
        if harness_cell:
            match = re.search(r"\*\*(.+?)\*\*", harness_cell)
            name = match.group(1) if match else harness_cell
            name = name.replace("(novo)", "").strip()
            current = HARNESS_LABELS[name]
        assert current is not None
        for level, cell in (("normal", normal_cell), ("complexo", complex_cell)):
            spec = parse_design_cell(cell)
            if spec is not None:
                expected[current][level][role] = spec
    return expected


def parse_design_cell(cell):
    if not cell or cell.startswith("—") or cell.startswith("-"):
        return None
    effort_match = re.search(r"`([^`]+)`", cell)
    assert effort_match, cell
    label = cell[: effort_match.start()].strip()
    effort = effort_match.group(1).strip()
    tail = cell[effort_match.end():].strip()
    note = ""
    if tail:
        assert tail.startswith("(") and tail.endswith(")"), cell
        note = tail[1:-1].strip()
    if label == "GLM-5.3 Flash":
        model = "opencode/glm-5.3-flash" if "provider" in note else "opencode-go/glm-5.3-flash"
    else:
        model = MODEL_LABELS[label]
    spec = {"model": model, "effort": effort}
    if note == "OpenCode":
        spec["runner"] = "opencode"
    elif note == "Codex":
        spec["runner"] = "codex"
    elif note == "runner Claude":
        spec["runner"] = "claude"
    elif note == "DSH":
        spec["runner"] = "dsh"
    elif note == "Antigravity":
        spec["runner"] = "antigravity"
    elif note in ("", "pré-autorizado", "provider `opencode`"):
        pass
    else:
        raise AssertionError(f"nota desconhecida na célula: {cell!r}")
    return spec


class GoldenTableTests(unittest.TestCase):
    def test_design_table_and_toml_match_cell_by_cell(self):
        expected = parse_design_table()
        table = sk_profiles.load_table()
        for harness in sk_profiles.HARNESSES:
            with self.subTest(harness=harness):
                self.assertEqual(table["agents"][harness], expected[harness])

    def test_resolve_without_override_matches_design_profile(self):
        expected = parse_design_table()
        for harness in sk_profiles.HARNESSES:
            with self.subTest(harness=harness):
                profile = sk_profiles.resolve(harness, {})
                expected_roles = {}
                for level, roles in expected[harness].items():
                    for role, spec in roles.items():
                        key = role if level == "normal" else f"{role}_risk"
                        expected_roles[key] = spec
                self.assertEqual(profile["roles"], expected_roles)
                self.assertEqual(profile["harness"], harness)
                self.assertEqual(profile["table_version"], sk_profiles.load_table()["table_version"])
                self.assertRegex(profile["table_digest"], r"^[0-9a-f]{64}$")
                sk_state.validate_profile(profile)

    def test_fallback_only_exists_in_the_normal_level(self):
        table = sk_profiles.load_table()
        for harness in sk_profiles.HARNESSES:
            with self.subTest(harness=harness):
                for level, roles in table["agents"][harness].items():
                    if level == "complexo":
                        self.assertNotIn("implementer_fallback", roles)
                profile = sk_profiles.resolve(harness, {})
                self.assertFalse(
                    any(role.startswith("implementer_fallback_risk") for role in profile["roles"])
                )


class OverrideTests(unittest.TestCase):
    def test_claude_reviewer_muse_max_override_from_adapter_toml(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            config_path = repo / ".skipper.toml"
            config_path.write_text(
                '[project]\nid = "demo"\n'
                '[agents.claude.normal.reviewer]\n'
                'model = "muse-ember-1.1"\neffort = "max"\nrunner = "muse"\n',
                encoding="utf-8",
            )
            config = sk_config.load_config(repo)
            self.assertEqual(
                config["agents"]["claude"]["normal"]["reviewer"],
                {"model": "muse-ember-1.1", "effort": "max", "runner": "muse"},
            )
            profile = sk_profiles.resolve("claude", config)
            self.assertEqual(
                profile["roles"]["reviewer"],
                {"model": "muse-ember-1.1", "effort": "max", "runner": "muse"},
            )
            sk_state.validate_profile(profile)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = sk_profiles.main([
                    "resolve", "--harness", "claude", "--config", str(config_path),
                ])
            self.assertEqual(code, 0, err.getvalue())
            resolved = json.loads(out.getvalue())
            self.assertEqual(
                resolved["roles"]["reviewer"],
                {"model": "muse-ember-1.1", "effort": "max", "runner": "muse"},
            )

    def test_valid_override_applies_model_effort_and_runner(self):
        config = {"agents": {"claude": {"normal": {"reviewer": {
            "model": "gpt-6.2-sol", "effort": "high", "runner": "codex",
        }}}}}
        profile = sk_profiles.resolve("claude", config)
        self.assertEqual(profile["roles"]["reviewer"], {
            "model": "gpt-6.2-sol", "effort": "high", "runner": "codex",
        })
        self.assertEqual(profile["roles"]["implementer"]["model"],
                         "opencode-go/deepseek-v4.1-flash")
        sk_state.validate_profile(profile)

    def test_partial_override_preserves_other_fields_and_empty_runner_is_native(self):
        config = {"agents": {"claude": {"normal": {"reviewer": {"effort": "max"}}}}}
        profile = sk_profiles.resolve("claude", config)
        self.assertEqual(profile["roles"]["reviewer"],
                         {"model": "claude-sonnet-5-5", "effort": "max"})
        config = {"agents": {"codex": {"normal": {"implementer": {
            "model": "claude-opus-5-5", "effort": "high", "runner": "",
        }}}}}
        profile = sk_profiles.resolve("codex", config)
        self.assertEqual(profile["roles"]["implementer"],
                         {"model": "claude-opus-5-5", "effort": "high"})
        sk_state.validate_profile(profile)

    def test_unavailable_model_is_never_silently_replaced(self):
        config = {"agents": {"claude": {"normal": {"reviewer": {
            "model": "gpt-6.3-sol", "effort": "xhigh", "runner": "codex",
        }}}}}
        profile = sk_profiles.resolve("claude", config)
        self.assertEqual(profile["roles"]["reviewer"], {
            "model": "gpt-6.3-sol", "effort": "xhigh", "runner": "codex",
        })

    def test_unknown_keys_and_invalid_overrides_fail_closed_citing_key(self):
        cases = (
            ({"agents": {"nope": {"normal": {"implementer": {"model": "x", "effort": "high"}}}}},
             "agents.nope"),
            ({"agents": {"claude": {"alto": {"implementer": {"model": "x", "effort": "high"}}}}},
             "agents.claude.alto"),
            ({"agents": {"claude": {"normal": {"revisor": {"model": "x", "effort": "high"}}}}},
             "agents.claude.normal.revisor"),
            ({"agents": {"claude": {"normal": {"reviewer": {"temperature": "1"}}}}},
             "agents.claude.normal.reviewer.temperature"),
            ({"agents": {"claude": {"normal": {"reviewer": {"runner": "outro"}}}}},
             "agents.claude.normal.reviewer.runner"),
            ({"agents": {"claude": {"normal": {"reviewer": {"model": ""}}}}},
             "agents.claude.normal.reviewer.model"),
            ({"agents": {"claude": {"complexo": {
                "implementer_fallback": {"model": "claude-sonnet-5-5", "effort": "high"},
            }}}}, "agents.claude.complexo.implementer_fallback"),
        )
        for config, key in cases:
            with self.subTest(key=key):
                with self.assertRaises(sk_profiles.ProfileError) as caught:
                    sk_profiles.resolve("claude", config)
                self.assertIn(key, str(caught.exception))

    def test_family_conflict_from_override_fails_citing_both_keys(self):
        cases = (
            ({"agents": {"claude": {"normal": {"reviewer": {
                "model": "opencode-go/deepseek-v4.1-flash", "effort": "max", "runner": "opencode",
            }}}}}, "agents.claude.normal.reviewer", "agents.claude.normal.implementer"),
            ({"agents": {"codex": {"complexo": {"arbiter": {
                "model": "opencode-go/glm-5.3", "effort": "high",
            }}}}}, "agents.codex.complexo.arbiter", "agents.codex.complexo.implementer"),
            ({"agents": {"claude": {"normal": {"implementer": {
                "model": "claude-sonnet-5-5", "effort": "high", "runner": "",
            }}}}}, "agents.claude.normal.reviewer", "agents.claude.normal.implementer"),
        )
        for config, first, second in cases:
            with self.subTest(first=first):
                with self.assertRaises(sk_profiles.ProfileError) as caught:
                    sk_profiles.resolve("codex" if "codex" in first else "claude", config)
                message = str(caught.exception)
                self.assertIn(first, message)
                self.assertIn(second, message)

    def test_claude_complex_base_table_resolves_with_native_arbiter(self):
        profile = sk_profiles.resolve("claude", {})
        self.assertEqual(profile["roles"]["implementer_risk"]["model"], "claude-opus-5-5")
        self.assertEqual(profile["roles"]["arbiter_risk"]["model"], "claude-opus-5-5")
        sk_state.validate_profile(profile)

    def test_load_table_rejects_same_family_pair_outside_pinned_exception(self):
        text = sk_profiles.TABLE_PATH.read_text(encoding="utf-8")
        old = (
            '[agents.codex.normal.arbiter]\n'
            'model = "gpt-6.2-sol"\n'
            'effort = "medium"'
        )
        new = (
            '[agents.codex.normal.arbiter]\n'
            'model = "opencode-go/deepseek-v4.1-flash"\n'
            'effort = "medium"'
        )
        self.assertIn(old, text)
        with tempfile.TemporaryDirectory() as tmp:
            invented = Path(tmp) / "agents.toml"
            invented.write_text(text.replace(old, new, 1), encoding="utf-8")
            with self.assertRaises(sk_profiles.ProfileError) as caught:
                sk_profiles.load_table(invented)
            message = str(caught.exception)
            self.assertIn("agents.codex.normal.arbiter", message)
            self.assertIn("agents.codex.normal.implementer", message)
            # Trocar o modelo do árbitro do Claude complexo também sai da tupla pinada.
            old_claude = (
                '[agents.claude.complexo.arbiter]\n'
                'model = "claude-opus-5-5"\n'
                'effort = "high"'
            )
            new_claude = (
                '[agents.claude.complexo.arbiter]\n'
                'model = "claude-sonnet-5-5"\n'
                'effort = "high"'
            )
            self.assertIn(old_claude, text)
            invented.write_text(text.replace(old_claude, new_claude, 1), encoding="utf-8")
            with self.assertRaises(sk_profiles.ProfileError) as caught:
                sk_profiles.load_table(invented)
            self.assertIn("agents.claude.complexo.arbiter", str(caught.exception))

    def test_implementer_unknown_family_cites_the_implementer_key(self):
        config = {"agents": {"claude": {"normal": {"implementer": {
            "model": "foo-1.0", "effort": "high", "runner": "",
        }}}}}
        with self.assertRaises(sk_profiles.ProfileError) as caught:
            sk_profiles.resolve("claude", config)
        self.assertIn("agents.claude.normal.implementer", str(caught.exception))

    def test_cli_resolve_fails_with_exit_2_citing_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "bad.toml"
            config.write_text(
                '[project]\nid = "demo"\n'
                '[agents.claude.normal.reviewer]\nmodel = "x"\n'
                'temperature = "1"\n',
                encoding="utf-8",
            )
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                code = sk_profiles.main([
                    "resolve", "--harness", "claude", "--config", str(config),
                ])
            self.assertEqual(code, 2)
            self.assertIn("agents.claude.normal.reviewer.temperature", stderr.getvalue())


class ConfigAgentsTests(unittest.TestCase):
    def test_valid_agents_section_is_normalized_and_applied(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / ".skipper.toml").write_text(
                '[project]\nid = "demo"\n'
                '[agents.claude.normal.reviewer]\n'
                'model = "gpt-6.2-sol"\neffort = "high"\nrunner = "codex"\n',
                encoding="utf-8",
            )
            config = sk_config.load_config(repo)
            self.assertEqual(config["agents"], {"claude": {"normal": {"reviewer": {
                "model": "gpt-6.2-sol", "effort": "high", "runner": "codex",
            }}}})
            profile = sk_profiles.resolve("claude", config)
            self.assertEqual(profile["roles"]["reviewer"]["model"], "gpt-6.2-sol")

    def test_unknown_or_invalid_agents_key_fails_config_citing_key(self):
        cases = (
            ('[agents.nope.normal.implementer]\nmodel = "x"\neffort = "high"\n', "agents.nope"),
            ('[agents.claude.normal.revisor]\nmodel = "x"\neffort = "high"\n',
             "agents.claude.normal.revisor"),
            ('[agents.claude.normal.reviewer]\nmodel = "x"\neffort = "high"\nfoo = "1"\n',
             "agents.claude.normal.reviewer.foo"),
            ('[agents.claude.complexo.implementer_fallback]\nmodel = "x"\neffort = "high"\n',
             "agents.claude.complexo.implementer_fallback"),
            ('[agents.claude.normal.arbiter]\nmodel = "opencode-go/deepseek-v4.1-flash"\n'
             'effort = "high"\n', "agents.claude.normal.arbiter"),
        )
        for index, (agents_toml, key) in enumerate(cases):
            with self.subTest(key=key):
                with tempfile.TemporaryDirectory() as tmp:
                    repo = Path(tmp) / f"repo-{index}"
                    repo.mkdir()
                    (repo / ".skipper.toml").write_text(
                        '[project]\nid = "demo"\n' + agents_toml, encoding="utf-8",
                    )
                    with self.assertRaises(sk_config.ConfigError) as caught:
                        sk_config.load_config(repo)
                    self.assertIn(key, str(caught.exception))

    def test_minimal_config_has_empty_agents_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / ".skipper.toml").write_text('[project]\nid = "demo"\n', encoding="utf-8")
            self.assertEqual(sk_config.load_config(repo)["agents"], {})

    def test_validate_profile_checks_family_for_new_profiles_only(self):
        new_profile = {
            "harness": "claude",
            "table_version": 1,
            "roles": {
                "orchestrator": {"model": "claude-opus-5-5", "effort": "medium"},
                "implementer": {
                    "model": "opencode-go/deepseek-v4.1-flash", "effort": "max",
                    "runner": "opencode",
                },
                "reviewer": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"},
                "arbiter": {"model": "claude-opus-5-5", "effort": "high"},
            },
        }
        with self.assertRaises(ValueError) as caught:
            sk_state.validate_profile(new_profile)
        self.assertIn("agents.claude.normal.reviewer", str(caught.exception))
        # Perfil antigo, sem table_version, não é revalidado (compatibilidade).
        old_profile = {key: value for key, value in new_profile.items() if key != "table_version"}
        sk_state.validate_profile(old_profile)


class D1Tests(unittest.TestCase):
    def run_with(self, profile, queue):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        run = Path(tmp.name) / "run"
        run.mkdir()
        (run / "state.json").write_text(json.dumps({
            "profile": profile,
            "orchestrator": {"harness": profile["harness"]},
            "queue": queue,
        }), encoding="utf-8")
        return run

    def test_complex_unit_raises_implementer_reviewer_and_arbiter_on_any_platform(self):
        profile = sk_profiles.resolve("codex", {})
        run = self.run_with(profile, [
            {"id": "US-1", "platform": "ios", "risk": "alto"},
            {"id": "US-2", "platform": "ios", "risk": "normal"},
            {"id": "US-3", "platform": "android", "risk": "alto"},
            {"id": "US-4", "platform": "ios", "opus": True, "risk": "normal"},
        ])
        complex_result = sk_codex_profile.selected_roles(run, "US-1")
        self.assertEqual(
            (complex_result["implementation_role"], complex_result["review_role"],
             complex_result["arbiter_role"]),
            ("implementer_risk", "reviewer_risk", "arbiter_risk"),
        )
        normal_result = sk_codex_profile.selected_roles(run, "US-2")
        self.assertEqual(
            (normal_result["implementation_role"], normal_result["review_role"],
             normal_result["arbiter_role"]),
            ("implementer", "reviewer", "arbiter"),
        )
        android_result = sk_codex_profile.selected_roles(run, "US-3")
        self.assertEqual(
            (android_result["implementation_role"], android_result["review_role"]),
            ("implementer_risk", "reviewer_risk"),
        )
        opus_result = sk_codex_profile.selected_roles(run, "US-4")
        self.assertEqual(
            (opus_result["implementation_role"], opus_result["review_role"]),
            ("implementer_risk", "reviewer_risk"),
        )

    def test_legacy_arbiter_risk_without_orchestrator_risk_selects_arbiter_risk(self):
        roles = sk_profiles.resolve("codex", {})["roles"]
        roles.pop("orchestrator_risk")
        profile = {"harness": "codex", "roles": roles}
        run = self.run_with(profile, [
            {"id": "US-1", "platform": "ios", "risk": "alto"},
            {"id": "US-2", "platform": "ios", "risk": "normal"},
        ])
        high = sk_codex_profile.selected_roles(run, "US-1")
        self.assertEqual(high["arbiter_role"], "arbiter_risk")
        normal = sk_codex_profile.selected_roles(run, "US-2")
        self.assertEqual(normal["arbiter_role"], "arbiter")

    def test_unit_role_check_is_independent_of_orchestrator_risk(self):
        roles = {
            "orchestrator": {"model": "m", "effort": "e"},
            "implementer": {"model": "m", "effort": "e"},
            "implementer_risk": {"model": "m", "effort": "e"},
            "implementer_fallback": {"model": "m", "effort": "e"},
            "reviewer": {"model": "m", "effort": "e"},
            "reviewer_risk": {"model": "m", "effort": "e"},
            "arbiter": {"model": "m", "effort": "e"},
            "arbiter_risk": {"model": "m", "effort": "e"},
        }
        run = self.run_with({"harness": "dsh", "roles": roles}, [
            {"id": "US-1", "platform": "ios", "risk": "normal"},
            {"id": "US-2", "platform": "ios", "risk": "alto"},
        ])
        for unit, accepted, refused in (
            ("US-1", ("implementer", "reviewer", "arbiter", "implementer_fallback"),
             ("implementer_risk", "reviewer_risk", "arbiter_risk")),
            ("US-2", ("implementer_risk", "reviewer_risk", "arbiter_risk"),
             ("implementer", "reviewer", "arbiter", "implementer_fallback")),
        ):
            for role in accepted:
                with self.subTest(unit=unit, role=role):
                    self.assertEqual(
                        sk_codex_profile.check_unit_role(run, unit, role), role)
            for role in refused:
                with self.subTest(unit=unit, role=role):
                    with self.assertRaises(LookupError) as caught:
                        sk_codex_profile.check_unit_role(run, unit, role)
                    self.assertIn("papel esperado", str(caught.exception))
        # Perfil sem X_risk: o papel base continua valendo no complexo.
        legacy_roles = {k: v for k, v in roles.items() if not k.endswith("_risk")}
        legacy = self.run_with({"harness": "dsh", "roles": legacy_roles}, [
            {"id": "US-2", "platform": "ios", "risk": "alto"},
        ])
        for role in ("implementer", "reviewer", "arbiter"):
            with self.subTest(legacy=role):
                self.assertEqual(
                    sk_codex_profile.check_unit_role(legacy, "US-2", role), role)
        for role in ("implementer_risk", "reviewer_risk", "arbiter_risk",
                     "implementer_fallback"):
            with self.subTest(legacy_refused=role):
                with self.assertRaises(LookupError):
                    sk_codex_profile.check_unit_role(legacy, "US-2", role)
        with self.assertRaises(LookupError) as caught:
            sk_codex_profile.selected_roles(legacy, "US-2")
        self.assertIn("implementer_risk", str(caught.exception))

    def test_selected_roles_fail_closed_when_complex_risk_role_is_missing(self):
        run_roles = sk_profiles.resolve("codex", {})["roles"]
        for missing in ("implementer_risk", "reviewer_risk"):
            roles = {k: v for k, v in run_roles.items() if k != missing}
            run = self.run_with({"harness": "codex", "roles": roles}, [
                {"id": "US-1", "platform": "ios", "risk": "alto"},
            ])
            with self.subTest(missing=missing):
                with self.assertRaises(LookupError) as caught:
                    sk_codex_profile.selected_roles(run, "US-1")
                self.assertIn(missing, str(caught.exception))
        # Orquestração e árbitro mantêm o comportamento anterior.
        roles = {k: v for k, v in run_roles.items() if k != "orchestrator_risk"}
        run = self.run_with({"harness": "codex", "roles": roles}, [
            {"id": "US-1", "platform": "ios", "risk": "alto"},
        ])
        selected = sk_codex_profile.selected_roles(run, "US-1")
        self.assertEqual(
            (selected["orchestrator_role"], selected["arbiter_role"]),
            ("orchestrator", "arbiter_risk"),
        )
        roles = {k: v for k, v in run_roles.items() if k != "arbiter_risk"}
        run = self.run_with({"harness": "codex", "roles": roles}, [
            {"id": "US-1", "platform": "ios", "risk": "alto"},
        ])
        selected = sk_codex_profile.selected_roles(run, "US-1")
        self.assertEqual(selected["arbiter_role"], "arbiter")

    def test_expected_for_falls_back_to_base_role_in_old_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run"
            run.mkdir()
            old_claude = {
                "harness": "claude",
                "roles": {
                    "orchestrator": {"model": "claude-opus-5-5", "effort": "medium"},
                    "implementer": {
                        "model": "opencode-go/deepseek-v4.1-flash", "effort": "max",
                        "runner": "opencode",
                    },
                    "reviewer": {"model": "claude-sonnet-5-5", "effort": "high"},
                    "arbiter": {"model": "claude-opus-5-5", "effort": "high"},
                },
            }
            (run / "state.json").write_text(
                json.dumps({"profile": old_claude, "orchestrator": {"harness": "claude"}}),
                encoding="utf-8",
            )
            self.assertEqual(
                sk_claude_profile.expected_for("orchestrator_risk", run),
                {"model": "claude-opus-5-5", "effort": "medium"},
            )
            self.assertEqual(
                sk_claude_profile.expected_for("arbiter_risk", run),
                {"model": "claude-opus-5-5", "effort": "high", "agent_type": "skipper-arbitro"},
            )
            old_codex = {
                "harness": "codex",
                "roles": {
                    "orchestrator": {"model": "gpt-6-luna", "effort": "high"},
                    "implementer": {
                        "model": "opencode-go/deepseek-v4.1-flash", "effort": "max",
                        "runner": "opencode",
                    },
                    "reviewer": {"model": "opencode-go/glm-5.3-flash", "effort": "max",
                                 "runner": "opencode"},
                    "arbiter": {"model": "gpt-6.2-sol", "effort": "medium"},
                },
            }
            (run / "state.json").write_text(
                json.dumps({"profile": old_codex, "orchestrator": {"harness": "codex"}}),
                encoding="utf-8",
            )
            self.assertEqual(
                sk_codex_profile.expected_for("orchestrator_risk", run),
                {"model": "gpt-6-luna", "effort": "high"},
            )
            self.assertEqual(
                sk_codex_profile.expected_for("arbiter_risk", run),
                {"model": "gpt-6.2-sol", "effort": "medium"},
            )


class D2Tests(unittest.TestCase):
    def call(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sk_profiles.main(args)
        return code, out.getvalue(), err.getvalue()

    def test_ok_when_effective_matches_recommended(self):
        code, out, _ = self.call([
            "check-orchestrator", "--harness", "claude",
            "--model", "claude-opus-5-5", "--effort", "medium",
        ])
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["recommended"],
                         {"model": "claude-opus-5-5", "effort": "medium"})
        self.assertEqual(result["effective"],
                         {"model": "claude-opus-5-5", "effort": "medium"})
        self.assertIn("message", result)
        # Mesmo modelo do árbitro (Opus), mas esforço menor (medium < high): mais fraco.
        self.assertTrue(result["arbiter_writes_briefings"])

    def test_divergence_warns_exits_zero_and_flags_arbiter_briefings(self):
        code, out, _ = self.call([
            "check-orchestrator", "--harness", "claude",
            "--model", "claude-sonnet-5-5", "--effort", "high",
        ])
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual(result["status"], "warn")
        self.assertEqual(result["recommended"],
                         {"model": "claude-opus-5-5", "effort": "medium"})
        self.assertEqual(result["effective"],
                         {"model": "claude-sonnet-5-5", "effort": "high"})
        self.assertTrue(result["arbiter_writes_briefings"])

    def test_complex_queue_uses_complex_recommendation_and_never_refuses(self):
        code, out, _ = self.call([
            "check-orchestrator", "--harness", "opencode",
            "--model", "opencode-go/deepseek-v4.1-flash", "--effort", "high",
            "--queue-has-complexo",
        ])
        self.assertEqual(code, 0)
        result = json.loads(out)
        self.assertEqual(result["status"], "warn")
        self.assertEqual(result["recommended"],
                         {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"})
        self.assertTrue(result["arbiter_writes_briefings"])
        for model, effort in (("modelo-desconhecido", "low"),
                              ("claude-opus-5-5", "max")):
            with self.subTest(model=model):
                check = sk_profiles.check_orchestrator(
                    "codex", model, effort, queue_has_complexo=True,
                )
                self.assertEqual(check["status"], "warn")

    def test_stronger_than_arbiter_is_not_weaker(self):
        result = sk_profiles.check_orchestrator(
            "opencode", "claude-opus-5-5", "xhigh", queue_has_complexo=False,
        )
        self.assertEqual(result["status"], "warn")
        self.assertFalse(result["arbiter_writes_briefings"])
        complex_result = sk_profiles.check_orchestrator(
            "opencode", "claude-opus-5-5", "xhigh", queue_has_complexo=True,
        )
        self.assertTrue(complex_result["arbiter_writes_briefings"] is False)

    def test_effort_tie_breaks_equal_model_rank(self):
        high = sk_profiles.check_orchestrator(
            "claude", "claude-opus-5-5", "high",
        )
        self.assertEqual(high["status"], "warn")
        self.assertFalse(high["arbiter_writes_briefings"])
        low = sk_profiles.check_orchestrator(
            "claude", "claude-opus-5-5", "low",
        )
        self.assertEqual(low["status"], "warn")
        self.assertTrue(low["arbiter_writes_briefings"])

    def test_unranked_arbiter_is_a_ceiling(self):
        config = {"agents": {"opencode": {"normal": {"arbiter": {
            "model": "gpt-6.3-sol", "effort": "high", "runner": "codex",
        }}}}}
        result = sk_profiles.check_orchestrator(
            "opencode", "opencode-go/deepseek-v4.1-flash", "high", config=config,
        )
        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["arbiter_writes_briefings"])


class MuseOrchestratorTests(unittest.TestCase):
    def call(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sk_profiles.main(args)
        return code, out.getvalue(), err.getvalue()

    def test_check_orchestrator_muse_ok_e_warn_sem_nunca_recusar(self):
        normal = sk_profiles.check_orchestrator("muse", "muse-ember-1.1", "high")
        self.assertEqual(normal["status"], "ok")
        self.assertEqual(
            normal["recommended"], {"model": "muse-ember-1.1", "effort": "high"}
        )
        self.assertTrue(normal["arbiter_writes_briefings"])

        complexo = sk_profiles.check_orchestrator(
            "muse", "muse-ember-1.1", "high", queue_has_complexo=True
        )
        self.assertEqual(complexo["status"], "warn")
        self.assertEqual(
            complexo["recommended"], {"model": "muse-ember-1.1", "effort": "max"}
        )
        # muse-ember-1.1 (76) > opencode-go/glm-5.3 (75) no complexo.
        self.assertFalse(complexo["arbiter_writes_briefings"])

        code, out, err = self.call([
            "check-orchestrator", "--harness", "muse",
            "--model", "claude-opus-5-5", "--effort", "xhigh",
        ])
        self.assertEqual(code, 0, err)
        result = json.loads(out)
        self.assertEqual(result["status"], "warn")
        self.assertEqual(result["effective"],
                         {"model": "claude-opus-5-5", "effort": "xhigh"})

        code, out, err = self.call([
            "check-orchestrator", "--harness", "muse",
            "--model", "muse-ember-1.1", "--effort", "max",
            "--queue-has-complexo",
        ])
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["status"], "ok")

    def test_perfil_resolvido_muse_grava_high_normal_e_max_complexo(self):
        profile = sk_profiles.resolve("muse", {})
        self.assertEqual(profile["harness"], "muse")
        self.assertEqual(
            profile["roles"]["orchestrator"],
            {"model": "muse-ember-1.1", "effort": "high"},
        )
        self.assertEqual(
            profile["roles"]["orchestrator_risk"],
            {"model": "muse-ember-1.1", "effort": "max"},
        )
        sk_state.validate_profile(profile)


class AntigravityOrchestratorTests(unittest.TestCase):
    def call(self, args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sk_profiles.main(args)
        return code, out.getvalue(), err.getvalue()

    def test_check_orchestrator_accepts_base_and_suffixed_model_and_rejects_mismatch(self):
        base = sk_profiles.check_orchestrator("antigravity", "gemini-helium", "high")
        self.assertEqual(base["status"], "ok")
        self.assertEqual(
            base["recommended"], {"model": "gemini-helium", "effort": "high"}
        )
        self.assertEqual(base["effective"], {"model": "gemini-helium", "effort": "high"})
        # gemini-helium (89) < gpt-6.2-sol (92) no normal.
        self.assertTrue(base["arbiter_writes_briefings"])
        self.assertNotIn("reported_model", base)

        suffixed = sk_profiles.check_orchestrator(
            "antigravity", "gemini-helium-high", "high"
        )
        self.assertEqual(suffixed["status"], "ok")
        self.assertEqual(
            suffixed["effective"], {"model": "gemini-helium", "effort": "high"}
        )
        self.assertEqual(suffixed["reported_model"], "gemini-helium-high")

        complexo = sk_profiles.check_orchestrator(
            "antigravity", "gemini-helium-high", "high", queue_has_complexo=True
        )
        self.assertEqual(complexo["status"], "warn")
        self.assertEqual(
            complexo["recommended"], {"model": "gemini-helium", "effort": "xhigh"}
        )
        # gemini-helium (89) > opencode-go/glm-5.3 (75) no complexo.
        self.assertFalse(complexo["arbiter_writes_briefings"])

        neon = sk_profiles.check_orchestrator(
            "antigravity", "gemini-4-neon-xhigh", "xhigh"
        )
        self.assertEqual(neon["status"], "warn")
        self.assertFalse(neon["arbiter_writes_briefings"])

        orch_neon_normal = sk_profiles.check_orchestrator(
            "antigravity", "gemini-pro-orchestrator-neon", "high"
        )
        self.assertTrue(orch_neon_normal["arbiter_writes_briefings"])
        orch_neon_complexo = sk_profiles.check_orchestrator(
            "antigravity", "gemini-pro-orchestrator-neon", "high",
            queue_has_complexo=True,
        )
        self.assertFalse(orch_neon_complexo["arbiter_writes_briefings"])

        code, out, err = self.call([
            "check-orchestrator", "--harness", "antigravity",
            "--model", "gemini-helium-xhigh", "--effort", "xhigh",
            "--queue-has-complexo",
        ])
        self.assertEqual(code, 0, err)
        parsed = json.loads(out)
        self.assertEqual(parsed["status"], "ok")
        self.assertEqual(parsed["reported_model"], "gemini-helium-xhigh")

        code, _, err = self.call([
            "check-orchestrator", "--harness", "antigravity",
            "--model", "gemini-helium-low", "--effort", "high",
        ])
        self.assertEqual(code, 2)
        self.assertIn("diverge", err)

        # Caixa (uppercase) em modelo, sufixo ou --effort não fura o fail-closed.
        code, _, err = self.call([
            "check-orchestrator", "--harness", "antigravity",
            "--model", "GEMINI-HELIUM-HIGH", "--effort", "low",
        ])
        self.assertEqual(code, 2)
        self.assertIn("diverge", err)

        upper_ok = sk_profiles.check_orchestrator(
            "antigravity", "gemini-helium-high", "HIGH"
        )
        self.assertEqual(upper_ok["status"], "ok")
        self.assertEqual(
            upper_ok["effective"], {"model": "gemini-helium", "effort": "high"}
        )
        self.assertEqual(upper_ok["reported_model"], "gemini-helium-high")

        # Claude via Antigravity e sufixos max/none.
        claude_res = sk_profiles.check_orchestrator(
            "antigravity", "claude-opus-5-5-medium", "medium"
        )
        self.assertEqual(claude_res["status"], "warn")
        self.assertEqual(
            claude_res["effective"], {"model": "claude-opus-5-5", "effort": "medium"}
        )
        self.assertEqual(claude_res["reported_model"], "claude-opus-5-5-medium")

        for suff in ("max", "none"):
            res = sk_profiles.check_orchestrator(
                "antigravity", f"gemini-4-hydrogen-{suff}", suff
            )
            self.assertEqual(
                res["effective"], {"model": "gemini-4-hydrogen", "effort": suff}
            )

    def test_perfil_resolvido_antigravity_valida_regras(self):
        profile = sk_profiles.resolve("antigravity", {})
        self.assertEqual(profile["harness"], "antigravity")
        self.assertEqual(
            profile["roles"]["orchestrator"],
            {"model": "gemini-helium", "effort": "high"},
        )
        self.assertEqual(
            profile["roles"]["orchestrator_risk"],
            {"model": "gemini-helium", "effort": "xhigh"},
        )
        self.assertNotIn("runner", profile["roles"]["orchestrator"])
        sk_state.validate_profile(profile)


class InitResolvedProfileTests(unittest.TestCase):
    def test_each_harness_resolved_profile_passes_validate_and_init(self):
        for harness in sk_profiles.HARNESSES:
            with self.subTest(harness=harness):
                profile = sk_profiles.resolve(harness, {})
                sk_state.validate_profile(profile)
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp) / "runs"
                    canonical = Path(tmp) / "demo"
                    canonical.mkdir()
                    profile_file = Path(tmp) / "profile.json"
                    profile_file.write_text(json.dumps(profile), encoding="utf-8")
                    args = sk_state.build_parser().parse_args([
                        "init", "--root", str(root), "--run-id", f"run-{harness}",
                        "--scope", "teste", "--kind", "single",
                        "--canonical", str(canonical),
                        "--author-confirmation", "Confirmo (teste)", "--orchestrator-session", "ses_local",
                        "--harness", harness,
                        "--model", profile["roles"]["orchestrator"]["model"],
                        "--effort", profile["roles"]["orchestrator"]["effort"],
                        "--profile-file", str(profile_file),
                    ])
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        args.func(args)
                    run_dir = Path(out.getvalue().strip())
                    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
                    self.assertEqual(state["profile"], profile)
                    self.assertEqual(state["profile"]["table_version"],
                                     sk_profiles.load_table()["table_version"])
                    self.assertEqual(state["orchestrator"]["harness"], harness)


if __name__ == "__main__":
    unittest.main()
