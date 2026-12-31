#!/usr/bin/env python3
"""Probes baratos do Muse Code como harness orquestrador do Skipper (S7).

Cada subcomando roda um probe isolado em diretório temporário fora de qualquer repo, usa o
modelo/esforço do orquestrador normal de `profiles/agents.toml` (bloco `agents.muse`), prompt
mínimo e timeout curto, e imprime um JSON `{probe, ok, evidence, degraded_to}`:

  catalog        lista de modelos + `muse model-profile show` para os modelos do bloco Muse
  usage          `muse usage --json` legível (schema 1)
  continue       `muse exec --session-id` seguido de outro `muse exec --session-id` na MESMA
                 sessão mantém contexto
  wake           `muse session-message send` para uma sessão TUI viva acorda/entrega mensagem
  session_tools  dentro de uma sessão `muse exec`, verifica por EVIDÊNCIA (efeito/tool_result,
                 não pela palavra do modelo) se há cron_create/agendamento, bash em segundo
                 plano que acorda a sessão após o fim do turno, e hook de fim de turno
  all            roda todos os probes; `evidence.probes` traz o resultado individual

`ok: false` nunca vira suposição: `degraded_to` documenta a degradação correspondente (ver
`skill/references/harness-muse.md`). Saída 0 = probe ok; 1 = capacidade não confirmada ou
erro do probe; 2 = uso inválido (argparse/`--timeout`). Nenhum teste unitário chama o
`muse` real (subprocess é substituído).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

MUSE = "muse"
DEFAULT_TIMEOUT = 90.0
QUICK_TIMEOUT = 20.0
CATALOG_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")
CONTINUE_TOKEN = "PESSEGO-7419"
BG_WAKE_TOKEN = "BG-WAKE-PROBE-OK"
WAKE_TOKEN = "WAKE-PROBE-OK"
HOOK_TOKEN = "HOOK-PROBE-OK"
TOOLS_RE = re.compile(r"^muse\.[a-z_]+$")
ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*(?:\x07|\x1b\\)")

DEGRADED = {
    "catalog": (
        "modelo/esforço Muse não confirmado no catálogo: pare e peça ao autor confirmar o "
        "modelo/esforço antes do init; não suponha suporte"
    ),
    "usage": (
        "leitura `muse usage --json` indisponível: sk_quota mantém a amostra recente com "
        "aviso (nunca 0%) e prossegue degradado"
    ),
    "continue": (
        "continuação da mesma sessão Muse não confirmada: não trate sessão nova como "
        "continuação silenciosa; reconcilie pelo estado e pare para avisar o autor"
    ),
    "wake": (
        "session-message não confirmado a partir do contexto do probe (sem remetente "
        "verificado): retomada degradada para sentinela externa + aviso ao autor (sem "
        "injeção automática de mensagem)"
    ),
    "cron_create": (
        "cron_create/cron_delete da sessão não confirmados: não confie no cron para "
        "retomada; faça degradação para sentinela externa + aviso ao autor e remova "
        "manualmente o job se ficou resíduo"
    ),
    "background_wake": (
        "bash em segundo plano não acordou a sessão: use sk_wait.py em primeiro plano; sem "
        "wake, pausa de cota e retomada degradam para sentinela externa + aviso ao autor"
    ),
    "end_of_turn_hook": (
        "sem hook de fim de turno utilizável: não conte com hook para retomada; use o cron "
        "da sessão (se confirmado) ou sentinela externa + aviso ao autor"
    ),
}


def mask_session(value: str) -> str:
    text = str(value or "")
    if len(text) <= 8:
        return "<sessão-mascarada>"
    return f"{text[:8]}…"


def normal_model_effort() -> tuple[str, str]:
    """Modelo/esforço do orquestrador do nível normal no bloco `agents.muse`."""
    import sk_profiles

    table = sk_profiles.load_table()
    spec = table["agents"]["muse"]["normal"]["orchestrator"]
    return _latest(spec["model"], spec["effort"]), spec["effort"]


def _latest(model, effort):
    import sk_models

    return sk_models.latest_or_same("muse", model, effort) if model.startswith("muse-") else model


def profile_muse_models() -> dict[str, list[str]]:
    """Modelos Muse do bloco `agents.muse` e os esforços usados por papel."""
    import sk_profiles

    table = sk_profiles.load_table()
    required: dict[str, set[str]] = {}
    for levels in table["agents"]["muse"].values():
        for spec in levels.values():
            model = spec.get("model", "")
            if model.startswith("muse-") or "runner" not in spec:
                required.setdefault(_latest(model, spec["effort"]), set()).add(spec["effort"])
    return {model: sorted(efforts) for model, efforts in sorted(required.items())}


def run_cmd(argv, *, timeout, input=None, env=None, cwd=None):
    """Único ponto de subprocess dos probes (substituído nos testes por um falso)."""
    kwargs = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "env": env,
        "cwd": cwd,
    }
    if input is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = input
    try:
        return subprocess.run([str(part) for part in argv], **kwargs)
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(argv, 124, "", f"timeout após {timeout:g}s: {exc}")
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def parse_events(stdout: str) -> list[dict]:
    events = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            item = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(item, dict):
            events.append(item)
    return events


def exec_output(events: list[dict]) -> str:
    deltas = [
        str(event.get("payload", {}).get("text", ""))
        for event in events
        if event.get("payload_type") == "run.output.delta"
        and isinstance(event.get("payload"), dict)
    ]
    if deltas:
        return "".join(deltas)
    terminal = terminal_texts(events)
    return "\n".join(terminal)


def terminal_texts(events: list[dict]) -> list[str]:
    texts = []
    for event in events:
        if event.get("payload_type") != "run.terminal.completed":
            continue
        payload = event.get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("text"), str):
            texts.append(payload["text"])
    return texts


def tool_results(events: list[dict]) -> list[dict]:
    return [
        event.get("payload")
        for event in events
        if event.get("payload_type") == "tool.result"
        and isinstance(event.get("payload"), dict)
    ]


def exec_args(
    model, effort, workspace, prompt_path, session_id, max_steps, no_session_log=False
):
    args = [
        MUSE,
        "exec",
        "--model",
        model,
        "--reasoning-effort",
        effort,
        "--approval-mode",
        "never",
        "--workspace",
        str(workspace),
        "--prompt-file",
        str(prompt_path),
        "--json",
    ]
    if no_session_log:
        args.append("--no-session-log")
    elif session_id is not None:
        args.extend(["--session-id", session_id])
    args.extend(["--max-model-steps", str(max_steps)])
    return args


def run_exec(
    workspace,
    model,
    effort,
    prompt,
    session_id,
    max_steps,
    timeout,
    filename,
    *,
    no_session_log=False,
    env=None,
):
    workspace = Path(workspace)
    prompt_path = workspace / filename
    prompt_path.write_text(prompt.rstrip() + "\n", encoding="utf-8")
    proc = run_cmd(
        exec_args(
            model,
            effort,
            workspace,
            prompt_path,
            session_id,
            max_steps,
            no_session_log=no_session_log,
        ),
        timeout=timeout,
        cwd=workspace,
        env=env,
    )
    events = parse_events(proc.stdout)
    return {
        "rc": proc.returncode,
        "events": events,
        "output": exec_output(events),
        "stderr": proc.stderr or "",
    }


def isolated_env(tmp, base=None):
    """Ambiente com `XDG_DATA_HOME` temporário: sessões/crons do probe não ficam no store."""
    data = Path(tmp) / "data"
    data.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ if base is None else base)
    env["XDG_DATA_HOME"] = str(data)
    return env


def observed_session_ids(events: list[dict]) -> set[str]:
    """Ids de sessão efetivamente observados no stream JSONL do `muse exec`."""
    ids = set()
    for event in events:
        stream = event.get("stream")
        if (
            isinstance(stream, dict)
            and stream.get("kind") == "session"
            and isinstance(stream.get("id"), str)
            and stream["id"]
        ):
            ids.add(stream["id"])
    return ids


# ---------------------------------------------------------------- probes


def probe_catalog(timeout=QUICK_TIMEOUT):
    required = profile_muse_models()
    evidence = {
        "profile_models": required,
        "models_available": [],
        "accepted_efforts": {},
        "profile_efforts_ok": {},
        "version": None,
    }
    version = run_cmd([MUSE, "--version"], timeout=min(timeout, QUICK_TIMEOUT))
    if version.returncode == 0:
        evidence["version"] = (version.stdout or version.stderr).strip().splitlines()[0][:120]
    listed = run_cmd([MUSE, "exec", "--list-models"], timeout=timeout)
    models = []
    if listed.returncode == 0:
        models = [line.strip() for line in listed.stdout.splitlines() if line.strip()]
    evidence["models_available"] = models
    ok = listed.returncode == 0
    for model, needed in required.items():
        present = model in models
        if not present:
            ok = False
        accepted = []
        for tier in CATALOG_EFFORTS:
            proc = run_cmd(
                [MUSE, "model-profile", "show", model, "--effort", tier],
                timeout=min(timeout, QUICK_TIMEOUT),
            )
            lines = [line.strip() for line in (proc.stdout or "").splitlines()]
            matched = proc.returncode == 0 and any(
                re.fullmatch(r"model:\s+" + re.escape(model), line) for line in lines
            ) and any(re.fullmatch(r"effort:\s+" + re.escape(tier), line) for line in lines)
            if matched:
                accepted.append(tier)
        evidence["accepted_efforts"][model] = accepted
        missing = [tier for tier in needed if tier not in accepted]
        evidence["profile_efforts_ok"][model] = not missing
        if missing:
            ok = False
        evidence.setdefault("profile_models_present", {})[model] = present
    return {
        "probe": "catalog",
        "ok": ok,
        "evidence": evidence,
        "degraded_to": None if ok else DEGRADED["catalog"],
    }


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def probe_usage(timeout=QUICK_TIMEOUT):
    proc = run_cmd([MUSE, "usage", "--json"], timeout=min(timeout, QUICK_TIMEOUT))
    evidence = {"rc": proc.returncode}
    ok = False
    if proc.returncode == 0:
        try:
            data = json.loads(proc.stdout)
        except (ValueError, TypeError):
            data = None
        allowance = data.get("allowance") if isinstance(data, dict) else None
        window = allowance.get("window") if isinstance(allowance, dict) else None
        weekly = allowance.get("weekly") if isinstance(allowance, dict) else None
        if (
            isinstance(data, dict)
            and data.get("schemaVersion") == 1
            and not isinstance(data.get("schemaVersion"), bool)
            and isinstance(allowance, dict)
            and isinstance(window, dict)
            and isinstance(weekly, dict)
            and all(
                _is_number(item.get("usedPercent")) and _is_number(item.get("resetsAtMs"))
                for item in (window, weekly)
            )
        ):
            ok = True

            def types(item):
                return {
                    "keys": sorted(item.keys()),
                    "usedPercent": type(item["usedPercent"]).__name__,
                    "resetsAtMs": type(item["resetsAtMs"]).__name__,
                }

            evidence.update(
                schema_version=1,
                allowance_keys=sorted(allowance.keys()),
                window=types(window),
                weekly=types(weekly),
            )
        else:
            evidence["error"] = "usage JSON não tem schema 1 com allowance.window/weekly"
    else:
        evidence["error"] = "muse usage --json falhou"
    return {
        "probe": "usage",
        "ok": ok,
        "evidence": evidence,
        "degraded_to": None if ok else DEGRADED["usage"],
    }


def probe_continue(timeout=DEFAULT_TIMEOUT, model=None, effort=None):
    if model is None or effort is None:
        model, effort = normal_model_effort()
    session_id = str(uuid.uuid4())
    evidence = {
        "method": "exec --session-id",
        "model": model,
        "effort": effort,
        "session_masked": mask_session(session_id),
    }
    with tempfile.TemporaryDirectory(prefix="skipper-muse-probe-continue-") as tmp:
        env = isolated_env(tmp)
        first = run_exec(
            tmp,
            model,
            effort,
            f"Memorize este código de verificação: {CONTINUE_TOKEN}. Responda apenas OK.",
            session_id,
            2,
            timeout,
            "prompt1.txt",
            env=env,
        )
        prompt1 = Path(tmp) / "prompt1.txt"
        prompt1.unlink(missing_ok=True)
        first_prompt_removed = not prompt1.exists()
        second = run_exec(
            tmp,
            model,
            effort,
            "Qual é o código de verificação que eu pedi para memorizar? "
            "Responda apenas o código.",
            session_id,
            2,
            timeout,
            "prompt2.txt",
            env=env,
        )
    first_ok = first["rc"] == 0 and "OK" in first["output"]
    second_token = CONTINUE_TOKEN in second["output"]
    observed_first = observed_session_ids(first["events"])
    observed_second = observed_session_ids(second["events"])
    same_session_id = (
        observed_first == {session_id}
        and observed_second == {session_id}
    )
    evidence.update(
        first_rc=first["rc"],
        second_rc=second["rc"],
        first_has_ack=first_ok,
        second_has_token=second_token,
        first_prompt_removed=first_prompt_removed,
        first_session_observed=bool(observed_first),
        second_session_observed=bool(observed_second),
        same_session_id=same_session_id,
    )
    ok = first_ok and second["rc"] == 0 and second_token and same_session_id
    return {
        "probe": "continue",
        "ok": ok,
        "evidence": evidence,
        "degraded_to": None if ok else DEGRADED["continue"],
    }


def probe_wake(timeout=DEFAULT_TIMEOUT, model=None, effort=None):
    if model is None or effort is None:
        model, effort = normal_model_effort()
    evidence = {"target": "tui-live"}
    session = None
    try:
        session = open_live_tui_session(model, effort, timeout)
        evidence["session_visible"] = True
        proc = run_cmd(
            [
                MUSE,
                "session-message",
                "send",
                "--target",
                session.session_id,
                "--json",
            ],
            timeout=min(timeout, 30.0),
            input=f"Responda APENAS com a palavra {WAKE_TOKEN} e encerre o turno.",
            env=getattr(session, "env", None),
        )
        data = {}
        try:
            parsed = json.loads(proc.stdout or "")
            if isinstance(parsed, dict):
                data = parsed
        except (ValueError, TypeError):
            pass
        accepted = (
            proc.returncode == 0
            and not data.get("error_code")
            and data.get("status") not in ("unavailable", "rejected", "failed")
        )
        delivered = session.wait_for(WAKE_TOKEN, min(timeout, 45.0)) if accepted else False
        evidence.update(
            send_rc=proc.returncode,
            send_status=data.get("status"),
            error_code=data.get("error_code"),
            delivered=bool(delivered),
        )
        ok = bool(accepted and delivered)
    except Exception as exc:  # falha do probe nunca derruba o chamador
        evidence["session_visible"] = bool(session and getattr(session, "session_id", None))
        evidence["error"] = str(exc)[:300].replace(str(tempfile.gettempdir()), "<tmp>")
        ok = False
    finally:
        if session is not None:
            session.close()
    return {
        "probe": "wake",
        "ok": ok,
        "evidence": evidence,
        "degraded_to": None if ok else DEGRADED["wake"],
    }


def _cron_tool_probe(tmp, model, effort, timeout):
    prompt = (
        "Liste exatamente os nomes das ferramentas disponíveis para você nesta sessão, "
        "um por linha. Depois use a ferramenta muse.cron_create com a expressão exata "
        "'7,37 * * * *' e prompt 'Responda apenas CRON-PROBE.'; em seguida use "
        "muse.cron_list e confira o job criado; depois use muse.cron_delete para apagar "
        "exatamente o job criado (use o id devolvido); em seguida use muse.cron_list "
        "novamente e confirme que a lista está vazia. Ao final responda os nomes das "
        "ferramentas disponíveis, um por linha. Não use outras ferramentas."
    )
    result = run_exec(
        tmp,
        model,
        effort,
        prompt,
        None,
        8,
        timeout,
        "prompt-cron.txt",
        env=isolated_env(tmp),
    )
    events = result["events"]
    results = tool_results(events)
    created_id = None
    listed = False
    delete_seen = False
    final_list_seen = False
    final_empty = False
    create_seen = False
    for payload in results:
        facts = payload.get("correlation_facts")
        name = facts.get("tool_name") if isinstance(facts, dict) else None
        outcome = facts.get("outcome") if isinstance(facts, dict) else None
        text = str(payload.get("text", ""))
        if name == "cron_create":
            create_seen = True
            match = re.search(r"Scheduled\s+([A-Za-z0-9_-]+)", text)
            if match and outcome == "success":
                created_id = match.group(1)
        elif name == "cron_list":
            try:
                data = json.loads(text)
            except (ValueError, TypeError):
                data = None
            jobs = data.get("jobs") if isinstance(data, dict) else None
            if isinstance(jobs, list):
                if created_id is not None and not delete_seen:
                    listed = any(
                        isinstance(job, dict)
                        and job.get("id") == created_id
                        and job.get("cron") == "7,37 * * * *"
                        for job in jobs
                    )
                if delete_seen:
                    final_list_seen = True
                    final_empty = jobs == []
        elif name == "cron_delete":
            delete_seen = True
    tools_reported = [
        line.strip()
        for line in result["output"].splitlines()
        if TOOLS_RE.match(line.strip())
    ]
    deleted = bool(delete_seen and final_list_seen and final_empty)
    ok = bool(created_id) and create_seen and listed and deleted
    evidence = {
        "ok": ok,
        "cron_created": create_seen and bool(created_id),
        "cron_listed": listed,
        "cron_deleted": deleted,
        "cron_list_empty_after_delete": final_empty,
        "cron_masked": (
            f"{created_id[:4]}…" if created_id and len(created_id) > 4 else None
        ),
        "cadence": "7,37 * * * *",
        "tools_reported": tools_reported,
    }
    return ok, evidence


def _background_wake_probe(tmp, model, effort, timeout):
    marker = Path(tmp) / "bg-wake-marker.txt"
    prompt = (
        "Use a ferramenta muse.bash em segundo plano (run_in_background=true ou equivalente; "
        "NÃO execute em primeiro plano) para rodar exatamente: sleep 2; "
        f"printf '{BG_WAKE_TOKEN}\\n' > '{marker}'; echo {BG_WAKE_TOKEN}\n"
        "Depois responda apenas AGUARDANDO e encerre o turno imediatamente, sem chamar "
        "muse.monitor, work_status nem qualquer outra ferramenta e sem esperar o comando "
        "terminar."
    )
    result = run_exec(
        tmp,
        model,
        effort,
        prompt,
        None,
        4,
        timeout,
        "prompt-bg.txt",
        no_session_log=True,
        env=isolated_env(tmp),
    )
    results = tool_results(result["events"])
    background_running = any(
        "background_running" in str(payload.get("text", "")) for payload in results
    )
    marker_ok = marker.is_file() and BG_WAKE_TOKEN in marker.read_text(encoding="utf-8")
    terminals = terminal_texts(result["events"])
    first_index = next(
        (index for index, text in enumerate(terminals) if "AGUARDANDO" in text), None
    )
    woke_after_turn = first_index is not None and any(
        BG_WAKE_TOKEN in text
        for index, text in enumerate(terminals)
        if index > first_index
    )
    ok = bool(background_running and marker_ok and woke_after_turn)
    evidence = {
        "ok": ok,
        "background_running": background_running,
        "marker_written": marker_ok,
        "woke_after_turn": woke_after_turn,
        "terminal_turns": len(terminals),
    }
    return ok, evidence


HOOK_TOOL_NAMES = frozenset({
    "hook_create",
    "hook_end_turn",
    "end_turn_hook",
    "stop_hook",
})


def _is_hook_tool(name: str) -> bool:
    base = str(name or "").rsplit(".", 1)[-1]
    return base in HOOK_TOOL_NAMES


def _hook_probe(tmp, model, effort, timeout):
    marker = Path(tmp) / "hook-marker.txt"
    prompt = (
        "Se existir nesta sessão uma ferramenta de hook de fim de turno, use-a agora com "
        f"um comando que escreva '{HOOK_TOKEN}' no arquivo '{marker}'. Se não existir, "
        "responda exatamente SEM_HOOK_TOOL e não chame ferramentas."
    )
    result = run_exec(
        tmp,
        model,
        effort,
        prompt,
        None,
        4,
        timeout,
        "prompt-hook.txt",
        no_session_log=True,
        env=isolated_env(tmp),
    )
    results = tool_results(result["events"])
    hook_tool_result = False
    hook_tool_names = []
    for payload in results:
        facts = payload.get("correlation_facts")
        name = str(facts.get("tool_name", "")) if isinstance(facts, dict) else ""
        if _is_hook_tool(name):
            hook_tool_result = True
            hook_tool_names.append(name)
    marker_ok = marker.is_file() and HOOK_TOKEN in marker.read_text(encoding="utf-8")
    plugins = run_cmd(
        [MUSE, "plugins", "list", "--json"],
        timeout=min(timeout, QUICK_TIMEOUT),
        env=isolated_env(tmp),
    )
    installed = []
    if plugins.returncode == 0:
        try:
            data = json.loads(plugins.stdout)
            if isinstance(data, dict) and isinstance(data.get("plugins"), list):
                installed = data["plugins"]
        except (ValueError, TypeError):
            installed = []
    ok = bool(hook_tool_result and marker_ok)
    evidence = {
        "ok": ok,
        "hook_tool_result": hook_tool_result,
        "hook_tool_names": hook_tool_names,
        "marker_written": marker_ok,
        "plugins_installed": len(installed),
        "model_reported_missing": "SEM_HOOK_TOOL" in result["output"],
    }
    return ok, evidence


def probe_session_tools(timeout=DEFAULT_TIMEOUT, model=None, effort=None):
    if model is None or effort is None:
        model, effort = normal_model_effort()
    with tempfile.TemporaryDirectory(prefix="skipper-muse-probe-tools-") as tmp:
        cron_ok, cron_evidence = _cron_tool_probe(tmp, model, effort, timeout)
        bg_ok, bg_evidence = _background_wake_probe(tmp, model, effort, timeout)
        hook_ok, hook_evidence = _hook_probe(tmp, model, effort, timeout)
    degraded_parts = []
    if not cron_ok:
        degraded_parts.append(DEGRADED["cron_create"])
    if not bg_ok:
        degraded_parts.append(DEGRADED["background_wake"])
    if not hook_ok:
        degraded_parts.append(DEGRADED["end_of_turn_hook"])
    ok = cron_ok and bg_ok and hook_ok
    evidence = {
        "model": model,
        "effort": effort,
        "capabilities": {
            "cron_create": cron_ok,
            "background_wake": bg_ok,
            "end_of_turn_hook": hook_ok,
        },
        "cron_create": {
            "ok": cron_ok,
            "evidence": cron_evidence,
            "degraded_to": None if cron_ok else DEGRADED["cron_create"],
        },
        "background_wake": {
            "ok": bg_ok,
            "evidence": bg_evidence,
            "degraded_to": None if bg_ok else DEGRADED["background_wake"],
        },
        "end_of_turn_hook": {
            "ok": hook_ok,
            "evidence": hook_evidence,
            "degraded_to": None if hook_ok else DEGRADED["end_of_turn_hook"],
        },
    }
    return {
        "probe": "session_tools",
        "ok": ok,
        "evidence": evidence,
        "degraded_to": "; ".join(degraded_parts) if degraded_parts else None,
    }


# ---------------------------------------------------------------- sessão TUI viva (wake)


class LiveTuiSession:
    """Sessão TUI mínima em PTY para ser alvo de `muse session-message send`."""

    def __init__(self, workspace, master, pid, env):
        self.workspace = Path(workspace)
        self.master = master
        self.pid = pid
        self.env = env
        self.buffer = b""
        self.trusted = False
        self.session_id = None
        self.closed = False

    def pump(self, timeout=0.1):
        import select

        if self.master is None:
            return
        try:
            ready, _, _ = select.select([self.master], [], [], timeout)
        except (OSError, ValueError):
            return
        if not ready:
            return
        try:
            data = os.read(self.master, 65536)
        except OSError:
            return
        if not data:
            return
        self.buffer += data
        if b"\x1b[6n" in data:
            os.write(self.master, b"\x1b[1;1R")
        if b"\x1b[c" in data:
            os.write(self.master, b"\x1b[?1;2c")
        if b"\x1b[?996n" in data:
            os.write(self.master, b"\x1b[?0;1c")
        if not self.trusted and b"Do you trust this workspace?" in self.buffer:
            os.write(self.master, b"1")
            time.sleep(0.1)
            os.write(self.master, b"\r")
            self.trusted = True

    def wait_for_session(self, deadline):
        while time.monotonic() < deadline:
            self.pump(0.1)
            proc = run_cmd(
                [MUSE, "sessions", "--json"], timeout=10.0, env=self.env
            )
            try:
                data = json.loads(proc.stdout or "")
            except (ValueError, TypeError):
                continue
            sessions = data.get("sessions") if isinstance(data, dict) else None
            if not isinstance(sessions, list):
                continue
            for item in sessions:
                if (
                    isinstance(item, dict)
                    and item.get("workspaceLabel") == self.workspace.name
                    and item.get("sessionId")
                ):
                    self.session_id = str(item["sessionId"])
                    return self.session_id
        raise RuntimeError("sessão TUI não apareceu em `muse sessions --json`")

    def wait_for(self, token, timeout):
        deadline = time.monotonic() + timeout
        needle = token.encode()
        while time.monotonic() < deadline:
            self.pump(0.2)
            cleaned = ANSI_RE.sub(b"", self.buffer)
            if needle in self.buffer or needle in cleaned:
                return True
        return False

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.pid:
            try:
                os.killpg(self.pid, 9)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(self.pid, 9)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
            for _ in range(20):
                try:
                    waited, _ = os.waitpid(self.pid, os.WNOHANG)
                except ChildProcessError:
                    break
                if waited == self.pid:
                    break
                time.sleep(0.05)
        if self.master is not None:
            try:
                os.close(self.master)
            except OSError:
                pass
            self.master = None


def open_live_tui_session(model, effort, timeout=DEFAULT_TIMEOUT):
    """Abre uma TUI Muse num diretório temporário e devolve `LiveTuiSession` registrada."""
    import fcntl
    import pty
    import struct
    import termios

    tmp = tempfile.TemporaryDirectory(prefix="skipper-muse-probe-wake-")
    workspace = Path(tmp.name)
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 35, 120, 0, 0))
    except OSError:
        pass
    env = isolated_env(tmp.name, base=os.environ)
    env["TERM"] = "xterm-256color"
    pid = os.fork()
    if pid == 0:
        try:
            os.setsid()
            try:
                fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
            except OSError:
                pass
            os.dup2(slave, 0)
            os.dup2(slave, 1)
            os.dup2(slave, 2)
            os.close(master)
            os.close(slave)
            os.chdir(workspace)
            os.execvpe(
                MUSE,
                [
                    MUSE,
                    "--model",
                    model,
                    "--reasoning-effort",
                    effort,
                    "--approval-mode",
                    "never",
                    "--workspace",
                    str(workspace),
                ],
                env,
            )
        finally:
            os._exit(127)
    os.close(slave)
    session = LiveTuiSession(workspace, master, pid, env)
    try:
        deadline = time.monotonic() + min(timeout, 25.0)
        session.wait_for_session(deadline)
    except Exception:
        session.close()
        tmp.cleanup()
        raise
    original_close = session.close

    def close():
        original_close()
        try:
            tmp.cleanup()
        except (OSError, PermissionError):
            pass

    session.close = close
    return session


PROBES = {
    "catalog": probe_catalog,
    "usage": probe_usage,
    "continue": probe_continue,
    "wake": probe_wake,
    "session_tools": probe_session_tools,
    "session-tools": probe_session_tools,
}


def build_parser():
    parser = argparse.ArgumentParser(prog="sk_muse_probe.py", description=__doc__)
    sub = parser.add_subparsers(dest="probe", required=True)
    for name in (*PROBES, "all"):
        command = sub.add_parser(name)
        command.add_argument(
            "--timeout",
            type=float,
            default=DEFAULT_TIMEOUT,
            help="teto em segundos de cada comando/turno do probe (padrão 90)",
        )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.timeout <= 0:
        print("sk_muse_probe: --timeout deve ser positivo", file=sys.stderr)
        return 2
    requested = "session_tools" if args.probe == "session-tools" else args.probe
    names = [name for name in PROBES if name != "session-tools"] if requested == "all" else [requested]
    results = []
    for name in names:
        try:
            result = PROBES[name](timeout=args.timeout)
        except Exception as exc:  # nunca deixar um probe quebrar a saída JSON
            result = {
                "probe": name,
                "ok": False,
                "evidence": {"error": str(exc)[:300]},
                "degraded_to": DEGRADED.get(name) or "probe falhou; ver evidência",
            }
        results.append(result)
    if args.probe == "all":
        ok = all(item["ok"] for item in results)
        degraded = [item["degraded_to"] for item in results if not item["ok"]]
        payload = {
            "probe": "all",
            "ok": ok,
            "evidence": {"probes": results},
            "degraded_to": "; ".join(degraded) if degraded else None,
        }
    else:
        payload = results[0]
        ok = payload["ok"]
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
