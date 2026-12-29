#!/usr/bin/env python3
"""Estado persistido da skill skipper.

Único escritor normal: o orquestrador (via este helper). O watchdog (OpenCode)
e o `claim` (cron Claude/heartbeat Codex) só gravam no caminho de desistência
(`watchdog_timeout`) e no próprio registro de retomada, sob o mesmo lock.
O guard sk_quota mantém apenas a avaliação de cota, sob o lock compartilhado.

Uso principal:
  sk_state.py init --root R --scope "fase 12" --kind phase --queue-file q.json \
      --canonical <dir> [--worktrees-base <dir>] --orchestrator-session ses_... \
      --author-confirmation "<resposta literal do autor ao pré-voo>" \
      [--harness opencode|claude|codex|dsh|muse|antigravity] [--model M] --effort E \
      [--profile-file perfil.json] [--override role=...,model=...,effort=...[,runner=...]]... \
      [--override-file JSON] [--override-reason TEXTO]
  sk_state.py orchestrator --run D --harness H --session S --model M --effort E
  sk_state.py confirm-resume --run D
  sk_state.py ask-extra-round --run D --unit ID --round N [--step ETAPA] [--question TEXTO]
      # sem --worktrees-base: <canonical>-worktrees/<run-id> (registrada no RUN_LOG.md)
  sk_state.py find --root R
  sk_state.py get  --run D [dot.path]
  sk_state.py set  --run D dot.path VALUE
  sk_state.py push --run D dot.path VALUE
  sk_state.py beat --run D
  sk_state.py log  --run D --tag TAG "texto"
  sk_state.py status --run D
  sk_state.py arm    --run D --cron-id ID --session local_...   # Claude Code/Muse
  sk_state.py claim  --run D --cron-id ID                       # Claude Code/Muse
  sk_state.py arm    --run D --automation-id ID --session UUID  # Codex heartbeat
  sk_state.py claim  --run D --automation-id ID                 # Codex heartbeat
  sk_state.py review-begin --run D --unit ID [--author-approved TEXTO]
  sk_state.py review-bind --run D --unit ID --round N --reviewer-id ID
  sk_state.py review-complete --run D --unit ID --round N --report FILE --result approved|changes
  sk_state.py review-cancel --run D --unit ID --round N [--reason TEXTO]
  sk_state.py review-triage --run D --unit ID --round N --findings-file FILE
  sk_state.py converge --run D --unit ID [--key CHAVE]
  sk_state.py review-structural-verdict --run D --unit ID --result-file FILE
  sk_state.py review-structural-block --run D --unit ID --round N --block-file FILE
  sk_state.py resume --run D --answer-file FILE [--diagnosis-file JSON]
  sk_state.py fail   --run D --step S --message M [--unit ID] [--evidence E]
  sk_state.py disarm --run D --reason "pedido explícito de pausa"
"""

from __future__ import annotations

import argparse
import contextvars
import copy
import fcntl
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import sk_quota
import sk_delivery
import sk_queue_stories
import sk_queue
import sk_config
import sk_models
import sk_review
import sk_selfcheck

ACTIVE_STATUSES = {"running", "waiting_user", "error"}
PENDING_STATUSES = {"waiting_user", "error"}
HARNESSES = ("opencode", "claude", "codex", "dsh", "muse", "antigravity")
# Retomada por cron Claude/heartbeat Codex: checa a cada 30 min (cada disparo é um turno
# pago de modelo; o progresso normal vem das notificações de fim de tarefa); só retoma com
# heartbeat parado há 2 min e 5 min desde a última tentativa; 3 tentativas sem
# heartbeat novo viram error (watchdog_timeout).
CODEX_HEARTBEAT_SECONDS = 3600
RECOVERY_DEFAULTS = {
    "poll_seconds": 1800,
    "stall_seconds": 120,
    "cooldown_seconds": 300,
    "max_attempts": 3,
}
LIMIT_WAIT_REASONS = sk_quota.LIMIT_WAIT_REASONS
LIMIT_MAX_WAIT_HOURS = sk_quota.LIMIT_MAX_WAIT_HOURS
RUNTIME_FILES = (
    "sk_state.py",
    "notify.sh",
    "sk_notify_events.py",
    "sk_claude_profile.py",
    "sk_codex_profile.py",
    "sk_opencode_runner.py",
    "sk_muse_runner.py",
    "sk_codex_runner.py",
    "sk_claude_runner.py",
    "sk_antigravity_runner.py",
    "sk_dsh_runner.py",
    "sk_quota.py",
    "sk_sentinel.py",
    "sk_unit.py",
    "sk_unit_core.py",
    "sk_delivery.py",
    "sk_done.py",
    "sk_review.py",
    "sk_merge_lock.py",
    "sk_queue_stories.py",
    "sk_queue.py",
    "sk_metrics.py",
    "sk_wait.py",
    "sk_config.py",
    "sk_profiles.py",
    "sk_models.py",
    "sk_scope.py",
    "sk_handoff.py",
    "sk_preamble.py",
    "sk_selfcheck.py",
)


def default_root(repo=None, home=None) -> Path:
    """Raiz dos runs: SKIPPER_EXEC_ROOT > ACHEI_EXEC_ROOT > [paths].state_root do adaptador."""
    env = os.environ.get("SKIPPER_EXEC_ROOT") or os.environ.get("ACHEI_EXEC_ROOT")
    if env:
        return Path(env).expanduser()
    config = sk_config.load_config(repo, home=home)
    return Path(config["paths"]["state_root"]).expanduser()


def normalize_project_name(value) -> str:
    """Nome de projeto em NFC, com whitespace (inclusive quebras) colapsado em um espaço."""
    return " ".join(unicodedata.normalize("NFC", str(value or "")).split())


def project_info(state) -> dict:
    """Projeto gravado no estado pelo `init` (`project.id` / `project.name`)."""
    project = state.get("project") if isinstance(state, dict) else None
    if isinstance(project, dict):
        name = project.get("name") or project.get("id") or ""
        return {"id": str(project.get("id") or ""), "name": normalize_project_name(name)}
    if isinstance(project, str):
        return {"id": "", "name": normalize_project_name(project)}
    return {"id": "", "name": ""}


def project_name(state, default: str = "Skipper") -> str:
    return project_info(state)["name"] or default


def configured_project(repo=None) -> dict | None:
    """`[project]` do adaptador quando existir; None só quando o adaptador está ausente."""
    config = sk_config.try_load(repo)
    return dict(config["project"]) if config else None


def default_worktrees_base(canonical: str, run_id: str) -> Path:
    """Base de worktrees do run: irmã do checkout principal, por run-id.

    Convenção dos runs existentes (ex.: ~/Dev.local/<repo>-worktrees/<run-id>);
    também é o fallback de leitura para runs antigos com `worktrees_base: null`.
    """
    canonical_path = Path(canonical).expanduser()
    return canonical_path.parent / f"{canonical_path.name}-worktrees" / run_id


def now_local() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def now_epoch() -> int:
    return int(time.time())


_RUN_DIR_CTX = contextvars.ContextVar("skipper_run_dir", default=None)
_UNIT_CTX = contextvars.ContextVar("skipper_unit_transition", default=None)
_DEFERRED_EMITS = contextvars.ContextVar("skipper_deferred_emits", default=None)


def _deliver_emit(state, old, new, context):
    try:
        import sk_notify_events

        return sk_notify_events.emit(state, old, new, context)
    except Exception:
        return []


@contextmanager
def notify_batch():
    """Adia os acontecimentos para emitir depois de liberar as travas de estado/entrega."""
    existing = _DEFERRED_EMITS.get()
    if existing is not None:
        yield existing
        return
    batch = []
    token = _DEFERRED_EMITS.set(batch)
    try:
        yield batch
    finally:
        _DEFERRED_EMITS.reset(token)
        for item in batch:
            results = _deliver_emit(
                item["state"], item["old"], item["new"], item["context"]
            )
            item["results"] = results or []


def emit_transition(state, old, new):
    """Ponto único da transição de status: agenda/notifica via `sk_notify_events.emit`.

    Dentro de `notify_batch` o snapshot é enfileirado e o envio só ocorre depois de
    liberar as travas; fora dele o envio é imediato. Falha de rede/ledger não propaga.
    """
    context = {}
    run_dir = _RUN_DIR_CTX.get()
    if run_dir is not None:
        context["run_dir"] = run_dir
    unit_ctx = _UNIT_CTX.get()
    if isinstance(unit_ctx, dict):
        context.update(unit_ctx)
    batch = _DEFERRED_EMITS.get()
    if batch is not None:
        staged_keys = set()
        try:
            import sk_notify_events

            staged_keys = set(sk_notify_events.stage(state, old, new, context))
        except Exception:
            pass
        batch.append({
            "state": copy.deepcopy(state),
            "old": old,
            "new": new,
            "context": copy.deepcopy(context),
            "staged_keys": staged_keys,
            "results": [],
        })
        return None
    _deliver_emit(state, old, new, context)
    return None


def change_status(state, new):
    """Troca `state.status` e devolve o status anterior (sem emitir ainda).

    O chamador persiste com `save_state` e só então chama `emit_transition`, para nunca
    notificar uma transição que o disco recusou.
    """
    old = state.get("status")
    if old == new:
        return old
    state["status"] = new
    return old


def save_state_with_transition(run_dir: Path, state: dict, old_status):
    save_state(run_dir, state)
    new_status = state.get("status")
    if old_status != new_status:
        token = _RUN_DIR_CTX.set(Path(run_dir))
        try:
            emit_transition(state, old_status, new_status)
        finally:
            _RUN_DIR_CTX.reset(token)


def unit_snapshots(state: dict) -> dict:
    """Estado resumido de cada unidade para detectar transições após `save_state`."""
    snapshots = {}
    for unit in state.get("queue") or []:
        if not isinstance(unit, dict) or not unit.get("id"):
            continue
        snapshots[str(unit["id"])] = {
            "status": unit.get("status"),
            "documentation_synced": bool(unit.get("documentation_synced")),
            "kind": unit.get("kind"),
        }
    return snapshots


def emit_unit_transitions(run_dir: Path, state: dict, before: dict) -> int:
    """Chama `emit_transition` para cada unidade cujo status/sync mudou após salvar.

    Devolve quantas transições têm evento permitido e não confirmado no ledger.
    """
    notified = 0
    for unit in state.get("queue") or []:
        if not isinstance(unit, dict) or not unit.get("id"):
            continue
        unit_id = str(unit["id"])
        old_unit = before.get(unit_id) or {}
        old_status = old_unit.get("status")
        new_status = unit.get("status")
        docs_changed = bool(old_unit.get("documentation_synced")) != bool(
            unit.get("documentation_synced")
        )
        if old_status == new_status and not docs_changed:
            continue
        unit_ctx = {
            "unit": unit_id,
            "kind": unit.get("kind") or old_unit.get("kind"),
            "old_documentation_synced": bool(old_unit.get("documentation_synced")),
        }
        try:
            import sk_notify_events

            if sk_notify_events.transition_has_event(
                state, old_status, new_status,
                {**unit_ctx, "run_dir": Path(run_dir)},
            ):
                notified += 1
        except Exception:
            pass
        run_token = _RUN_DIR_CTX.set(Path(run_dir))
        unit_token = _UNIT_CTX.set(unit_ctx)
        try:
            emit_transition(state, old_status, new_status)
        finally:
            _UNIT_CTX.reset(unit_token)
            _RUN_DIR_CTX.reset(run_token)
    return notified


def die(msg: str, code: int = 2):
    print(f"sk_state: {msg}", file=sys.stderr)
    sys.exit(code)


def slugify(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text)
    ascii_text = norm.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_text).strip("-").lower()
    return slug[:48] or "run"


def resolve_run_dir(args) -> Path:
    if getattr(args, "run", None):
        return Path(args.run).expanduser().resolve()
    if getattr(args, "root", None):
        root = Path(args.root).expanduser()
    else:
        try:
            root = default_root(repo=getattr(args, "repo", None))
        except sk_config.ConfigError as exc:
            die(str(exc))
    if not getattr(args, "run_id", None):
        die("informe --run ou --run-id")
    return (root / args.run_id).resolve()


@contextmanager
def file_lock(run_dir: Path):
    run_dir.mkdir(parents=True, exist_ok=True)
    fh = open(run_dir / ".state.lock", "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


@contextmanager
def delivery_lock(run_dir: Path):
    """Serializa comandos de entrega e set/push; o lock de estado permanece curto."""
    run_dir.mkdir(parents=True, exist_ok=True)
    key = str(run_dir.resolve())
    with (run_dir / ".delivery.lock").open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        _DELIVERY_HANDLES.setdefault(key, []).append(handle)
        try:
            yield
        finally:
            _DELIVERY_HANDLES[key].pop()
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


_DELIVERY_HANDLES: dict = {}


@contextmanager
def delivery_released(run_dir: Path):
    """Solta temporariamente a trava de entrega deste processo (comando longo, ex.: test-gate).

    Outras unidades/revisões do run gravam enquanto o comando roda; quem chama relê o estado
    ao voltar e confere que o candidato não mudou. Sem trava ativa, é no-op.
    """
    stack = _DELIVERY_HANDLES.get(str(run_dir.resolve())) or []
    if not stack:
        yield
        return
    handle = stack[-1]
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    try:
        yield
    finally:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)


def load_state(run_dir: Path) -> dict:
    state_path = run_dir / "state.json"
    if not state_path.exists():
        die(f"state.json não encontrado em {run_dir}")
    with open(state_path, encoding="utf-8") as fh:
        return json.load(fh)


def hydrate_agent_transcript(agent: dict, run_dir: Path) -> None:
    """Copia `verification.transcript` do `result.json` contido no run ao registrar o agente.

    Só é chamado no caminho de registro (`push`/`set` de `queue[i].agents`), nunca em saves
    genéricos; `result_file` é resolvido pelo caminho real e precisa ficar dentro de `run_dir`.
    Best-effort: sem transcript legível, a entrada fica como está.
    """
    if not isinstance(agent, dict):
        return
    verification = agent.get("verification")
    if isinstance(verification, dict) and str(
        verification.get("transcript") or ""
    ).strip():
        return
    result_file = agent.get("result_file")
    if not isinstance(result_file, str) or not result_file.strip():
        return
    run_real = Path(run_dir).expanduser().resolve()
    raw_path = Path(result_file).expanduser()
    candidate = raw_path if raw_path.is_absolute() else run_real / raw_path
    try:
        real = candidate.resolve()
    except (OSError, ValueError):
        return
    if real == run_real:
        return
    try:
        real.relative_to(run_real)
    except ValueError:
        return
    try:
        result = json.loads(real.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(result, dict):
        return
    runner_verification = result.get("verification")
    transcript = (
        runner_verification.get("transcript")
        if isinstance(runner_verification, dict)
        else None
    )
    if not isinstance(transcript, str) or not transcript.strip():
        return
    if not isinstance(verification, dict):
        verification = {}
        agent["verification"] = verification
    verification["transcript"] = transcript.strip()


def hydrate_agents_path(state: dict, dotpath: str, run_dir: Path, *, last_only=False) -> None:
    """Hidrata os agentes recém-registrados em `queue.<i>.agents` (push/set)."""
    parts = str(dotpath or "").split(".")
    if len(parts) != 3 or parts[0] != "queue" or parts[2] != "agents":
        return
    try:
        index = int(parts[1])
    except ValueError:
        return
    queue = state.get("queue")
    if not isinstance(queue, list) or not 0 <= index < len(queue):
        return
    agents = queue[index].get("agents") if isinstance(queue[index], dict) else None
    if not isinstance(agents, list):
        return
    targets = agents[-1:] if last_only else agents
    for agent in targets:
        hydrate_agent_transcript(agent, run_dir)


def save_state(run_dir: Path, state: dict):
    validate_step_closure(state)
    sk_delivery.validate_projection(state)
    state["updated_at"] = now_local()
    fd, tmp_name = tempfile.mkstemp(prefix=".state.", dir=run_dir, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_name, run_dir / "state.json")
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


def get_path(obj, dotpath: str):
    cur = obj
    for part in dotpath.split("."):
        if isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur


def set_path(obj, dotpath: str, value):
    parts = dotpath.split(".")
    cur = obj
    for part in parts[:-1]:
        if isinstance(cur, dict):
            if not isinstance(cur.get(part), (dict, list)):
                cur[part] = {}
            cur = cur[part]
        elif isinstance(cur, list):
            cur = cur[int(part)]
        else:
            raise TypeError(f"não é possível navegar em {dotpath!r}")
    last = parts[-1]
    if isinstance(cur, dict):
        cur[last] = value
    elif isinstance(cur, list):
        cur[int(last)] = value
    else:
        raise TypeError(f"não é possível escrever em {dotpath!r}")


def parse_value(raw: str):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def log_line(run_dir: Path, tag: str, text: str):
    log_path = run_dir / "RUN_LOG.md"
    if not log_path.exists():
        log_path.write_text(
            f"# skipper — {run_dir.name}\n\n## Log\n", encoding="utf-8"
        )
    stamp = datetime.now().strftime("%H:%M:%S")
    tag_part = f"[{tag}] " if tag else ""
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(f"- [{stamp}] {tag_part}{text}\n")


def _queue_item_from_envelope(unit: dict) -> dict:
    checks = unit.get("checks") or {}
    total = int(checks.get("total", 0) or 0)
    open_count = int(checks.get("open", 0) or 0)
    unit_status = unit.get("status")
    if unit_status == "delivered":
        status, notes = "merged", "já entregue na main antes do run"
    elif unit_status in {"dropped", "retired"}:
        status, notes = "skipped", "unidade descartada/retirada na main"
    elif 0 < open_count < total:
        status, notes = "partial", "parte dos critérios já entregue na main"
    else:
        status, notes = "pending", ""
    facets = unit.get("facets") or {}
    risk_obj = unit.get("risk") or {}
    extra = unit.get("extra") or {}
    raw_platform = str(facets.get("platform", "") or "").strip()
    if raw_platform:
        try:
            platform = sk_queue_stories.normalize_platform(raw_platform, unit["id"])
        except sk_queue_stories.PlatformError as exc:
            die(str(exc))
    else:
        # Parser sem conceito de plataforma preserva vazio; o roteador já trata ausência
        # como iOS onde for necessário.
        platform = ""
    # `risk.level` do contrato (normal|complexo) vira o valor histórico do estado (normal|alto)
    # enquanto os perfis de dois níveis da S4 não substituem o roteamento atual.
    risk = "alto" if risk_obj.get("level") == "complexo" else "normal"
    return {
        "id": unit["id"],
        "title": unit.get("title", ""),
        "phase": extra.get("phase")
        or facets.get("epic")
        or facets.get("milestone")
        or "",
        "kind": unit.get("kind", ""),
        "path": unit.get("source_path", ""),
        "ready": bool(unit.get("runnable", False)),
        "runnable": bool(unit.get("runnable", False)),
        "platform": platform,
        "foundation": bool(facets.get("foundation", False)),
        "opus_marker": bool(facets.get("opus_marker", False)),
        "risk": risk,
        "risk_source": risk_obj.get("source", "pre_voo"),
        "risk_reasons": list(risk_obj.get("reasons") or []),
        "status": status,
        "open_criteria": open_count,
        "opus": bool(facets.get("opus", False)),
        "depends_on": list(unit.get("depends_on") or []),
        "decision_gates": list(unit.get("decision_gates") or []),
        "external_dependencies": copy.deepcopy(
            unit.get("external_dependencies") or []
        ),
        "definition_digest": unit.get("definition_digest", ""),
        "pr": None,
        "worktree": None,
        "branch": None,
        "base_main": None,
        "brief_path": None,
        "report_path": None,
        "review_path": None,
        "agents": [],
        "rounds": {"review": 0, "fix": 0},
        "user_test": None,
        "design_review": None,
        "notes": notes,
    }


def queue_from_resolved(data) -> list:
    if isinstance(data, dict) and data.get("schema") == 1 and "units" in data:
        sk_queue.validate_envelope(data)
        return [_queue_item_from_envelope(unit) for unit in data["units"]]
    us_list = data.get("us", data) if isinstance(data, dict) else data
    queue = []
    for item in us_list:
        total = int(item.get("total", 0) or 0)
        open_count = int(item.get("open", 0) or 0)
        if item.get("done"):
            status, notes = "merged", "já entregue na main antes do run"
        elif 0 < open_count < total:
            status, notes = "partial", "parte dos critérios já entregue na main"
        else:
            status, notes = "pending", ""
        try:
            platform = sk_queue_stories.normalize_platform(item.get("platform", ""), item["id"])
        except sk_queue_stories.PlatformError as exc:
            die(str(exc))
        opus = bool(item.get("opus", False))
        foundation = bool(item.get("foundation", False))
        opus_marker = bool(item.get("opus_marker", False))
        # Fundação ([fundação]) ou [Opus] de fase Android roda no perfil de risco alto (D-029);
        # o pré-voo eleva `risk` das demais unidades quando a §16 manda.
        high_risk = opus or foundation or opus_marker
        risk = "alto" if platform == "android" and high_risk else "normal"
        queue.append(
            {
                "id": item["id"],
                "title": item.get("title", ""),
                "phase": item.get("phase", ""),
                "platform": platform,
                "foundation": foundation,
                "opus_marker": opus_marker,
                "risk": risk,
                "status": status,
                "open_criteria": open_count,
                "opus": opus,
                "pr": None,
                "worktree": None,
                "branch": None,
                "base_main": None,
                "brief_path": None,
                "report_path": None,
                "review_path": None,
                "agents": [],
                "rounds": {"review": 0, "fix": 0},
                "user_test": None,
                "design_review": None,
                "notes": notes,
            }
        )
    return queue


def validate_step_closure(state):
    for unit in state.get("queue", []):
        plan = unit.get("execution_plan")
        if not plan or all(step["status"] == "completed" for step in plan["steps"]):
            continue
        if (state.get("status") == "completed"
                or unit.get("status") in {"merged", "skipped", "qa_queued", "awaiting_user_qa"}
                or unit.get("pr")):
            die("etapas pendentes: não encerrar run/bug nem publicar PR/QA")


def step_unit(state, unit_id):
    if not unit_id.startswith("BUG-"):
        die("etapas opcionais disponíveis somente para bugs (fila de bugs ou bugs da fase)")
    unit = next((u for u in state.get("queue", []) if u["id"] == unit_id), None)
    if unit is None:
        die("bug não pertence à fila")
    return unit


def cmd_steps_plan(args):
    try:
        definitions = json.loads(Path(args.file).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        die(f"plano ilegível ou JSON inválido: {exc}")
    if not isinstance(definitions, list) or not definitions:
        die("plano deve ser uma lista não vazia de etapas")
    ids = set()
    for step in definitions:
        if (not isinstance(step, dict)
                or not isinstance(step.get("id"), str)
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", step["id"])
                or any(not isinstance(step.get(k), str) or not step[k].strip()
                       for k in ("title", "briefing"))
                or set(step) != {"id", "title", "briefing"}
                or step["id"] in ids):
            die("etapa exige id único, title e briefing; sem campos de runtime")
        ids.add(step["id"])
    run_dir = resolve_run_dir(args)
    with file_lock(run_dir):
        state = load_state(run_dir)
        try:
            config_mode = _state_config(state)
            _ = sk_review.review_mode(config_mode)
        except sk_review.ReviewError as exc:
            die(f"{exc.check}: {exc.detail}")
        unit = step_unit(state, args.unit)
        previous = unit.get("execution_plan")
        if previous:
            old = [{k: x[k] for k in ("id", "title", "briefing")} for x in previous["steps"]]
            if old != definitions:
                die("plano já registrado; não substituir etapas nem apagar checkpoints")
            print(json.dumps(previous, ensure_ascii=False))
            return 0
        if unit.get("status") not in {"pending", "partial"}:
            die("registrar plano antes de iniciar o bug")
        unit["execution_plan"] = {"current_step": None, "steps": [
            dict(step, status="pending", entry_sha=None, exit_sha=None,
                 agents=[], findings=[], rounds={"review": 0, "fix": 0},
                 evidence=None, handoff=None) for step in definitions]}
        save_state(run_dir, state)
    return 0


def _step_review_key(unit_id: str, step_id: str) -> str:
    return f"{unit_id}#{step_id}"


def _record_review_limit(run_dir: Path, state: dict, key: str, exc) -> None:
    error = {
        "step": "review_limit",
        "message": exc.detail,
        "unit": key,
        "evidence": exc.extra.get("evidence"),
        "at": now_local(),
    }
    old_status = change_status(state, "error")
    state["error"] = error
    state["waiting"] = None
    save_state_with_transition(run_dir, state, old_status)
    log_line(run_dir, "error", f"review_limit: {exc.detail}")


def cmd_step(args):
    run_dir = resolve_run_dir(args)
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        before_units = unit_snapshots(state)
        unit = step_unit(state, args.unit)
        plan = unit.get("execution_plan")
        if not plan:
            die("bug sem plano: usar fluxo tradicional ou registrar steps-plan")
        step = next((x for x in plan["steps"] if x["status"] != "completed"), None)
        if args.action == "current":
            print(json.dumps(step, ensure_ascii=False))
            return 0
        if state.get("status") != "running":
            die("run não está running; preservar waiting_user/error/pausa")
        if state.get("current_us") not in {None, args.unit}:
            die("outro bug está em execução")
        if step is None or args.step != step["id"]:
            die("etapa fora de ordem ou já concluída; consulte step --action current")
        phase = step["status"]
        target = {"start": "implementing", "review": "review", "fix": "fixing",
                  "verify": "verifying", "complete": "completed"}[args.action]
        if phase == target:
            print(json.dumps(step, ensure_ascii=False))
            return 0
        allowed = {"start": {"pending"}, "review": {"implementing", "fixing"},
                   "fix": {"review", "verifying"}, "verify": {"review"}, "complete": {"verifying"}}
        if phase not in allowed[args.action]:
            die("transição inválida; concluir implementação, revisão e verificação em ordem")
        if args.action in {"start", "complete"}:
            if not args.commit or not re.fullmatch(r"[a-fA-F0-9]{40}", args.commit):
                die("start/complete exige --commit com SHA completo conferido na worktree")
        stage_key = _step_review_key(args.unit, step["id"])
        legacy_rounds = int((step.get("rounds") or {}).get("review", 0) or 0)
        config = None
        if args.action in {"review", "fix"}:
            config = _state_config(state)
        if args.action == "review":
            reviewer = str(getattr(args, "reviewer_id", "") or "").strip()
            report = str(getattr(args, "report", "") or "").strip()
            review_result = str(getattr(args, "review_result", "") or "").strip()
            if not reviewer:
                die("step review exige --reviewer-id para vincular um revisor novo à etapa")
            if not report:
                die("step review exige --report com o relatório da rodada")
            if review_result not in ("approved", "changes"):
                die("step review exige --review-result approved|changes")
            approval = (
                getattr(args, "author_approved", None)
                or step.get("pending_author_approval")
                or ""
            ).strip()
            existing_entry = (state.get("reviews") or {}).get(stage_key)
            existing_cycle = (
                existing_entry["cycles"][-1]
                if isinstance(existing_entry, dict) and existing_entry.get("cycles")
                else None
            )
            open_round = (
                sk_review._open_round(existing_cycle)
                if isinstance(existing_cycle, dict)
                else None
            )
            if open_round is not None:
                planned = {
                    "round": open_round["round"],
                    "extra_author_round": bool(open_round.get("extra_author")),
                    "author_approval_question_id": open_round.get(
                        "author_approval_question_id"
                    ),
                }
            else:
                try:
                    planned = sk_review.begin(
                        state,
                        args.unit,
                        config,
                        now_local(),
                        author_approval=approval or None,
                        key=stage_key,
                        legacy_rounds=legacy_rounds,
                        meta={"stage": step["id"]},
                        head_sha=_unit_head_sha(state, args.unit),
                    )
                except sk_review.ReviewError as exc:
                    if exc.check == "review_limit":
                        _record_review_limit(run_dir, state, stage_key, exc)
                        die(exc.detail)
                    if exc.extra.get("waiting_structural"):
                        state["waiting"] = exc.extra.get("waiting")
                        state["error"] = None
                        old_status = change_status(state, "waiting_user")
                        save_state_with_transition(run_dir, state, old_status)
                        die(f"{exc.check}: {exc.detail}")
                    if exc.extra.get("persist_state") or exc.extra.get("structural_review"):
                        save_state(run_dir, state)
                        die(f"{exc.check}: {exc.detail}")
                    die(f"{exc.check}: {exc.detail}")
            try:
                if open_round is None or open_round.get("status") == "reserved":
                    sk_review.bind(
                        state,
                        args.unit,
                        planned["round"],
                        reviewer,
                        now_local(),
                        key=stage_key,
                    )
                elif open_round.get("reviewer_id") != reviewer:
                    die(
                        f"reviewer_mismatch: rodada {planned['round']} de {stage_key} já "
                        f"vinculada a {open_round.get('reviewer_id')!r}, difere de {reviewer!r}"
                    )
                current_mode = sk_review.review_mode(config)
                if current_mode in ("shadow", "convergence"):
                    entry_now = (state.get("reviews") or {}).get(stage_key)
                    cycle_now = (
                        entry_now["cycles"][-1]
                        if isinstance(entry_now, dict) and entry_now.get("cycles")
                        else {}
                    )
                    rec_now = sk_review._find_round(cycle_now, planned["round"])
                    expected_verdict = (
                        "APROVAR" if review_result == "approved" else "MUDANÇAS NECESSÁRIAS"
                    )
                    if rec_now is not None and isinstance(rec_now.get("findings_structured"), list):
                        recorded_verdict = str(rec_now.get("verdict") or "").strip().upper()
                        if recorded_verdict and recorded_verdict != expected_verdict:
                            die(
                                f"review_report: veredito gravado ({recorded_verdict}) diverge de "
                                f"--review-result {review_result!r} ({expected_verdict})"
                            )
                    elif rec_now is not None:
                        try:
                            report_text = Path(report).expanduser().read_text(encoding="utf-8")
                        except OSError as exc:
                            die(f"review_report: relatório ilegível: {exc}")
                        verdict_match = sk_review.REVIEW_VERDICT_RE.search(report_text)
                        if not verdict_match:
                            die("review_report: relatório sem seção '## Veredito' válida (APROVAR | MUDANÇAS NECESSÁRIAS)")
                        parsed_verdict = verdict_match.group(1).upper()
                        if parsed_verdict != expected_verdict:
                            die(
                                f"review_report: '## Veredito' ({parsed_verdict}) diverge de "
                                f"--review-result {review_result!r} ({expected_verdict})"
                            )
                        prev_rec = sk_review._previous_round_record(cycle_now, planned["round"])
                        try:
                            findings = sk_review.validate_findings_block(
                                report_text,
                                planned["round"],
                                verdict=parsed_verdict,
                                previous_findings=sk_review._findings_from_record(prev_rec),
                                accepted_ids=sk_review._accepted_ids_from_triage(prev_rec),
                            )
                        except sk_review.ReviewError as exc:
                            if planned["round"] == 1 and exc.extra.get("structural_rejection"):
                                fresh_state = load_state(run_dir)
                                sk_review.record_structural_rejection(
                                    fresh_state,
                                    args.unit,
                                    planned["round"],
                                    now_local(),
                                    key=stage_key,
                                    detail=exc.detail,
                                    finding_id=exc.extra.get("finding_id"),
                                )
                                save_state(run_dir, fresh_state)
                            raise
                        rec_now["findings_structured"] = findings
                        rec_now["audit_mode"] = (
                            rec_now.get("forced_audit_mode")
                            or ("narrow" if planned["round"] == 2 else "full")
                        )
                        rec_now["short_circuit"] = bool(
                            planned["round"] == 1
                            and findings
                            and all("estrutural" in item.get("tags", []) for item in findings)
                            and any(item.get("severity") in ("blocker", "major") for item in findings)
                        )
                        rec_now["verdict"] = parsed_verdict
                        step_now = now_local()
                        step_head = rec_now.get("head_sha") or _unit_head_sha(state, args.unit)
                        step_signals = []
                        step_structural = [
                            item["id"]
                            for item in findings
                            if "estrutural" in item.get("tags", [])
                            and item.get("severity") in ("blocker", "major")
                        ]
                        if step_structural:
                            step_signals.append("B1")
                            sk_review.record_breaker_signal(
                                state,
                                args.unit,
                                config,
                                "B1",
                                planned["round"],
                                step_now,
                                key=stage_key,
                                head_sha=step_head,
                                finding_ids=step_structural,
                                detail="achado blocker/major [estrutural] do revisor",
                            )
                        step_recurrences = sk_review.recurrence_finding_ids(
                            cycle_now, planned["round"], findings
                        )
                        if step_recurrences:
                            step_signals.append("B3")
                            sk_review.record_breaker_signal(
                                state,
                                args.unit,
                                config,
                                "B3",
                                planned["round"],
                                step_now,
                                key=stage_key,
                                head_sha=step_head,
                                finding_ids=step_recurrences,
                                detail="recorrência de nao_fechado com parent nao_fechado",
                            )
                        rec_now["breaker_signals"] = sorted(step_signals)
                sk_review.complete(
                    state,
                    args.unit,
                    planned["round"],
                    report,
                    review_result,
                    now_local(),
                    key=stage_key,
                )
            except sk_review.ReviewError as exc:
                die(f"{exc.check}: {exc.detail}")
            if planned.get("extra_author_round") and approval:
                step["author_approval"] = approval
                step["author_approval_question_id"] = planned.get(
                    "author_approval_question_id"
                )
            step.pop("pending_author_approval", None)
        elif args.action == "fix":
            approval = (getattr(args, "author_approved", None) or "").strip()
            try:
                planned = sk_review.precheck(
                    state,
                    args.unit,
                    config,
                    now_local(),
                    key=stage_key,
                    legacy_rounds=legacy_rounds,
                    author_approval=approval or None,
                    meta={"stage": step["id"]},
                )
            except sk_review.ReviewError as exc:
                if exc.check == "review_limit":
                    _record_review_limit(run_dir, state, stage_key, exc)
                    die(exc.detail)
                if exc.extra.get("signal") == "B4":
                    entry_fix = (state.get("reviews") or {}).get(stage_key)
                    cycle_fix = (
                        entry_fix["cycles"][-1]
                        if isinstance(entry_fix, dict) and entry_fix.get("cycles")
                        else None
                    )
                    next_round_fix = (
                        sk_review._used(cycle_fix) + 1
                        if isinstance(cycle_fix, dict)
                        else 1
                    )
                    sk_review.record_breaker_signal(
                        state,
                        args.unit,
                        config,
                        "B4",
                        next_round_fix,
                        now_local(),
                        key=stage_key,
                        head_sha=_unit_head_sha(state, args.unit),
                        detail=exc.detail,
                    )
                    save_state(run_dir, state)
                    die(f"{exc.check}: {exc.detail}")
                if exc.extra.get("waiting_structural"):
                    state["waiting"] = exc.extra.get("waiting")
                    state["error"] = None
                    old_status = change_status(state, "waiting_user")
                    save_state_with_transition(run_dir, state, old_status)
                    die(f"{exc.check}: {exc.detail}")
                if exc.extra.get("persist_state") or exc.extra.get("structural_review"):
                    save_state(run_dir, state)
                    die(f"{exc.check}: {exc.detail}")
                die(f"{exc.check}: {exc.detail}")
            if planned.get("extra_author_round"):
                step["author_approval"] = approval
                step["author_approval_question_id"] = planned.get(
                    "author_approval_question_id"
                )
                step["pending_author_approval"] = approval
        if args.action == "complete":
            if not args.evidence or not args.evidence.strip() or not args.handoff or not args.handoff.strip():
                die("complete exige --evidence e --handoff duráveis")
            step.update(exit_sha=args.commit, evidence=args.evidence, handoff=args.handoff)
        if args.action == "start":
            step["entry_sha"] = args.commit
        if args.action in {"review", "fix"}:
            step["rounds"][args.action] += 1
        step["status"] = target
        plan["current_step"] = None if target == "completed" else step["id"]
        state["current_us"] = args.unit
        unit["status"] = {"implementing": "in_progress", "completed": "verifying"}.get(target, target)
        save_state(run_dir, state)
        emit_unit_transitions(run_dir, state, before_units)
        print(json.dumps(step, ensure_ascii=False))
    return 0


# Modelos da OpenAI (GPT-6 Luna, GPT-6.1 Sol…) rodam pelo Codex, nunca pelo OpenCode (autor, 2026-11-13).
OPENAI_MODEL = re.compile(r"(?:[A-Za-z0-9_.-]+/)?gpt-[A-Za-z0-9_.:-]+")
# Modelos Claude no harness OpenCode rodam pelo runner Claude (`claude -p`), nunca pelo provider do
# OpenCode (decisão do autor em 2026-11-23).
CLAUDE_MODEL = re.compile(r"(?:[A-Za-z0-9_.-]+/)?claude-[A-Za-z0-9_.:-]+")
# No runner Claude o modelo vai sem provider: é o ID canônico que o `claude -p` aceita.
CLAUDE_NATIVE = re.compile(r"claude-[A-Za-z0-9_.:-]+")
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
ARBITER_ROLES = ("arbiter", "arbiter_risk")
# Papéis que o Codex pode assumir num run do Claude Code: todos, menos o orquestrador.
CLAUDE_CODEX_ROLES = ("implementer", "implementer_risk", "implementer_fallback",
                      "reviewer", "reviewer_risk", "arbiter", "arbiter_risk")
# Papéis que o OpenCode pode assumir num run do Claude Code (somente leitura, exceto o implementador).
CLAUDE_OPENCODE_ROLES = ("reviewer", "reviewer_risk", "arbiter", "arbiter_risk")
# Runner Antigravity (`agy`): modelos Gemini e Claude (Opus/Sonnet) em forma base, sem
# sufixo de esforço. Gemini aceita xhigh; Claude Opus/Sonnet aceitam até high no CLI.
ANTIGRAVITY_MODEL = re.compile(r"(?:gemini|claude)-[a-z0-9][a-z0-9.-]*")
ANTIGRAVITY_SUFFIX = re.compile(r"-(?:none|low|medium|high|xhigh|max)$")
ANTIGRAVITY_EFFORTS = ("low", "medium", "high", "xhigh")
ANTIGRAVITY_CLAUDE_EFFORTS = ("low", "medium", "high")


def muse_model_ok(model: str) -> bool:
    return sk_models.same_line_or_newer(model, "muse-ember-1.1")


# Runner DSH headless: modelo provider/model (como o OpenCode) e esforços do DSH.
DSH_MODEL = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_./:-]+")
DSH_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def validate_profile(
    profile: dict, *, require_codex_roles: bool = True, strict_family: bool | None = None
):
    """Runner OpenCode: implementador, revisores e árbitro no Claude Code; papéis externos do Codex.
    Runner Codex: qualquer papel do Claude Code menos o orquestrador, ou o árbitro no OpenCode.
    Runner Claude: árbitro do OpenCode. DSH/Muse aceitam os runners externos dos papéis do perfil.
    Runner Muse: papéis externos do Codex e do Claude Code, com muse-ember 1.1 ou mais novo e esforço high/max.
    Perfis novos (com `table_version`) revalidam os metadados de família; perfis antigos sem
    `table_version` não são revalidados, para compatibilidade dos runs gravados, salvo quando
    `strict_family=True` (resolução do perfil gravado nos runners, que revalida os metadados).
    `require_codex_roles=False` valida formato/regras dos papéis sem exigir a matriz completa do
    perfil Codex (usado na leitura de perfis gravados legados/minimais)."""
    roles = profile.get("roles")
    if not isinstance(roles, dict):
        raise ValueError("perfil sem roles")
    harness = profile.get("harness")
    if harness != "codex":
        for role, spec in roles.items():
            if not isinstance(spec, dict) or not all(
                isinstance(spec.get(k), str) and spec[k].strip() for k in ("model", "effort")
            ):
                raise ValueError(f"perfil sem modelo/esforço em {role}")
    else:
        for role, spec in roles.items():
            if not isinstance(spec, dict) or not all(
                isinstance(spec.get(k), str) and spec[k].strip() for k in ("model", "effort")
            ):
                raise ValueError(f"perfil Codex sem modelo/esforço em {role}")
    for role, spec in roles.items():
        if not isinstance(spec, dict):
            continue
        if "override" in spec:
            if role in ("orchestrator", "orchestrator_risk"):
                raise ValueError(
                    f"{role}: override recusado (D2/D6): o orquestrador é sempre a sessão "
                    "que invocou a skill, detectado em state.orchestrator; a tabela só recomenda"
                )
            if spec.get("override") is not True:
                raise ValueError(f"{role}: override deve ser true")
            reason = spec.get("override_reason")
            if not isinstance(reason, str) or not reason.strip():
                raise ValueError(f"{role}: override exige override_reason não vazio")
        elif "override_reason" in spec:
            raise ValueError(f"{role}: override_reason exige override: true")
    # Orquestrador único do run (harness-e-modelos.md § Orquestrador único do run): a fila pedia mais
    # de um orquestrador e o autor confirmou o mais forte para o run inteiro, sem troca por unidade.
    if "orchestrator_scope" in profile:
        if profile["orchestrator_scope"] != "run":
            raise ValueError("orchestrator_scope só aceita 'run'")
        if not isinstance(roles.get("orchestrator"), dict):
            raise ValueError("orchestrator_scope: run exige o papel orchestrator")
        if "orchestrator_risk" in roles and roles["orchestrator_risk"] != roles["orchestrator"]:
            raise ValueError("orchestrator_scope: run exige orchestrator_risk igual a orchestrator")
    if harness == "codex" and require_codex_roles:
        for role in ("orchestrator", "implementer", "reviewer"):
            if not isinstance(roles.get(role), dict):
                raise ValueError(f"perfil Codex sem o papel {role}")
        if "orchestrator_risk" in roles:
            required = {"implementer_risk", "reviewer_risk"}
            if "arbiter" in roles:
                required.add("arbiter_risk")
            missing = required - roles.keys()
            if missing:
                raise ValueError(f"perfil Codex por risco sem: {', '.join(sorted(missing))}")
            if "arbiter_risk" in roles and "arbiter" not in roles:
                raise ValueError("arbiter_risk exige arbiter no perfil Codex")
    # Perfis novos (resolvidos da tabela) carregam `table_version` e revalidam a regra
    # dos metadados de família. Perfis antigos sem
    # `table_version` seguem sem revalidação para não quebrar runs já gravados.
    has_muse_runner = any(
        isinstance(spec, dict) and spec.get("runner") == "muse"
        for spec in roles.values()
    )
    has_override = any(
        isinstance(spec, dict) and spec.get("override") is True
        for spec in roles.values()
    )
    if strict_family is True or (
        strict_family is None
        and ("table_version" in profile or has_muse_runner or has_override)
    ):
        try:
            import sk_profiles
            sk_profiles.validate_profile_families(profile)
        except sk_profiles.ProfileError as exc:
            raise ValueError(str(exc)) from exc
    for role, spec in roles.items():
        model = str((spec or {}).get("model"))
        if (spec or {}).get("override") is True and (
            (spec or {}).get("runner") or harness == "opencode"
        ):
            runner = (spec or {}).get("runner") or "opencode"
            try:
                import sk_profiles
                sk_profiles.validate_runner_model(
                    runner, model, spec.get("effort"), role=role
                )
            except sk_profiles.ProfileError as exc:
                raise ValueError(str(exc)) from exc
        if (harness == "opencode" and "runner" not in (spec or {})
                and OPENAI_MODEL.fullmatch(model)):
            raise ValueError(
                f"{role}: modelo da OpenAI roda pelo Codex, não pelo OpenCode"
            )
        if harness == "opencode" and CLAUDE_MODEL.fullmatch(model) and (
                (spec or {}).get("runner") != "claude"):
            raise ValueError(
                f"{role}: modelo Claude no OpenCode roda pelo runner Claude (runner: claude), "
                "não pelo provider"
            )
        if role in ARBITER_ROLES and "runner" in (spec or {}) and not (
            (spec["runner"] in ("codex", "claude") and harness == "opencode")
            or (spec["runner"] in ("codex", "opencode") and harness == "claude")
            or (spec["runner"] in ("codex", "opencode")
                and harness in ("dsh", "muse", "antigravity"))
            or spec["runner"] in ("antigravity", "dsh")
        ):
            raise ValueError(
                "arbiter/arbiter_risk: nativo (Claude Code, Codex), runner: codex "
                "(Claude Code, OpenCode, DSH, Muse, Antigravity), runner: opencode (Claude Code, "
                "DSH, Muse, Antigravity), runner: claude (OpenCode), runner: antigravity ou runner: dsh"
            )
        if "runner" not in (spec or {}):
            continue
        if spec["runner"] == "claude":
            if role not in (ARBITER_ROLES) or harness != "opencode" or not CLAUDE_NATIVE.fullmatch(model):
                raise ValueError(
                    "runner: claude só no arbiter/arbiter_risk do OpenCode, com modelo Claude sem "
                    "provider (ex.: claude-sonnet-5-5)"
                )
            if spec.get("effort") not in CLAUDE_EFFORTS:
                raise ValueError(
                    f"runner: claude exige esforço em {', '.join(CLAUDE_EFFORTS)}"
                )
            continue
        if spec["runner"] == "antigravity":
            # Runner Antigravity (`agy`): qualquer papel externo (implementador, revisor,
            # árbitro, fallback) em qualquer harness; nunca o orquestrador. O modelo é o base
            # sem sufixo de esforço (o esforço vai em --effort; `agy` recusa os dois).
            model_text = str(model or "")
            antigravity_efforts = (
                ANTIGRAVITY_CLAUDE_EFFORTS
                if model_text.startswith("claude-")
                else ANTIGRAVITY_EFFORTS
            )
            if (
                role in ("orchestrator", "orchestrator_risk")
                or not ANTIGRAVITY_MODEL.fullmatch(model_text)
                or ANTIGRAVITY_SUFFIX.search(model_text)
                or spec.get("effort") not in antigravity_efforts
            ):
                raise ValueError(
                    "runner: antigravity só em papéis externos (nunca o orquestrador), com "
                    "modelo Gemini/Claude base sem sufixo de esforço (ex.: gemini-4-hydrogen "
                    "ou claude-opus-5-5) e effort em "
                    f"{', '.join(antigravity_efforts)}"
                )
            continue
        if spec["runner"] == "dsh":
            # Runner DSH headless: qualquer papel externo (implementador, revisor, árbitro,
            # fallback) em qualquer harness; nunca o orquestrador. O modelo segue o formato
            # provider/model do OpenCode (ex.: opencode-go/deepseek-v4.1-flash) e o esforço
            # válido é o do DSH (low..max; o default da base usa max/medium/high).
            if (
                role in ("orchestrator", "orchestrator_risk")
                or not DSH_MODEL.fullmatch(model)
                or spec.get("effort") not in DSH_EFFORTS
            ):
                raise ValueError(
                    "runner: dsh só em papéis externos (nunca o orquestrador), com modelo "
                    "provider/model (ex.: opencode-go/deepseek-v4.1-flash) e effort em "
                    f"{', '.join(DSH_EFFORTS)}"
                )
            continue
        if spec["runner"] == "muse":
            # Runner Muse opcional: só papéis externos do Codex e do Claude Code; modelo/esforço
            # são os do comando headless validado no probe do Muse (high/max), sem provider.
            # Nenhum default muda: só vale com spec explícita.
            if harness == "codex":
                muse_allowed = role in ("implementer", "reviewer_risk") or (
                    "orchestrator_risk" in roles
                    and role in ("implementer_risk", "reviewer")
                )
            elif harness == "claude":
                muse_allowed = role in (
                    "implementer", "implementer_risk", "reviewer", "reviewer_risk"
                )
            else:
                muse_allowed = False
            if (
                not muse_allowed
                or not muse_model_ok(str(spec.get("model") or ""))
                or spec.get("effort") not in ("high", "max")
            ):
                raise ValueError(
                    "runner: muse só em papéis externos do Codex (implementer, "
                    "implementer_risk/reviewer no perfil por risco, reviewer_risk) ou do "
                    "Claude Code (implementer, implementer_risk, reviewer, reviewer_risk), "
                    "com model muse-ember-1.1 (ou versão mais nova) e effort high ou max"
                )
            continue
        if spec["runner"] == "codex":
            codex_ok = (harness == "claude" and role in CLAUDE_CODEX_ROLES) or (
                role in ARBITER_ROLES and harness == "opencode"
            ) or (
                harness in ("dsh", "muse", "antigravity")
                and role not in ("orchestrator", "orchestrator_risk")
            )
            if (not codex_ok or not re.fullmatch(r"[A-Za-z0-9_.-]+", str(spec.get("model")))
                    or CLAUDE_MODEL.fullmatch(model)):
                raise ValueError(
                    "runner: codex em qualquer papel do Claude Code menos o orquestrador, ou no "
                    "arbiter/arbiter_risk do OpenCode, com modelo do Codex sem provider"
                )
            continue
        if OPENAI_MODEL.fullmatch(str(spec.get("model"))):
            raise ValueError(
                f"{role}: modelo da OpenAI roda pelo Codex, não pelo OpenCode (use runner: codex)"
            )
        allowed = role == "implementer" and profile.get("harness") in ("claude", "codex")
        # Claude Code: revisores e árbitro também pelo OpenCode, por escolha do autor (2026-12-06).
        allowed |= profile.get("harness") == "claude" and role in CLAUDE_OPENCODE_ROLES
        allowed |= profile.get("harness") == "codex" and (
            role == "reviewer_risk" or (
                "orchestrator_risk" in roles and role in ("implementer_risk", "reviewer")
            )
        )
        allowed |= profile.get("harness") in ("dsh", "muse", "antigravity") and role not in (
            "orchestrator", "orchestrator_risk"
        )
        if not allowed or spec["runner"] != "opencode" or not re.fullmatch(
            r"[A-Za-z0-9_.-]+/[A-Za-z0-9_./:-]+", str(spec.get("model"))
        ):
            raise ValueError(
                "runner: opencode exige provider/model e papel externo suportado pelo harness"
            )


# Seções fixas do CONTEXTO.md (references/state-e-retomada.md § CONTEXTO.md).
CONTEXT_TEMPLATE = """# Contexto acumulado — {run_id}

## Toolchain e orquestração

## Padrões reaproveitáveis

## Achados rejeitados (o próximo revisor não reporta)

## Fora do escopo e flakes (vão ao relatório final)

## Por unidade
"""


def orchestrator_summary(orch) -> str:
    if not isinstance(orch, dict) or not orch:
        return "ausente"
    def val(key):
        text = str(orch.get(key) or "").strip()
        return text or "?"
    return (
        f"harness={val('harness')} sessão={val('session_id')} "
        f"modelo={val('model')} esforço={val('effort')}"
    )


def cmd_orchestrator(args) -> int:
    """Regrava o orquestrador efetivo da sessão (D6) e registra a troca no log."""
    run_dir = resolve_run_dir(args)
    harness = str(args.harness or "").strip()
    session = str(args.session or "").strip()
    model = str(args.model or "").strip()
    effort = str(args.effort or "").strip()
    for flag, value in (
        ("--harness", harness),
        ("--session", session),
        ("--model", model),
        ("--effort", effort),
    ):
        if not value:
            die(f"orchestrator exige {flag} não vazio")
    if harness not in HARNESSES:
        die(f"orchestrator: harness desconhecido {harness!r}")
    if harness == "antigravity":
        import sk_profiles

        try:
            model, effort, _ = sk_profiles.normalize_antigravity_orchestrator_model(
                model, effort
            )
        except sk_profiles.ProfileError as exc:
            die(str(exc))
    with file_lock(run_dir):
        state = load_state(run_dir)
        old = state.get("orchestrator")
        old = old if isinstance(old, dict) else {}
        current = dict(old)
        current.update(
            harness=harness,
            session_id=session,
            model=model,
            effort=effort,
        )
        if not str(current.get("cwd") or "").strip():
            current["cwd"] = os.getcwd()
        state["orchestrator"] = current
        save_state(run_dir, state)
    before = orchestrator_summary(old)
    after = orchestrator_summary(current)
    log_line(
        run_dir,
        "orchestrator",
        f"orquestrador efetivo: de {before} → para {after}",
    )
    print(
        json.dumps(
            {
                "action": "orchestrator",
                "from": old,
                "orchestrator": current,
                "changed": old != current,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_init(args) -> int:
    if args.root:
        root = Path(args.root).expanduser()
    else:
        try:
            root = default_root(repo=args.canonical)
        except sk_config.ConfigError as exc:
            die(str(exc))
    if not str(getattr(args, "effort", "") or "").strip():
        die("init exige --effort não vazio")
    if not str(getattr(args, "model", "") or "").strip():
        die("init exige --model não vazio")
    if not str(getattr(args, "orchestrator_session", "") or "").strip():
        die("init exige --orchestrator-session não vazio")
    author_confirmation = str(getattr(args, "author_confirmation", "") or "").strip()
    if not author_confirmation:
        die(
            "init exige --author-confirmation com a resposta literal do autor à "
            "confirmação do pré-voo (fila, perfil, decisões, restrições); nenhuma "
            "política de aprovação, modo automático ou autorização permanente a dispensa"
        )
    effort = str(args.effort).strip()
    model = str(args.model).strip()
    session = str(args.orchestrator_session).strip()
    if args.harness == "antigravity":
        import sk_profiles

        try:
            model, effort, _ = sk_profiles.normalize_antigravity_orchestrator_model(
                model, effort
            )
        except sk_profiles.ProfileError as exc:
            die(str(exc))
    canonical_name = Path(args.canonical).expanduser().resolve().name
    try:
        loaded_config = sk_config.try_load(args.canonical)
    except sk_config.ConfigError as exc:
        die(str(exc))
    project = dict(loaded_config["project"]) if loaded_config is not None else None
    if project is None:
        project = {
            "id": slugify(canonical_name),
            "name": canonical_name,
            "main_branch": "main",
        }
    project = dict(project)
    project["name"] = normalize_project_name(
        project.get("name") or project.get("id") or canonical_name
    ) or normalize_project_name(canonical_name)
    if not project.get("id"):
        project["id"] = slugify(project["name"])

    profile = None
    override_specs = list(getattr(args, "override", None) or [])
    override_file = getattr(args, "override_file", None)
    override_reason = getattr(args, "override_reason", None)
    has_overrides = bool(override_specs or override_file)
    if override_reason is not None and not has_overrides:
        die("--override-reason exige --override ou --override-file")
    config_agents = (
        loaded_config.get("agents") if isinstance(loaded_config, dict) else None
    )
    harness_config_overrides = (
        config_agents.get(args.harness)
        if isinstance(config_agents, dict) and isinstance(config_agents.get(args.harness), dict)
        else None
    )
    import sk_profiles

    if args.profile_file:
        try:
            profile = json.loads(Path(args.profile_file).read_text(encoding="utf-8"))
        except OSError as exc:
            die(f"perfil inválido: não foi possível ler {args.profile_file}: {exc}")
        except (ValueError, UnicodeDecodeError) as exc:
            die(f"perfil inválido: {exc}")
        if not isinstance(profile, dict) or profile.get("harness") != args.harness or not isinstance(
            profile.get("roles"), dict
        ):
            die("perfil inválido: harness diferente de --harness ou sem roles")
        if has_overrides:
            try:
                profile = sk_profiles.apply_overrides_to_profile(
                    profile,
                    override_specs,
                    override_file=override_file,
                    reason=override_reason,
                )
            except sk_profiles.ProfileError as exc:
                die(f"perfil inválido: {exc}")
        try:
            validate_profile(profile)
        except ValueError as exc:
            die(f"perfil inválido: {exc}")
    elif has_overrides or harness_config_overrides:
        # Override (pontual do run ou do adaptador) nunca deixa o run sem perfil: o perfil
        # efetivo (com override: true e override_reason) é resolvido e gravado em state.profile.
        try:
            profile = sk_profiles.resolve(
                args.harness,
                loaded_config or {},
                overrides=override_specs if has_overrides else None,
                reason=override_reason,
                override_file=override_file,
                upgrade=True,
            )
        except sk_profiles.ProfileError as exc:
            die(f"perfil inválido: {exc}")
        try:
            validate_profile(profile)
        except ValueError as exc:
            die(f"perfil inválido: {exc}")
    if args.harness == "codex" and profile is None:
        die("Codex exige perfil confirmado (--profile-file)")

    scope = args.scope.strip()
    base_id = args.run_id or f"{time.strftime('%Y%m%d-%H%M%S')}-{slugify(scope)}"
    run_id = base_id
    run_dir = (root / run_id).resolve()
    if (run_dir / "state.json").exists():
        if args.run_id:
            die(f"run já existe: {run_dir}", 3)
        for suffix in range(2, 11):
            run_id = f"{base_id}-{suffix}"
            run_dir = (root / run_id).resolve()
            if not (run_dir / "state.json").exists():
                break
        else:
            die(f"não consegui um run-id livre a partir de {base_id}", 3)
    run_dir.mkdir(parents=True, exist_ok=True)

    queue = []
    queue_source = None
    declared_plans = set()
    if args.queue_file:
        raw = (
            sys.stdin.read()
            if args.queue_file == "-"
            else Path(args.queue_file).read_text(encoding="utf-8")
        )
        try:
            resolved_data = json.loads(raw)
            queue = queue_from_resolved(resolved_data)
        except (ValueError, json.JSONDecodeError) as exc:
            die(str(exc))
        raw_entries = None
        if isinstance(resolved_data, dict):
            if isinstance(resolved_data.get("units"), list):
                raw_entries = resolved_data.get("units")
            elif isinstance(resolved_data.get("us"), list):
                raw_entries = resolved_data.get("us")
        elif isinstance(resolved_data, list):
            raw_entries = resolved_data
        for entry in raw_entries or []:
            if isinstance(entry, dict) and (
                entry.get("execution_plan") or entry.get("steps")
            ):
                declared_plans.add(entry.get("id"))
        if (
            isinstance(resolved_data, dict)
            and resolved_data.get("schema") == 1
            and "units" in resolved_data
        ):
            queue_source = {
                "parser": resolved_data["parser"],
                "source_sha": resolved_data["source_sha"],
                "ordering": copy.deepcopy(resolved_data["ordering"]),
            }

    config_for_mode = loaded_config if loaded_config is not None else sk_config.default_sections()
    try:
        sk_review.review_settings(config_for_mode)
    except sk_review.ReviewError as exc:
        die(str(exc))
    review_mode_override = None

    configured_root = ""
    if loaded_config is not None:
        configured_root = str(
            ((loaded_config.get("paths") or {}).get("worktree_root")) or ""
        ).strip()
    if args.worktrees_base:
        worktrees_base = Path(args.worktrees_base).expanduser() / run_id
        base_origin = "informada"
    elif configured_root and configured_root != sk_config.DEFAULT_WORKTREE_ROOT:
        try:
            worktrees_base = sk_config.worktrees_base(
                loaded_config, args.canonical, run_id
            )
        except sk_config.ConfigError as exc:
            die(str(exc))
        base_origin = "adaptador"
    else:
        worktrees_base = default_worktrees_base(args.canonical, run_id)
        base_origin = "padrão"

    state = {
        "schema": 1,
        "run_id": run_id,
        "created_at": now_local(),
        "updated_at": now_local(),
        "last_heartbeat": now_local(),
        "last_heartbeat_epoch": now_epoch(),
        "status": "running",
        "waiting": None,
        "project": project,
        "scope": {
            "input": scope,
            "kind": args.kind,
            "us_ids": [item["id"] for item in queue],
        },
        "constraints": [],
        "decisions": [],
        "repo": {
            "canonical_dir": args.canonical,
            "worktrees_base": str(worktrees_base),
            "origin_main_at_start": args.origin_main or None,
        },
        "orchestrator": {
            "harness": args.harness,
            "session_id": session,
            "model": model,
            "effort": effort,
            "cwd": os.getcwd(),
        },
        "profile": profile,
        "author_confirmation": {"answer": author_confirmation, "at": now_local()},
        "queue_source": queue_source,
        "queue": queue,
        "current_us": None,
        "last_error": None,
        "error": None,
        "reviews": {},
        "questions": [],
        "resume_history": [],
        "watchdog": {"last_resume_at": None, "resumes": 0},
        "recovery": None,
        "quota": sk_quota.initial_state(),
    }
    if review_mode_override:
        state["review_mode_override"] = review_mode_override
    save_state(run_dir, state)
    init_token = _RUN_DIR_CTX.set(run_dir)
    try:
        emit_transition(state, None, "running")
    finally:
        _RUN_DIR_CTX.reset(init_token)
    (run_dir / "RUN_LOG.md").write_text(
        f"# skipper — {run_id}\n\n"
        f"- Criado em {state['created_at']} · escopo: {scope!r} · kind: {args.kind}\n"
        f"- Checkout principal: {args.canonical}\n"
        f"- Base de worktrees: {worktrees_base} ({base_origin})\n"
        f"- Harness: {args.harness} · sessão do orquestrador: {session} · modelo: {model} · esforço: {effort}\n"
        f"- Confirmação do autor no pré-voo: {author_confirmation!r}\n\n"
        f"## Log\n- [{datetime.now().strftime('%H:%M:%S')}] [init] run criado; fila com {len(queue)} US\n",
        encoding="utf-8",
    )
    (run_dir / "CONTEXTO.md").write_text(
        CONTEXT_TEMPLATE.format(run_id=run_id), encoding="utf-8"
    )
    print(str(run_dir))
    return 0


def cmd_find(args) -> int:
    if args.root:
        root = Path(args.root).expanduser()
    else:
        try:
            root = default_root(repo=getattr(args, "repo", None))
        except sk_config.ConfigError as exc:
            die(str(exc))
    runs = []
    if root.exists():
        for child in sorted(root.iterdir()):
            state_path = child / "state.json"
            if not state_path.is_file():
                continue
            try:
                with open(state_path, encoding="utf-8") as fh:
                    st = json.load(fh)
            except (OSError, json.JSONDecodeError):
                continue
            runs.append(
                {
                    "run_dir": str(child.resolve()),
                    "run_id": st.get("run_id", child.name),
                    "status": st.get("status"),
                    "scope": (st.get("scope") or {}).get("input"),
                    "updated_at": st.get("updated_at"),
                }
            )
    runs.sort(key=lambda r: r["updated_at"] or "", reverse=True)
    actives = [r for r in runs if r["status"] in ACTIVE_STATUSES]
    active = actives[0] if actives else None
    latest = runs[0] if runs else None
    print(
        json.dumps(
            {"active": active, "all_active": actives, "latest": latest},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_get(args) -> int:
    run_dir = resolve_run_dir(args)
    state = load_state(run_dir)
    if not args.path:
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    value = get_path(state, args.path)
    if value is None:
        return 1
    if isinstance(value, (dict, list)):
        print(json.dumps(value, ensure_ascii=False))
    else:
        print(value)
    return 0


def _guard_manual_state_update(before: dict, after: dict):
    old_status = before.get("status")
    new_status = after.get("status")
    if old_status in PENDING_STATUSES and new_status != old_status:
        raise sk_delivery.DeliveryError(
            "protected_status",
            f"status {old_status!r} só sai por `resume --answer-file`; set/push não pode mudar",
        )
    if new_status == "error" and old_status != "error":
        raise sk_delivery.DeliveryError(
            "protected_status", "status error só é gravado por `fail` ou review-limit"
        )
    for key in ("reviews", "resume_history", "error", "questions"):
        if before.get(key) != after.get(key):
            raise sk_delivery.DeliveryError(
                "protected_evidence",
                f"{key}: campo protegido; use `fail`/`resume`/`review-*` em vez de set/push",
            )
    old_units = {
        unit.get("id"): unit
        for unit in before.get("queue", [])
        if isinstance(unit, dict)
    }
    new_units = {
        unit.get("id"): unit
        for unit in after.get("queue", [])
        if isinstance(unit, dict)
    }
    mode = None
    mode_error = None
    mode_checked = False

    def current_mode():
        nonlocal mode, mode_error, mode_checked
        if mode_checked:
            return mode
        mode_checked = True
        try:
            canonical = (
                (before.get("repo") or {})
                if isinstance(before.get("repo"), dict)
                else {}
            ).get("canonical_dir")
            loaded = sk_config.try_load(canonical) if canonical else None
            effective = sk_review.apply_state_mode(
                loaded if loaded is not None else sk_config.default_sections(), before
            )
            mode = sk_review.review_mode(effective)
        except (sk_config.ConfigError, sk_review.ReviewError) as exc:
            mode = None
            mode_error = exc
        return mode

    def step_rounds(unit: dict):
        plan = unit.get("execution_plan") if isinstance(unit, dict) else None
        steps = plan.get("steps") if isinstance(plan, dict) else None
        if not isinstance(steps, list):
            return None
        return [
            (
                item.get("id", index) if isinstance(item, dict) else index,
                item.get("rounds") if isinstance(item, dict) else None,
            )
            for index, item in enumerate(steps)
        ]

    for uid in sorted(set(old_units) | set(new_units), key=str):
        old_unit = old_units.get(uid) or {}
        new_unit = new_units.get(uid) or {}
        old_rounds = old_unit.get("rounds")
        new_rounds = new_unit.get("rounds")
        if old_rounds != new_rounds:
            raise sk_delivery.DeliveryError(
                "protected_evidence",
                f"queue.{uid}.rounds: campo protegido; use `review-*`/`step`",
            )
        if step_rounds(old_unit) != step_rounds(new_unit):
            raise sk_delivery.DeliveryError(
                "protected_evidence",
                f"queue.{uid}.execution_plan.steps.*.rounds: campo protegido; "
                "use `step`/`review-*`",
            )
        def step_findings(unit: dict):
            plan = unit.get("execution_plan") if isinstance(unit, dict) else None
            steps = plan.get("steps") if isinstance(plan, dict) else None
            if not isinstance(steps, list):
                return None
            return [
                (
                    item.get("id", index) if isinstance(item, dict) else index,
                    item.get("findings") if isinstance(item, dict) else None,
                )
                for index, item in enumerate(steps)
            ]

        if step_findings(old_unit) != step_findings(new_unit):
            current = current_mode()
            if mode_error is not None:
                raise sk_delivery.DeliveryError(
                    "protected_evidence",
                    f"queue.{uid}.execution_plan.steps.*.findings: não foi possível validar "
                    f"review_mode ({mode_error}); alteração manual recusada (fail closed)",
                )
            if current in ("shadow", "convergence"):
                raise sk_delivery.DeliveryError(
                    "protected_evidence",
                    f"queue.{uid}.execution_plan.steps.*.findings: campo protegido no modo "
                    f"{current}; use `review-triage --unit {uid}#<ETAPA> ...`",
                )
        if old_unit.get("findings") != new_unit.get("findings"):
            current = current_mode()
            if mode_error is not None:
                raise sk_delivery.DeliveryError(
                    "protected_evidence",
                    f"queue.{uid}.findings: não foi possível validar review_mode "
                    f"({mode_error}); alteração manual recusada (fail closed)",
                )
            if current in ("shadow", "convergence"):
                raise sk_delivery.DeliveryError(
                    "protected_evidence",
                    f"queue.{uid}.findings: campo protegido no modo {current}; use "
                    "`review-triage --run ... --unit ... --round N --findings-file <json>`",
                )


def cmd_set(args) -> int:
    run_dir = resolve_run_dir(args)
    value = parse_value(args.value)
    with notify_batch(), delivery_lock(run_dir), file_lock(run_dir):
        state = load_state(run_dir)
        before = copy.deepcopy(state)
        before_units = unit_snapshots(state)
        set_path(state, args.path, value)
        hydrate_agents_path(state, args.path, run_dir)
        try:
            sk_delivery.guard_manual_update(before, state)
            _guard_manual_state_update(before, state)
            sk_delivery.validate_projection(state)
        except sk_delivery.DeliveryError as exc:
            die(exc.detail)
        old_status = before.get("status")
        save_state_with_transition(run_dir, state, old_status)
        emit_unit_transitions(run_dir, state, before_units)
    return 0


def cmd_push(args) -> int:
    run_dir = resolve_run_dir(args)
    value = parse_value(args.value)
    with notify_batch(), delivery_lock(run_dir), file_lock(run_dir):
        state = load_state(run_dir)
        before = copy.deepcopy(state)
        before_units = unit_snapshots(state)
        arr = get_path(state, args.path)
        if arr is None:
            arr = []
            set_path(state, args.path, arr)
        if not isinstance(arr, list):
            die(f"{args.path} não é uma lista")
        arr.append(value)
        hydrate_agents_path(state, args.path, run_dir, last_only=True)
        try:
            sk_delivery.guard_manual_update(before, state)
            _guard_manual_state_update(before, state)
            sk_delivery.validate_projection(state)
        except sk_delivery.DeliveryError as exc:
            die(exc.detail)
        old_status = before.get("status")
        save_state_with_transition(run_dir, state, old_status)
        emit_unit_transitions(run_dir, state, before_units)
    return 0


def cmd_beat(args) -> int:
    run_dir = resolve_run_dir(args)
    with file_lock(run_dir):
        state = load_state(run_dir)
        state["last_heartbeat"] = now_local()
        state["last_heartbeat_epoch"] = now_epoch()
        save_state(run_dir, state)
    return 0


def cmd_log(args) -> int:
    run_dir = resolve_run_dir(args)
    log_line(run_dir, args.tag or "", args.text)
    return 0


def pr_number(pr) -> int | None:
    """Número do PR aceitando o dicionário atual e o inteiro de estados antigos."""
    if isinstance(pr, dict):
        value = pr.get("number")
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    if isinstance(pr, int) and not isinstance(pr, bool):
        return pr
    return None


def cmd_status(args) -> int:
    run_dir = resolve_run_dir(args)
    state = load_state(run_dir)
    queue = state.get("queue") or []
    done = sum(1 for item in queue if sk_delivery.delivered(item))
    lines = [
        f"Run {state.get('run_id')} — {state.get('status')} — escopo {(state.get('scope') or {}).get('input')}",
        f"Progresso: {done}/{len(queue)} US concluídas",
    ]
    current = state.get("current_us")
    quota = state.get("quota") or {}
    if quota.get("paused"):
        wake_at = (quota.get("wait") or quota.get("heartbeat_schedule") or {}).get("wake_at")
        wake_part = ""
        if isinstance(wake_at, (int, float)) and not isinstance(wake_at, bool):
            wake_part = (
                "; despertar previsto às "
                + datetime.fromtimestamp(wake_at).astimezone().strftime("%d/%m %H:%M")
            )
        lines.append(
            f"Pausa automática: cota acima do limite; aguardando renovação{wake_part}"
        )
    for warning in quota.get("warnings", []):
        lines.append(f"AVISO de cota: {warning}")
    if current:
        lines.append(f"Atual: {current}")
    for item in queue:
        plan = item.get("execution_plan")
        if plan:
            completed = sum(x["status"] == "completed" for x in plan["steps"])
            active = next((x for x in plan["steps"] if x["status"] != "completed"), None)
            lines.append(f"  {item['id']}: etapas {completed}/{len(plan['steps'])}; "
                         + (f"{active['id']} — {active['status']}" if active else "integração final pendente de fechamento"))
        number = pr_number(item.get("pr"))
        pr_part = f" (PR #{number})" if number else ""
        platform = item.get("platform") or "ios"
        platform_part = f" [{platform}]" if platform != "ios" else ""
        lines.append(
            f"- {item.get('id')} — {item.get('status')}{pr_part} — {item.get('title')}{platform_part}"
        )
        delivery = item.get("delivery") if platform == "android" else None
        if delivery:
            if delivery.get("phase") == "merged_pending_validation":
                integration = delivery.get("integration") or {}
                lines.append(f"  merge realizado, integração pendente: {integration.get('merge_commit')}; "
                             f"worktree {integration.get('worktree')}")
                delivery = integration.get("validation") or {}
            candidate = delivery.get("candidate") or {}
            identity = candidate.get("identity") or {}
            lines.append(f"  entrega {delivery.get('phase')}; candidato {candidate.get('id')}; "
                         f"head {identity.get('head_sha')}; base {identity.get('base_sha')}; "
                         f"review {delivery.get('active_review_id')}")
            for kind in ("design", "qa"):
                requests = delivery.get(f"{kind}_requests") or []
                if requests:
                    request = requests[-1]
                    lines.append(f"  pedido {kind} {request['id']}; candidato {request['candidate_id']}; "
                                 f"review {request['review_id']}")
        design = item.get("design_review") or {}
        if design and not design.get("approved"):
            lines.append(f"  {item['id']}: revisão de desenho pendente — {design.get('question')}")
    waiting = state.get("waiting")
    if isinstance(waiting, dict) and waiting.get("reason") in LIMIT_WAIT_REASONS:
        status = state.get("status")
        reset_at = waiting.get("reset_at") or waiting.get("reset_at_epoch")
        unit_role = "/".join(
            str(item) for item in (waiting.get("unit"), waiting.get("role")) if item
        )
        context = f" — {unit_role}" if unit_role else ""
        if status == "running":
            lines.append(
                f"Espera por limite ({waiting.get('reason')}): "
                f"{waiting.get('provider')} ({waiting.get('kind')}); retomada prevista "
                f"para {reset_at}{context}"
            )
            waiting = None
        else:
            lines.append(
                f"Espera por limite ({waiting.get('reason')}): "
                f"{waiting.get('provider')} ({waiting.get('kind')}); reset em "
                f"{reset_at}{context}; aguardando resposta do autor"
            )
    if waiting:
        lines.append(f"Pendências ({waiting.get('reason')}):")
        for q in waiting.get("questions") or []:
            lines.append(f"- pergunta: {q}")
        for c in waiting.get("checklist") or []:
            item = c.get("item") if isinstance(c, dict) else c
            lines.append(f"- testar: {item}")
    error = state.get("error")
    if state.get("status") == "error" and isinstance(error, dict):
        unit_part = f" [{error.get('unit')}]" if error.get("unit") else ""
        lines.append(f"Erro ({error.get('step')}){unit_part}: {error.get('message')}")
        if error.get("evidence") is not None:
            lines.append(f"- evidência: {error.get('evidence')}")
    print("\n".join(lines))
    return 0


def _resume_checkpoint(state: dict, remaining: list) -> dict:
    queue = state.get("queue") or []
    current = state.get("current_us")
    unit = None
    if current:
        unit = next(
            (item for item in queue if isinstance(item, dict) and item.get("id") == current),
            None,
        )
    if unit is None and remaining:
        unit = next(
            (item for item in queue if isinstance(item, dict) and item.get("id") == remaining[0]["id"]),
            None,
        )
    if not isinstance(unit, dict):
        if not remaining:
            return {
                "current_unit": None,
                "summary": "todas as unidades já entregues; fechar o run com relatório final",
            }
        return {"current_unit": None, "summary": "escolher a próxima unidade da fila restante"}
    uid = unit.get("id")
    status = unit.get("status")
    summary = f"retomar {uid} ({status})" if current == uid or status not in {
        "pending", "partial"
    } else f"iniciar {uid} ({status})"
    data = {
        "current_unit": uid,
        "unit_status": status,
        "worktree": unit.get("worktree"),
        "branch": unit.get("branch"),
        "pr": pr_number(unit.get("pr")),
        "notes": unit.get("notes"),
    }
    if unit.get("worktree"):
        summary += f"; worktree {unit['worktree']}"
    if unit.get("branch"):
        summary += f"; branch {unit['branch']}"
    if data["pr"]:
        summary += f"; PR #{data['pr']}"
    plan = unit.get("execution_plan")
    if isinstance(plan, dict):
        steps = plan.get("steps") or []
        completed = sum(1 for x in steps if isinstance(x, dict) and x.get("status") == "completed")
        active = next(
            (x for x in steps if isinstance(x, dict) and x.get("status") != "completed"),
            None,
        )
        data["execution_plan"] = {
            "completed": completed,
            "total": len(steps),
            "current_step": active.get("id") if isinstance(active, dict) else None,
            "current_step_status": active.get("status") if isinstance(active, dict) else None,
        }
        if isinstance(active, dict):
            summary += f"; etapa {active.get('id')} ({active.get('status')})"
        elif steps:
            summary += "; integração final pendente de fechamento"
    delivery = unit.get("delivery")
    if isinstance(delivery, dict):
        candidate = delivery.get("candidate") or {}
        data["delivery_phase"] = delivery.get("phase")
        data["candidate_id"] = candidate.get("id")
        summary += f"; entrega Android {delivery.get('phase')}"
    data["summary"] = summary
    return data


def _skipper_self_check(args=None) -> dict:
    """Self-check do clone do Skipper; nunca lança (é só aviso, não bloqueia)."""
    explicit = getattr(args, "skipper_root", None) if args is not None else None
    try:
        return sk_selfcheck.self_check(explicit)
    except Exception as exc:  # pragma: no cover - defesa; self_check não lança
        root = (
            sk_selfcheck.normalize_root(explicit)
            if explicit
            else sk_selfcheck.default_root()
        )
        detail = str(exc) or exc.__class__.__name__
        return sk_selfcheck.unverified(root, detail)


def resume_confirmation(state: dict, skipper_check: dict | None = None) -> dict:
    """Confirmação de retomada manual (D5) em texto estruturado + humano."""
    queue = state.get("queue") or []
    remaining = []
    done = 0
    for item in queue:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        delivered = sk_delivery.delivered(item) or item.get("status") in {"merged", "skipped"}
        if delivered:
            done += 1
            continue
        entry = {
            "id": item.get("id"),
            "title": item.get("title"),
            "status": item.get("status"),
            "platform": item.get("platform") or "ios",
        }
        number = pr_number(item.get("pr"))
        if number:
            entry["pr"] = number
        if item.get("delivery"):
            entry["delivery_phase"] = item["delivery"].get("phase")
        plan = item.get("execution_plan")
        if isinstance(plan, dict):
            steps = plan.get("steps") or []
            active = next(
                (x for x in steps if isinstance(x, dict) and x.get("status") != "completed"),
                None,
            )
            entry["execution_plan"] = {
                "completed": sum(
                    1 for x in steps if isinstance(x, dict) and x.get("status") == "completed"
                ),
                "total": len(steps),
                "current_step": active.get("id") if isinstance(active, dict) else None,
            }
        remaining.append(entry)
    profile = state.get("profile") if isinstance(state.get("profile"), dict) else None
    roles = {}
    if profile and isinstance(profile.get("roles"), dict):
        for role, spec in profile["roles"].items():
            if isinstance(spec, dict):
                roles[role] = {
                    key: spec[key]
                    for key in (
                        "model", "effort", "runner", "override", "override_reason", "family"
                    )
                    if key in spec
                }
    orchestrator = state.get("orchestrator")
    orchestrator = orchestrator if isinstance(orchestrator, dict) else {}
    decisions = state.get("decisions") if isinstance(state.get("decisions"), list) else []
    constraints = (
        state.get("constraints") if isinstance(state.get("constraints"), list) else []
    )
    checkpoint = _resume_checkpoint(state, remaining)
    text_lines = [
        f"Confirmação de retomada — run {state.get('run_id')} — escopo "
        f"{(state.get('scope') or {}).get('input')}",
        f"Progresso: {done}/{len(queue)} unidades concluídas; fila restante: {len(remaining)}",
    ]
    if skipper_check and skipper_check.get("warning"):
        text_lines.append(skipper_check.get("message") or "Skipper não verificado")
    for item in remaining:
        pr_part = f" (PR #{item['pr']})" if item.get("pr") else ""
        platform = item.get("platform") or "ios"
        platform_part = f" [{platform}]" if platform != "ios" else ""
        text_lines.append(
            f"- {item['id']} — {item.get('status')}{pr_part} — {item.get('title')}{platform_part}"
        )
    if not remaining:
        text_lines.append("- (nenhuma unidade restante)")
    text_lines.append("Perfil por papel:")
    if roles:
        for role in sorted(roles):
            spec = roles[role]
            runner = f" · runner {spec['runner']}" if spec.get("runner") else ""
            recommended = (
                " (recomendado)" if role in ("orchestrator", "orchestrator_risk") else ""
            )
            override = ""
            if spec.get("override") is True:
                override = " (só neste run)"
                reason = str(spec.get("override_reason") or "").strip()
                if reason:
                    override += f" — motivo: {reason}"
            text_lines.append(
                f"- {role}: {spec.get('model', '?')} ({spec.get('effort', '?')})"
                f"{runner}{recommended}{override}"
            )
    else:
        text_lines.append("- (run sem perfil confirmado)")
    text_lines.append(
        "Orquestrador gravado: " f"{orchestrator_summary(orchestrator)}"
    )
    if decisions:
        text_lines.append("Decisões:")
        for decision in decisions:
            if isinstance(decision, dict):
                unit = f" [{decision.get('unit')}]" if decision.get("unit") else ""
                text_lines.append(
                    f"-{unit} {decision.get('question')} → {decision.get('answer')}"
                )
            else:
                text_lines.append(f"- {decision}")
    else:
        text_lines.append("Decisões: nenhuma registrada")
    if constraints:
        text_lines.append("Restrições do run:")
        for constraint in constraints:
            text_lines.append(f"- {constraint}")
    else:
        text_lines.append("Restrições do run: nenhuma registrada")
    text_lines.append(f"Próximo passo (checkpoint): {checkpoint.get('summary')}")
    overrides_payload = [
        {
            "role": role,
            **{
                key: roles[role][key]
                for key in ("model", "effort", "runner", "override_reason", "family")
                if key in roles[role]
            },
        }
        for role in sorted(roles)
        if roles[role].get("override") is True
    ]
    payload = {
        "action": "confirm-resume",
        "run_id": state.get("run_id"),
        "scope": state.get("scope"),
        "progress": {"done": done, "total": len(queue)},
        "remaining_queue": remaining,
        "queue": remaining,
        "profile": profile,
        "roles": roles,
        "overrides": overrides_payload,
        "orchestrator": orchestrator,
        "decisions": decisions,
        "constraints": constraints,
        "checkpoint": checkpoint,
        "next_step": checkpoint.get("summary"),
    }
    if skipper_check is not None:
        payload["skipper_self_check"] = skipper_check
    return {
        "payload": payload,
        "text": "\n".join(text_lines),
        "question": (
            f"Confirma a retomada do run {state.get('run_id')} do checkpoint "
            f"({checkpoint.get('summary')})?"
        ),
    }


def print_confirmation(confirmation: dict):
    print(confirmation["text"])
    print("")
    print(json.dumps(confirmation["payload"], ensure_ascii=False, indent=2))


def cmd_confirm_resume(args) -> int:
    """D5: confirmação da invocação manual de `continuar` antes de agir."""
    run_dir = resolve_run_dir(args)
    confirmation = None
    transitioned = False
    pre_state = load_state(run_dir)
    pre_status = pre_state.get("status")
    pre_waiting = pre_state.get("waiting")
    pre_resume = (
        pre_status == "waiting_user"
        and isinstance(pre_waiting, dict)
        and pre_waiting.get("reason") == "resume_confirm"
    )
    if not pre_resume and pre_status != "running":
        die(
            f"confirm-resume exige run running (status atual: {pre_status}); "
            "responda a espera atual com `resume --answer-file`"
        )
    skipper_check = _skipper_self_check(args)
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        status = state.get("status")
        waiting = state.get("waiting")
        if status == "waiting_user" and isinstance(waiting, dict) and waiting.get("reason") == "resume_confirm":
            confirmation = resume_confirmation(state, skipper_check)
            confirmation["payload"]["status"] = status
            confirmation["payload"]["waiting"] = waiting
        else:
            if status != "running":
                die(
                    f"confirm-resume exige run running (status atual: {status}); "
                    "responda a espera atual com `resume --answer-file`"
                )
            confirmation = resume_confirmation(state, skipper_check)
            confirmation["payload"]["status"] = "waiting_user"
            now = now_local()
            waiting = {
                "reason": "resume_confirm",
                "questions": [confirmation["question"]],
                "checklist": [],
                "since": now,
            }
            state["waiting"] = waiting
            old_status = change_status(state, "waiting_user")
            save_state_with_transition(run_dir, state, old_status)
            confirmation["payload"]["status"] = "waiting_user"
            confirmation["payload"]["waiting"] = waiting
            transitioned = True
    if transitioned:
        log_line(
            run_dir,
            "wait",
            "confirmação de retomada aguardando OK do autor (waiting_user/resume_confirm)",
        )
    print_confirmation(confirmation)
    return 0


def cmd_ask_extra_round(args) -> int:
    """D7: abre pergunta dedicada `review_extra` para aprovar rodada extra da unidade."""
    run_dir = resolve_run_dir(args)
    raw_unit = str(args.unit or "").strip()
    if not raw_unit:
        die("ask-extra-round exige --unit")
    step_id = str(getattr(args, "step", None) or "").strip()
    if "#" in raw_unit:
        base_unit, embedded_step = raw_unit.split("#", 1)
        base_unit, embedded_step = base_unit.strip(), embedded_step.strip()
        if not base_unit or not embedded_step:
            die("unidade com etapa inválida; use ID ou ID#ETAPA")
        if step_id and step_id != embedded_step:
            die("--step difere da etapa informada em --unit")
        step_id = embedded_step
        raw_unit = base_unit
    base_unit = raw_unit
    review_round = args.round
    if isinstance(review_round, bool) or not isinstance(review_round, int) or review_round < 1:
        die("ask-extra-round exige --round inteiro positivo")
    question_text = str(getattr(args, "question", None) or "").strip()
    review_key = f"{base_unit}#{step_id}" if step_id else base_unit
    requested_cycle = getattr(args, "cycle", None)
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        if requested_cycle is not None:
            cycle = requested_cycle
            if isinstance(cycle, bool) or not isinstance(cycle, int) or cycle < 1:
                die("ask-extra-round exige --cycle inteiro positivo")
        else:
            cycle = sk_review.current_cycle(state, base_unit, review_key)
        unit = next(
            (
                item
                for item in state.get("queue") or []
                if isinstance(item, dict) and item.get("id") == base_unit
            ),
            None,
        )
        if unit is None:
            die(f"unidade {base_unit} não pertence à fila do run")
        if step_id and step_id != "final" and not step_id.startswith("final@"):
            plan = unit.get("execution_plan")
            steps = plan.get("steps") if isinstance(plan, dict) else None
            if not isinstance(steps, list) or not any(
                isinstance(item, dict) and item.get("id") == step_id for item in steps
            ):
                die(f"etapa {step_id} não existe no plano de {base_unit}")
        if state.get("status") != "running":
            die(
                f"ask-extra-round exige run running (status atual: {state.get('status')})"
            )
        questions = state.setdefault("questions", [])
        if not isinstance(questions, list):
            die("state.questions deve ser uma lista")
        pending = [
            item
            for item in questions
            if isinstance(item, dict)
            and item.get("round") == review_round
            and item.get("cycle", 1) == cycle
            and item.get("reason") == "review_extra"
            and item.get("status") == "waiting"
            and (item.get("review_key") or item.get("unit")) == review_key
        ]
        if pending:
            die(
                "já existe pergunta review_extra pendente para "
                f"{review_key} rodada {review_round} ciclo {cycle} "
                f"({pending[0].get('question_id') or pending[0].get('id')})"
            )
        now = now_local()
        qid = (
            f"rex-{slugify(review_key)}-c{cycle}-r{review_round}-"
            f"{uuid.uuid4().hex[:8]}"
        )
        question_text = question_text or (
            f"Aprovar a rodada extra {review_round} (ciclo {cycle}) de revisão de "
            f"{review_key}? Responda com o texto literal da sua aprovação; "
            "'continue'/'pode seguir' não vale."
        )
        record = {
            "question_id": qid,
            "id": qid,
            "reason": "review_extra",
            "kind": "review_extra",
            "unit": base_unit,
            "review_key": review_key,
            "cycle": cycle,
            "round": review_round,
            "question": question_text,
            "status": "waiting",
            "asked_at": now,
        }
        if step_id:
            record["step"] = step_id
        questions.append(record)
        waiting = {
            "reason": "review_extra",
            "questions": [question_text],
            "checklist": [],
            "since": now,
            "unit": review_key,
            "cycle": cycle,
            "round": review_round,
            "question_id": qid,
        }
        state["waiting"] = waiting
        old_status = change_status(state, "waiting_user")
        save_state_with_transition(run_dir, state, old_status)
    log_line(
        run_dir,
        "wait",
        f"pergunta review_extra aberta para {review_key} rodada {review_round} "
        f"ciclo {cycle} ({qid})",
    )
    print(
        json.dumps(
            {
                "action": "ask-extra-round",
                "question_id": qid,
                "unit": review_key,
                "cycle": cycle,
                "round": review_round,
                "status": "waiting_user",
                "waiting": waiting,
            },
            ensure_ascii=False,
        )
    )
    return 0


def notify(
    run_dir: Path,
    tag: str,
    message: str,
    *,
    require: bool = True,
    no_local: bool = False,
):
    """Envia aviso pelo `notify.sh` com timeout curto; devolve True se o envio foi aceito."""
    script = Path(__file__).resolve().parent / "notify.sh"
    if not script.exists():
        return False
    if os.environ.get("SKIPPER_NOTIFY_DISABLED", "").lower() in ("1", "true", "yes"):
        return False
    if os.environ.get("SKIPPER_NOTIFY_DRY_RUN", "").lower() in ("1", "true", "yes"):
        return False
    argv = [
        "bash",
        str(script),
        "--run",
        str(run_dir),
        "--tag",
        tag,
        "--message",
        message,
    ]
    if require:
        argv.append("--require-telegram")
    if no_local:
        argv.append("--no-local")
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _parse_limit_reset_at(raw):
    """ISO-8601 com timezone (offset ou Z) -> (datetime aware, epoch)."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("reset-at ausente")
    text = raw.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"reset-at ISO inválido: {raw!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError("reset-at exige timezone no ISO (offset ou Z)")
    parsed = parsed.replace(microsecond=0)
    normalized = parsed.isoformat(timespec="seconds")
    epoch = parsed.timestamp()
    if isinstance(epoch, float) and epoch.is_integer():
        epoch = int(epoch)
    return normalized, epoch


def _limit_reset_epoch(waiting):
    """Epoch do reset de uma espera por limite; None se ausente/inválido (fail closed)."""
    if not isinstance(waiting, dict):
        return None
    value = waiting.get("reset_at_epoch")
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    ):
        return float(value)
    raw = waiting.get("reset_at")
    if isinstance(raw, str) and raw.strip():
        try:
            return float(_parse_limit_reset_at(raw)[1])
        except ValueError:
            return None
    return None


def _limit_waiting(state):
    waiting = state.get("waiting") if isinstance(state, dict) else None
    if isinstance(waiting, dict) and waiting.get("reason") in LIMIT_WAIT_REASONS:
        return waiting
    return None


def _load_limit_evidence(raw):
    """Aceita arquivo de evidência (JSON/texto) ou texto/JSON inline, como no `fail`."""
    if raw is None:
        return None, None
    text = str(raw)
    evidence_file = None
    try:
        candidate = Path(text).expanduser()
        if candidate.is_file():
            evidence_file = str(candidate.resolve())
            text = candidate.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        pass
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            return json.loads(stripped), evidence_file
        except ValueError:
            pass
    return stripped, evidence_file


def _evidence_limit_kind(evidence):
    if isinstance(evidence, dict):
        limit = evidence.get("limit")
        if isinstance(limit, dict) and limit.get("kind") in sk_quota.LIMIT_KINDS:
            return limit["kind"]
        if (
            evidence.get("kind") in sk_quota.LIMIT_KINDS
            and "provider" in evidence
            and "reset_at" in evidence
        ):
            return evidence["kind"]
    try:
        classified = sk_quota.classify_limit(evidence)
    except Exception:
        classified = None
    if isinstance(classified, dict) and classified.get("kind") in sk_quota.LIMIT_KINDS:
        return classified["kind"]
    return None


def cmd_arm(args) -> int:
    """Registra um cron Claude/Muse/Antigravity ou heartbeat Codex/DSH/Antigravity já criado pelo harness."""
    run_dir = resolve_run_dir(args)
    heartbeat_cron = getattr(args, "heartbeat_cron", None)
    timezone_name = getattr(args, "timezone", None)
    if heartbeat_cron is not None and not sk_quota.valid_cron(heartbeat_cron):
        die("--heartbeat-cron inválido: use 5 campos (min hora dia mês dow)")
    if timezone_name is not None:
        try:
            timezone_name = sk_quota.validate_timezone(timezone_name)
        except ValueError as exc:
            die(f"--timezone inválida: {exc}")
    runtime = run_dir / "runtime"
    runtime.mkdir(exist_ok=True)
    here = Path(__file__).resolve().parent
    for name in RUNTIME_FILES:
        if (here / name).exists() and (here / name).resolve() != (
            runtime / name
        ).resolve():
            shutil.copy2(here / name, runtime / name)
    parsers_src = here / "queue_parsers"
    if parsers_src.is_dir():
        parsers_dst = runtime / "queue_parsers"
        parsers_dst.mkdir(exist_ok=True)
        for item in parsers_src.glob("*.py"):
            if item.resolve() != (parsers_dst / item.name).resolve():
                shutil.copy2(item, parsers_dst / item.name)
    profiles_src = here / "delivery_profiles"
    if profiles_src.is_dir():
        profiles_dst = runtime / "delivery_profiles"
        profiles_dst.mkdir(exist_ok=True)
        for item in profiles_src.glob("*.py"):
            shutil.copy2(item, profiles_dst / item.name)
    with file_lock(run_dir):
        state = load_state(run_dir)
        if state.get("status") != "running":
            die("só um run running pode armar a retomada")
        harness = (state.get("orchestrator") or {}).get("harness")
        automation_id = getattr(args, "automation_id", None)
        cron_id = getattr(args, "cron_id", None)
        if not (
            (harness in ("claude", "muse", "antigravity") and cron_id and not automation_id)
            or (harness in ("codex", "dsh", "antigravity") and automation_id and not cron_id)
        ):
            die(
                "arm exige --cron-id no Claude/Muse, --automation-id no Codex/DSH, "
                "ou exatamente um deles (--cron-id ou --automation-id) no Antigravity; "
                "OpenCode usa watchdog"
            )
        if harness == "codex" and args.session != state["orchestrator"]["session_id"]:
            die("heartbeat Codex deve pertencer à sessão do orquestrador do run")
        state["orchestrator"]["session_id"] = args.session
        recovery = {
            "mode": "heartbeat" if automation_id else "cron",
            "automation_id" if automation_id else "cron_id": automation_id or cron_id,
            "session": args.session,
            "armed_at": now_local(),
            "armed_at_epoch": now_epoch(),
            "attempts": 0,
            "last_attempt_epoch": None,
            "heartbeat_seen": state.get("last_heartbeat_epoch"),
            **RECOVERY_DEFAULTS,
        }
        if harness == "codex":
            recovery["poll_seconds"] = CODEX_HEARTBEAT_SECONDS
        if heartbeat_cron is not None:
            recovery["heartbeat_cron"] = heartbeat_cron
        if timezone_name is not None:
            recovery["timezone"] = timezone_name
        state["recovery"] = recovery
        save_state(run_dir, state)
    log_line(
        run_dir,
        "resume",
        f"retomada armada: {state['recovery']['mode']} {automation_id or cron_id} na sessão {args.session}",
    )
    print(json.dumps({"action": "armed", "runtime": str(runtime)}, ensure_ascii=False))
    return 0


def claim(
    run_dir: Path, cron_id: str, epoch: int, mode: str = "cron", quota_only: bool = False
) -> dict:
    # Não fazer consulta de rede nem modificar o run para um cron inválido/desarmado.
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        rec = state.get("recovery") or {}
        if state.get("status") != "running":
            return {"action": "stop", "reason": state.get("status")}
        if rec.get("mode") != mode or mode not in ("cron", "heartbeat"):
            return {"action": "stop", "reason": "recovery_disarmed"}
        if rec.get("automation_id" if mode == "heartbeat" else "cron_id") != cron_id:
            return {"action": "stop", "reason": "automation_mismatch" if mode == "heartbeat" else "cron_mismatch"}
        if mode == "heartbeat" and rec.get("quota_hook"):
            return {"action": "skip", "reason": "quota_hook"}
        if (
            mode == "cron"
            and not rec.get("first_claim_at")
            and rec.get("first_claim_epoch") is None
        ):
            rec["first_claim_at"] = now_local()
            rec["first_claim_epoch"] = epoch
            state["recovery"] = rec
            save_state(run_dir, state)
            log_line(
                run_dir,
                "resume",
                f"primeira execução do cron {cron_id} registrada",
            )
        limit_wait = _limit_waiting(state)
        if limit_wait is not None:
            reset_epoch = _limit_reset_epoch(limit_wait)
            if reset_epoch is None:
                return {"action": "stop", "reason": "invalid_limit", "waiting": limit_wait}
            if epoch < reset_epoch:
                return {
                    "action": "skip",
                    "reason": "limit",
                    "reset_at": limit_wait.get("reset_at"),
                    "waiting": limit_wait,
                }
        harness = (state.get("orchestrator") or {}).get("harness")
        pause = None
        pending = None
        if harness == "dsh":
            candidate = rec.get("quota_pause")
            if isinstance(candidate, dict):
                wake_at = candidate.get("wake_at")
                if isinstance(wake_at, (int, float)) and not isinstance(wake_at, bool):
                    pause = candidate
            candidate_pending = rec.get("restore_pending")
            if isinstance(candidate_pending, dict):
                pending = candidate_pending
            quota_state = state.get("quota") or {}
            persisted_paused = quota_state.get("paused")
            persisted_checked = quota_state.get("checked_at")
            persisted_release = persisted_paused is False and (
                persisted_checked is not None
                or quota_state.get("resumed_at") is not None
                or "checked_at" not in quota_state
            )
            released = pending is not None or persisted_release
            if pause is not None and epoch < pause["wake_at"] and not released:
                # Sem leitura mais nova de liberação: skip barato, sem consultar cota.
                return {
                    "action": "skip",
                    "reason": "quota",
                    "quota": quota_state,
                }
        first_rec = rec
    quota = sk_quota.check(run_dir, epoch=epoch)
    restore = None
    restore_source = pending if pending is not None else pause
    if restore_source is not None and quota["action"] == "continue":
        restore = sk_quota.dsh_restore_plan({"recovery": first_rec}, restore_source)
    if quota["action"] == "wait" and mode != "heartbeat":
        return {"action": "skip", "reason": "quota", "quota": quota}
    if quota["action"] == "stop":
        return quota
    limit_resumed = None
    limit_attempt = 0
    limit_restored = {}
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        rec = state.get("recovery") or {}
        if state.get("status") != "running":
            return {"action": "stop", "reason": state.get("status")}
        if rec.get("mode") != mode:
            return {"action": "stop", "reason": "recovery_disarmed"}
        if rec.get("automation_id" if mode == "heartbeat" else "cron_id") != cron_id:
            return {"action": "stop", "reason": "automation_mismatch" if mode == "heartbeat" else "cron_mismatch"}
        if mode == "heartbeat" and rec.get("quota_hook"):
            return {"action": "skip", "reason": "quota_hook"}
        if quota["action"] == "wait":
            return {"action": "skip", "reason": "quota", "quota": quota}
        active_limit = None
        current_waiting = _limit_waiting(state)
        if current_waiting is not None:
            reset_epoch = _limit_reset_epoch(current_waiting)
            if reset_epoch is None:
                return {
                    "action": "stop",
                    "reason": "invalid_limit",
                    "waiting": current_waiting,
                }
            if epoch < reset_epoch:
                return {
                    "action": "skip",
                    "reason": "limit",
                    "reset_at": current_waiting.get("reset_at"),
                    "waiting": current_waiting,
                }
            active_limit = current_waiting
        cleared = False
        if restore_source is not None and quota["action"] == "continue":
            if isinstance(rec.get("restore_pending"), dict):
                rec.pop("restore_pending", None)
                cleared = True
            if isinstance(rec.get("quota_pause"), dict):
                rec.pop("quota_pause", None)
                cleared = True
            quota_state = state.get("quota")
            if isinstance(quota_state, dict) and "dsh_pause" in quota_state:
                quota_state.pop("dsh_pause", None)
                cleared = True
        restored = {"dsh_restore": restore} if restore is not None else {}
        if active_limit is not None:
            if quota_only:
                if cleared:
                    save_state(run_dir, state)
                return {
                    "action": "continue",
                    "quota": quota,
                    "limit": active_limit,
                    **restored,
                }
            state["waiting"] = None
            save_state(run_dir, state)
            limit_resumed = active_limit
            limit_attempt = int(rec.get("attempts") or 0)
            limit_restored = restored
        if limit_resumed is None:
            if quota_only:
                if cleared:
                    save_state(run_dir, state)
                return {"action": "continue", "quota": quota, **restored}
            quota_resumed_at = (state.get("quota") or {}).get("resumed_at") or 0
            if quota_resumed_at > rec.get("quota_resume_seen", 0):
                # A espera por renovação da cota não é uma tentativa sem progresso.
                rec.update(
                    attempts=0, last_attempt_epoch=None, quota_resume_seen=quota_resumed_at
                )
            beat = int(state.get("last_heartbeat_epoch") or 0)
            if beat != rec.get("heartbeat_seen"):
                rec.update(attempts=0, heartbeat_seen=beat)
            if epoch - beat < rec["stall_seconds"]:
                save_state(run_dir, state)
                return {"action": "skip", "reason": "recent_progress", **restored}
            last = rec.get("last_attempt_epoch")
            if last and epoch - last < rec["cooldown_seconds"]:
                save_state(run_dir, state)
                return {"action": "skip", "reason": "cooldown", **restored}
            if rec["attempts"] >= rec["max_attempts"]:
                question = (
                    f"{rec['attempts']} retomadas por {mode} {cron_id} sem heartbeat novo; "
                    "confira a sessão e responda 'continuar'"
                )
                old_status = change_status(state, "error")
                state["error"] = {
                    "step": "watchdog_timeout",
                    "message": question,
                    "unit": None,
                    "evidence": {
                        "mode": mode,
                        "id": cron_id,
                        "attempts": rec["attempts"],
                        "max_attempts": rec["max_attempts"],
                    },
                    "at": now_local(),
                }
                state["waiting"] = None
                save_state_with_transition(run_dir, state, old_status)
                gave_up = question
            else:
                rec.update(attempts=rec["attempts"] + 1, last_attempt_epoch=epoch)
                wd = state.setdefault("watchdog", {"last_resume_at": None, "resumes": 0})
                wd["last_resume_at"] = now_local()
                wd["resumes"] = int(wd.get("resumes") or 0) + 1
                save_state(run_dir, state)
                gave_up = None
        else:
            gave_up = None
    if limit_resumed is not None:
        log_line(
            run_dir,
            "limit",
            f"retomada automática por {limit_resumed.get('reason')} de "
            f"{limit_resumed.get('provider')} ({limit_resumed.get('unit')}/"
            f"{limit_resumed.get('role')}); mesmo papel/modelo e sessão retomada",
        )
        return {
            "action": "continue",
            "attempt": limit_attempt,
            "limit": limit_resumed,
            "quota": quota,
            **limit_restored,
        }
    if gave_up:
        log_line(run_dir, "error", f"watchdog_timeout: {gave_up}")
        return {"action": "stop", "reason": "resume_limit", **restored}
    log_line(
        run_dir,
        "resume",
        f"retomada por {mode} {cron_id} (tentativa {rec['attempts']}/{rec['max_attempts']})",
    )
    return {"action": "continue", "attempt": rec["attempts"], "quota": quota, **restored}


def cmd_claim(args) -> int:
    """Decide, no disparo do cron/heartbeat, se a sessão deve retomar o run."""
    run_dir = resolve_run_dir(args)
    with notify_batch(), open(run_dir / ".recovery.lock", "a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            result = {"action": "skip", "reason": "claim_in_progress"}
        else:
            automation_id = getattr(args, "automation_id", None)
            result = claim(
                run_dir, automation_id or args.cron_id, now_epoch(),
                mode="heartbeat" if automation_id else "cron",
                quota_only=args.quota_only,
            )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_disarm(args) -> int:
    run_dir = resolve_run_dir(args)
    if not args.reason.strip():
        die("informe o motivo do desarmamento")
    with file_lock(run_dir):
        state = load_state(run_dir)
        if state.get("recovery"):
            state["recovery"].update(mode="manual", disarmed_reason=args.reason)
            save_state(run_dir, state)
    log_line(run_dir, "resume", f"retomada desarmada: {args.reason}")
    return 0


def _state_config(state: dict) -> dict:
    canonical = (state.get("repo") or {}).get("canonical_dir")
    try:
        loaded = sk_config.try_load(canonical) if canonical else None
    except sk_config.ConfigError as exc:
        die(str(exc))
    return sk_review.apply_state_mode(
        loaded if loaded is not None else sk_config.default_sections(), state
    )


def _parse_evidence(raw):
    if raw is None:
        return None
    text = raw.strip() if isinstance(raw, str) else raw
    if isinstance(text, str) and text[:1] in ("{", "["):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
    return text


def cmd_fail(args) -> int:
    run_dir = resolve_run_dir(args)
    step = str(args.step or "").strip()
    message = str(args.message or "").strip()
    if not step:
        die("fail exige --step não vazio")
    if not message:
        die("fail exige --message não vazia")
    unit_id = str(args.unit).strip() if getattr(args, "unit", None) else None
    evidence = _parse_evidence(getattr(args, "evidence", None))
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        if state.get("status") in {"completed", "aborted"}:
            die(f"run {state.get('status')} não pode falhar")
        error = {
            "step": step,
            "message": message,
            "unit": unit_id,
            "evidence": evidence,
            "at": now_local(),
        }
        old_status = change_status(state, "error")
        state["error"] = error
        state["waiting"] = None
        save_state_with_transition(run_dir, state, old_status)
    log_line(
        run_dir,
        "error",
        f"{step}: {message}" + (f" ({unit_id})" if unit_id else ""),
    )
    print(json.dumps({"status": "error", "error": error}, ensure_ascii=False))
    return 0


def cmd_wait_limit(args) -> int:
    """Registra espera por limite/cota com horário de reset e retomada automática do passo."""
    run_dir = resolve_run_dir(args)
    unit = str(getattr(args, "unit", "") or "").strip()
    role = str(getattr(args, "role", "") or "").strip()
    provider = str(getattr(args, "provider", "") or "").strip()
    if not unit:
        die("wait-limit exige --unit não vazio")
    if not role:
        die("wait-limit exige --role não vazio")
    if not provider:
        die("wait-limit exige --provider não vazio")
    session = getattr(args, "session", None)
    if session is not None and not str(session).strip():
        die("--session não pode ser vazio")
    evidence, evidence_file = _load_limit_evidence(getattr(args, "evidence", None))
    if session is None and isinstance(evidence, dict):
        for key in ("session", "sessionId", "session_id", "conversation_id"):
            value = evidence.get(key)
            if isinstance(value, str) and value.strip():
                session = value.strip()
                break
    try:
        max_hours = float(getattr(args, "max_wait_hours", LIMIT_MAX_WAIT_HOURS))
    except (TypeError, ValueError):
        max_hours = float("nan")
    if not math.isfinite(max_hours) or max_hours <= 0:
        die("--max-wait-hours deve ser finito e > 0")
    try:
        reset_iso, reset_epoch = _parse_limit_reset_at(args.reset_at)
    except ValueError as exc:
        die(f"wait-limit: {exc}")
    kind = getattr(args, "kind", None)
    if kind is not None and kind not in sk_quota.LIMIT_KINDS:
        die(f"wait-limit: --kind inválido: {kind!r}")
    if kind is None:
        kind = _evidence_limit_kind(evidence) if evidence is not None else None
    if kind is None and provider.lower() in ("antigravity", "gemini"):
        kind = "quota"
    if kind is None:
        kind = "rate_limit"
    reason = "quota_wait" if kind == "quota" else "rate_limit"
    now_epoch = time.time()
    exceeded_cap = (reset_epoch - now_epoch) > max_hours * 3600
    record = {
        "reason": reason,
        "kind": kind,
        "provider": provider,
        "unit": unit,
        "role": role,
        "reset_at": reset_iso,
        "reset_at_epoch": reset_epoch,
        "since": now_local(),
        "max_wait_hours": max_hours,
        "exceeded_cap": bool(exceeded_cap),
        "questions": [],
        "checklist": [],
    }
    if session is not None:
        record["session"] = str(session).strip()
    if evidence is not None:
        record["evidence"] = evidence
    if evidence_file:
        record["evidence_file"] = evidence_file
    if exceeded_cap:
        question = (
            f"Limite de {provider} ({kind}) com retomada prevista para {reset_iso} "
            f"excede o teto de {max_hours:g}h de espera automática da unidade {unit} "
            f"(papel {role}). Deseja aguardar até o reset, revisar o perfil/modelo ou "
            "encerrar?"
        )
        record["questions"] = [question]
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        if state.get("status") != "running":
            die(
                "wait-limit só grava espera em run running "
                f"(status atual: {state.get('status')!r}); use resume/fail conforme o caso"
            )
        state["waiting"] = record
        if exceeded_cap:
            old_status = change_status(state, "waiting_user")
            save_state_with_transition(run_dir, state, old_status)
            status = "waiting_user"
        else:
            save_state(run_dir, state)
            status = "running"
    detail = (
        f"{reason} de {provider} ({kind}) até {reset_iso}; unidade {unit}, papel {role}"
    )
    if exceeded_cap:
        log_line(
            run_dir,
            "limit",
            f"{detail}; teto de {max_hours:g}h excedido — pergunta ao autor",
        )
    else:
        log_line(run_dir, "limit", f"{detail}; retomada automática pelo reset")
    print(
        json.dumps(
            {
                "action": "ask" if exceeded_cap else "wait",
                "status": status,
                "waiting": record,
            },
            ensure_ascii=False,
        )
    )
    return 0


def cmd_resume(args) -> int:
    run_dir = resolve_run_dir(args)
    answer_path = getattr(args, "answer_file", None)
    if not answer_path:
        die("resume exige --answer-file com resposta real")
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        status = state.get("status")
        if status not in PENDING_STATUSES:
            die(f"run está {status!r}; resume só vale para waiting_user/error")
        try:
            answer_text = Path(answer_path).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            die(f"não foi possível ler --answer-file: {exc}")
        answer = answer_text.strip()
        if not answer:
            die("resposta vazia em --answer-file; espera mantida")
        waiting_state = state.get("waiting")
        question_entry = None
        if status == "waiting_user" and isinstance(waiting_state, dict):
            if waiting_state.get("reason") == "review_extra":
                qid = waiting_state.get("question_id")
                questions = state.get("questions")
                if not isinstance(questions, list):
                    die("waiting review_extra sem state.questions correspondente")
                for candidate in questions:
                    if not isinstance(candidate, dict):
                        continue
                    if qid and candidate.get("question_id") == qid:
                        question_entry = candidate
                        break
                    if (
                        not qid
                        and candidate.get("reason") == "review_extra"
                        and candidate.get("status") == "waiting"
                        and candidate.get("round") == waiting_state.get("round")
                        and (candidate.get("review_key") or candidate.get("unit"))
                        == waiting_state.get("unit")
                    ):
                        question_entry = candidate
                        break
                if question_entry is None:
                    die("waiting review_extra sem pergunta correspondente em state.questions")
                if question_entry.get("status") == "answered":
                    die("pergunta review_extra já respondida; estado inconsistente")
        error = state.get("error") if isinstance(state.get("error"), dict) else {}
        diagnosis = None
        fingerprint = None
        review_cycle = None
        structural_result = None
        now = now_local()
        if (
            status == "waiting_user"
            and isinstance(waiting_state, dict)
            and waiting_state.get("reason") == "structural"
        ):
            target = str(waiting_state.get("unit") or "").strip()
            if not target:
                die("waiting structural sem unit; estado inconsistente")
            base_unit, review_key = target, target
            if "#" in target:
                base_unit = target.split("#", 1)[0]
            parsed_diagnosis = None
            if getattr(args, "diagnosis_file", None):
                try:
                    parsed_diagnosis = json.loads(
                        Path(args.diagnosis_file).expanduser().read_text(encoding="utf-8")
                    )
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    die(f"--diagnosis-file ilegível ou JSON inválido: {exc}")
            try:
                structural_result = sk_review.resume_structural(
                    state,
                    base_unit,
                    review_key,
                    answer,
                    parsed_diagnosis,
                    now,
                )
            except sk_review.ReviewError as exc:
                die(f"{exc.check}: {exc.detail}")
            if structural_result.get("diagnosis") is not None:
                diagnosis = structural_result["diagnosis"]
                fingerprint = structural_result["fingerprint"]
                review_cycle = structural_result["review_cycle"]
                if review_key == f"{base_unit}#final" or review_key.startswith(f"{base_unit}#final@"):
                    for candidate in state.get("queue", []):
                        if (
                            isinstance(candidate, dict)
                            and candidate.get("id") == base_unit
                            and isinstance(candidate.get("delivery"), dict)
                        ):
                            target_delivery = candidate["delivery"]
                            if review_key.startswith(f"{base_unit}#final@"):
                                inner = ((target_delivery.get("integration") or {}).get("validation"))
                                if isinstance(inner, dict):
                                    target_delivery = inner
                            sk_delivery.grant_extension(
                                target_delivery, fingerprint, now, force=True
                            )
                            break
        if (
            structural_result is None
            and status == "error"
            and error.get("step") == "review_limit"
        ):
            unit_id = error.get("unit")
            if not unit_id:
                die("error review_limit sem unit; não há como aplicar diagnóstico")
            if not getattr(args, "diagnosis_file", None):
                die("error review_limit exige --diagnosis-file com diagnóstico estruturado")
            try:
                raw_diagnosis = Path(args.diagnosis_file).expanduser().read_text(
                    encoding="utf-8"
                )
                parsed = json.loads(raw_diagnosis)
            except (OSError, json.JSONDecodeError) as exc:
                die(f"--diagnosis-file ilegível ou JSON inválido: {exc}")
            try:
                target = str(unit_id)
                base_unit = target
                review_key = None
                meta = None
                legacy = None
                if "#" in target:
                    base_unit, stage = target.split("#", 1)
                    review_key = target
                    meta = {"stage": stage}
                    for candidate in state.get("queue", []):
                        if candidate.get("id") == base_unit:
                            for planned_step in (
                                (candidate.get("execution_plan") or {}).get("steps") or []
                            ):
                                if planned_step.get("id") == stage:
                                    legacy = (planned_step.get("rounds") or {}).get(
                                        "review", 0
                                    )
                                    break
                            break
                result = sk_review.apply_diagnosis(
                    state,
                    base_unit,
                    parsed,
                    now_local(),
                    key=review_key,
                    legacy_rounds=legacy,
                    meta=meta,
                )
            except sk_review.ReviewError as exc:
                die(f"{exc.check}: {exc.detail}")
            diagnosis = result["diagnosis"]
            fingerprint = result["fingerprint"]
            review_cycle = result["cycle"]
            for candidate in state.get("queue") or []:
                if candidate.get("id") == base_unit and isinstance(candidate.get("delivery"), dict):
                    # Revisão final Android: o diagnóstico abre +1 rodada no delivery alvo.
                    target_delivery = candidate["delivery"]
                    if review_key and review_key.startswith(f"{base_unit}#final@"):
                        inner = (target_delivery.get("integration") or {}).get("validation")
                        if isinstance(inner, dict):
                            target_delivery = inner
                    sk_delivery.grant_extension(
                        target_delivery, fingerprint, now_local(), force=True
                    )
                    break
        question_id = None
        if question_entry is not None:
            question_id = question_entry.get("question_id") or question_entry.get("id")
            question_entry.update(
                status="answered",
                answer=answer,
                answer_file=str(Path(answer_path).expanduser()),
                answered_at=now,
            )
        entry = {
            "at": now,
            "from_status": status,
            "answer": answer,
            "answer_file": str(Path(answer_path).expanduser()),
            "error": copy.deepcopy(error) if status == "error" else None,
            "waiting": copy.deepcopy(state.get("waiting"))
            if status == "waiting_user"
            else None,
        }
        if question_id:
            entry["question_id"] = question_id
            entry["question_reason"] = "review_extra"
        if diagnosis is not None:
            entry.update(
                diagnosis=diagnosis,
                fingerprint=fingerprint,
                review_cycle=review_cycle,
            )
        if structural_result is not None:
            entry.update(
                structural_decision=structural_result.get("decision"),
                breaker_id=structural_result.get("breaker_id"),
            )
            if structural_result.get("grant_round") is not None:
                entry["grant_round"] = structural_result.get("grant_round")
        state.setdefault("resume_history", []).append(entry)
        aborted = bool(
            structural_result is not None
            and structural_result.get("status") == "aborted"
        )
        if aborted:
            old_status = change_status(state, "aborted")
            state["waiting"] = None
            state["error"] = None
            save_state_with_transition(run_dir, state, old_status)
        else:
            old_status = change_status(state, "running")
            state["waiting"] = None
            state["error"] = None
            state["last_heartbeat"] = now
            state["last_heartbeat_epoch"] = now_epoch()
            recovery = state.get("recovery")
            if isinstance(recovery, dict):
                recovery["attempts"] = 0
                recovery["last_attempt_epoch"] = None
                recovery["heartbeat_seen"] = state["last_heartbeat_epoch"]
            save_state_with_transition(run_dir, state, old_status)
    summary = f"retomada manual de {status}: resposta com {len(answer)} caracteres"
    if structural_result is not None:
        summary += f"; decisão estrutural {structural_result.get('decision')}"
    if fingerprint:
        summary += f"; diagnóstico {fingerprint[:12]} (ciclo {review_cycle})"
    log_line(run_dir, "resume", summary)
    payload_out = {
        "status": "aborted" if aborted else "running",
        "from_status": status,
        "answer_recorded": True,
        "diagnosis_fingerprint": fingerprint,
        "review_cycle": review_cycle,
        "question_id": question_id,
    }
    if structural_result is not None:
        payload_out.update(
            structural_decision=structural_result.get("decision"),
            breaker_id=structural_result.get("breaker_id"),
            grant_round=structural_result.get("grant_round"),
        )
    print(json.dumps(payload_out, ensure_ascii=False))
    return 0


def _review_guard_running(state: dict, action: str) -> None:
    status = state.get("status")
    if status != "running":
        die(f"{action} exige run running; status atual: {status}")


def _unit_head_sha(state: dict, unit_id: str) -> str | None:
    """SHA atual da worktree da unidade (registrado na rodada; None se indisponível)."""
    unit = next(
        (u for u in state.get("queue", []) if isinstance(u, dict) and u.get("id") == unit_id),
        None,
    )
    worktree = str((unit or {}).get("worktree") or "").strip()
    if not worktree or not Path(worktree).is_dir():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", worktree, "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = (proc.stdout or "").strip()
    return value if proc.returncode == 0 and value else None


def _split_unit_key(raw_unit: str) -> tuple[str, str | None]:
    raw = str(raw_unit or "").strip()
    if "#" in raw:
        left, right = raw.split("#", 1)
        if not left.strip() or not right.strip():
            die("unidade com chave inválida; use ID ou ID#ETAPA")
        return left.strip(), raw
    return raw, None


def cmd_review_begin(args) -> int:
    run_dir = resolve_run_dir(args)
    base_unit, review_key = _split_unit_key(args.unit)
    unit_id = review_key or base_unit
    if not base_unit:
        die("review-begin exige --unit")
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        _review_guard_running(state, "review-begin")
        config = _state_config(state)
        legacy_rounds = None
        meta = None
        if review_key and "#" in review_key:
            suffix = review_key.split("#", 1)[1]
            if suffix != "final" and not suffix.startswith("final@"):
                unit_obj = next(
                    (u for u in state.get("queue", []) if isinstance(u, dict) and u.get("id") == base_unit),
                    None,
                )
                plan_obj = (unit_obj or {}).get("execution_plan") if isinstance(unit_obj, dict) else None
                step_obj = next(
                    (
                        s for s in ((plan_obj or {}).get("steps") or [])
                        if isinstance(s, dict) and s.get("id") == suffix
                    ),
                    None,
                )
                if isinstance(step_obj, dict):
                    legacy_rounds = int((step_obj.get("rounds") or {}).get("review", 0) or 0)
                    meta = {"stage": suffix}
        try:
            result = sk_review.begin(
                state,
                base_unit,
                config,
                now_local(),
                author_approval=getattr(args, "author_approved", None),
                key=review_key,
                legacy_rounds=legacy_rounds,
                meta=meta,
                head_sha=_unit_head_sha(state, base_unit),
            )
        except sk_review.ReviewError as exc:
            if exc.check == "review_limit":
                _record_review_limit(run_dir, state, unit_id, exc)
                die(exc.detail)
            if exc.extra.get("waiting_structural"):
                state["waiting"] = exc.extra.get("waiting")
                state["error"] = None
                old_status = change_status(state, "waiting_user")
                save_state_with_transition(run_dir, state, old_status)
                log_line(
                    run_dir,
                    "wait",
                    f"{unit_id}: waiting_user structural — {exc.detail}",
                )
                die(f"{exc.check}: {exc.detail}")
            if exc.extra.get("persist_state") or exc.extra.get("structural_review"):
                save_state(run_dir, state)
                log_line(
                    run_dir,
                    "review",
                    f"{unit_id}: {exc.check} — {exc.detail}",
                )
                die(f"{exc.check}: {exc.detail}")
            die(f"{exc.check}: {exc.detail}")
        try:
            mode = sk_review.review_mode(config)
        except sk_review.ReviewError as exc:
            die(f"{exc.check}: {exc.detail}")
        shadow = None
        if mode == "shadow" and result["round"] > result["budget"]:
            entry = (state.get("reviews") or {}).get(result["key"])
            cycle = entry["cycles"][-1] if isinstance(entry, dict) and entry.get("cycles") else {}
            head = _unit_head_sha(state, base_unit)
            tickets = [
                item for item in cycle.get("convergence_tickets") or []
                if isinstance(item, dict)
            ]
            engine = any(
                item.get("converge") is True
                and item.get("next_round") == result["round"]
                and item.get("head_sha") == head
                for item in tickets
            )
            shadow = {
                "round": result["round"],
                "cycle": result["cycle"],
                "at": now_local(),
                "engine_would_release": bool(engine),
                "author_approved": bool(result.get("extra_author_round")),
                "converge": bool(engine),
            }
            decisions = cycle.setdefault("shadow_decisions", [])
            if not isinstance(decisions, list):
                decisions = []
                cycle["shadow_decisions"] = decisions
            decisions.append(shadow)
            if not engine:
                sk_review.record_breaker_signal(
                    state,
                    base_unit,
                    config,
                    "B4",
                    result["round"],
                    shadow["at"],
                    key=review_key,
                    head_sha=head,
                    detail="shadow: rodada além do orçamento sem convergência",
                )
        save_state(run_dir, state)
    log_line(
        run_dir,
        "review",
        f"{unit_id}: rodada {result['round']} reservada (ciclo {result['cycle']}, "
        f"orçamento {result['budget']})",
    )
    if shadow is not None:
        log_line(
            run_dir,
            "review",
            f"{unit_id}: shadow rodada {result['round']} — motor liberaria="
            f"{str(shadow['engine_would_release']).lower()}, autor aprovou="
            f"{str(shadow['author_approved']).lower()} (sem bloquear; D7 continua)",
        )
        result["shadow_convergence"] = shadow
    if result.get("released_by_convergence"):
        log_line(
            run_dir,
            "review",
            f"{unit_id}: rodada {result['round']} liberada por convergência "
            f"(ticket {result.get('convergence_ticket_id')}; notificação informativa)",
        )
    if result.get("released_by_local"):
        log_line(
            run_dir,
            "review",
            f"{unit_id}: rodada {result['round']} liberada por LOCAL "
            "(auditoria completa forçada)",
        )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_review_triage(args) -> int:
    run_dir = resolve_run_dir(args)
    raw_unit = str(args.unit or "").strip()
    if not raw_unit:
        die("review-triage exige --unit")
    base_unit, review_key = raw_unit, None
    if "#" in raw_unit:
        left, right = raw_unit.split("#", 1)
        if not left.strip() or not right.strip():
            die("unidade com etapa inválida; use ID ou ID#ETAPA")
        base_unit, review_key = left.strip(), raw_unit
    round_no = args.round
    if isinstance(round_no, bool) or not isinstance(round_no, int) or round_no < 1:
        die("review-triage exige --round inteiro positivo")
    try:
        raw = Path(args.findings_file).expanduser().read_text(encoding="utf-8")
        payload = json.loads(raw)
    except OSError as exc:
        die(f"não foi possível ler --findings-file: {exc}")
    except (ValueError, json.JSONDecodeError) as exc:
        die(f"--findings-file não é JSON válido: {exc}")
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        _review_guard_running(state, "review-triage")
        config = _state_config(state)
        try:
            result = sk_review.apply_triage(
                state,
                base_unit,
                round_no,
                payload,
                config,
                now_local(),
                key=review_key,
            )
        except sk_review.ReviewError as exc:
            die(f"{exc.check}: {exc.detail}")
        save_state(run_dir, state)
    log_line(
        run_dir,
        "review",
        f"{result['key']}: triagem da rodada {round_no} registrada "
        f"({len(result['findings'])} achados"
        + (f"; sinais {', '.join(result['signals'])}" if result["signals"] else "")
        + ")",
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _structural_verdict_failure(state: dict, unit_id: str, key: str | None, detail: str, now: str):
    """Conta falha malformada do árbitro; segunda falha vai a waiting_user (fail closed)."""
    review_key = key or unit_id
    entry = (state.get("reviews") or {}).get(review_key)
    cycle = entry["cycles"][-1] if isinstance(entry, dict) and entry.get("cycles") else None
    breaker = None
    if isinstance(cycle, dict):
        open_list = sk_review.open_breakers(cycle)
        breaker = open_list[-1] if open_list else None
        failures = cycle.setdefault("arbiter_failures", [])
        if not isinstance(failures, list):
            failures = []
            cycle["arbiter_failures"] = failures
        failures.append({"at": now, "detail": detail, "breaker_id": breaker.get("id") if breaker else None})
    count = 0
    if isinstance(breaker, dict):
        count = int(breaker.get("malformed_failures") or 0) + 1
        breaker["malformed_failures"] = count
    if count >= 2:
        waiting = sk_review.structural_waiting(
            review_key,
            cycle,
            breaker=breaker,
            now=now,
            question=(
                f"Árbitro estrutural devolveu saída malformada duas vezes em {review_key}; "
                "disjuntor permanece aberto. Decida LOCAL | ESTRUTURAL | ABORT. Opções: "
                + "; ".join(sk_review.STRUCTURAL_OPTIONS)
            ),
            extra={"arbiter_failure": True},
        )
        state["waiting"] = waiting
        return waiting
    return None


def cmd_review_structural_verdict(args) -> int:
    run_dir = resolve_run_dir(args)
    base_unit, embedded_key = _split_unit_key(args.unit)
    if not base_unit:
        die("structural-verdict exige --unit")
    explicit_key = str(getattr(args, "key", "") or "").strip() or None
    key = explicit_key or embedded_key
    unit_id = base_unit
    payload = {}
    result_file = getattr(args, "result_file", None)
    if result_file:
        try:
            text = Path(result_file).expanduser().read_text(encoding="utf-8")
        except OSError as exc:
            die(f"não foi possível ler --result-file: {exc}")
    else:
        text = ""
    diagnosis_payload = None
    diagnosis_file = getattr(args, "diagnosis_file", None)
    if diagnosis_file:
        try:
            diagnosis_payload = json.loads(
                Path(diagnosis_file).expanduser().read_text(encoding="utf-8")
            )
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            die(f"--diagnosis-file ilegível ou JSON inválido: {exc}")
        if not isinstance(diagnosis_payload, dict):
            die("--diagnosis-file deve conter um objeto JSON")
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        config = _state_config(state)
        try:
            mode = sk_review.review_mode(config)
        except sk_review.ReviewError as exc:
            die(f"{exc.check}: {exc.detail}")
        if mode not in ("shadow", "convergence"):
            die("review_mode: veredito estrutural só existe nos modos shadow/convergence")
        try:
            if text.strip():
                payload = sk_review.parse_arbiter_verdict_text(text)
            else:
                payload = {}
            if getattr(args, "verdict", None):
                payload.setdefault("verdict", args.verdict)
            if getattr(args, "evidence", None) is not None and "evidence" not in payload:
                payload["evidence"] = args.evidence
            if diagnosis_payload is not None and "diagnosis" not in payload:
                payload["diagnosis"] = diagnosis_payload
            result = sk_review.apply_structural_verdict(
                state,
                unit_id,
                config,
                payload,
                now_local(),
                key=key,
                breaker_id=getattr(args, "breaker_id", None),
                requested=getattr(args, "verdict", None),
            )
        except sk_review.ReviewError as exc:
            if exc.check == "arbiter_verdict_malformed":
                now = now_local()
                waiting = _structural_verdict_failure(
                    state, unit_id, key, exc.detail, now
                )
                if waiting is not None:
                    state["waiting"] = waiting
                    state["error"] = None
                    old_status = change_status(state, "waiting_user")
                    save_state_with_transition(run_dir, state, old_status)
                    log_line(
                        run_dir,
                        "wait",
                        f"{unit_id}: árbitro estrutural malformado 2x — waiting_user structural",
                    )
                else:
                    save_state(run_dir, state)
                    log_line(
                        run_dir,
                        "review",
                        f"{unit_id}: árbitro estrutural malformado (disjuntor aberto): {exc.detail}",
                    )
                die(f"{exc.check}: {exc.detail}")
            die(f"{exc.check}: {exc.detail}")
        if result.get("status") == "waiting_user":
            state["waiting"] = result.get("waiting")
            state["error"] = None
            old_status = change_status(state, "waiting_user")
            save_state_with_transition(run_dir, state, old_status)
        else:
            save_state(run_dir, state)
            old_status = state.get("status")
    log_line(
        run_dir,
        "review",
        f"{unit_id}: veredito estrutural {result.get('verdict')} "
        f"(disjuntor {result.get('breaker_id')}; status {result.get('status')})",
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_review_converge(args) -> int:
    run_dir = resolve_run_dir(args)
    base_unit, embedded_key = _split_unit_key(args.unit)
    if not base_unit:
        die("converge exige --unit")
    explicit_key = str(getattr(args, "key", "") or "").strip() or None
    key = explicit_key or embedded_key
    unit_id = base_unit
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        config = _state_config(state)
        try:
            result = sk_review.converge(
                state, unit_id, config, now_local(), key=key
            )
        except sk_review.ReviewError as exc:
            die(f"{exc.check}: {exc.detail}")
        save_state(run_dir, state)
    log_line(
        run_dir,
        "review",
        f"{unit_id}: converge={str(result['converge']).lower()} "
        f"(rodada {result.get('round')} -> {result.get('next_round')}; "
        f"head {str(result.get('head_sha') or '?')[:12]}"
        + (f"; motivos {', '.join(result['reasons'])}" if result.get("reasons") else "")
        + ")",
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_review_structural_block(args) -> int:
    run_dir = resolve_run_dir(args)
    base_unit, embedded_key = _split_unit_key(args.unit)
    if not base_unit:
        die("structural-block exige --unit")
    explicit_key = str(getattr(args, "key", "") or "").strip() or None
    round_key = explicit_key or embedded_key
    unit_id = base_unit
    round_no = args.round
    if isinstance(round_no, bool) or not isinstance(round_no, int) or round_no < 1:
        die("structural-block exige --round inteiro positivo")
    payload = {}
    block_file = getattr(args, "block_file", None)
    if block_file:
        try:
            raw = Path(block_file).expanduser().read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            die(f"--block-file ilegível ou JSON inválido: {exc}")
        if not isinstance(parsed, dict):
            die("--block-file deve conter um objeto JSON")
        payload.update(parsed)
    for key, attr in (
        ("finding_id", "finding_id"),
        ("why_patch_fails", "why_patch_fails"),
        ("alternative", "alternative"),
    ):
        value = getattr(args, attr, None)
        if value is not None:
            payload[key] = value
    with notify_batch(), file_lock(run_dir):
        state = load_state(run_dir)
        config = _state_config(state)
        try:
            result = sk_review.structural_block(
                state,
                unit_id,
                config,
                round_no,
                now_local(),
                payload=payload,
                key=round_key,
            )
        except sk_review.ReviewError as exc:
            die(f"{exc.check}: {exc.detail}")
        save_state(run_dir, state)
    log_line(
        run_dir,
        "review",
        f"{unit_id}: BLOQUEIO ESTRUTURAL (B2) na rodada {round_no} "
        f"({result['mode']}; head {result['head_sha'][:12]})",
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_review_bind(args) -> int:
    run_dir = resolve_run_dir(args)
    base_unit, review_key = _split_unit_key(args.unit)
    unit_id = review_key or base_unit
    if not base_unit:
        die("review-bind exige --unit")
    with file_lock(run_dir):
        state = load_state(run_dir)
        _review_guard_running(state, "review-bind")
        try:
            result = sk_review.bind(
                state, base_unit, args.round, args.reviewer_id, now_local(), key=review_key
            )
        except sk_review.ReviewError as exc:
            die(f"{exc.check}: {exc.detail}")
        save_state(run_dir, state)
    log_line(
        run_dir,
        "review",
        f"{unit_id}: rodada {result['round']} vinculada ao revisor {result['reviewer_id']}",
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_review_complete(args) -> int:
    run_dir = resolve_run_dir(args)
    base_unit, review_key = _split_unit_key(args.unit)
    unit_id = review_key or base_unit
    if not base_unit:
        die("review-complete exige --unit")
    with file_lock(run_dir):
        state = load_state(run_dir)
        _review_guard_running(state, "review-complete")
        try:
            result = sk_review.complete(
                state,
                base_unit,
                args.round,
                args.report,
                args.result,
                now_local(),
                key=review_key,
            )
        except sk_review.ReviewError as exc:
            die(f"{exc.check}: {exc.detail}")
        save_state(run_dir, state)
    log_line(
        run_dir,
        "review",
        f"{unit_id}: rodada {result['round']} concluída como {result['result']} "
        f"(sha256 {result['report_sha256'][:12]})",
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_review_cancel(args) -> int:
    run_dir = resolve_run_dir(args)
    base_unit, review_key = _split_unit_key(args.unit)
    unit_id = review_key or base_unit
    if not base_unit:
        die("review-cancel exige --unit")
    with file_lock(run_dir):
        state = load_state(run_dir)
        _review_guard_running(state, "review-cancel")
        try:
            result = sk_review.cancel(
                state,
                base_unit,
                args.round,
                now_local(),
                key=review_key,
                reason=getattr(args, "reason", None),
            )
        except sk_review.ReviewError as exc:
            die(f"{exc.check}: {exc.detail}")
        save_state(run_dir, state)
    log_line(
        run_dir,
        "review",
        f"{unit_id}: rodada {result['round']} cancelada "
        f"({'consumiu' if result['consumed'] else 'devolveu'} orçamento)",
    )
    print(json.dumps(result, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sk_state.py", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="cria um novo run")
    p_init.add_argument("--root")
    p_init.add_argument("--run-id")
    p_init.add_argument("--scope", required=True)
    p_init.add_argument(
        "--kind", choices=["phase", "range", "single", "bugs"], required=True
    )
    p_init.add_argument(
        "--queue-file",
        help="JSON do envelope sk_queue.py resolve (ou formato antigo; - para stdin)",
    )
    p_init.add_argument("--canonical", required=True)
    p_init.add_argument("--worktrees-base")
    p_init.add_argument("--orchestrator-session", required=True)
    p_init.add_argument(
        "--author-confirmation",
        required=True,
        help="resposta literal do autor à confirmação do pré-voo (obrigatória)",
    )
    p_init.add_argument("--harness", choices=HARNESSES, default="opencode")
    p_init.add_argument("--model", default="opencode-go/deepseek-v4.1-flash#max")
    p_init.add_argument(
        "--effort", required=True, help="esforço efetivo da sessão do orquestrador (D6)"
    )
    p_init.add_argument(
        "--profile-file", help="JSON do perfil por papel confirmado pelo autor"
    )
    p_init.add_argument(
        "--override",
        action="append",
        metavar="role=...,model=...,effort=...[,runner=...]",
        help="override pontual de papel só neste run (repetível)",
    )
    p_init.add_argument(
        "--override-file",
        help="JSON com overrides pontuais do run (lista ou {overrides, reason})",
    )
    p_init.add_argument(
        "--override-reason",
        help="motivo do autor para o override (só neste run)",
    )
    p_init.add_argument("--origin-main")
    p_init.set_defaults(func=cmd_init)

    p_orch = sub.add_parser(
        "orchestrator",
        help="regrava harness/sessão/modelo/esforço do orquestrador efetivo (D6)",
    )
    p_orch.add_argument("--run", required=True)
    p_orch.add_argument("--harness", choices=HARNESSES, required=True)
    p_orch.add_argument("--session", required=True)
    p_orch.add_argument("--model", required=True)
    p_orch.add_argument("--effort", required=True)
    p_orch.set_defaults(func=cmd_orchestrator)

    p_find = sub.add_parser("find", help="encontra o run ativo/último")
    p_find.add_argument("--root")
    p_find.add_argument("--repo", help="checkout canônico para localizar .skipper.toml")
    p_find.set_defaults(func=cmd_find)

    p_get = sub.add_parser("get", help="lê o estado (dot path opcional)")
    p_get.add_argument("--run", required=True)
    p_get.add_argument("path", nargs="?")
    p_get.set_defaults(func=cmd_get)

    p_set = sub.add_parser("set", help="grava no estado")
    p_set.add_argument("--run", required=True)
    p_set.add_argument("path")
    p_set.add_argument("value")
    p_set.set_defaults(func=cmd_set)

    p_push = sub.add_parser("push", help="anexa a uma lista do estado")
    p_push.add_argument("--run", required=True)
    p_push.add_argument("path")
    p_push.add_argument("value")
    p_push.set_defaults(func=cmd_push)

    p_beat = sub.add_parser("beat", help="atualiza o heartbeat")
    p_beat.add_argument("--run", required=True)
    p_beat.set_defaults(func=cmd_beat)

    p_log = sub.add_parser("log", help="anexa ao RUN_LOG.md")
    p_log.add_argument("--run", required=True)
    p_log.add_argument("--tag")
    p_log.add_argument("text")
    p_log.set_defaults(func=cmd_log)

    p_status = sub.add_parser("status", help="resumo humano do estado")
    p_status.add_argument("--run", required=True)
    p_status.set_defaults(func=cmd_status)

    p_arm = sub.add_parser(
        "arm",
        help="registra cron Claude/Muse/Antigravity ou heartbeat Codex/DSH/Antigravity já criado",
    )
    p_arm.add_argument("--run", required=True)
    arm_id = p_arm.add_mutually_exclusive_group(required=True)
    arm_id.add_argument("--cron-id")
    arm_id.add_argument("--automation-id")
    p_arm.add_argument("--session", required=True)
    p_arm.add_argument("--heartbeat-cron", help="cadência normal do heartbeat (5 campos)")
    p_arm.add_argument("--timezone", help="timezone IANA do heartbeat")
    p_arm.set_defaults(func=cmd_arm)

    p_claim = sub.add_parser(
        "claim", help="decide a retomada no disparo do cron/heartbeat"
    )
    p_claim.add_argument("--run", required=True)
    claim_id = p_claim.add_mutually_exclusive_group(required=True)
    claim_id.add_argument("--cron-id")
    claim_id.add_argument("--automation-id")
    p_claim.add_argument(
        "--quota-only", action="store_true", help="consulta cota sem reservar tentativa"
    )
    p_claim.set_defaults(func=cmd_claim)

    p_disarm = sub.add_parser("disarm", help="desarma a retomada por pedido explícito")
    p_disarm.add_argument("--run", required=True)
    p_disarm.add_argument("--reason", required=True)
    p_disarm.set_defaults(func=cmd_disarm)

    p_plan = sub.add_parser("steps-plan", help="registra plano opcional de etapas de um bug")
    p_plan.add_argument("--run", required=True)
    p_plan.add_argument("--unit", required=True)
    p_plan.add_argument("--file", required=True)
    p_plan.set_defaults(func=cmd_steps_plan)
    p_step = sub.add_parser("step", help="checkpoint sequencial ou leitura da próxima etapa")
    p_step.add_argument("--run", required=True)
    p_step.add_argument("--unit", required=True)
    p_step.add_argument("--step")
    p_step.add_argument("--action", required=True,
                        choices=["current", "start", "review", "fix", "verify", "complete"])
    p_step.add_argument("--commit")
    p_step.add_argument("--evidence")
    p_step.add_argument("--handoff")
    p_step.add_argument("--reviewer-id",
                        help="Step review: id novo do revisor daquela etapa")
    p_step.add_argument("--report",
                        help="Step review: arquivo de relatório para o SHA-256 da rodada")
    p_step.add_argument("--review-result", choices=("approved", "changes"),
                        help="Step review: resultado imutável da rodada")
    p_step.add_argument("--author-approved",
                        help="Aprovação literal do autor; libera a rodada extra quando review_extra_with_author = true")
    p_step.set_defaults(func=cmd_step)

    p_confirm = sub.add_parser(
        "confirm-resume",
        help="confirma a retomada manual do run e grava waiting_user/resume_confirm (D5)",
    )
    p_confirm.add_argument("--run", required=True)
    p_confirm.add_argument(
        "--skipper-root",
        help="raiz do clone do Skipper para o self-check (padrão: clone deste script)",
    )
    p_confirm.set_defaults(func=cmd_confirm_resume)

    p_ask = sub.add_parser(
        "ask-extra-round",
        help="abre pergunta dedicada review_extra para aprovar rodada extra (D7)",
    )
    p_ask.add_argument("--run", required=True)
    p_ask.add_argument("--unit", required=True)
    p_ask.add_argument("--step", help="etapa do bug (ou use --unit ID#ETAPA)")
    p_ask.add_argument("--round", type=int, required=True)
    p_ask.add_argument(
        "--cycle", type=int, help="ciclo de revisão (padrão: ciclo atual de state.reviews)"
    )
    p_ask.add_argument("--question", help="texto específico da pergunta ao autor")
    p_ask.set_defaults(func=cmd_ask_extra_round)

    p_fail = sub.add_parser("fail", help="registra erro operacional/gate bloqueando o avanço automático")
    p_fail.add_argument("--run", required=True)
    p_fail.add_argument("--step", required=True)
    p_fail.add_argument("--message", required=True)
    p_fail.add_argument("--unit")
    p_fail.add_argument("--evidence", help="texto ou JSON do que embasa o erro")
    p_fail.set_defaults(func=cmd_fail)

    p_wait_limit = sub.add_parser(
        "wait-limit",
        help="grava espera por limite/cota com reset e retomada automática do mesmo passo",
    )
    p_wait_limit.add_argument("--run", required=True)
    p_wait_limit.add_argument("--unit", required=True)
    p_wait_limit.add_argument("--role", required=True)
    p_wait_limit.add_argument("--provider", required=True)
    p_wait_limit.add_argument(
        "--reset-at", required=True, help="ISO-8601 com timezone do reset/retomada"
    )
    p_wait_limit.add_argument(
        "--evidence", help="arquivo ou texto/JSON da falha por limite (opcional)"
    )
    p_wait_limit.add_argument(
        "--kind", choices=sk_quota.LIMIT_KINDS,
        help="tipo do limite (padrão: infere da evidência; senão rate_limit)",
    )
    p_wait_limit.add_argument(
        "--session", help="sessão do implementador a retomar no mesmo passo (opcional)"
    )
    p_wait_limit.add_argument(
        "--max-wait-hours", type=float, default=LIMIT_MAX_WAIT_HOURS,
        help=f"teto da espera automática em horas (padrão {LIMIT_MAX_WAIT_HOURS}); acima vira pergunta ao autor",
    )
    p_wait_limit.set_defaults(func=cmd_wait_limit)

    p_resume = sub.add_parser("resume", help="retoma waiting_user/error com resposta real")
    p_resume.add_argument("--run", required=True)
    p_resume.add_argument("--answer-file", required=True)
    p_resume.add_argument(
        "--diagnosis-file",
        help="JSON {unit, cause, corrective_action, evidence}; obrigatório em error/review_limit",
    )
    p_resume.set_defaults(func=cmd_resume)

    p_rb = sub.add_parser("review-begin", help="reserva a rodada de revisão antes do revisor")
    p_rb.add_argument("--run", required=True)
    p_rb.add_argument("--unit", required=True)
    p_rb.add_argument(
        "--author-approved",
        help="aprovação literal do autor para a rodada extra além do orçamento",
    )
    p_rb.set_defaults(func=cmd_review_begin)

    p_rt = sub.add_parser(
        "review-triage",
        help="registra triagem protegida dos achados estruturados da rodada",
    )
    p_rt.add_argument("--run", required=True)
    p_rt.add_argument("--unit", required=True)
    p_rt.add_argument("--round", type=int, required=True)
    p_rt.add_argument("--findings-file", required=True)
    p_rt.set_defaults(func=cmd_review_triage)

    for name in (
        "structural-verdict",
        "review-structural-verdict",
        "arbiter-structural",
    ):
        p_sv = sub.add_parser(
            name, help="registra veredito do árbitro estrutural (LOCAL|ESTRUTURAL|AUTOR)"
        )
        p_sv.add_argument("--run", required=True)
        p_sv.add_argument("--unit", required=True)
        p_sv.add_argument("--verdict", choices=("LOCAL", "ESTRUTURAL", "AUTOR"))
        p_sv.add_argument("--key")
        p_sv.add_argument("--breaker-id")
        p_sv.add_argument(
            "--result-file", "--verdict-file", "--evidence-file", "--text-file",
            dest="result_file",
        )
        p_sv.add_argument("--diagnosis-file")
        p_sv.add_argument("--evidence")
        p_sv.set_defaults(func=cmd_review_structural_verdict)

    for name in ("converge", "review-converge"):
        p_conv = sub.add_parser(
            name, help="avalia convergência do ciclo e grava ticket protegido"
        )
        p_conv.add_argument("--run", required=True)
        p_conv.add_argument("--unit", required=True)
        p_conv.add_argument("--key")
        p_conv.set_defaults(func=cmd_review_converge)

    for name in ("structural-block", "review-structural-block", "review-b2"):
        p_sb = sub.add_parser(
            name, help="registra BLOQUEIO ESTRUTURAL (B2) do corretor com árvore limpa"
        )
        p_sb.add_argument("--run", required=True)
        p_sb.add_argument("--unit", required=True)
        p_sb.add_argument("--round", type=int, required=True)
        p_sb.add_argument("--key")
        p_sb.add_argument(
            "--block-file", "--payload-file", "--evidence-file",
            dest="block_file",
        )
        p_sb.add_argument("--finding-id")
        p_sb.add_argument("--why-patch-fails")
        p_sb.add_argument("--alternative")
        p_sb.set_defaults(func=cmd_review_structural_block)

    p_rbind = sub.add_parser("review-bind", help="vincula revisor novo à rodada reservada")
    p_rbind.add_argument("--run", required=True)
    p_rbind.add_argument("--unit", required=True)
    p_rbind.add_argument("--round", type=int, required=True)
    p_rbind.add_argument("--reviewer-id", required=True)
    p_rbind.set_defaults(func=cmd_review_bind)

    p_rdone = sub.add_parser("review-complete", help="registra relatório e resultado imutável")
    p_rdone.add_argument("--run", required=True)
    p_rdone.add_argument("--unit", required=True)
    p_rdone.add_argument("--round", type=int, required=True)
    p_rdone.add_argument("--report", required=True)
    p_rdone.add_argument("--result", choices=("approved", "changes"), required=True)
    p_rdone.set_defaults(func=cmd_review_complete)

    p_rcancel = sub.add_parser("review-cancel", help="cancela rodada reservada/vinculada")
    p_rcancel.add_argument("--run", required=True)
    p_rcancel.add_argument("--unit", required=True)
    p_rcancel.add_argument("--round", type=int, required=True)
    p_rcancel.add_argument("--reason")
    p_rcancel.set_defaults(func=cmd_review_cancel)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
