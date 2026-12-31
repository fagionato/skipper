#!/usr/bin/env python3
"""Agentes externos do Skipper no DSH headless (`dsh --profile headless`), papel com
`runner: dsh` no perfil.

`run` lança `dsh --profile headless --json ... -` na worktree da unidade, alimentando o prompt
pelo stdin, e guarda o stream de eventos (`.events.jsonl`), o texto do evento `final` (`.md`) e
uma evidência JSON com `sessionId`, status, modelo/esforço pedidos, argv sem o prompt, git
antes/depois, consumo agregado (parser de `sk_metrics`) e problemas. Implementador/corretor roda
em `--permission-mode workspace-write`; `--session-id` continua a sessão do implementador numa
correção. Revisor e árbitro rodam em `--permission-mode read-only`, sempre em sessão nova
(`--session-id` é recusado), e a execução **falha** se HEAD, branch ou arquivos sujos da worktree
mudarem. No modo `workspace-write`, `--add-dir` recebe automaticamente o `git-common-dir`; nos papéis
somente leitura nenhum `--add-dir` é passado (e `--add-dir` explícito é recusado). `--patch` é
obrigatório no `run` e no `probe` com modelo/esforço (o DSH headless só aplica modelo/esforço
pelo overlay). `--delivery-file` gera o JSON de resultado aceito por `review-final --finish`
(revisão final Android), como no runner Antigravity. `probe` confere o `dsh` instalado e uma
execução mínima.

Limites conhecidos (ver `references/runner-dsh.md`): o DSH headless não recebe modelo/esforço
por flag; quem aplica o modelo real é o overlay `--patch` passado como parâmetro/config, e a
verificação registra o modelo/esforço **pedidos** + evento `final` concluído (`match` só é
verdadeiro com overlay aplicado). Não há guarda de cota. Somente biblioteca padrão.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import sk_metrics
import sk_models
import sk_profiles
import sk_state
from sk_opencode_runner import Usage, git, now

RUNNER = "dsh"
EFFORTS = sk_state.DSH_EFFORTS
EXTERNAL_ROLES = (
    "implementer",
    "implementer_risk",
    "implementer_fallback",
    "reviewer",
    "reviewer_risk",
    "arbiter",
    "arbiter_risk",
)
IMPLEMENTER_ROLES = ("implementer", "implementer_risk", "implementer_fallback")
READ_ONLY_ROLES = ("reviewer", "reviewer_risk", "arbiter", "arbiter_risk")
WRITE_MODE = "workspace-write"
READ_MODE = "read-only"
PROBE_PROMPT = "Responda apenas com a palavra OK. Não use ferramentas."


def dsh_bin():
    found = os.environ.get("SKIPPER_DSH") or shutil.which("dsh")
    if not found or not Path(found).is_file():
        raise Usage("DSH CLI (`dsh`) não encontrado no PATH nem em SKIPPER_DSH")
    return found


def check_model(model, effort):
    if not sk_state.DSH_MODEL.fullmatch(model or ""):
        raise Usage(
            f"modelo inválido para o DSH: {model!r} "
            "(use provider/model, ex.: opencode-go/deepseek-v4.1-flash)"
        )
    if (effort or "") not in EFFORTS:
        raise Usage(f"esforço inválido: {effort!r} (esperado {', '.join(EFFORTS)})")


def resolve_profile(args, optional=False):
    """Modelo/esforço do papel: do perfil confirmado do run ou explícitos (--model/--effort)."""
    explicit = args.model is not None or args.effort is not None
    if args.run and explicit:
        raise Usage("informe --run (perfil confirmado do run) ou --model/--effort, não os dois")
    if not args.run and not explicit:
        if optional:
            return None, None
        raise Usage("informe --run (perfil confirmado do run) ou --model e --effort")
    if args.run:
        try:
            state = json.loads((Path(args.run) / "state.json").read_text(encoding="utf-8"))
            spec = sk_profiles.state_role_spec(state, args.role)
        except (OSError, ValueError, KeyError, TypeError, sk_profiles.ProfileError) as exc:
            raise Usage(f"perfil do run ilegível: {exc}") from exc
        if spec.get("runner") != RUNNER:
            raise Usage(f"o papel {args.role} do perfil do run não usa runner: {RUNNER}")
        model, effort = spec.get("model") or "", spec.get("effort") or ""
    else:
        if not args.model or not args.effort:
            raise Usage("--model e --effort são obrigatórios juntos (ou use --run)")
        model, effort = args.model, args.effort
    check_model(model, effort)
    return model, effort


def resolve_patch(raw, required=False):
    if not raw:
        if required:
            raise Usage(
                "--patch é obrigatório: o DSH headless só aplica modelo/esforço pelo overlay"
            )
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = path.resolve()
    if not path.is_file():
        raise Usage(f"patch inexistente: {raw}")
    return str(path)


def check_patch_model(patch, model):
    """Recusa overlay preso a outra versão da linha pedida: o DSH executaria a versão antiga (D34)."""
    if not patch or not model:
        return
    wanted = model.rsplit("/", 1)[-1].lower()
    line = sk_models.parse(wanted)[0]
    names = {
        name.rsplit("/", 1)[-1].lower().rstrip(".")
        for name in re.findall(r"[A-Za-z0-9_./-]+", Path(patch).read_text(encoding="utf-8"))
    }
    stale = sorted(n for n in names if n != wanted and sk_models.parse(n)[0] == line)
    if stale and wanted not in names:
        raise Usage(f"o patch aplica {stale[0]}, mas o papel pede {wanted}: atualize o overlay")


def resolve_add_dir(raw):
    if not str(raw or "").strip():
        raise Usage("--add-dir exige um diretório não vazio")
    path = Path(str(raw)).expanduser()
    if not path.is_absolute():
        path = path.resolve()
    return str(path)


def git_common_dir(worktree):
    return git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")


def add_dirs_for(worktree, extra):
    dirs = []
    for value in (git_common_dir(worktree), *(resolve_add_dir(item) for item in (extra or []))):
        if value not in dirs:
            dirs.append(value)
    return dirs


def file_digest(path):
    digest = hashlib.sha256()
    try:
        if path.is_symlink():
            digest.update(b"symlink\0")
            digest.update(os.readlink(path).encode("utf-8", "surrogateescape"))
        elif path.is_file():
            digest.update(b"file\0")
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(65536), b""):
                    digest.update(chunk)
        elif path.exists():
            digest.update(b"other\0")
        else:
            digest.update(b"missing\0")
    except OSError as exc:
        digest.update(f"error\0{exc.errno}\0".encode("utf-8"))
    return digest.hexdigest()


def dirty_hashes(worktree):
    root = Path(worktree)
    tracked = git(worktree, "diff", "--name-only", "-z", "--no-renames", "HEAD")
    untracked = git(worktree, "ls-files", "--others", "--exclude-standard", "-z")
    paths = sorted(
        {item for item in (*tracked.split("\0"), *untracked.split("\0")) if item}
    )
    return {rel: file_digest(root / rel) for rel in paths}


def snapshot(worktree):
    dirty = [line for line in git(
        worktree, "status", "--porcelain", "--untracked-files=all"
    ).splitlines() if line.strip()]
    return {
        "head": git(worktree, "rev-parse", "HEAD"),
        "branch": git(worktree, "rev-parse", "--abbrev-ref", "HEAD"),
        "dirty_files": len(dirty),
        "dirty_paths": dirty,
        "dirty_hashes": dirty_hashes(worktree),
    }


def build_argv(dsh, mode, patch, add_dirs, session_id=None):
    argv = [dsh, "--profile", "headless"]
    if patch:
        argv += ["--patch", patch]
    argv += ["--json"]
    if session_id:
        argv += ["--session-id", session_id]
    argv += ["--permission-mode", mode, "--approval-policy", "never"]
    for directory in add_dirs:
        argv += ["--add-dir", directory]
    argv.append("-")
    return argv


def execute(argv, prompt, cwd, timeout_s):
    started = time.monotonic()
    try:
        proc = subprocess.run(
            argv,
            input=prompt,
            capture_output=True,
            text=True,
            cwd=str(cwd),
            timeout=timeout_s,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        return (
            stdout or "",
            f"timeout após {timeout_s:g}s",
            time.monotonic() - started,
            None,
        )
    except OSError as exc:
        return "", f"falha ao executar dsh: {exc}", time.monotonic() - started, None
    return proc.stdout or "", proc.stderr or "", time.monotonic() - started, proc.returncode


def parse_events(stdout):
    events = []
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            events.append(entry)
    return events


def session_from_events(events):
    for entry in events:
        for key in ("sessionId", "session_id"):
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return None


def final_from_events(events):
    final = None
    for entry in events:
        if entry.get("type") == "final":
            final = entry
    return final


def final_text_of(final):
    if not isinstance(final, dict):
        return ""
    for key in ("text", "content"):
        value = final.get(key)
        if isinstance(value, str) and value.strip():
            return value
        if key == "content" and isinstance(value, list):
            joined = "".join(
                str(block.get("text") or "")
                for block in value
                if isinstance(block, dict) and block.get("type") == "text"
            )
            if joined.strip():
                return joined
    return ""


NON_PROVIDER_REASON_KINDS = {
    "completed", "cancelled", "canceled", "interrupted", "timeout", "max_turns",
    "max_steps", "max_budget", "tool_error", "tool_failed", "permission_denied",
    "read_only_violation", "worktree_changed",
}
PROVIDER_ERROR_KEYS = (
    "type", "error", "message", "reason", "status", "status_code", "error_code",
    "code", "resets_at", "resetsAt", "reset_at", "resetAt", "retry_after",
    "retryAfter",
)


def provider_error_payload(entry):
    """Extrai só o erro estruturado de um evento de erro do provedor (nunca texto final)."""
    if not isinstance(entry, dict):
        return None
    kind = str(entry.get("type") or "").strip().lower()
    if kind not in ("error", "provider_error", "failed", "failure") and not kind.endswith(
        ".error"
    ):
        return None
    error = entry.get("error")
    if isinstance(error, (dict, list)):
        return error
    payload = {key: entry[key] for key in PROVIDER_ERROR_KEYS if key in entry}
    return payload or None


def error_entries(events, final):
    """Fonte de erro do provedor no stream DSH; exclui texto final e problemas locais."""
    entries = []
    for entry in events:
        payload = provider_error_payload(entry)
        if payload is not None:
            entries.append(payload)
    if isinstance(final, dict):
        reason = final.get("reason")
        if isinstance(reason, dict):
            kind = str(reason.get("kind") or "").strip().lower()
            if kind and kind != "completed" and kind not in NON_PROVIDER_REASON_KINDS:
                payload = {
                    key: reason[key] for key in PROVIDER_ERROR_KEYS if key in reason
                }
                if payload:
                    entries.append(payload)
        elif isinstance(final.get("error"), (dict, list)):
            entries.append(final["error"])
    return entries


def limit_of(analysis, stderr, stdout):
    """Classifica só erro estruturado/stderr do DSH com o classificador comum (fail-safe)."""
    payloads = list(analysis.get("error_entries") or [])
    if (stderr or "").strip():
        payloads.append(stderr)
    if not analysis.get("events") and not payloads and (stdout or "").strip():
        payloads.append(stdout)
    if not payloads:
        return None
    try:
        import sk_quota

        return sk_quota.classify_limit(payloads, provider=RUNNER)
    except Exception:
        return None


def analyze_events(stdout, require_session=True):
    events = parse_events(stdout)
    session_id = session_from_events(events)
    final = final_from_events(events)
    final_text = final_text_of(final)
    problems = []
    if final is None:
        problems.append("sem evento final no stream do dsh")
    else:
        if not final_text.strip():
            problems.append("relatório final vazio (evento final sem text/content)")
        reason = final.get("reason")
        kind = reason.get("kind") if isinstance(reason, dict) else None
        if kind != "completed":
            problems.append(f"evento final não concluiu (reason.kind={kind!r})")
    if require_session and not session_id:
        problems.append("sem sessionId/session_id nos eventos do dsh")
    samples = sk_metrics.parse_dsh_events((stdout or "").splitlines())
    return {
        "events": events,
        "sessionId": session_id,
        "final_text": final_text,
        "problems": problems,
        "error_entries": error_entries(events, final),
        "usage": sk_metrics.sum_samples(samples) if samples else None,
        "usage_samples": len(samples),
    }


def execution_problem(returncode, stderr):
    if returncode is None:
        return (stderr or "").strip()[:500] or "falha ao executar dsh"
    if returncode != 0:
        detail = (stderr or "").strip().splitlines()
        suffix = f": {detail[-1][:300]}" if detail else ""
        return f"dsh saiu com código {returncode}{suffix}"
    return None


def load_delivery(raw):
    try:
        data = json.loads(Path(raw).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Usage(f"delivery-file ilegível: {exc}") from exc
    if not isinstance(data, dict):
        raise Usage("delivery-file deve conter um objeto JSON")
    return data


def tag_for(unit, role):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    return f"dsh-{unit}-{role}-{stamp}"


def cmd_run(args):
    if args.role not in EXTERNAL_ROLES:
        raise Usage(f"papel inválido: {args.role!r} (esperado {', '.join(EXTERNAL_ROLES)})")
    if args.timeout_minutes is None or args.timeout_minutes <= 0:
        raise Usage("--timeout-minutes deve ser maior que zero")
    read_only = args.role in READ_ONLY_ROLES
    if read_only and args.session_id is not None:
        raise Usage(
            "revisor/árbitro roda em sessão nova: --session-id só no implementador/corretor"
        )
    if read_only and args.add_dir:
        raise Usage(
            "--add-dir não se aplica a papel somente leitura "
            "(modo read-only não recebe diretórios adicionais)"
        )
    if args.session_id is not None and not args.session_id.strip():
        raise Usage("--session-id não pode ser vazio")
    model, effort = resolve_profile(args)
    worktree = Path(args.worktree).expanduser().resolve()
    if not (worktree / ".git").exists():
        raise Usage(f"worktree inválida: {worktree}")
    try:
        prompt = Path(args.prompt_file).expanduser().read_text(encoding="utf-8")
    except OSError as exc:
        raise Usage(f"prompt ilegível: {exc}") from exc
    if not prompt.strip():
        raise Usage("prompt vazio")
    patch = resolve_patch(args.patch, required=True)
    check_patch_model(patch, model)
    mode = READ_MODE if read_only else WRITE_MODE
    dirs = [] if read_only else add_dirs_for(worktree, args.add_dir)
    dsh = dsh_bin()
    argv = build_argv(dsh, mode, patch, dirs, None if read_only else args.session_id)
    timeout_s = args.timeout_minutes * 60
    out_dir = Path(args.out_dir or worktree.parent).expanduser().resolve()
    tag = tag_for(args.unit, args.role)
    if args.dry_run:
        print(json.dumps({
            "argv": argv,
            "cwd": str(worktree),
            "mode": mode,
            "tag": tag,
            "patch": patch,
            "stdin": str(Path(args.prompt_file).expanduser()),
        }, ensure_ascii=False, indent=2))
        return 0
    delivery = load_delivery(args.delivery_file) if args.delivery_file else None
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise Usage(f"não foi possível criar out-dir: {exc}") from exc
    before = snapshot(worktree)
    started_at = now()
    stdout, stderr, elapsed, returncode = execute(argv, prompt, worktree, timeout_s)
    after = snapshot(worktree)
    analysis = analyze_events(stdout)
    problems = []
    problem = execution_problem(returncode, stderr)
    if problem:
        problems.append(problem)
    problems.extend(analysis["problems"])
    changed = before != after
    if read_only and changed:
        problems.append("papel somente leitura alterou a worktree")
    ok = not problems
    session_id = analysis["sessionId"]
    final_text = analysis["final_text"]
    limit = limit_of(analysis, stderr, stdout) if problems else None
    evidence = {
        "runner": RUNNER,
        "role": args.role,
        "unit": args.unit,
        "model_requested": model,
        "effort_requested": effort,
        "mode": mode,
        "patch": patch,
        "argv": argv,
        "started_at": started_at,
        "finished_at": now(),
        "elapsed_seconds": round(elapsed, 1),
        "sessionId": session_id,
        "status": "completed" if ok else "failed",
        "problems": problems,
        "limit": limit,
        "git_before": before,
        "git": after,
        "usage": analysis["usage"],
        "usage_samples": analysis["usage_samples"],
        # O stream do DSH não informa o modelo efetivo: verificamos o pedido + final concluído,
        # sempre com overlay --patch aplicado (sem patch não há match).
        "verification": {
            "match": ok and bool(patch),
            "method": "requested-model+dsh-final",
            "model": model,
            "effort": effort,
        },
        "final_text": final_text,
    }
    events_path = out_dir / f"{tag}.events.jsonl"
    report_path = out_dir / f"{tag}.md"
    evidence_path = out_dir / f"{tag}.json"
    events_path.write_text(stdout, encoding="utf-8")
    report_path.write_text(final_text, encoding="utf-8")
    evidence_path.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    result_file = None
    if args.delivery_file:
        result = {**evidence, "delivery": delivery}
        result_file = out_dir / f"{tag}-final-result.json"
        result_file.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps({
        "status": evidence["status"],
        "problems": problems,
        "limit": limit,
        "sessionId": session_id,
        "evidence": str(evidence_path),
        "events": str(events_path),
        "report": str(report_path),
        "final_result": str(result_file) if result_file else None,
        "worktree_changed": changed,
    }, ensure_ascii=False, indent=2))
    if limit:
        return 4
    return 0 if ok else 1


def cmd_probe(args):
    if args.role not in EXTERNAL_ROLES:
        raise Usage(f"papel inválido: {args.role!r} (esperado {', '.join(EXTERNAL_ROLES)})")
    if args.timeout_minutes is None or args.timeout_minutes <= 0:
        raise Usage("--timeout-minutes deve ser maior que zero")
    model, effort = resolve_profile(args, optional=True)
    patch = resolve_patch(args.patch, required=model is not None)
    check_patch_model(patch, model)
    dsh = dsh_bin()
    timeout_s = args.timeout_minutes * 60
    cwd = None
    if getattr(args, "worktree", None):
        cwd = Path(args.worktree).expanduser().resolve()
        if not cwd.is_dir():
            raise Usage(f"worktree inválida: {cwd}")
    argv = build_argv(dsh, READ_MODE, patch, [], None)
    if cwd is not None:
        stdout, stderr, elapsed, returncode = execute(argv, PROBE_PROMPT, cwd, timeout_s)
    else:
        with tempfile.TemporaryDirectory(prefix="sk-dsh-probe-") as tmp:
            stdout, stderr, elapsed, returncode = execute(
                argv, PROBE_PROMPT, Path(tmp), timeout_s
            )
    analysis = analyze_events(stdout, require_session=False)
    problems = []
    problem = execution_problem(returncode, stderr)
    if problem:
        problems.append(problem)
    problems.extend(analysis["problems"])
    if not problems and "OK" not in analysis["final_text"].upper():
        problems.append("resposta mínima do DSH não trouxe OK")
    ok = not problems
    limit = limit_of(analysis, stderr, stdout) if problems else None
    print(json.dumps({
        "status": "ok" if ok else "failed",
        "model": model,
        "effort": effort,
        "patch": patch,
        "elapsed_seconds": round(elapsed, 1),
        "sessionId": analysis["sessionId"],
        "final_text": analysis["final_text"],
        "problems": problems,
        "limit": limit,
        "error": None if ok else "; ".join(problems),
    }, ensure_ascii=False, indent=2))
    if limit:
        return 4
    return 0 if ok else 1


def parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--role", default="implementer",
                     help=f"papel externo ({', '.join(EXTERNAL_ROLES)})")
    run.add_argument("--unit", required=True)
    run.add_argument("--worktree", required=True)
    run.add_argument("--prompt-file", required=True)
    run.add_argument("--out-dir", help="diretório da evidência (padrão: pai da worktree)")
    run.add_argument("--run", help="RUN_DIR: modelo/esforço do perfil confirmado")
    run.add_argument("--model", help="modelo provider/model do DSH explícito (sem --run)")
    run.add_argument("--effort", help=f"esforço explícito (sem --run): {', '.join(EFFORTS)}")
    run.add_argument("--patch", help="overlay YAML do DSH (modelo/esforço aplicados no headless)")
    run.add_argument("--session-id", dest="session_id",
                     help="continua a sessão do implementador (correção); recusado em revisor/árbitro")
    run.add_argument("--add-dir", action="append",
                     help="diretório adicional gravável para o DSH (repetível)")
    run.add_argument("--delivery-file", help="JSON {review_id, candidate} da revisão final")
    run.add_argument("--timeout-minutes", type=float, default=120)
    run.add_argument("--dry-run", action="store_true")
    run.set_defaults(func=cmd_run)
    probe = sub.add_parser("probe")
    probe.add_argument("--run", help="RUN_DIR: modelo/esforço do papel no perfil confirmado")
    probe.add_argument("--role", default="implementer",
                       help=f"papel externo ({', '.join(EXTERNAL_ROLES)})")
    probe.add_argument("--model", help="modelo provider/model do DSH explícito (sem --run)")
    probe.add_argument("--effort", help=f"esforço explícito (sem --run): {', '.join(EFFORTS)}")
    probe.add_argument("--patch", help="overlay YAML do DSH (modelo/esforço aplicados no headless)")
    probe.add_argument("--worktree", help="diretório da sonda (padrão: temporário)")
    probe.add_argument("--timeout-minutes", type=float, default=5)
    probe.set_defaults(func=cmd_probe)
    return ap


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        return args.func(args)
    except Usage as exc:
        print(json.dumps({"status": "usage", "error": str(exc)}, ensure_ascii=False))
        return 2


if __name__ == "__main__":
    sys.exit(main())
