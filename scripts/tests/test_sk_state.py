#!/usr/bin/env python3
"""Runtime copiado pelo `arm`, base de worktrees e plataforma/paths da fila do `sk_state.py`."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_state
import sk_unit

SCRIPTS = Path(__file__).resolve().parents[1]


def run(*cmd, cwd=None, env=None):
    return subprocess.run(
        [str(part) for part in cmd], cwd=cwd, env=env, capture_output=True, text=True
    )


def sk_state_script(*args):
    return run(sys.executable, "-B", SCRIPTS / "sk_state.py", *args)


class RuntimeCopyTests(unittest.TestCase):
    def test_arm_copia_runtime_que_importa_sozinho(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            (run_dir / "state.json").write_text(json.dumps({
                "schema": 1, "run_id": run_dir.name, "status": "running",
                "orchestrator": {"harness": "claude", "session_id": "ses_local"},
            }), encoding="utf-8")
            arm = sk_state_script("arm", "--run", run_dir,
                                  "--cron-id", "cron-1", "--session", "ses_local")
            self.assertEqual(arm.returncode, 0, arm.stderr)

            runtime = run_dir / "runtime"
            self.assertIn("sk_queue_stories.py", sk_state.RUNTIME_FILES)
            self.assertIn("sk_handoff.py", sk_state.RUNTIME_FILES)
            self.assertIn("sk_preamble.py", sk_state.RUNTIME_FILES)
            self.assertIn("sk_unit_core.py", sk_state.RUNTIME_FILES)
            ausentes = [n for n in sk_state.RUNTIME_FILES if not (runtime / n).is_file()]
            self.assertEqual(ausentes, [], "runtime copiado incompleto")
            for name in ("common.py", "stories_md.py", "backlog_dir.py", "cc_plan.py"):
                self.assertTrue(
                    (runtime / "queue_parsers" / name).is_file(),
                    f"parser ausente no runtime copiado: {name}",
                )
            # O template só é lido por render_handoff; import e preâmbulo não o tocam.
            self.assertFalse(
                (run_dir / "skill" / "references" / "handoff-templates.md").exists()
            )

            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            for name in sk_state.RUNTIME_FILES:
                if not name.endswith(".py"):
                    continue
                proc = run(sys.executable, "-B", "-c", f"import {name[:-3]}",
                           cwd=runtime, env=env)
                self.assertEqual(
                    proc.returncode, 0,
                    f"{name} não importa só com o runtime copiado: {proc.stderr}",
                )

            config = Path(tmp) / "runtime.skipper.toml"
            config.write_text(
                '[project]\nid = "runtime"\nname = "Runtime"\n\n'
                '[docs]\nagent_rules = "GUIA.md"\nspec = "docs/ESPEC.md"\n'
                'stories = "docs/HISTORIAS.md"\nbugs = "docs/DEFEITOS.md"\n\n'
                '[commit]\nlang = "pt-BR"\n'
                'trailer_template = "Co-Authored-By: {model} <noreply@exemplo.test>"\n\n'
                '[verify]\nbuild = "comando build"\nfocused = "comando test {tests}"\n',
                encoding="utf-8",
            )
            script = (
                "import queue_parsers.common, queue_parsers.stories_md, "
                "queue_parsers.backlog_dir, queue_parsers.cc_plan\n"
                "import sk_config, sk_handoff, sk_opencode_runner, sk_preamble\n"
                f"cfg = sk_config.load_config(config={str(config)!r})\n"
                "text = sk_preamble.build(cfg, 'implementer', 'codex', 'Modelo Runtime')\n"
                "assert sk_handoff.REPORT_HEADING in text\n"
                "assert 'Co-Authored-By: Modelo Runtime <noreply@exemplo.test>' in text\n"
                "assert sk_handoff.REPORT_HEADING not in "
                "sk_preamble.build(cfg, 'reviewer', 'codex', 'Modelo Runtime')\n"
                "assert sk_opencode_runner.REPORT_HEADING.fullmatch(sk_handoff.REPORT_HEADING)\n"
                "print('preambulo-ok')\n"
            )
            proc = run(sys.executable, "-B", "-c", script, cwd=runtime, env=env)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("preambulo-ok", proc.stdout)


class InitWorktreesBaseTests(unittest.TestCase):
    def init(self, tmp, *extra):
        root = Path(tmp) / "skipper-runs"
        canonical = Path(tmp) / "demo"
        canonical.mkdir(exist_ok=True)
        proc = sk_state_script(
            "init", "--root", root, "--run-id", "run-1",
            "--scope", "teste", "--kind", "single", "--canonical", canonical,
            "--orchestrator-session", "ses_local", *extra,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        run_dir = Path(proc.stdout.strip())
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        log = (run_dir / "RUN_LOG.md").read_text(encoding="utf-8")
        return canonical, run_dir, state, log

    def test_sem_override_usa_base_padrao_e_registra(self):
        with tempfile.TemporaryDirectory() as tmp:
            canonical, run_dir, state, log = self.init(tmp)
            esperado = canonical.parent / f"{canonical.name}-worktrees" / run_dir.name
            self.assertEqual(state["repo"]["worktrees_base"], str(esperado))
            self.assertIn(f"Base de worktrees: {esperado} (padrão)", log)

    def test_override_explicito_vence_e_e_registrado(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "minhas-worktrees"
            canonical, run_dir, state, log = self.init(
                tmp, "--worktrees-base", base
            )
            esperado = base / run_dir.name
            self.assertEqual(state["repo"]["worktrees_base"], str(esperado))
            self.assertIn(f"Base de worktrees: {esperado} (informada)", log)
            self.assertNotIn(
                str(canonical.parent / f"{canonical.name}-worktrees"), log
            )


class PlatformQueueStateTests(unittest.TestCase):
    def test_queue_registers_platform_paths_and_android_risk(self):
        queue = sk_state.queue_from_resolved([
            {"id": "US-901", "platform": "ios", "foundation": True},
            {"id": "US-902", "platform": "android", "foundation": True},
            {"id": "US-903", "platform": "android", "opus": True},
            {"id": "US-904"},
            {"id": "US-905", "platform": "android", "opus_marker": True},
        ])
        by_id = {item["id"]: item for item in queue}
        self.assertEqual(
            [by_id[f"US-90{n}"]["platform"] for n in (1, 2, 3, 4, 5)],
            ["ios", "android", "android", "ios", "android"],
        )
        self.assertEqual(
            [by_id[f"US-90{n}"]["risk"] for n in (1, 2, 3, 4, 5)],
            ["normal", "alto", "alto", "normal", "alto"],
        )
        self.assertEqual(
            [by_id[f"US-90{n}"]["foundation"] for n in (1, 2, 3, 4, 5)],
            [True, True, False, False, False],
        )
        self.assertEqual(
            [by_id[f"US-90{n}"]["opus_marker"] for n in (1, 2, 3, 4, 5)],
            [False, False, False, False, True],
        )
        for item in queue:
            for field in ("brief_path", "report_path", "review_path", "design_review"):
                self.assertIn(field, item)
                self.assertIsNone(item[field])

    def test_ambos_in_the_queue_is_refused_citing_p5_1(self):
        with (
            self.assertRaises(SystemExit),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            sk_state.queue_from_resolved([{"id": "US-903", "platform": "ambos"}])
        self.assertIn("P5.1", err.getvalue())

    def test_init_persists_platform_and_resume_preserves_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "skipper-runs"
            canonical = Path(tmp) / "demo"
            canonical.mkdir()
            queue_file = Path(tmp) / "queue.json"
            queue_file.write_text(json.dumps({"us": [
                {"id": "US-901", "title": "iOS", "platform": "ios", "open": 1, "total": 1},
                {"id": "US-902", "title": "Android", "platform": "android",
                 "foundation": True, "opus_marker": True, "open": 1, "total": 1},
                {"id": "US-903", "title": "Fila legada sem os campos", "open": 1, "total": 1},
            ]}), encoding="utf-8")
            init = sk_state_script(
                "init", "--root", root, "--run-id", "run-plataforma",
                "--scope", "teste", "--kind", "phase", "--queue-file", queue_file,
                "--canonical", canonical, "--orchestrator-session", "ses_local",
            )
            self.assertEqual(init.returncode, 0, init.stderr)
            run_dir = Path(init.stdout.strip())

            def platform(index):
                proc = sk_state_script("get", "--run", run_dir, f"queue.{index}.platform")
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return proc.stdout.strip()

            self.assertEqual((platform(0), platform(1), platform(2)), ("ios", "android", "ios"))
            self.assertEqual(sk_state_script("beat", "--run", run_dir).returncode, 0)
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            android = state["queue"][1]
            legacy = state["queue"][2]
            self.assertEqual(
                (android["platform"], android["risk"], android["foundation"], android["opus_marker"]),
                ("android", "alto", True, True),
            )
            self.assertEqual(
                (legacy["platform"], legacy["foundation"], legacy["opus_marker"], legacy["risk"]),
                ("ios", False, False, "normal"),
            )
            self.assertIsNone(android["brief_path"])
            self.assertEqual(platform(1), "android")

    def test_status_marks_android_units(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            sk_state.save_state(run_dir, {
                "run_id": "run-teste", "status": "running",
                "scope": {"input": "fase 16"},
                "queue": [
                    {"id": "US-001", "status": "pending", "title": "iOS", "platform": "ios"},
                    {"id": "US-002", "status": "pending", "title": "Android", "platform": "android",
                     "design_review": {"approved": False, "question": "Aprova o desenho?"}},
                ],
            })
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                sk_state.cmd_status(SimpleNamespace(run=str(run_dir)))
            text = out.getvalue()
            self.assertIn("US-002 — pending — Android [android]", text)
            self.assertIn("revisão de desenho pendente — Aprova o desenho?", text)
            self.assertNotIn("[ios]", text)


class OldStateTests(unittest.TestCase):
    def old_state(self, tmp):
        canonical = Path(tmp) / "demo"
        canonical.mkdir()
        run_dir = Path(tmp) / "20260101-000000-run"
        run_dir.mkdir()
        sk_state.save_state(run_dir, {
            "schema": 1, "run_id": run_dir.name, "status": "running",
            "queue": [{"id": "US-001", "title": "Título", "status": "pending"}],
            "repo": {"canonical_dir": str(canonical), "worktrees_base": None},
        })
        return canonical, run_dir

    def test_estado_antigo_sem_base_le_a_base_padrao_sem_reescrever(self):
        with tempfile.TemporaryDirectory() as tmp:
            canonical, run_dir = self.old_state(tmp)

            ctx = sk_unit.Ctx(SimpleNamespace(cmd="open", run=str(run_dir), unit="US-001"))

            esperado = canonical.parent / f"{canonical.name}-worktrees" / run_dir.name
            self.assertEqual(ctx.base, str(esperado))
            self.assertTrue(any("base padrão" in w for w in ctx.warnings))
            estado_em_disco = json.loads(
                (run_dir / "state.json").read_text(encoding="utf-8")
            )
            self.assertIsNone(estado_em_disco["repo"]["worktrees_base"])

    def test_estado_antigo_sem_platform_le_ios_sem_reescrever(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, run_dir = self.old_state(tmp)

            ctx = sk_unit.Ctx(SimpleNamespace(cmd="open", run=str(run_dir), unit="US-001"))

            self.assertEqual(ctx.platform, "ios")
            estado_em_disco = json.loads(
                (run_dir / "state.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("platform", estado_em_disco["queue"][0])


if __name__ == "__main__":
    unittest.main()
