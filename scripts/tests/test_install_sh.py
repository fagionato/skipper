#!/usr/bin/env python3
"""install.sh: symlinks idempotentes, dry-run, uninstall seguro e HOME temporário."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import hashlib
import os
import shutil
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


def run_install_at(script, home, *args, xdg=None, cwd=None, **extra):
    return subprocess.run(
        ["bash", str(script), *args],
        env=clean_env(home, xdg=xdg, **extra),
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
    )


def run_install(home, *args, xdg=None, cwd=None, **extra):
    return run_install_at(INSTALL, home, *args, xdg=xdg, cwd=cwd, **extra)


def make_checkout(root):
    """Cópia sintética e mínima do checkout para testar o preflight do install.sh."""
    checkout = root / "checkout"
    checkout.mkdir()
    shutil.copy2(INSTALL, checkout / "install.sh")
    shutil.copytree(
        SKILL, checkout / "skill", ignore=shutil.ignore_patterns("__pycache__")
    )
    shutil.copytree(
        REPO / "agents", checkout / "agents", ignore=shutil.ignore_patterns("__pycache__")
    )
    shutil.copytree(
        SCRIPTS,
        checkout / "scripts",
        ignore=shutil.ignore_patterns("__pycache__", "tests"),
    )
    shutil.copytree(
        REPO / "profiles",
        checkout / "profiles",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    return checkout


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
                home / ".gemini" / "config" / "skills" / "skipper",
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
            self.assertIn("existentes=11", second.stdout)
            self.assertIn("criados=0", second.stdout)

            outside = root / "fora.md"
            outside.write_text("# alheio\n", encoding="utf-8")
            foreign_link = home / ".claude" / "agents" / "skipper-outro.md"
            foreign_link.symlink_to(outside)
            regular = home / ".claude" / "agents" / "skipper-meu.md"
            regular.write_text("# arquivo alheio\n", encoding="utf-8")

            removed = run_install(home, "--uninstall")
            self.assertEqual(removed.returncode, 0, removed.stderr + removed.stdout)
            self.assertIn("removidos=11", removed.stdout)
            self.assertFalse((home / ".agents" / "skills" / "skipper").exists())
            self.assertFalse((home / ".claude" / "skills" / "skipper").exists())
            self.assertFalse((home / ".codex" / "skills" / "skipper").exists())
            self.assertFalse((home / ".config" / "opencode" / "skills" / "skipper").exists())
            self.assertFalse((home / ".gemini" / "config" / "skills" / "skipper").exists())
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
            self.assertIn("falhas=0", result.stdout)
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
            self.assertIn("pulados", helped.stdout)
            self.assertIn("1 quando alguma escrita", helped.stdout)
            self.assertNotIn("set -u", helped.stdout)
            bad = run_install(home, "--flag-fantasma")
            self.assertEqual(bad.returncode, 2)
            self.assertEqual(list(home.iterdir()), [])

    def test_write_failure_on_create_update_and_remove_returns_nonzero(self):
        # criar: diretório-pai somente-leitura
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            parent = home / ".claude" / "skills"
            parent.mkdir(parents=True)
            parent.chmod(0o555)
            try:
                result = run_install(home)
            finally:
                parent.chmod(0o755)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            dest = parent / "skipper"
            self.assertFalse(os.path.lexists(dest))
            self.assertNotIn(f"✓ criado: {dest}", result.stdout)
            self.assertIn("falhas=", result.stdout)
            self.assertNotIn("falhas=0", result.stdout)
            self.assertIn("falha ao instalar", result.stderr)

        # atualizar: symlink nosso relativo (canonicaliza para absoluto) em pai somente-leitura
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            parent = home / ".claude" / "skills"
            parent.mkdir(parents=True)
            dest = parent / "skipper"
            relative = os.path.relpath(SKILL.resolve(), parent.resolve())
            dest.symlink_to(relative)
            parent.chmod(0o555)
            try:
                result = run_install(home)
            finally:
                parent.chmod(0o755)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(dest.is_symlink())
            self.assertEqual(os.readlink(dest), relative)
            self.assertEqual(dest.resolve(), SKILL.resolve())
            self.assertNotIn(f"✓ atualizado: {dest}", result.stdout)
            self.assertNotIn("falhas=0", result.stdout)
            self.assertIn("falha ao instalar", result.stderr)

        # remover: symlink nosso em pai somente-leitura
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            installed = run_install(home)
            self.assertEqual(installed.returncode, 0, installed.stderr)
            parent = home / ".codex" / "skills"
            dest = parent / "skipper"
            parent.chmod(0o555)
            try:
                result = run_install(home, "--uninstall")
            finally:
                parent.chmod(0o755)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(dest.is_symlink())
            self.assertEqual(dest.resolve(), SKILL.resolve())
            self.assertNotIn(f"✓ removido: {dest}", result.stdout)
            self.assertNotIn("falhas=0", result.stdout)
            self.assertIn("falha ao remover", result.stderr)

    def test_wrong_targets_inside_repo_are_foreign_for_install_and_uninstall(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            readme = REPO / "README.md"
            skill = home / ".claude" / "skills" / "skipper"
            skill.parent.mkdir(parents=True)
            skill.symlink_to(readme)
            claude_agents = home / ".claude" / "agents"
            claude_agents.mkdir(parents=True)
            known = claude_agents / "skipper-implementador.md"
            known.symlink_to(readme)
            custom = claude_agents / "skipper-custom.md"
            custom.symlink_to(readme)
            opencode_agents = home / ".config" / "opencode" / "agents"
            opencode_agents.mkdir(parents=True)
            wrong_source = opencode_agents / "skipper-revisor.md"
            wrong_source.symlink_to(REPO / "agents" / "opencode" / "skipper-arbitro.md")

            installed = run_install(home)
            self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
            for link in (skill, known, custom, wrong_source):
                with self.subTest(install=link.name):
                    self.assertTrue(link.is_symlink())
            self.assertEqual(skill.resolve(), readme.resolve())
            self.assertEqual(known.resolve(), readme.resolve())
            self.assertEqual(custom.resolve(), readme.resolve())
            self.assertEqual(
                wrong_source.resolve(),
                (REPO / "agents" / "opencode" / "skipper-arbitro.md").resolve(),
            )

            extinct = claude_agents / "skipper-sumido.md"
            extinct.symlink_to(REPO / "agents" / "claude" / "skipper-sumido.md")
            removed = run_install(home, "--uninstall")
            self.assertEqual(removed.returncode, 0, removed.stdout + removed.stderr)
            for link in (skill, known, custom, wrong_source):
                with self.subTest(uninstall=link.name):
                    self.assertTrue(link.is_symlink())
            self.assertEqual(skill.resolve(), readme.resolve())
            self.assertEqual(known.resolve(), readme.resolve())
            self.assertEqual(custom.resolve(), readme.resolve())
            self.assertFalse(os.path.lexists(extinct))
            self.assertFalse((home / ".agents" / "skills" / "skipper").exists())

    def test_race_swap_before_action_is_revalidated_and_victim_preserved(self):
        # Simula escritor concorrente trocando o destino na fronteira do helper:
        # a revalidação vê o destino alheio e pula sem apagar/sobrescrever a vítima.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            wrapper_dir = root / "wrap"
            wrapper_dir.mkdir()
            victim = root / "vitima.txt"
            victim.write_text("vítima intacta\n", encoding="utf-8")
            wrapper = wrapper_dir / "python3"
            wrapper.write_text(
                "#!/bin/sh\n"
                'if [ "${1:-}" = "-" ] && [ "${2:-}" = "install" ] && [ "$3" = "$RACE_DEST" ]; then\n'
                '  if [ "$RACE_KIND" = dir ]; then\n'
                '    mkdir -p "$RACE_DEST"\n'
                '    printf "meu" > "$RACE_DEST/meu.txt"\n'
                "  else\n"
                '    mkdir -p "$(dirname "$RACE_DEST")"\n'
                '    cp "$RACE_VICTIM" "$RACE_DEST"\n'
                "  fi\n"
                "fi\n"
                'if [ "${1:-}" = "-" ] && [ "${2:-}" = "uninstall" ] && [ "$3" = "$RACE_DEST" ]; then\n'
                '  rm -f "$RACE_DEST"\n'
                '  cp "$RACE_VICTIM" "$RACE_DEST"\n'
                "fi\n"
                f'exec "{sys.executable}" "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            path = f"{wrapper_dir}{os.pathsep}{os.environ.get('PATH', '')}"

            dest_file = home / ".claude" / "skills" / "skipper"
            result = run_install(
                home, PATH=path, RACE_DEST=str(dest_file),
                RACE_KIND="file", RACE_VICTIM=str(victim),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(dest_file.is_file())
            self.assertFalse(dest_file.is_symlink())
            self.assertEqual(dest_file.read_text(encoding="utf-8"), "vítima intacta\n")
            self.assertIn("pulado (arquivo/diretório alheio)", result.stdout)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            wrapper_dir = root / "wrap"
            wrapper_dir.mkdir()
            victim = root / "vitima.txt"
            victim.write_text("vítima intacta\n", encoding="utf-8")
            wrapper = wrapper_dir / "python3"
            wrapper.write_text(
                "#!/bin/sh\n"
                'if [ "${1:-}" = "-" ] && [ "${2:-}" = "install" ] && [ "$3" = "$RACE_DEST" ]; then\n'
                '  mkdir -p "$RACE_DEST"\n'
                '  printf "meu" > "$RACE_DEST/meu.txt"\n'
                "fi\n"
                f'exec "{sys.executable}" "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            path = f"{wrapper_dir}{os.pathsep}{os.environ.get('PATH', '')}"
            dest_dir = home / ".claude" / "skills" / "skipper"
            result = run_install(
                home, PATH=path, RACE_DEST=str(dest_dir),
                RACE_KIND="dir", RACE_VICTIM=str(victim),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(dest_dir.is_dir())
            self.assertEqual((dest_dir / "meu.txt").read_text(encoding="utf-8"), "meu")
            self.assertFalse((dest_dir / "skill").exists())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            installed = run_install(home)
            self.assertEqual(installed.returncode, 0, installed.stderr)
            wrapper_dir = root / "wrap"
            wrapper_dir.mkdir()
            victim = root / "vitima.txt"
            victim.write_text("vítima intacta\n", encoding="utf-8")
            wrapper = wrapper_dir / "python3"
            wrapper.write_text(
                "#!/bin/sh\n"
                'if [ "${1:-}" = "-" ] && [ "${2:-}" = "uninstall" ] && [ "$3" = "$RACE_DEST" ]; then\n'
                '  rm -f "$RACE_DEST"\n'
                '  cp "$RACE_VICTIM" "$RACE_DEST"\n'
                "fi\n"
                f'exec "{sys.executable}" "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            path = f"{wrapper_dir}{os.pathsep}{os.environ.get('PATH', '')}"
            dest = home / ".claude" / "skills" / "skipper"
            result = run_install(
                home, "--uninstall", PATH=path,
                RACE_DEST=str(dest), RACE_VICTIM=str(victim),
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(dest.is_file())
            self.assertFalse(dest.is_symlink())
            self.assertEqual(dest.read_text(encoding="utf-8"), "vítima intacta\n")
            self.assertIn("pulado (não é symlink)", result.stdout)

    def test_install_never_uses_force_flags(self):
        text = INSTALL.read_text(encoding="utf-8")
        self.assertNotIn("ln -sfn", text)
        self.assertNotIn("rm -f", text)
        self.assertIn("revalidação", text)
        self.assertIn("janela residual", text.lower())

    def test_ln_and_rm_shims_at_action_boundary_preserve_victims(self):
        real_ln = shutil.which("ln")
        real_rm = shutil.which("rm")
        self.assertTrue(real_ln and real_rm)

        def shim_dir(root, name, body):
            directory = root / "shim"
            directory.mkdir(exist_ok=True)
            script = directory / name
            script.write_text("#!/bin/sh\n" + body + f'exec "{real_ln if name == "ln" else real_rm}" "$@"\n', encoding="utf-8")
            script.chmod(0o755)
            return directory

        # ln shim troca destino por arquivo-vítima: ln -s sem -f falha e preserva
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            victim = root / "vitima.txt"
            victim.write_text("vítima\n", encoding="utf-8")
            dest = home / ".claude" / "skills" / "skipper"
            shim = shim_dir(
                root, "ln",
                'if [ "$1" = "-s" ] && [ "$3" = "$RACE_DEST" ]; then\n'
                '  mkdir -p "$(dirname "$RACE_DEST")"\n'
                '  cp "$RACE_VICTIM" "$RACE_DEST"\n'
                "fi\n",
            )
            path = f"{shim}{os.pathsep}{os.environ.get('PATH', '')}"
            result = run_install(
                home, PATH=path, RACE_DEST=str(dest), RACE_VICTIM=str(victim)
            )
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(dest.is_file())
            self.assertFalse(dest.is_symlink())
            self.assertEqual(dest.read_text(encoding="utf-8"), "vítima\n")
            self.assertNotIn(f"✓ criado: {dest}", result.stdout)
            self.assertIn(f"falha ao instalar {dest}", result.stderr)

        # ln shim troca destino por diretório: link aninhado é removido e falha
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            dest = home / ".claude" / "skills" / "skipper"
            shim = shim_dir(
                root, "ln",
                'if [ "$1" = "-s" ] && [ "$3" = "$RACE_DEST" ]; then\n'
                '  mkdir -p "$RACE_DEST"\n'
                '  printf "meu" > "$RACE_DEST/meu.txt"\n'
                "fi\n",
            )
            path = f"{shim}{os.pathsep}{os.environ.get('PATH', '')}"
            result = run_install(home, PATH=path, RACE_DEST=str(dest))
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(dest.is_dir())
            self.assertEqual((dest / "meu.txt").read_text(encoding="utf-8"), "meu")
            self.assertFalse((dest / "skill").exists())
            self.assertNotIn(f"✓ criado: {dest}", result.stdout)
            self.assertIn("destino virou diretório", result.stderr)

        # rm shim troca destino por arquivo-vítima na remoção: preservado, falha
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            installed = run_install(home)
            self.assertEqual(installed.returncode, 0, installed.stderr)
            victim = root / "vitima.txt"
            victim.write_text("vítima\n", encoding="utf-8")
            dest = home / ".claude" / "skills" / "skipper"
            shim = shim_dir(
                root, "rm",
                'case "${1:-}" in\n'
                '  "$RACE_DEST".skipper-rm-*|"$RACE_DEST") cp "$RACE_VICTIM" "$RACE_DEST" ;;\n'
                "esac\n",
            )
            path = f"{shim}{os.pathsep}{os.environ.get('PATH', '')}"
            result = run_install(
                home, "--uninstall", PATH=path,
                RACE_DEST=str(dest), RACE_VICTIM=str(victim),
            )
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(dest.is_file())
            self.assertFalse(dest.is_symlink())
            self.assertEqual(dest.read_text(encoding="utf-8"), "vítima\n")
            self.assertNotIn(f"✓ removido: {dest}", result.stdout)
            self.assertIn(f"falha ao remover {dest}", result.stderr)

    def test_xdg_relative_falls_back_to_home_config_and_muse_tilde_expands(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            cwd = root / "cwd"
            cwd.mkdir()
            result = run_install(
                home, cwd=cwd, XDG_CONFIG_HOME="relcfg",
                SKIPPER_MUSE_SKILLS_DIR="~/muse-skills",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(
                (home / ".config" / "opencode" / "skills" / "skipper").resolve(),
                SKILL.resolve(),
            )
            self.assertEqual(
                (home / ".config" / "opencode" / "agents" / "skipper-revisor.md").resolve(),
                (REPO / "agents" / "opencode" / "skipper-revisor.md").resolve(),
            )
            self.assertEqual(
                (home / "muse-skills" / "skipper").resolve(), SKILL.resolve()
            )
            self.assertFalse((cwd / "relcfg").exists())
            self.assertFalse((cwd / "~").exists())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            cwd = root / "cwd"
            cwd.mkdir()
            result = run_install(
                home, cwd=cwd, SKIPPER_MUSE_SKILLS_DIR="muse-relativo",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("deve ser absoluto após expandir ~", result.stdout)
            self.assertFalse((cwd / "muse-relativo").exists())
            self.assertFalse((home / "muse-relativo").exists())
            self.assertFalse((home / ".config" / "muse-relativo").exists())

    def test_install_sh_invoked_through_symlink_resolves_real_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            alias_dir = root / "bin"
            alias_dir.mkdir()
            alias = alias_dir / "install-link.sh"
            alias.symlink_to(INSTALL)
            result = subprocess.run(
                ["bash", str(alias)],
                env=clean_env(home),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(
                (home / ".claude" / "skills" / "skipper").resolve(), SKILL.resolve()
            )
            self.assertEqual(
                (home / ".claude" / "agents" / "skipper-revisor.md").resolve(),
                (REPO / "agents" / "claude" / "skipper-revisor.md").resolve(),
            )

    def test_preflight_python_failure_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            checkout = make_checkout(root)
            wrapper_dir = root / "shim"
            wrapper_dir.mkdir()
            wrapper = wrapper_dir / "python3"
            wrapper.write_text(
                "#!/bin/sh\n"
                'if [ "${1:-}" = "-B" ] && [ "${2:-}" = "-" ]; then\n'
                '  echo "preflight simulado falhou" >&2\n'
                "  exit 7\n"
                "fi\n"
                f'exec "{sys.executable}" "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
            path = f"{wrapper_dir}{os.pathsep}{os.environ.get('PATH', '')}"
            result = run_install_at(checkout / "install.sh", home, PATH=path)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("preflight python3 saiu 7", result.stderr)
            self.assertEqual(list(home.iterdir()), [])

    def test_uninstall_works_without_skill_md_and_install_requires_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            checkout = make_checkout(root)
            script = checkout / "install.sh"
            installed = run_install_at(script, home)
            self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
            skill_link = home / ".claude" / "skills" / "skipper"
            self.assertTrue(skill_link.is_symlink())
            (checkout / "skill" / "SKILL.md").unlink()
            blocked = run_install_at(script, home)
            self.assertNotEqual(blocked.returncode, 0, blocked.stdout + blocked.stderr)
            self.assertIn("SKILL.md ausente", blocked.stderr)
            removed = run_install_at(script, home, "--uninstall")
            self.assertEqual(removed.returncode, 0, removed.stdout + removed.stderr)
            self.assertFalse(os.path.lexists(skill_link))
            self.assertFalse(os.path.lexists(home / ".agents" / "skills" / "skipper"))

    def test_preflight_requires_python_files_in_parsers_and_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            checkout = make_checkout(root)
            scripts = checkout / "scripts"
            for directory in ("queue_parsers", "delivery_profiles"):
                for path in (scripts / directory).glob("*.py"):
                    path.unlink()
            result = run_install_at(checkout / "install.sh", home)
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("queue_parsers/*.py", result.stderr)
            self.assertIn("delivery_profiles/*.py", result.stderr)
            self.assertEqual(list(home.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
