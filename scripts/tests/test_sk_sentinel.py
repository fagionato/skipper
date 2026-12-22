#!/usr/bin/env python3
"""Sentinela da skipper: funções puras, lock e episódios de aviso (sem rede/modelo)."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import sk_sentinel as sentinel

NOW = 1800000000


def touch(path, epoch):
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("x")
    os.utime(path, (epoch, epoch))


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.run_dir = Path(self.temporary.name)
        self.state = {"run_id": "r1", "status": "running", "queue": [], "last_heartbeat_epoch": NOW - 7200}
        self.write(self.state, NOW - 7200)

    def write(self, state, mtime):
        self.state = state
        path = self.run_dir / "state.json"
        path.write_text(json.dumps(state))
        os.utime(path, (mtime, mtime))

    def aged(self, seconds):
        """Atualiza state.json para um mtime há `seconds` de NOW e remove outros sinais."""
        self.write(self.state, NOW - seconds)


class LockTests(Fixture):
    def test_second_instance_refused_and_dead_pid_reused(self):
        self.assertTrue(sentinel.acquire_lock(self.run_dir))
        self.assertFalse(sentinel.acquire_lock(self.run_dir))
        sentinel.release_lock(self.run_dir)
        self.assertFalse((self.run_dir / "sentinel.lock").exists())
        lock = self.run_dir / "sentinel.lock"
        lock.mkdir()
        (lock / "pid").write_text("999999999")
        self.assertTrue(sentinel.acquire_lock(self.run_dir))
        self.assertEqual((lock / "pid").read_text(), str(os.getpid()))
        sentinel.release_lock(self.run_dir)
        lock.mkdir()
        (lock / "pid").write_text(str(10**30))
        self.assertTrue(sentinel.acquire_lock(self.run_dir))
        sentinel.release_lock(self.run_dir)

    def test_run_exits_zero_when_already_running(self):
        sentinel.acquire_lock(self.run_dir)
        notified = []
        code = sentinel.run(self.run_dir, 1, 1, once=True, notifier=lambda *a: notified.append(a))
        self.assertEqual((code, notified), (0, []))
        self.assertTrue((self.run_dir / "sentinel.lock").exists())


class SignOfLifeTests(Fixture):
    def test_takes_the_maximum_over_all_sources(self):
        self.assertEqual(sentinel.last_sign_of_life(self.run_dir, self.state), NOW - 7200)
        touch(self.run_dir / "RUN_LOG.md", NOW - 5000)
        touch(self.run_dir / "evidence" / "a" / "x.log", NOW - 4000)
        touch(self.run_dir / "external-agents" / "y.log", NOW - 3000)
        self.assertEqual(sentinel.last_sign_of_life(self.run_dir, self.state), NOW - 3000)
        self.state["last_heartbeat_epoch"] = NOW - 100
        self.assertEqual(sentinel.last_sign_of_life(self.run_dir, self.state), NOW - 100)

    def test_worktree_gitdir_file_is_followed(self):
        worktree = self.run_dir / "wt"
        gitdir = self.run_dir / "gitdirs" / "wt"
        worktree.mkdir()
        (worktree / ".git").write_text(f"gitdir: {gitdir}\n")
        touch(gitdir / "logs" / "HEAD", NOW - 50)
        touch(gitdir / "index", NOW - 900)
        self.state.update(current_us="US-1", queue=[{"id": "US-1", "worktree": str(worktree)}])
        self.assertEqual(sentinel.last_sign_of_life(self.run_dir, self.state), NOW - 50)
        self.state["current_us"] = "US-2"  # sem worktree para a unidade atual
        self.assertEqual(sentinel.last_sign_of_life(self.run_dir, self.state), NOW - 7200)


class ActiveAgentTests(Fixture):
    def write_agent(self, name, data):
        path = self.run_dir / "external-agents" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    @mock.patch.object(
        sentinel, "process_command", return_value="python3 sk_opencode_runner.py run"
    )
    def test_running_com_pid_vivo_conta_como_ativo(self, _process_command):
        self.write_agent("US-1.json", {"status": "running", "pid": os.getpid()})
        self.assertTrue(sentinel.has_active_external_agent(self.run_dir))
        self.write_agent("US-1.json", {"status": "completed", "pid": os.getpid()})
        self.assertFalse(sentinel.has_active_external_agent(self.run_dir))
        self.write_agent("US-1.json", {"status": "running", "pid": 999999999})
        self.assertFalse(sentinel.has_active_external_agent(self.run_dir))
        for pid in (0, -1, True, "123", 10**30):
            self.write_agent("US-1.json", {"status": "running", "pid": pid})
            self.assertFalse(sentinel.has_active_external_agent(self.run_dir))
        (self.run_dir / "external-agents" / "quebrado.json").write_text("{", encoding="utf-8")
        self.assertFalse(sentinel.has_active_external_agent(self.run_dir))

    def test_runner_pid_alive_confere_linha_de_comando(self):
        with mock.patch.object(
            sentinel, "process_command", return_value="python3 sk_opencode_runner.py run"
        ):
            self.assertTrue(sentinel.runner_pid_alive(os.getpid()))
        with mock.patch.object(sentinel, "process_command", return_value="sleep 300"):
            self.assertFalse(sentinel.runner_pid_alive(os.getpid()))
        with mock.patch.object(sentinel, "process_command", return_value=None):
            self.assertTrue(sentinel.runner_pid_alive(os.getpid()))
        with mock.patch.object(sentinel, "process_command", return_value=""):
            self.assertFalse(sentinel.runner_pid_alive(os.getpid()))
        self.assertFalse(sentinel.runner_pid_alive(999999999))

    def test_pid_invalido_nao_derruba_checagem(self):
        self.assertFalse(sentinel.pid_alive(10**30))


class AssessTests(unittest.TestCase):
    def quota(self, wake_at):
        return {"status": "running", "quota": {"paused": True, "wait": {"wake_at": wake_at}}}

    def test_plain_stall_threshold(self):
        state = {"status": "running"}
        self.assertIsNone(sentinel.assess(state, NOW - 3600, NOW, 3600))
        self.assertEqual(sentinel.assess(state, NOW - 3601, NOW, 3600), "stalled")

    def test_quota_pause_in_time_or_within_grace_is_not_a_stall(self):
        old = NOW - 20000
        self.assertIsNone(sentinel.assess(self.quota(NOW + 5000), old, NOW, 3600))
        self.assertIsNone(sentinel.assess(self.quota(NOW - 599), old, NOW, 3600))

    def test_quota_wake_missed_after_grace_without_new_life(self):
        old = NOW - 20000
        state = self.quota(NOW - 601)
        self.assertEqual(sentinel.assess(state, old, NOW, 3600), "quota_wake_missed")
        self.assertEqual(sentinel.stagnation_since(state, old, "quota_wake_missed"), NOW - 1)
        # sinal de vida depois do despertar: volta à regra comum
        self.assertIsNone(sentinel.assess(state, NOW - 100, NOW, 3600))


class EpisodeTests(Fixture):
    def setUp(self):
        super().setUp()
        self.sent = []
        self.episode = sentinel.Episode()

    def step(self, now, dry_run=False, stall=3600):
        return sentinel.step(
            self.run_dir, self.episode, now, stall, dry_run,
            lambda run_dir, tag, text: self.sent.append((tag, text)),
        )

    def test_cron_missed_apos_duas_cadencias_sem_primeiro_claim(self):
        def cron_state(armed, **extra):
            return {
                "status": "running",
                "recovery": {
                    "mode": "cron",
                    "armed_at_epoch": armed,
                    "poll_seconds": 1800,
                    **extra,
                },
            }

        stale_life = NOW - 7200
        state = cron_state(NOW - 3601)
        # Sinal de vida recente (inclusive agente trabalhando) adia o prazo.
        self.assertIsNone(sentinel.assess(state, NOW - 10, NOW, 3600))
        self.assertEqual(
            sentinel.assess(state, stale_life, NOW, 3600), "cron_missed"
        )
        self.assertEqual(
            sentinel.stagnation_since(state, stale_life, "cron_missed"), stale_life
        )
        within = cron_state(NOW - 3599)
        self.assertIsNone(sentinel.assess(within, stale_life, NOW, 10000))
        claimed = cron_state(NOW - 7200, first_claim_epoch=NOW - 1000)
        self.assertIsNone(sentinel.assess(claimed, NOW - 10, NOW, 3600))
        paused = {
            **cron_state(NOW - 7200),
            "quota": {"paused": True, "wait": {"wake_at": NOW + 1000}},
        }
        self.assertIsNone(sentinel.assess(paused, stale_life, NOW, 3600))
        # Agente ativo suprime cron_missed; sem sinal de vida ainda pode ser stalled.
        self.assertEqual(
            sentinel.assess(state, stale_life, NOW, 3600, active_agent=True),
            "stalled",
        )
        self.assertIsNone(
            sentinel.assess(state, stale_life, NOW, 20000, active_agent=True)
        )

    def test_step_nao_notifica_cron_missed_com_sinal_de_vida_recente(self):
        self.state.update({
            "recovery": {
                "mode": "cron",
                "armed_at_epoch": NOW - 3601,
                "poll_seconds": 1800,
            },
            "last_heartbeat_epoch": NOW - 10,
        })
        self.write(self.state, NOW - 10)
        self.assertEqual(self.step(NOW), "continue")
        self.assertEqual(self.sent, [])

    def test_step_notifica_cron_missed_com_motivo_e_pedido_de_retomada(self):
        self.state.update({
            "recovery": {
                "mode": "cron",
                "armed_at_epoch": NOW - 3601,
                "poll_seconds": 1800,
            },
            "last_heartbeat_epoch": NOW - 3601,
        })
        self.write(self.state, NOW - 3601)
        self.assertEqual(self.step(NOW), "continue")
        self.assertEqual(len(self.sent), 1)
        tag, text = self.sent[0]
        self.assertEqual(tag, "sentinela")
        self.assertIn("cron_missed", text)
        self.assertIn("2× a cadência", text)
        self.assertIn("sem sinal de vida há", text)
        self.assertIn("sem primeiro claim", text)
        self.assertIn("/skipper continuar", text)
        self.assertIn("sentinela externa + aviso ao autor", text)
        self.assertNotIn("há 0 min", text)

    def test_agente_ativo_suprime_cron_missed_mas_nao_stalled(self):
        self.state.update({
            "recovery": {
                "mode": "cron",
                "armed_at_epoch": NOW - 7200,
                "poll_seconds": 1800,
            },
            "last_heartbeat_epoch": NOW - 3700,
        })
        self.write(self.state, NOW - 3700)
        agent = self.run_dir / "external-agents" / "US-1.json"
        agent.parent.mkdir(parents=True, exist_ok=True)
        agent.write_text(
            json.dumps({"status": "running", "pid": os.getpid()}), encoding="utf-8"
        )
        os.utime(agent, (NOW - 3700, NOW - 3700))
        with mock.patch.object(
            sentinel, "process_command", return_value="python3 sk_opencode_runner.py run"
        ):
            self.assertEqual(self.step(NOW, stall=10000), "continue")
            self.assertEqual(self.sent, [])
            self.assertEqual(self.step(NOW), "continue")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("stalled", self.sent[0][1])
        self.assertNotIn("cron_missed", self.sent[0][1])

    def test_transicao_stalled_para_cron_missed_nao_duplica_aviso(self):
        self.state.update({
            "recovery": {
                "mode": "cron",
                "armed_at_epoch": NOW - 7200,
                "poll_seconds": 1800,
            },
            "last_heartbeat_epoch": NOW - 3700,
        })
        self.write(self.state, NOW - 3700)
        # Antes do prazo do cron_missed (NOW-100), mas já além do stall de 3000 s.
        self.assertEqual(self.step(NOW - 500, stall=3000), "continue")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("stalled", self.sent[0][1])
        # O prazo vence sem sinal de vida novo: é o mesmo episódio, não duplica.
        self.assertEqual(self.step(NOW, stall=3000), "continue")
        self.assertEqual(len(self.sent), 1)

    def test_one_notification_per_episode_then_2h_6h_and_final_24h(self):
        life = NOW - 7200  # heartbeat e state.json envelhecidos
        self.assertEqual(self.step(life + 3700), "continue")
        self.assertEqual(len(self.sent), 1)
        tag, text = self.sent[0]
        self.assertEqual(tag, "sentinela")
        self.assertIn("r1", text)
        self.assertIn("stalled", text)
        self.assertIn("/skipper continuar", text)
        self.step(life + 3800)
        self.assertEqual(len(self.sent), 1)
        self.step(life + 7300)
        self.assertEqual(len(self.sent), 2)
        self.step(life + 6 * 3600 + 1)
        self.assertEqual(len(self.sent), 3)
        self.step(life + 7 * 3600)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.step(life + 24 * 3600), "exit")
        self.assertEqual(len(self.sent), 4)

    def test_new_sign_of_life_zeroes_the_episode(self):
        life = NOW - 7200
        self.step(life + 3700)
        self.assertEqual(len(self.sent), 1)
        newer = life + 4000
        touch(self.run_dir / "RUN_LOG.md", newer)
        self.assertEqual(self.step(newer + 100), "continue")
        self.assertIsNone(self.episode.since)
        self.step(newer + 3700)
        self.assertEqual(len(self.sent), 2)

    def test_dry_run_only_logs_and_never_writes_state(self):
        before = (self.run_dir / "state.json").read_bytes()
        self.step(NOW, dry_run=True)
        self.assertEqual(self.sent, [])
        self.assertIn("DRY-RUN", (self.run_dir / "sentinel.log").read_text())
        self.assertEqual((self.run_dir / "state.json").read_bytes(), before)

    def test_quota_wake_missed_notifies_with_reason(self):
        self.state["quota"] = {"paused": True, "wait": {"wake_at": NOW - 700}}
        self.write(self.state, NOW - 7200)
        self.step(NOW)
        self.assertIn("quota_wake_missed", self.sent[0][1])
        self.write(self.state, NOW - 7200)
        self.sent.clear()
        # ainda dentro do prazo de espera: nada
        self.state["quota"]["wait"]["wake_at"] = NOW + 600
        self.write(self.state, NOW - 7200)
        self.episode.reset()
        self.step(NOW)
        self.assertEqual(self.sent, [])

    def test_non_running_status_exits(self):
        self.state["status"] = "merged"
        self.write(self.state, NOW)
        self.assertEqual(self.step(NOW), "exit")
        self.assertEqual(self.sent, [])

    def test_run_once_does_one_pass_and_releases_lock(self):
        sleeps = []
        code = sentinel.run(
            self.run_dir, 5, 1, once=True, dry_run=True,
            clock=lambda: NOW, sleeper=sleeps.append, notifier=lambda *a: None,
        )
        self.assertEqual((code, sleeps), (0, []))
        self.assertFalse((self.run_dir / "sentinel.lock").exists())


if __name__ == "__main__":
    unittest.main()
