#!/usr/bin/env python3
"""Notificações por transição de estado (DESIGN §3.7 C10 / §8): ledger e deduplicação.

Eventos canônicos:
  - needs_user: o run entrou em `waiting_user`;
  - error: o run entrou em `error`;
  - unit_done: uma unidade passou a `merged`/`delivered` (em `post_merge_docs_branch`, só
    depois de `documentation_synced = true`);
  - user_story_done: alias de `unit_done` para unidade do tipo `story`;
  - run_done: o run entrou em `completed`.

`emit(state, old, new, context)` recebe a transição já persistida. `context` pode trazer
`run_dir` (obrigatório para o ledger), `unit`/`unit_id` (transição de unidade),
`kind`, `old_documentation_synced`, `transition_id`, `config` e `notifier` (para testes).
O aviso é somente leitura do estado: nunca muda `state.json` nem conta como resposta humana.

Ledger: `<run>/notify-ledger.jsonl`, uma linha JSON por chave (a última vence; o arquivo
é regravado de forma atômica sob `<run>/.notify.lock`):
  {"key": "<evento>|<unidade|->|<id da transição>", "event": "...", "unit": "US-001"|null,
   "transition": "...", "status": "pending"|"confirmed", "attempts": 1, "at": "<ISO>",
   "tag": "...", "message": "..."}  # e "error" quando a tentativa falhou

Chave confirmada nunca é reenviada. O `stage` grava a entrada `pending` (write-ahead, com
fsync) no momento de enfileirar cada evento elegível; o envio fora das travas atualiza a
mesma chave. Falha de envio fica `pending` e é reenviada na próxima transição (no máximo
`MAX_PENDING_PER_TRANSITION` por transição) ou por
`sk_notify_events.py flush --run <run-dir>`. Cada tentativa é gravada no ledger sob a trava
(com fsync), antes de seguir para a próxima. `SKIPPER_NOTIFY_DISABLED` e
`SKIPPER_NOTIFY_DRY_RUN` nunca confirmam envio: viram `pending` com erro explícito. O envio é
síncrono e curto (timeout ≤ 10 s); erro de rede não propaga para o comando de estado.

CLI:
  sk_notify_events.py flush --run <run-dir> [--dry-run]
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

EVENTS = ("needs_user", "error", "unit_done", "user_story_done", "run_done")
DONE_STATUSES = ("merged", "delivered")
DEFAULT_EVENTS = list(EVENTS)
LEDGER_FILENAME = "notify-ledger.jsonl"
MAX_PENDING_PER_TRANSITION = 5
TAGS = {
    "needs_user": "aguardando você",
    "error": "erro",
    "unit_done": "unidade concluída",
    "user_story_done": "US concluída",
    "run_done": "run concluído",
}


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _load_ledger(run_dir: Path) -> dict[str, dict]:
    path = run_dir / LEDGER_FILENAME
    entries: dict[str, dict] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return entries
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("key"), str) and entry["key"]:
            entries[entry["key"]] = entry
    return entries


def _fsync_dir(run_dir: Path) -> None:
    try:
        fd = os.open(run_dir, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_ledger(run_dir: Path, entries: dict[str, dict]) -> None:
    path = run_dir / LEDGER_FILENAME
    fd, tmp_name = tempfile.mkstemp(prefix=".notify-ledger.", dir=run_dir, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for entry in entries.values():
                handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        _fsync_dir(run_dir)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


@contextlib.contextmanager
def _ledger_lock(run_dir: Path):
    run_dir.mkdir(parents=True, exist_ok=True)
    lock_path = run_dir / ".notify.lock"
    with lock_path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _resolve_run_dir(state, context) -> Path | None:
    if isinstance(context, (str, os.PathLike)):
        return Path(context).expanduser()
    if isinstance(context, dict):
        for key in ("run_dir", "run"):
            value = context.get(key)
            if isinstance(value, (str, os.PathLike)) and str(value):
                return Path(value).expanduser()
    if isinstance(state, dict):
        for value in (
            state.get("run_dir"),
            ((state.get("repo") or {}).get("run_dir") if isinstance(state.get("repo"), dict) else None),
        ):
            if isinstance(value, (str, os.PathLike)) and str(value):
                return Path(value).expanduser()
    return None


def _log_config_error(run_dir, message: str) -> None:
    if run_dir is None:
        return
    run_dir = Path(run_dir).expanduser()
    clean = " ".join(str(message).split())
    marker = f"config: [notify] inválida: {clean}"
    try:
        with _ledger_lock(run_dir):
            log_path = run_dir / "notify.log"
            try:
                existing = log_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                existing = ""
            if marker in existing:
                return
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(f"[{stamp}] {marker}\n")
    except OSError:
        pass


def _resolve_config(state, context, run_dir=None) -> dict:
    if isinstance(context, dict) and isinstance(context.get("config"), dict):
        return context["config"]
    canonical = None
    if isinstance(state, dict) and isinstance(state.get("repo"), dict):
        canonical = state["repo"].get("canonical_dir")
    if canonical:
        try:
            import sk_config

            loaded = sk_config.try_load(canonical)
            if loaded is not None:
                return loaded
        except Exception as exc:
            _log_config_error(run_dir, str(exc))
    try:
        import sk_config

        return sk_config.default_sections()
    except Exception:
        return {}


def _allowed_events(config: dict) -> set[str]:
    notify = config.get("notify") if isinstance(config, dict) else None
    raw = notify.get("events") if isinstance(notify, dict) else None
    if isinstance(raw, list):
        return {str(event) for event in raw}
    return set(DEFAULT_EVENTS)


def _resolve_sender(context):
    if isinstance(context, dict):
        sender = context.get("notifier") or context.get("sender")
        if callable(sender):
            return sender
    return send_notification


def _env_enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def send_notification(run_dir, tag: str, message: str):
    """Envio padrão: `sk_state.notify` -> `notify.sh --run --no-local` (timeout curto).

    `SKIPPER_NOTIFY_DISABLED` e `SKIPPER_NOTIFY_DRY_RUN` nunca contam como entrega:
    devolvem falha explícita antes de chamar o `notify.sh` (o ledger fica `pending`).
    """
    if _env_enabled("SKIPPER_NOTIFY_DISABLED"):
        return False, "notificação desativada por SKIPPER_NOTIFY_DISABLED (não conta como entrega)"
    if _env_enabled("SKIPPER_NOTIFY_DRY_RUN"):
        return False, "SKIPPER_NOTIFY_DRY_RUN ativo (não confirma envio)"
    try:
        import inspect

        import sk_state

        target = sk_state.notify
        kwargs = {}
        try:
            parameters = inspect.signature(target).parameters
            if "no_local" in parameters or any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in parameters.values()
            ):
                kwargs["no_local"] = True
        except (TypeError, ValueError):
            pass
        result = target(Path(run_dir), tag, message, **kwargs)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:240]
    if isinstance(result, tuple) and result and result[0] is False:
        detail = result[1] if len(result) > 1 else "envio falhou"
        return False, str(detail)[:240]
    if result is False:
        return False, "notify.sh falhou"
    return True


def _deliver(sender, run_dir: Path, tag: str, message: str):
    try:
        result = sender(run_dir, tag, message)
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"[:240]
    if result is False:
        return False, "envio retornou falha"
    if isinstance(result, tuple) and result and result[0] is False:
        detail = result[1] if len(result) > 1 else "envio retornou falha"
        return False, str(detail)[:240]
    return True, None


def _unit_by_id(state, unit_id: str):
    if not isinstance(state, dict):
        return None
    for unit in state.get("queue") or []:
        if isinstance(unit, dict) and str(unit.get("id") or "") == str(unit_id):
            return unit
    return None


def _unit_kind(unit: dict | None, unit_id: str, context: dict) -> str:
    explicit = context.get("kind")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().lower()
    if isinstance(unit, dict):
        kind = str(unit.get("kind") or "").strip().lower()
        if kind:
            return kind
    ident = str(unit_id or "").upper()
    if re.search(r"(?:^|-)SPIKE-?\d+$", ident):
        return "spike"
    if re.search(r"(?:^|-)US-?\d+$", ident):
        return "story"
    if re.search(r"(?:^|-)TASK-?\d+$", ident):
        return "task"
    if re.search(r"(?:^|-)BUG-?\d+$", ident):
        return "bug"
    if re.search(r"(?:^|-)EP-?\d+$", ident):
        return "epic"
    return ""


def _stable_hash(value) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except Exception:
        text = repr(value)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _transition_id(event: str, state: dict, old, new, unit_id: str | None, unit, context: dict) -> str:
    explicit = context.get("transition_id") or context.get("transition") or context.get("id")
    if explicit not in (None, "") and not isinstance(explicit, (dict, list)):
        return str(explicit)
    old_s = str(old if old is not None else "")
    new_s = str(new if new is not None else "")
    if unit_id:
        facts = {"old": old_s, "new": new_s}
        if isinstance(unit, dict):
            facts["status"] = unit.get("status")
            facts["documentation_synced"] = bool(unit.get("documentation_synced"))
            pr = unit.get("pr")
            if isinstance(pr, dict):
                facts["pr"] = {key: pr.get(key) for key in ("number", "merged_at", "state")}
            elif pr is not None:
                facts["pr"] = pr
            for key in ("delivery_evidence", "documentation_sync"):
                value = unit.get(key)
                if isinstance(value, dict):
                    facts[key] = {
                        name: value.get(name)
                        for name in ("main_sha", "head", "pr", "merged_at", "merge_commit")
                        if value.get(name) is not None
                    }
        return f"{old_s}->{new_s}:{_stable_hash(facts)}"
    if event == "needs_user":
        waiting = state.get("waiting") if isinstance(state, dict) else None
        facts = {
            "waiting": waiting,
            "resumes": len(state.get("resume_history") or []) if isinstance(state, dict) else 0,
        }
        return f"{old_s}->{new_s}:{_stable_hash(facts)}"
    if event == "error":
        error = state.get("error") if isinstance(state, dict) else None
        facts = {
            "error": error,
            "resumes": len(state.get("resume_history") or []) if isinstance(state, dict) else 0,
        }
        return f"{old_s}->{new_s}:{_stable_hash(facts)}"
    return f"{old_s}->{new_s}"


def _unit_message(unit_id: str, unit) -> str:
    title = str((unit or {}).get("title") or "").strip() if isinstance(unit, dict) else ""
    pr = (unit or {}).get("pr") if isinstance(unit, dict) else None
    number = None
    if isinstance(pr, dict):
        number = pr.get("number")
    elif isinstance(pr, int) and not isinstance(pr, bool):
        number = pr
    text = unit_id
    if title:
        text += f" — {title}"
    if number:
        text += f" (PR #{number})"
    return text


def _event_message(event: str, state: dict, unit_id: str | None, unit) -> str:
    if event in ("unit_done", "user_story_done"):
        return _unit_message(str(unit_id), unit)
    if event == "needs_user":
        waiting = state.get("waiting") if isinstance(state, dict) else None
        parts = []
        if isinstance(waiting, dict):
            if waiting.get("reason"):
                parts.append(str(waiting["reason"]))
            for question in waiting.get("questions") or []:
                parts.append(f"pergunta: {question}")
            for item in waiting.get("checklist") or []:
                value = item.get("item") if isinstance(item, dict) else item
                if value:
                    parts.append(f"testar: {value}")
        run_id = (state.get("run_id") if isinstance(state, dict) else "") or "run"
        detail = "; ".join(parts)
        return f"{run_id}: aguardando o autor" + (f" ({detail})" if detail else "")
    if event == "error":
        error = state.get("error") if isinstance(state, dict) else None
        if isinstance(error, dict):
            step = error.get("step") or "erro"
            message = error.get("message") or ""
            unit_part = f" [{error.get('unit')}]" if error.get("unit") else ""
            return f"erro ({step}){unit_part}: {message}".strip()
        return "run entrou em error"
    if event == "run_done":
        queue = state.get("queue") if isinstance(state, dict) else []
        queue = [item for item in (queue or []) if isinstance(item, dict)]
        done = sum(
            1
            for item in queue
            if item.get("status") in DONE_STATUSES
            or item.get("documentation_synced") is True
        )
        run_id = (state.get("run_id") if isinstance(state, dict) else "") or "run"
        return f"run {run_id} concluído: {done}/{len(queue)} unidades entregues"
    return event


def _event_spec(event: str, state: dict, old, new, unit_id, unit, context: dict) -> dict:
    transition = _transition_id(event, state, old, new, unit_id, unit, context)
    key = f"{event}|{unit_id or '-'}|{transition}"
    message = _event_message(event, state, unit_id, unit)
    return {
        "event": event,
        "unit": unit_id,
        "transition": transition,
        "key": key,
        "tag": TAGS.get(event, event),
        "message": message,
    }


def _run_event(old, new) -> str | None:
    old_s = str(old or "")
    new_s = str(new or "")
    if old_s == new_s:
        return None
    if new_s == "waiting_user":
        return "needs_user"
    if new_s == "error":
        return "error"
    if new_s == "completed":
        return "run_done"
    return None


def _unit_event(
    config: dict,
    state: dict,
    old_status,
    new_status,
    unit_id: str,
    unit,
    context: dict,
) -> str | None:
    old_s = str(old_status or "")
    new_s = str(new_status or "")
    done_now = new_s in DONE_STATUSES or (
        isinstance(unit, dict) and unit.get("status") in DONE_STATUSES
    )
    if not done_now:
        return None
    post_merge = str((((config or {}).get("queue") or {}).get("on_done") or "")).strip() == (
        "post_merge_docs_branch"
    )
    if post_merge and not (isinstance(unit, dict) and unit.get("documentation_synced") is True):
        return None
    old_docs = context.get("old_documentation_synced")
    if old_s in DONE_STATUSES:
        if not (post_merge and old_docs is False):
            return None
    elif old_s == new_s and not (post_merge and old_docs is False):
        return None
    kind = _unit_kind(unit, unit_id, context)
    return "user_story_done" if kind == "story" else "unit_done"


def _specs_from_snapshots(
    old_state: dict, new_state: dict, context: dict, config: dict | None = None
) -> list[dict]:
    specs = []
    old_status = old_state.get("status")
    new_status = new_state.get("status")
    event = _run_event(old_status, new_status)
    if event:
        specs.append(_event_spec(event, new_state, old_status, new_status, None, None, context))
    old_units = {
        str(item.get("id")): item
        for item in old_state.get("queue") or []
        if isinstance(item, dict) and item.get("id")
    }
    new_units = {
        str(item.get("id")): item
        for item in new_state.get("queue") or []
        if isinstance(item, dict) and item.get("id")
    }
    for unit_id in sorted(set(old_units) | set(new_units)):
        old_unit = old_units.get(unit_id) or {}
        new_unit = new_units.get(unit_id) or {}
        old_s, new_s = old_unit.get("status"), new_unit.get("status")
        old_docs = bool(old_unit.get("documentation_synced"))
        new_docs = bool(new_unit.get("documentation_synced"))
        if old_s == new_s and old_docs == new_docs:
            continue
        unit_ctx = {
            **context,
            "unit": unit_id,
            "kind": _unit_kind(new_unit, unit_id, context),
            "old_documentation_synced": old_docs,
        }
        event = _unit_event(config, new_state, old_s, new_s, unit_id, new_unit, unit_ctx)
        if event:
            specs.append(
                _event_spec(event, new_state, old_s, new_s, unit_id, new_unit, unit_ctx)
            )
    return specs


def _event_specs(state: dict, old, new, context: dict, config: dict | None = None) -> list[dict]:
    if config is None:
        config = _resolve_config(state, context)
    if isinstance(old, dict) and isinstance(new, dict):
        return _specs_from_snapshots(old, new, context, config)
    unit_raw = context.get("unit") if isinstance(context, dict) else None
    unit_id = None
    unit = None
    if isinstance(unit_raw, dict):
        unit = unit_raw
        unit_id = unit_raw.get("id") or context.get("unit_id")
    elif unit_raw not in (None, ""):
        unit_id = str(unit_raw)
    elif context.get("unit_id") not in (None, ""):
        unit_id = str(context.get("unit_id"))
    if unit_id is not None:
        unit_id = str(unit_id)
        if unit is None:
            unit = _unit_by_id(state, unit_id)
        if unit is None and isinstance(context.get("unit"), dict):
            unit = context["unit"]
        event = _unit_event(config, state, old, new, unit_id, unit, context)
        if not event:
            return []
        return [_event_spec(event, state, old, new, unit_id, unit, context)]
    event = _run_event(old, new)
    if not event:
        return []
    return [_event_spec(event, state, old, new, None, None, context)]


def _prepare_context(context):
    if context is None:
        return {}
    if isinstance(context, (str, os.PathLike)):
        return {"run_dir": context}
    if isinstance(context, dict):
        return context
    return {}


def _planned_specs(state, old, new, context, run_dir, config):
    allowed = _allowed_events(config)
    return [
        spec
        for spec in _event_specs(state, old, new, context, config)
        if spec["event"] in allowed
    ]


def transition_has_event(state, old, new, context=None) -> bool:
    """True se a transição tem evento permitido e ainda não confirmado no ledger."""
    context = _prepare_context(context)
    run_dir = _resolve_run_dir(state, context)
    config = _resolve_config(state, context, run_dir=run_dir)
    specs = _planned_specs(state, old, new, context, run_dir, config)
    if not specs:
        return False
    if run_dir is None:
        return True
    entries = _load_ledger(run_dir)
    return any(entries.get(spec["key"], {}).get("status") != "confirmed" for spec in specs)


def _entry_from_spec(spec: dict, existing: dict | None = None) -> dict:
    if existing is None:
        return {
            "key": spec["key"],
            "event": spec["event"],
            "unit": spec["unit"],
            "transition": spec["transition"],
            "transition_id": spec["transition"],
            "status": "pending",
            "attempts": 0,
            "at": _now(),
            "tag": spec["tag"],
            "message": spec["message"],
        }
    entry = dict(existing)
    entry.update(
        key=spec["key"],
        event=spec["event"],
        unit=spec["unit"],
        transition=spec["transition"],
        transition_id=spec["transition"],
        tag=spec["tag"],
        message=spec["message"],
    )
    entry.setdefault("status", "pending")
    entry.setdefault("attempts", 0)
    entry.setdefault("at", _now())
    return entry


def stage(state, old, new, context=None) -> list[str]:
    """Write-ahead: grava `pending` (com fsync) para cada evento elegível da transição.

    Chamado no enfileiramento do `notify_batch` (logo após o save). Devolve as chaves
    elegíveis (pending existente ou nova); chaves já confirmadas são ignoradas.
    """
    context = _prepare_context(context)
    run_dir = _resolve_run_dir(state, context)
    if run_dir is None:
        return []
    config = _resolve_config(state, context, run_dir=run_dir)
    specs = _planned_specs(state, old, new, context, run_dir, config)
    if not specs:
        return []
    keys = []
    with _ledger_lock(run_dir):
        entries = _load_ledger(run_dir)
        for spec in specs:
            key = spec["key"]
            existing = entries.get(key)
            if existing and existing.get("status") == "confirmed":
                continue
            entries[key] = _entry_from_spec(spec, existing)
            _write_ledger(run_dir, entries)
            keys.append(key)
    return keys


def _apply_attempt(entries: dict, entry: dict, sender, run_dir: Path) -> dict:
    ok, error = _deliver(sender, run_dir, entry.get("tag", ""), entry.get("message", ""))
    entry["attempts"] = int(entry.get("attempts", 0) or 0) + 1
    entry["at"] = _now()
    if ok:
        entry["status"] = "confirmed"
        entry.pop("error", None)
    else:
        entry["status"] = "pending"
        entry["error"] = error
    entries[entry["key"]] = entry
    return entry


def emit(state, old, new, context=None):
    """Emite as notificações da transição (sem nunca mutar `state`)."""
    context = _prepare_context(context)
    run_dir = _resolve_run_dir(state, context)
    if run_dir is None:
        return []
    config = _resolve_config(state, context, run_dir=run_dir)
    specs = _planned_specs(state, old, new, context, run_dir, config)
    sender = _resolve_sender(context)
    results = []
    with _ledger_lock(run_dir):
        entries = _load_ledger(run_dir)
        spec_keys = {spec["key"] for spec in specs}
        pending_keys = [
            key
            for key, entry in entries.items()
            if entry.get("status") != "confirmed" and key not in spec_keys
        ]
        for key in pending_keys[:MAX_PENDING_PER_TRANSITION]:
            entry = dict(entries[key])
            results.append(dict(_apply_attempt(entries, entry, sender, run_dir)))
            _write_ledger(run_dir, entries)
        for spec in specs:
            key = spec["key"]
            existing = entries.get(key)
            if existing and existing.get("status") == "confirmed":
                continue
            # A chave pré-gravada como pending pelo write-ahead é enviada aqui (uma vez);
            # só confirmed é pulada.
            entry = _entry_from_spec(spec, existing)
            results.append(dict(_apply_attempt(entries, entry, sender, run_dir)))
            _write_ledger(run_dir, entries)
    return results


def flush(run_dir, state=None, config=None, notifier=None, dry_run: bool = False):
    """Reenvia as notificações `pending` do ledger do run.

    Com `dry_run=True`, apenas pré-visualiza os pendentes sem chamar o sender nem
    tocar no ledger.
    """
    run_dir = Path(run_dir).expanduser().resolve()
    if state is None:
        try:
            state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
    if notifier is not None:
        context = {"run_dir": run_dir, "notifier": notifier, "config": config}
    else:
        context = {"run_dir": run_dir, "config": config}
    sender = _resolve_sender(context)
    if dry_run:
        entries = _load_ledger(run_dir)
        pending = [
            key for key, entry in entries.items() if entry.get("status") != "confirmed"
        ]
        return {
            "run_dir": str(run_dir),
            "dry_run": True,
            "retried": 0,
            "would_retry": len(pending),
            "confirmed": [],
            "pending": pending,
        }
    retried, confirmed, pending = 0, [], []
    with _ledger_lock(run_dir):
        entries = _load_ledger(run_dir)
        for key in list(entries):
            entry = entries[key]
            if entry.get("status") == "confirmed":
                continue
            entry = dict(entry)
            updated = _apply_attempt(entries, entry, sender, run_dir)
            _write_ledger(run_dir, entries)
            retried += 1
            if updated.get("status") == "confirmed":
                confirmed.append(key)
            else:
                pending.append(key)
    return {
        "run_dir": str(run_dir),
        "dry_run": False,
        "retried": retried,
        "confirmed": confirmed,
        "pending": pending,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sk_notify_events.py", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_flush = sub.add_parser("flush", help="reenvia notificações pending do ledger do run")
    p_flush.add_argument("--run", required=True)
    p_flush.add_argument("--config", help="adaptador explícito (informativo; notify.sh resolve o run)")
    p_flush.add_argument(
        "--dry-run", action="store_true",
        help="pré-visualiza pendentes sem chamar o sender nem tocar no ledger",
    )
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "flush":
        config = None
        if getattr(args, "config", None):
            try:
                import sk_config

                config = sk_config.load_config(config=args.config)
            except Exception as exc:
                print(f"sk_notify_events: {exc}", file=sys.stderr)
                return 2
        result = flush(args.run, config=config, dry_run=getattr(args, "dry_run", False))
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
