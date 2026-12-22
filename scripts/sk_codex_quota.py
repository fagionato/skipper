#!/usr/bin/env python3
"""Entrega a pausa por cota ao hook Stop do próprio Codex."""

import argparse
import fcntl
import json
import math
import os
import sys
import time
import unicodedata
import uuid
from pathlib import Path

import sk_config
import sk_quota
import sk_state


PAUSE_TEMPLATE = "Aguardando a renovação da cota do Skipper ({project})."


def _single_line(value):
    return " ".join(unicodedata.normalize("NFC", str(value)).split())


def pause_message(project_name):
    return PAUSE_TEMPLATE.format(project=_single_line(project_name))


def owns_run(state, session):
    orchestrator = state.get("orchestrator") or {}
    recovery = state.get("recovery") or {}
    return (
        bool(session)
        and state.get("status") == "running"
        and orchestrator.get("harness") == "codex"
        and orchestrator.get("session_id") == session
        and recovery.get("mode") == "heartbeat"
        and recovery.get("session") == session
        and bool(recovery.get("automation_id"))
    )


def arm(run_dir, session):
    with sk_state.file_lock(run_dir):
        state = sk_state.load_state(run_dir)
        quota = state.get("quota") or {}
        if not owns_run(state, session) or not quota.get("paused"):
            raise ValueError("o run Codex desta sessão precisa estar armado e pausado por cota")
        if not quota.get("heartbeat_schedule"):
            quota["heartbeat_schedule"] = sk_quota.heartbeat_schedule(
                quota.get("blocked") or [], None, time.time()
            )
        state["recovery"]["quota_hook"] = uuid.uuid4().hex
        sk_state.save_state(run_dir, state)
    sk_state.log_line(run_dir, "quota", "pausa entregue ao hook Stop do Codex")


def pending(state, session):
    if owns_run(state, session):
        return state["recovery"].get("quota_hook")
    return None


def wait_for_release(run_dir, session, ticket, wait_seconds, *, check=sk_quota.check,
                     clock=time.time, monotonic=time.monotonic, sleep=time.sleep):
    deadline = monotonic() + wait_seconds
    sk_state.log_line(run_dir, "quota", "hook Stop aguardando renovação de cota")
    while (remaining := deadline - monotonic()) > 0:
        state = sk_state.load_state(run_dir)
        if pending(state, session) != ticket:
            return {}
        quota = state.get("quota") or {}
        if quota.get("paused"):
            now = clock()
            delay = quota["heartbeat_schedule"]["wake_at"] - now
            if delay > 0:
                sleep(min(delay, remaining, sk_quota.SLEEP_SLICE_SECONDS))
                continue

        result = check(run_dir)
        if result["action"] == "stop":
            return {}
        if result["action"] == "wait":
            continue
        with sk_state.file_lock(run_dir):
            state = sk_state.load_state(run_dir)
            if pending(state, session) != ticket:
                return {}
            if (state.get("quota") or {}).get("paused"):
                continue
            automation_id = state["recovery"]["automation_id"]
            del state["recovery"]["quota_hook"]
            sk_state.save_state(run_dir, state)
        sk_state.log_line(run_dir, "quota", "hook Stop devolveu o controle ao Codex")
        return {
            "decision": "block",
            "reason": (
                f"O guard determinístico liberou o run {run_dir}. "
                "Siga a seção Cota e pausa (Codex) da skill skipper para retomar "
                f"do checkpoint. Reative o heartbeat {automation_id} na cadência normal. "
                f"Avisos do guard: {json.dumps(result['warnings'], ensure_ascii=False)}."
            ),
        }
    sk_state.log_line(run_dir, "quota", "tempo máximo do hook Stop atingido; retomada manual")
    return {
        "continue": False,
        "stopReason": "Tempo máximo da espera por cota atingido. Use $skipper continuar.",
    }


def handle_stop(event, root, wait_seconds):
    session = event.get("session_id")
    if event.get("hook_event_name") != "Stop" or not isinstance(session, str) or not session:
        return {}
    message = event.get("last_assistant_message")
    if not isinstance(message, str):
        return {}
    normalized = unicodedata.normalize("NFC", message)
    last_line = normalized.rstrip().splitlines()[-1:]
    if not last_line:
        return {}
    matches = []
    for state_file in root.glob("*/state.json"):
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not (ticket := pending(state, session)):
            continue
        if last_line != [pause_message(sk_state.project_name(state))]:
            continue
        matches.append((state_file.parent, ticket))
    if len(matches) != 1:
        return {}
    run_dir, ticket = matches[0]
    with (run_dir / ".codex-quota-hook.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {}
        return wait_for_release(run_dir, session, ticket, wait_seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    arm_parser = sub.add_parser("arm")
    arm_parser.add_argument("--run", type=Path, required=True)
    hook_parser = sub.add_parser("hook")
    hook_parser.add_argument("--wait-seconds", type=float, required=True)
    hook_parser.add_argument("--root", type=Path,
                             help="raiz de execuções visível ao hook (default: adaptador/env)")
    args = parser.parse_args()
    if args.command == "arm":
        run_dir = args.run.resolve()
        try:
            expected_root = sk_state.default_root().resolve()
        except sk_config.ConfigError as exc:
            parser.error(str(exc))
        if run_dir.parent != expected_root:
            parser.error("o run precisa estar na raiz de execuções visível ao hook")
        try:
            arm(run_dir, os.environ.get("CODEX_THREAD_ID"))
        except ValueError as error:
            parser.error(str(error))
        print(pause_message(sk_state.project_name(sk_state.load_state(run_dir))))
        return
    if not math.isfinite(args.wait_seconds) or args.wait_seconds <= 0:
        parser.error("--wait-seconds deve ser finito e positivo")
    # Consome o evento antes de qualquer saída: o Codex ainda pode estar escrevendo no pipe.
    payload = sys.stdin.read()
    if args.root is not None:
        root = args.root.expanduser()
    else:
        try:
            root = sk_state.default_root()
        except sk_config.ConfigNotFoundError:
            # O hook é global: fora de um projeto Skipper não há o que fazer.
            print("{}")
            return 0
        except sk_config.ConfigError as exc:
            print(f"sk_codex_quota: {exc}", file=sys.stderr)
            return 1
    try:
        response = handle_stop(json.loads(payload), root, args.wait_seconds)
    except SystemExit:
        # No protocolo Stop, exit 2 é um pedido de continuação, inclusive com stderr.
        return 1
    print(json.dumps(response, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
