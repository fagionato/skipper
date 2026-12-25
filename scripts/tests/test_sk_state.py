#!/usr/bin/env python3
"""Runtime copiado pelo `arm`, base de worktrees e plataforma/paths da fila do `sk_state.py`."""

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
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_sentinel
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
    def test_runtime_files_incluem_todos_os_runners_externos(self):
        runners = sorted(path.name for path in SCRIPTS.glob("sk_*_runner.py"))
        self.assertIn("sk_antigravity_runner.py", runners)
        self.assertIn("sk_dsh_runner.py", runners)
        for name in runners:
            with self.subTest(runner=name):
                self.assertIn(name, sk_state.RUNTIME_FILES)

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


class InitAuthorConfirmationTests(unittest.TestCase):
    """Run novo só nasce com a resposta literal do autor ao pré-voo."""

    def base_args(self, tmp):
        canonical = Path(tmp) / "demo"
        canonical.mkdir(exist_ok=True)
        return [
            "init", "--root", Path(tmp) / "runs", "--run-id", "run-conf",
            "--scope", "teste", "--kind", "single", "--canonical", canonical,
            "--orchestrator-session", "ses_local", "--effort", "high",
        ]

    def test_init_sem_confirmacao_falha_sem_criar_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = sk_state_script(*self.base_args(tmp))
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("--author-confirmation", proc.stderr)
            self.assertFalse((Path(tmp) / "runs" / "run-conf").exists())

    def test_init_com_confirmacao_vazia_falha_sem_criar_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = sk_state_script(*self.base_args(tmp), "--author-confirmation", "   ")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("autorização permanente", proc.stderr)
            self.assertFalse((Path(tmp) / "runs" / "run-conf").exists())

    def test_init_grava_confirmacao_literal_no_estado_e_no_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = sk_state_script(*self.base_args(tmp), "--author-confirmation", "Confirmo, pode seguir")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run_dir = Path(proc.stdout.strip())
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["author_confirmation"]["answer"], "Confirmo, pode seguir")
            self.assertTrue(state["author_confirmation"]["at"])
            log = (run_dir / "RUN_LOG.md").read_text(encoding="utf-8")
            self.assertIn("Confirmação do autor no pré-voo: 'Confirmo, pode seguir'", log)


class InitWorktreesBaseTests(unittest.TestCase):
    def init(self, tmp, *extra):
        root = Path(tmp) / "skipper-runs"
        canonical = Path(tmp) / "demo"
        canonical.mkdir(exist_ok=True)
        proc = sk_state_script(
            "init", "--root", root, "--run-id", "run-1",
            "--scope", "teste", "--kind", "single", "--canonical", canonical,
            "--author-confirmation", "Confirmo (teste)", "--orchestrator-session", "ses_local", "--effort", "high", *extra,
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
                "--canonical", canonical, "--author-confirmation", "Confirmo (teste)", "--orchestrator-session", "ses_local",
                "--effort", "high",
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


class ErrorStateTests(unittest.TestCase):
    def make_run(self, tmp, **extra):
        root = Path(tmp) / "runs"
        run_dir = root / "run-error"
        run_dir.mkdir(parents=True)
        state = {
            "schema": 1,
            "run_id": "run-error",
            "status": "running",
            "scope": {"input": "teste"},
            "queue": [
                {
                    "id": "US-001",
                    "title": "Unidade",
                    "status": "in_progress",
                    "rounds": {"review": 0, "fix": 0},
                }
            ],
            "repo": {"canonical_dir": str(Path(tmp) / "repo")},
        }
        state.update(extra)
        sk_state.save_state(run_dir, state)
        return root, run_dir

    def test_fail_cria_error_ativo_e_resume_exige_resposta_real(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, run_dir = self.make_run(tmp)
            proc = sk_state_script(
                "fail",
                "--run",
                run_dir,
                "--step",
                "gate",
                "--message",
                "gate vermelho",
                "--unit",
                "US-001",
                "--evidence",
                '{"check": "build"}',
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "error")
            error = state["error"]
            self.assertEqual(error["step"], "gate")
            self.assertEqual(error["message"], "gate vermelho")
            self.assertEqual(error["unit"], "US-001")
            self.assertEqual(error["evidence"], {"check": "build"})
            self.assertIn("at", error)
            self.assertIn("error", sk_state.ACTIVE_STATUSES)

            # find conta error entre os ativos.
            found = sk_state_script("find", "--root", root)
            self.assertEqual(found.returncode, 0, found.stderr)
            payload = json.loads(found.stdout)
            self.assertEqual(payload["active"]["status"], "error")
            self.assertEqual(payload["all_active"][0]["run_id"], "run-error")

            # Resposta vazia mantém a espera e não grava histórico.
            empty = Path(tmp) / "empty.txt"
            empty.write_text("  \n\t", encoding="utf-8")
            proc = sk_state_script(
                "resume", "--run", run_dir, "--answer-file", empty
            )
            self.assertNotEqual(proc.returncode, 0)
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "error")
            self.assertEqual(state["error"]["step"], "gate")
            self.assertNotIn("resume_history", state)

            # Sem --answer-file também não retoma.
            proc = sk_state_script("resume", "--run", run_dir)
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(
                json.loads((run_dir / "state.json").read_text(encoding="utf-8"))["status"],
                "error",
            )

            answer = Path(tmp) / "answer.txt"
            answer.write_text("corrigi o ambiente\n", encoding="utf-8")
            proc = sk_state_script(
                "resume", "--run", run_dir, "--answer-file", answer
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "running")
            self.assertIsNone(state["error"])
            history = state["resume_history"][-1]
            self.assertEqual(history["answer"], "corrigi o ambiente")
            self.assertEqual(history["from_status"], "error")
            self.assertEqual(history["error"]["step"], "gate")

    def test_run_antigo_sem_campos_novos_aceita_error_e_retomada(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            (run_dir / "state.json").write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "run_id": "antigo",
                        "status": "running",
                        "queue": [{"id": "US-001", "status": "pending"}],
                    }
                ),
                encoding="utf-8",
            )
            proc = sk_state_script(
                "fail", "--run", run_dir, "--step", "uso", "--message", "falha"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual((state["status"], state["error"]["step"]), ("error", "uso"))
            answer = Path(tmp) / "answer.txt"
            answer.write_text("ok", encoding="utf-8")
            proc = sk_state_script(
                "resume", "--run", run_dir, "--answer-file", answer
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                json.loads((run_dir / "state.json").read_text(encoding="utf-8"))["status"],
                "running",
            )

    def test_error_nao_e_retomado_por_sentinela_watchdog_nem_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, run_dir = self.make_run(
                tmp,
                status="error",
                error={
                    "step": "gate",
                    "message": "parado",
                    "unit": "US-001",
                    "evidence": None,
                    "at": sk_state.now_local(),
                },
                recovery={
                    "mode": "cron",
                    "cron_id": "cron-1",
                    "attempts": 0,
                    "max_attempts": 3,
                    "stall_seconds": 120,
                    "cooldown_seconds": 300,
                    "last_attempt_epoch": None,
                },
                last_heartbeat_epoch=1,
            )
            # Sentinela observa, registra e encerra sem notificar.
            notified = []
            episode = sk_sentinel.Episode()
            code = sk_sentinel.step(
                run_dir,
                episode,
                1800000000,
                3600,
                False,
                lambda *args: notified.append(args),
            )
            self.assertEqual(code, "exit")
            self.assertEqual(notified, [])
            self.assertIn(
                "run error; encerrando",
                (run_dir / "sentinel.log").read_text(encoding="utf-8"),
            )

            # Watchdog externo encerra sem injetar retomada.
            proc = subprocess.run(
                ["bash", str(SCRIPTS / "watchdog.sh"), str(run_dir), "--once"],
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            log = (run_dir / "watchdog.log").read_text(encoding="utf-8")
            self.assertIn("status=error; watchdog encerra", log)
            self.assertNotIn("retomada injetada", log)
            self.assertEqual(
                json.loads((run_dir / "state.json").read_text(encoding="utf-8"))["status"],
                "error",
            )

            # Retomada automática por cron/heartbeat também não relança.
            with mock.patch.object(
                sk_state.sk_quota, "check", return_value={"action": "continue", "warnings": []}
            ):
                result = sk_state.claim(run_dir, "cron-1", 1800000000)
            self.assertEqual((result["action"], result["reason"]), ("stop", "error"))
            self.assertEqual(
                json.loads((run_dir / "state.json").read_text(encoding="utf-8"))["status"],
                "error",
            )

    def test_claim_sem_heartbeat_no_limite_vira_error_watchdog_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, run_dir = self.make_run(
                tmp,
                recovery={
                    "mode": "cron",
                    "cron_id": "cron-1",
                    "attempts": 3,
                    "max_attempts": 3,
                    "stall_seconds": 120,
                    "cooldown_seconds": 300,
                    "last_attempt_epoch": 100,
                    "heartbeat_seen": 0,
                },
                last_heartbeat_epoch=0,
            )
            with (
                mock.patch.object(
                    sk_state.sk_quota,
                    "check",
                    return_value={"action": "continue", "warnings": []},
                ),
                mock.patch.object(sk_state, "notify"),
            ):
                result = sk_state.claim(run_dir, "cron-1", 1000000)
            self.assertEqual((result["action"], result["reason"]), ("stop", "resume_limit"))
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["status"], "error")
            self.assertEqual(state["error"]["step"], "watchdog_timeout")
            self.assertEqual(state["error"]["evidence"]["attempts"], 3)
            self.assertIsNone(state["waiting"])

    def test_emit_transition_ponto_unico_em_toda_troca_de_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, run_dir = self.make_run(tmp)
            seen = []
            with (
                mock.patch.object(
                    sk_state,
                    "emit_transition",
                    side_effect=lambda state, old, new: seen.append((old, new)),
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                sk_state.cmd_set(
                    SimpleNamespace(run=str(run_dir), path="status", value='"waiting_user"')
                )
                sk_state.cmd_fail(
                    SimpleNamespace(
                        run=str(run_dir),
                        step="gate",
                        message="falhou",
                        unit=None,
                        evidence=None,
                    )
                )
                answer = Path(tmp) / "answer.txt"
                answer.write_text("resposta", encoding="utf-8")
                sk_state.cmd_resume(
                    SimpleNamespace(
                        run=str(run_dir),
                        answer_file=str(answer),
                        diagnosis_file=None,
                    )
                )
            self.assertEqual(
                seen,
                [
                    ("running", "waiting_user"),
                    ("waiting_user", "error"),
                    ("error", "running"),
                ],
            )

    def test_set_push_nao_saem_de_waiting_user_error_nem_mexem_em_protegidos(self):
        with tempfile.TemporaryDirectory() as tmp:
            for status in ("waiting_user", "error"):
                with self.subTest(status=status):
                    case_tmp = Path(tmp) / status
                    case_tmp.mkdir()
                    root, run_dir = self.make_run(
                        case_tmp,
                        status=status,
                        error={
                            "step": "gate",
                            "message": "parado",
                            "unit": "US-001",
                            "evidence": None,
                            "at": sk_state.now_local(),
                        },
                        waiting={"reason": "duvida", "questions": ["?"]}
                        if status == "waiting_user"
                        else None,
                        reviews={
                            "US-001": {
                                "unit": "US-001",
                                "cycles": [],
                                "diagnoses": ["fp-1"],
                            }
                        },
                        resume_history=[{"answer": "anterior"}],
                    )
                    original = (run_dir / "state.json").read_bytes()
                    commands = (
                        ["set", "--run", run_dir, "status", "running"],
                        ["set", "--run", run_dir, "status", "completed"],
                        ["set", "--run", run_dir, "reviews", "{}"],
                        ["set", "--run", run_dir, "resume_history", "[]"],
                        ["set", "--run", run_dir, "error", "null"],
                        ["set", "--run", run_dir, "queue.0.rounds.review", "1"],
                        ["push", "--run", run_dir, "resume_history", "novo"],
                        [
                            "push",
                            "--run",
                            run_dir,
                            "reviews.US-001.diagnoses",
                            "fp-2",
                        ],
                    )
                    for argv in commands:
                        with self.subTest(argv=argv):
                            proc = sk_state_script(*argv)
                            self.assertNotEqual(proc.returncode, 0, proc.stdout)
                            self.assertEqual(
                                (run_dir / "state.json").read_bytes(), original
                            )
            # push também não pode editar queue.*.rounds (mesmo quando é lista).
            run_dir = Path(tmp) / "runs" / "run-push-rounds"
            run_dir.mkdir(parents=True, exist_ok=True)
            sk_state.save_state(
                run_dir,
                {
                    "schema": 1,
                    "run_id": "run-push-rounds",
                    "status": "running",
                    "queue": [
                        {"id": "US-001", "status": "pending", "rounds": [1]}
                    ],
                },
            )
            original = (run_dir / "state.json").read_bytes()
            proc = sk_state_script(
                "push", "--run", run_dir, "queue.0.rounds", "2"
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual((run_dir / "state.json").read_bytes(), original)
            # Entrar em error via set também é recusado (só fail/review_limit).
            _, run_dir = self.make_run(tmp)
            original = (run_dir / "state.json").read_bytes()
            proc = sk_state_script("set", "--run", run_dir, "status", "error")
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual((run_dir / "state.json").read_bytes(), original)
            # Rounds de etapas do plano também são protegidos.
            step_run = Path(tmp) / "runs" / "run-step-rounds"
            step_run.mkdir(parents=True, exist_ok=True)
            sk_state.save_state(
                step_run,
                {
                    "schema": 1,
                    "run_id": "run-step-rounds",
                    "status": "running",
                    "queue": [
                        {
                            "id": "BUG-224",
                            "status": "in_progress",
                            "execution_plan": {
                                "current_step": "E1",
                                "steps": [
                                    {
                                        "id": "E1",
                                        "status": "implementing",
                                        "rounds": {"review": 2, "fix": 1},
                                    }
                                ],
                            },
                        }
                    ],
                },
            )
            original = (step_run / "state.json").read_bytes()
            for path, value in (
                ("queue.0.execution_plan.steps.0.rounds.review", "0"),
                ("queue.0.execution_plan.steps.0.rounds.fix", "0"),
                ("queue.0.execution_plan.steps.0.rounds", '{"review": 0}'),
            ):
                proc = sk_state_script("set", "--run", step_run, path, value)
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertEqual((step_run / "state.json").read_bytes(), original)

    def test_emit_transition_dispara_apos_salvar_e_init_emite_none_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, run_dir = self.make_run(tmp)
            seen = []

            def spy(state, old, new):
                disk = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
                seen.append((old, new, disk.get("status")))

            with (
                mock.patch.object(sk_state, "emit_transition", side_effect=spy),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                sk_state.cmd_set(
                    SimpleNamespace(
                        run=str(run_dir), path="status", value='"waiting_user"'
                    )
                )
            self.assertEqual(seen, [("running", "waiting_user", "waiting_user")])

            canonical = Path(tmp) / "repo"
            canonical.mkdir()
            args = sk_state.build_parser().parse_args(
                [
                    "init",
                    "--root",
                    str(Path(tmp) / "runs-init"),
                    "--run-id",
                    "r-init",
                    "--scope",
                    "teste",
                    "--kind",
                    "single",
                    "--canonical",
                    str(canonical),
                    "--author-confirmation", "Confirmo (teste)", "--orchestrator-session",
                    "ses",
                    "--effort",
                    "high",
                ]
            )
            init_dir = Path(tmp) / "runs-init" / "r-init"
            init_seen = []

            def init_spy(state, old, new):
                disk = json.loads(
                    (init_dir / "state.json").read_text(encoding="utf-8")
                )
                init_seen.append((old, new, disk.get("status")))

            with (
                mock.patch.object(
                    sk_state, "emit_transition", side_effect=init_spy
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                args.func(args)
            self.assertEqual(init_seen, [(None, "running", "running")])


class ArmHeartbeatMetaTests(unittest.TestCase):
    def make_run(self, tmp):
        run_dir = Path(tmp) / "run"
        run_dir.mkdir()
        sk_state.save_state(
            run_dir,
            {
                "schema": 1,
                "run_id": "run",
                "status": "running",
                "orchestrator": {"harness": "dsh", "session_id": "sess-1"},
                "last_heartbeat_epoch": 100,
            },
        )
        return run_dir

    def test_arm_dsh_records_validated_heartbeat_cron_and_timezone(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = self.make_run(tmp)
            proc = sk_state_script(
                "arm",
                "--run",
                run_dir,
                "--automation-id",
                "hb-1",
                "--session",
                "sess-1",
                "--heartbeat-cron",
                "*/20 * * * *",
                "--timezone",
                "America/New_York",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            recovery = sk_state.load_state(run_dir)["recovery"]
            self.assertEqual(recovery["mode"], "heartbeat")
            self.assertEqual(recovery["automation_id"], "hb-1")
            self.assertEqual(recovery["poll_seconds"], 1800)
            self.assertEqual(recovery["heartbeat_cron"], "*/20 * * * *")
            self.assertEqual(recovery["timezone"], "America/New_York")

    def test_arm_accepts_named_day_and_month_cron_case_insensitive(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = self.make_run(tmp)
            proc = sk_state_script(
                "arm",
                "--run",
                run_dir,
                "--automation-id",
                "hb-1",
                "--session",
                "sess-1",
                "--heartbeat-cron",
                "0 9 * * mon-fri",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                sk_state.load_state(run_dir)["recovery"]["heartbeat_cron"],
                "0 9 * * mon-fri",
            )

    def test_arm_rejects_invalid_heartbeat_cron_and_timezone_without_writing(self):
        invalid = (
            ["--heartbeat-cron", "* * * * *';echo${IFS}PWNED;#"],
            ["--heartbeat-cron", "60 * * * *"],
            ["--heartbeat-cron", "0 9 * * " + "9" * 5000],
            ["--heartbeat-cron", "@daily"],
            ["--timezone", "Planeta/Invalido"],
        )
        for extra in invalid:
            with self.subTest(extra=[item[:30] for item in extra]), tempfile.TemporaryDirectory() as tmp:
                run_dir = self.make_run(tmp)
                original = (run_dir / "state.json").read_bytes()
                proc = sk_state_script(
                    "arm",
                    "--run",
                    run_dir,
                    "--automation-id",
                    "hb-1",
                    "--session",
                    "sess-1",
                    *extra,
                )
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
                self.assertEqual((run_dir / "state.json").read_bytes(), original)


class MuseOrchestratorStateTests(unittest.TestCase):
    def make_muse_run(self, tmp):
        run_dir = Path(tmp) / "run"
        run_dir.mkdir()
        sk_state.save_state(
            run_dir,
            {
                "schema": 1,
                "run_id": "muse-run",
                "status": "running",
                "last_heartbeat_epoch": 100,
                "orchestrator": {"harness": "muse", "session_id": "sess-muse"},
                "recovery": None,
                "quota": sk_state.sk_quota.initial_state(),
                "queue": [{"id": "US-1", "title": "x", "status": "pending", "agents": []}],
                "project": {"id": "demo", "name": "Demo"},
            },
        )
        return run_dir

    def test_init_harness_muse_grava_harness_e_perfil_agents_muse(self):
        import sk_profiles

        profile = sk_profiles.resolve("muse", {})
        with tempfile.TemporaryDirectory() as tmp:
            canonical = Path(tmp) / "demo"
            canonical.mkdir()
            profile_file = Path(tmp) / "profile.json"
            profile_file.write_text(json.dumps(profile), encoding="utf-8")
            proc = sk_state_script(
                "init",
                "--root",
                Path(tmp) / "runs",
                "--run-id",
                "run-muse",
                "--scope",
                "teste muse",
                "--kind",
                "single",
                "--canonical",
                canonical,
                "--author-confirmation", "Confirmo (teste)", "--orchestrator-session",
                "sess-muse",
                "--harness",
                "muse",
                "--model",
                "muse-ember-1.1",
                "--effort",
                "high",
                "--profile-file",
                profile_file,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            run_dir = Path(proc.stdout.strip())
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["orchestrator"]["harness"], "muse")
            self.assertEqual(state["orchestrator"]["model"], "muse-ember-1.1")
            self.assertEqual(
                state["orchestrator"]["session_id"],
                "sess-muse",
            )
            self.assertEqual(state["profile"]["harness"], "muse")
            self.assertEqual(state["profile"]["roles"]["orchestrator"]["model"], "muse-ember-1.1")
            self.assertEqual(state["profile"]["roles"]["orchestrator"]["effort"], "high")
            self.assertEqual(state["profile"]["roles"]["orchestrator_risk"]["effort"], "max")
            log = (run_dir / "RUN_LOG.md").read_text(encoding="utf-8")
            self.assertIn("Harness: muse", log)

    def test_arm_muse_aceita_cron_id_como_claude_e_claim_retoma(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = self.make_muse_run(tmp)
            proc = sk_state_script(
                "arm",
                "--run",
                run_dir,
                "--cron-id",
                "cron-muse-1",
                "--session",
                "sess-muse",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            state = sk_state.load_state(run_dir)
            recovery = state["recovery"]
            self.assertEqual(recovery["mode"], "cron")
            self.assertEqual(recovery["cron_id"], "cron-muse-1")
            self.assertEqual(recovery["session"], "sess-muse")
            self.assertEqual(recovery["attempts"], 0)
            self.assertEqual(recovery["max_attempts"], 3)
            self.assertIsInstance(recovery["armed_at_epoch"], int)
            self.assertTrue((run_dir / "runtime" / "sk_state.py").is_file())
            with (
                mock.patch.object(
                    sk_state.sk_quota,
                    "check",
                    return_value={"action": "continue", "warnings": []},
                ),
                mock.patch.object(sk_state, "notify"),
            ):
                result = sk_state.claim(run_dir, "cron-muse-1", 1800000000)
            self.assertEqual(result["action"], "continue")
            self.assertEqual(result["attempt"], 1)
            saved = sk_state.load_state(run_dir)
            self.assertEqual(saved["recovery"]["attempts"], 1)
            self.assertEqual(saved["recovery"]["first_claim_epoch"], 1800000000)
            self.assertTrue(saved["recovery"]["first_claim_at"])
            log = (run_dir / "RUN_LOG.md").read_text(encoding="utf-8")
            self.assertIn("primeira execução do cron cron-muse-1 registrada", log)
            # Cron errado/não armado para o Muse para sem reservar tentativa.
            with mock.patch.object(sk_state, "notify"):
                stopped = sk_state.claim(run_dir, "outro-cron", 1800000001)
            self.assertEqual(stopped, {"action": "stop", "reason": "cron_mismatch"})

    def test_arm_muse_recusa_automation_id_e_claim_respeita_quota(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = self.make_muse_run(tmp)
            original = (run_dir / "state.json").read_bytes()
            proc = sk_state_script(
                "arm", "--run", run_dir, "--automation-id", "hb-1", "--session", "sess-muse"
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("--cron-id", proc.stderr)
            self.assertEqual((run_dir / "state.json").read_bytes(), original)
            (Path(tmp) / "noop").write_text("", encoding="utf-8")
            armed = sk_state_script(
                "arm", "--run", run_dir, "--cron-id", "cron-muse-1", "--session", "sess-muse"
            )
            self.assertEqual(armed.returncode, 0, armed.stderr)
            with (
                mock.patch.object(
                    sk_state.sk_quota,
                    "check",
                    return_value={"action": "wait", "warnings": [], "blocked": []},
                ),
                mock.patch.object(sk_state, "notify"),
            ):
                result = sk_state.claim(run_dir, "cron-muse-1", 1800000000)
            self.assertEqual(result["action"], "skip")
            self.assertEqual(result["reason"], "quota")
            state = sk_state.load_state(run_dir)
            self.assertEqual(state["recovery"]["attempts"], 0)
            self.assertEqual(state["recovery"]["first_claim_epoch"], 1800000000)
            log = (run_dir / "RUN_LOG.md").read_text(encoding="utf-8")
            self.assertIn("primeira execução do cron cron-muse-1 registrada", log)


class AntigravityOrchestratorStateTests(unittest.TestCase):
    def make_antigravity_run(self, tmp):
        import sk_profiles

        root = Path(tmp) / "runs"
        canonical = Path(tmp) / "repo"
        canonical.mkdir()
        profile = sk_profiles.resolve("antigravity", {})
        profile_file = Path(tmp) / "profile.json"
        profile_file.write_text(json.dumps(profile), encoding="utf-8")
        proc = sk_state_script(
            "init",
            "--root", str(root),
            "--run-id", "run-agy",
            "--scope", "teste",
            "--kind", "single",
            "--canonical", str(canonical),
            "--author-confirmation", "Confirmo (teste)",
            "--orchestrator-session", "conv-agy-1",
            "--harness", "antigravity",
            "--model", "gemini-helium",
            "--effort", "high",
            "--profile-file", str(profile_file),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return Path(proc.stdout.strip())

    def test_arm_antigravity_aceita_cron_id_ou_automation_id_e_recusa_ambos(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = self.make_antigravity_run(tmp)
            state = sk_state.load_state(run_dir)
            self.assertEqual(state["orchestrator"]["harness"], "antigravity")
            self.assertEqual(state["profile"]["harness"], "antigravity")

            both = sk_state_script(
                "arm", "--run", run_dir,
                "--cron-id", "cron-1", "--automation-id", "hb-1",
                "--session", "conv-agy-1",
            )
            self.assertEqual(both.returncode, 2)

            neither = sk_state_script(
                "arm", "--run", run_dir, "--session", "conv-agy-1",
            )
            self.assertEqual(neither.returncode, 2)

            cron = sk_state_script(
                "arm", "--run", run_dir,
                "--cron-id", "sched-agy-1", "--session", "conv-agy-1",
            )
            self.assertEqual(cron.returncode, 0, cron.stderr)
            self.assertEqual(sk_state.load_state(run_dir)["recovery"]["mode"], "cron")
            self.assertEqual(sk_state.load_state(run_dir)["recovery"]["cron_id"], "sched-agy-1")

            hb = sk_state_script(
                "arm", "--run", run_dir,
                "--automation-id", "hb-agy-1",
                "--heartbeat-cron", "7,37 * * * *",
                "--timezone", "America/Sao_Paulo",
                "--session", "conv-agy-1",
            )
            self.assertEqual(hb.returncode, 0, hb.stderr)
            rec = sk_state.load_state(run_dir)["recovery"]
            self.assertEqual(rec["mode"], "heartbeat")
            self.assertEqual(rec["automation_id"], "hb-agy-1")
            self.assertEqual(rec["timezone"], "America/Sao_Paulo")

    def test_init_e_orchestrator_normalizam_sufixo_e_recusam_contradicao(self):
        import sk_profiles

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "runs"
            canonical = Path(tmp) / "repo"
            canonical.mkdir()
            profile = sk_profiles.resolve("antigravity", {})
            profile_file = Path(tmp) / "profile.json"
            profile_file.write_text(json.dumps(profile), encoding="utf-8")

            bad = sk_state_script(
                "init", "--root", str(root), "--run-id", "run-agy-bad",
                "--scope", "teste", "--kind", "single",
                "--canonical", str(canonical),
                "--author-confirmation", "Confirmo (teste)",
                "--orchestrator-session", "conv-agy-bad",
                "--harness", "antigravity",
                "--model", "GEMINI-HELIUM-HIGH", "--effort", "low",
                "--profile-file", str(profile_file),
            )
            self.assertEqual(bad.returncode, 2)
            self.assertIn("diverge", bad.stderr)

            ok = sk_state_script(
                "init", "--root", str(root), "--run-id", "run-agy-norm",
                "--scope", "teste", "--kind", "single",
                "--canonical", str(canonical),
                "--author-confirmation", "Confirmo (teste)",
                "--orchestrator-session", "conv-agy-norm",
                "--harness", "antigravity",
                "--model", "gemini-helium-high", "--effort", "HIGH",
                "--profile-file", str(profile_file),
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)
            run_dir = Path(ok.stdout.strip())
            orch = sk_state.load_state(run_dir)["orchestrator"]
            self.assertEqual(orch["model"], "gemini-helium")
            self.assertEqual(orch["effort"], "high")

            bad_orch = sk_state_script(
                "orchestrator", "--run", run_dir,
                "--harness", "antigravity", "--session", "conv-agy-norm",
                "--model", "gemini-helium-low", "--effort", "xhigh",
            )
            self.assertEqual(bad_orch.returncode, 2)
            self.assertIn("diverge", bad_orch.stderr)

            ok_orch = sk_state_script(
                "orchestrator", "--run", run_dir,
                "--harness", "antigravity", "--session", "conv-agy-norm",
                "--model", "gemini-helium-xhigh", "--effort", "XHIGH",
            )
            self.assertEqual(ok_orch.returncode, 0, ok_orch.stderr)
            orch = sk_state.load_state(run_dir)["orchestrator"]
            self.assertEqual(orch["model"], "gemini-helium")
            self.assertEqual(orch["effort"], "xhigh")

    def test_claim_antigravity_cron_e_heartbeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = self.make_antigravity_run(tmp)
            armed = sk_state_script(
                "arm", "--run", run_dir,
                "--cron-id", "sched-agy-1", "--session", "conv-agy-1",
            )
            self.assertEqual(armed.returncode, 0, armed.stderr)
            with (
                mock.patch.object(
                    sk_state.sk_quota,
                    "check",
                    return_value={"action": "continue", "warnings": []},
                ),
                mock.patch.object(sk_state, "notify"),
            ):
                res = sk_state.claim(run_dir, "sched-agy-1", 1800000000)
                self.assertEqual(res["action"], "continue")
                mismatch = sk_state.claim(run_dir, "outro-sched", 1800000001)
                self.assertEqual(mismatch, {"action": "stop", "reason": "cron_mismatch"})

            hb = sk_state_script(
                "arm", "--run", run_dir,
                "--automation-id", "hb-agy-1", "--session", "conv-agy-1",
            )
            self.assertEqual(hb.returncode, 0, hb.stderr)
            with (
                mock.patch.object(
                    sk_state.sk_quota,
                    "check",
                    return_value={"action": "continue", "warnings": []},
                ),
                mock.patch.object(sk_state, "notify"),
            ):
                res_hb = sk_state.claim(
                    run_dir, "hb-agy-1", 1800000600, mode="heartbeat"
                )
                self.assertEqual(res_hb["action"], "continue")
                bad_hb = sk_state.claim(
                    run_dir, "outro-hb", 1800000601, mode="heartbeat"
                )
                self.assertEqual(
                    bad_hb, {"action": "stop", "reason": "automation_mismatch"}
                )


if __name__ == "__main__":
    unittest.main()
