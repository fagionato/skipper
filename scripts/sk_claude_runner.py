#!/usr/bin/env python3
"""Árbitro externo no Claude (harness OpenCode) pelo CLI `claude -p`.

`run` executa uma chamada somente leitura com o modelo/esforço do perfil do run, guarda eventos e
resultado como evidência, prepara um pacote de leitura (diff/log/status da unidade) e confere a
transcrição real em `~/.claude/projects`. `verify` repete a conferência, `probe` valida a cadeia antes
do `init`. Sem `--run`, `--model`/`--effort`/`--out-dir` explícitos atendem o pré-voo. O registro dos
agentes ativos é o mesmo dos runners OpenCode/Codex (`sk_opencode_runner.py status`).
Somente biblioteca padrão; o Claude Code CLI é externo, roda com `--restricted`, sem MCP, sem settings
do usuário e com as ferramentas de escrita explicitamente negadas.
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
import time
import unicodedata
import uuid
from pathlib import Path

import sk_config
import sk_opencode_runner as oc
from sk_opencode_runner import Usage, alive, git, now, terminate

ARBITER = "arbiter"
ARBITER_RISK = "arbiter_risk"
# O papel no registro é sempre o árbitro; o risco escolhe a entrada do perfil (matriz de
# harness-opencode.md § OpenCode — perfil default).
ROLES = (ARBITER,)
RISK_ROLES = {"normal": ARBITER, "high": ARBITER_RISK}
CALL_LABEL = re.compile(r"[a-z0-9-]{1,32}")
RUNNER = "claude"
# ID canônico do modelo no CLI (`--model claude-sonnet-5-5`); sem provider, como no runner Codex.
MODEL_ID = re.compile(r"claude-[A-Za-z0-9.-]+")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# `--restricted` remove o shell e confina os arquivos à worktree, mas deixa Edit/Write/NotebookEdit
# registrados: a lista abaixo é o que garante o somente-leitura de fato.
DENY_TOOLS = (
    "Write",
    "Edit",
    "NotebookEdit",
    "Bash",
    "WebFetch",
    "WebSearch",
    "Task",
    "Skill",
    "CronCreate",
    "CronDelete",
    "CronList",
    "ScheduleWakeup",
    "PushNotification",
    "SendMessage",
    "EnterWorktree",
    "ExitWorktree",
    "DesignSync",
    "ListAgents",
    "TaskStop",
    "ToolSearch",
    "ReportFindings",
)
ALLOW_TOOLS = ("Glob", "Grep", "Read")
MATERIAL_LIMIT = 400_000
SAFE_ENV = (*oc.SAFE_ENV, "CLAUDE_CONFIG_DIR")


def nfc(value):
    return unicodedata.normalize("NFC", str(value))


# ---------------------------------------------------------------- perfil


def arbiter_expected(run, risk):
    # O árbitro pelo runner Claude é do harness OpenCode; sk_claude_profile só lê perfis Claude Code.
    try:
        state = json.loads((Path(run) / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Usage(f"perfil do run ilegível: {exc}")
    profile = state.get("profile") or {}
    role = RISK_ROLES[risk]
    spec = (profile.get("roles") or {}).get(role)
    if profile.get("harness") != "opencode" or not isinstance(spec, dict):
        raise Usage(f"o runner Claude atende o árbitro só em run OpenCode com {role} no perfil")
    if spec.get("runner") != RUNNER:
        raise Usage(f"o papel {role} deste run não usa o runner Claude")
    return spec


def check_model(model, effort):
    if not MODEL_ID.fullmatch(str(model or "")) or effort not in EFFORTS:
        raise Usage(f"modelo Claude sem provider (ex.: claude-sonnet-5-5) e esforço em {', '.join(EFFORTS)}")


def resolve_profile(args):
    if bool(args.run) == bool(args.model):
        raise Usage("informe --run (perfil confirmado do run) ou --model (explícito), não os dois")
    if args.run:
        expected = arbiter_expected(args.run, args.risk)
        model, effort = expected.get("model") or "", expected.get("effort") or ""
    else:
        model, effort = args.model, args.effort or ""
    check_model(model, effort)
    return model, effort


# ---------------------------------------------------------------- contexto


class Context:
    """Worktree, ambiente limpo e argumentos fixos do `claude -p` somente leitura."""

    def __init__(self, worktree):
        self.worktree = Path(os.path.realpath(worktree))
        if not self.worktree.is_dir():
            raise Usage("worktree inexistente")
        self.executable = shutil.which("claude")
        if not self.executable:
            raise Usage("claude não encontrado no PATH")
        self.env = {key: os.environ[key] for key in SAFE_ENV if key in os.environ}
        self.env["PWD"] = str(self.worktree)

    def exec_args(self, model, effort, session, material):
        # -p: sem interação. `--restricted` remove o shell e confina a leitura à worktree; sem settings
        # do usuário (hooks, plugins) e sem MCP; `--allowedTools`/`--disallowedTools` fecham o resto.
        return [
            self.executable, "-p", "--output-format", "stream-json", "--verbose",
            "--model", model, "--effort", effort, "--session-id", session,
            "--setting-sources", "", "--strict-mcp-config", "--restricted",
            "--allowedTools", ",".join(ALLOW_TOOLS),
            "--disallowedTools", ",".join(DENY_TOOLS),
            "--add-dir", str(material),
        ]

    def capture(self, args, timeout=120):
        result = subprocess.run(
            [self.executable, *args], cwd=self.worktree, env=self.env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
        )
        return result.returncode, result.stdout, result.stderr


def projects_root():
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"


def worktree_snapshot(worktree):
    # -uall lista cada arquivo não rastreado; a revisão exige worktree limpa, então qualquer linha é mudança.
    return git(worktree, "rev-parse", "HEAD"), git(worktree, "status", "--porcelain", "-uall")


def calm(call, *args):
    result = subprocess.run(["git", "-C", str(call), *args], capture_output=True, text=True)
    return result.stdout if result.returncode == 0 else ""


# ---------------------------------------------------------------- material de leitura


def material_bundle(worktree, out_dir, stem):
    """Pacote somente-leitura do git: o CLI roda sem shell, então o árbitro lê o diff daqui."""
    directory = out_dir / f"{stem}.material"
    directory.mkdir(parents=True, exist_ok=True)
    main = sk_config.main_branch(oc.adapter_config(worktree))
    origin_main = f"origin/{main}"
    sources = {
        "diff": (("diff", f"{origin_main}...HEAD"), ("diff", "HEAD")),
        "log": (("log", "--oneline", f"{origin_main}..HEAD"), ("log", "--oneline", "-20")),
        "stat": (("diff", "--stat", f"{origin_main}...HEAD"), ("diff", "--stat", "HEAD")),
        "status": (("status", "--short"),),
    }
    written = {}
    for name, commands in sources.items():
        # Worktree sem um `origin/<main>` utilizável: mostra o HEAD para não entregar material vazio.
        text = next((text for text in (calm(worktree, *command) for command in commands) if text), "")
        if len(text) > MATERIAL_LIMIT:
            text = text[:MATERIAL_LIMIT] + "\n\n[truncado pelo runner no limite de material]\n"
        path = directory / f"{name}.txt"
        path.write_text(text, encoding="utf-8")
        written[name] = path
    return directory, written, main


def material_section(written, main_branch="main"):
    origin_main = f"origin/{main_branch}"
    return (
        "\n\n## Material somente-leitura preparado pelo runner\n\n"
        "Esta chamada roda sem shell (Bash indisponível): use Read/Glob/Grep. O material abaixo foi\n"
        "gerado pelo runner a partir da worktree e pode ser lido nos caminhos absolutos:\n\n"
        f"- Diff da unidade (`git diff {origin_main}...HEAD`): `{written['diff']}`\n"
        f"- Commits (`git log --oneline {origin_main}..HEAD`): `{written['log']}`\n"
        f"- Resumo (`git diff --stat {origin_main}...HEAD`): `{written['stat']}`\n"
        f"- Status (`git status --short`): `{written['status']}`\n"
    )


# ---------------------------------------------------------------- verificação


def find_transcript(session, root=None):
    found = sorted((root or projects_root()).glob(f"*/{session}.jsonl"))
    if len(found) != 1:
        raise LookupError("transcrição ausente ou ambígua")
    return found[0]


def check_transcript(path, model, effort, worktree):
    models, efforts, directories = set(), set(), set()
    session = None
    turns = 0
    with Path(path).open(encoding="utf-8") as stream:
        for line in stream:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            session = session or entry.get("sessionId")
            if entry.get("type") != "assistant":
                continue
            message = entry.get("message")
            if not isinstance(message, dict) or message.get("model") == "<synthetic>":
                continue
            turns += 1
            if message.get("model"):
                models.add(str(message["model"]))
            if entry.get("effort"):
                efforts.add(str(entry["effort"]))
            if entry.get("cwd"):
                directories.add(str(entry["cwd"]))
    worktree = nfc(os.path.realpath(worktree))
    observed = {
        "models": sorted(models),
        "efforts": sorted(efforts),
        "directories": sorted(directories),
    }
    reasons = []
    if not turns:
        reasons.append("transcrição sem resposta do modelo")
    else:
        for key, want in (("models", model), ("efforts", effort)):
            if observed[key] != [want]:
                reasons.append(f"{key} observado {observed[key]}, esperado {want}")
        if any(nfc(os.path.realpath(d)) != worktree for d in observed["directories"]):
            reasons.append(f"diretório {observed['directories']}, esperado a worktree")
    return {
        "match": not reasons,
        "reasons": reasons,
        "session": session,
        "turns": turns,
        "observed": observed,
        "expected": {"model": model, "effort": effort, "directory": worktree},
        "transcript": str(path),
    }


def verify_session(session, model, effort, worktree, root=None):
    try:
        path = find_transcript(session, root)
        return check_transcript(path, model, effort, worktree)
    except (LookupError, OSError, ValueError) as exc:
        return {"match": False, "reasons": [f"transcrição indisponível: {exc}"], "session": session}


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
    kind = event.get("type")
    if kind == "system":
        result["session"] = result["session"] or event.get("session_id")
        if event.get("subtype") == "init" and not result.get("init"):
            result["init"] = {
                key: event.get(key) for key in ("model", "cwd", "permissionMode") if event.get(key)
            }
        # Eventos seguintes de `system` (ex.: thinking_tokens) não trazem ferramentas: só o init vale.
        if "tools" in event:
            result["tools"] = sorted(event.get("tools") or [])
        if "mcp_servers" in event:
            result["mcp_servers"] = [str(name) for name in event.get("mcp_servers") or []]
    elif kind == "result":
        result["session"] = result["session"] or event.get("session_id")
        result["result_seen"] = True
        result["final_text"] = str(event.get("result") or "")[: oc.FINAL_TEXT_LIMIT]
        result["is_error"] = bool(event.get("is_error"))
        result["terminal_reason"] = event.get("terminal_reason")
        result["model_usage"] = sorted((event.get("modelUsage") or {}).keys())
        result["cost_usd"] = event.get("total_cost_usd")
        denials = event.get("permission_denials") or []
        result["permission_denials"] = [
            str(item.get("tool_name") if isinstance(item, dict) else item) for item in denials
        ]
        if result["is_error"] or result["terminal_reason"] not in (None, "completed"):
            result["errors"].append({
                "type": "result",
                "message": f"{result['terminal_reason'] or 'erro'}: {result['final_text'][:300]}",
            })
        terminal = str(result["terminal_reason"] or "").strip().lower()
        if result["is_error"] and terminal not in LOCAL_TERMINAL_REASONS:
            # Result de erro de API/provedor: o campo `result` traz a mensagem do provedor.
            result.setdefault("_provider_error_texts", []).append(result["final_text"])
    elif kind == "error":
        error = event.get("error")
        message = error.get("message") if isinstance(error, dict) else (
            event.get("message") or error
        )
        result["errors"].append({"type": "error", "message": str(message or "")[:500]})
        result.setdefault("_provider_error_texts", []).append(
            error if isinstance(error, (dict, list)) else str(message or "")
        )


def read_stderr(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read(200_000)
    except OSError:
        return ""


def limit_of(result, stderr_path):
    texts = list(result.get("_provider_error_texts") or [])
    stderr = read_stderr(stderr_path)
    if stderr.strip():
        texts.append(stderr)
    if not texts:
        return None
    try:
        import sk_quota

        return sk_quota.classify_limit(texts, provider=RUNNER)
    except Exception:
        return None


def execute(ctx, model, effort, prompt, out_dir, label, run=None, unit=None,
            timeout_s=10800, idle_s=1800, call=None, risk="normal", profile_role=ARBITER):
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{label}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    events_path = out_dir / f"{stem}.events.jsonl"
    stderr_path = out_dir / f"{stem}.stderr.log"
    last_path = out_dir / f"{stem}.last.md"
    result_path = out_dir / f"{stem}.result.json"
    prompt_path = out_dir / f"{stem}.prompt.md"
    material_dir, written, main_branch = material_bundle(ctx.worktree, out_dir, stem)
    full_prompt = prompt.rstrip() + material_section(written, main_branch)
    prompt_path.write_text(full_prompt, encoding="utf-8")
    session = str(uuid.uuid4())
    result = {
        "schema": 1, "label": label, "unit": unit, "runner": RUNNER, "model": model,
        "effort": effort, "role": ARBITER, "profile_role": profile_role, "risk": risk,
        "call": call, "worktree": str(ctx.worktree),
        "sandbox": "claude restricted", "started_at": now(), "events": str(events_path),
        "stderr": str(stderr_path), "session": None, "final_text": "", "errors": [],
        "result_seen": False, "is_error": None, "terminal_reason": None,
        "permission_denials": [], "material": str(material_dir),
    }
    tracked = bool(run and unit)

    def record(**fields):
        oc.write_record(run, unit, role=ARBITER, call=call, **fields)

    before = worktree_snapshot(ctx.worktree)
    if tracked:
        record(pid=os.getpid(), status="running", runner=RUNNER, started_at=result["started_at"],
               worktree=str(ctx.worktree), model=model, variant=effort, session=None,
               risk=risk, profile_role=profile_role,
               events=str(events_path), result=str(result_path),
               last_event_at=result["started_at"])
    interrupted = []
    previous = {sig: signal.signal(sig, lambda *_: interrupted.append(True))
                for sig in (signal.SIGTERM, signal.SIGINT)}
    started = time.monotonic()
    status, buffer = "completed", b""
    with events_path.open("wb") as events, stderr_path.open("wb") as errors, \
            prompt_path.open("rb") as stdin:
        try:
            proc = subprocess.Popen(
                ctx.exec_args(model, effort, session, material_dir), cwd=ctx.worktree,
                env=ctx.env, stdin=stdin, stdout=subprocess.PIPE, stderr=errors, bufsize=0,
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
    if result["final_text"].strip():
        last_path.write_text(result["final_text"] + "\n", encoding="utf-8")
    after = worktree_snapshot(ctx.worktree)
    if after != before:
        result["errors"].append({"type": "worktree", "message": "a worktree mudou durante a chamada"})
    if result["permission_denials"]:
        result["errors"].append({
            "type": "tools",
            "message": "ferramenta negada durante a chamada: "
                       + ", ".join(result["permission_denials"]),
        })
    if status == "completed" and not (result["result_seen"] and result["final_text"].strip()):
        result["errors"].append({"type": "incomplete", "message": "turno sem conclusão ou sem resposta final"})
    if status == "completed" and (code != 0 or result["errors"]):
        status = "failed"
    result.update(status=status, exit_code=code, ended_at=now(),
                  duration_s=round(time.monotonic() - started))
    limit = limit_of(result, stderr_path) if result["status"] != "completed" else None
    result.pop("_provider_error_texts", None)
    result["limit"] = limit
    result["verification"] = (
        verify_session(result["session"], model, effort, ctx.worktree)
        if result["session"] else {"match": False, "reasons": ["nenhum evento com sessão"]}
    )
    result["git"] = {"head": after[0], "branch": git(ctx.worktree, "branch", "--show-current"),
                     "dirty_files": len([l for l in after[1].splitlines() if l])}
    result["result_file"] = str(result_path)
    result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if tracked:
        record(status=status, ended_at=result["ended_at"], session=result["session"],
               verified=result["verification"].get("match"))
    return result


# ---------------------------------------------------------------- comandos


def cmd_run(args):
    if args.role != ARBITER:
        raise Usage("o runner Claude atende só o árbitro")
    if args.review_round is not None or args.author_approved:
        raise Usage("--review-round/--author-approved são do reviewer_risk; o árbitro usa --call")
    if not args.call or not CALL_LABEL.fullmatch(args.call):
        raise Usage("o árbitro exige --call com rótulo [a-z0-9-]{1,32} (ex.: triagem-r1)")
    if args.unit is None:
        # Pré-voo (template 4.3): árbitro sem run nem unidade, em checkout de leitura.
        if args.run:
            raise Usage("--unit é obrigatório (só o árbitro do pré-voo, sem --run, dispensa)")
    elif not oc.UNIT_ID.fullmatch(args.unit):
        raise Usage("unidade inválida")
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    if not prompt.strip():
        raise Usage("prompt vazio")
    if not (args.run or args.out_dir or args.dry_run):
        raise Usage("informe --run ou --out-dir para guardar a evidência")
    model, effort = resolve_profile(args)
    config = oc.adapter_config(args.worktree)
    branch = git(args.worktree, "branch", "--show-current")
    if args.unit and (not branch or sk_config.is_main_branch(branch, config)):
        raise Usage(f"worktree em {branch or 'HEAD destacado'}: a revisão é da branch de escopo")
    if worktree_snapshot(args.worktree)[1]:
        raise Usage("worktree com alterações não commitadas: a revisão é do que foi commitado")
    if args.run:
        previous = oc.active_conflict(args.run, args.unit, "arbiter", alive_fn=alive)
        if previous:
            raise Usage(f"agente de {args.unit} já está ativo (pid {previous['pid']}); aguarde ou use status")
        previous = oc.read_record(oc.record_path(args.run, args.unit, role=ARBITER, call=args.call))
        if previous and previous.get("status") == "completed":
            raise Usage("esta chamada do árbitro já tem resultado; reconcilie-o antes de repetir o rótulo")
    quota = None
    if args.run and not args.dry_run:
        import sk_quota

        quota = sk_quota.check(args.run)
        if quota["action"] != "continue":
            return {"status": "quota_paused" if quota["action"] == "wait" else "run_stopped",
                    "quota": quota}
    ctx = Context(args.worktree)
    if args.dry_run:
        out_dir = oc.out_dir_for(args)
        return {"dry_run": True, "argv": ctx.exec_args(model, effort, "<session>", out_dir),
                "stdin": f"<prompt de {len(prompt)} caracteres>", "cwd": str(ctx.worktree),
                "env": sorted(ctx.env)}
    label = "-".join(part for part in (ARBITER, args.unit, args.call) if part)
    result = execute(
        ctx, model, effort, prompt, oc.out_dir_for(args), label, args.run, args.unit,
        int(args.timeout_minutes * 60), int(args.idle_minutes * 60), call=args.call,
        risk=args.risk, profile_role=RISK_ROLES[args.risk],
    )
    if quota is not None:
        result["quota"] = quota
    return result


def cmd_verify(args):
    model, effort = resolve_profile(args)
    return verify_session(args.session, model, effort, os.path.realpath(args.worktree))


def cmd_probe(args):
    model, effort = resolve_profile(args)
    import sk_quota

    rows, warnings = sk_quota.collect(args.out_dir or args.worktree, "claude",
                                      {"orchestrator": {"cwd": str(args.worktree)}}, time.time())
    quota = sk_quota.evaluate({}, rows, warnings)
    if quota["action"] == "wait":
        return {"ok": False, "status": "quota_paused", "quota": quota}
    checks = []

    def check(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        return ok

    ctx = Context(args.worktree)
    code, out, _ = ctx.capture(["--version"])
    check("claude", code == 0, out.strip())
    out_dir = oc.out_dir_for(args)
    limit = None
    if all(item["ok"] for item in checks):
        result = execute(ctx, model, effort, oc.PROBE_PROMPT, out_dir, "probe")
        limit = result.get("limit")
        failed = result["errors"][0] if result["errors"] else None
        check("modelo responde", result["status"] == "completed" and bool(result["final_text"].strip()),
              f"{failed['type']}: {failed['message']}" if failed else result["final_text"][:40])
        check("ferramentas somente leitura",
              result["tools"] == sorted(ALLOW_TOOLS) and not result["mcp_servers"],
              f"tools={result['tools']} mcp={result['mcp_servers']}")
        check("sessão confere", result["verification"]["match"],
              "; ".join(result["verification"]["reasons"]))
    return {"ok": all(item["ok"] for item in checks), "quota": quota,
            "limit": limit, "model": model, "effort": effort,
            "out_dir": str(out_dir), "checks": checks}


def parser():
    top = argparse.ArgumentParser(description=__doc__)
    sub = top.add_subparsers(dest="command", required=True)
    for name, handler in (("run", cmd_run), ("verify", cmd_verify), ("probe", cmd_probe)):
        p = sub.add_parser(name)
        p.set_defaults(handler=handler)
        p.add_argument("--role", choices=ROLES, default=ARBITER,
                       help="papel do perfil (arbiter; arbiter_risk com --risk high)")
        p.add_argument("--risk", choices=tuple(RISK_ROLES), default="normal",
                       help="risco da unidade: normal usa arbiter, high usa arbiter_risk")
        p.add_argument("--run", help="Diretório do run: usa o perfil confirmado do papel")
        p.add_argument("--model", help="Modelo Claude explícito (sem --run), ex.: claude-sonnet-5-5")
        p.add_argument("--effort", help="Esforço do modelo explícito")
        p.add_argument("--worktree", required=True)
        if name == "verify":
            p.add_argument("--session", required=True)
        if name == "probe":
            p.add_argument("--out-dir")
        if name == "run":
            p.add_argument("--unit", help="US-NNN/BUG-NNN; o árbitro do pré-voo (sem --run) dispensa")
            p.add_argument("--review-round", type=int, help="não usado: rejeitado (papel do revisor)")
            p.add_argument("--author-approved", help="não usado: rejeitado (papel do revisor)")
            p.add_argument("--call", help="Rótulo da chamada do árbitro: [a-z0-9-]{1,32}")
            p.add_argument("--prompt-file", required=True)
            p.add_argument("--out-dir")
            p.add_argument("--timeout-minutes", type=float, default=180)
            p.add_argument("--idle-minutes", type=float, default=30)
            p.add_argument("--dry-run", action="store_true")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = args.handler(args)
    except (Usage, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("status") == "quota_paused":
        return 10
    if result.get("status") == "run_stopped":
        return 20
    if result.get("dry_run"):
        return 0
    if args.command != "verify" and result.get("limit"):
        return 4
    ok = (result.get("ok") if args.command == "probe"
          else result.get("match") if args.command == "verify"
          else result["status"] == "completed" and result["verification"]["match"])
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
