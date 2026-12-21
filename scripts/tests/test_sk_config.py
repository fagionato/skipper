#!/usr/bin/env python3
"""Adaptador `.skipper.toml`, raiz dos runs e persistência de `project` no estado."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_config
import sk_state

SCRIPTS = Path(__file__).resolve().parents[1]


def write_repo(tmp, toml, name="repo"):
    repo = Path(tmp) / name
    repo.mkdir(parents=True, exist_ok=True)
    (repo / ".skipper.toml").write_text(toml, encoding="utf-8")
    return repo


def clean_env(**extra):
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("SKIPPER_EXEC_ROOT", "ACHEI_EXEC_ROOT")
    }
    env.update({key: str(value) for key, value in extra.items()})
    return env


class ConfigTests(unittest.TestCase):
    def test_defaults_from_minimal_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            repo = write_repo(tmp, '[project]\nid = "demo"\nname = "Demo"\n')
            config = sk_config.load_config(repo, home=home)
            self.assertEqual(config["project"]["id"], "demo")
            self.assertEqual(config["project"]["name"], "Demo")
            self.assertEqual(config["project"]["main_branch"], "main")
            self.assertEqual(
                config["paths"]["state_root"],
                str(home / "Library" / "Developer" / "skipper" / "runs" / "demo"),
            )
            self.assertEqual(config["paths"]["legacy_state_roots"], [])
            self.assertIn("worktree_root", config["paths"])

    def test_neutral_section_defaults_disable_product_features(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = write_repo(tmp, '[project]\nid = "demo"\n')
            config = sk_config.load_config(repo)
            self.assertEqual(config["verify"], {
                "bootstrap": [], "build": "", "focused": "", "full": "",
                "map": {}, "focused_join": " ", "unmapped": "full",
                "full_when": [],
                "docs_globs": ["docs/**", "*.md"],
                "code_extensions": sk_config.DEFAULT_VERIFY_CODE_EXTENSIONS,
                "code_basenames": sk_config.DEFAULT_VERIFY_CODE_BASENAMES,
                "docs_checks": [],
                "long_cmd_timeout_s": 600,
                "bootstrap_timeout_s": 900, "qa_build_timeout_s": 3600,
            })
            self.assertEqual(config["hygiene"], {"ignore_generated": []})
            self.assertEqual(config["gate"], {"pr_checks": []})
            self.assertEqual(config["locks"], {
                "merge": "skipper-merge.lock", "merge_legacy": [], "resources": {},
            })
            self.assertEqual(config["sandbox"], {"extra_ro": [], "extra_rw": [], "env": []})
            self.assertEqual(config["delivery"]["android"], {
                "each_sha": [], "candidate": [], "candidate_timeout_s": 10800,
                "integration": [], "device": "", "device_lock_script": "",
                "build": "", "brief_max_tokens": 25000,
                "gradlew_path": "android/gradlew",
                "gradle_stop_timeout_s": 120,
                "integration_branch_prefix": "codex/integration",
                "integration_worktree_pattern": "{unit}-integration-{sha12}",
                "qa_checklist": [
                    {"item": "PR/worktree da branch Android",
                     "how": "conferir o PR e testar o build/APK gerado da worktree, sem simulador"},
                    {"item": "Gate Android na worktree", "how": "{gate}"},
                    {"item": "Device/emulador somente se a US exigir", "how": "{device}"},
                ],
            })
            self.assertEqual(config["delivery"]["merge"], "gh")
            self.assertEqual(config["delivery"]["ci"], "watch")
            self.assertEqual(config["delivery"]["ci_timeout_min"], 60)
            self.assertTrue(config["delivery"]["auto_merge"])
            self.assertEqual(config["delivery"]["by_platform"], {})
            self.assertEqual(config["delivery"]["review_budget"], 2)
            self.assertTrue(config["delivery"]["review_extra_with_author"])
            self.assertEqual(
                config["delivery"]["post_merge"],
                {"allowed_paths": [], "gate": "review_required"},
            )
            self.assertEqual(config["queue"]["on_done"], "")
            self.assertEqual(config["queue"]["on_done_sections"], {})
            self.assertEqual(config["queue"]["on_done_edit"], {})

    def test_on_done_and_review_config_loads_declared_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = write_repo(
                tmp,
                '[project]\nid = "demo"\n\n'
                "[queue]\n"
                'parser = "backlog_dir"\n'
                'on_done = "frontmatter_before_pr"\n\n'
                "[queue.on_done_sections]\n"
                'bug = ["Causa raiz", "Resolução", "Regressão"]\n'
                'task = ["Evidência"]\n\n'
                "[queue.on_done_edit]\n"
                'command = "python3 tools/mark.py --file {path} --unit {unit}"\n\n'
                "[branches]\n"
                'docs = "docs/{slug}"\n\n'
                "[delivery]\n"
                "review_budget = 3\n"
                "review_extra_with_author = false\n\n"
                "[delivery.post_merge]\n"
                'allowed_paths = ["docs/execution/", "BUG_REPORTS.md"]\n'
                'gate = "light_ok"\n',
            )
            config = sk_config.load_config(repo)
            self.assertEqual(config["queue"]["on_done"], "frontmatter_before_pr")
            self.assertEqual(
                config["queue"]["on_done_sections"]["bug"],
                ["Causa raiz", "Resolução", "Regressão"],
            )
            self.assertEqual(config["queue"]["on_done_sections"]["task"], ["Evidência"])
            self.assertIn("{path}", config["queue"]["on_done_edit"]["command"])
            self.assertEqual(config["branches"]["docs"], "docs/{slug}")
            self.assertEqual(config["delivery"]["review_budget"], 3)
            self.assertFalse(config["delivery"]["review_extra_with_author"])
            self.assertEqual(
                config["delivery"]["post_merge"],
                {
                    "allowed_paths": ["docs/execution/", "BUG_REPORTS.md"],
                    "gate": "light_ok",
                },
            )

    def test_invalid_on_done_and_review_keys_fail_closed(self):
        cases = (
            ('[queue]\non_done = "outra"\n', "queue.on_done"),
            ('[queue]\non_done = "markdown_before_pr"\ndesconhecida = 1\n', "queue.desconhecida"),
            ("[queue]\non_done_sections = 1\n", "[queue.on_done_sections]"),
            (
                '[queue]\n[queue.on_done_sections]\nbug = "x"\n',
                "queue.on_done_sections.bug",
            ),
            (
                '[queue]\n[queue.on_done_sections]\noutro = ["x"]\n',
                "queue.on_done_sections.outro",
            ),
            (
                '[queue]\n[queue.on_done_sections]\nbug = [" "]\n',
                "queue.on_done_sections.bug",
            ),
            ("[queue]\n[queue.on_done_edit]\ncommand = 1\n", "queue.on_done_edit.command"),
            ("[queue]\n[queue.on_done_edit]\ncommand = \"\"\n", "queue.on_done_edit.command"),
            (
                '[queue]\n[queue.on_done_edit]\ncommand = "x {desconhecido}"\n',
                "queue.on_done_edit.command",
            ),
            (
                '[queue]\n[queue.on_done_edit]\ncommand = "x"\nextra = 1\n',
                "queue.on_done_edit.extra",
            ),
            ("[delivery]\nreview_budget = 0\n", "delivery.review_budget"),
            ("[delivery]\nreview_budget = true\n", "delivery.review_budget"),
            (
                '[delivery]\nreview_extra_with_author = "sim"\n',
                "delivery.review_extra_with_author",
            ),
            (
                '[delivery.post_merge]\ngate = "outro"\n',
                "delivery.post_merge.gate",
            ),
            (
                "[delivery.post_merge]\nallowed_paths = [\"/abs/x\"]\n",
                "delivery.post_merge.allowed_paths",
            ),
            (
                '[delivery.post_merge]\nallowed_paths = ["../x"]\n',
                "delivery.post_merge.allowed_paths",
            ),
            (
                "[delivery.post_merge]\nallowed_paths = 1\n",
                "delivery.post_merge.allowed_paths",
            ),
            (
                "[delivery.post_merge]\nfora = true\n",
                "delivery.post_merge.fora",
            ),
            ("[delivery]\ndesconhecido = true\n", "delivery.desconhecido"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for index, (section, key) in enumerate(cases):
                with self.subTest(key=key):
                    repo = write_repo(
                        tmp,
                        '[project]\nid = "demo"\n' + section,
                        name=f"bad-s5b-{index}",
                    )
                    with self.assertRaises(sk_config.ConfigError) as caught:
                        sk_config.load_config(repo)
                    self.assertIn(key, str(caught.exception))

    def test_ios_android_fixture_loads_every_declared_adapter_key(self):
        fixture = SCRIPTS / "tests" / "fixtures" / "ios-android.skipper.toml"
        with tempfile.TemporaryDirectory() as tmp:
            repo = write_repo(tmp, fixture.read_text(encoding="utf-8"))
            config = sk_config.load_config(repo)
            self.assertEqual(config["verify"]["bootstrap"], ["make gen"])
            self.assertEqual(config["verify"]["build"], "make build")
            self.assertIn("{tests}", config["verify"]["focused"])
            self.assertEqual(config["verify"]["full"], "make test-shards")
            self.assertEqual(config["verify"]["bootstrap_timeout_s"], 900)
            self.assertEqual(config["verify"]["qa_build_timeout_s"], 3600)
            self.assertEqual(config["hygiene"]["ignore_generated"], ["*.xcodeproj", "*.xcodeproj/*"])
            self.assertEqual(config["gate"]["pr_checks"], ["Scripts/check_spec_s0.py"])
            self.assertEqual(config["locks"]["merge"], "skipper-merge.lock")
            self.assertEqual(config["locks"]["merge_legacy"], ["legacy-merge.lock"])
            self.assertEqual(config["locks"]["resources"]["sim"], "Demo-sim.lock")
            self.assertIn("Library/Developer/Xcode", config["sandbox"]["extra_rw"])
            self.assertIn("GRADLE_OPTS", config["sandbox"]["env"])
            android = config["delivery"]["android"]
            self.assertEqual(android["each_sha"], ["make android-test", "make parity"])
            self.assertEqual(android["candidate"], ["make test-all"])
            self.assertEqual(android["integration"], ["make android-test", "make parity", "make test-all"])
            self.assertEqual(android["device"], "make android-device-test")
            self.assertEqual(android["device_lock_script"], "Scripts/run_android.py")
            self.assertEqual(android["build"], "make android-build")
            self.assertEqual(android["brief_max_tokens"], 25000)

    def test_verify_select_keys_load_and_empty_map_warns_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = write_repo(
                tmp,
                '[project]\nid = "demo"\n\n'
                "[verify]\n"
                'focused = "make test TESTS={tests}"\n'
                'focused_join = ","\n'
                'unmapped = "none_warn"\n'
                'full_when = ["shared/**"]\n'
                'docs_globs = ["docs/**", "*.md"]\n'
                'code_extensions = [".py", ".SWIFT"]\n'
                'code_basenames = ["Makefile", "Buildfile"]\n'
                'docs_checks = ["check-docs"]\n\n'
                "[verify.map]\n"
                '"core/**" = ["CoreTests", "SmokeTests"]\n'
                '"web/**" = ["WebTests"]\n',
                name="verify-ok",
            )
            import io
            from contextlib import redirect_stderr

            err = io.StringIO()
            with redirect_stderr(err):
                config = sk_config.load_config(repo)
            self.assertEqual(err.getvalue(), "")
            verify = config["verify"]
            self.assertEqual(verify["focused_join"], ",")
            self.assertEqual(verify["unmapped"], "none_warn")
            self.assertEqual(verify["full_when"], ["shared/**"])
            self.assertEqual(verify["docs_globs"], ["docs/**", "*.md"])
            self.assertEqual(verify["code_extensions"], [".py", ".swift"])
            self.assertEqual(verify["code_basenames"], ["Makefile", "Buildfile"])
            self.assertEqual(verify["docs_checks"], ["check-docs"])
            self.assertEqual(
                list(verify["map"].items()),
                [("core/**", ["CoreTests", "SmokeTests"]), ("web/**", ["WebTests"])],
            )

            no_map = write_repo(
                tmp,
                '[project]\nid = "demo"\n\n'
                '[verify]\nfocused = "make test TESTS={tests}"\n',
                name="verify-warn",
            )
            err = io.StringIO()
            with redirect_stderr(err):
                loaded = sk_config.load_config(no_map)
            self.assertEqual(loaded["verify"]["map"], {})
            self.assertIn("aviso", err.getvalue())
            self.assertIn("verify.map", err.getvalue())

    def test_android_build_is_optional_at_load(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = write_repo(
                tmp,
                '[project]\nid = "demo"\n'
                '[delivery.android]\ncandidate = ["make candidate"]\n',
            )
            config = sk_config.load_config(repo)
            self.assertEqual(config["delivery"]["android"]["candidate"], ["make candidate"])
            self.assertEqual(config["delivery"]["android"]["build"], "")

    def test_invalid_adapter_sections_cite_the_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            cases = (
                ("[project]\nid = \"demo\"\n[verify]\nbootstrap = \"make gen\"\n", "verify.bootstrap"),
                ("[project]\nid = \"demo\"\n[verify]\nlong_cmd_timeout_s = 0\n", "verify.long_cmd_timeout_s"),
                ("[project]\nid = \"demo\"\n[verify]\ndocs_globs = \"docs/**\"\n", "verify.docs_globs"),
                ("[project]\nid = \"demo\"\n[verify]\ncode_extensions = [\"py\"]\n", "verify.code_extensions"),
                ("[project]\nid = \"demo\"\n[verify]\ncode_extensions = []\n", "verify.code_extensions"),
                ("[project]\nid = \"demo\"\n[verify]\ncode_basenames = \"Makefile\"\n", "verify.code_basenames"),
                ("[project]\nid = \"demo\"\n[verify]\ncode_basenames = []\n", "verify.code_basenames"),
                ("[project]\nid = \"demo\"\n[verify]\ncode_basenames = [\"dir/Makefile\"]\n", "verify.code_basenames"),
                ("[project]\nid = \"demo\"\n[verify]\ncode_basenames = [\"..\"]\n", "verify.code_basenames"),
                ("[project]\nid = \"demo\"\n[verify]\nmap = [\"x\"]\n", "verify.map"),
                ("[project]\nid = \"demo\"\n[verify.map]\n\"src/**\" = \"test\"\n", "verify.map.src/**"),
                ("[project]\nid = \"demo\"\n[verify.map]\n\"src/**\" = []\n", "verify.map.src/**"),
                ("[project]\nid = \"demo\"\n[verify]\nfocused_join = 1\n", "verify.focused_join"),
                ("[project]\nid = \"demo\"\n[verify]\nfocused_join = \"\"\n", "verify.focused_join"),
                ("[project]\nid = \"demo\"\n[verify]\nunmapped = \"nada\"\n", "verify.unmapped"),
                ("[project]\nid = \"demo\"\n[verify]\nfull_when = \"src/**\"\n", "verify.full_when"),
                ("[project]\nid = \"demo\"\n[verify]\ndocs_checks = [\"\"]\n", "verify.docs_checks"),
                ("[project]\nid = \"demo\"\n[verify]\ndesconhecida = true\n", "verify.desconhecida"),
                ("[project]\nid = \"demo\"\n[locks]\nmerge = \"\"\n", "locks.merge"),
                ("[project]\nid = \"demo\"\n[locks]\nmerge = \"../x.lock\"\n", "locks.merge"),
                ("[project]\nid = \"demo\"\n[locks]\nmerge = \"/tmp/x.lock\"\n", "locks.merge"),
                ("[project]\nid = \"demo\"\n[locks]\nmerge = \"sub/x.lock\"\n", "locks.merge"),
                ("[project]\nid = \"demo\"\n[locks]\nmerge_legacy = [\"bad/name.lock\"]\n", "locks.merge_legacy"),
                ("[project]\nid = \"demo\"\n[locks]\nresources = { sim = \"../x.lock\" }\n", "locks.resources.sim"),
                ("[project]\nid = \"demo\"\n[locks]\nresources = { sim = \"/tmp/x.lock\" }\n", "locks.resources.sim"),
                ("[project]\nid = \"demo\"\n[locks]\nresources = { \"bad/key\" = \"ok.lock\" }\n", "locks.resources"),
                ("[project]\nid = \"demo\"\n[sandbox]\nenv = [\"bad-name\"]\n", "sandbox.env"),
                ("[project]\nid = \"demo\"\n[delivery.android]\ncandidate = [\"\"]\n", "delivery.android.candidate"),
                ("[project]\nid = \"demo\"\n[delivery.android]\nbuild = 1\n", "delivery.android.build"),
                ("[project]\nid = \"demo\"\n[delivery.android]\nbrief_max_tokens = true\n", "delivery.android.brief_max_tokens"),
                ("[project]\nid = \"demo\"\n[delivery]\nmerge = \"squash\"\n", "delivery.merge"),
                ("[project]\nid = \"demo\"\n[delivery]\nci = \"poll\"\n", "delivery.ci"),
                ("[project]\nid = \"demo\"\n[delivery]\nci_timeout_min = 0\n", "delivery.ci_timeout_min"),
                ("[project]\nid = \"demo\"\n[delivery]\nauto_merge = \"sim\"\n", "delivery.auto_merge"),
                ("[project]\nid = \"demo\"\n[delivery]\nmerge = \"label\"\nmerge_label = \"\"\n", "delivery.merge_label"),
                ("[project]\nid = \"demo\"\n[delivery]\nby_platform = { ios = \"desconhecido\" }\n", "delivery.by_platform.ios"),
                ("[project]\nid = \"demo\"\n[delivery.android]\ngradlew_path = \"/abs/gradlew\"\n", "delivery.android.gradlew_path"),
                ("[project]\nid = \"demo\"\n[delivery.android]\ngradle_stop_timeout_s = 0\n", "delivery.android.gradle_stop_timeout_s"),
                ("[project]\nid = \"demo\"\n[delivery.android]\nintegration_branch_prefix = \"\"\n", "delivery.android.integration_branch_prefix"),
                ("[project]\nid = \"demo\"\n[delivery.android]\nintegration_worktree_pattern = \"x-{unit}\"\n", "delivery.android.integration_worktree_pattern"),
                ("[project]\nid = \"demo\"\n[delivery.android]\nqa_checklist = [{ item = \"\" }]\n", "delivery.android.qa_checklist"),
            )
            for index, (toml, key) in enumerate(cases):
                with self.subTest(key=key):
                    repo = write_repo(tmp, toml, name=f"bad-{index}")
                    with self.assertRaises(sk_config.ConfigError) as caught:
                        sk_config.load_config(repo)
                    self.assertIn(key, str(caught.exception))

    def test_explicit_paths_and_name_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            repo = write_repo(
                tmp,
                '[project]\nid = "demo"\n\n'
                '[paths]\nstate_root = "~/custom-runs"\n'
                'legacy_state_roots = ["~/old-runs"]\n',
            )
            config = sk_config.load_config(repo, home=home)
            self.assertEqual(config["project"]["name"], "demo")
            self.assertEqual(config["paths"]["state_root"], str(home / "custom-runs"))
            self.assertEqual(config["paths"]["legacy_state_roots"], ["~/old-runs"])

    def test_missing_file_has_clear_error_and_cli_uses_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "sem-config"
            empty.mkdir()
            with self.assertRaises(sk_config.ConfigError) as caught:
                sk_config.load_config(empty)
            message = str(caught.exception)
            self.assertIn(".skipper.toml", message)
            self.assertIn("[project]", message)

            missing = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / "sk_config.py"), "--repo", str(empty)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(missing.returncode, 2)
            self.assertIn(".skipper.toml", missing.stderr)

            repo = write_repo(tmp, '[project]\nid = "ok"\nname = "OK"\n')
            found = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / "sk_config.py"), "--repo", str(repo)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(json.loads(found.stdout)["project"]["name"], "OK")

    def test_default_root_prefers_skipper_env_then_legacy_then_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = write_repo(tmp, '[project]\nid = "demo"\nname = "Demo"\n')
            with mock.patch.dict(
                os.environ,
                {"SKIPPER_EXEC_ROOT": "/tmp/novo", "ACHEI_EXEC_ROOT": "/tmp/antigo"},
            ):
                self.assertEqual(sk_state.default_root(repo), Path("/tmp/novo"))
            with mock.patch.dict(os.environ, {"ACHEI_EXEC_ROOT": "/tmp/antigo"}):
                os.environ.pop("SKIPPER_EXEC_ROOT", None)
                self.assertEqual(sk_state.default_root(repo), Path("/tmp/antigo"))
            with mock.patch.dict(os.environ, {}, clear=False):
                for name in ("SKIPPER_EXEC_ROOT", "ACHEI_EXEC_ROOT"):
                    os.environ.pop(name, None)
                self.assertEqual(
                    sk_state.default_root(repo),
                    Path.home() / "Library" / "Developer" / "skipper" / "runs" / "demo",
                )

    def test_default_root_without_file_raises_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sem-config"
            repo.mkdir()
            with mock.patch.dict(os.environ, {}, clear=False):
                for name in ("SKIPPER_EXEC_ROOT", "ACHEI_EXEC_ROOT"):
                    os.environ.pop(name, None)
                with self.assertRaises(sk_config.ConfigError) as caught:
                    sk_state.default_root(repo)
            self.assertIn(".skipper.toml", str(caught.exception))

    def test_init_uses_config_root_and_persists_project_but_root_override_needs_no_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            home.mkdir()
            canonical = write_repo(root, '[project]\nid = "demo"\nname = "Demo Projeto"\n')
            env = clean_env(HOME=str(home))
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPTS / "sk_state.py"), "init",
                    "--run-id", "r1", "--scope", "teste", "--kind", "single",
                    "--canonical", str(canonical), "--author-confirmation", "Confirmo (teste)", "--orchestrator-session", "ses",
                    "--effort", "high",
                ],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run_dir = home / "Library" / "Developer" / "skipper" / "runs" / "demo" / "r1"
            self.assertEqual(Path(proc.stdout.strip()), run_dir.resolve())
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["project"]["id"], "demo")
            self.assertEqual(state["project"]["name"], "Demo Projeto")

            bare = root / "sem-adaptador"
            bare.mkdir()
            explicit_root = root / "runs"
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPTS / "sk_state.py"), "init",
                    "--root", str(explicit_root), "--run-id", "r2",
                    "--scope", "teste", "--kind", "single",
                    "--canonical", str(bare), "--author-confirmation", "Confirmo (teste)", "--orchestrator-session", "ses",
                    "--effort", "high",
                ],
                cwd=tmp,
                env=clean_env(HOME=str(home)),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            state = json.loads(
                (explicit_root / "r2" / "state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state["project"]["name"], "sem-adaptador")

    def test_invalid_adapter_is_not_ignored_with_explicit_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            home.mkdir()
            repo = write_repo(root, '[project]\nname = "Sem Id"\n')
            missing = root / "sem-config"
            missing.mkdir()
            self.assertIsNone(sk_config.try_load(missing))
            with self.assertRaises(sk_config.ConfigError):
                sk_config.try_load(repo)
            out_root = root / "runs"
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPTS / "sk_state.py"), "init",
                    "--root", str(out_root), "--run-id", "r3",
                    "--scope", "teste", "--kind", "single",
                    "--canonical", str(repo), "--author-confirmation", "Confirmo (teste)", "--orchestrator-session", "ses",
                    "--effort", "high",
                ],
                cwd=tmp,
                env=clean_env(HOME=str(home)),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            self.assertIn("project.id", proc.stderr)
            self.assertFalse((out_root / "r3" / "state.json").exists())

    def test_project_id_rejects_traversal_and_relative_state_root_is_anchored(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            for index, bad_id in enumerate(("a/b", "../evil", "a..b", "a\\b")):
                with self.subTest(id=bad_id):
                    repo = write_repo(
                        tmp,
                        f'[project]\nid = "{bad_id}"\nname = "Demo"\n',
                        name=f"bad-{index}",
                    )
                    with self.assertRaises(sk_config.ConfigError):
                        sk_config.load_config(repo, home=home)
            repo = write_repo(
                tmp,
                '[project]\nid = "demo"\nname = "Demo"\n\n'
                '[paths]\nstate_root = "runs-rel"\n',
                name="rel",
            )
            config = sk_config.load_config(repo, home=home)
            self.assertEqual(
                config["paths"]["state_root"],
                str((repo / "runs-rel").resolve()),
            )
            cli = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / "sk_config.py"), "--repo", str(repo)],
                cwd=tmp,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(
                json.loads(cli.stdout)["paths"]["state_root"],
                str((repo / "runs-rel").resolve()),
            )

    def test_project_name_collapses_line_breaks_and_uses_nfc(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            home.mkdir()
            repo = write_repo(
                root,
                '[project]\nid = "demo"\nname = "Projeto\\nQuebrado"\n',
                name="quebra",
            )
            config = sk_config.load_config(repo, home=home)
            self.assertEqual(config["project"]["name"], "Projeto Quebrado")
            repo_nfd = write_repo(
                root,
                '[project]\nid = "demo"\nname = "A\u0301cao"\n',
                name="nfd",
            )
            self.assertEqual(
                sk_config.load_config(repo_nfd, home=home)["project"]["name"],
                "\u00c1cao",
            )
            out_root = root / "runs"
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPTS / "sk_state.py"), "init",
                    "--root", str(out_root), "--run-id", "r4",
                    "--scope", "teste", "--kind", "single",
                    "--canonical", str(repo), "--author-confirmation", "Confirmo (teste)", "--orchestrator-session", "ses",
                    "--effort", "high",
                ],
                cwd=tmp,
                env=clean_env(HOME=str(home)),
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            state = json.loads(
                (out_root / "r4" / "state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(state["project"]["name"], "Projeto Quebrado")
            self.assertNotIn("\n", state["project"]["name"])

    def test_new_handoff_sections_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = write_repo(tmp, '[project]\nid = "demo"\n')
            config = sk_config.load_config(repo)
            self.assertEqual(config["branches"], {
                "story": "", "bug": "", "task": "", "spike": "", "docs": "",
            })
            self.assertEqual(config["docs"], {
                "agent_rules": "", "spec": "", "spec_read_protocol": "",
                "canonical": [], "quality_reuse_rule": "", "stories": "", "bugs": "",
                "architecture": "", "development": "", "quality": "",
                "run_context": "",
            })
            self.assertEqual(config["guardrails"], {"source": "", "reviewer_checks": []})
            self.assertEqual(config["commit"], {"lang": "pt-BR", "trailer_template": ""})
            self.assertEqual(config["prompt"]["caps"], {
                "briefing_lines": 40, "implementer_kb": 8,
                "reviewer_kb": 6, "arbiter_kb": 6,
            })
            self.assertTrue(config["harness"]["claude"]["reviewer_may_run_tests"])
            for name in ("codex", "opencode", "muse", "dsh"):
                self.assertFalse(config["harness"][name]["reviewer_may_run_tests"])

    def test_handoff_fixture_loads_new_sections_and_harness_override(self):
        fixture = SCRIPTS / "tests" / "fixtures" / "handoff-exemplo.skipper.toml"
        config = sk_config.load_config(config=fixture)
        self.assertEqual(config["project"]["name"], "Projeto Exemplo")
        self.assertEqual(config["branches"]["story"], "feature/us-{num}-{slug}")
        self.assertEqual(config["docs"]["canonical"][0], "docs/spec/EXEMPLO-SPEC.md")
        self.assertEqual(config["docs"]["architecture"], "docs/ARQ-EXEMPLO.md")
        self.assertEqual(config["docs"]["development"], "docs/DEV-EXEMPLO.md")
        self.assertEqual(config["docs"]["quality"], "docs/QUAL-EXEMPLO.md")
        self.assertEqual(config["docs"]["run_context"], "docs/HISTORICO-RUN.md")
        self.assertEqual(config["docs"]["quality_reuse_rule"], "docs/QUAL-EXEMPLO.md §2")
        self.assertEqual(config["guardrails"]["reviewer_checks"][0],
                         "o projeto fictício não guarda dados pessoais")
        self.assertEqual(config["commit"]["trailer_template"],
                         "Co-Authored-By: {model} <noreply@exemplo.test>")
        self.assertTrue(config["harness"]["claude"]["reviewer_may_run_tests"])
        self.assertFalse(config["harness"]["opencode"]["reviewer_may_run_tests"])
        self.assertEqual(config["verify"]["focused"], 'make check TESTS="{tests}"')
        android_fixture = SCRIPTS / "tests" / "fixtures" / "handoff-exemplo-android.skipper.toml"
        android_config = sk_config.load_config(config=android_fixture)
        self.assertEqual(android_config["delivery"]["android"]["build"],
                         "make android-compile")
        self.assertNotEqual(
            android_config["delivery"]["android"]["candidate"],
            [android_config["verify"]["full"]],
        )
        with tempfile.TemporaryDirectory() as tmp:
            text = fixture.read_text(encoding="utf-8").replace(
                "[harness.claude]\nreviewer_may_run_tests = true",
                "[harness.claude]\nreviewer_may_run_tests = false",
            )
            repo = write_repo(
                tmp,
                text
                + "\n[harness.custom]\nreviewer_may_run_tests = true\n",
            )
            overridden = sk_config.load_config(repo)
            self.assertFalse(overridden["harness"]["claude"]["reviewer_may_run_tests"])
            self.assertTrue(overridden["harness"]["custom"]["reviewer_may_run_tests"])

    def test_invalid_handoff_sections_cite_the_key(self):
        cases = (
            ("[docs]\nagent_rules = 1\n", "docs.agent_rules"),
            ("[docs]\nspec = 1\n", "docs.spec"),
            ("[docs]\nspec_read_protocol = []\n", "docs.spec_read_protocol"),
            ("[docs]\ncanonical = \"SPEC.md\"\n", "docs.canonical"),
            ("[docs]\ncanonical = [\"\"]\n", "docs.canonical"),
            ("[docs]\nquality_reuse_rule = true\n", "docs.quality_reuse_rule"),
            ("[docs]\nstories = 1\n", "docs.stories"),
            ("[docs]\nbugs = 1\n", "docs.bugs"),
            ("[docs]\narchitecture = 1\n", "docs.architecture"),
            ("[docs]\ndevelopment = []\n", "docs.development"),
            ("[docs]\nquality = true\n", "docs.quality"),
            ("[docs]\nrun_context = 1\n", "docs.run_context"),
            ("[docs]\ntipografia = \"x\"\n", "docs.tipografia"),
            ("[guardrails]\nsource = 1\n", "guardrails.source"),
            ("[guardrails]\nreviewer_checks = \"x\"\n", "guardrails.reviewer_checks"),
            ("[guardrails]\nreviewer_checks = [\"\"]\n", "guardrails.reviewer_checks"),
            ("[guardrails]\nproibido = []\n", "guardrails.proibido"),
            ("[commit]\nlang = \"\"\n", "commit.lang"),
            ("[commit]\nlang = 1\n", "commit.lang"),
            ("[commit]\ntrailer_template = \"Co-Authored-By: X\"\n", "commit.trailer_template"),
            ("[commit]\ntrailer_template = 1\n", "commit.trailer_template"),
            ("[commit]\ntrailer = \"x\"\n", "commit.trailer"),
            ("[prompt.caps]\nbriefing_lines = 0\n", "prompt.caps.briefing_lines"),
            ("[prompt.caps]\nimplementer_kb = true\n", "prompt.caps.implementer_kb"),
            ("[prompt.caps]\nreviewer_kb = \"6\"\n", "prompt.caps.reviewer_kb"),
            ("[prompt.caps]\narbiter_kb = -1\n", "prompt.caps.arbiter_kb"),
            ("[prompt.caps]\ndesconhecida = 1\n", "prompt.caps.desconhecida"),
            ("[prompt]\noutra = {}\n", "prompt.outra"),
            ("[harness.claude]\nreviewer_may_run_tests = \"sim\"\n",
             "harness.claude.reviewer_may_run_tests"),
            ("[harness.claude]\noutra = true\n", "harness.claude.outra"),
            ("[harness]\nclaude = true\n", "[harness.claude]"),
            ("[branches]\nstory = 1\n", "branches.story"),
            ("[branches]\ndocs = 1\n", "branches.docs"),
            ("[branches]\nrelease = \"release/{slug}\"\n", "branches.release"),
            ('branches = "x"\n[project]\nid = "demo"\n', "[branches]"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for index, (section, key) in enumerate(cases):
                with self.subTest(key=key):
                    if section.startswith("branches ="):
                        body = section
                    else:
                        body = '[project]\nid = "demo"\n' + section
                    repo = write_repo(tmp, body, name=f"bad-handoff-{index}")
                    with self.assertRaises(sk_config.ConfigError) as caught:
                        sk_config.load_config(repo)
                    self.assertIn(key, str(caught.exception))

    def test_opencode_agent_prefix_accepts_only_skipper_or_ac(self):
        with tempfile.TemporaryDirectory() as tmp:
            default_repo = write_repo(tmp, '[project]\nid = "demo"\n', name="default")
            self.assertEqual(
                sk_config.load_config(default_repo)["harness"]["opencode"]["agent_prefix"],
                "skipper",
            )
            for good in ("skipper", "ac"):
                with self.subTest(good=good):
                    repo = write_repo(
                        tmp,
                        '[project]\nid = "demo"\n'
                        f'[harness.opencode]\nagent_prefix = "{good}"\n',
                        name=f"ok-{good}",
                    )
                    self.assertEqual(
                        sk_config.load_config(repo)["harness"]["opencode"]["agent_prefix"],
                        good,
                    )
            for index, bad in enumerate(("../x", "Ac", "", "outro")):
                with self.subTest(bad=bad):
                    repo = write_repo(
                        tmp,
                        '[project]\nid = "demo"\n'
                        f"[harness.opencode]\nagent_prefix = {json.dumps(bad)}\n",
                        name=f"bad-{index}",
                    )
                    with self.assertRaises(sk_config.ConfigError) as caught:
                        sk_config.load_config(repo)
                    self.assertIn("harness.opencode.agent_prefix", str(caught.exception))

    def test_find_and_summary_without_root_report_missing_config_clearly(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = clean_env()
            for script, args in (
                ("sk_state.py", ["find", "--repo", tmp]),
                ("sk_metrics.py", ["summary", "--repo", tmp]),
            ):
                proc = subprocess.run(
                    [sys.executable, "-B", str(SCRIPTS / script), *args],
                    cwd=tmp,
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
                self.assertIn(".skipper.toml", proc.stderr)


    def test_notify_section_defaults_project_label_thread_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = write_repo(
                tmp,
                '[project]\nid = "demo"\nname = "Demo App"\n',
                name="notify-default",
            )
            config = sk_config.load_config(repo)
            self.assertEqual(config["notify"], {
                "project_label": "Demo App",
                "telegram_thread_id": None,
                "events": ["needs_user", "error", "unit_done", "user_story_done", "run_done"],
            })
            repo_custom = write_repo(
                tmp,
                '[project]\nid = "demo"\nname = "Demo App"\n\n'
                '[notify]\n'
                'project_label = "Rótulo  Próprio"\n'
                "telegram_thread_id = 77\n"
                'events = ["unit_done", "run_done"]\n',
                name="notify-custom",
            )
            custom = sk_config.load_config(repo_custom)
            self.assertEqual(custom["notify"], {
                "project_label": "Rótulo Próprio",
                "telegram_thread_id": 77,
                "events": ["unit_done", "run_done"],
            })
            blank = write_repo(
                tmp,
                '[project]\nid = "demo"\nname = "Demo App"\n\n'
                '[notify]\nproject_label = "   "\n',
                name="notify-blank",
            )
            self.assertEqual(sk_config.load_config(blank)["notify"]["project_label"], "Demo App")

    def test_notify_section_invalid_keys_and_values_fail_closed(self):
        cases = (
            ("[notify]\ndesconhecido = 1\n", "notify.desconhecido"),
            ("[notify]\nproject_label = 1\n", "notify.project_label"),
            ("[notify]\ntelegram_thread_id = 0\n", "notify.telegram_thread_id"),
            ("[notify]\ntelegram_thread_id = -3\n", "notify.telegram_thread_id"),
            ("[notify]\ntelegram_thread_id = true\n", "notify.telegram_thread_id"),
            ('[notify]\ntelegram_thread_id = "7"\n', "notify.telegram_thread_id"),
            ('[notify]\nevents = "unit_done"\n', "notify.events"),
            ('[notify]\nevents = ["evento_falso"]\n', "notify.events"),
            ('[notify]\nevents = ["unit_done", ""]\n', "notify.events"),
            ('[notify]\nevents = [1]\n', "notify.events"),
            ('notify = "x"\n', "[notify]"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for index, (extra, key) in enumerate(cases):
                with self.subTest(key=key):
                    body = (
                        extra + '[project]\nid = "demo"\nname = "Demo"\n'
                        if extra.startswith("notify = ")
                        else '[project]\nid = "demo"\nname = "Demo"\n' + extra
                    )
                    repo = write_repo(tmp, body, name=f"bad-notify-{index}")
                    with self.assertRaises(sk_config.ConfigError) as caught:
                        sk_config.load_config(repo)
                    self.assertIn(key, str(caught.exception))

    def test_review_mode_default_convergence_and_android_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            regular = write_repo(tmp, '[project]\nid = "demo"\nname = "Demo"\n', name="reg")
            cfg = sk_config.load_config(regular)
            self.assertEqual(cfg["delivery"]["review_mode"], "convergence")
            self.assertFalse(sk_config.has_explicit_review_mode(regular))

            # Repo Android sem review_mode cai automaticamente para budget (D18).
            android_by_plat = write_repo(
                tmp,
                '[project]\nid = "demo"\nname = "Demo"\n\n'
                '[delivery.by_platform]\nandroid = "android_candidate"\n',
                name="and-plat",
            )
            cfg_and = sk_config.load_config(android_by_plat)
            self.assertEqual(cfg_and["delivery"]["review_mode"], "budget")

            android_table = write_repo(
                tmp,
                '[project]\nid = "demo"\nname = "Demo"\n\n'
                '[delivery.android]\ncandidate = ["make cand"]\n',
                name="and-tbl",
            )
            cfg_tbl = sk_config.load_config(android_table)
            self.assertEqual(cfg_tbl["delivery"]["review_mode"], "budget")

            # review_mode = "convergence" explícito permanece "convergence" para o init recusar.
            android_explicit = write_repo(
                tmp,
                '[project]\nid = "demo"\nname = "Demo"\n\n'
                '[delivery]\nreview_mode = "convergence"\n'
                '[delivery.by_platform]\nandroid = "android_candidate"\n',
                name="and-exp",
            )
            cfg_exp = sk_config.load_config(android_explicit)
            self.assertEqual(cfg_exp["delivery"]["review_mode"], "convergence")
            self.assertTrue(sk_config.has_explicit_review_mode(android_explicit))

            # Legado sem review_mode com review_budget > 5 não quebra pelos caps padrão.
            high_budget = write_repo(
                tmp,
                '[project]\nid = "demo"\nname = "Demo"\n\n[delivery]\nreview_budget = 6\n',
                name="high-bud",
            )
            cfg_high = sk_config.load_config(high_budget)
            self.assertEqual(cfg_high["delivery"]["review_hard_cap"], 6)
            self.assertEqual(cfg_high["delivery"]["review_total_cap"], 8)


if __name__ == "__main__":
    unittest.main()
