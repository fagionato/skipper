#!/usr/bin/env python3
"""Toolchain Android no sandbox do runner OpenCode (achados r1/r2 de acesso Android)."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import sys
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from unittest import mock
from pathlib import Path

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent
REFERENCES = TESTS / "fixtures" / "references"
RUNBOOK = REFERENCES / "runbook-execucao.md"
LAUNCHERS = (
    REFERENCES / "handoff-templates.md",
    REFERENCES / "runner-opencode.md",
    REFERENCES / "harness-claude.md",
    REFERENCES / "harness-codex.md",
)
REQUIRED_ARGS = (
    "--allow-ro",
    "--allow-rw",
    "--env ANDROID_HOME",
    "--env ANDROID_SDK_ROOT",
    "--env JAVA_HOME",
    "--env ANDROID_AVD_HOME",
    "--env GRADLE_USER_HOME",
    "--env GRADLE_OPTS",
)

sys.path.insert(0, str(SCRIPTS))
import sk_opencode_runner


def canonical_seed_block():
    """Bloco bash da fixture congelada; reapontar para references/ na S3.

    Executa o texto da fixture sintética mínima (o bloco de semeadura continua sendo exercitado
    de verdade sob bash + set -e).
    """
    text = RUNBOOK.read_text(encoding="utf-8")
    blocks = re.findall(r"(?ms)^([ \t]*)```bash[ \t]*\n(.*?)^\1```", text)
    candidates = [textwrap.dedent(body) for _, body in blocks if "_journal_ok=0" in body]
    if len(candidates) != 1:
        raise AssertionError(
            f"esperava um único bloco bash de semeadura em {RUNBOOK.name}, encontrei {len(candidates)}"
        )
    return candidates[0]


class AndroidRunnerInstructionsTests(unittest.TestCase):
    def read(self, path):
        return " ".join(path.read_text(encoding="utf-8").split())

    def read_code(self, path):
        """Runbook sem linhas de comentário: prova que o comando existe de fato, não comentado."""
        lines = [line for line in path.read_text(encoding="utf-8").splitlines()
                 if not line.lstrip().startswith(("#", ": #"))]
        return " ".join(" ".join(lines).split())

    def test_runbook_has_the_canonical_android_sandbox_recipe(self):
        text = self.read(RUNBOOK)
        code = self.read_code(RUNBOOK)
        for token in (
            *REQUIRED_ARGS,
            'ANDROID_HOME="${ANDROID_HOME:-$HOME/Library/Android/sdk}"',
            'ANDROID_SDK_ROOT="${ANDROID_SDK_ROOT:-$ANDROID_HOME}"',
            "openjdk@21/libexec/openjdk.jdk/Contents/Home",
            'ANDROID_AVD_HOME="${ANDROID_AVD_HOME:-$HOME/.android/avd}"',
            'GRADLE_USER_HOME="$(dirname "$WT")/.gradle-$(basename "$WT")"',
            'export GRADLE_OPTS="-Dmaven.repo.local=\\"$GRADLE_USER_HOME/m2\\" ${GRADLE_OPTS:-}"',
            "toolchain Android ausente",
            "só nesta unidade Android",
            "sem segredos",
            "pare e reporte",
            'mkdir -p "$GRADLE_USER_HOME/caches/journal-1"',
            '[ ! -e "$GRADLE_USER_HOME/caches/modules-2" ]',
            'cp -c -R "$HOME/.gradle/caches/modules-2" "$GRADLE_USER_HOME/caches/modules-2"',
            '{ rm -rf "$GRADLE_USER_HOME/caches/modules-2"; cp -R "$HOME/.gradle/caches/modules-2" "$GRADLE_USER_HOME/caches/modules-2"; }',
            'cp -c "$HOME/.gradle/caches/journal-1/file-access.bin" "$GRADLE_USER_HOME/caches/journal-1/file-access.bin"',
            'cp "$HOME/.gradle/caches/journal-1/file-access.bin" "$GRADLE_USER_HOME/caches/journal-1/file-access.bin"',
            'cp -c "$HOME/.gradle/caches/journal-1/file-access.properties" "$GRADLE_USER_HOME/caches/journal-1/file-access.properties"',
            'cp "$HOME/.gradle/caches/journal-1/file-access.properties" "$GRADLE_USER_HOME/caches/journal-1/file-access.properties"',
            '[ -f "$HOME/.gradle/caches/journal-1/file-access.bin" ]',
            '[ -f "$HOME/.gradle/caches/journal-1/file-access.properties" ]',
            '[ ! -e "$GRADLE_USER_HOME/caches/journal-1/file-access.bin" ]',
            '[ ! -e "$GRADLE_USER_HOME/caches/journal-1/file-access.properties" ]',
            '[ "$_journal_ok" = 1 ]',
            "_journal_ok=1",
            '[ -d "$HOME/.gradle/caches/modules-2" ]',
            'falha ao copiar journal-1/file-access.bin para o cache isolado; modules-2 não será semeado" >&2; _journal_ok=0;',
            'falha ao copiar journal-1/file-access.properties para o cache isolado; modules-2 não será semeado" >&2; _journal_ok=0;',
            "falha ao copiar journal-1/file-access.bin",
            "falha ao copiar modules-2 para o cache isolado",
            'cp -R "$HOME/.gradle/caches/modules-2" "$GRADLE_USER_HOME/caches/modules-2"; } || { rm -rf "$GRADLE_USER_HOME/caches/modules-2"; echo "aviso: falha ao copiar modules-2 para o cache isolado',
            'echo "aviso: cache padrão modules-2 ausente; semeadura de modules-2 pulada" >&2',
            "find \"$GRADLE_USER_HOME/caches/modules-2\" -name '*.lock' -delete",
        ):
            with self.subTest(token=token):
                self.assertIn(token, code)
        self.assertNotIn('GRADLE_USER_HOME="${GRADLE_USER_HOME:-$HOME/.gradle}"', text)
        for prose in ("HTTP 429", "Maven Central", "EXDEV",
                      "evita copiar para dentro do destino parcial",
                      "semear modules-2 sem journal faria o Gradle descartar o cache"):
            with self.subTest(prose=prose):
                self.assertIn(prose, text)
        for partial in ("rm -f \"$GRADLE_USER_HOME/caches/journal-1/file-access.bin\"",
                        "rm -f \"$GRADLE_USER_HOME/caches/journal-1/file-access.properties\""):
            with self.subTest(partial=partial):
                self.assertIn(partial, code)
        # Ordem no bloco executável (não no comentário): mkdir do cache < journal < lançamento.
        # O GRADLE_OPTS referencia $GRADLE_USER_HOME: o export vem depois do cache isolado.
        self.assertLess(
            code.index('GRADLE_USER_HOME="$(dirname "$WT")/.gradle-$(basename "$WT")"'),
            code.index('export GRADLE_OPTS="-Dmaven.repo.local=\\"$GRADLE_USER_HOME/m2\\" ${GRADLE_OPTS:-}"'),
        )
        self.assertLess(
            code.index('mkdir -p "$GRADLE_USER_HOME"'),
            code.index('mkdir -p "$GRADLE_USER_HOME/caches/journal-1"'),
        )
        self.assertLess(
            code.index('mkdir -p "$GRADLE_USER_HOME/caches/journal-1"'),
            code.index('--allow-rw "$GRADLE_USER_HOME"'),
        )
        # O journal é tratado fora do `if` de modules-2 (achado major da rodada 1).
        self.assertLess(
            code.index('[ -f "$HOME/.gradle/caches/journal-1/file-access.bin" ]'),
            code.index('[ "$_journal_ok" = 1 ]'),
        )
        # Os *.lock são removidos DEPOIS das duas formas de cópia dos módulos.
        lock_delete = code.index(
            "find \"$GRADLE_USER_HOME/caches/modules-2\" -name '*.lock' -delete")
        self.assertLess(
            code.index('cp -c -R "$HOME/.gradle/caches/modules-2"'),
            lock_delete,
        )
        self.assertLess(code.index("{ rm -rf \"$GRADLE_USER_HOME/caches/modules-2\""), lock_delete)
        # O estado do journal é armado antes da guarda e o mkdir precede o primeiro cp do journal.
        self.assertLess(code.index("_journal_ok=0"), code.index("_journal_ok=1"))
        self.assertLess(code.index("_journal_ok=1"), code.index('[ "$_journal_ok" = 1 ]'))
        self.assertLess(
            code.index('mkdir -p "$GRADLE_USER_HOME/caches/journal-1"'),
            code.index('cp -c "$HOME/.gradle/caches/journal-1/file-access.bin"'),
        )
        # A guarda de origem precede a cópia de modules-2.
        self.assertLess(
            code.index('[ -d "$HOME/.gradle/caches/modules-2" ]'),
            code.index('cp -c -R "$HOME/.gradle/caches/modules-2"'),
        )
        # O rm -rf do ramo de falha de modules-2 vem depois do cp -R de fallback.
        fallback_cp = 'cp -R "$HOME/.gradle/caches/modules-2" "$GRADLE_USER_HOME/caches/modules-2"'
        self.assertLess(
            code.index(fallback_cp),
            code.index('rm -rf "$GRADLE_USER_HOME/caches/modules-2"', code.index(fallback_cp)),
        )

    def test_every_runner_launcher_repeats_the_android_access_requirements(self):
        # Sem comentários: o requisito tem de aparecer em texto executável de cada launcher.
        for path in LAUNCHERS:
            text = self.read_code(path)
            for token in (*REQUIRED_ARGS, "runbook-execucao.md", "android"):
                with self.subTest(file=path.name, token=token):
                    self.assertIn(token, text)

    def test_generated_sandbox_profile_allows_avd_and_isolated_gradle_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            worktree = home / "Dev.local/Demo-worktrees/run/worktree"
            common, sdk = worktree / "common", home / "Library/Android/sdk"
            jdk_target, jdk_alias = root / "jdk-cellar", root / "jdk-anterior-opt"
            avd_target, avd_alias = root / "avd-real", root / "avd-alias"
            isolated = home / "Dev.local/Demo-worktrees/run/.gradle-worktree"
            global_gradle = home / ".gradle"
            for path in (home, worktree, common, sdk, jdk_target, avd_target, isolated,
                         global_gradle):
                path.mkdir(parents=True)
            jdk_alias.symlink_to(jdk_target, target_is_directory=True)
            avd_alias.symlink_to(avd_target, target_is_directory=True)
            with mock.patch.dict(os.environ, {"SKIPPER_EXEC_ROOT": str(root / "runs")}):
                profile = sk_opencode_runner.sandbox_profile(
                    worktree, common, rw=(avd_alias, isolated), ro=(sdk, jdk_alias), home=home
                )
            lines = profile.splitlines()
            read_write = next(
                line for line in lines
                if line.startswith("(allow file-read-data file-write* (subpath ")
            )
            read_only = next(
                line for line in lines
                if line.startswith("(allow file-read-data (subpath ")
            )
            self.assertIn(f'(subpath "{avd_alias}")', read_write)
            self.assertIn(f'(subpath "{avd_target}")', read_write)
            self.assertIn(f'(subpath "{isolated}")', read_write)
            for path in (sdk, jdk_alias, jdk_target):
                self.assertIn(f'(subpath "{path}")', read_only)
                self.assertNotIn(f'(subpath "{path}")', read_write)
            self.assertIn(
                f'(deny file-write* (subpath "{sdk}") (subpath "{jdk_alias}") '
                f'(subpath "{jdk_target}"))',
                profile,
            )
            self.assertNotIn(f'(subpath "{global_gradle}")', profile)
            self.assertIn(f'(deny file-read-data file-write* (subpath "{home}"))', profile)

    def test_symlink_cache_is_refused_before_alias_expansion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = root / "US-001"
            wt.mkdir()
            global_cache = root / "global-gradle"
            global_cache.mkdir()
            cache = root / ".gradle-US-001"
            cache.symlink_to(global_cache, target_is_directory=True)
            with mock.patch.dict(os.environ, {"GRADLE_USER_HOME": str(cache)}):
                with self.assertRaises(sk_opencode_runner.Usage):
                    sk_opencode_runner.validate_android_cache(wt, [cache], ["GRADLE_USER_HOME"])
            # Omitting --env does not let the same cache grant bypass validation.
            with mock.patch.dict(os.environ, {"SKIPPER_EXEC_ROOT": str(root / "runs")}):
                with self.assertRaises(sk_opencode_runner.Usage):
                    sk_opencode_runner.sandbox_profile(wt, wt / ".git", rw=[cache])
            self.assertEqual(list(global_cache.iterdir()), [])

    def test_expected_android_cache_is_the_sibling_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp).resolve() / "run" / "US-001"
            wt.mkdir(parents=True)
            self.assertEqual(
                sk_opencode_runner.expected_android_cache(wt),
                wt.parent / ".gradle-US-001",
            )

    def test_own_real_gradle_directory_is_accepted_but_arbitrary_location_is_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt, cache = root / "US-001", root / ".gradle-US-001"
            wt.mkdir()
            cache.mkdir()
            with mock.patch.dict(os.environ, {"GRADLE_USER_HOME": str(cache)}):
                sk_opencode_runner.validate_android_cache(wt, [cache], ["GRADLE_USER_HOME"])
            with mock.patch.dict(os.environ, {"GRADLE_USER_HOME": str(root / "another-cache")}):
                with self.assertRaises(sk_opencode_runner.Usage):
                    sk_opencode_runner.validate_android_cache(wt, [root / "another-cache"], ["GRADLE_USER_HOME"])


class AndroidSeedBlockBehaviourTests(unittest.TestCase):
    """Executa o bloco de semeadura da fixture como o lançamento faz (bash + set -e)."""

    def setUp(self):
        self.block = canonical_seed_block()

    def scaffold(self, tmp):
        """Réplica mínima do cache padrão + worktree da unidade, longe do cache real."""
        root = Path(tmp).resolve()
        home = root / "home"
        standard = home / ".gradle/caches"
        journal = standard / "journal-1"
        journal.mkdir(parents=True)
        (journal / "file-access.bin").write_bytes(b"journal-bin")
        (journal / "file-access.properties").write_text("journal-properties\n")
        modules = standard / "modules-2"
        (modules / "group/artifact").mkdir(parents=True)
        (modules / "group/artifact/a.jar").write_text("jar\n")
        (modules / "group/artifact/a.lock").write_text("lock\n")
        wt = root / "run/US-001"
        wt.mkdir(parents=True)
        android, jdk = root / "toolchain/android", root / "toolchain/jdk"
        android.mkdir(parents=True)
        jdk.mkdir()
        # O bloco deriva o cache isolado do WT: irmão .gradle-US-001.
        cache = wt.parent / ".gradle-US-001"
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "TMPDIR": os.environ.get("TMPDIR", str(root)),
            "WT": str(wt),
            "ANDROID_HOME": str(android),
            "ANDROID_SDK_ROOT": str(android),
            "JAVA_HOME": str(jdk),
            "ANDROID_AVD_HOME": str(root / "avd"),
        }
        return modules, cache, env

    def run_block(self, env, runs=1):
        """Sobe o bloco sob `set -e` (o contexto do lançamento), N vezes no MESMO shell."""
        return subprocess.run(
            ["/bin/bash", "-c", "set -e\n" + self.block * runs],
            env=env, capture_output=True, text=True,
        )

    def test_failed_modules_copy_warns_and_never_aborts_the_launch(self):
        with tempfile.TemporaryDirectory() as tmp:
            modules, cache, env = self.scaffold(tmp)
            # Cópia de modules-2 falha nos dois métodos (clonefile e cp -R): cache ilegível.
            try:
                modules.chmod(0o000)
                result = self.run_block(env)
            finally:
                modules.chmod(0o755)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(
                "aviso: falha ao copiar modules-2 para o cache isolado", result.stderr)
            # O `find` não pode ser executado sobre o caminho que o ramo de falha removeu.
            self.assertNotIn("find:", result.stderr)
            self.assertFalse((cache / "caches/modules-2").exists())
            self.assertTrue((modules / "group/artifact/a.lock").exists())

    def test_two_runs_in_one_shell_seed_once_and_never_recopy(self):
        with tempfile.TemporaryDirectory() as tmp:
            modules, cache, env = self.scaffold(tmp)
            seeded = cache / "caches/modules-2"
            first = self.run_block(env)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(first.stderr, "")
            self.assertTrue((seeded / "group/artifact/a.jar").exists())
            self.assertEqual(list(seeded.rglob("*.lock")), [])
            self.assertTrue((modules / "group/artifact/a.lock").exists())
            # Sentinela: se a 2ª execução recopiasse, o ramo de falha (`rm -rf` do destino)
            # ou uma cópia aninhada a apagariam/ignorariam.
            (seeded / "sentinela-do-teste").write_text("não recopiar\n")
            second = self.run_block(env, runs=2)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertEqual(second.stderr, "")
            self.assertTrue((seeded / "sentinela-do-teste").exists())
            self.assertFalse((seeded / "modules-2").exists())
            self.assertEqual(list(seeded.rglob("*.lock")), [])


if __name__ == "__main__":
    unittest.main()
