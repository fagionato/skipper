#!/usr/bin/env python3
"""Agentes externos do Skipper no Muse Code (harness Codex ou Claude Code, papel com `runner: muse`).

`run` lança `muse exec` headless confinado ao workspace da unidade, com modelo/esforço do papel
no perfil confirmado (`muse-ember-1.1` com `high` ou `max`, os dois aceitos pelo catálogo/probe),
guarda eventos e resultado como evidência e confere a sessão real exportada (`muse export`):
modelo, sessão, effort observado e workspace. O revisor roda somente leitura
(`--disable-write --disable-shell`); o sandbox interno do Muse fica sempre ativo — nenhum modo de
desligar aprovação/sandbox além de `--approval-mode never` é aceito aqui. `verify` repete a
conferência, `probe` valida a cadeia antes do `init`, `status` mostra agentes Muse ainda ativos.
Somente biblioteca padrão; o Muse Code CLI é externo. Papéis: implementador/correção
(`implementer`/`implementer_risk`, com entrega) e revisor somente leitura
(`reviewer`/`reviewer_risk`, sessão nova por rodada via `--review-round`).
"""

import argparse
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from pathlib import Path

import sk_codex_profile
import sk_config
import sk_handoff
import sk_opencode_runner as oc
import sk_preamble
import sk_profiles
from sk_opencode_runner import Usage, alive, git, now, terminate

RUNNER = "muse"
MODEL = "muse-ember-1.1"
EFFORT = "high"
EFFORTS = ("high", "max")
IMPLEMENTER_ROLES = ("implementer", "implementer_risk")
REVIEW_ROLES = ("reviewer", "reviewer_risk")
EXTERNAL_ROLES = (*IMPLEMENTER_ROLES, *REVIEW_ROLES)
READ_ONLY_ROLES = REVIEW_ROLES
# Os papéis externos que o Codex e o Claude Code podem delegar ao Muse; o validador
# de sk_state.py espelha a regra.
CODEX_MUSE_ROLES = ("implementer", "implementer_risk", "reviewer", "reviewer_risk")
PROBE_PROMPT = "Responda apenas com a palavra OK. Não use ferramentas."
UUID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
DEFAULT_MAX_STEPS = 100


def nfc(value):
    return unicodedata.normalize("NFC", str(value))


# ---------------------------------------------------------------- perfil


def check_model(model, effort):
    if model != MODEL or effort not in EFFORTS:
        raise Usage(
            f"runner Muse executa só {MODEL} com esforço em {', '.join(EFFORTS)} "
            "(comando headless validado); ajuste o perfil do papel"
        )


def resolve_profile(args):
    """Modelo/esforço do papel: do perfil confirmado do run (Codex/Claude) ou explícitos."""
    if bool(args.run) == bool(args.model):
        raise Usage(
            "informe --run (perfil confirmado do run) ou --model (explícito), não os dois"
        )
    if args.run:
        role = getattr(args, "role", "implementer")
        try:
            state = json.loads(
                (Path(args.run) / "state.json").read_text(encoding="utf-8")
            )
            profile = state.get("profile") or {}
            harness = (state.get("orchestrator") or {}).get("harness")
            if (
                profile.get("harness") not in ("codex", "claude")
                or harness != profile.get("harness")
            ):
                raise LookupError(
                    "o runner Muse atende só run dos harnesses Codex e Claude Code"
                )
            roles = profile.get("roles") or {}
            if (
                harness == "codex"
                and getattr(args, "unit", None)
                and "orchestrator_risk" in roles
            ):
                selection = sk_codex_profile.selected_roles(args.run, args.unit)
                key = (
                    "review_role" if role in REVIEW_ROLES else "implementation_role"
                )
                if role != selection[key]:
                    raise LookupError(
                        f"{args.unit}: papel esperado é {selection[key]}, recebido {role}"
                    )
            expected = sk_profiles.state_role_spec(state, role)
        except (KeyError, LookupError, OSError, ValueError, TypeError) as exc:
            raise Usage(f"perfil do run ilegível: {exc}") from exc
        if expected.get("runner") != RUNNER:
            raise Usage("o perfil deste papel não usa o runner Muse")
        model, effort = expected.get("model") or "", expected.get("effort") or ""
    else:
        model = args.model
        effort = args.effort or EFFORT
    check_model(model, effort)
    return model, effort


# ---------------------------------------------------------------- contexto


class Context:
    """Worktree, ambiente limpo e o argv fixo do `muse exec` headless."""

    def __init__(self, worktree):
        self.worktree = Path(os.path.realpath(worktree))
        if not self.worktree.is_dir():
            raise Usage("worktree inexistente")
        self.executable = shutil.which("muse")
        if not self.executable:
            raise Usage("muse não encontrado no PATH")
        self.env = {
            key: os.environ[key] for key in oc.SAFE_ENV if key in os.environ
        }
        # O store de sessões fica onde o orquestrador lê (sk_metrics.muse_home); sem repassar,
        # um MUSE_HOME customizado divergiria entre o filho e a conferência/métricas.
        if os.environ.get("MUSE_HOME"):
            self.env["MUSE_HOME"] = os.environ["MUSE_HOME"]
        self.env["PWD"] = str(self.worktree)

    def exec_args(
        self, model, effort, prompt_path, session, max_steps, read_only=False
    ):
        # Comando headless validado, exatamente nesta ordem; `--json`/`--session-id`/
        # `--max-model-steps` só coletam evidência e impõem o limite de passos. O sandbox
        # interno é o default do Muse: nada de --yolo/--disable-sandbox/--trust-workspace.
        args = [
            self.executable,
            "exec",
            "--model",
            model,
            "--reasoning-effort",
            effort,
            "--approval-mode",
            "never",
            "--workspace",
            str(self.worktree),
            "--prompt-file",
            str(prompt_path),
            "--json",
            "--session-id",
            session,
            "--max-model-steps",
            str(max_steps),
        ]
        if read_only:
            args += ["--disable-write", "--disable-shell"]
        return args

    def capture(self, args, timeout=180):
        result = subprocess.run(
            [self.executable, *args],
            cwd=self.worktree,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result.returncode, result.stdout, result.stderr


def worktree_snapshot(worktree):
    return git(worktree, "rev-parse", "HEAD"), git(
        worktree, "status", "--porcelain", "-uall"
    )


# ---------------------------------------------------------------- verificação


# Subárvores que descrevem agentes auxiliares do Muse (não a sessão lançada): o modelo/esforço
# delas não é o da execução e não entra na conferência.
EXPORT_SKIP_KEYS = frozenset({"reminder_roster"})


def _collect_export_values(node, models, workspaces, efforts):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in EXPORT_SKIP_KEYS:
                continue
            if (
                key in ("model", "model_id", "modelId")
                and isinstance(value, str)
                and value
                and value != "same-as-main"
            ):
                models.add(value)
            elif key in ("effort", "reasoning_effort") and isinstance(value, str):
                efforts.add(value)
            elif (
                key in ("workspace", "workspace_root", "cwd")
                and isinstance(value, str)
                and value.startswith("/")
            ):
                workspaces.add(value)
            _collect_export_values(value, models, workspaces, efforts)
    elif isinstance(node, list):
        for item in node:
            _collect_export_values(item, models, workspaces, efforts)


def check_export(data, session, model, effort, worktree):
    models, efforts, workspaces = set(), set(), set()
    _collect_export_values(data, models, workspaces, efforts)
    steps = None
    sessions = data.get("sessions") if isinstance(data, dict) else None
    if isinstance(sessions, list):
        ids = [s.get("session_id") for s in sessions if isinstance(s, dict)]
        counts = [
            s["step_count"]
            for s in sessions
            if isinstance(s, dict) and isinstance(s.get("step_count"), int)
        ]
        steps = sum(counts) if counts else None
    else:
        ids = []
    worktree = nfc(os.path.realpath(worktree))
    observed_workspaces = sorted(workspaces)
    reasons = []
    if ids and session not in ids:
        reasons.append(f"sessão exportada {ids}, esperada {session}")
    if not models:
        reasons.append("exportação sem modelo observado")
    elif models != {model}:
        reasons.append(f"modelo observado {sorted(models)}, esperado {model}")
    # Esforço só cobra quando a exportação o expõe: nem toda forma de export traz o campo.
    if efforts and efforts != {effort}:
        reasons.append(f"esforço observado {sorted(efforts)}, esperado {effort}")
    if not observed_workspaces:
        reasons.append("exportação sem workspace observado")
    elif any(
        nfc(os.path.realpath(item)) != worktree for item in observed_workspaces
    ):
        reasons.append(
            f"workspace observado {observed_workspaces}, esperado {worktree}"
        )
    return {
        "match": not reasons,
        "reasons": reasons,
        "session": session,
        "observed": {
            "models": sorted(models),
            "efforts": sorted(efforts),
            "workspaces": observed_workspaces,
            "steps": steps,
        },
        "expected": {"model": model, "effort": effort, "directory": worktree},
    }


def verify_session(session, model, effort, worktree, out_dir=None):
    if not UUID_RE.fullmatch(session or ""):
        return {
            "match": False,
            "reasons": ["sessão Muse inválida (UUID esperado)"],
            "session": session,
        }
    tmp = None
    try:
        if out_dir is None:
            fd, name = tempfile.mkstemp(prefix="skipper-muse-export-", suffix=".json")
            os.close(fd)
            tmp = Path(name)
        else:
            out_dir.mkdir(parents=True, exist_ok=True)
            tmp = out_dir / f"export-{session}.json"
        executable = shutil.which("muse")
        if not executable:
            raise Usage("muse não encontrado no PATH")
        result = subprocess.run(
            [executable, "export", "--session", session, "--out", str(tmp)],
            cwd=worktree,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode:
            raise Usage(
                f"export saiu com {result.returncode}: {result.stderr.strip()[:200]}"
            )
        data = json.loads(tmp.read_text(encoding="utf-8"))
        checked = check_export(data, session, model, effort, worktree)
        checked["export"] = str(tmp)
        return checked
    except (Usage, OSError, ValueError) as exc:
        return {
            "match": False,
            "reasons": [f"exportação indisponível: {exc}"],
            "session": session,
        }
    finally:
        if tmp is not None and out_dir is None:
            tmp.unlink(missing_ok=True)


# ---------------------------------------------------------------- execução

LOCAL_TERMINAL_REASONS = {
    "max_turns", "max_steps", "max_budget", "max_tokens", "budget_exceeded",
    "interrupted", "cancelled", "canceled", "stopped", "aborted", "timeout",
}


def absorb(line, result):
    try:
        event = json.loads(line)
    except ValueError:
        return
    if not isinstance(event, dict):
        return
    result["events_seen"] += 1
    for key in ("session_id", "sessionID", "sessionId"):
        if event.get(key) and not result["session"]:
            result["session"] = str(event[key])
    if event.get("payload_type") == "run.terminal.completed" and isinstance(
        event.get("payload"), dict
    ):
        # Stream com envelope (Muse 1.5+): o fim do run vem em `run.terminal.completed`,
        # com `terminal` (completed/failed/...) e o texto final em `payload.text`.
        payload = event["payload"]
        result["result_seen"] = True
        text = payload.get("text")
        if isinstance(text, str) and text.strip():
            result["final_text"] = text[: oc.FINAL_TEXT_LIMIT]
        terminal = payload.get("terminal")
        if terminal != "completed":
            reason = payload.get("reason")
            result["is_error"] = True
            result["errors"].append(
                {
                    "type": "result",
                    "message": f"{terminal or 'erro'}: "
                    f"{str(reason or 'falha')[:300]}",
                }
            )
            if reason is not None:
                reason_text = str(reason)
                if reason_text.strip().lower() not in LOCAL_TERMINAL_REASONS:
                    result.setdefault("_provider_error_texts", []).append(
                        reason_text[: oc.FINAL_TEXT_LIMIT]
                    )
        else:
            result["is_error"] = False
    elif event.get("type") == "result":
        result["result_seen"] = True
        result["is_error"] = bool(event.get("is_error"))
        text = event.get("result")
        if isinstance(text, str) and text.strip():
            result["final_text"] = text[: oc.FINAL_TEXT_LIMIT]
        if result["is_error"] or event.get("terminal_reason") not in (
            None,
            "completed",
        ):
            result["errors"].append(
                {
                    "type": "result",
                    "message": f"{event.get('terminal_reason') or 'erro'}: "
                    f"{str(text or '')[:300]}",
                }
            )
        terminal = str(event.get("terminal_reason") or "").strip().lower()
        if result["is_error"] and terminal not in LOCAL_TERMINAL_REASONS:
            result.setdefault("_provider_error_texts", []).append(
                str(text or "")[: oc.FINAL_TEXT_LIMIT]
            )
    elif event.get("type") == "error":
        error = event.get("error") or {}
        message = error.get("message") if isinstance(error, dict) else str(error)
        entry = {"type": "error", "message": str(message or "")[:500]}
        if isinstance(error, dict):
            for key in (
                "code", "status", "resets_at", "resetsAt", "reset_at", "resetAt",
                "retry_after", "retryAfter",
            ):
                if key in error:
                    entry[key] = error[key]
        result["errors"].append(entry)
        result.setdefault("_provider_error_texts", []).append(
            error if isinstance(error, (dict, list)) else str(message or "")
        )
    else:
        # Formas alternativas do `--json`: o texto final pode vir como `text`/`result` no topo
        # ou como conteúdo de `message`/`content`. Sem um tipo de conclusão conhecido, quem
        # marca o fim é o exit 0 do processo (conferido em `execute`).
        text = _event_text(event)
        if text:
            if isinstance(event.get("result"), str):
                result["result_seen"] = True
            result["final_text"] = text[: oc.FINAL_TEXT_LIMIT]


def _event_text(event):
    for key in ("text", "result", "content"):
        if isinstance(event.get(key), str) and event[key].strip():
            return event[key]
    message = event.get("message")
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            parts = [
                part["text"]
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            ]
            joined = "".join(parts)
            if joined.strip():
                return joined
    return ""


def execute(
    ctx,
    model,
    effort,
    prompt,
    out_dir,
    label,
    role="implementer",
    run=None,
    unit=None,
    timeout_s=10800,
    idle_s=1800,
    max_steps=DEFAULT_MAX_STEPS,
    review_round=None,
    author_approval=None,
    require_delivery=True,
):
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{label}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    events_path = out_dir / f"{stem}.events.jsonl"
    stderr_path = out_dir / f"{stem}.stderr.log"
    result_path = out_dir / f"{stem}.result.json"
    prompt_path = out_dir / f"{stem}.prompt.md"
    prompt_path.write_text(prompt.rstrip() + "\n", encoding="utf-8")
    session = str(uuid.uuid4())
    read_only = role in READ_ONLY_ROLES
    result = {
        "schema": 1,
        "label": label,
        "unit": unit,
        "runner": RUNNER,
        "model": model,
        "effort": effort,
        "role": role,
        "review_round": review_round,
        "worktree": str(ctx.worktree),
        "workspace": str(ctx.worktree),
        "sandbox": "muse interno (managed)",
        "read_only": read_only,
        "max_steps": max_steps,
        "started_at": now(),
        "events": str(events_path),
        "stderr": str(stderr_path),
        "session": session,
        "final_text": "",
        "errors": [],
        "events_seen": 0,
        "result_seen": False,
        "is_error": None,
    }
    if author_approval:
        result["author_approval"] = author_approval
    tracked = bool(run and unit)

    def record(**fields):
        if author_approval:
            fields["author_approval"] = author_approval
        oc.write_record(
            run, unit, role=role, review_round=review_round, **fields
        )

    before = worktree_snapshot(ctx.worktree)
    if tracked:
        record(
            pid=os.getpid(),
            status="running",
            runner=RUNNER,
            started_at=result["started_at"],
            worktree=str(ctx.worktree),
            model=model,
            variant=effort,
            session=session,
            events=str(events_path),
            result=str(result_path),
            last_event_at=result["started_at"],
        )
    interrupted = []
    previous = {
        sig: signal.signal(sig, lambda *_: interrupted.append(True))
        for sig in (signal.SIGTERM, signal.SIGINT)
    }
    started = time.monotonic()
    status, buffer = "completed", b""
    argv = ctx.exec_args(
        model, effort, prompt_path, session, max_steps, read_only=read_only
    )
    result["argv"] = argv
    with events_path.open("wb") as events, stderr_path.open("wb") as errors:
        try:
            proc = subprocess.Popen(
                argv,
                cwd=ctx.worktree,
                env=ctx.env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=errors,
                bufsize=0,
                start_new_session=True,
            )
        except OSError:
            if tracked:
                record(status="failed", ended_at=now())
            raise
        selector = selectors.DefaultSelector()
        selector.register(proc.stdout, selectors.EVENT_READ)
        last_activity = last_record = time.monotonic()
        while True:
            moment = time.monotonic()
            if interrupted:
                status = "interrupted"
            elif moment - started > timeout_s:
                status = "timeout"
            elif moment - last_activity > idle_s:
                status = "stalled"
            if status != "completed":
                terminate(proc)
                break
            if selector.select(timeout=1.0):
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                last_activity = time.monotonic()
                events.write(chunk)
                events.flush()
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    absorb(line, result)
                if tracked and last_activity - last_record > 30:
                    last_record = last_activity
                    record(last_event_at=now(), session=result["session"])
            elif proc.poll() is not None:
                break
        if buffer.strip():
            absorb(buffer, result)
    selector.close()
    proc.stdout.close()
    for sig, handler in previous.items():
        signal.signal(sig, handler)
    if status == "completed":
        try:
            proc.wait(60)
        except subprocess.TimeoutExpired:
            terminate(proc)
            status = "stalled"
    code = proc.returncode
    after = worktree_snapshot(ctx.worktree)
    if read_only and after != before:
        status = "failed"
        result["errors"].append(
            {
                "type": "worktree",
                "message": "a worktree mudou durante a revisão somente leitura",
            }
        )
    if status == "completed" and not (
        result["final_text"].strip()
        and (result["result_seen"] or code == 0)
    ):
        result["errors"].append(
            {
                "type": "incomplete",
                "message": "turno sem conclusão ou sem resposta final",
            }
        )
    if status == "completed" and (code != 0 or result["errors"]):
        status = "failed"
    dirty = [l for l in after[1].splitlines() if l]
    if status == "completed" and require_delivery:
        result["delivery"] = oc.check_delivery(result["final_text"], dirty)
        if not result["delivery"]["complete"]:
            status = "incomplete"
    result.update(
        status=status,
        exit_code=code,
        ended_at=now(),
        duration_s=round(time.monotonic() - started),
    )
    provider_texts = result.pop("_provider_error_texts", [])
    result["limit"] = (
        oc.limit_of_errors(provider_texts, stderr_path, RUNNER)
        if result["status"] != "completed"
        else None
    )
    result["verification"] = verify_session(
        result["session"], model, effort, ctx.worktree, out_dir=out_dir
    )
    result["git"] = {
        "head": after[0],
        "branch": git(ctx.worktree, "branch", "--show-current"),
        "dirty_files": len(dirty),
        "dirty_paths": dirty[:50],
    }
    result["result_file"] = str(result_path)
    result_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    if tracked:
        fields = {
            "status": status,
            "ended_at": result["ended_at"],
            "session": result["session"],
            "verified": result["verification"].get("match"),
            "dirty_files": result["git"]["dirty_files"],
        }
        if result.get("delivery"):
            fields["delivery"] = result["delivery"]
        record(**fields)
    return result


# ---------------------------------------------------------------- comandos


def cmd_run(args):
    if not oc.UNIT_ID.fullmatch(args.unit):
        raise Usage("unidade inválida")
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    if not prompt.strip() or prompt.lstrip().startswith("-"):
        raise Usage("prompt vazio ou iniciado por '-' (seria lido como opção)")
    if not (args.run or args.out_dir or args.dry_run):
        raise Usage("informe --run ou --out-dir para guardar a evidência")
    review = args.role in REVIEW_ROLES
    if review and not args.review_round:
        raise Usage(
            "revisão exige --review-round e sessão nova a cada rodada; "
            "o runner Muse não aceita retomar sessão"
        )
    if not review and args.review_round is not None:
        raise Usage("--review-round só é usado pelo revisor")
    config = oc.adapter_config(args.worktree)
    approval = oc.check_author_approval(
        args.review_round, args.author_approved, config
    )
    model, effort = resolve_profile(args)
    branch = git(args.worktree, "branch", "--show-current")
    if not branch or sk_config.is_main_branch(branch, config):
        raise Usage(
            f"worktree em {branch or 'HEAD destacado'}: o papel só trabalha em branch de escopo"
        )
    if review and worktree_snapshot(args.worktree)[1]:
        raise Usage(
            "worktree com alterações não commitadas: a revisão é do que foi commitado"
        )
    if args.run:
        previous = oc.active_conflict(
            args.run, args.unit, "round" if review else "write", alive_fn=alive
        )
        if previous:
            raise Usage(
                f"agente de {args.unit} já está ativo (pid {previous['pid']}); aguarde ou use status"
            )
        previous = oc.read_record(
            oc.record_path(args.run, args.unit, args.role, args.review_round)
        )
        if review and previous and previous.get("status") == "completed":
            raise Usage(
                "esta rodada já tem resultado; reconcilie-o antes de criar outra revisão"
            )
    quota = None
    if args.run and not args.dry_run:
        import sk_quota

        quota = sk_quota.check(args.run)
        if quota["action"] != "continue":
            return {
                "status": "quota_paused" if quota["action"] == "wait" else "run_stopped",
                "quota": quota,
            }
    ctx = Context(args.worktree)
    if review and args.run:
        oc.require_review_reservation(
            args.run,
            args.unit,
            args.review_round,
            runner="muse",
            mark=not args.dry_run,
        )
    if args.dry_run:
        out_dir = oc.out_dir_for(args)
        return {
            "dry_run": True,
            "argv": ctx.exec_args(
                model,
                effort,
                out_dir / "prompt.md",
                "<session>",
                args.max_steps,
                read_only=review,
            ),
            "cwd": str(ctx.worktree),
            "env": sorted(ctx.env),
        }
    label = f"{args.role}-{args.unit}" + (
        f"-r{args.review_round}" if review else ""
    )
    preamble = sk_preamble.build(config, args.role, RUNNER, model)
    prompt = preamble.rstrip() + "\n\n---\n\n" + prompt
    result = execute(
        ctx,
        model,
        effort,
        prompt,
        oc.out_dir_for(args),
        label,
        role=args.role,
        run=args.run,
        unit=args.unit,
        timeout_s=int(args.timeout_minutes * 60),
        idle_s=int(args.idle_minutes * 60),
        max_steps=args.max_steps,
        review_round=args.review_round,
        author_approval=approval,
        require_delivery=not review,
    )
    if quota is not None:
        result["quota"] = quota
    return result


def cmd_verify(args):
    model, effort = resolve_profile(args)
    return verify_session(
        args.session, model, effort, os.path.realpath(args.worktree)
    )


def cmd_probe(args):
    model, effort = resolve_profile(args)
    import sk_quota

    rows, warnings = sk_quota.collect(
        args.out_dir or args.worktree,
        "muse",
        {"orchestrator": {"cwd": str(args.worktree)}},
        time.time(),
    )
    quota = sk_quota.evaluate({}, rows, warnings)
    if quota["action"] == "wait":
        return {"ok": False, "status": "quota_paused", "quota": quota}
    checks = []

    def check(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        return ok

    ctx = Context(args.worktree)
    code, out, _ = ctx.capture(["--version"], 60)
    check("muse", code == 0, out.strip())
    check(
        "sandbox",
        True,
        "sandbox interno do Muse ativo (sem flags de desligamento no argv)",
    )
    out_dir = oc.out_dir_for(args)
    limit = None
    if all(item["ok"] for item in checks):
        result = execute(
            ctx,
            model,
            effort,
            PROBE_PROMPT,
            out_dir,
            "probe",
            role="reviewer",
            max_steps=args.max_steps,
            require_delivery=False,
        )
        limit = result.get("limit")
        failed = result["errors"][0] if result["errors"] else None
        check(
            "modelo responde",
            result["status"] == "completed"
            and bool(result["final_text"].strip()),
            f"{failed['type']}: {failed['message']}" if failed else result["final_text"][:40],
        )
        check(
            "sessão confere",
            result["verification"]["match"],
            "; ".join(result["verification"]["reasons"]),
        )
    return {
        "ok": all(item["ok"] for item in checks),
        "quota": quota,
        "limit": limit,
        "model": model,
        "effort": effort,
        "out_dir": str(out_dir),
        "checks": checks,
    }


def cmd_status(args):
    groups = {"active": [], "finished": [], "lost": []}
    directory = Path(args.run) / "external-agents"
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        record = oc.read_record(path)
        if record is None or record.get("runner") != RUNNER:
            continue
        if record.get("status") != "running":
            groups["finished"].append(record)
        elif alive(record.get("pid", 0)):
            groups["active"].append(record)
        else:
            record["status"] = "lost"
            groups["lost"].append(record)
    return groups


def parser():
    top = argparse.ArgumentParser(description=__doc__)
    sub = top.add_subparsers(dest="command", required=True)
    for name, handler in (
        ("run", cmd_run),
        ("verify", cmd_verify),
        ("probe", cmd_probe),
        ("status", cmd_status),
    ):
        p = sub.add_parser(name)
        p.set_defaults(handler=handler)
        if name == "status":
            p.add_argument("--run", required=True)
            continue
        p.add_argument(
            "--run", help="Diretório do run: usa o perfil confirmado do papel"
        )
        p.add_argument("--role", choices=EXTERNAL_ROLES, default="implementer")
        p.add_argument("--model", help=f"Modelo explícito (sem --run); exige {MODEL}")
        p.add_argument(
            "--effort",
            help=f"Esforço explícito; exige um de {', '.join(EFFORTS)} (padrão {EFFORT})",
        )
        p.add_argument("--worktree", required=True)
        if name == "verify":
            p.add_argument("--session", required=True)
        if name == "probe":
            p.add_argument("--out-dir")
            p.add_argument(
                "--max-steps", type=int, default=DEFAULT_MAX_STEPS,
                help="Limite de passos do modelo na sonda",
            )
        if name == "run":
            p.add_argument("--review-round", type=int)
            p.add_argument(
                "--author-approved",
                help="Texto literal da aprovação do autor; exclusivo da rodada 3",
            )
            p.add_argument("--unit", required=True)
            p.add_argument("--prompt-file", required=True)
            p.add_argument("--out-dir")
            p.add_argument("--timeout-minutes", type=float, default=180)
            p.add_argument("--idle-minutes", type=float, default=30)
            p.add_argument(
                "--max-steps",
                type=int,
                default=DEFAULT_MAX_STEPS,
                help="Limite de passos do modelo (--max-model-steps do Muse)",
            )
            p.add_argument("--dry-run", action="store_true")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = args.handler(args)
    except (Usage, OSError, subprocess.SubprocessError, sk_handoff.HandoffError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("status") == "quota_paused":
        return 10
    if result.get("status") == "run_stopped":
        return 20
    if args.command == "status" or result.get("dry_run"):
        return 0
    if args.command != "verify" and result.get("limit"):
        return 4
    ok = (
        result.get("ok")
        if args.command == "probe"
        else result.get("match")
        if args.command == "verify"
        else result["status"] == "completed" and result["verification"]["match"]
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
