#!/usr/bin/env python3
"""Seção `[queue]`, defaults e `--config` explícito do adaptador."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sk_config
from queue_helpers import FIXTURES, SCRIPTS, write_file


class QueueConfigTests(unittest.TestCase):
    def test_queue_section_defaults_and_fixture_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            write_file(repo / ".skipper.toml", '[project]\nid = "demo"\n')
            loaded = sk_config.load_config(repo)
            self.assertEqual(
                loaded["queue"],
                {
                    "parser": "",
                    "ref": "origin/main",
                    "options": {},
                    "on_done": "",
                    "on_done_sections": {},
                    "on_done_edit": {},
                },
            )
        for parser in ("stories_md", "backlog_dir", "cc_plan"):
            with self.subTest(parser=parser):
                loaded = sk_config.load_config(FIXTURES / parser)
                self.assertEqual(loaded["queue"]["parser"], parser)
                self.assertIn("options", loaded["queue"])
                self.assertTrue(loaded["queue"]["options"])

    def test_explicit_config_path_loads_outside_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = Path(tmp) / "adapter.skipper.toml"
            adapter.write_text(
                '[project]\nid = "demo"\nname = "Demo Externo"\n\n'
                '[paths]\nstate_root = "runs-rel"\n\n'
                '[queue]\nparser = "backlog_dir"\nref = "origin/main"\n\n'
                '[queue.options]\nroot = "docs/product/backlog"\n',
                encoding="utf-8",
            )
            repo = Path(tmp) / "repo"
            repo.mkdir()
            loaded = sk_config.load_config(repo, config=adapter)
            self.assertEqual(loaded["project"]["id"], "demo")
            self.assertEqual(loaded["queue"]["parser"], "backlog_dir")
            self.assertEqual(
                loaded["paths"]["state_root"], str((adapter.parent / "runs-rel").resolve())
            )
            self.assertEqual(
                sk_config.try_load(repo, config=adapter)["project"]["name"],
                "Demo Externo",
            )
            self.assertEqual(sk_config.find_config(repo, config=adapter), adapter.resolve())
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(SCRIPTS / "sk_config.py"),
                    "--repo",
                    str(repo),
                    "--config",
                    str(adapter),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                json.loads(proc.stdout)["queue"]["parser"], "backlog_dir"
            )

    def test_missing_explicit_config_is_an_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            missing = Path(tmp) / "missing.toml"
            with self.assertRaises(sk_config.ConfigError) as caught:
                sk_config.load_config(repo, config=missing)
            self.assertIn("adaptador", str(caught.exception))
            with self.assertRaises(sk_config.ConfigError):
                sk_config.try_load(repo, config=missing)

    def test_invalid_queue_section_cites_keys(self):
        cases = (
            ('[queue]\nparser = 1\n', "queue.parser"),
            ('[queue]\nref = 1\n', "queue.ref"),
            ('[queue]\noptions = "x"\n', "queue.options"),
            ('[queue]\non_done = 1\n', "queue.on_done"),
            ('queue = "x"\n', "[queue]"),
        )
        for index, (extra, needle) in enumerate(cases):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp) / f"repo-{index}"
                toml = (
                    extra + '[project]\nid = "demo"\n'
                    if extra.startswith("queue =")
                    else f'[project]\nid = "demo"\n{extra}'
                )
                write_file(repo / ".skipper.toml", toml)
                with self.assertRaises(sk_config.ConfigError) as caught:
                    sk_config.load_config(repo)
                self.assertIn(needle, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
