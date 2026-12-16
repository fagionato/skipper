#!/usr/bin/env python3
"""Cota curta/semanal do Skipper, sem chamadas de inferência.

check --run D: 0 = prosseguir (com aviso se desconhecida); 10 = aguardar; 20 = run parado.
wait --run D: consulta até liberar ou o run deixar de estar running.
capture --run D --provider claude|codex|opencode: recebe JSON nativo em stdin;
guarda somente percentuais, janelas e horário da observação, nunca credenciais.
  No Claude Code o JSON é o da ferramenta `get_usage` (objeto completo ou só `plan`)
  ou o `rate_limits` da status line.
check --run D --capture PROVIDER: captura (stdin) e em seguida avalia, numa só chamada.
sleep --run D [--max-hours 26]: espera local até o reset (ou backoff) da pausa, sem rede,
sem consultar cota e sem modelo; dorme em fatias de 60 s relendo o state.json.
Saída JSON {"action":"wake",...} (exit 0) ou {"action":"stop",...} (exit 20).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import selectors
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Não importar sk_state aqui: ele também consulta este módulo durante recovery.
THRESHOLD_PERCENT = 90
SAMPLE_MAX_AGE_SECONDS = 300
POLL_SECONDS = 180
QUERY_TIMEOUT_SECONDS = 15
HEARTBEAT_RETRY_MINUTES = 15
HEARTBEAT_MAX_RETRY_MINUTES = 60
HEARTBEAT_RESET_GRACE_SECONDS = 60
PROVIDERS = ("codex", "claude", "opencode", "muse")
WINDOWS = ("short", "weekly")
SLEEP_SLICE_SECONDS = 60
SLEEP_DEFAULT_MAX_HOURS = 26
DEFAULT_TIMEZONE = "America/Sao_Paulo"
DEFAULT_RESTORE_CRON = "*/30 * * * *"


def sources_for(state):
    sources = set()
    orchestrator = state.get("orchestrator") or {}
    harness = orchestrator.get("harness")
    if harness in PROVIDERS:
        sources.add(harness)
    for role in ((state.get("profile") or {}).get("roles") or {}).values():
        if not isinstance(role, dict):
            continue
        raw_model = role.get("model")
        model = raw_model if isinstance(raw_model, str) else ""
        declared = {
            value
            for value in (role.get("runner"), role.get("provider"), role.get("runtime"))
            if isinstance(value, str)
        }
        if "opencode" in declared or model.startswith("opencode-go/"):
            sources.add("opencode")
        if "codex" in declared:
            sources.add("codex")
        if "claude" in declared:
            sources.add("claude")
        # Prefixo de modelo vale para todo papel do perfil, inclusive fallback/risk e
        # papéis que não rodam nesta unidade/run (regra do desenho).
        if "muse" in declared or model.startswith("muse-"):
            sources.add("muse")
    return sorted(sources)


def initial_state():
    return {"paused": False, "blocked": [], "warnings": [], "checked_at": None}


def number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("número ausente/inválido")
    if not math.isfinite(value):
        raise ValueError("número não finito")
    return value


def meter(provider, bucket, window, percent, reset, epoch, milliseconds=False):
    percent, reset = number(percent), number(reset)
    if milliseconds:
        reset /= 1000
    if not 0 <= percent <= 100 or reset <= epoch:
        raise ValueError("percentual inválido ou janela expirada")
    return {
        "provider": provider,
        "bucket": str(bucket),
        "window": window,
        "used_percent": percent,
        "resets_at": reset,
    }


def iso_epoch(value):
    """ISO-8601 (com Z e milissegundos) para epoch em segundos."""
    if not isinstance(value, str):
        raise ValueError("data ausente/inválida")
    return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()


def usage_windows(provider, plan, epoch, models):
    """Formato da ferramenta get_usage do app desktop (Claude Code)."""
    windows = plan.get("windows") if isinstance(plan, dict) else None
    if (
        not isinstance(plan, dict)
        or plan.get("status") != "ok"
        or not isinstance(windows, list)
        or not windows
    ):
        return [], [f"{provider}: leitura indisponível"]
    readings, warnings, seen = [], [], set()
    for item in windows:
        label = str(item.get("label", "")).strip() if isinstance(item, dict) else ""
        low = label.lower()
        if low.startswith("5-hour"):
            window, bucket = "short", "claude"
        elif low.startswith("weekly"):
            window = "weekly"
            _, _, suffix = label.partition("·")
            bucket = suffix.strip().lower() or "claude"
            if bucket == "all models":
                bucket = "claude"
            if bucket != "claude" and models is not None:
                if not any(bucket in str(model).lower() for model in models):
                    continue
        else:
            continue
        seen.add((bucket, window))
        try:
            readings.append(
                meter(
                    provider,
                    bucket,
                    window,
                    item.get("percentUsed"),
                    iso_epoch(item.get("resetsAt")),
                    epoch,
                )
            )
        except ValueError:
            warnings.append(f"{provider}/{bucket}/{window}: leitura indisponível")
    for window in WINDOWS:
        if ("claude", window) not in seen:
            warnings.append(f"{provider}/claude/{window}: leitura indisponível")
    return readings, warnings


def normalize(provider, data, epoch, models=None):
    """Retorna janelas válidas e avisos; nenhuma ausência equivale a 0%.

    `models` (só Claude/get_usage): modelos do run; janelas semanais por modelo cujo nome
    não aparece neles são ignoradas. None aceita todas."""
    readings, warnings = [], []

    def add(bucket, window, value, pct_key, reset_key, milliseconds=False):
        try:
            if not isinstance(value, dict):
                raise ValueError("janela ausente")
            readings.append(
                meter(
                    provider,
                    bucket,
                    window,
                    value.get(pct_key),
                    value.get(reset_key),
                    epoch,
                    milliseconds,
                )
            )
        except ValueError:
            warnings.append(f"{provider}/{bucket}/{window}: leitura indisponível")

    if not isinstance(data, dict):
        return [], [f"{provider}: leitura indisponível"]
    if provider == "codex":
        data = data.get("result", data)
        if not isinstance(data, dict):
            return [], ["codex: leitura indisponível"]
        buckets = data.get("rateLimitsByLimitId")
        if not isinstance(buckets, dict) or not buckets:
            buckets = {"codex": data.get("rateLimits")}
        for bucket, value in buckets.items():
            value = value if isinstance(value, dict) else {}
            for window, key in (("short", "primary"), ("weekly", "secondary")):
                add(bucket, window, value.get(key), "usedPercent", "resetsAt")
    elif provider == "claude":
        plan = data.get("plan", data)
        if (
            "rate_limits" not in data
            and isinstance(plan, dict)
            and ("windows" in plan or "status" in plan)
        ):
            return usage_windows(provider, plan, epoch, models)
        rate = data.get("rate_limits") or {}
        if not isinstance(rate, dict):
            return [], ["claude: leitura indisponível"]
        for window, key in (("short", "five_hour"), ("weekly", "seven_day")):
            add("claude", window, rate.get(key), "used_percentage", "resets_at")
    elif provider == "opencode":
        data = data.get("data", data)
        go = (data.get("go") or {}) if isinstance(data, dict) else {}
        if not isinstance(go, dict):
            return [], ["opencode: leitura indisponível"]
        for window, key in (("short", "rolling"), ("weekly", "weekly")):
            add("go", window, go.get(key), "percent", "resetsAt", True)
    elif provider == "muse":
        schema = data.get("schemaVersion")
        if type(schema) is not int or schema != 1:
            return [], ["muse: leitura indisponível (schemaVersion)"]
        allowance = data.get("allowance")
        if not isinstance(allowance, dict):
            return [], ["muse: leitura indisponível"]
        for window, key in (("short", "window"), ("weekly", "weekly")):
            add("muse", window, allowance.get(key), "usedPercent", "resetsAtMs", True)
    else:
        warnings.append(f"{provider}: fonte não suportada")
    return readings, warnings


def muse_usage():
    """Leitura nativa do CLI Muse (`muse usage --json`), sem propagar stderr."""
    result = subprocess.run(
        ["muse", "usage", "--json"],
        capture_output=True,
        text=True,
        timeout=QUERY_TIMEOUT_SECONDS,
    )
    if result.returncode:
        raise ValueError("CLI de cota indisponível")
    data = json.loads(result.stdout)
    if not isinstance(data, dict):
        raise ValueError("resposta de cota inválida")
    schema = data.get("schemaVersion")
    if type(schema) is not int or schema != 1:
        raise ValueError("schemaVersion de cota inválido")
    allowance = data.get("allowance")
    if not isinstance(allowance, dict):
        raise ValueError("allowance ausente")
    for key in ("window", "weekly"):
        slot = allowance.get(key)
        if (
            not isinstance(slot, dict)
            or "usedPercent" not in slot
            or "resetsAtMs" not in slot
        ):
            raise ValueError(f"campo {key} ausente")
    return data


def codex_limits():
    """App-server stdio autenticado pelo próprio Codex; só initialize + leitura de cota."""
    proc = subprocess.Popen(
        ["codex", "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ)
    buffer = b""
    deadline = time.monotonic() + QUERY_TIMEOUT_SECONDS

    def send(value):
        proc.stdin.write((json.dumps(value) + "\n").encode())
        proc.stdin.flush()

    try:
        send(
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "skipper-quota", "version": "1"},
                },
            }
        )
        while time.monotonic() < deadline:
            if not selector.select(min(0.5, max(0, deadline - time.monotonic()))):
                continue
            chunk = os.read(proc.stdout.fileno(), 65536)
            if not chunk:
                raise ValueError("app-server encerrou sem responder")
            buffer += chunk
            if len(buffer) > 1024 * 1024:
                raise ValueError("resposta maior que o limite")
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(value, dict):
                    continue
                if value.get("id") not in (1, 2):
                    continue
                if "error" in value:
                    raise ValueError("app-server recusou a consulta")
                if value["id"] == 1:
                    send({"method": "initialized"})
                    send({"id": 2, "method": "account/rateLimits/read"})
                else:
                    return value["result"]
        raise ValueError("timeout na consulta de cota")
    finally:
        selector.close()
        # Este processo não possui threads/turnos de modelo; encerre só seu grupo.
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        proc.stdin.close()
        proc.stdout.close()


def sample_path(run_dir, provider):
    return run_dir / "quota-samples" / f"{provider}.json"


def read_sample(run_dir, provider, epoch):
    try:
        sample = json.loads(sample_path(run_dir, provider).read_text())
        if not isinstance(sample, dict):
            raise ValueError("observação inválida")
        age = epoch - number(sample.get("observed_at"))
        if not 0 <= age <= SAMPLE_MAX_AGE_SECONDS:
            raise ValueError("observação antiga")
        readings, warnings = [], list(sample.get("warnings", []))
        for value in sample.get("readings", []):
            try:
                if value["window"] not in WINDOWS:
                    raise ValueError("janela inválida")
                readings.append(
                    meter(
                        provider,
                        value["bucket"],
                        value["window"],
                        value["used_percent"],
                        value["resets_at"],
                        epoch,
                    )
                )
            except (ValueError, TypeError, KeyError):
                warnings.append(f"{provider}: janela capturada indisponível/expirada")
        if not readings:
            warnings.append(f"{provider}: nenhuma janela válida capturada")
        return readings, warnings
    except (OSError, ValueError, TypeError, KeyError):
        return [], [f"{provider}: sem observação recente; proteção indisponível"]


def collect(run_dir, provider, state, epoch):
    # Claude não oferece um endpoint externo validado: apenas entrada nativa
    # capturada. Muse tenta o probe `muse usage --json` e cai para a amostra.
    if provider == "claude":
        return read_sample(run_dir, provider, epoch)
    if provider == "muse":
        try:
            data = muse_usage()
            readings, warnings = normalize("muse", data, epoch)
            if warnings or len(readings) != len(WINDOWS):
                raise ValueError("leitura de cota incompleta ou inválida")
            return readings, warnings
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            # Não propagar stderr/saída do CLI: podem conter dados de autenticação.
            readings, warnings = read_sample(run_dir, provider, epoch)
            return readings, ["muse: consulta direta indisponível", *warnings]
    try:
        if provider == "codex":
            data = codex_limits()
        else:
            result = subprocess.run(
                ["opencode", "api", "get", "/api/experimental/usage/limits"],
                cwd=(state.get("orchestrator") or {}).get("cwd") or None,
                capture_output=True,
                text=True,
                timeout=QUERY_TIMEOUT_SECONDS,
            )
            if result.returncode:
                raise ValueError("API de cota indisponível")
            data = json.loads(result.stdout)
        return normalize(provider, data, epoch)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        # Não propagar stderr/respostas: podem conter dados de autenticação.
        readings, warnings = read_sample(run_dir, provider, epoch)
        return readings, [f"{provider}: consulta direta indisponível", *warnings]


def apply_override(override, readings, warnings, epoch):
    """Liberação pontual do autor (`state.quota_override`): só para o provedor liberado e
    até `expires_at`, janelas acima do limite viram aviso; 100% continua bloqueando."""
    if not override or epoch >= override.get("expires_at", 0):
        return readings, warnings
    kept = []
    for row in readings:
        if row["provider"] == override.get("provider") and row["used_percent"] < 100:
            warnings = [*warnings, f"{row['provider']}/{row['window']}: {row['used_percent']}% "
                        "acima do limite, liberado pelo autor"]
            continue
        kept.append(row)
    return kept, warnings


def grant_override(run_dir, provider, expires_at, reason, epoch=None):
    """Grava a liberação pontual do autor no estado e no log."""
    import sk_state

    epoch = time.time() if epoch is None else epoch
    if expires_at <= epoch:
        raise ValueError("expires_at no passado")
    if not reason.strip():
        raise ValueError("motivo obrigatório")
    with sk_state.file_lock(run_dir):
        state = sk_state.load_state(run_dir)
        state["quota_override"] = {"provider": provider, "granted_at": int(epoch),
                                   "expires_at": int(expires_at), "reason": reason}
        sk_state.save_state(run_dir, state)
    until = datetime.fromtimestamp(expires_at).astimezone().strftime("%d/%m %H:%M")
    sk_state.log_line(run_dir, "quota",
                      f"liberação do autor: {provider} até {until} ou 100%; motivo: {reason}")
    return state["quota_override"]


def evaluate(previous, readings, warnings):
    # >90 pausa; exatamente 90 não libera uma pausa que já estava ativa.
    paused = previous.get("paused", False)
    blocked = [
        r
        for r in readings
        if (
            r["used_percent"] > THRESHOLD_PERCENT
            or (paused and r["used_percent"] == THRESHOLD_PERCENT)
        )
    ]
    return {
        "paused": bool(blocked),
        "blocked": blocked,
        "warnings": sorted(set(warnings)),
        "action": "wait" if blocked else "continue",
        "reason": "quota"
        if blocked
        else ("unavailable" if warnings else "below_threshold"),
    }


def wake_plan(blocked, previous, epoch):
    """Calcula (basis, wake_at, retry_minutes) do despertar da pausa.

    Retorna (plano, reaproveitado): reaproveitado = backoff anterior ainda pendente."""
    resets = [row.get("resets_at") for row in blocked]
    known_reset = bool(resets) and all(
        isinstance(reset, (int, float)) and math.isfinite(reset) and reset > epoch
        for reset in resets
    )
    retry = HEARTBEAT_RETRY_MINUTES
    if known_reset:
        target = max(resets) + HEARTBEAT_RESET_GRACE_SECONDS
    else:
        if previous and previous.get("basis") == "backoff":
            if previous["wake_at"] > epoch:
                return previous, True
            retry = min(2 * previous["retry_minutes"], HEARTBEAT_MAX_RETRY_MINUTES)
        target = epoch + retry * 60
    return {
        "basis": "reset" if known_reset else "backoff",
        "wake_at": math.ceil(target / 60) * 60,
        "retry_minutes": retry,
    }, False


def heartbeat_schedule(blocked, previous, epoch):
    """Propõe a agenda da pausa; o app continua sendo dono do heartbeat."""
    plan, reused = wake_plan(blocked, previous, epoch)
    if reused:
        return plan
    start = datetime.fromtimestamp(plan["wake_at"], timezone.utc).strftime(
        "%Y%m%dT%H%M%SZ"
    )
    return {
        **plan,
        # Fixar o segundo evita a dispersão do app para intervalos de uma hora ou mais.
        "rrule": (
            f"DTSTART:{start}\nRRULE:FREQ=MINUTELY;INTERVAL={plan['retry_minutes']};"
            "BYSECOND=0"
        ),
    }


def validate_timezone(name):
    try:
        ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, KeyError, ValueError, TypeError) as exc:
        raise ValueError("timezone inválida") from exc
    return str(name)


def resolve_timezone(state, explicit=None):
    state = state if isinstance(state, dict) else {}
    orchestrator = state.get("orchestrator") if isinstance(state.get("orchestrator"), dict) else {}
    recovery = state.get("recovery") if isinstance(state.get("recovery"), dict) else {}
    pause = recovery.get("quota_pause") if isinstance(recovery.get("quota_pause"), dict) else {}
    candidates = []
    if explicit is not None:
        candidates.append((explicit, True))
    for value in (
        state.get("timezone"),
        orchestrator.get("timezone"),
        recovery.get("timezone"),
        pause.get("timezone"),
    ):
        if isinstance(value, str) and value.strip():
            candidates.append((value.strip(), False))
    for value, required in candidates:
        try:
            return validate_timezone(value)
        except ValueError:
            if required:
                raise
    return DEFAULT_TIMEZONE


def _minute_ceil(epoch):
    return int(math.ceil(number(epoch) / 60) * 60)


def _wall_candidates(wall, tz):
    """Epochs que representam exatamente o horário local ingênuo `wall`."""
    candidates = set()
    for fold in (0, 1):
        aware = wall.replace(tzinfo=tz, fold=fold)
        stamp = aware.timestamp()
        back = datetime.fromtimestamp(stamp, tz).replace(tzinfo=None)
        if back == wall:
            candidates.add(int(stamp))
    return sorted(candidates)


def _first_unambiguous_after_wall(wall, tz):
    current = wall.replace(second=0, microsecond=0)
    for _ in range(4 * 24 * 60):
        candidates = _wall_candidates(current, tz)
        if len(candidates) == 1:
            return candidates[0]
        current += timedelta(minutes=1)
    raise ValueError("sem minuto inequívoco próximo na timezone")


def resolve_local_minute(wall, timezone_name):
    """Resolve um minuto local ingênuo para o primeiro minuto inequívoco a partir dele."""
    if not isinstance(wall, datetime) or wall.tzinfo is not None:
        raise ValueError("horário local ingênuo esperado")
    tz = ZoneInfo(validate_timezone(timezone_name))
    return _first_unambiguous_after_wall(wall, tz)


def dst_safe_wake(epoch, timezone_name):
    """Arredonda o wake para cima no minuto e desloca folds/lacunas DST ambíguos."""
    tz = ZoneInfo(validate_timezone(timezone_name))
    rounded = _minute_ceil(epoch)
    wall = datetime.fromtimestamp(rounded, tz).replace(tzinfo=None)
    return _first_unambiguous_after_wall(wall, tz)


def cron_once_for(epoch, timezone_name):
    """Cron de 5 campos que dispara no minuto de `epoch` na timezone indicada.

    Arredonda para cima ao minuto e evita horários DST ambíguos/inexistentes.
    O cron de 5 campos com dia e mês fixos só repete no mesmo dia/mês do ano seguinte;
    por isso o claim no `wake_at` devolve a instrução de restaurar `restore_cron`.
    """
    tz = ZoneInfo(validate_timezone(timezone_name))
    wake = dst_safe_wake(epoch, timezone_name)
    when = datetime.fromtimestamp(wake, tz)
    return f"{when.minute} {when.hour} {when.day} {when.month} *"


CRON_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
CRON_CHARS = frozenset(
    "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ*/,-"
)
MONTH_NAMES = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
DOW_NAMES = {
    "SUN": 0, "MON": 1, "TUE": 2, "WED": 3, "THU": 4, "FRI": 5, "SAT": 6,
}


def _cron_number(token, low, high):
    if not token or len(token) > 2 or any(ch < "0" or ch > "9" for ch in token):
        return None
    value = int(token)
    return value if low <= value <= high else None


def _cron_atom(token, low, high, names=None):
    if names is not None:
        upper = token.upper()
        if upper in names:
            return names[upper]
    return _cron_number(token, low, high)


def _valid_cron_field(field, low, high, names=None):
    if not field or any(ch not in CRON_CHARS for ch in field):
        return False
    for item in field.split(","):
        if not item:
            return False
        base, sep, step_text = item.partition("/")
        if sep:
            if "/" in step_text:
                return False
            step = _cron_number(step_text, 1, high - low + 1)
            if step is None:
                return False
        if base == "*":
            continue
        if "-" in base:
            parts = base.split("-")
            if len(parts) != 2:
                return False
            start = _cron_atom(parts[0], low, high, names)
            end = _cron_atom(parts[1], low, high, names)
            if names is DOW_NAMES and end == 0 and parts[1].upper() == "SUN" and start:
                end = 7
            if start is None or end is None or not low <= start <= end <= high:
                return False
        elif _cron_atom(base, low, high, names) is None:
            return False
    return True


def valid_cron(value):
    """Valida cron de 5 campos; aceita MON-SUN/JAN-DEC (case-insensitive).

    Macros `@...` são rejeitadas: exigem exatamente os cinco campos.
    """
    if not isinstance(value, str):
        return False
    try:
        fields = value.split()
        if len(fields) != 5:
            return False
        for index, (field, (low, high)) in enumerate(zip(fields, CRON_RANGES)):
            names = MONTH_NAMES if index == 3 else (DOW_NAMES if index == 4 else None)
            if not _valid_cron_field(field, low, high, names):
                return False
        return True
    except (ValueError, TypeError, IndexError):
        return False


def dsh_restore_command(heartbeat_id, restore_cron, timezone_name):
    if not isinstance(heartbeat_id, str) or not heartbeat_id.strip():
        return None
    return (
        f"paseo heartbeat update {shlex.quote(heartbeat_id)} "
        f"--cron {shlex.quote(restore_cron)} --timezone {shlex.quote(timezone_name)}"
    )


def dsh_restore_plan(state, pause):
    """Instrução de restauração da cadência normal do heartbeat DSH."""
    state = state if isinstance(state, dict) else {}
    recovery = state.get("recovery") if isinstance(state.get("recovery"), dict) else {}
    pause = pause if isinstance(pause, dict) else {}
    heartbeat_id = pause.get("heartbeat_id")
    if not isinstance(heartbeat_id, str) or not heartbeat_id.strip():
        heartbeat_id = recovery.get("automation_id")
    restore_cron = pause.get("restore_cron")
    if not valid_cron(restore_cron):
        restore_cron = next(
            (
                recovery.get(key)
                for key in ("heartbeat_cron", "cron")
                if valid_cron(recovery.get(key))
            ),
            DEFAULT_RESTORE_CRON,
        )
    timezone_name = resolve_timezone(state)
    try:
        timezone_name = validate_timezone(pause.get("timezone"))
    except ValueError:
        pass
    instruction = {
        "heartbeat_id": heartbeat_id,
        "restore_cron": restore_cron,
        "timezone": timezone_name,
    }
    command = dsh_restore_command(heartbeat_id, restore_cron, timezone_name)
    if command:
        instruction["command"] = command
    return instruction


def dsh_pause_plan(state, schedule, explicit_timezone=None):
    """Plano de pausa DSH: um disparo único no `wake_at` e o comando de restauração."""
    state = state if isinstance(state, dict) else {}
    recovery = state.get("recovery") if isinstance(state.get("recovery"), dict) else {}
    previous = (
        recovery.get("quota_pause")
        if isinstance(recovery.get("quota_pause"), dict)
        else {}
    )
    restore_cron = previous.get("restore_cron")
    if not valid_cron(restore_cron):
        restore_cron = next(
            (
                recovery.get(key)
                for key in ("heartbeat_cron", "cron")
                if valid_cron(recovery.get(key))
            ),
            DEFAULT_RESTORE_CRON,
        )
    timezone_name = resolve_timezone(state, explicit_timezone)
    wake_at = dst_safe_wake(schedule["wake_at"], timezone_name)
    cron_once = cron_once_for(wake_at, timezone_name)
    heartbeat_id = recovery.get("automation_id")
    payload = {
        "heartbeat_id": heartbeat_id,
        "wake_at": wake_at,
        "timezone": timezone_name,
        "cron_once": cron_once,
        "restore_cron": restore_cron,
    }
    if isinstance(heartbeat_id, str) and heartbeat_id.strip():
        payload["update_command"] = (
            f"paseo heartbeat update {shlex.quote(heartbeat_id)} "
            f"--cron {shlex.quote(cron_once)} --timezone {shlex.quote(timezone_name)}"
        )
        payload["restore_command"] = dsh_restore_command(
            heartbeat_id, restore_cron, timezone_name
        )
    return payload


def reschedule_for_wake(schedule, wake_at):
    start = datetime.fromtimestamp(wake_at, timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return {
        **schedule,
        "wake_at": wake_at,
        "rrule": (
            f"DTSTART:{start}\nRRULE:FREQ=MINUTELY;"
            f"INTERVAL={schedule['retry_minutes']};BYSECOND=0"
        ),
    }


def check(run_dir, collector=collect, epoch=None, timezone=None):
    # Os runners passam `--run` como texto (BUG-242): normalize antes de montar caminhos.
    run_dir = Path(run_dir)
    # Watchdog, cron e runner podem consultar ao mesmo tempo: uma amostra antiga
    # não pode sobrescrever a avaliação mais nova de outro processo.
    with open(run_dir / ".quota.lock", "a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        return _check(run_dir, collector, epoch, timezone)


def _check(run_dir, collector, epoch, timezone=None):
    """Avalia fora do lock de estado; revalida status/pausa manual antes de gravar."""
    import sk_state

    epoch = time.time() if epoch is None else epoch
    with sk_state.file_lock(run_dir):
        state = sk_state.load_state(run_dir)
        if state.get("status") != "running":
            return {"action": "stop", "reason": state.get("status"), "warnings": []}
        if (state.get("recovery") or {}).get("mode") == "manual":
            return {"action": "stop", "reason": "recovery_disarmed", "warnings": []}
        sources = sources_for(state)
    readings, warnings = [], []
    for provider in sources:
        rows, messages = collector(run_dir, provider, state, epoch)
        readings.extend(rows)
        warnings.extend(messages)
    if not sources:
        warnings.append("nenhuma fonte de cota identificada; proteção indisponível")
    with sk_state.file_lock(run_dir):
        current = sk_state.load_state(run_dir)
        if current.get("status") != "running":
            return {"action": "stop", "reason": current.get("status"), "warnings": []}
        if (current.get("recovery") or {}).get("mode") == "manual":
            return {"action": "stop", "reason": "recovery_disarmed", "warnings": []}
        previous = current.get("quota") or initial_state()
        readings, warnings = apply_override(
            current.get("quota_override"), readings, warnings, epoch
        )
        result = evaluate(previous, readings, warnings)
        recovery = current.get("recovery")
        harness = (current.get("orchestrator") or {}).get("harness")
        schedule = None
        if (
            result["paused"]
            and isinstance(recovery, dict)
            and recovery.get("mode") == "heartbeat"
        ):
            schedule = heartbeat_schedule(
                result["blocked"], previous.get("heartbeat_schedule"), epoch
            )
            result["heartbeat_schedule"] = schedule
        if result["paused"] and harness == "dsh":
            if schedule is None:
                schedule = heartbeat_schedule(
                    result["blocked"], previous.get("heartbeat_schedule"), epoch
                )
            if not isinstance(recovery, dict):
                recovery = {}
                current["recovery"] = recovery
            result["dsh_pause"] = dsh_pause_plan(current, schedule, timezone)
            if (
                isinstance(result.get("heartbeat_schedule"), dict)
                and result["heartbeat_schedule"].get("wake_at")
                != result["dsh_pause"]["wake_at"]
            ):
                result["heartbeat_schedule"] = reschedule_for_wake(
                    result["heartbeat_schedule"], result["dsh_pause"]["wake_at"]
                )
            recovery["quota_pause"] = {
                "wake_at": result["dsh_pause"]["wake_at"],
                "restore_cron": result["dsh_pause"]["restore_cron"],
                "timezone": result["dsh_pause"]["timezone"],
            }
        elif not result["paused"] and harness == "dsh" and isinstance(recovery, dict):
            paused_plan = recovery.get("quota_pause")
            pending = recovery.get("restore_pending")
            if isinstance(paused_plan, dict):
                instruction = dsh_restore_plan(current, paused_plan)
                # Marca durável: só o claim que devolve dsh_restore a consome.
                recovery["restore_pending"] = {
                    "restore_cron": instruction["restore_cron"],
                    "timezone": instruction["timezone"],
                    "heartbeat_id": instruction["heartbeat_id"],
                }
                result["dsh_restore"] = instruction
                wake_at = paused_plan.get("wake_at")
                if (
                    isinstance(wake_at, (int, float))
                    and not isinstance(wake_at, bool)
                    and epoch >= wake_at
                ):
                    recovery.pop("quota_pause", None)
            elif isinstance(pending, dict):
                result["dsh_restore"] = dsh_restore_plan(current, pending)
        changed = any(
            previous.get(k) != result[k] for k in ("paused", "blocked", "warnings")
        )
        current["quota"] = {**result, "checked_at": epoch, "sources": sources}
        if result["paused"] and previous.get("wait"):
            current["quota"]["wait"] = previous["wait"]
        current["quota"]["resumed_at"] = (
            int(epoch)
            if previous.get("paused") and not result["paused"]
            else previous.get("resumed_at")
        )
        sk_state.save_state(run_dir, current)
    if changed:
        detail = ", ".join(
            f"{r['provider']}/{r['bucket']}/{r['window']}={r['used_percent']}%"
            for r in result["blocked"]
        )
        sk_state.log_line(
            run_dir, "quota", f"{result['action']}: {detail or result['reason']}"
        )
        for warning in result["warnings"]:
            sk_state.log_line(
                run_dir, "quota", f"AVISO: {warning}; continuar onde não há leitura"
            )
    return result


def run_models(run_dir):
    """Modelos Claude do run (orquestrador + papéis nativos); None sem perfil."""
    try:
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        roles = (state.get("profile") or {}).get("roles")
        if not isinstance(roles, dict):
            return None
        models = [
            str(spec.get("model", ""))
            for spec in roles.values()
            if isinstance(spec, dict) and not spec.get("runner")
        ]
        models.append(str((state.get("orchestrator") or {}).get("model", "")))
        return [m for m in models if m]
    except (OSError, ValueError, AttributeError):
        return None


def capture(run_dir, provider, data, epoch=None):
    epoch = time.time() if epoch is None else epoch
    models = run_models(run_dir) if provider == "claude" else None
    readings, warnings = normalize(provider, data, epoch, models)
    path = sample_path(run_dir, provider)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".quota-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(
                {"observed_at": epoch, "readings": readings, "warnings": warnings},
                stream,
            )
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {"captured": provider, "warnings": warnings}


def stop_reason(state):
    """Motivo para a espera parar, ou None; leitura local do state.json já carregado."""
    if state.get("status") != "running":
        return str(state.get("status"))
    if (state.get("recovery") or {}).get("mode") == "manual":
        return "recovery_disarmed"
    return None


def sleep_until(run_dir, max_hours=SLEEP_DEFAULT_MAX_HOURS, clock=time.time, sleeper=time.sleep):
    """Espera local pelo reset: (resultado, exit). Sem rede, cota ou modelo."""
    import sk_state

    pid = os.getpid()
    started = clock()
    with sk_state.file_lock(run_dir):
        state = sk_state.load_state(run_dir)
        reason = stop_reason(state)
        if reason:
            return {"action": "stop", "reason": reason}, 20
        quota = state.get("quota") or initial_state()
        if not quota.get("paused"):
            return {"action": "wake", "reason": "not_paused"}, 0
        plan, _ = wake_plan(quota.get("blocked") or [], quota.get("wait"), started)
        wait = {
            "basis": plan["basis"],
            "wake_at": plan["wake_at"],
            "retry_minutes": plan["retry_minutes"],
            "pid": pid,
            "started_at": started,
        }
        quota["wait"] = wait
        state["quota"] = quota
        sk_state.save_state(run_dir, state)
    local = datetime.fromtimestamp(wait["wake_at"]).astimezone().strftime("%d/%m %H:%M")
    sk_state.log_line(
        run_dir, "quota", f"espera local ({wait['basis']}) até {local}; pid {pid}"
    )
    deadline = started + max_hours * 3600
    while True:
        state = sk_state.load_state(run_dir)
        reason = stop_reason(state)
        if reason:
            return {"action": "stop", "reason": reason}, 20
        current = state.get("quota") or {}
        if not current.get("paused"):
            return {"action": "wake", "reason": "released"}, 0
        if (current.get("wait") or {}).get("pid") != pid:
            return {"action": "stop", "reason": "superseded"}, 20
        now = clock()
        if now >= wait["wake_at"]:
            return {"action": "wake", "reason": wait["basis"], "wake_at": wait["wake_at"]}, 0
        if now >= deadline:
            return {"action": "wake", "reason": "max_hours", "wake_at": wait["wake_at"]}, 0
        sleeper(max(0.0, min(SLEEP_SLICE_SECONDS, wait["wake_at"] - now, deadline - now)))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "wait", "capture", "sleep", "override"))
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--provider", choices=PROVIDERS)
    parser.add_argument("--capture", choices=PROVIDERS, help="só com check")
    parser.add_argument("--max-hours", type=float, default=SLEEP_DEFAULT_MAX_HOURS)
    parser.add_argument("--poll", type=float, default=POLL_SECONDS)
    parser.add_argument("--timezone", help="timezone IANA da pausa DSH (padrão America/Sao_Paulo)")
    parser.add_argument("--expires-at", type=float, help="override: epoch de expiração")
    parser.add_argument("--reason", default="", help="override: pedido literal do autor")
    args = parser.parse_args(argv)
    if not (args.run / "state.json").is_file():
        parser.error("run sem state.json")
    if args.timezone is not None:
        try:
            validate_timezone(args.timezone)
        except ValueError:
            parser.error("--timezone inválida")
    if args.command == "capture":
        if not args.provider:
            parser.error("capture exige --provider")
        try:
            print(json.dumps(capture(args.run, args.provider, json.load(sys.stdin))))
            return 0
        except (ValueError, TypeError, KeyError):
            parser.error("JSON de cota inválido")
    if args.command == "override":
        if not args.provider or args.expires_at is None:
            parser.error("override exige --provider e --expires-at")
        try:
            print(json.dumps(grant_override(args.run, args.provider, args.expires_at,
                                            args.reason), ensure_ascii=False))
            return 0
        except ValueError as error:
            parser.error(str(error))
    if args.command == "sleep":
        if args.max_hours <= 0 or not math.isfinite(args.max_hours):
            parser.error("--max-hours deve ser finito e > 0")
        result, code = sleep_until(args.run, args.max_hours)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        return code
    if args.capture:
        if args.command != "check":
            parser.error("--capture só vale com check")
        try:
            capture(args.run, args.capture, json.load(sys.stdin))
        except (ValueError, TypeError, KeyError):
            parser.error("JSON de cota inválido")
    if args.poll < 1 or not math.isfinite(args.poll):
        parser.error("--poll deve ser finito e >= 1 segundo")
    while True:
        result = check(args.run, timezone=args.timezone)
        print(json.dumps(result, ensure_ascii=False), flush=True)
        if result["action"] != "wait" or args.command == "check":
            return {"continue": 0, "wait": 10, "stop": 20}[result["action"]]
        time.sleep(args.poll)


if __name__ == "__main__":
    raise SystemExit(main())
