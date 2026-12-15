#!/usr/bin/env python3
"""Adaptador `.skipper.toml`, raiz dos runs e persistência de `project` no estado."""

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
                    "--canonical", str(canonical), "--orchestrator-session", "ses",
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
                    "--canonical", str(bare), "--orchestrator-session", "ses",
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


if __name__ == "__main__":
    unittest.main()
