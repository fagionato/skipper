#!/usr/bin/env python3
"""Métricas por unidade e por papel de um run do Skipper (tokens, achados, rodadas).

Somente leitura, exceto `collect --write`, que grava apenas `<RUN_DIR>/metrics/<ID>.json`. Não imprime
prompts, respostas nem credenciais: só contagens e metadados. Fonte indisponível vira `tokens: null`
com um aviso; nunca se estima nem se trata ausência como zero.

Fontes de tokens por harness:
- Claude Code: `message.usage` das linhas `assistant` da transcrição JSONL (orquestrador:
  `projects/*/<uuid>.jsonl`; subagente: `projects/*/*/subagents/agent-<id>.jsonl`), uma contagem por
  `message.id`.
- OpenCode: `step_finish.part.tokens` dos eventos em `<RUN_DIR>/evidence/*.events.jsonl` ou, na falta,
  a exportação da sessão (`opencode session export`, tentativa única, só leitura).
- Codex: eventos `token_count` (uso acumulado) da transcrição `rollout-*.jsonl` em `$CODEX_HOME/sessions`;
  como alternativa, `turn.completed` com `usage` nos eventos do runner.
- Muse: bloco `usage` de cada chamada no `session.jsonl` em `$MUSE_HOME/sessions/<ano>/<mês>/<dia>/<uuid>/`
  (índice `$MUSE_HOME/session-index.db`, `sessions.workspace_root` = worktree da unidade).
- DSH: `usage` (`inputTokens`/`outputTokens`/`cacheReadTokens`/`cacheWriteTokens`) dos eventos
  `status`/`step_end` do `dsh --json` em `<RUN_DIR>/evidence/*.jsonl` (a sessão `session-<uuid>`
  soma todas as execuções do mesmo agente: implementação e correções) ou, na falta, dos eventos
  `assistant/message` no `session.v4.jsonl.zstd` em
  `$DSH_HOME/sessions/--<cwd>--/session-<uuid>/` (descomprimido por `zstd -dc`; sem o binário, `n/d`).

Muse e DSH não deixam o modelo ler esses logs: aqui só se lê o arquivo local e se somam contadores —
nada de estimativa por tamanho, e sessão ambígua na janela do agente vira `n/d` com motivo.
"""

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sk_claude_profile as claude_profile  # noqa: E402
import sk_config  # noqa: E402
import sk_state  # noqa: E402

SCHEMA = 2  # 2: rodadas derivadas de state.reviews/delivery e consumo DSH por sessão
TOKEN_FIELDS = ("input", "output", "cache_read", "cache_write")
SEVERITY_ORDER = ("blocker", "critical", "major", "medium", "minor", "low", "nit")
ROLE_ORDER = ("orquestrador", "implementador", "revisor", "árbitro")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
CLAUDE_AGENT_RE = re.compile(r"^[0-9a-f]{8,40}$")
DSH_SESSION_RE = re.compile(
    r"^session-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
LOG_LINE_RE = re.compile(r"^- \[(\d\d):(\d\d):(\d\d)\] \[([^\]]+)\]")


class MetricsError(Exception):
    pass


# --------------------------------------------------------------------------------------------------
# Tempo
# --------------------------------------------------------------------------------------------------


def parse_ts(value):
    """ISO-8601 (com Z, offset ou ingênuo = hora local) ou época (s/ms) -> segundos; senão None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value / 1000.0 if value > 1e11 else float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment.timestamp()  # ingênuo = fuso local


def iso(epoch):
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_run_log(text, created_at):
    """Linhas `- [HH:MM:SS] [tag] ...` -> [(epoch, tag)]; a data vem do `created_at`, com virada de dia."""
    base = None
    try:
        base = datetime.fromisoformat(created_at.replace("Z", "+00:00")) if created_at else None
    except ValueError:
        base = None
    if base is None:
        return []
    tz = base.tzinfo
    day = base.date()
    last_seconds = None
    result = []
    for line in text.splitlines():
        match = LOG_LINE_RE.match(line)
        if not match:
            continue
        h, m, s = (int(match.group(i)) for i in (1, 2, 3))
        seconds = h * 3600 + m * 60 + s
        if last_seconds is not None and seconds < last_seconds - 60:
            day = datetime.fromordinal(day.toordinal() + 1).date()
        last_seconds = seconds
        moment = datetime(day.year, day.month, day.day, h, m, s, tzinfo=tz)
        result.append((moment.timestamp(), match.group(4).strip().lower()))
    return result


# --------------------------------------------------------------------------------------------------
# Parsers de transcrição (puros: recebem linhas de texto ou dados já carregados)
# Amostra: {"ts", "input", "output", "cache_read", "cache_write", "reasoning", "model", "key"}
# `output` inclui o raciocínio; `reasoning` é só informativo. `input` exclui cache.
# --------------------------------------------------------------------------------------------------


def _int(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _json_lines(lines):
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            yield entry


def parse_claude_lines(lines):
    """Uma amostra por `message.id` (a transcrição repete a mesma resposta por bloco de conteúdo)."""
    merged = {}
    order = []
    for entry in _json_lines(lines):
        message = entry.get("message")
        if entry.get("type") != "assistant" or not isinstance(message, dict):
            continue
        usage = message.get("usage")
        if not isinstance(usage, dict) or message.get("model") == "<synthetic>":
            continue
        key = message.get("id") or entry.get("requestId") or entry.get("uuid")
        details = usage.get("output_tokens_details")
        thinking = details.get("thinking_tokens") if isinstance(details, dict) else None
        sample = {
            "ts": parse_ts(entry.get("timestamp")),
            "input": _int(usage.get("input_tokens")),
            "output": _int(usage.get("output_tokens")),
            "cache_read": _int(usage.get("cache_read_input_tokens")),
            "cache_write": _int(usage.get("cache_creation_input_tokens")),
            "reasoning": thinking if isinstance(thinking, int) else None,
            "model": message.get("model"),
            "key": key,
        }
        if key is None:
            order.append(sample)
        elif key in merged:
            old = merged[key]
            for field in TOKEN_FIELDS:
                old[field] = max(old[field], sample[field])
            if sample["reasoning"] is not None:
                old["reasoning"] = max(old["reasoning"] or 0, sample["reasoning"])
        else:
            merged[key] = sample
            order.append(sample)
    return order


def _opencode_sample(tokens, ts, model, key):
    if not isinstance(tokens, dict):
        return None
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    reasoning = _int(tokens.get("reasoning"))
    return {
        "ts": ts,
        "input": _int(tokens.get("input")),
        "output": _int(tokens.get("output")) + reasoning,
        "cache_read": _int(cache.get("read")),
        "cache_write": _int(cache.get("write")),
        "reasoning": reasoning,
        "model": model,
        "key": key,
    }


def parse_opencode_events(lines):
    """Eventos do `opencode run --format json`: um `step_finish` por passo, dedupe por `part.id`."""
    seen, result = set(), []
    for entry in _json_lines(lines):
        part = entry.get("part") if isinstance(entry.get("part"), dict) else {}
        if entry.get("type") not in ("step_finish", "step-finish") and part.get("type") != "step-finish":
            continue
        key = part.get("id")
        if key is not None and key in seen:
            continue
        sample = _opencode_sample(part.get("tokens"), parse_ts(entry.get("timestamp")), None, key)
        if sample is None:
            continue
        if key is not None:
            seen.add(key)
        result.append(sample)
    return result


def parse_opencode_export(data):
    """Exportação `opencode session export`: mensagens `assistant` com `tokens` e `time.created` em ms."""
    seen, result = set(), []
    for message in (data or {}).get("messages") or []:
        if not isinstance(message, dict) or message.get("type") != "assistant":
            continue
        key = message.get("id")
        if key in seen:
            continue
        model = message.get("model") if isinstance(message.get("model"), dict) else {}
        label = "/".join(str(x) for x in (model.get("providerID"), model.get("id")) if x) or None
        time = message.get("time") if isinstance(message.get("time"), dict) else {}
        sample = _opencode_sample(
            message.get("tokens"), parse_ts(time.get("created") or time.get("completed")), label, key
        )
        if sample is None:
            continue
        seen.add(key)
        result.append(sample)
    return result


def parse_codex_rollout(lines):
    """`token_count` traz o uso acumulado da sessão; a amostra é o delta entre totais distintos.

    No Codex `input_tokens` já inclui o cache lido: `input` aqui é a parte não cacheada.
    `output_tokens` já inclui o raciocínio.
    """
    result = []
    prev = {"input": 0, "cached": 0, "write": 0, "output": 0, "reasoning": 0}
    for entry in _json_lines(lines):
        payload = entry.get("payload")
        if entry.get("type") != "event_msg" or not isinstance(payload, dict):
            continue
        if payload.get("type") != "token_count":
            continue
        info = payload.get("info")
        total = info.get("total_token_usage") if isinstance(info, dict) else None
        if not isinstance(total, dict):
            continue
        cur = {
            "input": _int(total.get("input_tokens")),
            "cached": _int(total.get("cached_input_tokens")),
            "write": _int(total.get("cache_write_input_tokens")),
            "output": _int(total.get("output_tokens")),
            "reasoning": _int(total.get("reasoning_output_tokens")),
        }
        if cur == prev:
            continue
        if cur["output"] < prev["output"] or cur["input"] < prev["input"]:
            prev = dict.fromkeys(prev, 0)  # contador reiniciado
        delta = {k: cur[k] - prev[k] for k in cur}
        prev = cur
        result.append(
            {
                "ts": parse_ts(entry.get("timestamp")),
                "input": max(0, delta["input"] - delta["cached"]),
                "output": delta["output"],
                "cache_read": delta["cached"],
                "cache_write": delta["write"],
                "reasoning": delta["reasoning"],
                "model": None,
                "key": None,
            }
        )
    return result


def parse_codex_events(lines):
    """Alternativa: `turn.completed` com `usage` nos eventos do `codex exec --json` (sem timestamp)."""
    result = []
    for entry in _json_lines(lines):
        usage = entry.get("usage")
        if entry.get("type") != "turn.completed" or not isinstance(usage, dict):
            continue
        cached = _int(usage.get("cached_input_tokens"))
        result.append(
            {
                "ts": parse_ts(entry.get("timestamp")),
                "input": max(0, _int(usage.get("input_tokens")) - cached),
                "output": _int(usage.get("output_tokens")),
                "cache_read": cached,
                "cache_write": 0,
                "reasoning": _int(usage.get("reasoning_output_tokens")) or None,
                "model": None,
                "key": None,
            }
        )
    return result


# --------------------------------------------------------------------------------------------------
# Agregadores
# --------------------------------------------------------------------------------------------------


def parse_antigravity_transcript(lines):
    """Linhas de `transcript.jsonl` do Antigravity (`agy`) -> amostras de uso por passo."""
    samples = []
    seen = set()
    for line in lines:
        if not line or not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if not any(
            entry.get(key) is not None
            for key in ("input_tokens", "output_tokens", "cache_read_tokens")
        ):
            continue
        step = entry.get("step_index")
        if step is not None:
            if step in seen:
                continue
            seen.add(step)
        samples.append({
            "ts": parse_ts(entry.get("created_at")),
            "input": _int(entry.get("input_tokens")),
            "output": _int(entry.get("output_tokens")),
            "cache_read": _int(entry.get("cache_read_tokens")),
            "cache_write": 0,
            "reasoning": _int(entry.get("thinking_tokens")) or None,
            "model": entry.get("model"),
            "key": step,
        })
    return samples


def find_antigravity_transcript(session):
    if not session or not re.fullmatch(r"[A-Za-z0-9_.-]+", str(session)):
        return None
    base = Path(
        os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
        or (Path.home() / ".gemini" / "antigravity-cli")
    )
    path = base / "brain" / str(session) / ".system_generated" / "logs" / "transcript.jsonl"
    return path if path.is_file() else None


def slice_samples(samples, since=None, until=None):
    """Amostras com since <= ts < until. Sem janela, tudo conta; com janela, amostra sem ts é omitida
    e contada em `undated` (o chamador avisa)."""
    if since is None and until is None:
        return list(samples), 0
    kept, undated = [], 0
    for sample in samples:
        ts = sample["ts"]
        if ts is None:
            undated += 1
        elif (since is None or ts >= since) and (until is None or ts < until):
            kept.append(sample)
    return kept, undated


def sum_samples(samples):
    tokens = {field: sum(s[field] for s in samples) for field in TOKEN_FIELDS}
    known = [s["reasoning"] for s in samples if s.get("reasoning") is not None]
    tokens["reasoning"] = sum(known) if known else None
    return tokens


def add_tokens(a, b):
    if a is None:
        return dict(b) if b else None
    if b is None:
        return dict(a)
    out = {f: a[f] + b[f] for f in TOKEN_FIELDS}
    ra, rb = a.get("reasoning"), b.get("reasoning")
    out["reasoning"] = None if ra is None and rb is None else (ra or 0) + (rb or 0)
    return out


def total_of(tokens):
    """Total 'novo' = input + output (cache fica à parte)."""
    return None if tokens is None else tokens["input"] + tokens["output"]


def cache_of(tokens):
    return None if tokens is None else tokens["cache_read"] + tokens["cache_write"]


def normalize_role(role):
    role = (role or "").lower()
    if role.startswith("reviewer") or role in ("revisor", "review"):
        return "revisor"
    if role in ("coder", "fixer", "implementer", "implementador") or role.startswith("implementer"):
        return "implementador"
    if role.startswith("arbiter") or role in ("arbitro", "árbitro", "judge"):
        return "árbitro"
    return role or "desconhecido"


def count_findings(findings):
    """{severidade: {aceito, rejeitado, outro}} a partir de `queue[i].findings`."""
    by_severity = {}
    for item in findings or []:
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity") or "desconhecida").lower()
        verdict = str(item.get("verdict") or "").lower()
        bucket = "aceito" if verdict.startswith("aceit") else "rejeitado" if verdict.startswith("rejeit") else "outro"
        cell = by_severity.setdefault(severity, {"aceito": 0, "rejeitado": 0, "outro": 0})
        cell[bucket] += 1
    return by_severity


def _empty_convergence():
    return {
        "rounds_released_by_convergence": 0,
        "convergence_tickets": 0,
        "converged_tickets": 0,
        "breakers_by_signal": {},
        "shadow_breakers_by_signal": {},
        "structural_verdicts": {"LOCAL": 0, "ESTRUTURAL": 0, "AUTOR": 0},
        "r1_structural_barred": 0,
        "r1_structural_b1": 0,
        "r1_structural_reverted_local": 0,
        "r1_structural_rejection_rate": None,
        "b4_avoided_by_scope": 0,
        "shadow_decisions": {"total": 0, "agree": 0, "agreement_rate": None},
    }


def _convergence_unit(state, item):
    data = _empty_convergence()
    if not isinstance(state, dict) or not isinstance(item, dict):
        return data
    unit_id = str(item.get("id") or "")
    reviews = state.get("reviews") if isinstance(state.get("reviews"), dict) else {}
    for key, entry in reviews.items():
        if key != unit_id and not str(key).startswith(unit_id + "#"):
            continue
        if not isinstance(entry, dict):
            continue
        for cycle in entry.get("cycles") or []:
            if not isinstance(cycle, dict):
                continue
            for record in cycle.get("rounds") or []:
                if not isinstance(record, dict):
                    continue
                if record.get("released_by_convergence") or record.get("convergence_ticket_id"):
                    data["rounds_released_by_convergence"] += 1
            unique_tickets = {}
            for ticket in cycle.get("convergence_tickets") or []:
                if not isinstance(ticket, dict):
                    continue
                key_ticket = (
                    cycle.get("cycle"),
                    ticket.get("round"),
                    ticket.get("head_sha"),
                )
                unique_tickets[key_ticket] = ticket
            for ticket in unique_tickets.values():
                data["convergence_tickets"] += 1
                if ticket.get("converge") is True:
                    data["converged_tickets"] += 1
                if ticket.get("naive_would_open_b4") is True:
                    data["b4_avoided_by_scope"] += 1
            for breaker in cycle.get("breakers") or []:
                if not isinstance(breaker, dict):
                    continue
                for signal in breaker.get("signals") or []:
                    data["breakers_by_signal"][str(signal)] = (
                        data["breakers_by_signal"].get(str(signal), 0) + 1
                    )
                verdict = str(breaker.get("verdict") or "").upper()
                if verdict in data["structural_verdicts"]:
                    data["structural_verdicts"][verdict] += 1
                if breaker.get("round") == 1 and "B1" in (breaker.get("signals") or []):
                    data["r1_structural_b1"] += 1
                    if verdict == "LOCAL":
                        data["r1_structural_reverted_local"] += 1
            for breaker in cycle.get("shadow_breakers") or []:
                if not isinstance(breaker, dict):
                    continue
                for signal in breaker.get("signals") or []:
                    data["shadow_breakers_by_signal"][str(signal)] = (
                        data["shadow_breakers_by_signal"].get(str(signal), 0) + 1
                    )
                verdict = str(breaker.get("verdict") or "").upper()
                if verdict in data["structural_verdicts"]:
                    data["structural_verdicts"][verdict] += 1
                if breaker.get("round") == 1 and "B1" in (breaker.get("signals") or []):
                    data["r1_structural_b1"] += 1
                    if verdict == "LOCAL":
                        data["r1_structural_reverted_local"] += 1
            rejections = cycle.get("structural_rejections") or []
            if isinstance(rejections, list):
                data["r1_structural_barred"] += sum(
                    1 for item_ in rejections
                    if isinstance(item_, dict) and item_.get("round") == 1
                )
            decisions = cycle.get("shadow_decisions") or []
            if isinstance(decisions, list):
                for decision in decisions:
                    if not isinstance(decision, dict):
                        continue
                    engine = decision.get("engine_would_release")
                    author = decision.get("author_approved")
                    if type(engine) is bool and type(author) is bool:
                        data["shadow_decisions"]["total"] += 1
                        if engine == author:
                            data["shadow_decisions"]["agree"] += 1
    r1_denom = data["r1_structural_barred"] + data["r1_structural_b1"]
    if r1_denom:
        data["r1_structural_rejection_rate"] = round(
            data["r1_structural_reverted_local"] / r1_denom, 3
        )
    total_decisions = data["shadow_decisions"]["total"]
    if total_decisions:
        data["shadow_decisions"]["agreement_rate"] = round(
            data["shadow_decisions"]["agree"] / total_decisions, 3
        )
    return data


def merge_convergence(target, source):
    if not isinstance(source, dict):
        return target
    for key in (
        "rounds_released_by_convergence",
        "convergence_tickets",
        "converged_tickets",
        "r1_structural_barred",
        "r1_structural_b1",
        "r1_structural_reverted_local",
        "b4_avoided_by_scope",
    ):
        target[key] = target.get(key, 0) + int(source.get(key) or 0)
    for key in ("breakers_by_signal", "shadow_breakers_by_signal"):
        for name, count in (source.get(key) or {}).items():
            target[key][name] = target[key].get(name, 0) + int(count or 0)
    for name, count in (source.get("structural_verdicts") or {}).items():
        if name in target["structural_verdicts"]:
            target["structural_verdicts"][name] += int(count or 0)
    shadow = source.get("shadow_decisions") or {}
    target["shadow_decisions"]["total"] += int(shadow.get("total") or 0)
    target["shadow_decisions"]["agree"] += int(shadow.get("agree") or 0)
    r1_denom = target["r1_structural_barred"] + target["r1_structural_b1"]
    target["r1_structural_rejection_rate"] = (
        round(target["r1_structural_reverted_local"] / r1_denom, 3)
        if r1_denom else None
    )
    decisions = target["shadow_decisions"]["total"]
    target["shadow_decisions"]["agreement_rate"] = (
        round(target["shadow_decisions"]["agree"] / decisions, 3)
        if decisions else None
    )
    return target


def convergence_metrics(state, item):
    return _convergence_unit(state, item)


def merge_findings(target, source):
    for severity, cell in (source or {}).items():
        dest = target.setdefault(severity, {"aceito": 0, "rejeitado": 0, "outro": 0})
        for bucket in ("aceito", "rejeitado", "outro"):
            dest[bucket] += cell.get(bucket, 0)
    return target


def sorted_severities(names):
    names = set(names)
    known = [s for s in SEVERITY_ORDER if s in names]
    return known + sorted(names - set(known))


# --------------------------------------------------------------------------------------------------
# Fontes (disco)
# --------------------------------------------------------------------------------------------------


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def muse_home():
    return Path(os.environ.get("MUSE_HOME") or Path.home() / ".local/share/muse")


def dsh_home():
    return Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh")


def read_lines(path):
    with Path(path).open("r", encoding="utf-8", errors="replace") as handle:
        return handle.read().splitlines()


def find_codex_rollout(session, home=None):
    root = (home or codex_home()) / "sessions"
    if not root.is_dir() or not UUID_RE.match(session or ""):
        return None
    found = sorted(root.glob(f"**/rollout-*-{session}.jsonl"))
    return found[0] if found else None


def find_claude_subagent(agent_id, projects=None):
    projects = projects or claude_profile.projects_dir()
    agent_id = re.sub(r"^agent-", "", str(agent_id or ""))
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", agent_id or ""):
        return None
    found = sorted(projects.glob(f"*/*/subagents/agent-{agent_id}.jsonl"))
    return found[0] if found else None


def contains_text(path, needle, chunk=1 << 20):
    data = needle.encode()
    tail = b""
    with Path(path).open("rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                return False
            if data in tail + block:
                return True
            tail = block[-len(data):]


def find_claude_orchestrator_transcript(orchestrator, created_epoch, projects=None):
    """Transcrição da sessão do orquestrador. O `session_id` do state pode ser o UUID da transcrição ou o
    ID de host (`local_…`); neste caso procura o ID dentro das transcrições do projeto da `cwd`."""
    projects = projects or claude_profile.projects_dir()
    if not projects.is_dir():
        return None
    ids = [orchestrator.get("transcript_session"), orchestrator.get("session_id")]
    for sid in ids:
        if sid and UUID_RE.match(str(sid)):
            found = sorted(projects.glob(f"*/{sid}.jsonl"))
            if found:
                return found[0]
    host_id = next((str(i) for i in ids if i and not UUID_RE.match(str(i))), None)
    if not host_id:
        return None
    cwd = orchestrator.get("cwd") or ""
    slug = re.sub(r"[^A-Za-z0-9]", "-", cwd)
    dirs = [projects / slug] if cwd and (projects / slug).is_dir() else []
    if not dirs:
        dirs = [d for d in projects.iterdir() if d.is_dir()]
    for directory in dirs:
        for path in sorted(directory.glob("*.jsonl")):
            try:
                if created_epoch and path.stat().st_mtime < created_epoch:
                    continue
                if contains_text(path, host_id):
                    return path
            except OSError:
                continue
    return None


def export_opencode_session(session, timeout=60):
    """Tentativa única e somente leitura de `opencode session export`; levanta MetricsError se falhar."""
    exe = shutil.which("opencode")
    if not exe:
        raise MetricsError("opencode não encontrado no PATH")
    try:
        proc = subprocess.run(
            [exe, "session", "export", session, "--standalone"],
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MetricsError(f"exportação falhou: {type(exc).__name__}")
    if proc.returncode:
        raise MetricsError(f"exportação saiu com {proc.returncode}")
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise MetricsError("exportação sem JSON válido")


def _epoch_us(value):
    """`recorded_at` do Muse vem em microssegundos."""
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    return value / 1_000_000.0


def parse_muse_session(lines, model=None):
    """Uma amostra por chamada ao modelo no `session.jsonl` do Muse.

    O log traz dois blocos com contagem: `record.quantity` (atribuição por passo, com `usage_id`) e
    `usage` por chamada. Só o segundo entra: o `quantity` não cobre as revisões automáticas e inclui
    passos sem `usage`, então serve para atribuição, não para medir.
    Dedupe por (ts em ms, input, output, cache lido) para o mesmo registro não contar duas vezes.
    `input_tokens` já inclui o cache lido, como no Codex; `output_tokens` já inclui o raciocínio.
    """
    seen, result = set(), []

    def visit(node, ts):
        if isinstance(node, dict):
            usage = node.get("usage")
            if isinstance(usage, dict) and ("input_tokens" in usage or "output_tokens" in usage):
                cached = (_int(usage.get("cached_tokens")) or _int(usage.get("cache_read_tokens"))
                          or _int(usage.get("cached_input_tokens")))
                non_cached = _int(usage.get("non_cached_input_tokens"))
                billed = non_cached or max(0, _int(usage.get("input_tokens")) - cached)
                sample = {
                    "ts": ts,
                    "input": billed,
                    "output": _int(usage.get("output_tokens")),
                    "cache_read": cached,
                    "cache_write": _int(usage.get("cache_write_tokens")),
                    "reasoning": _int(usage.get("reasoning_tokens")) or None,
                    "model": node.get("model") or model,
                    "key": (int(ts * 1000) if ts is not None else None,
                            _int(usage.get("input_tokens")), _int(usage.get("output_tokens")), cached),
                }
                if sample["key"] not in seen:
                    seen.add(sample["key"])
                    result.append(sample)
            for value in node.values():
                visit(value, ts)
        elif isinstance(node, list):
            for value in node:
                visit(value, ts)

    for entry in _json_lines(lines):
        visit(entry, _epoch_us(entry.get("recorded_at")))
    return result


def parse_dsh_session(lines):
    """Uma amostra por `assistant/message` no `session.v4.jsonl` do DSH.

    O mesmo `usage` aparece de novo dentro dos chunks do stream; ler só `data.usage` evita o dobro.
    `inputTokens` é a parte não cacheada (total = input + output + cacheRead).
    """
    seen, result = set(), []
    for entry in _json_lines(lines):
        if entry.get("type") != "assistant/message":
            continue
        data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
        usage = data.get("usage")
        if not isinstance(usage, dict) or ("inputTokens" not in usage and "outputTokens" not in usage):
            continue
        ts = parse_ts(entry.get("time"))
        key = (entry.get("seq"), data.get("turn"), data.get("step"),
               _int(usage.get("inputTokens")), _int(usage.get("outputTokens")))
        if key in seen:
            continue
        seen.add(key)
        model = None
        message = data.get("message") if isinstance(data.get("message"), dict) else {}
        if isinstance(message.get("model"), str):
            model = message["model"]
        result.append({
            "ts": ts,
            "input": _int(usage.get("inputTokens")),
            "output": _int(usage.get("outputTokens")),
            "cache_read": _int(usage.get("cacheReadTokens")),
            "cache_write": _int(usage.get("cacheWriteTokens")),
            "reasoning": None,
            "model": model,
            "key": key,
        })
    return result


def parse_dsh_events(lines):
    """Consumo dos eventos JSONL do `dsh --json`/sessão DSH.

    No `evidence/` do run, cada passo fecha com `status`/`step_end` e `usage`; na sessão, cada
    resposta é um `assistant/message` com `data.usage`. Um contador por evento (dedupe pela chave
    turno/passo/contagens). `inputTokens` já é a parte não cacheada (total = input+output+cacheRead).
    """
    seen, result = set(), []
    for entry in _json_lines(lines):
        kind = entry.get("type")
        data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
        model = None
        if kind == "status" and entry.get("phase") == "step_end":
            usage = entry.get("usage")
            turn, step = entry.get("turn"), entry.get("step")
        elif kind == "assistant/message":
            usage = data.get("usage")
            turn, step = data.get("turn"), data.get("step")
            message = data.get("message") if isinstance(data.get("message"), dict) else {}
            if isinstance(message.get("model"), str):
                model = message["model"]
        else:
            continue
        if not isinstance(usage, dict) or ("inputTokens" not in usage and "outputTokens" not in usage):
            continue
        key = (
            entry.get("seq"), parse_ts(entry.get("time")), turn, step,
            _int(usage.get("inputTokens")), _int(usage.get("outputTokens")),
            _int(usage.get("cacheReadTokens")), _int(usage.get("cacheWriteTokens")),
        )
        if key in seen:
            continue
        seen.add(key)
        result.append({
            "ts": parse_ts(entry.get("time")),
            "input": _int(usage.get("inputTokens")),
            "output": _int(usage.get("outputTokens")),
            "cache_read": _int(usage.get("cacheReadTokens")),
            "cache_write": _int(usage.get("cacheWriteTokens")),
            "reasoning": _int(usage.get("reasoningTokens")) or None,
            "model": model,
            "key": key,
        })
    return result


START_SLACK = 120.0
END_SLACK = 600.0
TIE_SLACK = 5.0


def pick_session(candidates, anchor):
    """Escolhe a sessão cujo FIM fica mais perto do fim do agente (o log que o orquestrador gravou).

    As duas pontas são o mesmo instante: o harness fecha a sessão quando o processo termina e o log
    do agente é escrito no mesmo momento. `candidates` = [(path, end_epoch)]; sem âncora ou acima de
    `END_SLACK` segundos, nada é escolhido (`n/d` em vez de chute).
    """
    if anchor is None or not candidates:
        return None
    ranked = sorted((abs(end - anchor), path) for path, end in candidates if end is not None)
    if not ranked or ranked[0][0] > END_SLACK:
        return None
    if len(ranked) > 1 and ranked[1][0] - ranked[0][0] < TIE_SLACK:
        return None  # duas sessões praticamente à mesma distância: n/d, nunca chute
    return ranked[0][1]


def find_muse_sessions(worktree, home=None):
    """Sessão do Muse da worktree cujo fim (updated_at do índice) casa com o fim do agente."""
    worktree = str(Path(worktree).resolve()) if worktree else ""
    home = home or muse_home()
    db = home / "session-index.db"
    if not worktree or not db.is_file():
        return []
    try:
        uri = f"{Path(db).resolve().as_uri()}?mode=ro"
        with sqlite3.connect(uri, uri=True) as connection:
            rows = connection.execute(
                "select session_log_path, updated_at_us, workspace_root from sessions"
            ).fetchall()
    except sqlite3.Error:
        return []
    picked = []
    for path, updated, root in rows:
        if not root or str(Path(root).resolve()) != worktree:
            continue
        if Path(path).is_file():
            picked.append((Path(path), _epoch_us(updated)))
    return picked


def dsh_session_files(home=None):
    root = (home or dsh_home()) / "sessions"
    if not root.is_dir():
        return []
    return sorted(root.glob("*/session-*/session.v4.jsonl.zstd"))


def read_compressed_lines(path, timeout=120):
    """Linhas de um `.zstd`; sem o binário `zstd`, `MetricsError` (nunca estimativa)."""
    exe = shutil.which("zstd")
    if not exe:
        raise MetricsError("binário zstd ausente")
    try:
        proc = subprocess.run([exe, "-dc", str(path)], capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MetricsError(f"leitura do log DSH falhou: {type(exc).__name__}")
    if proc.returncode:
        raise MetricsError(f"leitura do log DSH saiu com {proc.returncode}")
    return proc.stdout.splitlines()


def read_first_line(path, timeout=60):
    """Primeira linha do `.zstd` sem carregar o arquivo inteiro (o cabeçalho traz `cwd`/`createdAt`)."""
    exe = shutil.which("zstd")
    if not exe:
        raise MetricsError("binário zstd ausente")
    try:
        proc = subprocess.Popen([exe, "-dc", str(path)], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
    except OSError as exc:
        raise MetricsError(f"leitura do log DSH falhou: {type(exc).__name__}")
    try:
        line = proc.stdout.readline()
    except (OSError, UnicodeDecodeError) as exc:
        raise MetricsError(f"cabeçalho do log DSH ilegível: {type(exc).__name__}")
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait()
    if not line:
        raise MetricsError("log DSH vazio ou ilegível")
    return line


def find_dsh_sessions(worktree, home=None):
    """Sessão do DSH da worktree cujo fim (mtime do `.zstd`) casa com o fim do agente.

    O diretório é `--<cwd com separadores trocados>--`; como o slug não é uma transformação
    garantida, o filtro fino lê o primeiro registro (que traz `cwd`) e compara o caminho exato.
    """
    worktree = str(Path(worktree).resolve()) if worktree else ""
    if not worktree:
        return []
    name = Path(worktree).name
    picked = []
    for path in dsh_session_files(home):
        if name and name not in str(path.parent.parent.name):
            continue
        try:
            first_line = read_first_line(path)
        except MetricsError:
            # um `.zstd` corrompido no slug não pode derrubar os demais candidatos da unidade
            continue
        first = next(iter(_json_lines([first_line])), {})
        cwd = first.get("cwd")
        if not isinstance(cwd, str) or str(Path(cwd).resolve()) != worktree:
            continue
        try:
            picked.append((path, path.stat().st_mtime))
        except OSError:
            continue
    return picked


def find_dsh_evidence_files(session, run_dir):
    """Arquivos `.jsonl` de `dsh --json` no run cujo evento `session` traz o `session-<uuid>`.

    Aceita `sessionId` (evento do `dsh --json`) ou `id` (log de sessão) e procura no arquivo
    inteiro, não só nas primeiras linhas, para não perder o cabeçalho de sessão.
    """
    session = str(session or "")
    if not DSH_SESSION_RE.match(session):
        return []
    root = Path(run_dir) / "evidence"
    if not root.is_dir():
        return []
    found = []
    for path in sorted(root.rglob("*.jsonl")):
        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    if '"session"' not in line:
                        continue
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if (isinstance(entry, dict) and entry.get("type") == "session"
                            and (entry.get("sessionId") == session
                                 or entry.get("id") == session)):
                        found.append(path)
                        break
        except OSError:
            continue
    return found


def find_dsh_session_logs(session, home=None):
    session = str(session or "")
    if not DSH_SESSION_RE.match(session):
        return []
    root = (home or dsh_home()) / "sessions"
    if not root.is_dir():
        return []
    return sorted(root.glob(f"*/{session}/session.v4.jsonl.zstd"))


class Sources:
    """Resolve amostras de tokens por sessão; guarda cache e índice das evidências do run."""

    def __init__(self, run_dir, projects=None, codex=None, opencode_export=export_opencode_session):
        self.run_dir = Path(run_dir)
        self.projects = projects
        self.codex = codex
        self.opencode_export = opencode_export
        self._index = None
        self._cache = {}

    def evidence_index(self):
        """session/thread -> [events.jsonl] lendo só as primeiras linhas de cada arquivo."""
        if self._index is None:
            index = {}
            for path in sorted((self.run_dir / "evidence").glob("*.events.jsonl")):
                try:
                    with path.open("r", encoding="utf-8", errors="replace") as handle:
                        head = [handle.readline() for _ in range(20)]
                except OSError:
                    continue
                for entry in _json_lines(head):
                    sid = entry.get("sessionID") or entry.get("thread_id")
                    if sid:
                        index.setdefault(str(sid), []).append(path)
                        break
            self._index = index
        return self._index

    def _file_path(self, value):
        if not value:
            return None
        path = Path(str(value)).expanduser()
        if path.is_absolute():
            return path if path.is_file() else None
        for candidate in (self.run_dir / path, path):
            if candidate.is_file():
                return candidate
        return None

    def _cached(self, key, loader):
        if key not in self._cache:
            try:
                self._cache[key] = loader()
            except (MetricsError, OSError) as exc:
                self._cache[key] = exc
        value = self._cache[key]
        if isinstance(value, Exception):
            raise value
        return value

    def opencode(self, session):
        def load():
            paths = self.evidence_index().get(session) or []
            samples, seen = [], set()
            for path in paths:
                for sample in parse_opencode_events(read_lines(path)):
                    if sample["key"] is None or sample["key"] not in seen:
                        seen.add(sample["key"])
                        samples.append(sample)
            if samples:
                return samples, f"evidence/{paths[0].name}" + (" +" if len(paths) > 1 else "")
            if self.opencode_export is None:
                raise MetricsError("sem eventos em evidence/ e exportação do OpenCode desativada")
            try:
                return parse_opencode_export(self.opencode_export(session)), "opencode session export"
            except MetricsError as exc:
                raise MetricsError(f"sem eventos em evidence/ e {exc}")

        return self._cached(("oc", session), load)

    def codex_session(self, session, transcript=None):
        def load():
            path = self._file_path(transcript)
            path = path or find_codex_rollout(session, self.codex)
            if path:
                samples = parse_codex_rollout(read_lines(path))
                if samples:
                    return samples, "codex rollout"
            for event_path in self.evidence_index().get(session) or []:
                samples = parse_codex_events(read_lines(event_path))
                if samples:
                    return samples, f"evidence/{event_path.name}"
            raise MetricsError("transcrição do Codex ausente e sem eventos com usage em evidence/")

        return self._cached(("cx", session, str(transcript)), load)

    def claude_subagent(self, agent_id, transcript=None):
        def load():
            path = self._file_path(transcript)
            if not path:
                path = find_claude_subagent(agent_id, self.projects)
            if not path and UUID_RE.match(str(agent_id or "")):
                path = find_claude_transcript(str(agent_id), self.projects)
            if not path:
                raise MetricsError("transcrição do agente Claude indisponível ou ambígua")
            return parse_claude_lines(read_lines(path)), "claude subagent"

        return self._cached(("cl", str(agent_id or ""), str(transcript)), load)

    def claude_orchestrator(self, path):
        return self._cached(("clo", str(path)), lambda: (parse_claude_lines(read_lines(path)), "claude orchestrator"))

    def muse_session(self, session):
        """Sessão do runner Muse (`runner: muse`) pelo UUID gravado no agente.

        O `sk_muse_runner.py` fixa a sessão (`--session-id`) e a grava no registro, então o log é
        resolvido direto em `$MUSE_HOME/sessions/<ano>/<mês>/<dia>/<uuid>/session.jsonl` — sem a
        atribuição pelo fim usada para a sessão interativa do orquestrador Muse.
        """
        def load():
            found = sorted((muse_home() / "sessions").glob(f"*/*/*/{session}/session.jsonl"))
            if len(found) != 1:
                raise MetricsError("log da sessão do Muse ausente ou ambíguo")
            samples = parse_muse_session(read_lines(found[0]))
            if not samples:
                raise MetricsError("log do Muse sem bloco `usage`")
            return samples, "muse session.jsonl"

        return self._cached(("mus", str(session)), load)

    def muse_orchestrator(self, session=None, transcript=None):
        """Orquestrador Muse: `session.jsonl` direto ou pela sessão registrada."""
        if transcript and Path(transcript).is_file():
            return self.muse_file(transcript)
        if session and str(session).endswith(".jsonl") and Path(str(session)).is_file():
            return self.muse_file(str(session))

        def load():
            path = None
            if session:
                found = sorted(
                    (muse_home() / "sessions").glob(f"*/*/*/{session}/session.jsonl")
                )
                if len(found) == 1:
                    path = found[0]
            if path is None:
                raise MetricsError("log da sessão do Muse ausente ou ambíguo")
            samples = parse_muse_session(read_lines(path))
            if not samples:
                raise MetricsError("log do Muse sem bloco `usage`")
            return samples, "muse session.jsonl"

        return self._cached(("muso", str(session), str(transcript)), load)

    def muse_file(self, path):
        def load():
            samples = parse_muse_session(read_lines(path))
            if not samples:
                raise MetricsError("log do Muse sem bloco `usage`")
            return samples, "muse session.jsonl"

        return self._cached(("muf", str(path)), load)

    def dsh_file(self, path):
        def load():
            samples = parse_dsh_session(read_compressed_lines(path))
            if not samples:
                raise MetricsError("log do DSH sem `usage` de mensagem")
            return samples, "dsh session log"

        return self._cached(("dsf", str(path)), load)

    def dsh_session(self, session, transcript=None):
        """Consumo de todas as execuções da sessão DSH (`session-<uuid>`).

        Prioriza os eventos JSONL de `dsh --json` em `<RUN_DIR>/evidence/` (somando os arquivos
        do mesmo `sessionId`, implementação e correções); sem eles, lê o `.zstd` da sessão em
        `$DSH_HOME/sessions/*/session-<uuid>/`. A soma é da sessão inteira, sem recortar pela
        janela de um agente (o estado pode guardar só a última execução do mesmo agente).
        """
        def load():
            paths = find_dsh_evidence_files(session, self.run_dir)
            samples, used = [], []
            for path in paths:
                try:
                    part = parse_dsh_events(read_lines(path))
                except OSError:
                    continue
                if not part:
                    continue
                used.append(path)
                # Cada arquivo é uma execução/processo: turnos podem reiniciar em 1, então a
                # dedupe é só dentro do arquivo (parse_dsh_events), nunca entre arquivos.
                samples.extend(part)
            if samples:
                extra = f" +{len(used) - 1}" if len(used) > 1 else ""
                return samples, f"evidence/{used[0].name}{extra}"

            transcript_path = self._file_path(transcript)
            if transcript_path:
                if str(transcript_path).lower().endswith(".zstd"):
                    return self.dsh_file(transcript_path)
                samples = parse_dsh_events(read_lines(transcript_path))
                if not samples:
                    raise MetricsError("transcrição DSH sem `usage`")
                return samples, "dsh transcript"

            logs = find_dsh_session_logs(session)
            if len(logs) == 1:
                return self.dsh_file(logs[0])
            if len(logs) > 1:
                raise MetricsError("log da sessão DSH ambíguo em $DSH_HOME")
            if not DSH_SESSION_RE.match(str(session or "")):
                raise MetricsError(f"formato de sessão DSH inválido ({str(session)[:16]}…)")
            raise MetricsError("sessão DSH sem evidência no run e sem log em $DSH_HOME")

        return self._cached(("dss", str(session), str(transcript)), load)

    def codex_orchestrator(self, session):
        return self.codex_session(session)

    def antigravity_orchestrator(self, session, transcript=None):
        def load():
            path = self._file_path(transcript) if transcript else find_antigravity_transcript(session)
            if not path or not Path(path).is_file():
                raise MetricsError("transcrição da sessão Antigravity (transcript.jsonl) não encontrada")
            samples = parse_antigravity_transcript(read_lines(path))
            if not samples:
                raise MetricsError("transcrição Antigravity sem contadores de tokens")
            return samples, "antigravity transcript"

        return self._cached(("agy", str(session), str(transcript)), load)

    def opencode_orchestrator(self, session):
        return self.opencode(session)


def runner_kind(runner):
    """Harness a partir do `runner` gravado no agente (`muse exec`, `dsh headless`, `codex`, ...)."""
    text = str(runner or "").strip().lower()
    if not text:
        return None
    first = text.split()[0]
    name = Path(first).name
    if name in ("muse", "dsh", "codex", "claude", "opencode", "antigravity"):
        return name
    if name == "agy":
        return "antigravity"
    if name.startswith("claude-"):
        return "claude"
    return None


def origin_kind(path):
    """Harness deduzido pela origem do arquivo de transcrição (nunca só pelo UUID)."""
    if not path:
        return None
    text = str(path).replace("\\", "/")
    name = text.rsplit("/", 1)[-1].lower()
    if name.endswith(".zstd") or name.startswith("session.v4.jsonl"):
        return "dsh"
    if name == "session.jsonl":
        return "muse"
    if name.startswith("rollout-") and name.endswith(".jsonl"):
        return "codex"
    if name.startswith("agent-") and name.endswith(".jsonl"):
        return "claude"
    if name.endswith(".jsonl") and "/projects/" in text:
        return "claude"
    try:
        sample = Path(text)
        if sample.is_file():
            with sample.open("r", encoding="utf-8", errors="replace") as handle:
                for _ in range(20):
                    line = handle.readline()
                    if not line:
                        break
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    if "recorded_at" in entry:
                        return "muse"
                    payload = entry.get("payload")
                    if isinstance(payload, dict) and "event" in payload:
                        return "muse"
                    kind = entry.get("type")
                    if kind == "session" and (
                        DSH_SESSION_RE.match(str(entry.get("sessionId") or ""))
                        or DSH_SESSION_RE.match(str(entry.get("id") or ""))
                    ):
                        return "dsh"
                    if kind == "status" and isinstance(entry.get("usage"), dict):
                        return "dsh"
                    if kind in ("session_meta", "response_item", "event_msg", "turn_context"):
                        return "codex"
                    if kind in ("assistant", "user", "system") and "message" in entry:
                        return "claude"
    except OSError:
        pass
    return None


def session_kind(session, transcript=None, origin=None):
    """Classifica a sessão por origem; UUID sozinho é ambíguo (Codex/Muse/Claude)."""
    session = str(session or "")
    from_path = origin_kind(origin if origin is not None else transcript)
    if from_path:
        return from_path
    if DSH_SESSION_RE.match(session):
        return "dsh"
    if session.startswith("ses_"):
        return "opencode"
    if CLAUDE_AGENT_RE.match(session):
        return "claude"
    if UUID_RE.match(session):
        return None
    return None


def find_muse_session_path(session, home=None):
    if not UUID_RE.match(str(session or "")):
        return None
    root = (home or muse_home()) / "sessions"
    if not root.is_dir():
        return None
    found = sorted(root.glob(f"*/*/*/{session}/session.jsonl"))
    return found[0] if len(found) == 1 else None


def _claude_transcript_matches(session, projects=None):
    if not UUID_RE.match(str(session or "")):
        return []
    projects = projects or claude_profile.projects_dir()
    if not projects.is_dir():
        return []
    return sorted(projects.glob(f"*/{session}.jsonl"))


def find_claude_transcript(session, projects=None):
    """Transcrição Claude única para a sessão; vários candidatos são ambíguos (None)."""
    found = _claude_transcript_matches(session, projects)
    return found[0] if len(found) == 1 else None


# --------------------------------------------------------------------------------------------------
# Coleta por unidade
# --------------------------------------------------------------------------------------------------


def load_state(run_dir):
    path = Path(run_dir) / "state.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MetricsError(f"state.json ilegível em {run_dir}: {type(exc).__name__}")


def find_unit(state, unit):
    for item in state.get("queue") or []:
        if item.get("id") == unit:
            return item
    raise MetricsError(f"unidade {unit} não está na fila do run")


def _round_count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def unit_rounds(state, item):
    """Rodadas de revisão/correção da unidade a partir do estado real.

    Revisão: rodadas concluídas em `state.reviews` (chaves `<ID>` e `<ID>#<etapa>`, incluindo
    `legacy_rounds` importados) mais revisões finais concluídas em `delivery.reviews`; a chave
    `<ID>#final` espelha `delivery.reviews` e não soma de novo
    (`status: completed`). Tentativas canceladas/em andamento/falhas não contam como rodada.
    Correção: rodada de revisão concluída que pediu mudanças e foi seguida de correção — em
    `state.reviews`, uma rodada regular não aprovada com rodada posterior; em `delivery.reviews`,
    uma revisão final concluída não `APROVAR` seguida de tentativa com `correction_round` maior
    (>= 2) ou `correction_of` apontando para ela. Revisão não aprovada sem correção posterior
    não conta, e `delivery.correction_round` cru nunca é o valor de `fix` (ele começa em 1 e
    conta orçamento, não correções executadas). Sem `delivery`, soma-se o contador legado
    `rounds.fix` e o `rounds.fix` das etapas do plano de bug; unidade antiga sem dados válidos
    devolve `review` e `fix` ambos `None` (n/d).
    """
    reviews = state.get("reviews") if isinstance(state, dict) else None
    unit_id = str(item.get("id") or "") if isinstance(item, dict) else ""
    review = 0
    regular_corrections = 0
    found = False
    if isinstance(reviews, dict) and unit_id:
        for key, entry in reviews.items():
            key = str(key)
            if key != unit_id and not key.startswith(unit_id + "#"):
                continue
            if not isinstance(entry, dict):
                continue
            if key == f"{unit_id}#final" and isinstance(item.get("delivery"), dict):
                continue  # espelho de `delivery.reviews`, contado abaixo
            found = True
            ordered = []
            for cycle in entry.get("cycles") or []:
                if not isinstance(cycle, dict):
                    continue
                legacy = _round_count(cycle.get("legacy_rounds"))
                if legacy:
                    review += legacy
                for record in cycle.get("rounds") or []:
                    if isinstance(record, dict):
                        ordered.append(record)
                        if record.get("status") == "completed":
                            review += 1
            for pos, record in enumerate(ordered):
                if record.get("status") != "completed":
                    continue
                result = str(record.get("result") or "").strip().lower()
                if result and result != "approved" and pos + 1 < len(ordered):
                    regular_corrections += 1

    delivery = item.get("delivery") if isinstance(item, dict) else None
    delivery_corrections = 0
    if isinstance(delivery, dict):
        found = True
        records = [r for r in delivery.get("reviews") or [] if isinstance(r, dict)]
        for record in records:
            if record.get("status") == "completed":
                review += 1
        for pos, record in enumerate(records):
            if record.get("status") != "completed":
                continue
            verdict = str(record.get("verdict") or "").strip().upper()
            if not verdict or verdict == "APROVAR":
                continue
            current = _round_count(record.get("correction_round"))
            review_id = record.get("id")
            for later in records[pos + 1:]:
                later_round = _round_count(later.get("correction_round"))
                if review_id and later.get("correction_of") == review_id:
                    delivery_corrections += 1
                    break
                if (later_round is not None and later_round >= 2
                        and (current is None or later_round > current)):
                    delivery_corrections += 1
                    break

    legacy = item.get("rounds") if isinstance(item, dict) else None
    legacy_review = _round_count(legacy.get("review")) if isinstance(legacy, dict) else None
    legacy_fix = _round_count(legacy.get("fix")) if isinstance(legacy, dict) else None
    plan_fix = None
    plan = item.get("execution_plan") if isinstance(item, dict) else None
    if isinstance(plan, dict):
        total = 0
        has_plan_rounds = False
        for step in plan.get("steps") or []:
            if not isinstance(step, dict):
                continue
            step_rounds = step.get("rounds") if isinstance(step.get("rounds"), dict) else {}
            value = _round_count(step_rounds.get("fix"))
            if value is not None:
                has_plan_rounds = True
                total += value
        if has_plan_rounds:
            plan_fix = total

    if not found:
        if legacy_review is None and legacy_fix is None and plan_fix is None:
            return {"review": None, "fix": None}
        if legacy_fix is None and plan_fix is None:
            fix = None
        else:
            fix = (legacy_fix or 0) + (plan_fix or 0)
        return {"review": legacy_review, "fix": fix}

    if isinstance(delivery, dict):
        fix = regular_corrections + delivery_corrections
    else:
        fix = regular_corrections + (legacy_fix or 0) + (plan_fix or 0)
    return {"review": review, "fix": fix}


def unit_window(state, item, log_events):
    """(início, fim, fontes) da unidade: agentes registrados, merge do PR e linhas do RUN_LOG com a tag."""
    starts, ends, sources = [], [], set()
    for agent in item.get("agents") or []:
        start = parse_ts(agent.get("started_at"))
        end = parse_ts(agent.get("ended_at") or agent.get("finished_at"))
        if start is not None:
            starts.append(start)
            sources.add("agents[].started_at")
        if end is not None:
            ends.append(end)
            sources.add("agents[].ended_at")
    merged = parse_ts((item.get("pr") or {}).get("merged_at")) if isinstance(item.get("pr"), dict) else None
    if merged is not None:
        ends.append(merged)
        sources.add("pr.merged_at")
    tag = str(item.get("id", "")).lower()
    tagged = [ts for ts, t in log_events if t == tag]
    if tagged:
        starts.append(min(tagged))
        ends.append(max(tagged))
        sources.add("RUN_LOG")
    start = min(starts) if starts else None
    end = max(ends + ([start] if start is not None else [])) if (ends or starts) else None
    return start, end, sorted(sources)


def tokens_or_none(samples, since, until):
    kept, undated = slice_samples(samples, since, until)
    return kept, undated


def shared_windows(agents):
    """Janela por agente quando várias entradas reutilizam a mesma sessão na unidade."""
    groups = {}
    for index, agent in enumerate(agents):
        if agent.get("session"):
            groups.setdefault(str(agent["session"]), []).append(index)
    windows, blocked = {}, set()
    for members in groups.values():
        if len(members) < 2:
            continue
        starts = [parse_ts(agents[i].get("started_at")) for i in members]
        if any(s is None for s in starts):
            blocked.update(members[1:])
            windows[members[0]] = (None, None)
            continue
        order = sorted(range(len(members)), key=lambda k: starts[k])
        for pos, k in enumerate(order):
            since = None if pos == 0 else starts[k]
            until = starts[order[pos + 1]] if pos + 1 < len(order) else None
            windows[members[k]] = (since, until)
    return windows, blocked


def agent_finish(agent, run_dir):
    """Fim do agente: `ended_at`/`finished_at` ou, na falta, o mtime do log gravado pelo orquestrador."""
    explicit = parse_ts(agent.get("ended_at") or agent.get("finished_at"))
    if explicit is not None:
        return explicit
    relative = agent.get("result_file")
    if not relative:
        return None
    path = Path(run_dir) / str(relative) if not Path(relative).is_absolute() else Path(relative)
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def agent_windows(agents):
    """Janela por agente: `started_at` até `ended_at`/`finished_at` ou o início do próximo agente.

    Muse interativo e DSH não têm id de sessão no estado: sem fim explícito, o próximo `started_at` fecha a
    janela — é o que separa duas reviews da mesma unidade (sessões distintas no mesmo harness).
    """
    parsed = []
    for agent in agents:
        if not isinstance(agent, dict):
            parsed.append((None, None))
            continue
        start = parse_ts(agent.get("started_at"))
        end = parse_ts(agent.get("ended_at") or agent.get("finished_at"))
        parsed.append((start, end))
    starts = sorted(s for s, _ in parsed if s is not None)
    result = []
    for start, end in parsed:
        if end is None and start is not None:
            later = [s for s in starts if s > start]
            end = later[0] if later else None
        result.append((start, end))
    return result


def assign_sessions(agents, worktree, run_dir):
    """Atribui uma sessão Muse/DSH a cada agente, sem repetir arquivo e pelo fim mais próximo.

    Agentes sem `result_file`/`ended_at` não têm âncora e ficam de fora (`n/d`). A ordenação por
    distância é global: um agente que perde a sessão para outro mais próximo recebe `n/d`, nunca a
    sessão do vizinho.
    """
    claimants = []
    cache = {}
    for index, agent in enumerate(agents or []):
        if not isinstance(agent, dict):
            continue
        kind = runner_kind(agent.get("runner"))
        if kind not in ("muse", "dsh") or agent.get("session"):
            continue
        anchor = agent_finish(agent, run_dir)
        if anchor is None:
            continue
        start = parse_ts(agent.get("started_at"))
        if kind not in cache:
            try:
                cache[kind] = (find_muse_sessions(worktree) if kind == "muse"
                               else find_dsh_sessions(worktree))
            except MetricsError:
                cache[kind] = []
        candidates = cache[kind] or []
        for path, end in candidates:
            if end is None:
                continue
            if start is not None and end < start - START_SLACK:
                continue
            distance = abs(end - anchor)
            if distance <= END_SLACK:
                claimants.append((distance, index, kind, path))
    claimants.sort(key=lambda item: (item[0], item[1], str(item[3])))
    blocked = set()
    for distance, index, _kind, path in claimants:
        rivals = [c for c in claimants
                  if c[3] == path and c[1] != index and abs(c[0] - distance) < TIE_SLACK]
        if rivals:
            blocked.add(path)  # disputa praticamente empatada: a sessão não vai para ninguém
    assigned, used = {}, set(blocked)
    for distance, index, kind, path in claimants:
        if index in assigned or path in used:
            continue
        assigned[index] = (kind, path)
        used.add(path)
    return assigned


def collect_agent(agent, sources, window, blocked, warnings, label, worktree=None, session_path=None):
    session = agent.get("session")
    runner = agent.get("runner")
    verification = agent.get("verification") if isinstance(agent.get("verification"), dict) else {}
    transcript = verification.get("transcript")
    kind = runner_kind(runner) or session_kind(session, transcript)
    if kind is None and isinstance(agent, dict):
        explicit = agent.get("harness") or agent.get("runner_harness")
        if explicit in ("muse", "codex", "claude", "opencode", "dsh", "antigravity"):
            kind = explicit
    claude_ambiguous = 0
    if kind is None and session and UUID_RE.match(str(session)):
        if find_codex_rollout(str(session), getattr(sources, "codex", None)):
            kind = "codex"
        elif find_muse_session_path(str(session)):
            kind = "muse"
        else:
            matches = _claude_transcript_matches(
                str(session), getattr(sources, "projects", None)
            )
            if len(matches) == 1:
                kind = "claude"
            elif len(matches) > 1:
                claude_ambiguous = len(matches)
    entry = {
        "role": agent.get("role"),
        "profile_role": agent.get("profile_role"),
        "papel": normalize_role(agent.get("profile_role") or agent.get("role")),
        "runner": runner or kind,
        "model": agent.get("model"),
        "effort": agent.get("effort") or agent.get("variant"),
        "session": session,
        "mission_id": agent.get("call") or agent.get("review_round"),
        "started_at": agent.get("started_at"),
        "ended_at": agent.get("ended_at"),
        "tokens": None,
        "turns": None,
        "source": None,
    }
    if not session and kind in ("muse", "dsh") and not transcript:
        # Muse interativo e DSH antigo não gravam id de sessão no estado: a sessão foi atribuída
        # pelo fim do agente. DSH com `session-<uuid>` resolve direto pela sessão, abaixo.
        if session_path is None:
            warnings.append(f"{label}: sessão do {kind.upper()} não encontrada para a worktree")
            return entry
        try:
            samples, source = (sources.muse_file(session_path) if kind == "muse"
                               else sources.dsh_file(session_path))
        except (MetricsError, OSError) as exc:
            warnings.append(f"{label}: {exc}")
            return entry
        models = sorted({s["model"] for s in samples if s.get("model")})
        if models:
            entry["observed_models"] = models
        entry["tokens"] = sum_samples(samples)
        entry["turns"] = len(samples)
        entry["source"] = source
        entry["session_file"] = str(session_path)
        return entry
    if not session and not transcript:
        mission = agent.get("call") or agent.get("review_round")
        detail = f"; revisão {mission}" if mission is not None else ""
        if entry["papel"] == "revisor":
            warnings.append(
                f"{label}: transcrição do revisor indisponível (sem sessão/transcript{detail}); "
                "tokens não medidos"
            )
        else:
            warnings.append(
                f"{label}: agente sem sessão nem transcrição{detail}; tokens indisponíveis"
            )
        return entry
    if blocked:
        warnings.append(f"{label}: sessão compartilhada com outra entrada; tokens atribuídos só à primeira")
        return entry
    if kind == "dsh":
        try:
            samples, source = sources.dsh_session(str(session or ""), transcript)
        except (MetricsError, OSError) as exc:
            warnings.append(f"{label}: {exc}")
            return entry
        models = sorted({s["model"] for s in samples if s.get("model")})
        if models:
            entry["observed_models"] = models
        entry["tokens"] = sum_samples(samples)
        entry["turns"] = len(samples)
        entry["source"] = source
        return entry
    if kind is None and claude_ambiguous:
        warnings.append(
            f"{label}: transcrição do Claude ambígua para {str(session)[:12]}… "
            f"({claude_ambiguous} candidatos)"
        )
        return entry
    try:
        if kind == "opencode":
            samples, source = sources.opencode(str(session))
        elif kind == "codex":
            samples, source = sources.codex_session(str(session), transcript)
        elif kind == "claude":
            samples, source = sources.claude_subagent(str(session or ""), transcript)
        elif kind == "muse":
            if transcript and Path(transcript).is_file():
                samples, source = sources.muse_file(transcript)
            else:
                samples, source = sources.muse_session(str(session))
        elif kind == "antigravity":
            samples, source = sources.antigravity_orchestrator(str(session or ""), transcript)
        else:
            raise MetricsError(f"formato de sessão desconhecido ({str(session)[:12]}…)")
    except (MetricsError, OSError) as exc:
        warnings.append(f"{label}: {exc}")
        return entry
    kept, undated = slice_samples(samples, *window)
    if undated:
        warnings.append(f"{label}: {undated} registros sem timestamp ficaram fora da janela")
    models = sorted({s["model"] for s in samples if s.get("model")})
    if models:
        entry["observed_models"] = models
    entry["tokens"] = sum_samples(kept)
    entry["turns"] = len(kept)
    entry["source"] = source
    return entry


def collect_orchestrator(state, item, start, end, sources, args_since, args_until, transcript_override, warnings):
    orch = state.get("orchestrator") or {}
    harness = orch.get("harness") or "opencode"
    entry = {
        "role": "orchestrator",
        "papel": "orquestrador",
        "runner": harness,
        "model": orch.get("model"),
        "effort": orch.get("effort"),
        "session": orch.get("session_id"),
        "tokens": None,
        "turns": None,
        "source": None,
    }
    since = parse_ts(args_since) if args_since else start
    until = parse_ts(args_until) if args_until else end
    if args_since and since is None:
        raise MetricsError("--since inválido (use ISO-8601)")
    if args_until and until is None:
        raise MetricsError("--until inválido (use ISO-8601)")
    entry["window"] = {"start": iso(since), "end": iso(until)}
    if since is None or until is None:
        warnings.append("orquestrador: sem início/fim da unidade (use --since/--until); tokens indisponíveis")
        return entry
    try:
        if harness == "claude":
            created = parse_ts(state.get("created_at"))
            path = Path(transcript_override) if transcript_override else find_claude_orchestrator_transcript(
                orch, created, sources.projects
            )
            if not path or not Path(path).is_file():
                raise MetricsError("transcrição da sessão do orquestrador não encontrada")
            samples, source = sources.claude_orchestrator(path)
        elif harness == "codex":
            if not orch.get("session_id"):
                raise MetricsError("run sem session_id do orquestrador")
            samples, source = sources.codex_orchestrator(str(orch["session_id"]))
        elif harness == "muse":
            session = orch.get("session_id") or orch.get("session")
            transcript = (
                transcript_override
                or orch.get("transcript")
                or orch.get("session_path")
            )
            if not session and not transcript:
                raise MetricsError("run sem session_id do orquestrador")
            samples, source = sources.muse_orchestrator(
                str(session) if session else None, transcript
            )
        elif harness == "antigravity":
            session = orch.get("session_id") or orch.get("session")
            transcript = (
                transcript_override
                or orch.get("transcript")
                or orch.get("session_path")
            )
            if not session and not transcript:
                raise MetricsError("run sem session_id do orquestrador")
            samples, source = sources.antigravity_orchestrator(
                str(session) if session else None, transcript
            )
        else:
            if not orch.get("session_id"):
                raise MetricsError("run sem session_id do orquestrador")
            samples, source = sources.opencode_orchestrator(str(orch["session_id"]))
    except (MetricsError, OSError) as exc:
        warnings.append(f"orquestrador ({harness}): {exc}")
        return entry
    kept, undated = slice_samples(samples, since, until)
    if undated:
        warnings.append(f"orquestrador: {undated} registros sem timestamp ficaram fora da janela")
    entry["tokens"] = sum_samples(kept)
    entry["turns"] = len(kept)
    entry["source"] = source
    return entry


def aggregate_roles(entries):
    """{papel: {tokens, turns, agents, complete}}; tokens só com o que foi medido (None se nada)."""
    roles = {}
    for entry in entries:
        role = roles.setdefault(entry["papel"], {"tokens": None, "turns": None, "agents": 0, "complete": True})
        role["agents"] += 1
        if entry["tokens"] is None:
            role["complete"] = False
            continue
        role["tokens"] = add_tokens(role["tokens"], entry["tokens"])
        role["turns"] = (role["turns"] or 0) + (entry["turns"] or 0)
    return roles


def _is_reviewer_agent(agent):
    return (
        isinstance(agent, dict)
        and normalize_role(agent.get("profile_role") or agent.get("role")) == "revisor"
    )


def _read_run_json(value, run_dir):
    if not isinstance(value, str) or not value.strip():
        return None
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path(run_dir) / path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _derived_review_agent(record, run_dir):
    """Entrada sintética de revisor a partir de uma rodada concluída do estado.

    Usa `result_file` (quando a rodada o aponta) para achar `session`/`transcript`/`runner`; sem
    transcrição a entrada continua e vira `tokens: null` com aviso, nunca erro.
    """
    record = record if isinstance(record, dict) else {}
    result = _read_run_json(record.get("result_file"), run_dir) or {}
    verification = result.get("verification") if isinstance(result.get("verification"), dict) else {}
    record_verification = record.get("verification") if isinstance(record.get("verification"), dict) else {}
    transcript = (
        record.get("transcript")
        or record_verification.get("transcript")
        or result.get("transcript")
        or verification.get("transcript")
    )
    session = (
        record.get("session")
        or record_verification.get("session")
        or record.get("agent_id")
        or result.get("session")
        or verification.get("session")
    )
    agent = {
        "role": record.get("role") or result.get("role") or "reviewer",
        "runner": result.get("runner") or record.get("runner"),
        "session": session,
        "model": result.get("model") or record.get("model"),
        "effort": result.get("effort") or record.get("effort"),
        "started_at": record.get("started_at") or result.get("started_at"),
        "ended_at": record.get("ended_at") or result.get("ended_at") or result.get("finished_at"),
        "call": record.get("reviewer_id") or record.get("review_id") or record.get("id"),
        "profile_role": record.get("profile_role"),
    }
    if transcript:
        agent["verification"] = {"transcript": str(transcript)}
    if record.get("reviewer_id"):
        agent["mission"] = str(record["reviewer_id"])[:80]
    return agent


def _review_candidate(record, run_dir, regular=False):
    result = _read_run_json(record.get("result_file"), run_dir) or {}
    verification = result.get("verification") if isinstance(result.get("verification"), dict) else {}
    record_verification = record.get("verification") if isinstance(record.get("verification"), dict) else {}
    ids = set()
    for value in (record.get("id"), record.get("review_id"), record.get("reviewer_id"), record.get("call")):
        if value is not None and str(value).strip():
            ids.add(str(value))
    delivery_info = result.get("delivery") if isinstance(result.get("delivery"), dict) else {}
    if delivery_info.get("review_id"):
        ids.add(str(delivery_info["review_id"]))
    sessions = set()
    for value in (
        record.get("session"), record_verification.get("session"), record.get("agent_id"),
        result.get("session"), verification.get("session"),
    ):
        if value is not None and str(value).strip():
            sessions.add(str(value))
    transcripts = set()
    for value in (
        record.get("transcript"), record_verification.get("transcript"),
        result.get("transcript"), verification.get("transcript"),
    ):
        if value is not None and str(value).strip():
            transcripts.add(str(value))
            path = Path(str(value)).expanduser()
            if not path.is_absolute():
                path = Path(run_dir) / path
            transcripts.add(str(path))
    result_files = set()
    if record.get("result_file"):
        raw = str(record["result_file"])
        result_files.add(raw)
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = Path(run_dir) / path
        result_files.add(str(path))
    return {
        "record": record,
        "regular": regular,
        "ids": ids,
        "round": _round_count(record.get("round")) if regular else None,
        "sessions": sessions,
        "transcripts": transcripts,
        "result_files": result_files,
        "result": result,
        "run_dir": Path(run_dir),
    }


def _agent_matches_candidate(agent, candidate):
    if not isinstance(agent, dict):
        return False
    call = agent.get("call") or agent.get("review_id") or agent.get("reviewer_id")
    if call is not None and str(call) in candidate["ids"]:
        return True
    mission = agent.get("mission")
    if mission and any(ident and len(ident) >= 4 and ident in str(mission)
                       for ident in candidate["ids"]):
        return True
    if candidate["round"] is not None:
        agent_round = agent.get("review_round")
        if _round_count(agent_round) == candidate["round"]:
            return True
    session = agent.get("session")
    if session is not None and str(session) in candidate["sessions"]:
        return True
    verification = agent.get("verification") if isinstance(agent.get("verification"), dict) else {}
    transcript = agent.get("transcript") or verification.get("transcript")
    if transcript is not None:
        text = str(transcript)
        if text in candidate["transcripts"]:
            return True
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = candidate["run_dir"] / path
        if str(path) in candidate["transcripts"]:
            return True
    result_file = agent.get("result_file")
    if result_file is not None:
        text = str(result_file)
        if text in candidate["result_files"]:
            return True
        path = Path(text).expanduser()
        if not path.is_absolute():
            path = candidate["run_dir"] / path
        if str(path) in candidate["result_files"]:
            return True
    return False


def _overlap(a_start, a_end, c_start, c_end):
    if None in (a_start, a_end, c_start, c_end):
        return False
    return a_start < c_end and c_start < a_end


def derived_review_agents(state, item, run_dir):
    """Revisores das rodadas concluídas que faltam em `queue[i].agents`.

    Cobre rodadas regulares (`state.reviews`, chaves `<ID>`/`<ID>#etapa`) e revisões finais
    (`delivery.reviews`) concluídas. Revisores já registrados são reconhecidos por
    `call`/`review_id`/`reviewer_id`, `review_round`, `mission`, `session`, `transcript` ou
    `result_file` (e, por último, sobreposição de horário); só as rodadas sem entrada
    registrada são sintetizadas, sem duplicar as já existentes.
    """
    if not isinstance(item, dict):
        return []
    existing_agents = [a for a in (item.get("agents") or []) if _is_reviewer_agent(a)]
    candidates = []
    unit_id = str(item.get("id") or "")
    reviews = state.get("reviews") if isinstance(state, dict) else None
    if isinstance(reviews, dict) and unit_id:
        for key in sorted(str(k) for k in reviews):
            if key != unit_id and not key.startswith(unit_id + "#"):
                continue
            entry = reviews.get(key)
            if not isinstance(entry, dict):
                continue
            if key == f"{unit_id}#final" and isinstance(item.get("delivery"), dict):
                continue  # espelho de `delivery.reviews`, tratado abaixo
            for cycle in entry.get("cycles") or []:
                if not isinstance(cycle, dict):
                    continue
                for record in cycle.get("rounds") or []:
                    if isinstance(record, dict) and record.get("status") == "completed":
                        candidates.append(_review_candidate(record, run_dir, regular=True))
    delivery = item.get("delivery") if isinstance(item.get("delivery"), dict) else None
    if isinstance(delivery, dict):
        for record in delivery.get("reviews") or []:
            if isinstance(record, dict) and record.get("status") == "completed":
                candidates.append(_review_candidate(record, run_dir, regular=False))

    matched = set()
    for agent in existing_agents:
        for index, candidate in enumerate(candidates):
            if index in matched:
                continue
            if _agent_matches_candidate(agent, candidate):
                matched.add(index)
                break
    # Fallback por horário: apenas para revisores sem correspondência explícita.
    for agent in existing_agents:
        if any(_agent_matches_candidate(agent, candidates[i]) for i in matched):
            continue
        a_start = parse_ts(agent.get("started_at"))
        a_end = parse_ts(agent.get("ended_at") or agent.get("finished_at"))
        if a_start is None or a_end is None:
            continue
        options = []
        for index, candidate in enumerate(candidates):
            if index in matched:
                continue
            record = candidate["record"]
            if candidate["regular"]:
                c_start = parse_ts(record.get("reserved_at") or record.get("started_at"))
                c_end = parse_ts(record.get("completed_at") or record.get("ended_at"))
            else:
                c_start = parse_ts(record.get("started_at"))
                c_end = parse_ts(record.get("ended_at"))
            if _overlap(a_start, a_end, c_start, c_end):
                options.append(index)
        if len(options) == 1:
            matched.add(options[0])

    derived = []
    for index, candidate in enumerate(candidates):
        if index not in matched:
            derived.append(_derived_review_agent(candidate["record"], run_dir))
    return derived


def collect_unit(run_dir, unit, since=None, until=None, sources=None, transcript_override=None):
    run_dir = Path(run_dir)
    state = load_state(run_dir)
    item = find_unit(state, unit)
    sources = sources or Sources(run_dir)
    warnings = []
    try:
        log_events = parse_run_log((run_dir / "RUN_LOG.md").read_text(encoding="utf-8"), state.get("created_at"))
    except OSError:
        log_events = []
    start, end, window_sources = unit_window(state, item, log_events)
    if since is None and until is None:
        for other in state.get("queue") or []:
            if other is item or other.get("id") == unit:
                continue
            o_start, o_end, _ = unit_window(state, other, log_events)
            if None not in (start, end, o_start, o_end) and o_start < end and start < o_end:
                warnings.append(f"janela da unidade sobrepõe a de {other.get('id')}: a fatia do orquestrador pode incluir trabalho dela")
    agents = list(item.get("agents") or [])
    agents.extend(derived_review_agents(state, item, run_dir))
    windows, blocked = shared_windows(agents)
    dsh_seen = {}
    for index, agent in enumerate(agents):
        if not isinstance(agent, dict):
            continue
        session = str(agent.get("session") or "")
        verification = agent.get("verification") if isinstance(agent.get("verification"), dict) else {}
        kind = runner_kind(agent.get("runner")) or session_kind(session, verification.get("transcript"))
        if kind == "dsh" and DSH_SESSION_RE.match(session):
            first = dsh_seen.setdefault(session, index)
            if first != index:
                blocked.add(index)
    spans = agent_windows(agents)
    assigned = assign_sessions(agents, item.get("worktree"), run_dir)
    entries = [
        collect_orchestrator(state, item, start, end, sources, since, until, transcript_override, warnings)
    ]
    for index, agent in enumerate(agents):
        if not isinstance(agent, dict):
            continue
        label = f"{agent.get('role') or 'agente'}[{index}]"
        shared = windows.get(index) or (None, None)
        window = shared if shared != (None, None) else spans[index]
        picked = assigned.get(index)
        entries.append(
            collect_agent(agent, sources, window, index in blocked, warnings, label,
                          item.get("worktree"), picked[1] if picked else None)
        )
    findings = item.get("findings") or []
    rounds = unit_rounds(state, item)
    pr = item.get("pr") if isinstance(item.get("pr"), dict) else None
    return {
        "schema": SCHEMA,
        "run_id": state.get("run_id") or run_dir.name,
        "unit": unit,
        "title": item.get("title"),
        "status": item.get("status"),
        "risk": item.get("risk"),
        "pr": {"number": pr.get("number"), "state": pr.get("state")} if pr else None,
        "window": {
            "start": iso(start),
            "end": iso(end),
            "sources": window_sources,
            "override": bool(since or until),
        },
        "wall_seconds": int(end - start) if start is not None and end is not None else None,
        "rounds": {"review": rounds.get("review"), "fix": rounds.get("fix")},
        "findings": {"total": len([f for f in findings if isinstance(f, dict)]), "by_severity": count_findings(findings)},
        "convergence": convergence_metrics(state, item),
        "agents": entries,
        "by_role": aggregate_roles(entries),
        "warnings": warnings,
        "collected_at": iso(datetime.now().timestamp()),
    }


def metrics_path(run_dir, unit):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", unit):
        raise MetricsError("ID de unidade inválido")
    return Path(run_dir) / "metrics" / f"{unit}.json"


def write_metrics(run_dir, result):
    path = metrics_path(run_dir, result["unit"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


# --------------------------------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------------------------------


def fmt_n(value):
    if value is None:
        return "n/d"
    if value < 10_000:
        return str(value)
    if value < 1_000_000:
        return f"{value / 1000:.1f}k".replace(".", ",")
    return f"{value / 1_000_000:.2f}M".replace(".", ",")


def fmt_duration(seconds):
    if seconds is None:
        return "n/d"
    hours, rest = divmod(int(seconds), 3600)
    minutes = rest // 60
    return f"{hours}h{minutes:02d}" if hours else f"{minutes}min"


def ordered_roles(names):
    names = set(names)
    return [r for r in ROLE_ORDER if r in names] + sorted(names - set(ROLE_ORDER))


def load_unit_metrics(run_dir, sources=None):
    """Metrics já gravados + cálculo na hora dos que faltam. Retorna (lista na ordem da fila, calculadas)."""
    run_dir = Path(run_dir)
    state = load_state(run_dir)
    sources = sources or Sources(run_dir)
    units, computed = [], []
    for item in state.get("queue") or []:
        unit = item.get("id")
        if not unit:
            continue
        path = metrics_path(run_dir, unit)
        data = None
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = None
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            data = None
        if data is None:
            data = collect_unit(run_dir, unit, sources=sources)
            computed.append(unit)
        units.append(data)
    return units, computed


def run_totals(units):
    totals = {}
    for data in units:
        for role, info in (data.get("by_role") or {}).items():
            acc = totals.setdefault(role, {"tokens": None, "turns": None, "agents": 0, "complete": True})
            acc["agents"] += info.get("agents", 0)
            acc["complete"] = acc["complete"] and info.get("complete", False)
            if info.get("tokens") is not None:
                acc["tokens"] = add_tokens(acc["tokens"], info["tokens"])
                acc["turns"] = (acc["turns"] or 0) + (info.get("turns") or 0)
    return totals


def shares(totals):
    """Participação de cada papel no total do run (só pelo medido): por input+output e por cache."""
    grand = sum(total_of(t["tokens"]) or 0 for t in totals.values() if t["tokens"])
    grand_cache = sum(cache_of(t["tokens"]) or 0 for t in totals.values() if t["tokens"])
    result = {}
    for role, info in totals.items():
        tokens = info["tokens"]
        result[role] = {
            "total_pct": None if tokens is None or not grand else round(100 * total_of(tokens) / grand, 1),
            "cache_pct": None if tokens is None or not grand_cache else round(100 * cache_of(tokens) / grand_cache, 1),
        }
    return result


def build_report(run_dir, sources=None):
    units, computed = load_unit_metrics(run_dir, sources)
    totals = run_totals(units)
    convergence = _empty_convergence()
    for data in units:
        merge_convergence(convergence, data.get("convergence"))
    return {
        "run_id": units[0]["run_id"] if units else Path(run_dir).name,
        "units": units,
        "computed_on_the_fly": computed,
        "totals": totals,
        "shares": shares(totals),
        "findings": merge_all_findings(units),
        "convergence": convergence,
    }


def merge_all_findings(units):
    merged = {}
    for data in units:
        merge_findings(merged, (data.get("findings") or {}).get("by_severity"))
    return merged


def cell_tokens(info):
    if not info or info.get("tokens") is None:
        return "n/d"
    mark = "" if info.get("complete", True) else "*"
    tokens = info["tokens"]
    return f"{fmt_n(tokens['output'])} / {fmt_n(total_of(tokens))}{mark}"


def findings_cell(by_severity, severity):
    cell = (by_severity or {}).get(severity)
    return f"{cell['aceito']}/{cell['rejeitado']}" if cell else "0/0"


def render_markdown(report):
    units = report["units"]
    roles = ordered_roles({r for u in units for r in u.get("by_role", {})} | set(report["totals"]))
    severities = sorted_severities(report["findings"])
    out = ["## Métricas de eficiência do run", ""]
    out.append(
        "Tokens por papel como `saída / total` (total = entrada + saída, sem cache; `n/d` = fonte indisponível; "
        "`*` = soma parcial). Achados como `aceitos/rejeitados`."
    )
    out.append("")
    header = ["Unidade", "Status", "Rodadas rev/fix", "Duração"] + [r.capitalize() for r in roles]
    header += [f"Achados {s}" for s in severities]
    out.append("| " + " | ".join(header) + " |")
    out.append("|" + "|".join(["---"] * len(header)) + "|")
    for data in units:
        rounds = data.get("rounds") or {}
        row = [
            data["unit"],
            str(data.get("status")),
            f"{rounds.get('review') if rounds.get('review') is not None else 'n/d'}/"
            f"{rounds.get('fix') if rounds.get('fix') is not None else 'n/d'}",
            fmt_duration(data.get("wall_seconds")),
        ]
        row += [cell_tokens((data.get("by_role") or {}).get(r)) for r in roles]
        row += [findings_cell((data.get("findings") or {}).get("by_severity"), s) for s in severities]
        out.append("| " + " | ".join(row) + " |")
    total_row = ["**Total**", "", "", ""] + [f"**{cell_tokens(report['totals'].get(r))}**" for r in roles]
    total_row += [f"**{findings_cell(report['findings'], s)}**" for s in severities]
    out.append("| " + " | ".join(total_row) + " |")
    out += ["", "### Cache e participação por papel", ""]
    out.append("| Papel | Entrada | Saída | Total (ent.+saída) | % do total | Cache lido | Cache escrito | % do cache |")
    out.append("|---|---|---|---|---|---|---|---|")
    for role in roles:
        info = report["totals"].get(role)
        tokens = info["tokens"] if info else None
        share = report["shares"].get(role, {})
        mark = "" if not info or info.get("complete") else "*"

        def pct(v):
            return "n/d" if v is None else f"{v:.1f}%".replace(".", ",")

        out.append(
            "| {} | {} | {} | {} | {} | {} | {} | {} |".format(
                role.capitalize(),
                fmt_n(tokens and tokens["input"]) + mark if tokens else "n/d",
                fmt_n(tokens and tokens["output"]) + mark if tokens else "n/d",
                fmt_n(total_of(tokens)) + mark if tokens else "n/d",
                pct(share.get("total_pct")),
                fmt_n(tokens and tokens["cache_read"]) if tokens else "n/d",
                fmt_n(tokens and tokens["cache_write"]) if tokens else "n/d",
                pct(share.get("cache_pct")),
            )
        )
    notes = []
    for data in units:
        for warning in data.get("warnings") or []:
            notes.append(f"- {data['unit']}: {warning}")
    if report["computed_on_the_fly"]:
        notes.append(
            "- calculado na hora (sem `metrics/<ID>.json` no schema atual): "
            + ", ".join(report["computed_on_the_fly"])
        )
    if notes:
        out += ["", "### Avisos", ""] + notes
    conv = report.get("convergence") or {}
    if any(
        conv.get(key)
        for key in (
            "rounds_released_by_convergence",
            "convergence_tickets",
            "breakers_by_signal",
            "shadow_breakers_by_signal",
            "r1_structural_barred",
            "r1_structural_reverted_local",
            "b4_avoided_by_scope",
        )
    ) or (conv.get("shadow_decisions") or {}).get("total"):
        out += ["", "### Convergência", ""]
        out.append(
            f"Rodadas liberadas por convergência: {conv.get('rounds_released_by_convergence', 0)} · "
            f"tickets: {conv.get('converged_tickets', 0)}/{conv.get('convergence_tickets', 0)} convergiram"
        )
        if conv.get("breakers_by_signal"):
            out.append(
                "- Disjuntores por sinal: "
                + ", ".join(f"{k}={v}" for k, v in sorted(conv["breakers_by_signal"].items()))
            )
        if conv.get("shadow_breakers_by_signal"):
            out.append(
                "- Disjuntores shadow por sinal: "
                + ", ".join(f"{k}={v}" for k, v in sorted(conv["shadow_breakers_by_signal"].items()))
            )
        verdicts = conv.get("structural_verdicts") or {}
        if any(verdicts.values()):
            out.append(
                "- Vereditos estruturais: "
                + ", ".join(f"{k}={verdicts.get(k, 0)}" for k in ("LOCAL", "ESTRUTURAL", "AUTOR"))
            )
        if conv.get("r1_structural_barred") or conv.get("r1_structural_reverted_local"):
            out.append(
                f"- R1 [estrutural]: barrados={conv.get('r1_structural_barred', 0)}, "
                f"revertidos para LOCAL={conv.get('r1_structural_reverted_local', 0)}, "
                f"taxa={conv.get('r1_structural_rejection_rate')}"
            )
        if conv.get("b4_avoided_by_scope"):
            out.append(f"- B4 evitados pela comparação por escopo: {conv['b4_avoided_by_scope']}")
        shadow = conv.get("shadow_decisions") or {}
        if shadow.get("total"):
            out.append(
                f"- Concordância shadow × autor (D7): {shadow.get('agree', 0)}/{shadow.get('total', 0)} "
                f"({shadow.get('agreement_rate')})"
            )
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------------------------------
# summary
# --------------------------------------------------------------------------------------------------


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def summarize_run(run_dir, compute_missing=False):
    state = read_json(Path(run_dir) / "state.json")
    if not isinstance(state, dict):
        return None
    orch = state.get("orchestrator") or {}
    queue = [q for q in state.get("queue") or [] if isinstance(q, dict)]
    findings, review_rounds, fix_rounds, units_metrics = {}, [], [], []
    convergence = _empty_convergence()
    for item in queue:
        merge_findings(findings, count_findings(item.get("findings")))
        merge_convergence(convergence, convergence_metrics(state, item))
        rounds = unit_rounds(state, item)
        recorded = bool(item.get("findings") or item.get("agents")) or any(
            isinstance(v, int) and v > 0 for v in rounds.values()
        )
        if recorded and isinstance(rounds.get("review"), int):
            review_rounds.append(rounds["review"])
            fix_rounds.append(rounds.get("fix") if isinstance(rounds.get("fix"), int) else 0)
        data = read_json(metrics_path(run_dir, item["id"])) if item.get("id") else None
        if not isinstance(data, dict) or data.get("schema") != SCHEMA:
            data = None
        if data is None and compute_missing and item.get("id"):
            try:
                data = collect_unit(run_dir, item["id"])
            except MetricsError:
                data = None
        if isinstance(data, dict):
            units_metrics.append(data)
    return {
        "run": Path(run_dir).name,
        "run_id": state.get("run_id") or Path(run_dir).name,
        "harness": orch.get("harness") or "opencode",
        "orchestrator_model": orch.get("model"),
        "orchestrator_effort": orch.get("effort"),
        "status": state.get("status"),
        "units": len(queue),
        "merged": sum(1 for q in queue if q.get("status") == "merged"),
        "findings": findings,
        "review_rounds": review_rounds,
        "fix_rounds": fix_rounds,
        "units_with_metrics": len(units_metrics),
        "tokens_by_role": run_totals(units_metrics),
        "convergence": convergence,
    }


def summarize_root(root, compute_missing=False):
    runs = []
    root = Path(root)
    for directory in sorted(root.iterdir() if root.is_dir() else []):
        if directory.is_dir() and (directory / "state.json").is_file():
            summary = summarize_run(directory, compute_missing)
            if summary:
                runs.append(summary)
    findings, review, fix, tokens = {}, [], [], {}
    for run in runs:
        merge_findings(findings, run["findings"])
        review += run["review_rounds"]
        fix += run["fix_rounds"]
        for role, info in run["tokens_by_role"].items():
            acc = tokens.setdefault(role, {"tokens": None, "turns": None, "agents": 0, "complete": True})
            acc["agents"] += info["agents"]
            acc["complete"] = acc["complete"] and info["complete"]
            if info["tokens"] is not None:
                acc["tokens"] = add_tokens(acc["tokens"], info["tokens"])
                acc["turns"] = (acc["turns"] or 0) + (info["turns"] or 0)
    acceptance = {}
    for severity in sorted_severities(findings):
        cell = findings[severity]
        decided = cell["aceito"] + cell["rejeitado"]
        acceptance[severity] = {**cell, "taxa_aceitacao": round(cell["aceito"] / decided, 3) if decided else None}

    def mean(values):
        return round(sum(values) / len(values), 2) if values else None

    return {
        "root": str(root),
        "runs": runs,
        "aborted": [r["run"] for r in runs if r["status"] == "aborted"],
        "acceptance": acceptance,
        "avg_review_rounds": mean(review),
        "avg_fix_rounds": mean(fix),
        "units_with_round_data": len(review),
        "tokens_by_role": tokens,
    }


def render_summary_markdown(summary):
    out = ["## Resumo entre runs", ""]
    out.append("| Run | Harness | Orquestrador | Unidades | Merged | Status | Rodadas rev (média) | Metrics |")
    out.append("|---|---|---|---|---|---|---|---|")
    for run in summary["runs"]:
        avg = round(sum(run["review_rounds"]) / len(run["review_rounds"]), 1) if run["review_rounds"] else None
        model = run["orchestrator_model"] or "n/d"
        if run["orchestrator_effort"]:
            model += f" ({run['orchestrator_effort']})"
        out.append(
            f"| {run['run']} | {run['harness']} | {model} | {run['units']} | {run['merged']} | {run['status']} | "
            f"{'n/d' if avg is None else str(avg).replace('.', ',')} | {run['units_with_metrics']}/{run['units']} |"
        )
    out += ["", "### Aceitação de achados por severidade", ""]
    out.append("| Severidade | Aceitos | Rejeitados | Outros | Taxa de aceitação |")
    out.append("|---|---|---|---|---|")
    for severity, cell in summary["acceptance"].items():
        rate = cell["taxa_aceitacao"]
        out.append(
            f"| {severity} | {cell['aceito']} | {cell['rejeitado']} | {cell['outro']} | "
            f"{'n/d' if rate is None else f'{100 * rate:.0f}%'} |"
        )
    avg_r, avg_f = summary["avg_review_rounds"], summary["avg_fix_rounds"]
    out += [
        "",
        f"Rodadas médias por unidade com registro ({summary['units_with_round_data']}): "
        f"review {'n/d' if avg_r is None else avg_r}, correção {'n/d' if avg_f is None else avg_f}.",
        f"Runs abortados ({len(summary['aborted'])}): {', '.join(summary['aborted']) or 'nenhum'}.",
        "",
        "### Tokens por papel (só unidades com `metrics/`)",
        "",
    ]
    if summary["tokens_by_role"]:
        out.append("| Papel | Entrada | Saída | Cache lido | Cache escrito |")
        out.append("|---|---|---|---|---|")
        for role in ordered_roles(summary["tokens_by_role"]):
            info = summary["tokens_by_role"][role]
            t = info["tokens"]
            mark = "" if info["complete"] else "*"
            if t is None:
                out.append(f"| {role.capitalize()} | n/d | n/d | n/d | n/d |")
            else:
                out.append(
                    f"| {role.capitalize()} | {fmt_n(t['input'])}{mark} | {fmt_n(t['output'])}{mark} | "
                    f"{fmt_n(t['cache_read'])} | {fmt_n(t['cache_write'])} |"
                )
    else:
        out.append("Nenhum run tem `metrics/` ainda (use `collect --write` ou `summary --compute-missing`).")
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------------------------------
# escaped
# --------------------------------------------------------------------------------------------------

def parser_id_patterns(state=None, config=None):
    """Padrões de ID do parser do adaptador/run (`id_patterns` do parser)."""
    parser_name = None
    options = {}
    if isinstance(config, dict):
        queue = config.get("queue") or {}
        parser_name = queue.get("parser") or parser_name
        options = queue.get("options") or options
    if isinstance(state, dict):
        source = state.get("queue_source")
        if isinstance(source, dict):
            parser_name = parser_name or source.get("parser")
            if not options and isinstance(source.get("options"), dict):
                options = source["options"]
        canonical = ((state.get("repo") or {}).get("canonical_dir")
                     if isinstance(state.get("repo"), dict) else None)
        if canonical and not config:
            try:
                import sk_config

                loaded = sk_config.try_load(canonical)
            except Exception:
                loaded = None
            if isinstance(loaded, dict):
                queue = loaded.get("queue") or {}
                parser_name = parser_name or queue.get("parser")
                options = options or queue.get("options") or {}
    try:
        import sk_queue

        if parser_name:
            module = sk_queue.load_parser(parser_name)
        else:
            from queue_parsers import stories_md as module
        function = getattr(module, "id_patterns", None)
        if callable(function):
            patterns = function(options)
            if isinstance(patterns, dict) and patterns:
                return patterns
    except Exception:
        pass
    try:
        from queue_parsers import stories_md

        return stories_md.id_patterns()
    except Exception:
        return {"bug": r"BUG-\d+"}


def _bug_pattern(state=None, config=None, id_patterns=None):
    if isinstance(id_patterns, str) and id_patterns.strip():
        return id_patterns.strip()
    if isinstance(id_patterns, (list, tuple)):
        values = [str(item).strip().strip("^$") for item in id_patterns if str(item).strip()]
        if values:
            return "(?:" + "|".join(values) + ")"
        id_patterns = None
    if isinstance(id_patterns, dict):
        patterns = id_patterns
    else:
        patterns = parser_id_patterns(state, config)
    pattern = patterns.get("bug") if isinstance(patterns, dict) else None
    if not pattern and isinstance(patterns, dict):
        # Parser sem unidade de bug: usa o padrão do parser de stories para o BUG_REPORTS.
        try:
            from queue_parsers import stories_md

            pattern = stories_md.id_patterns().get("bug")
        except Exception:
            pattern = None
    if not pattern:
        raise MetricsError("parser sem padrão de ID para bug")
    return str(pattern).strip("^$")


def split_bug_blocks(text, bug_pattern=None, id_patterns=None):
    if isinstance(bug_pattern, (dict, list, tuple)):
        id_patterns = id_patterns or bug_pattern
        bug_pattern = None
    pattern = bug_pattern or _bug_pattern(id_patterns=id_patterns)
    block_re = re.compile(rf"^##\s+({pattern})\s*$", re.M)
    matches = list(block_re.finditer(text))
    blocks = []
    for pos, match in enumerate(matches):
        end = matches[pos + 1].start() if pos + 1 < len(matches) else len(text)
        blocks.append((match.group(1), text[match.start():end]))
    return blocks


def find_escaped(state, text, id_patterns=None, config=None):
    refs = []  # (rótulo da citação, regex, unidade)
    for item in state.get("queue") or []:
        if item.get("status") != "merged":
            continue
        unit = item["id"]
        refs.append((unit, re.compile(rf"(?<![A-Za-z0-9-]){re.escape(unit)}(?!\d)"), unit))
        pr = item.get("pr") if isinstance(item.get("pr"), dict) else {}
        if pr.get("number"):
            refs.append((f"PR #{pr['number']}", re.compile(rf"(?<![\w&]){'#'}{pr['number']}(?!\d)"), unit))
    bug_pattern = _bug_pattern(state, config=config, id_patterns=id_patterns)
    found = []
    for bug, block in split_bug_blocks(text, bug_pattern=bug_pattern):
        for label, regex, unit in refs:
            if label == bug:
                continue  # o bug não escapou dele mesmo
            for number, line in enumerate(block.splitlines(), 1):
                if regex.search(line):
                    found.append({"bug": bug, "unit": unit, "cited": label, "line": number, "text": line.strip()[:200]})
                    break
    return found


# --------------------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------------------


def make_sources(args):
    export = None if getattr(args, "no_opencode_export", False) else export_opencode_session
    return Sources(args.run, opencode_export=export)


def cmd_collect(args):
    result = collect_unit(
        args.run, args.unit, args.since, args.until, make_sources(args), args.orchestrator_transcript
    )
    if args.write:
        result["written_to"] = str(write_metrics(args.run, result))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_report(args):
    report = build_report(args.run, make_sources(args))
    if args.format == "json":
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(report), end="")
    return 0


def cmd_summary(args):
    root = args.root
    if root is None:
        try:
            root = str(sk_state.default_root(repo=getattr(args, "repo", None)))
        except sk_config.ConfigError as exc:
            raise MetricsError(str(exc)) from exc
    summary = summarize_root(root, args.compute_missing)
    if args.format == "json":
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(render_summary_markdown(summary), end="")
    return 0


def cmd_escaped(args):
    state = load_state(args.run)
    try:
        text = Path(args.bug_reports).read_text(encoding="utf-8")
    except OSError as exc:
        raise MetricsError(f"BUG_REPORTS.md ilegível: {type(exc).__name__}")
    found = find_escaped(state, text)
    if args.format == "json":
        print(json.dumps({"heuristica": True, "candidatos": found}, ensure_ascii=False, indent=2))
        return 0
    print("Heurística de triagem para o autor: um bug que cita uma unidade ou PR entregue por este run pode ou não")
    print("ser um defeito escapado dela (a citação pode ser só contexto). Confirme lendo o bloco do bug.\n")
    if not found:
        print("Nenhum bug cita unidades `merged` ou PRs deste run.")
    for item in found:
        print(f"- {item['bug']} cita {item['cited']} (unidade {item['unit']}), linha {item['line']} do bloco: {item['text']}")
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    collect = sub.add_parser("collect", help="Métricas de uma unidade (JSON)")
    collect.add_argument("--run", required=True)
    collect.add_argument("--unit", required=True)
    collect.add_argument("--write", action="store_true", help="grava <RUN_DIR>/metrics/<ID>.json")
    collect.add_argument("--since", help="força o início da fatia do orquestrador (ISO-8601)")
    collect.add_argument("--until", help="força o fim da fatia do orquestrador (ISO-8601)")
    collect.add_argument("--orchestrator-transcript", help="transcrição Claude do orquestrador, se a busca falhar")
    collect.add_argument("--no-opencode-export", action="store_true", help="não chama `opencode session export`")
    collect.set_defaults(handler=cmd_collect)

    report = sub.add_parser("report", help="Tabela do run (Markdown ou JSON)")
    report.add_argument("--run", required=True)
    report.add_argument("--format", choices=["md", "json"], default="md")
    report.add_argument("--no-opencode-export", action="store_true")
    report.set_defaults(handler=cmd_report)

    summary = sub.add_parser("summary", help="Agregado entre runs")
    summary.add_argument("--root", default=None, help="raiz dos runs (default: adaptador/env)")
    summary.add_argument("--repo", help="checkout canônico para localizar .skipper.toml")
    summary.add_argument("--format", choices=["md", "json"], default="md")
    summary.add_argument("--compute-missing", action="store_true", help="calcula os metrics ausentes (lento)")
    summary.set_defaults(handler=cmd_summary)

    escaped = sub.add_parser("escaped", help="Bugs que citam unidades/PRs entregues pelo run (heurística)")
    escaped.add_argument("--run", required=True)
    escaped.add_argument("--bug-reports", required=True)
    escaped.add_argument("--format", choices=["md", "json"], default="md")
    escaped.set_defaults(handler=cmd_escaped)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.handler(args)
    except MetricsError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
