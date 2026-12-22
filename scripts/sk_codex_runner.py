#!/usr/bin/env python3
"""Papéis externos no Codex (`codex exec`): implementador, revisor e árbitro.

`run` executa uma chamada com o modelo/esforço do perfil do run, guarda eventos e resultado como
evidência e confere a transcrição real em `$CODEX_HOME/sessions`. `--role` escolhe o papel:

- `implementer`, `implementer_risk`, `implementer_fallback`: o Codex roda com todas as permissões
  dele (sem sandbox nem aprovações próprias) DENTRO do `sandbox-exec` da skill, o mesmo cercado de
  arquivos do implementador OpenCode. Sem `sandbox-exec` não há execução. `--session` continua a
  sessão numa rodada de correção.
- `reviewer`, `reviewer_risk` (default): somente leitura, com `--review-round`; exige
  rodada reservada em `state["reviews"]` (`sk_state review-begin`) e aprovação derivada de
  `delivery.review_budget`/`review_extra_with_author` (o `--final-review` Android segue no
  `sk_delivery`).
- `arbiter`, `arbiter_risk`: somente leitura, com `--call <rótulo>`; sem `--run`, `--model`/`--effort`/`--out-dir`
  explícitos atendem o pré-voo, antes do `init`.

`verify` repete a conferência, `probe` valida a cadeia antes do `init`. O registro dos agentes
ativos é o mesmo do runner OpenCode (`sk_opencode_runner.py status`). Cota bloqueada (mais de 90%
de uso em qualquer janela) não inicia chamada. Somente biblioteca padrão; o Codex CLI é externo.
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
from pathlib import Path

import sk_claude_profile
import sk_codex_profile
import sk_config
import sk_handoff
import sk_opencode_runner as oc
import sk_profiles
import sk_preamble
from sk_opencode_runner import Usage, git, now, terminate

ROLE = "reviewer_risk"
ARBITER = "arbiter"
IMPLEMENTER_ROLES = ("implementer", "implementer_risk", "implementer_fallback")
ROLES = (*IMPLEMENTER_ROLES, *oc.REVIEW_ROLES, *oc.ARBITER_ROLES)
CALL_LABEL = re.compile(r"[a-z0-9-]{1,32}")
SESSION_ID = re.compile(r"[0-9a-f-]{36}")
RUNNER = "codex"
MODEL_ID = re.compile(r"[A-Za-z0-9_.-]+")
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
ORIGINATOR = "codex_exec"
SAFE_ENV = (*oc.SAFE_ENV, "CODEX_HOME")
FULL_ACCESS = "danger-full-access"
# O que, dentro de $CODEX_HOME, o implementador não pode alterar: valeria nas próximas sessões do
# autor, já fora do sandbox.
PROTECTED_FILES = ("config.toml", "hooks.json", "AGENTS.md", "AGENTS.override.md", "keybindings.json")
PROTECTED_DIRS = ("rules", "skills", "plugins", "hooks", "prompts", "automations", "packages", "vendor_imports")
# O orquestrador publica; o implementador não. Sem lista de comandos como no OpenCode, o push é
# barrado pela configuração do Git no ambiente: sem credencial, sem SSH e com a URL de push inválida.
GIT_NO_PUSH = (
    ("credential.helper", ""),
    ("url.file:///dev/null/.pushInsteadOf", "https://"),
    ("url.file:///dev/null/.pushInsteadOf", "ssh://"),
    ("url.file:///dev/null/.pushInsteadOf", "git@"),
)

def nfc(value):
    return unicodedata.normalize("NFC", str(value))


# ---------------------------------------------------------------- perfil


def expected_for_run(run, role):
    """Papel do perfil gravado no estado, aceitando qualquer harness (claude/codex/opencode/dsh/muse)."""
    try:
        state = json.loads((Path(run) / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Usage(f"perfil do run ilegível: {exc}")
    if state.get("profile") is None:
        try:
            return sk_claude_profile.expected_for(role, run)
        except (KeyError, LookupError, OSError, ValueError) as exc:
            raise Usage(f"perfil do run ilegível: {exc}")
    try:
        return sk_profiles.state_role_spec(state, role)
    except (KeyError, ValueError) as exc:
        raise Usage(f"perfil do run ilegível: {exc}")


def arbiter_expected(run, role=ARBITER):
    if role not in oc.ARBITER_ROLES:
        raise Usage("papel informado não é árbitro")
    spec = expected_for_run(run, role)
    if spec.get("runner") != RUNNER:
        raise Usage("o árbitro deste run não usa o runner Codex")
    return spec


def check_model(model, effort):
    if not MODEL_ID.fullmatch(str(model or "")) or effort not in EFFORTS:
        raise Usage(f"modelo Codex sem provider (ex.: gpt-6.1-sol) e esforço em {', '.join(EFFORTS)}")


def resolve_profile(args):
    role = getattr(args, "role", ROLE)
    if bool(args.run) == bool(args.model):
        raise Usage("informe --run (perfil confirmado do run) ou --model (explícito), não os dois")
    if args.run:
        unit = getattr(args, "unit", None)
        if unit:
            try:
                state = json.loads((Path(args.run) / "state.json").read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise Usage(f"perfil do run ilegível: {exc}") from exc
            profile = state.get("profile") if isinstance(state, dict) else None
            if isinstance(profile, dict):
                roles = profile.get("roles") if isinstance(profile.get("roles"), dict) else {}
                if (
                    profile.get("harness") in ("dsh", "muse", "antigravity")
                    and "orchestrator_risk" in roles
                ):
                    try:
                        selection = sk_codex_profile.selected_roles(args.run, unit)
                    except (KeyError, LookupError, OSError, ValueError, TypeError) as exc:
                        raise Usage(f"perfil do run ilegível: {exc}") from exc
                    key = (
                        "review_role" if role in oc.REVIEW_ROLES
                        else "arbiter_role" if role in oc.ARBITER_ROLES
                        else "implementation_role"
                    )
                    if key in selection and role != selection[key]:
                        raise Usage(
                            f"{unit}: papel esperado é {selection[key]}, recebido {role}"
                        )
        expected = expected_for_run(args.run, role)
        if expected.get("runner") != RUNNER:
            raise Usage(f"o papel {role} deste run não usa o runner Codex")
        model, effort = expected.get("model") or "", expected.get("effort") or ""
    else:
        model, effort = args.model, args.effort or ""
    check_model(model, effort)
    return model, effort


# ---------------------------------------------------------------- contexto


class Context:
    """Worktree, ambiente limpo e argumentos do `codex exec`.

    Revisor e árbitro: sandbox somente leitura do próprio Codex. Implementador (`write`): Codex sem
    sandbox próprio, que não alcança o Simulador, confinado por fora pelo `sandbox-exec` da skill."""

    def __init__(self, worktree, write=False, rw=(), ro=(), extra_env=(), state_root=None):
        self.worktree = Path(os.path.realpath(worktree))
        if not self.worktree.is_dir():
            raise Usage("worktree inexistente")
        self.executable = shutil.which("codex")
        if not self.executable:
            raise Usage("codex não encontrado no PATH")
        self.write = write
        self.state_root = state_root
        self.scratch = self.profile = None
        if not write and (rw or ro or extra_env):
            raise Usage("--allow-rw, --allow-ro e --env são só do implementador")
        self.config = oc.adapter_config(self.worktree)
        combined_env = list(dict.fromkeys(
            [*extra_env, *self.config["sandbox"].get("env", [])]
        ))
        for name in combined_env:
            if not oc.ENV_NAME.fullmatch(name) or oc.SECRET_NAME.search(name):
                raise Usage(f"variável de ambiente recusada: {name}")
        self.env = {key: os.environ[key] for key in (*SAFE_ENV, *combined_env) if key in os.environ}
        self.env["PWD"] = str(self.worktree)
        if write:
            active_env = [
                name for name in combined_env if name in extra_env or name in os.environ
            ]
            self.confine(rw, ro, active_env)

    def confine(self, rw, ro, extra_env):
        if sys.platform != "darwin" or not shutil.which("sandbox-exec"):
            raise Usage("sem sandbox-exec: o implementador Codex não roda sem confinamento")
        oc.validate_android_cache(self.worktree, rw, extra_env)
        common = Path(git(self.worktree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        codex_home = Path(os.path.realpath(sk_codex_profile.sessions_root())).parent
        # O Codex lê a config de projeto do checkout principal mesmo rodando numa worktree.
        project = [p for p in (common.parent / ".codex/config.toml", common.parent / ".codex/hooks.json")
                   if p.exists()]
        profile = oc.sandbox_profile(
            self.worktree, common, rw, [*ro, *project], agent_dirs=[codex_home],
            state_root=self.state_root, config=self.config,
        )
        protected = [f"(literal {oc.sbpl(codex_home / name)})" for name in PROTECTED_FILES]
        protected += [f"(subpath {oc.sbpl(codex_home / name)})" for name in PROTECTED_DIRS]
        profile += "(deny file-write* " + " ".join(protected) + ")\n"
        self.scratch = Path(tempfile.mkdtemp(prefix="skipper-codex-"))
        self.profile = self.scratch / "profile.sb"
        self.profile.write_text(profile, encoding="utf-8")
        self.profile.chmod(0o600)
        # Macros do Swift rodam sob sandbox-exec próprio, e o macOS recusa sandbox aninhado.
        xcconfig = self.scratch / "sandbox.xcconfig"
        xcconfig.write_text(oc.XCCONFIG, encoding="utf-8")
        self.env.update(XCODE_XCCONFIG_FILE=str(xcconfig), GIT_TERMINAL_PROMPT="0",
                        GIT_SSH_COMMAND="/usr/bin/false", GIT_CONFIG_COUNT=str(len(GIT_NO_PUSH)))
        for index, (key, value) in enumerate(GIT_NO_PUSH):
            self.env[f"GIT_CONFIG_KEY_{index}"] = key
            self.env[f"GIT_CONFIG_VALUE_{index}"] = value

    def exec_args(self, model, effort, last_message, session=None):
        # Sem config do usuário (MCPs, plugins, hooks, regras) e sem busca web em qualquer papel.
        common = [
            "--json", "--strict-config", "--ignore-user-config", "--ignore-rules", "-m", model,
            "-c", f'model_reasoning_effort="{effort}"',
            "-c", 'approval_policy="never"',
            "-c", 'web_search="disabled"',
        ]
        if not self.write:
            return [self.executable, "exec", *common, "-s", "read-only", "-C", str(self.worktree),
                    "-o", str(last_message), "-"]
        common += [
            # Os comandos do modelo herdam o ambiente já limpo, inclusive o bloqueio de push.
            "-c", 'shell_environment_policy.inherit="all"',
            "-c", "shell_environment_policy.ignore_default_excludes=true",
            "--dangerously-bypass-approvals-and-sandbox",
            "-o", str(last_message),
        ]
        # `exec resume` não aceita -C: o diretório é o cwd do processo.
        tail = (["resume", *common, session, "-"] if session
                else [*common, "-C", str(self.worktree), "-"])
        return ["sandbox-exec", "-f", str(self.profile), self.executable, "exec", *tail]

    def close(self):
        if self.scratch:
            shutil.rmtree(self.scratch, ignore_errors=True)

    def capture(self, args, timeout=60):
        result = subprocess.run(
            [self.executable, *args], cwd=self.worktree, env=self.env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout,
        )
        return result.returncode, result.stdout, result.stderr


def sessions_root():
    return sk_codex_profile.sessions_root()


def worktree_snapshot(worktree):
    # -uall lista cada arquivo não rastreado; a revisão exige worktree limpa, então qualquer linha é mudança.
    return git(worktree, "rev-parse", "HEAD"), git(worktree, "status", "--porcelain", "-uall")


# ---------------------------------------------------------------- verificação


def check_transcript(path, model, effort, worktree, sandbox="read-only"):
    meta, turns = None, []
    with Path(path).open(encoding="utf-8") as stream:
        for line in stream:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            payload = entry.get("payload") or {}
            if entry.get("type") == "session_meta" and meta is None:
                meta = payload
            elif entry.get("type") == "turn_context":
                turns.append(payload)
    worktree = nfc(os.path.realpath(worktree))
    observed = {
        "models": sorted({str(t.get("model")) for t in turns}),
        "efforts": sorted({str(t.get("effort")) for t in turns}),
        "sandboxes": sorted({str((t.get("sandbox_policy") or {}).get("type")) for t in turns}),
        "approvals": sorted({str(t.get("approval_policy")) for t in turns}),
        "directories": sorted({str(t.get("cwd")) for t in turns}),
        "originator": (meta or {}).get("originator"),
    }
    reasons = []
    if meta is None:
        reasons.append("transcrição sem session_meta")
    elif observed["originator"] != ORIGINATOR:
        reasons.append(f"origem {observed['originator']!r}, esperada {ORIGINATOR}")
    if not turns:
        reasons.append("transcrição sem turn_context")
    else:
        for key, want in (("models", model), ("efforts", effort), ("sandboxes", sandbox),
                          ("approvals", "never")):
            if observed[key] != [want]:
                reasons.append(f"{key} observado {observed[key]}, esperado {want}")
        if any(nfc(os.path.realpath(d)) != worktree for d in observed["directories"]):
            reasons.append(f"diretório {observed['directories']}, esperado a worktree")
    return {
        "match": not reasons,
        "reasons": reasons,
        "session": (meta or {}).get("id"),
        "turns": len(turns),
        "observed": observed,
        "expected": {"model": model, "effort": effort, "sandbox": sandbox,
                     "approval": "never", "directory": worktree},
        "transcript": str(path),
    }


def verify_session(session, model, effort, worktree, root=None, sandbox="read-only"):
    try:
        path, _ = sk_codex_profile.find_transcript(root or sessions_root(), session=session)
        return check_transcript(path, model, effort, worktree, sandbox)
    except (LookupError, OSError, ValueError) as exc:
        return {"match": False, "reasons": [f"transcrição indisponível: {exc}"], "session": session}


# ---------------------------------------------------------------- execução


def absorb(line, result):
    try:
        event = json.loads(line)
    except ValueError:
        return
    if not isinstance(event, dict):
        return
    kind = event.get("type")
    if kind == "turn.completed":
        result["turn_completed"] = True
    if kind == "thread.started" and not result["session"]:
        result["session"] = event.get("thread_id")
    elif kind == "item.completed":
        item = event.get("item") or {}
        if item.get("type") == "agent_message":
            result["final_text"] = str(item.get("text") or "")[: oc.FINAL_TEXT_LIMIT]
    elif kind in ("error", "turn.failed"):
        error = event.get("error") if kind == "turn.failed" else event
        message = (error or {}).get("message") if isinstance(error, dict) else error
        entry = {"type": kind, "message": str(message)[:500], "source": "provider"}
        if isinstance(error, dict):
            for key in (
                "code", "status", "resets_at", "resetsAt", "reset_at", "resetAt",
                "retry_after", "retryAfter",
            ):
                if key in error:
                    entry[key] = error[key]
        result["errors"].append(entry)


def execute(ctx, model, effort, prompt, out_dir, label, run=None, unit=None,
            timeout_s=10800, idle_s=1800, review_round=None, role=ROLE, call=None,
            author_approval=None, final_review=None, session=None, require_delivery=False):
    out_dir.mkdir(parents=True, exist_ok=True)
    label = f"{label}-final-{final_review['review_id']}" if final_review else label
    stem = f"{label}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    events_path = out_dir / f"{stem}.events.jsonl"
    stderr_path = out_dir / f"{stem}.stderr.log"
    last_path = out_dir / f"{stem}.last.md"
    result_path = out_dir / f"{stem}.result.json"
    prompt_path = out_dir / f"{stem}.prompt.md"
    prompt_path.write_text(prompt, encoding="utf-8")
    # Dentro do sandbox o Codex não escreve no diretório do run: a resposta final sai pelo scratch.
    reply_path = ctx.scratch / "last.md" if ctx.write else last_path
    if ctx.write:
        reply_path.unlink(missing_ok=True)
    sandbox = FULL_ACCESS if ctx.write else "read-only"
    result = {
        "schema": 1, "label": label, "unit": unit, "runner": RUNNER, "model": model,
        "effort": effort, "role": role, "review_round": review_round, "call": call,
        "worktree": str(ctx.worktree),
        "sandbox": "sandbox-exec da skill (codex sem sandbox próprio)" if ctx.write else "codex read-only",
        "started_at": now(),
        "events": str(events_path), "stderr": str(stderr_path), "session": session,
        "final_text": "", "errors": [], "turn_completed": False,
    }
    if final_review:
        result["delivery"] = final_review
    if author_approval:
        result["author_approval"] = author_approval
    tracked = bool(run and unit)

    def record(**fields):
        if author_approval:
            fields["author_approval"] = author_approval
        oc.write_record(run, unit, role=role, review_round=review_round, call=final_review["review_id"] if final_review else call, **fields)

    before = worktree_snapshot(ctx.worktree)
    branch_before = git(ctx.worktree, "branch", "--show-current")
    if final_review:
        result["git_before"] = {"head": before[0], "branch": git(ctx.worktree, "branch", "--show-current"),
                                "dirty_files": len(before[1].splitlines())}
    if tracked:
        record(pid=os.getpid(), status="running", runner=RUNNER, started_at=result["started_at"],
               worktree=str(ctx.worktree), model=model, variant=effort, session=session,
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
                ctx.exec_args(model, effort, reply_path, session), cwd=ctx.worktree, env=ctx.env,
                stdin=stdin, stdout=subprocess.PIPE, stderr=errors, bufsize=0,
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
    if ctx.write and reply_path.is_file():
        shutil.copyfile(reply_path, last_path)
    if last_path.is_file():
        text = last_path.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            result["final_text"] = text[: oc.FINAL_TEXT_LIMIT]
    after = worktree_snapshot(ctx.worktree)
    branch = git(ctx.worktree, "branch", "--show-current")
    dirty = [l for l in after[1].splitlines() if l]
    if not ctx.write and after != before:
        result["errors"].append({"type": "worktree", "message": "a worktree mudou durante a revisão"})
    if ctx.write and branch != branch_before:
        result["errors"].append({"type": "branch", "message": f"a branch mudou de {branch_before} para {branch}"})
    if ctx.write and subprocess.run(["git", "-C", str(ctx.worktree), "merge-base", "--is-ancestor",
                                     before[0], after[0]], capture_output=True).returncode:
        result["errors"].append({"type": "history", "message": f"o commit inicial {before[0]} saiu do histórico"})
    if status == "completed" and not (result["turn_completed"] and result["final_text"].strip()):
        result["errors"].append({"type": "incomplete", "message": "turno sem conclusão ou sem resposta final"})
    if status == "completed" and (code != 0 or result["errors"]):
        status = "failed"
    if status == "completed" and require_delivery:
        result["delivery"] = oc.check_delivery(result["final_text"], dirty)
        if not result["delivery"]["complete"]:
            status = "incomplete"
    result.update(status=status, exit_code=code, ended_at=now(),
                  duration_s=round(time.monotonic() - started))
    result["limit"] = (
        oc.limit_of_errors(
            [
                entry
                for entry in result["errors"]
                if isinstance(entry, dict) and entry.get("source") == "provider"
            ],
            stderr_path,
            RUNNER,
        )
        if result["status"] != "completed"
        else None
    )
    result["verification"] = (
        verify_session(result["session"], model, effort, ctx.worktree, sandbox=sandbox)
        if result["session"] else {"match": False, "reasons": ["nenhum evento com sessão"]}
    )
    result["git"] = {"head": after[0], "branch": branch, "dirty_files": len(dirty),
                     "dirty_paths": dirty[:50]}
    result["result_file"] = str(result_path)
    result_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    oc.register_final_result(run, unit, final_review, result)
    if tracked:
        fields = {"status": result["status"], "ended_at": result["ended_at"],
                  "session": result["session"], "verified": result["verification"].get("match")}
        if ctx.write:
            fields.update(dirty_files=len(dirty), delivery=result.get("delivery"))
        record(**fields)
    return result


# ---------------------------------------------------------------- comandos


def quota_block(args):
    """Cota do Codex sem run (pré-voo e probe): resultado de pausa, ou o guard com avisos."""
    import sk_quota

    rows, warnings = sk_quota.collect(args.out_dir or args.worktree, "codex",
                                      {"orchestrator": {"cwd": str(args.worktree)}}, time.time())
    return sk_quota.evaluate({}, rows, warnings)


def make_context(args):
    state_root = (
        oc.resolved_state_root(args.worktree, getattr(args, "run", None))
        if args.role in IMPLEMENTER_ROLES
        else None
    )
    return Context(args.worktree, args.role in IMPLEMENTER_ROLES, args.allow_rw, args.allow_ro,
                   args.env, state_root=state_root)


def cmd_run(args):
    arbiter = args.role in oc.ARBITER_ROLES
    implementer = args.role in IMPLEMENTER_ROLES
    review = args.role in oc.REVIEW_ROLES
    oc.validate_final_mode(args, review)
    if args.session and not implementer:
        raise Usage("--session é só do implementador; revisão e árbitro usam sessão nova")
    if args.session and not SESSION_ID.fullmatch(args.session):
        raise Usage("--session exige o UUID devolvido pelo runner")
    if arbiter:
        if args.review_round is not None:
            raise Usage("--review-round é do revisor; o árbitro usa --call")
        if not args.call or not CALL_LABEL.fullmatch(args.call):
            raise Usage("o árbitro exige --call com rótulo [a-z0-9-]{1,32} (ex.: triagem-r1)")
    else:
        if args.call is not None:
            raise Usage("--call é só do árbitro")
        if review and args.review_round is None and not args.final_review:
            raise Usage("a revisão exige --review-round (orçamento do adaptador)")
        if implementer and args.review_round is not None:
            raise Usage("--review-round só é usado pelo revisor")
    config = oc.adapter_config(args.worktree)
    if args.final_review:
        approval = oc.check_delivery_approval(args.correction_round, args.author_approved)
    else:
        approval = oc.check_author_approval(
            args.review_round, args.author_approved, config
        )
    if args.unit is None:
        # Pré-voo (template 4.3): árbitro sem run nem unidade, em checkout de leitura.
        if not (arbiter and not args.run):
            raise Usage("--unit é obrigatório (só o árbitro do pré-voo, sem --run, dispensa)")
    elif not oc.UNIT_ID.fullmatch(args.unit):
        raise Usage("unidade inválida")
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    if not prompt.strip():
        raise Usage("prompt vazio")
    if not (args.run or args.out_dir or args.dry_run):
        raise Usage("informe --run ou --out-dir para guardar a evidência")
    model, effort = resolve_profile(args)
    branch = git(args.worktree, "branch", "--show-current")
    if (args.unit or implementer) and (
        not branch or sk_config.is_main_branch(branch, config)
    ):
        raise Usage(f"worktree em {branch or 'HEAD destacado'}: o papel só trabalha em branch de escopo")
    # O implementador pode retomar trabalho incompleto; a revisão é do que foi commitado.
    if not implementer and worktree_snapshot(args.worktree)[1]:
        raise Usage("worktree com alterações não commitadas: a revisão é do que foi commitado")
    if args.run:
        mode = ("arbiter" if arbiter else "write" if implementer
                else "final" if args.final_review else "round")
        previous = oc.active_conflict(args.run, args.unit, mode)
        if previous:
            raise Usage(f"agente de {args.unit} já está ativo (pid {previous['pid']}); aguarde ou use status")
        previous = oc.read_record(
            oc.record_path(args.run, args.unit, args.role, args.review_round, args.call))
        if not implementer and not args.final_review and previous and previous.get("status") == "completed":
            raise Usage("esta rodada já tem resultado; reconcilie-o antes de criar outra revisão"
                        if not arbiter else
                        "esta chamada do árbitro já tem resultado; reconcilie-o antes de repetir o rótulo")
    quota = None
    if not args.dry_run:
        if args.run:
            import sk_quota

            quota = sk_quota.check(args.run)
        else:
            quota = quota_block(args)
        if quota["action"] != "continue":
            return {"status": "quota_paused" if quota["action"] == "wait" else "run_stopped",
                    "quota": quota}
    ctx = make_context(args)
    try:
        if review and not args.final_review and args.run:
            oc.require_review_reservation(
                args.run,
                args.unit,
                args.review_round,
                runner="codex",
                mark=not args.dry_run,
            )
        if args.dry_run:
            return {"dry_run": True,
                    "argv": ctx.exec_args(model, effort, "<last-message>", args.session),
                    "stdin": f"<prompt de {len(prompt)} caracteres>", "cwd": str(ctx.worktree),
                    "env": sorted(ctx.env),
                    "sandbox_profile": ctx.profile.read_text() if ctx.profile else None}
        if arbiter:
            label = "-".join(part for part in (args.role, args.unit, args.call) if part)
        elif review:
            label = f"{args.role}-{args.unit}-r{args.review_round}"
        else:
            label = f"{args.role}-{args.unit}"
        ticket = oc.final_review_ticket(args)
        prompt = oc.final_prompt(ticket, prompt)
        preamble = sk_preamble.build(ctx.config, args.role, RUNNER, model)
        prompt = preamble.rstrip() + "\n\n---\n\n" + prompt
        result = execute(
            ctx, model, effort, prompt, oc.out_dir_for(args), label,
            args.run, args.unit, int(args.timeout_minutes * 60), int(args.idle_minutes * 60),
            review_round=args.review_round, role=args.role, call=args.call,
            author_approval=approval, final_review=ticket, session=args.session,
            require_delivery=implementer,
        )
        if quota is not None:
            result["quota"] = quota
        return result
    finally:
        ctx.close()


def cmd_verify(args):
    model, effort = resolve_profile(args)
    return verify_session(args.session, model, effort, os.path.realpath(args.worktree),
                          sandbox=FULL_ACCESS if args.role in IMPLEMENTER_ROLES else "read-only")


def cmd_probe(args):
    model, effort = resolve_profile(args)
    quota = quota_block(args)
    if quota["action"] == "wait":
        return {"ok": False, "status": "quota_paused", "quota": quota}
    checks = []

    def check(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        return ok

    ctx = make_context(args)
    code, out, _ = ctx.capture(["--version"])
    check("codex", code == 0, out.strip())
    code, out, err = ctx.capture(["login", "status"])
    check("login", code == 0, (out or err).strip().splitlines()[0] if (out or err).strip() else "")
    out_dir = oc.out_dir_for(args)
    if ctx.write:
        check("sandbox", True, "sandbox-exec da skill; Codex com todas as permissões dentro dele")
    limit = None
    if all(item["ok"] for item in checks):
        result = execute(ctx, model, effort, oc.PROBE_PROMPT, out_dir, "probe")
        limit = result.get("limit")
        failed = result["errors"][0] if result["errors"] else None
        check("modelo responde", result["status"] == "completed" and bool(result["final_text"].strip()),
              f"{failed['type']}: {failed['message']}" if failed else result["final_text"][:40])
        check("sessão confere", result["verification"]["match"],
              "; ".join(result["verification"]["reasons"]))
    ctx.close()
    return {"ok": all(item["ok"] for item in checks), "quota": quota,
            "limit": limit, "model": model, "effort": effort,
            "out_dir": str(out_dir), "checks": checks}


def parser():
    top = argparse.ArgumentParser(description=__doc__)
    sub = top.add_subparsers(dest="command", required=True)
    for name, handler in (("run", cmd_run), ("verify", cmd_verify), ("probe", cmd_probe)):
        p = sub.add_parser(name)
        p.set_defaults(handler=handler)
        p.add_argument("--run", help="Diretório do run: usa o perfil confirmado do papel (--role)")
        p.add_argument("--role", choices=ROLES, default=ROLE,
                       help="Papel do perfil (default: reviewer_risk)")
        p.add_argument("--model", help="Modelo Codex explícito (sem --run), ex.: gpt-6.1-sol")
        p.add_argument("--effort", help="Esforço do modelo explícito")
        p.add_argument("--worktree", required=True)
        if name != "verify":
            for flag, text_help in (("--allow-rw", "Caminho extra de leitura e escrita (implementador)"),
                                    ("--allow-ro", "Caminho extra só de leitura (implementador)"),
                                    ("--env", "Variável de ambiente extra (implementador)")):
                p.add_argument(flag, action="append", default=[], help=text_help)
        if name == "verify":
            p.add_argument("--session", required=True)
        if name == "probe":
            p.add_argument("--out-dir")
        if name == "run":
            p.add_argument("--unit", help="US-NNN/BUG-NNN; o árbitro do pré-voo (sem --run) dispensa")
            p.add_argument("--review-round", type=int, help="revisor")
            p.add_argument("--session", help="Implementador: continua esta sessão (correção)")
            p.add_argument("--final-review", action="store_true")
            p.add_argument("--correction-round", type=int, choices=range(2, 10), metavar="{2..9}")
            p.add_argument("--author-approved",
                           help="Texto literal da aprovação do autor; rodada extra (ou rodada 3 do final-review Android)")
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
    except (Usage, OSError, subprocess.SubprocessError, sk_handoff.HandoffError) as exc:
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
