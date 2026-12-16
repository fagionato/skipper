#!/usr/bin/env python3
"""Regressão da espera por evento (sk_wait.py); sem modelo, rede ou Paseo real."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
WAIT = SCRIPTS / "sk_wait.py"


def call(*args, env=None):
    result = subprocess.run([sys.executable, str(WAIT), *args], capture_output=True, text=True,
                            env={**os.environ, **(env or {})})
    return result.returncode, json.loads(result.stdout or "{}")


class WaitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp.name)
        self.set_status("running")
        self.children = []

    def tearDown(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait()
        self.tmp.cleanup()

    def set_status(self, status):
        (self.run_dir / "state.json").write_text(json.dumps({"status": status}), encoding="utf-8")

    def spawn(self, seconds):
        child = subprocess.Popen(["sleep", str(seconds)])
        self.children.append(child)
        return child

    def test_processo_encerrado_mesmo_zumbi_conta_como_terminado(self):
        short = self.spawn(0.2)
        long = self.spawn(30)
        time.sleep(0.5)  # `short` terminou e não foi colhido: fica zumbi deste processo
        code, out = call("--run", str(self.run_dir), "--pid", str(short.pid), "--pid", str(long.pid),
                         "--interval", "0.1", "--timeout", "5")
        self.assertEqual(code, 0)
        self.assertEqual(out["finished"], [{"pid": str(short.pid)}])
        self.assertEqual(out["running"], [{"pid": str(long.pid)}])

    def test_acorda_quando_o_processo_termina(self):
        child = self.spawn(0.6)
        started = time.monotonic()
        code, out = call("--run", str(self.run_dir), "--pid", str(child.pid), "--interval", "0.1",
                         "--timeout", "10")
        self.assertEqual(code, 0)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(out["finished"], [{"pid": str(child.pid)}])

    def test_teto_da_chamada_devolve_3(self):
        child = self.spawn(30)
        code, out = call("--run", str(self.run_dir), "--pid", str(child.pid), "--interval", "0.1",
                         "--timeout", "0.4")
        self.assertEqual(code, 3)
        self.assertTrue(out["timeout"])

    def test_run_fora_de_running_para_a_espera(self):
        child = self.spawn(30)
        self.set_status("waiting_user")
        code, out = call("--run", str(self.run_dir), "--pid", str(child.pid), "--timeout", "5")
        self.assertEqual(code, 20)
        self.assertEqual(out["run_status"], "waiting_user")

    def test_sem_alvo_e_erro_de_uso(self):
        code, out = call("--run", str(self.run_dir))
        self.assertEqual(code, 2)
        self.assertIn("error", out)

    def test_agente_paseo_ocioso_conta_como_terminado(self):
        fake = self.run_dir / "paseo"
        fake.write_text("#!/bin/sh\n"
                        "if [ \"$2\" = busy ]; then echo '{\"Status\": \"running\"}'; "
                        "else echo '{\"Status\": \"idle\"}'; fi\n", encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        code, out = call("--run", str(self.run_dir), "--paseo-agent", "busy", "--paseo-agent", "done",
                         "--interval", "0.1", "--timeout", "5", env={"SKIPPER_PASEO_BIN": str(fake)})
        self.assertEqual(code, 0)
        self.assertEqual(out["finished"], [{"paseo": "done"}])
        self.assertEqual(out["running"], [{"paseo": "busy"}])

    def fake_paseo(self, script):
        fake = self.run_dir / "paseo"
        fake.write_text("#!/bin/sh\n" + script, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        return {"SKIPPER_PASEO_BIN": str(fake)}

    def test_status_desconhecido_do_paseo_segue_aguardando(self):
        env = self.fake_paseo("echo '{\"Status\": \"thinking\"}'\n")
        code, out = call("--run", str(self.run_dir), "--paseo-agent", "a", "--interval", "0.1",
                         "--timeout", "0.4", env=env)
        self.assertEqual(code, 3)

    def test_erro_persistente_do_paseo_vira_saida_2_depois_de_tolerar(self):
        env = self.fake_paseo("echo falhou >&2; exit 1\n")
        code, out = call("--run", str(self.run_dir), "--paseo-agent", "a", "--interval", "0.05",
                         "--timeout", "5", env=env)
        self.assertEqual(code, 2)
        self.assertIn("falhou", out["error"])

    def test_paseo_ausente_state_ausente_e_pid_invalido_sao_erro_de_uso(self):
        code, _ = call("--run", str(self.run_dir), "--paseo-agent", "a",
                       env={"SKIPPER_PASEO_BIN": str(self.run_dir / "nao-existe")})
        self.assertEqual(code, 2)
        code, _ = call("--run", str(self.run_dir / "sem-run"), "--pid", "1")
        self.assertEqual(code, 2)
        for pid in ("0", "-5"):
            code, _ = call("--run", str(self.run_dir), "--pid", pid)
            self.assertEqual(code, 2, pid)


if __name__ == "__main__":
    unittest.main()
