#!/usr/bin/env python3
"""install.sh: symlinks idempotentes, dry-run, uninstall seguro e HOME temporário."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent
INSTALL = REPO / "install.sh"
SKILL = REPO / "skill"


def clean_env(home, *, xdg=None, **extra):
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("HOME", "XDG_CONFIG_HOME")
        and not key.startswith(("SKIPPER_", "ACHEI_", "MUSE_", "DSH_"))
    }
    env["HOME"] = str(home)
    if xdg is not None:
        env["XDG_CONFIG_HOME"] = str(xdg)
    env.update({key: str(value) for key, value in extra.items()})
    return env


def run_install(home, *args, xdg=None, **extra):
    return subprocess.run(
        ["bash", str(INSTALL), *args],
        env=clean_env(home, xdg=xdg, **extra),
        capture_output=True,
        text=True,
    )


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class InstallTests(unittest.TestCase):
    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            xdg = root / "xdg"
            xdg.mkdir()
            result = run_install(home, "--dry-run", xdg=xdg)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertIn("[dry-run] criaria symlink:", result.stdout)
            self.assertIn(".agents/skills/skipper", result.stdout)
            self.assertIn("Muse: diretório de skills não confirmado", result.stdout)
            self.assertEqual(list(home.iterdir()), [])
            self.assertEqual(list(xdg.iterdir()), [])

    def test_install_creates_skill_and_agent_symlinks_and_respects_xdg(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            xdg = root / "xdg"
            result = run_install(home, xdg=xdg)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            skill_target = SKILL.resolve()
            for link in (
                home / ".agents" / "skills" / "skipper",
                home / ".claude" / "skills" / "skipper",
                home / ".codex" / "skills" / "skipper",
                xdg / "opencode" / "skills" / "skipper",
            ):
                with self.subTest(link=link):
                    self.assertTrue(link.is_symlink())
                    self.assertEqual(link.resolve(), skill_target)
            for harness, dest_dir in (
                ("claude", home / ".claude" / "agents"),
                ("opencode", xdg / "opencode" / "agents"),
            ):
                sources = sorted((REPO / "agents" / harness).glob("skipper-*.md"))
                self.assertTrue(sources)
                for source in sources:
                    dest = dest_dir / source.name
                    with self.subTest(dest=dest):
                        self.assertTrue(dest.is_symlink())
                        self.assertEqual(dest.resolve(), source.resolve())
                        self.assertEqual(sha256(dest), sha256(source))
            self.assertFalse((home / ".config" / "opencode").exists())

    def test_install_is_idempotent_and_uninstall_removes_only_our_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            first = run_install(home)
            self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
            second = run_install(home)
            self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
            self.assertIn("existentes=10", second.stdout)
            self.assertIn("criados=0", second.stdout)

            outside = root / "fora.md"
            outside.write_text("# alheio\n", encoding="utf-8")
            foreign_link = home / ".claude" / "agents" / "skipper-outro.md"
            foreign_link.symlink_to(outside)
            regular = home / ".claude" / "agents" / "skipper-meu.md"
            regular.write_text("# arquivo alheio\n", encoding="utf-8")

            removed = run_install(home, "--uninstall")
            self.assertEqual(removed.returncode, 0, removed.stderr + removed.stdout)
            self.assertIn("removidos=10", removed.stdout)
            self.assertFalse((home / ".agents" / "skills" / "skipper").exists())
            self.assertFalse((home / ".claude" / "skills" / "skipper").exists())
            self.assertFalse((home / ".codex" / "skills" / "skipper").exists())
            self.assertFalse((home / ".config" / "opencode" / "skills" / "skipper").exists())
            for agent in (REPO / "agents" / "claude").glob("skipper-*.md"):
                self.assertFalse((home / ".claude" / "agents" / agent.name).exists())
            for agent in (REPO / "agents" / "opencode").glob("skipper-*.md"):
                self.assertFalse(
                    (home / ".config" / "opencode" / "agents" / agent.name).exists()
                )
            self.assertTrue(foreign_link.is_symlink())
            self.assertEqual(foreign_link.resolve(), outside.resolve())
            self.assertTrue(regular.is_file())
            self.assertEqual(regular.read_text(encoding="utf-8"), "# arquivo alheio\n")

    def test_install_skips_foreign_file_and_symlink_and_uninstall_keeps_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            foreign_dir = home / ".claude" / "skills" / "skipper"
            foreign_dir.mkdir(parents=True)
            (foreign_dir / "meu.txt").write_text("alheio\n", encoding="utf-8")
            external_skill = root / "outro" / "skill"
            external_skill.mkdir(parents=True)
            codex_link = home / ".codex" / "skills" / "skipper"
            codex_link.parent.mkdir(parents=True)
            codex_link.symlink_to(external_skill)

            result = run_install(home)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertIn("pulado (arquivo/diretório alheio)", result.stdout)
            self.assertIn("pulado (symlink alheio)", result.stdout)
            self.assertTrue(foreign_dir.is_dir())
            self.assertFalse(foreign_dir.is_symlink())
            self.assertEqual((foreign_dir / "meu.txt").read_text(encoding="utf-8"), "alheio\n")
            self.assertTrue(codex_link.is_symlink())
            self.assertEqual(codex_link.resolve(), external_skill.resolve())
            # Os demais alvos foram instalados normalmente.
            self.assertEqual(
                (home / ".agents" / "skills" / "skipper").resolve(), SKILL.resolve()
            )

            removed = run_install(home, "--uninstall")
            self.assertEqual(removed.returncode, 0, removed.stderr + removed.stdout)
            self.assertTrue((foreign_dir / "meu.txt").is_file())
            self.assertTrue(codex_link.is_symlink())
            self.assertEqual(codex_link.resolve(), external_skill.resolve())
            self.assertFalse((home / ".agents" / "skills" / "skipper").exists())

    def test_optional_muse_and_dsh_require_confirmed_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            muse_dir = root / "muse-skills"
            dsh_dir = root / "dsh-skills"
            installed = run_install(
                home,
                SKIPPER_MUSE_SKILLS_DIR=muse_dir,
                SKIPPER_DSH_SKILLS_DIR=dsh_dir,
            )
            self.assertEqual(installed.returncode, 0, installed.stderr + installed.stdout)
            self.assertEqual((muse_dir / "skipper").resolve(), SKILL.resolve())
            self.assertEqual((dsh_dir / "skipper").resolve(), SKILL.resolve())
            removed = run_install(
                home,
                "--uninstall",
                SKIPPER_MUSE_SKILLS_DIR=muse_dir,
                SKIPPER_DSH_SKILLS_DIR=dsh_dir,
            )
            self.assertEqual(removed.returncode, 0, removed.stderr + removed.stdout)
            self.assertFalse(os.path.lexists(muse_dir / "skipper"))
            self.assertFalse(os.path.lexists(dsh_dir / "skipper"))

    def test_skill_md_realpath_resolves_skipper_dir_through_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            result = run_install(home)
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            installed_skill_md = home / ".claude" / "skills" / "skipper" / "SKILL.md"
            snippet = (
                "import os,sys; "
                "print(os.path.dirname(os.path.realpath(sys.argv[1])))"
            )
            proc = subprocess.run(
                [sys.executable, "-c", snippet, str(installed_skill_md)],
                capture_output=True,
                text=True,
                env=clean_env(home),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            skill_dir = Path(proc.stdout.strip())
            self.assertEqual(skill_dir, SKILL.resolve())
            self.assertEqual(skill_dir.parent, REPO.resolve())

    def test_help_and_unknown_argument(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()
            helped = run_install(home, "--help")
            self.assertEqual(helped.returncode, 0)
            self.assertIn("--dry-run", helped.stdout)
            self.assertIn("--uninstall", helped.stdout)
            self.assertNotIn("set -u", helped.stdout)
            bad = run_install(home, "--flag-fantasma")
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(list(home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
