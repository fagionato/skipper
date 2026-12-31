#!/usr/bin/env python3
"""Agentes externos do Skipper no Antigravity CLI (`agy`, modelos Gemini e Claude), papel com
`runner: antigravity` em qualquer harness.

`run` lança `agy -p` headless na worktree da unidade com o modelo base e o esforço do papel
(`--model gemini-…|claude-opus-5-5|claude-sonnet-5-5 --effort ...`; o CLI recusa sufixo de
esforço no nome junto com `--effort`), guarda o JSON do `agy` e o texto final como evidência e
registra o estado do Git
antes/depois. Implementador/corretor roda em `--mode auto` (edita e usa shell); revisor e árbitro
rodam em `--mode plan` e **falham** se a worktree mudar (HEAD, branch ou arquivos sujos).
`--conversation` continua a sessão do implementador numa correção. `--delivery-file` gera, além
da evidência, o JSON de resultado aceito por `review-final --finish` (revisão final Android).
`probe` confere a cadeia (CLI, login, modelo/esforço) antes do `init`.

Limites conhecidos (registrados em references/runner-antigravity.md): o JSON do `agy` não traz o
modelo efetivo, então a verificação é do modelo **pedido** + status SUCCESS; não há guarda de
cota nem pausa antes de estourar a cota (decisão do autor, 2026-12-19). Somente biblioteca padrão.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import sk_codex_profile
import sk_profiles
from sk_opencode_runner import Usage, git, now

RUNNER = "antigravity"
EFFORTS = ("low", "medium", "high", "xhigh")
CLAUDE_EFFORTS = ("low", "medium", "high")
IMPLEMENTER_ROLES = ("implementer", "implementer_risk", "implementer_fallback")
READ_ONLY_ROLES = ("reviewer", "reviewer_risk", "arbiter", "arbiter_risk")
EXTERNAL_ROLES = (*IMPLEMENTER_ROLES, *READ_ONLY_ROLES)
PROBE_PROMPT = "Responda apenas com a palavra OK. Não use ferramentas."


def agy_bin():
    found = os.environ.get("SKIPPER_AGY") or shutil.which("agy")
    if not found:
        local = Path.home() / ".local" / "bin" / "agy"
        found = str(local) if local.exists() else None
    if not found:
        raise Usage("Antigravity CLI (`agy`) não encontrado no PATH nem em ~/.local/bin")
    return found


def check_model(model, effort):
    import sk_state

    text = model or ""
    if not sk_state.ANTIGRAVITY_MODEL.fullmatch(text) or sk_state.ANTIGRAVITY_SUFFIX.search(text):
        raise Usage(
            f"modelo inválido para o Antigravity: {model!r} "
            "(use o base, ex.: gemini-4-hydrogen ou claude-opus-5-5)"
        )
    efforts = CLAUDE_EFFORTS if text.startswith("claude-") else EFFORTS
    if effort not in efforts:
        raise Usage(f"esforço inválido: {effort!r} (esperado {', '.join(efforts)})")


def resolve_profile(args):
    """Modelo/esforço do papel: do perfil confirmado do run ou explícitos (--model/--effort)."""
    if bool(args.run) == bool(args.model):
        raise Usage("informe --run (perfil confirmado do run) ou --model (explícito), não os dois")
    if args.run:
        try:
            state = json.loads((Path(args.run) / "state.json").read_text(encoding="utf-8"))
            harness = (state.get("profile") or {}).get("harness")
            if harness in ("codex", "dsh", "muse", "antigravity") and getattr(args, "unit", None):
                # Papel normal em unidade complexa (ou o inverso) é recusado, como nos outros runners.
                sk_codex_profile.check_unit_role(args.run, args.unit, args.role)
            spec = sk_profiles.state_role_spec(state, args.role)
        except (OSError, ValueError, LookupError, TypeError, sk_profiles.ProfileError) as exc:
            raise Usage(f"perfil do run ilegível: {exc}") from exc
        if spec.get("runner") != RUNNER:
            raise Usage(f"o papel {args.role} do perfil do run não usa runner: {RUNNER}")
        model, effort = spec.get("model"), spec.get("effort")
    else:
        model, effort = args.model, args.effort
    check_model(model, effort)
    return model, effort


def snapshot(worktree):
    dirty = git(worktree, "status", "--porcelain", "--untracked-files=all")
    return {
        "head": git(worktree, "rev-parse", "HEAD"),
        "branch": git(worktree, "rev-parse", "--abbrev-ref", "HEAD"),
        "dirty_files": len([line for line in dirty.splitlines() if line.strip()]),
    }


def build_argv(agy, prompt, model, effort, mode, timeout_s, add_dirs, conversation=None):
    # O prompt vai colado na flag (`-p=<texto>`): `agy` trata o argumento seguinte a `-p` como
    # prompt e não lê stdin.
    argv = [
        agy, f"-p={prompt}", "--model", model, "--effort", effort, "--mode", mode,
        "--output-format", "json", "--print-timeout", f"{int(timeout_s)}s",
        # Headless não pode pedir permissão: sem isto o shell (git, gradle) é negado e a resposta
        # volta vazia. Somente leitura continua garantido pelo `--mode plan` (não edita) e pela
        # checagem de worktree antes/depois.
        "--dangerously-skip-permissions",
    ]
    for directory in add_dirs:
        argv += ["--add-dir", str(directory)]
    if conversation:
        argv += ["--conversation", conversation]
    return argv


def execute(argv, cwd, timeout_s):
    started = time.monotonic()
    try:
        proc = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, cwd=str(cwd),
            timeout=timeout_s + 60,
        )
    except subprocess.TimeoutExpired:
        return None, "timeout", "", time.monotonic() - started
    data = None
    text = proc.stdout.strip()
    for candidate in (text, *reversed(text.splitlines())):
        try:
            data = json.loads(candidate, strict=False)
            break
        except ValueError:
            continue
    stderr = proc.stderr or ""
    err = None if data else (stderr.strip() or proc.stdout.strip())[:2000] or (
        f"agy saiu {proc.returncode} sem JSON"
    )
    return data, err, stderr, time.monotonic() - started


def limit_of(data, stderr):
    """Classifica só a fonte de erro do provedor (`status`/`error` do `agy` ou stderr do CLI).

    Nunca usa `response`/texto final do agente nem os problemas locais do runner (somente
    leitura violada, ação negada etc.).
    """
    texts = []
    if isinstance(data, dict):
        status = str(data.get("status") or "").strip()
        error = data.get("error")
        finished = str(data.get("finished_reason") or "").strip().lower()
        if status in ("", "SUCCESS") and not error and finished != "error":
            return None
        texts.append({
            "status": status or None,
            "error": error,
            "finished_reason": data.get("finished_reason"),
        })
        if (stderr or "").strip():
            texts.append(stderr)
    elif data is None:
        if not (stderr or "").strip():
            return None
        texts.append(stderr)
    else:
        return None
    try:
        import sk_quota

        return sk_quota.classify_limit(texts, provider=RUNNER)
    except Exception:
        return None


def cmd_run(args):
    model, effort = resolve_profile(args)
    worktree = Path(args.worktree).resolve()
    if not (worktree / ".git").exists():
        raise Usage(f"worktree inválida: {worktree}")
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    read_only = args.role in READ_ONLY_ROLES
    if read_only and args.conversation:
        raise Usage("revisor/árbitro roda em sessão nova: --conversation só no implementador")
    mode = "plan" if read_only else "auto"
    common = Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    add_dirs = [common, *(args.add_dir or [])]
    timeout_s = args.timeout_minutes * 60
    argv = build_argv(agy_bin(), prompt, model, effort, mode, timeout_s, add_dirs, args.conversation)
    out_dir = Path(args.out_dir or worktree.parent).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = f"antigravity-{args.unit}-{args.role}-{time.strftime('%Y%m%d-%H%M%S')}"
    if args.dry_run:
        print(json.dumps({"argv": [argv[0], "-p=<prompt>", *argv[2:]], "cwd": str(worktree), "mode": mode, "tag": tag},
                         ensure_ascii=False, indent=2))
        return 0
    before = snapshot(worktree)
    started_at = now()
    data, err, stderr, elapsed = execute(argv, worktree, timeout_s)
    after = snapshot(worktree)
    final_text = (data or {}).get("response") or ""
    ok = bool(data) and data.get("status") == "SUCCESS" and bool(final_text.strip())
    changed = before != after
    problems = []
    if not ok:
        problems.append(
            err or (data or {}).get("error")
            or f"status {(data or {}).get('status')!r} ou resposta vazia"
        )
    if (data or {}).get("denied_actions"):
        problems.append(f"ações negadas pelo agy: {data['denied_actions']}")
    if read_only and changed:
        problems.append("papel somente leitura alterou a worktree")
    limit = limit_of(data, stderr) if problems else None
    evidence = {
        "runner": RUNNER,
        "role": args.role,
        "unit": args.unit,
        "model_requested": model,
        "effort_requested": effort,
        "mode": mode,
        "argv": [argv[0], "-p=<prompt>", *argv[2:]],
        "started_at": started_at,
        "finished_at": now(),
        "elapsed_seconds": round(elapsed, 1),
        "conversation_id": (data or {}).get("conversation_id"),
        "agy_status": (data or {}).get("status"),
        "agy_error": (data or {}).get("error"),
        "usage": (data or {}).get("usage"),
        "num_turns": (data or {}).get("num_turns"),
        "denied_actions": (data or {}).get("denied_actions"),
        "git_before": before,
        "git": after,
        "status": "completed" if not problems else "failed",
        "problems": problems,
        "limit": limit,
        # O JSON do agy não informa o modelo efetivo: verificação = modelo pedido + SUCCESS.
        "verification": {
            "match": not problems,
            "method": "requested-model+agy-status",
            "model": model,
            "effort": effort,
        },
        "final_text": final_text,
    }
    (out_dir / f"{tag}.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (out_dir / f"{tag}.md").write_text(final_text, encoding="utf-8")
    result_file = None
    if args.delivery_file:
        delivery = json.loads(Path(args.delivery_file).read_text(encoding="utf-8"))
        result = {**evidence, "delivery": delivery}
        result_file = out_dir / f"{tag}-final-result.json"
        result_file.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                               encoding="utf-8")
    print(json.dumps({
        "status": evidence["status"],
        "problems": problems,
        "limit": limit,
        "conversation_id": evidence["conversation_id"],
        "evidence": str(out_dir / f"{tag}.json"),
        "report": str(out_dir / f"{tag}.md"),
        "final_result": str(result_file) if result_file else None,
        "worktree_changed": changed,
    }, ensure_ascii=False, indent=2))
    if limit:
        return 4
    return 0 if not problems else 1


def cmd_probe(args):
    check_model(args.model, args.effort)
    agy = agy_bin()
    with tempfile.TemporaryDirectory(prefix="sk-agy-probe-") as tmp:
        argv = build_argv(agy, PROBE_PROMPT, args.model, args.effort, "plan", 180, [])
        data, err, stderr, elapsed = execute(argv, tmp, 180)
    ok = bool(data) and data.get("status") == "SUCCESS" and "OK" in (data.get("response") or "")
    limit = None if ok else limit_of(data, stderr)
    print(json.dumps({
        "status": "ok" if ok else "failed",
        "model": args.model,
        "effort": args.effort,
        "elapsed_seconds": round(elapsed, 1),
        "agy_status": (data or {}).get("status"),
        "response": (data or {}).get("response"),
        "error": None if ok else err,
        "limit": limit,
    }, ensure_ascii=False, indent=2))
    if limit:
        return 4
    return 0 if ok else 1


def parser():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--run", help="RUN_DIR: modelo/esforço do perfil confirmado")
    run.add_argument("--model", help="modelo Gemini base explícito (sem --run)")
    run.add_argument("--effort", choices=EFFORTS, default="high")
    run.add_argument("--role", choices=EXTERNAL_ROLES, default="implementer")
    run.add_argument("--unit", required=True)
    run.add_argument("--worktree", required=True)
    run.add_argument("--prompt-file", required=True)
    run.add_argument("--out-dir")
    run.add_argument("--conversation", help="continua a sessão do implementador (correção)")
    run.add_argument("--add-dir", action="append")
    run.add_argument("--delivery-file", help="JSON {review_id, candidate} da revisão final")
    run.add_argument("--timeout-minutes", type=float, default=120)
    run.add_argument("--dry-run", action="store_true")
    run.set_defaults(func=cmd_run)
    probe = sub.add_parser("probe")
    probe.add_argument("--model", required=True)
    probe.add_argument("--effort", choices=EFFORTS, default="low")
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
