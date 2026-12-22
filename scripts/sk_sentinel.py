#!/usr/bin/env python3
"""Sentinela do Skipper: processo fora da sessão que só OBSERVA o run.

Uso: sk_sentinel.py --run D [--poll 300] [--stall 3600] [--once] [--dry-run]

Sem modelo e sem rede além do notify.sh. Nunca grava state.json (só sentinel.log e o lock
sentinel.lock/). Avisa o autor quando não há sinal de vida do run por mais de --stall
segundos, quando um run com recovery.mode == "cron" passa de 2× a cadência desde o
mais recente entre o arm e o último sinal de vida, sem primeiro claim e sem agente
externo ativo (cron_missed), ou quando a espera de cota deveria ter acabado e a
sessão não acordou.
Uma notificação por episódio, repetida com 2 h e 6 h de estagnação contínua; após 24 h
notifica uma última vez e sai. Sai 0 quando o run deixa de estar running.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

POLL_SECONDS = 300
STALL_SECONDS = 3600
QUOTA_WAKE_GRACE_SECONDS = 600
DEFAULT_CRON_CADENCE_SECONDS = 1800
RUNNER_COMMAND_MARKERS = (
    "sk_opencode_runner",
    "sk_codex_runner",
    "sk_claude_runner",
    "sk_muse_runner",
)
# Idade da estagnação (s) em que se notifica; a última também encerra a sentinela.
NOTIFY_TIERS = (0, 2 * 3600, 6 * 3600, 24 * 3600)
FINAL_TIER = NOTIFY_TIERS[-1]
REASONS = {
    "stalled": "o run está parado",
    "cron_missed": "o cron da sessão não executou o claim em 2× a cadência",
    "quota_wake_missed": "a espera de cota acabou e a sessão não acordou",
    "limit_wake_missed": "a espera por limite/cota acabou e a sessão não acordou",
}


def log(run_dir, text):
    stamp = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        with open(run_dir / "sentinel.log", "a", encoding="utf-8") as fh:
            fh.write(f"{stamp} {text}\n")
    except OSError:
        pass


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OverflowError, ValueError):
        return False
    return True


def process_command(pid):
    """Linha de comando do PID; None se `ps` não estiver disponível."""
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def runner_pid_alive(pid):
    """PID vivo e, quando possível, pertencente a um runner do Skipper."""
    if not pid_alive(pid):
        return False
    command = process_command(pid)
    if command is None:
        return True
    return bool(command) and any(marker in command for marker in RUNNER_COMMAND_MARKERS)


def acquire_lock(run_dir):
    """Lock por mkdir atômico; lock de pid morto é reaproveitado. False se já há instância."""
    lock = run_dir / "sentinel.lock"
    for _ in range(2):
        try:
            lock.mkdir()
        except FileExistsError:
            try:
                pid = int((lock / "pid").read_text().strip())
            except (OSError, ValueError):
                pid = None
            if pid is not None and pid_alive(pid):
                return False
            shutil.rmtree(lock, ignore_errors=True)
            continue
        (lock / "pid").write_text(str(os.getpid()))
        return True
    return False


def release_lock(run_dir):
    lock = run_dir / "sentinel.lock"
    try:
        if int((lock / "pid").read_text().strip()) == os.getpid():
            shutil.rmtree(lock, ignore_errors=True)
    except (OSError, ValueError):
        pass


def mtime(path):
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def tree_mtime(directory):
    """mtime mais recente entre os arquivos (recursivo) de um diretório."""
    newest = 0.0
    try:
        for root, _dirs, files in os.walk(directory):
            for name in files:
                newest = max(newest, mtime(Path(root) / name))
    except OSError:
        pass
    return newest


def gitdir_of(worktree):
    git = Path(worktree) / ".git"
    if git.is_dir():
        return git
    try:
        text = git.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    target = Path(text.split(":", 1)[1].strip())
    return target if target.is_absolute() else (Path(worktree) / target).resolve()


def current_worktree(state):
    current = state.get("current_us")
    for item in state.get("queue") or []:
        if isinstance(item, dict) and item.get("id") == current:
            worktree = item.get("worktree")
            if worktree and Path(worktree).exists():
                return Path(worktree)
    return None


def last_sign_of_life(run_dir, state):
    """Maior entre heartbeat, state.json/RUN_LOG.md, evidence/, external-agents/ e a worktree."""
    beat = state.get("last_heartbeat_epoch")
    life = float(beat) if isinstance(beat, (int, float)) and not isinstance(beat, bool) else 0.0
    life = max(life, mtime(run_dir / "state.json"), mtime(run_dir / "RUN_LOG.md"))
    for name in ("evidence", "external-agents"):
        life = max(life, tree_mtime(run_dir / name))
    worktree = current_worktree(state)
    gitdir = gitdir_of(worktree) if worktree else None
    if gitdir:
        for name in ("HEAD", "index", "logs/HEAD"):
            life = max(life, mtime(gitdir / name))
    return life


def quota_wake_at(state):
    quota = state.get("quota") or {}
    wake_at = (quota.get("wait") or {}).get("wake_at")
    if quota.get("paused") and isinstance(wake_at, (int, float)) and not isinstance(wake_at, bool):
        return wake_at
    return None


def limit_wake_at(state):
    waiting = state.get("waiting") if isinstance(state, dict) else None
    if isinstance(waiting, dict) and waiting.get("reason") in ("quota_wait", "rate_limit"):
        wake_at = waiting.get("reset_at_epoch")
        if (
            isinstance(wake_at, (int, float))
            and not isinstance(wake_at, bool)
            and math.isfinite(wake_at)
        ):
            return wake_at
    return None


def cron_missed_deadline(state, life=None):
    """Prazo (último sinal de vida/arm + 2× cadência) sem primeiro claim, ou None."""
    rec = state.get("recovery") if isinstance(state, dict) else None
    if not isinstance(rec, dict) or rec.get("mode") != "cron":
        return None
    first_epoch = rec.get("first_claim_epoch")
    if isinstance(first_epoch, (int, float)) and not isinstance(first_epoch, bool):
        return None
    if isinstance(rec.get("first_claim_at"), str) and rec["first_claim_at"].strip():
        return None
    armed = rec.get("armed_at_epoch")
    if not isinstance(armed, (int, float)) or isinstance(armed, bool):
        raw = rec.get("armed_at")
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            from datetime import datetime

            armed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    cadence = rec.get("poll_seconds", DEFAULT_CRON_CADENCE_SECONDS)
    if (
        not isinstance(cadence, (int, float))
        or isinstance(cadence, bool)
        or cadence <= 0
    ):
        cadence = DEFAULT_CRON_CADENCE_SECONDS
    base = float(armed)
    if (
        isinstance(life, (int, float))
        and not isinstance(life, bool)
        and math.isfinite(life)
    ):
        base = max(base, float(life))
    return base + 2 * float(cadence)


def has_active_external_agent(run_dir):
    """True se há registro de agente externo com status running e PID vivo."""
    directory = Path(run_dir) / "external-agents"
    try:
        paths = sorted(directory.glob("*.json"))
    except OSError:
        return False
    for path in paths:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict) or record.get("status") != "running":
            continue
        pid = record.get("pid")
        if (
            isinstance(pid, int)
            and not isinstance(pid, bool)
            and pid > 0
            and runner_pid_alive(pid)
        ):
            return True
    return False


def assess(state, life, now, stall, active_agent=False):
    """None (saudável) ou o motivo da estagnação: 'stalled' | 'cron_missed' |
    'quota_wake_missed' | 'limit_wake_missed'."""
    wake_at = quota_wake_at(state)
    if wake_at is not None:
        if now <= wake_at + QUOTA_WAKE_GRACE_SECONDS:
            return None
        if life < wake_at:
            return "quota_wake_missed"
    limit_wake = limit_wake_at(state)
    if limit_wake is not None:
        if now <= limit_wake + QUOTA_WAKE_GRACE_SECONDS:
            return None
        if life < limit_wake:
            return "limit_wake_missed"
    deadline = cron_missed_deadline(state, life)
    if deadline is not None and now >= deadline and not active_agent:
        return "cron_missed"
    return "stalled" if now - life > stall else None


def stagnation_since(state, life, reason):
    """Instante em que a estagnação começou (base da idade e dos degraus de aviso)."""
    if reason == "quota_wake_missed":
        return max(life, quota_wake_at(state) + QUOTA_WAKE_GRACE_SECONDS)
    if reason == "limit_wake_missed":
        return max(life, limit_wake_at(state) + QUOTA_WAKE_GRACE_SECONDS)
    if reason == "cron_missed":
        return life
    return life


def human(seconds):
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} min"
    return f"{minutes // 60} h {minutes % 60:02d} min"


def message(run_dir, state, reason, age):
    if reason == "cron_missed":
        return (
            f"Run {state.get('run_id') or run_dir.name}: {REASONS[reason]} ({reason}), "
            f"sem sinal de vida há {human(age)} e sem primeiro claim desde o arm. "
            "Confira a sessão/cron e diga `/skipper continuar` "
            "(degradação: sentinela externa + aviso ao autor)."
        )
    return (
        f"Run {state.get('run_id') or run_dir.name}: {REASONS[reason]} ({reason}), "
        f"sem sinal de vida há {human(age)}. "
        "Abra a sessão do orquestrador e diga `/skipper continuar`."
    )


class Episode:
    """Estagnação contínua; sinal de vida novo zera."""

    def __init__(self):
        self.since = None
        self.sent = set()

    def reset(self):
        self.since, self.sent = None, set()


def due_tier(episode, age):
    pending = [t for t in NOTIFY_TIERS if t <= age and t not in episode.sent]
    return max(pending) if pending else None


def step(run_dir, episode, now, stall, dry_run, notifier):
    """Uma passada. Retorna 'continue' ou 'exit'; nunca grava o state.json."""
    try:
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        log(run_dir, "state.json ausente; encerrando")
        return "exit"
    except (OSError, ValueError):
        log(run_dir, "state.json ilegível nesta passada; tentando de novo")
        return "continue"
    if state.get("status") != "running":
        log(run_dir, f"run {state.get('status')}; encerrando")
        return "exit"
    life = last_sign_of_life(run_dir, state)
    reason = assess(
        state, life, now, stall, active_agent=has_active_external_agent(run_dir)
    )
    if reason is None:
        episode.reset()
        return "continue"
    since = stagnation_since(state, life, reason)
    if episode.since is not None and since > episode.since:
        episode.reset()  # houve sinal de vida novo entre as passadas
    episode.since = since
    age = max(0.0, now - since)
    tier = due_tier(episode, age)
    if tier is None:
        return "continue"
    episode.sent.update(t for t in NOTIFY_TIERS if t <= tier)
    text = message(run_dir, state, reason, age)
    if dry_run:
        log(run_dir, f"DRY-RUN notificaria: {text}")
    else:
        log(run_dir, f"notificando: {text}")
        notifier(run_dir, "sentinela", text)
    if tier == FINAL_TIER:
        log(run_dir, "24 h de estagnação contínua; encerrando")
        return "exit"
    return "continue"


def run(run_dir, poll, stall, once=False, dry_run=False, clock=time.time, sleeper=time.sleep, notifier=None):
    if notifier is None:
        import sk_state

        notifier = sk_state.notify
    if not acquire_lock(run_dir):
        print("sk_sentinel: já existe uma sentinela ativa neste run")
        return 0
    try:
        log(run_dir, f"sentinela iniciada (poll {poll:g}s, stall {stall:g}s, pid {os.getpid()})")
        episode = Episode()
        while True:
            if step(run_dir, episode, clock(), stall, dry_run, notifier) == "exit" or once:
                return 0
            sleeper(poll)
    finally:
        release_lock(run_dir)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--poll", type=float, default=POLL_SECONDS)
    parser.add_argument("--stall", type=float, default=STALL_SECONDS)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if not (args.run / "state.json").is_file():
        parser.error("run sem state.json")
    for name in ("poll", "stall"):
        if getattr(args, name) < 1 or not math.isfinite(getattr(args, name)):
            parser.error(f"--{name} deve ser finito e >= 1 segundo")
    return run(args.run.resolve(), args.poll, args.stall, args.once, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
