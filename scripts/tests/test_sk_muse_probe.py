#!/usr/bin/env python3
"""Probes do Muse orquestrador com `subprocess` falso: nenhum chama o `muse` real."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_muse_probe as probe

MODEL, EFFORT = "muse-ember-1.1", "high"


def completed(argv, rc=0, out="", err=""):
    return subprocess.CompletedProcess(argv, rc, out, err)


def jsonl(*events):
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n"


def delta(text):
    return {"payload_type": "run.output.delta", "payload": {"text": text}}


def terminal(text):
    return {"payload_type": "run.terminal.completed", "payload": {"text": text}}


def tool_result(name, text, outcome="success"):
    return {
        "payload_type": "tool.result",
        "payload": {
            "correlation_facts": {"tool_name": name, "outcome": outcome},
            "text": text,
        },
    }


def opt(argv, flag):
    return argv[argv.index(flag) + 1]


class CatalogProbeTests(unittest.TestCase):
    def test_catalog_confirma_modelo_e_esforcos_do_perfil(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            if argv == ["muse", "--version"]:
                return completed(argv, 0, "Muse Code 1.5.0 (fake)\n")
            if argv == ["muse", "exec", "--list-models"]:
                return completed(argv, 0, "muse-ember-1.1\nmuse-spark-1.3\n")
            if argv[:3] == ["muse", "model-profile", "show"]:
                tier = opt(argv, "--effort")
                return completed(
                    argv, 0, f"model:  {MODEL}\neffort: {tier}\n"
                )
            raise AssertionError(f"chamada inesperada: {argv}")

        with mock.patch.object(probe.subprocess, "run", side_effect=fake_run):
            result = probe.probe_catalog(timeout=5)
        self.assertEqual(result["probe"], "catalog")
        self.assertTrue(result["ok"])
        self.assertIsNone(result["degraded_to"])
        self.assertEqual(
            result["evidence"]["accepted_efforts"][MODEL],
            list(probe.CATALOG_EFFORTS),
        )
        self.assertTrue(result["evidence"]["profile_models_present"][MODEL])
        self.assertTrue(result["evidence"]["profile_efforts_ok"][MODEL])
        self.assertEqual(result["evidence"]["profile_models"], {MODEL: ["high", "max"]})
        self.assertTrue(any(
            argv[:3] == ["muse", "model-profile", "show"] for argv, _ in calls
        ))
        self.assertFalse(any(
            argv[:1] == ["muse"] and "exec" in argv and "--model" in argv
            for argv, _ in calls
        ), "catálogo não pode gastar turno de modelo")

    def test_catalog_falha_sem_modelo_ou_esforco_vira_degradacao(self):
        def fake_run(argv, **kwargs):
            if argv == ["muse", "--version"]:
                return completed(argv, 0, "Muse Code 1.5.0 (fake)\n")
            if argv == ["muse", "exec", "--list-models"]:
                return completed(argv, 0, "muse-spark-1.3\n")
            if argv[:3] == ["muse", "model-profile", "show"]:
                if opt(argv, "--effort") == "max":
                    return completed(argv, 2, "", "erro")
                return completed(
                    argv, 0, f"model:  {MODEL}\neffort: {opt(argv, '--effort')}\n"
                )
            raise AssertionError(argv)

        with mock.patch.object(probe.subprocess, "run", side_effect=fake_run):
            result = probe.probe_catalog(timeout=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["probe"], "catalog")
        self.assertIn("catálogo", result["degraded_to"])
        self.assertFalse(result["evidence"]["profile_models_present"][MODEL])
        self.assertFalse(result["evidence"]["profile_efforts_ok"][MODEL])


class UsageProbeTests(unittest.TestCase):
    def test_usage_valida_schema_1_e_nao_vaza_dados_da_conta(self):
        payload = {
            "schemaVersion": 1,
            "allowance": {
                "asOfMs": 123,
                "source": "mint",
                "tier": "plano-privado",
                "account": "nao-vazar@exemplo.invalid",
                "window": {"usedPercent": 20, "resetsAtMs": 1797438741000},
                "weekly": {"usedPercent": 38, "resetsAtMs": 1797811200000},
            },
            "email": "nao-vazar@exemplo.invalid",
        }
        with mock.patch.object(
            probe.subprocess, "run",
            return_value=completed(["muse"], 0, json.dumps(payload)),
        ):
            result = probe.probe_usage(timeout=5)
        self.assertTrue(result["ok"])
        self.assertIsNone(result["degraded_to"])
        self.assertEqual(result["evidence"]["schema_version"], 1)
        self.assertEqual(result["evidence"]["window"]["usedPercent"], 20)
        self.assertNotIn("nao-vazar", json.dumps(result, ensure_ascii=False))
        self.assertNotIn("plano-privado", json.dumps(result, ensure_ascii=False))

    def test_usage_schema_invalido_ou_json_ruim_degrada_com_aviso(self):
        for payload in (json.dumps({"schemaVersion": 2}), "isto não é json", None):
            with self.subTest(payload=payload):
                proc = completed(["muse"], 0, payload or "")
                with mock.patch.object(probe.subprocess, "run", return_value=proc):
                    result = probe.probe_usage(timeout=5)
                self.assertFalse(result["ok"])
                self.assertIn("amostra recente", result["degraded_to"])
                self.assertEqual(result["probe"], "usage")


class ContinueProbeTests(unittest.TestCase):
    def test_continue_reusa_session_id_e_confirma_contexto(self):
        calls = []
        seen_session = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            self.assertEqual(argv[:2], ["muse", "exec"])
            session_id = opt(argv, "--session-id")
            seen_session.append(session_id)
            workspace = Path(opt(argv, "--workspace"))
            self.assertTrue(workspace.is_dir())
            self.assertFalse(str(workspace.resolve()).startswith(str(Path.cwd())))
            prompt_path = Path(opt(argv, "--prompt-file"))
            self.assertTrue(prompt_path.is_file())
            self.assertEqual(opt(argv, "--model"), MODEL)
            self.assertEqual(opt(argv, "--reasoning-effort"), EFFORT)
            self.assertEqual(opt(argv, "--approval-mode"), "never")
            prompt = prompt_path.read_text(encoding="utf-8")
            if "Memorize" in prompt:
                return completed(argv, 0, jsonl(delta("OK")))
            if "código de verificação" in prompt:
                return completed(argv, 0, jsonl(delta(probe.CONTINUE_TOKEN)))
            raise AssertionError(prompt)

        with mock.patch.object(probe.subprocess, "run", side_effect=fake_run):
            result = probe.probe_continue(timeout=5, model=MODEL, effort=EFFORT)
        self.assertTrue(result["ok"])
        self.assertEqual(result["evidence"]["method"], "exec --session-id")
        self.assertTrue(result["evidence"]["same_session_id"])
        self.assertEqual(len(set(seen_session)), 1)
        self.assertTrue(all(seen_session))
        for argv, _ in calls:
            self.assertEqual(opt(argv, "--model"), MODEL)
            self.assertEqual(opt(argv, "--reasoning-effort"), EFFORT)
            self.assertEqual(opt(argv, "--approval-mode"), "never")
        self.assertEqual(result["evidence"]["model"], MODEL)
        self.assertNotIn(seen_session[0], json.dumps(result))

    def test_continue_sem_contexto_degrada(self):
        def fake_run(argv, **kwargs):
            prompt = Path(opt(argv, "--prompt-file")).read_text(encoding="utf-8")
            return completed(
                argv, 0, jsonl(delta("OK" if "Memorize" in prompt else "não sei"))
            )

        with mock.patch.object(probe.subprocess, "run", side_effect=fake_run):
            result = probe.probe_continue(timeout=5, model=MODEL, effort=EFFORT)
        self.assertFalse(result["ok"])
        self.assertIn("continuação", result["degraded_to"])
        self.assertFalse(result["evidence"]["second_has_token"])


class SessionToolsProbeTests(unittest.TestCase):
    def fake_muse(self, *, cron_ok=True, bg_ok=True, hook_ok=False):
        def fake_run(argv, **kwargs):
            if argv[:3] == ["muse", "plugins", "list"]:
                return completed(argv, 0, json.dumps({"plugins": []}))
            if argv[:2] != ["muse", "exec"]:
                raise AssertionError(argv)
            prompt = Path(opt(argv, "--prompt-file")).read_text(encoding="utf-8")
            if "muse.cron_create" in prompt:
                create_text = (
                    "Scheduled abc12345 (7,37 * * * *)"
                    if cron_ok
                    else "falha"
                )
                jobs = (
                    [{"id": "abc12345", "cron": "7,37 * * * *"}]
                    if cron_ok
                    else []
                )
                return completed(
                    argv,
                    0,
                    jsonl(
                        tool_result("cron_create", create_text,
                                    "success" if cron_ok else "failure"),
                        tool_result("cron_list", json.dumps({"jobs": jobs})),
                        delta("muse.cron_create\nmuse.cron_list\n"),
                    ),
                )
            if probe.BG_WAKE_TOKEN in prompt:
                marker = Path(re.search(r"> '([^']+)'", prompt).group(1))
                if bg_ok:
                    marker.write_text(probe.BG_WAKE_TOKEN, encoding="utf-8")
                payload = {
                    "execution_state": "background_running" if bg_ok else "completed",
                }
                events = [
                    {"payload_type": "tool.result", "payload": {"text": json.dumps(payload)}},
                    terminal("AGUARDANDO"),
                ]
                if bg_ok:
                    events.append(terminal(probe.BG_WAKE_TOKEN))
                return completed(argv, 0, jsonl(*events))
            if "hook" in prompt.lower():
                hook_marker = Path(re.search(r"'([^']+hook-marker\.txt)'", prompt).group(1))
                if hook_ok:
                    hook_marker.write_text(probe.HOOK_TOKEN, encoding="utf-8")
                    return completed(
                        argv,
                        0,
                        jsonl(tool_result("stop_hook", "hook executado")),
                    )
                return completed(argv, 0, jsonl(delta("SEM_HOOK_TOOL")))
            raise AssertionError(prompt)

        return fake_run

    def test_session_tools_evidencia_cron_e_background_e_hook_ausente(self):
        with mock.patch.object(
            probe.subprocess, "run", side_effect=self.fake_muse()
        ):
            result = probe.probe_session_tools(timeout=5, model=MODEL, effort=EFFORT)
        self.assertEqual(result["probe"], "session_tools")
        self.assertFalse(result["ok"])
        self.assertEqual(
            result["evidence"]["capabilities"],
            {"cron_create": True, "background_wake": True, "end_of_turn_hook": False},
        )
        cron = result["evidence"]["cron_create"]
        self.assertTrue(cron["ok"])
        self.assertTrue(cron["evidence"]["cron_created"])
        self.assertTrue(cron["evidence"]["cron_listed"])
        self.assertEqual(cron["evidence"]["cadence"], "7,37 * * * *")
        self.assertNotIn("abc12345", json.dumps(result))
        bg = result["evidence"]["background_wake"]
        self.assertTrue(bg["ok"])
        self.assertTrue(bg["evidence"]["background_running"])
        self.assertTrue(bg["evidence"]["marker_written"])
        self.assertTrue(bg["evidence"]["woke_after_turn"])
        hook = result["evidence"]["end_of_turn_hook"]
        self.assertFalse(hook["ok"])
        self.assertEqual(hook["evidence"]["plugins_installed"], 0)
        self.assertIn("hook de fim de turno", result["degraded_to"])
        self.assertIsNone(cron["degraded_to"])
        self.assertIsNone(bg["degraded_to"])
        self.assertTrue(hook["degraded_to"])

    def test_session_tools_hook_confirma_quando_ha_ferramenta(self):
        with mock.patch.object(
            probe.subprocess, "run", side_effect=self.fake_muse(hook_ok=True)
        ):
            result = probe.probe_session_tools(timeout=5, model=MODEL, effort=EFFORT)
        self.assertTrue(result["ok"])
        self.assertIsNone(result["degraded_to"])
        self.assertTrue(result["evidence"]["end_of_turn_hook"]["ok"])

    def test_session_tools_degrada_cron_e_background_quando_falham(self):
        with mock.patch.object(
            probe.subprocess, "run",
            side_effect=self.fake_muse(cron_ok=False, bg_ok=False, hook_ok=False),
        ):
            result = probe.probe_session_tools(timeout=5, model=MODEL, effort=EFFORT)
        self.assertFalse(result["ok"])
        caps = result["evidence"]["capabilities"]
        self.assertEqual(
            caps,
            {"cron_create": False, "background_wake": False, "end_of_turn_hook": False},
        )
        degraded = result["degraded_to"]
        self.assertIn("cron_create", degraded)
        self.assertIn("segundo plano", degraded)
        self.assertIn("hook de fim de turno", degraded)
        self.assertFalse(result["evidence"]["cron_create"]["evidence"]["cron_listed"])
        self.assertFalse(result["evidence"]["background_wake"]["evidence"]["marker_written"])


class WakeProbeTests(unittest.TestCase):
    class FakeSession:
        def __init__(self, wait_result=True):
            self.session_id = "01a27f6b-d001-7883-bad5-3c05c2a8e832"
            self.wait_result = wait_result
            self.closed = False
            self.wait_calls = 0

        def wait_for(self, token, timeout):
            self.wait_calls += 1
            return self.wait_result

        def close(self):
            self.closed = True

    def test_wake_confirma_entrega_quando_session_message_aceita(self):
        session = self.FakeSession(wait_result=True)
        calls = []

        def fake_open(model, effort, timeout):
            return session

        def fake_run(argv, **kwargs):
            calls.append(argv)
            self.assertEqual(argv[:3], ["muse", "session-message", "send"])
            self.assertEqual(opt(argv, "--target"), session.session_id)
            self.assertIn(probe.WAKE_TOKEN, kwargs.get("input", ""))
            return completed(
                argv, 0,
                json.dumps({"schema_version": 1, "status": "accepted", "receipts": []}),
            )

        with (
            mock.patch.object(probe, "open_live_tui_session", side_effect=fake_open),
            mock.patch.object(probe.subprocess, "run", side_effect=fake_run),
        ):
            result = probe.probe_wake(timeout=5, model=MODEL, effort=EFFORT)
        self.assertTrue(result["ok"])
        self.assertIsNone(result["degraded_to"])
        self.assertTrue(result["evidence"]["session_visible"])
        self.assertTrue(result["evidence"]["delivered"])
        self.assertTrue(session.closed)
        self.assertEqual(len(calls), 1)

    def test_wake_sender_unverified_degrada_para_sentinela_e_aviso(self):
        session = self.FakeSession(wait_result=True)

        def fake_run(argv, **kwargs):
            return completed(
                argv,
                1,
                json.dumps({
                    "schema_version": 1,
                    "status": "unavailable",
                    "error_code": "sender_unverified",
                    "receipts": [],
                }),
                "session-message send failed: sender_unverified",
            )

        with (
            mock.patch.object(probe, "open_live_tui_session", return_value=session),
            mock.patch.object(probe.subprocess, "run", side_effect=fake_run),
        ):
            result = probe.probe_wake(timeout=5, model=MODEL, effort=EFFORT)
        self.assertFalse(result["ok"])
        self.assertEqual(result["evidence"]["error_code"], "sender_unverified")
        self.assertFalse(result["evidence"]["delivered"])
        self.assertEqual(session.wait_calls, 0)
        self.assertTrue(session.closed)
        self.assertIn("sentinela externa", result["degraded_to"])
        self.assertIn("aviso ao autor", result["degraded_to"])

    def test_wake_falha_ao_abrir_tui_nao_levanta_excecao(self):
        with mock.patch.object(
            probe, "open_live_tui_session", side_effect=RuntimeError("sem tui")
        ):
            result = probe.probe_wake(timeout=5, model=MODEL, effort=EFFORT)
        self.assertFalse(result["ok"])
        self.assertIn("sem tui", result["evidence"]["error"])
        self.assertIn("sentinela externa", result["degraded_to"])


class CliContractTests(unittest.TestCase):
    def test_cli_imprime_json_contrato_e_codigos(self):
        payload = json.dumps({
            "schemaVersion": 1,
            "allowance": {
                "window": {"usedPercent": 10, "resetsAtMs": 1},
                "weekly": {"usedPercent": 20, "resetsAtMs": 2},
            },
        })
        with mock.patch.object(
            probe.subprocess, "run", return_value=completed(["muse"], 0, payload)
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = probe.main(["usage", "--timeout", "5"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(set(data), {"probe", "ok", "evidence", "degraded_to"})
        self.assertTrue(data["ok"])
        with mock.patch.object(
            probe.subprocess, "run",
            return_value=completed(["muse"], 2, "", "falhou"),
        ):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = probe.main(["usage"])
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(out.getvalue())["ok"])

    def test_cli_aceita_session_tools_e_alias_com_hifen(self):
        parser = probe.build_parser()
        self.assertEqual(parser.parse_args(["session_tools"]).probe, "session_tools")
        self.assertEqual(parser.parse_args(["session-tools"]).probe, "session-tools")


if __name__ == "__main__":
    unittest.main()
