#!/usr/bin/env python3
"""Estratégias `queue.on_done` do Skipper (DESIGN §3.5): verificação e sync pós-merge.

Uso:
  sk_done.py check --unit ID --worktree WT [--ref HEAD] [--base REF] [--config FILE]
  sk_done.py sync-docs --run RUN_DIR --unit ID [--config FILE]

Estratégias:
  markdown_before_pr    — o orquestrador/implementador edita o arquivo da unidade
                          (checkboxes/status); o motor só VERIFICA parser + diff.
  frontmatter_before_pr — idem, exigindo também as seções por tipo de
                          `[queue.on_done_sections]` no arquivo da unidade.
  post_merge_docs_branch — depois do merge confirmado, `sync-docs` grava a evidência,
                          cria branch/worktree documental a partir da main atual, marca a
                          unidade como `delivered`, commita e roda o `sync-gate`
                          (`delivery.post_merge.allowed_paths`/`gate`). Com `light_ok`
                          publica e mescla pelo modo configurado; com `review_required`
                          para em `needs_review` sem marcar `documentation_synced`.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path

import sk_config
import sk_queue
import sk_state

BEFORE_PR_STRATEGIES = ("markdown_before_pr", "frontmatter_before_pr")
POST_MERGE_STRATEGY = "post_merge_docs_branch"
STRATEGIES = (*BEFORE_PR_STRATEGIES, POST_MERGE_STRATEGY)
CLOSED_STATUSES = {"delivered", "dropped", "retired"}


class DoneError(Exception):
    def __init__(self, check: str, detail: str, missing=None, **extra):
        super().__init__(detail)
        self.check = check
        self.detail = detail
        self.missing = list(missing or [])
        self.extra = dict(extra)
        if self.missing:
            self.extra.setdefault("missing", self.missing)


def strategy(config) -> str:
    return str(((config or {}).get("queue") or {}).get("on_done") or "").strip()


def is_before_pr(config) -> bool:
    return strategy(config) in BEFORE_PR_STRATEGIES


def is_post_merge(config) -> bool:
    return strategy(config) == POST_MERGE_STRATEGY


def _tail(proc, n: int = 10) -> str:
    text = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return "\n".join(text.splitlines()[-n:])


def _run(cmd, cwd=None, timeout=300, env=None):
    full_env = dict(
        os.environ,
        GIT_TERMINAL_PROMPT="0",
        GIT_EDITOR="true",
        GH_PROMPT_DISABLED="1",
    )
    if env:
        full_env.update(env)
    try:
        return subprocess.run(
            [str(item) for item in cmd],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=full_env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DoneError("sync_exec", f"falha ao executar {cmd[0]}: {exc}") from exc


def _git(cwd, *args, check=True):
    proc = _run(["git", *args], cwd)
    if check and proc.returncode != 0:
        raise DoneError(
            "sync_git", f"git {' '.join(args[:2])} falhou:\n{_tail(proc)}"
        )
    return proc


def _rev(cwd, ref: str):
    proc = _run(["git", "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"], cwd)
    return proc.stdout.strip() if proc.returncode == 0 else None


def _branch_of(cwd) -> str:
    proc = _run(["git", "branch", "--show-current"], cwd)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _dirty_files(cwd) -> list[str]:
    proc = _run(["git", "status", "--porcelain"], cwd)
    if proc.returncode != 0:
        return []
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _worktree_listed(cwd, path) -> bool:
    proc = _run(["git", "worktree", "list", "--porcelain"], cwd)
    if proc.returncode != 0:
        return False
    target = os.path.realpath(str(path))
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            candidate = os.path.realpath(line.split(" ", 1)[1].strip())
            if candidate == target:
                return True
    return False


def _resolve_unit(config, repo, ref, unit_id):
    queue = (config or {}).get("queue") or {}
    parser_name = str(queue.get("parser") or "").strip()
    if not parser_name:
        raise DoneError("on_done_config", "queue.parser ausente no adaptador")
    try:
        module = sk_queue.load_parser(parser_name)
    except ValueError as exc:
        raise DoneError("on_done_config", str(exc)) from exc
    options = queue.get("options") or {}
    selector = {"kind": "single", "id": unit_id, "unit": unit_id, "raw": unit_id}
    try:
        envelope = module.resolve(str(repo), ref, options, selector)
    except Exception as exc:
        raise DoneError(
            "on_done_unit", f"não foi possível resolver {unit_id} em {ref}: {exc}"
        ) from exc
    units = envelope.get("units") or []
    unit = next((item for item in units if item.get("id") == unit_id), None)
    if unit is None and len(units) == 1:
        unit = units[0]
    if unit is None:
        raise DoneError(
            "on_done_unit", f"{unit_id} não encontrada em {ref} pelo parser {parser_name}"
        )
    return module, options, unit, envelope


def _closed(unit: dict) -> bool:
    if not isinstance(unit, dict):
        return False
    status = str(unit.get("status") or "").lower()
    if status in CLOSED_STATUSES:
        return True
    if unit.get("done") is True or unit.get("dropped") is True:
        return True
    source = str(unit.get("source_status") or "").lower()
    if source in {"delivered", "done", "dropped", "resolved", "wont_fix"}:
        return True
    extra = unit.get("extra") or {}
    declared = str(extra.get("declared_status") or "").lower()
    return declared == "delivered"


def _changed_between(repo, base_sha: str, head_sha: str) -> list[str]:
    merge = _run(["git", "merge-base", base_sha, head_sha], repo)
    start = merge.stdout.strip() if merge.returncode == 0 else base_sha
    proc = _git(repo, "diff", "--name-only", start, head_sha)
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _diff_files(repo, base_sha: str, head_sha: str) -> list[str]:
    proc = _git(repo, "diff", "--name-only", base_sha, head_sha)
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _main_branch(config) -> str:
    """Branch base do `project.main_branch` (default `main`)."""
    return sk_config.main_branch(config)


def _file_at(repo, sha: str, path: str):
    if not path:
        return None
    proc = _run(["git", "show", f"{sha}:{path}"], repo)
    return proc.stdout if proc.returncode == 0 else None


def _has_section(text: str, section: str) -> bool:
    pattern = re.compile(
        rf"^#{{2,3}}\s+{re.escape(section)}\s*:?\s*$", re.MULTILINE | re.IGNORECASE
    )
    match = pattern.search(text or "")
    if not match:
        return False
    rest = text[match.end():]
    next_heading = re.search(r"^#{1,6}\s+", rest, re.MULTILINE)
    body = rest[: next_heading.start()] if next_heading else rest
    return bool(body.strip())


def check_unit(
    unit: str,
    worktree,
    config=None,
    *,
    ref: str | None = None,
    base: str | None = None,
) -> dict:
    """Verifica entrega da unidade no ref contra a base; falha fechado com `missing`."""
    repo = Path(worktree).expanduser().resolve()
    if config is None:
        try:
            config = sk_config.load_config(repo)
        except sk_config.ConfigError as exc:
            raise DoneError("on_done_config", str(exc)) from exc
    strat = strategy(config)
    if strat not in STRATEGIES:
        raise DoneError(
            "on_done_config",
            f"queue.on_done ausente ou desconhecido: {strat!r} "
            f"(esperado: {', '.join(STRATEGIES)})",
        )
    ref_name = ref or "HEAD"
    queue = (config or {}).get("queue") or {}
    base_name = (
        base
        or str(queue.get("ref") or "").strip()
        or f"origin/{sk_config.main_branch(config)}"
    )
    head_sha = _rev(repo, ref_name)
    if not head_sha:
        raise DoneError(
            "on_done_ref",
            f"ref {ref_name} não resolveu em {repo}",
            missing=[f"ref {ref_name} não resolveu"],
        )
    base_sha = _rev(repo, base_name)
    if not base_sha:
        raise DoneError(
            "on_done_ref",
            f"base {base_name} não resolveu em {repo}",
            missing=[f"base {base_name} não resolveu"],
        )
    try:
        _, _, head_unit, _ = _resolve_unit(config, repo, head_sha, unit)
    except DoneError as exc:
        raise DoneError(exc.check, exc.detail, missing=[exc.detail]) from exc
    base_unit = None
    try:
        _, _, base_unit, _ = _resolve_unit(config, repo, base_sha, unit)
    except DoneError as exc:
        if exc.check != "on_done_unit":
            raise
        base_unit = None
    missing: list[str] = []
    if not _closed(head_unit):
        status = head_unit.get("status")
        source = head_unit.get("source_status")
        detail = f"unidade não está entregue em {ref_name} (status={status!r}, source_status={source!r})"
        checks = head_unit.get("checks") or {}
        if checks.get("open"):
            detail += f", critérios abertos={checks.get('open')}"
        missing.append(detail)
    if base_unit is not None and _closed(base_unit):
        missing.append(f"unidade já constava como entregue na base {base_name}")
    source_path = str(head_unit.get("source_path") or "")
    changed = _changed_between(repo, base_sha, head_sha)
    if not source_path:
        missing.append("parser não informou source_path da unidade")
    elif source_path not in changed:
        missing.append(
            f"diff entre {base_name} e {ref_name} não toca o arquivo da unidade: {source_path}"
        )
    if strat == "frontmatter_before_pr":
        kind = str(head_unit.get("kind") or "").lower() or "<tipo>"
        sections_map = queue.get("on_done_sections")
        sections = (
            sections_map.get(kind)
            if isinstance(sections_map, dict)
            else None
        )
        if not isinstance(sections, list) or not sections:
            missing.append(
                f"queue.on_done_sections.{kind} ausente/vazio: estratégia "
                "frontmatter_before_pr exige as seções obrigatórias do tipo"
            )
            sections = []
        text = _file_at(repo, head_sha, source_path)
        for section in sections:
            if text is None or not _has_section(text, section):
                missing.append(
                    f"seção obrigatória ausente ou vazia: ## {section}"
                )
    if missing:
        raise DoneError(
            "on_done",
            f"{unit}: entrega incompleta ({'; '.join(missing)})",
            missing=missing,
        )
    return {
        "ok": True,
        "strategy": strat,
        "unit": unit,
        "ref": ref_name,
        "head": head_sha,
        "base": base_name,
        "base_sha": base_sha,
        "source_path": source_path,
        "kind": head_unit.get("kind"),
        "missing": [],
    }


# ---------------------------------------------------------------- post_merge_docs_branch


def _find_unit(state: dict, unit_id: str) -> dict:
    for unit in state.get("queue", []):
        if isinstance(unit, dict) and unit.get("id") == unit_id:
            return unit
    raise DoneError("sync_unit", f"{unit_id} não pertence à fila do run")


def _mutate_state(run_dir: Path, fn):
    with sk_state.file_lock(run_dir):
        state = sk_state.load_state(run_dir)
        before = sk_state.unit_snapshots(state)
        result = fn(state)
        sk_state.save_state(run_dir, state)
    sk_state.emit_unit_transitions(run_dir, state, before)
    return result


def _mutate_unit(run_dir: Path, unit_id: str, fn):
    def mutate(state):
        return fn(state, _find_unit(state, unit_id))

    return _mutate_state(run_dir, mutate)


def _render_branch(template: str, unit_id: str, title: str, harness: str) -> str:
    num = unit_id.rsplit("-", 1)[-1] if "-" in unit_id else unit_id
    slug = sk_state.slugify(f"{unit_id} {title or ''}".strip())
    rendered = (
        template.replace("{num}", num)
        .replace("{slug}", slug)
        .replace("{harness}", harness)
        .replace("{id}", unit_id)
    )
    return rendered.strip()


def _path_allowed(path: str, allowed_paths) -> bool:
    path = path.replace("\\", "/")
    for raw in allowed_paths or []:
        entry = str(raw).strip()
        if not entry:
            continue
        if any(char in entry for char in "*?["):
            if fnmatch.fnmatchcase(path, entry):
                return True
            continue
        if entry.endswith("/"):
            if path.startswith(entry):
                return True
            continue
        clean = entry.rstrip("/")
        if path == clean or path.startswith(clean + "/"):
            return True
    return False


def _unit_pr_info(unit: dict, pr=None):
    if isinstance(pr, dict) and pr:
        info = dict(pr)
    else:
        info = dict(unit.get("pr")) if isinstance(unit.get("pr"), dict) else {}
    number = info.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        number = sk_state.pr_number(unit.get("pr"))
    return info, number


def _edit_with_command(command: str, unit_id: str, source_path: str, docs_wt: Path):
    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        raise DoneError("sync_edit", f"queue.on_done_edit.command inválido: {exc}") from exc
    mapping = {
        "unit": unit_id,
        "path": source_path,
        "abs_path": str(docs_wt / source_path),
        "worktree": str(docs_wt),
        "status": "delivered",
    }
    try:
        argv = [token.format(**mapping) for token in tokens]
    except (KeyError, IndexError, ValueError) as exc:
        raise DoneError("sync_edit", f"placeholder inválido em on_done_edit: {exc}") from exc
    if not argv:
        raise DoneError("sync_edit", "queue.on_done_edit.command vazio")
    proc = _run(argv, docs_wt)
    if proc.returncode != 0:
        raise DoneError(
            "sync_edit",
            f"comando de edição da unidade falhou (exit {proc.returncode}):\n{_tail(proc)}",
        )


def _edit_unit_file(config, docs_wt: Path, unit_id: str, source_path: str):
    command = str(
        (((config.get("queue") or {}).get("on_done_edit") or {}).get("command") or "")
    ).strip()
    if command:
        _edit_with_command(command, unit_id, source_path, docs_wt)
        return
    parser_name = str((config.get("queue") or {}).get("parser") or "").strip()
    if not parser_name:
        raise DoneError("sync_edit", "queue.parser ausente e queue.on_done_edit vazio")
    try:
        module = sk_queue.load_parser(parser_name)
    except ValueError as exc:
        raise DoneError("sync_edit", str(exc)) from exc
    marker = getattr(module, "mark_delivered", None)
    if not callable(marker):
        raise DoneError(
            "sync_edit",
            f"queue.on_done_edit ausente e parser {parser_name} não implementa mark_delivered",
        )
    try:
        marker(str(docs_wt), unit_id, (config.get("queue") or {}).get("options") or {})
    except Exception as exc:
        raise DoneError(
            "sync_edit", f"marcação de {unit_id} como delivered falhou: {exc}"
        ) from exc


def _commit_message(config, state, unit_id: str) -> list[str]:
    message = f"docs: marca {unit_id} como entregue"
    template = str(((config.get("commit") or {}).get("trailer_template") or "")).strip()
    args = ["git", "commit", "-m", message]
    if template:
        model = str(((state.get("orchestrator") or {}).get("model") or "Skipper"))
        harness = str((state.get("orchestrator") or {}).get("harness") or "")
        import sk_handoff

        try:
            trailer = sk_handoff.format_trailer(config, model, harness)
        except sk_handoff.HandoffError as exc:
            raise DoneError("sync_commit", str(exc)) from exc
        if trailer.strip():
            args += ["-m", trailer.strip()]
    return args


def _publish_and_merge(
    config,
    docs_wt: Path,
    branch: str,
    head_sha: str,
    unit_id: str,
    evidence: dict,
    pending: dict | None,
    *,
    base_branch: str = "main",
):
    delivery = (config.get("delivery") or {})
    merge_mode = delivery.get("merge", "gh")
    merge_label = delivery.get("merge_label") or "verde"
    push = _run(
        ["git", "push", "-u", "origin", f"HEAD:refs/heads/{branch}"], docs_wt
    )
    if push.returncode != 0:
        raise DoneError("sync_push", f"git push da branch documental falhou:\n{_tail(push)}")
    pr_number = None
    if isinstance(pending, dict) and isinstance(pending.get("pr"), int):
        pr_number = pending["pr"]
    if pr_number is None:
        listed = _run(
            ["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number,url"],
            docs_wt,
        )
        if listed.returncode != 0:
            raise DoneError("sync_pr", f"gh pr list falhou:\n{_tail(listed)}")
        try:
            prs = json.loads(listed.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise DoneError("sync_pr", f"gh pr list devolveu JSON inválido: {exc}") from exc
        if prs:
            pr_number = prs[0].get("number")
        else:
            created = _run(
                [
                    "gh",
                    "pr",
                    "create",
                    "--base",
                    base_branch,
                    "--head",
                    branch,
                    "--title",
                    f"docs: marca {unit_id} como entregue",
                    "--body",
                    (
                        f"Sincroniza a documentação pós-merge da unidade {unit_id}.\n\n"
                        f"Evidência: {evidence.get('evidence', '')}\n"
                    ),
                ],
                docs_wt,
            )
            if created.returncode != 0:
                raise DoneError("sync_pr", f"gh pr create falhou:\n{_tail(created)}")
            listed = _run(
                ["gh", "pr", "list", "--head", branch, "--state", "open", "--json", "number,url"],
                docs_wt,
            )
            if listed.returncode != 0:
                raise DoneError("sync_pr", f"gh pr list falhou:\n{_tail(listed)}")
            try:
                prs = json.loads(listed.stdout or "[]")
            except json.JSONDecodeError as exc:
                raise DoneError("sync_pr", f"gh pr list devolveu JSON inválido: {exc}") from exc
            if not prs:
                raise DoneError("sync_pr", "PR documental criado, mas não encontrado")
            pr_number = prs[0].get("number")
    if not isinstance(pr_number, int) or isinstance(pr_number, bool):
        raise DoneError("sync_pr", "número de PR documental inválido")

    def view_pr():
        proc = _run(
            [
                "gh",
                "pr",
                "view",
                str(pr_number),
                "--json",
                "state,mergedAt,headRefOid,mergeCommit",
            ],
            docs_wt,
        )
        if proc.returncode != 0:
            raise DoneError("sync_pr", f"gh pr view falhou:\n{_tail(proc)}")
        try:
            return json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise DoneError("sync_pr", f"gh pr view devolveu JSON inválido: {exc}") from exc

    info = view_pr()
    merged = str(info.get("state") or "").upper() == "MERGED"
    if not merged:
        if merge_mode == "label":
            edit = _run(
                ["gh", "pr", "edit", str(pr_number), "--add-label", merge_label],
                docs_wt,
            )
            if edit.returncode != 0:
                raise DoneError(
                    "sync_label",
                    f"gh pr edit --add-label {merge_label} falhou:\n{_tail(edit)}",
                )
        else:
            merge = _run(
                [
                    "gh",
                    "pr",
                    "merge",
                    str(pr_number),
                    "--merge",
                    "--match-head-commit",
                    head_sha,
                ],
                docs_wt,
            )
            if merge.returncode != 0:
                raise DoneError(
                    "sync_merge",
                    f"gh pr merge #{pr_number} recusado:\n{_tail(merge)}",
                )
        info = view_pr()
        merged = str(info.get("state") or "").upper() == "MERGED"
    if not merged:
        if merge_mode == "label":
            return {
                "status": "pending",
                "merged": False,
                "pr": pr_number,
                "branch": branch,
                "head": head_sha,
                "merged_at": None,
            }
        raise DoneError(
            "sync_merge",
            f"PR documental #{pr_number} não consta como MERGED",
        )
    merged_head = info.get("headRefOid")
    if merged_head and merged_head != head_sha:
        raise DoneError(
            "sync_merge",
            f"PR documental #{pr_number} mesclou head {str(merged_head)[:12]}, "
            f"esperado {head_sha[:12]}",
        )
    return {
        "status": "merged",
        "merged": True,
        "pr": pr_number,
        "branch": branch,
        "head": head_sha,
        "merged_at": info.get("mergedAt"),
        "merge_commit": (
            info.get("mergeCommit", {}).get("oid")
            if isinstance(info.get("mergeCommit"), dict)
            else info.get("mergeCommit")
        ),
    }


def _unit_closed_at(config, repo, ref: str, unit_id: str) -> bool:
    try:
        _, _, current, _ = _resolve_unit(config, repo, ref, unit_id)
    except DoneError:
        return False
    return _closed(current)


def _cleanup_docs_worktree(
    canonical_path: Path,
    docs_wt: Path | None,
    branch: str | None,
    main_branch: str,
    *,
    expected_wt: Path | None = None,
) -> list[str]:
    warnings: list[str] = []
    fetch = _run(
        ["git", "-C", str(canonical_path), "fetch", "origin", main_branch],
        canonical_path,
    )
    if fetch.returncode != 0:
        warnings.append(f"fetch da main após sync-docs falhou: {_tail(fetch)}")
    if docs_wt is not None and expected_wt is not None:
        try:
            same_path = Path(docs_wt).expanduser().resolve() == Path(expected_wt).expanduser().resolve()
        except (OSError, ValueError):
            same_path = False
        if not same_path:
            warnings.append(
                f"worktree documental registrada fora do caminho derivado ({expected_wt}): "
                "remoção pulada"
            )
            docs_wt = None
    if docs_wt and Path(docs_wt).is_dir() and branch:
        current = _branch_of(Path(docs_wt))
        if current and current != branch:
            warnings.append(
                f"worktree documental {docs_wt} está na branch {current!r}, não {branch!r}: "
                "remoção pulada"
            )
            docs_wt = None
    if docs_wt and _worktree_listed(canonical_path, docs_wt):
        removed = _run(
            ["git", "-C", str(canonical_path), "worktree", "remove", str(docs_wt)],
            canonical_path,
        )
        if removed.returncode != 0:
            warnings.append(
                f"remoção da worktree documental pendente: {_tail(removed)}"
            )
    if branch and _rev(canonical_path, f"refs/heads/{branch}"):
        deleted = _run(
            ["git", "-C", str(canonical_path), "branch", "-D", branch],
            canonical_path,
        )
        if deleted.returncode != 0:
            warnings.append(f"remoção da branch local {branch} pendente: {_tail(deleted)}")
    if branch:
        remote = _run(
            ["git", "-C", str(canonical_path), "ls-remote", "--heads", "origin", branch],
            canonical_path,
        )
        if remote.returncode == 0 and remote.stdout.strip():
            deleted = _run(
                ["git", "-C", str(canonical_path), "push", "origin", "--delete", branch],
                canonical_path,
            )
            if deleted.returncode != 0:
                warnings.append(
                    f"remoção de origin/{branch} pendente: {_tail(deleted)}"
                )
    return warnings


def sync_docs(
    run_dir,
    unit_id: str,
    *,
    config=None,
    pr=None,
    lock_delivery: bool = True,
):
    with sk_state.notify_batch():
        return _sync_docs_impl(
            run_dir, unit_id, config=config, pr=pr, lock_delivery=lock_delivery
        )


def _sync_docs_impl(
    run_dir,
    unit_id: str,
    *,
    config=None,
    pr=None,
    lock_delivery: bool = True,
):
    run_dir = Path(run_dir).expanduser().resolve()
    lock = sk_state.delivery_lock(run_dir) if lock_delivery else nullcontext()
    with lock:
        with sk_state.file_lock(run_dir):
            state = sk_state.load_state(run_dir)
        unit = _find_unit(state, unit_id)
        canonical = (state.get("repo") or {}).get("canonical_dir")
        if not canonical or not Path(canonical).is_dir():
            raise DoneError(
                "sync_repo", "state.repo.canonical_dir ausente ou inexistente"
            )
        canonical_path = Path(canonical)
        if config is None:
            try:
                loaded = sk_config.try_load(canonical_path)
            except sk_config.ConfigError as exc:
                raise DoneError("sync_config", str(exc)) from exc
            if loaded is not None:
                config = loaded
            else:
                config = sk_config.default_sections()
                project = state.get("project")
                if isinstance(project, dict) and project:
                    config["project"] = dict(project)
        if strategy(config) != POST_MERGE_STRATEGY:
            raise DoneError(
                "sync_strategy",
                f"queue.on_done={strategy(config)!r} não é {POST_MERGE_STRATEGY}",
            )
        if unit.get("documentation_synced") is True:
            return {
                "ok": True,
                "strategy": POST_MERGE_STRATEGY,
                "unit": unit_id,
                "status": "already_synced",
                "documentation_synced": True,
                "needs_review": False,
            }
        pr_info, pr_number = _unit_pr_info(unit, pr)
        if str(pr_info.get("state") or "").upper() != "MERGED":
            raise DoneError(
                "merge_not_confirmed",
                f"{unit_id}: merge ainda não confirmado; sync-docs só roda depois do merge",
            )
        merged_at = pr_info.get("merged_at")

        def mark_merge_started(state_):
            target = _find_unit(state_, unit_id)
            target["status"] = "implemented"
            target["documentation_synced"] = False

        _mutate_state(run_dir, mark_merge_started)
        main_branch = _main_branch(config)
        main_ref = f"origin/{main_branch}"
        fetch = _run(
            ["git", "-C", str(canonical_path), "fetch", "origin", main_branch],
            canonical_path,
        )
        if fetch.returncode != 0:
            raise DoneError(
                "sync_fetch", f"git fetch origin {main_branch} falhou:\n{_tail(fetch)}"
            )
        main_sha = _rev(canonical_path, main_ref)
        if not main_sha:
            raise DoneError("sync_main", f"{main_ref} não resolveu depois do fetch")
        template = str(((config.get("branches") or {}).get("docs") or "")).strip()
        harness = str(((state.get("orchestrator") or {}).get("harness") or "skipper"))
        title = str(unit.get("title") or "")
        branch = (
            _render_branch(template, unit_id, title, harness) if template else ""
        )
        if branch and sk_config.is_main_branch(branch, config):
            raise DoneError(
                "sync_branch", f"branches.docs rendeu branch inválida: {branch!r}"
            )
        worktrees_base = (state.get("repo") or {}).get("worktrees_base")
        if not worktrees_base:
            worktrees_base = str(
                sk_state.default_worktrees_base(
                    str(canonical_path), state.get("run_id") or run_dir.name
                )
            )
        docs_wt = Path(worktrees_base).expanduser() / f"{unit_id}-docs"
        pending = unit.get("documentation_sync")
        if not isinstance(pending, dict):
            pending = {}
        started_at = pending.get("started_at") or sk_state.now_local()
        existing_evidence = (
            dict(unit.get("delivery_evidence"))
            if isinstance(unit.get("delivery_evidence"), dict)
            and unit.get("delivery_evidence")
            else None
        )
        if existing_evidence and _unit_closed_at(
            config, canonical_path, main_sha, unit_id
        ):
            pending_branch = pending.get("branch") or branch or None
            pending_wt = (
                Path(pending["worktree"])
                if isinstance(pending.get("worktree"), str) and pending.get("worktree")
                else (docs_wt if pending_branch else None)
            )
            warnings = (
                _cleanup_docs_worktree(
                    canonical_path,
                    pending_wt,
                    pending_branch,
                    main_branch,
                    expected_wt=docs_wt,
                )
                if pending_branch
                else []
            )

            def finish_reconciled(state_):
                target = _find_unit(state_, unit_id)
                target["status"] = "merged"
                target["documentation_synced"] = True
                target["documentation_sync"] = {
                    **(pending if isinstance(pending, dict) else {}),
                    "status": "synced",
                    "branch": pending_branch,
                    "worktree": str(pending_wt) if pending_wt else None,
                    "head": pending.get("head"),
                    "pr": pending.get("pr", existing_evidence.get("pr")),
                    "merged_at": pending.get(
                        "merged_at", existing_evidence.get("merged_at")
                    ),
                    "started_at": started_at,
                    "reconciled_at": sk_state.now_local(),
                    "updated_at": sk_state.now_local(),
                }

            _mutate_state(run_dir, finish_reconciled)
            return {
                "ok": True,
                "strategy": POST_MERGE_STRATEGY,
                "unit": unit_id,
                "status": "synced",
                "needs_review": False,
                "documentation_synced": True,
                "reconciled": True,
                "delivery_evidence": existing_evidence,
                "branch": pending_branch,
                "worktree": str(pending_wt) if pending_wt else None,
                "head": pending.get("head"),
                "changed": list(pending.get("changed") or []),
                "pr": pending.get("pr", existing_evidence.get("pr")),
                "merged_at": pending.get(
                    "merged_at", existing_evidence.get("merged_at")
                ),
                "warnings": warnings,
            }
        if existing_evidence:
            evidence = dict(existing_evidence)
            evidence.setdefault("main_sha", main_sha)
            evidence.setdefault("pr", pr_number)
            evidence.setdefault("merged_at", merged_at)
            evidence.setdefault(
                "evidence",
                f"PR #{pr_number} mesclado em {merged_at or main_sha} "
                f"(main {main_sha[:12]})",
            )
        else:
            evidence = {
                "main_sha": main_sha,
                "pr": pr_number,
                "merged_at": merged_at,
                "evidence": f"PR #{pr_number} mesclado em {merged_at or main_sha} "
                f"(main {main_sha[:12]})",
            }
        if not template:
            raise DoneError(
                "sync_branch", "branches.docs ausente no adaptador para post_merge_docs_branch"
            )
        if sk_config.is_main_branch(branch, config) or not branch:
            raise DoneError(
                "sync_branch", f"branches.docs rendeu branch inválida: {branch!r}"
            )

        def record_start(state_):
            target = _find_unit(state_, unit_id)
            target["status"] = "implemented"
            target["delivery_evidence"] = evidence
            target["documentation_synced"] = False
            target["documentation_sync"] = {
                "status": "syncing",
                "branch": branch,
                "worktree": str(docs_wt),
                "started_at": started_at,
                "updated_at": sk_state.now_local(),
            }

        _mutate_state(run_dir, record_start)

        def record_failure(exc: DoneError):
            def mutate(state_):
                target = _find_unit(state_, unit_id)
                target["status"] = "implemented"
                target["documentation_synced"] = False
                current = target.get("documentation_sync")
                if not isinstance(current, dict):
                    current = {}
                current.update(
                    status="failed",
                    branch=branch,
                    worktree=str(docs_wt),
                    check=exc.check,
                    detail=exc.detail,
                    missing=list(exc.missing),
                    updated_at=sk_state.now_local(),
                )
                target["documentation_sync"] = current

            try:
                _mutate_state(run_dir, mutate)
            except Exception:
                pass

        try:
            result = _sync_docs_after_start(
                run_dir=run_dir,
                unit_id=unit_id,
                unit=unit,
                state=state,
                config=config,
                canonical_path=canonical_path,
                main_sha=main_sha,
                evidence=evidence,
                branch=branch,
                docs_wt=docs_wt,
                pending=pending,
                started_at=started_at,
                main_branch=main_branch,
            )
            return result
        except DoneError as exc:
            record_failure(exc)
            raise


def _sync_docs_after_start(
    *,
    run_dir: Path,
    unit_id: str,
    unit: dict,
    state: dict,
    config: dict,
    canonical_path: Path,
    main_sha: str,
    evidence: dict,
    branch: str,
    docs_wt: Path,
    pending: dict,
    started_at: str,
    main_branch: str = "main",
):
    pending_branch = pending.get("branch") == branch
    pending_wt = pending.get("worktree") == str(docs_wt) and docs_wt.is_dir()
    reuse = bool(pending_branch and pending_wt)
    existing_branch = _rev(canonical_path, f"refs/heads/{branch}")
    if docs_wt.exists() or existing_branch:
        if not reuse:
            raise DoneError(
                "sync_branch_exists",
                f"branch/worktree documental já existe para {unit_id}: {branch} ({docs_wt})",
            )
    if reuse:
        if not _worktree_listed(canonical_path, docs_wt):
            raise DoneError(
                "sync_worktree",
                f"worktree documental registrada não está listada no Git: {docs_wt}",
            )
        if _branch_of(docs_wt) != branch:
            raise DoneError(
                "sync_worktree",
                f"worktree documental {docs_wt} não está na branch {branch}",
            )
        if _dirty_files(docs_wt):
            raise DoneError(
                "sync_worktree",
                f"worktree documental {docs_wt} está suja; preserve ou limpe antes de repetir",
            )
    else:
        docs_wt.parent.mkdir(parents=True, exist_ok=True)
        added = _git(
            canonical_path,
            "worktree",
            "add",
            "--no-track",
            "-b",
            branch,
            str(docs_wt),
            main_sha,
        )
        if added.returncode != 0:
            raise DoneError(
                "sync_worktree",
                f"git worktree add da branch documental falhou:\n{_tail(added)}",
            )
    source_path = str(unit.get("path") or "").strip()
    if not source_path:
        try:
            _, _, resolved, _ = _resolve_unit(config, canonical_path, main_sha, unit_id)
            source_path = str(resolved.get("source_path") or "")
        except DoneError:
            source_path = ""
    if not source_path:
        raise DoneError(
            "sync_unit_path", f"caminho da unidade {unit_id} ausente no estado/parser"
        )
    rel = Path(source_path)
    if rel.is_absolute() or ".." in rel.parts:
        raise DoneError(
            "sync_unit_path", f"caminho da unidade inválido: {source_path!r}"
        )
    head_sha = _rev(docs_wt, "HEAD")
    already_committed = False
    if reuse:
        try:
            check_unit(
                unit_id,
                docs_wt,
                config=config,
                ref="HEAD",
                base=main_sha,
            )
            already_committed = True
        except DoneError:
            already_committed = False
    if not already_committed:
        _edit_unit_file(config, docs_wt, unit_id, source_path)
        if not _dirty_files(docs_wt):
            raise DoneError(
                "sync_edit",
                f"edição de {source_path} não alterou nenhum arquivo em {docs_wt}",
            )
        add = _git(docs_wt, "add", "-A")
        if add.returncode != 0:
            raise DoneError("sync_commit", f"git add falhou:\n{_tail(add)}")
        commit = _run(_commit_message(config, state, unit_id), docs_wt)
        if commit.returncode != 0:
            raise DoneError(
                "sync_commit", f"git commit documental falhou:\n{_tail(commit)}"
            )
        head_sha = _rev(docs_wt, "HEAD")
    if not head_sha:
        raise DoneError("sync_commit", "worktree documental sem HEAD")
    try:
        check_unit(
            unit_id,
            docs_wt,
            config=config,
            ref=head_sha,
            base=main_sha,
        )
    except DoneError as exc:
        raise DoneError(
            "sync_not_delivered",
            f"{unit_id} não aparece como entregue no commit documental: {exc.detail}",
            missing=exc.missing,
        ) from exc
    changed = _changed_between(docs_wt, main_sha, head_sha)
    if not changed:
        raise DoneError("sync_gate", "diff documental vazio")
    allowed = (
        ((config.get("delivery") or {}).get("post_merge") or {}).get("allowed_paths")
        or []
    )
    violations = [path for path in changed if not _path_allowed(path, allowed)]
    if violations:
        raise DoneError(
            "sync_gate",
            "diff documental toca caminho(s) fora de delivery.post_merge.allowed_paths: "
            + ", ".join(violations),
            missing=violations,
        )
    gate = (
        ((config.get("delivery") or {}).get("post_merge") or {}).get("gate")
        or "review_required"
    )
    if gate == "review_required":
        def needs_review(state_):
            target = _find_unit(state_, unit_id)
            target["status"] = "implemented"
            target["documentation_synced"] = False
            target["documentation_sync"] = {
                "status": "needs_review",
                "branch": branch,
                "worktree": str(docs_wt),
                "head": head_sha,
                "changed": changed,
                "gate": gate,
                "started_at": started_at,
                "updated_at": sk_state.now_local(),
            }

        _mutate_state(run_dir, needs_review)
        return {
            "ok": True,
            "strategy": POST_MERGE_STRATEGY,
            "unit": unit_id,
            "status": "needs_review",
            "needs_review": True,
            "documentation_synced": False,
            "delivery_evidence": evidence,
            "branch": branch,
            "worktree": str(docs_wt),
            "head": head_sha,
            "changed": changed,
            "gate": gate,
        }
    merged = _publish_and_merge(
        config,
        docs_wt,
        branch,
        head_sha,
        unit_id,
        evidence,
        pending,
        base_branch=main_branch,
    )
    if merged["status"] == "pending":
        def record_pending(state_):
            target = _find_unit(state_, unit_id)
            target["status"] = "implemented"
            target["documentation_synced"] = False
            target["documentation_sync"] = {
                "status": "pending",
                "branch": branch,
                "worktree": str(docs_wt),
                "head": head_sha,
                "changed": changed,
                "pr": merged["pr"],
                "started_at": started_at,
                "updated_at": sk_state.now_local(),
            }

        _mutate_state(run_dir, record_pending)
        return {
            "ok": True,
            "strategy": POST_MERGE_STRATEGY,
            "unit": unit_id,
            "status": "pending",
            "needs_review": False,
            "documentation_synced": False,
            "delivery_evidence": evidence,
            "branch": branch,
            "worktree": str(docs_wt),
            "head": head_sha,
            "changed": changed,
            "pr": merged["pr"],
        }

    def finish(state_):
        target = _find_unit(state_, unit_id)
        target["status"] = "merged"
        target["documentation_synced"] = True
        target["documentation_sync"] = {
            "status": "synced",
            "branch": branch,
            "worktree": str(docs_wt),
            "head": head_sha,
            "changed": changed,
            "pr": merged["pr"],
            "merged_at": merged.get("merged_at"),
            "merge_commit": merged.get("merge_commit"),
            "started_at": started_at,
            "updated_at": sk_state.now_local(),
        }

    _mutate_state(run_dir, finish)
    warnings = _cleanup_docs_worktree(
        canonical_path, docs_wt, branch, main_branch, expected_wt=docs_wt
    )
    return {
        "ok": True,
        "strategy": POST_MERGE_STRATEGY,
        "unit": unit_id,
        "status": "synced",
        "needs_review": False,
        "documentation_synced": True,
        "delivery_evidence": evidence,
        "branch": branch,
        "worktree": str(docs_wt),
        "head": head_sha,
        "changed": changed,
        "pr": merged["pr"],
        "merged_at": merged.get("merged_at"),
        "warnings": warnings,
    }


# ---------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sk_done.py", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_check = sub.add_parser("check", help="verifica entrega da unidade no ref contra a base")
    p_check.add_argument("--unit", required=True)
    p_check.add_argument("--worktree", required=True)
    p_check.add_argument("--ref", help="ref Git a verificar (default HEAD)")
    p_check.add_argument("--base", help="ref base para diff (default queue.ref/origin/<main_branch>)")
    p_check.add_argument("--config", help="caminho explícito do adaptador .skipper.toml")
    p_sync = sub.add_parser("sync-docs", help="sincroniza a documentação pós-merge da unidade")
    p_sync.add_argument("--run", required=True)
    p_sync.add_argument("--unit", required=True)
    p_sync.add_argument("--config", help="caminho explícito do adaptador .skipper.toml")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "check":
            config = None
            if args.config:
                try:
                    config = sk_config.load_config(
                        args.worktree, config=args.config
                    )
                except sk_config.ConfigError as exc:
                    raise DoneError("on_done_config", str(exc)) from exc
            result = check_unit(
                args.unit,
                args.worktree,
                config=config,
                ref=args.ref,
                base=args.base,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        config = None
        if args.config:
            try:
                config = sk_config.load_config(config=args.config)
            except sk_config.ConfigError as exc:
                raise DoneError("sync_config", str(exc)) from exc
        result = sync_docs(
            args.run,
            args.unit,
            config=config,
            lock_delivery=True,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except DoneError as exc:
        payload = {
            "ok": False,
            "unit": getattr(args, "unit", None),
            "check": exc.check,
            "detail": exc.detail,
            "missing": exc.missing,
        }
        payload.update(exc.extra)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 1
    except sk_config.ConfigError as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "unit": getattr(args, "unit", None),
                    "check": "config",
                    "detail": str(exc),
                    "missing": [],
                },
                ensure_ascii=False,
            )
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
