#!/usr/bin/env python3
"""Varredura de higiene Git pós-merge, independente do `state.json` de um run específico.

Uso:
  sk_sweep.py --repo <abs> [--apply] [--json]

Resolve o motivo documentado em `skill/references/entrega.md` ("limpeza pós-merge"): quando
`sk_unit.py merge`/`reconcile` não consegue limpar no ato (checkout principal ocupado, em
outra branch, sujo), a limpeza vira só aviso + `pending`/`cleanup_pending` e nada mais tenta
de novo sozinho. Este comando não depende do estado daquele run: varre o repositório Git
direto, comparando com `origin/<main_branch>` e com os `state.json` que encontrar.

Sem `--apply`, só coleta e planeja: nada é removido, mesmo havendo candidatos elegíveis. Com
`--apply`, os critérios são reavaliados do zero (não reaproveita um plano anterior) e a
remoção é aplicada nesta ordem, reconferindo cada item imediatamente antes de tocar nele:
  1. registros de worktree órfãos (`prunable`: diretório já não existe, só a entrada em
     `.git/worktrees/` ficou), cuja branch também tem prova de merge — `git worktree remove
     <path>` por entrada;
  2. worktrees ainda presentes, cuja proveniência bate com `open`, que estão limpas e cuja
     branch tem prova de merge;
  3. branch local, nunca com `-D` (sempre `git branch -d`, que já recusa branch não mesclada
     ou em uso; o upstream configurado é apontado para `origin/<main>` antes e restaurado via
     `git config` se a remoção for recusada);
  4. branch remota, por `git push --force-with-lease=refs/heads/<branch>:<sha> origin
     :refs/heads/<branch>` — aqui o lease só ACRESCENTA segurança (recusa se alguém empurrou
     commit novo depois do plano), nunca é usado para contornar nada. Delete remoto exige
     ainda, via `gh` (`--limit 100`, `--repo` quando `origin` é GitHub): PR mesclado com o
     head exato e base `<main_branch>`, e nenhum PR aberto usando a branch como head OU como
     base (PR empilhado). `gh` indisponível/falho: a branch remota fica (com aviso), a local
     pode seguir.

Critérios (fail-closed), todos exigidos para qualquer remoção:
  - prova de merge em `origin/<main_branch>`: o tip está em `rev-list origin/<main>` e FORA de
    `rev-list --first-parent origin/<main>` (entrou pelo segundo pai de um merge de verdade;
    exclui fast-forward, squash, rebase e branch vazia recém-criada);
  - nome dentro do escopo: casa um padrão de `[branches]`/default com `{id}` ou `{num}`, OU
    está registrado em `queue[].branch` de algum `state.json` deste repositório (padrão só com
    `{slug}` não identifica unidade e não conta);
  - fora de uso: não é a branch atual do checkout principal nem de nenhuma worktree listada
    (worktree com problema fica "em uso": a branch não é tocada enquanto a worktree não sai);
  - unidade registrada (quando existe) com `status` em `("merged", "skipped")`, sem
    `documentation_synced == false` pendente, e perfil resolvido diferente de
    `android_candidate` (inclusive unidade legada sem `delivery_profile` e plataforma
    `android`; perfil inválido/desconhecido é preservado) — o perfil Android preserva
    worktree/branch mesclada de propósito (`skill/references/entrega.md`) e NUNCA é removido
    por este comando;
  - worktree com proveniência de `open` batendo (nunca uma worktree que o autor criou à mão) e
    dentro de uma base de worktrees conhecida (`state.repo.worktrees_base` de algum run deste
    repositório, com fallback `sk_state.default_worktrees_base` quando `null`, ou o prefixo
    padrão `<repo>-worktrees`), limpa (sem alteração não commitada) e com branch mesclada;
  - qualquer `state.json` ilegível, symlink quebrado, não-objeto, sem `repo.canonical_dir`
    ou com `queue` inválido sob as raízes varridas (`SKIPPER_EXEC_ROOT`/`ACHEI_EXEC_ROOT`,
    `paths.state_root` e `paths.legacy_state_roots`) bloqueia a varredura inteira (zero
    remoções) — nunca "conserto" silencioso; diretório de raiz inexistente é aceitável
    (projeto sem run ainda), mas raiz existente ilegível bloqueia.
Nunca usa `--force` nem `-D`. Worktree suja, com HEAD solto ou travada (`git worktree lock`):
nunca remove, só relata.

Saída: `{command, schema, repo, applied, status, removed, candidates, kept, warnings, ok,
exit_code}`. `status`: `clean` (nada a fazer) · `pending` (só plano com candidatos, ou apply
que não removeu nenhum candidato planejado por proteção como `pr_unverified`/`dirty`, com
avisos) · `swept` (aplicado, removeu itens sem falha de remoção) · `partial` (aplicado,
removeu algo mas outro item falhou) · `blocked` (não deu para coletar com segurança, ou toda
tentativa de remoção falhou) · `busy` (trava de merge ocupada por outro processo). Exit: 0 em
`clean`/`pending`/`swept` (inclusive com itens mantidos por regra normal) · 1 em
`blocked`/`busy`/`partial` · 2 em uso/adaptador inválido (em `--json`, devolve envelope de erro).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path

import delivery_profiles
import sk_config
import sk_merge_lock
import sk_state
import sk_unit
from sk_unit_core import Usage

SCHEMA = 1
ANDROID_PROFILE = "android_candidate"
GH_PR_LIMIT = 100
GITHUB_REMOTE_RE = re.compile(
    r"^(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)"
    r"([^/\s]+/[^/\s]+?)(?:\.git)?/?$"
)

# Motivos de `kept` que significam "tentei e não consegui" (viram exit 1); os demais são
# proteções normais (fora de escopo, em uso, não mesclada, Android preservado etc.) e não
# impedem `exit_code == 0`.
FAILURE_REASONS = {
    "prune_failed",
    "remove_failed",
    "delete_refused",
    "upstream_failed",
    "changed_since_plan",
}

_KEEP_PRIORITY = {
    None: 0,
    "docs_sync_pending": 1,
    "active_run": 2,
    "android_preserved": 3,
    "unknown_profile": 4,
}


class Blocked(Exception):
    """Coleta interrompida: ambiente/estado não permite planejar com segurança (zero remoções)."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


# ---------------------------------------------------------------- primitivas


def _parse_worktrees(stdout: str) -> list[dict]:
    items, cur = [], {}
    for ln in stdout.splitlines():
        if not ln.strip():
            if cur:
                items.append(cur)
            cur = {}
        else:
            key, _, val = ln.partition(" ")
            cur[key] = val
    if cur:
        items.append(cur)
    for item in items:
        item["path_real"] = os.path.realpath(item.get("worktree", ""))
        b = item.get("branch", "")
        item["branch_name"] = b[len("refs/heads/"):] if b.startswith("refs/heads/") else None
    return items


def _expand_root(raw: str, canonical: Path) -> Path:
    text = os.path.expandvars(str(raw))
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = (canonical / path).resolve()
    return path


def _within_any_base(path: Path, bases) -> bool:
    try:
        resolved = path.resolve()
    except (OSError, ValueError):
        return False
    for base in bases:
        if resolved == base:
            continue
        try:
            resolved.relative_to(base)
            return True
        except ValueError:
            continue
    return False


def _scope_patterns(config: dict):
    branches_cfg = config.get("branches") or {}
    patterns = []
    for kind in ("story", "bug", "task", "spike", "docs"):
        raw = branches_cfg.get(kind) or sk_unit.DEFAULT_BRANCH_PATTERNS.get(kind, "")
        raw = str(raw or "").strip()
        if not raw or ("{id}" not in raw and "{num}" not in raw):
            continue
        regex = sk_unit.branch_pattern_scope_regex(raw)
        if regex is not None:
            patterns.append(regex)
    return patterns


def _in_scope(name: str, patterns, registered_branches) -> bool:
    if name in registered_branches:
        return True
    return any(pattern.match(name) for pattern in patterns)


def _unit_kept_reason(unit: dict, config: dict) -> str | None:
    """None = elegível (quanto à unidade); senão, o motivo para manter intocado."""
    facets = unit.get("facets") if isinstance(unit.get("facets"), dict) else {}
    platform = None
    if unit.get("platform") is None and facets.get("platform") is not None:
        platform = str(facets.get("platform") or "").strip().lower()
    try:
        profile = delivery_profiles.resolve_profile(config, unit, platform=platform)
    except delivery_profiles.ProfileError:
        return "unknown_profile"
    if profile.name == ANDROID_PROFILE:
        return "android_preserved"
    status = unit.get("status")
    if status not in ("merged", "skipped"):
        return "active_run"
    if status == "merged" and unit.get("documentation_synced", True) is False:
        return "docs_sync_pending"
    return None


def _merge_proof(canonical, sha, origin_main, first_parent_shas) -> bool:
    if not sha or sha in first_parent_shas:
        return False
    return sk_unit.is_ancestor(canonical, sha, origin_main)


def _input_error_payload(repo: str | None, message: str) -> dict:
    return {
        "command": "sweep",
        "schema": SCHEMA,
        "repo": repo,
        "ok": False,
        "exit_code": 2,
        "error": message,
        "counts": {"ok": 0, "warn": 0, "fail": 0},
        "items": [],
    }


def _git_config_get(canonical: Path, key: str) -> str | None:
    proc = sk_unit.git(canonical, "config", "--get", key)
    if proc.returncode != 0:
        return None
    val = (proc.stdout or "").strip()
    return val or None


def _restore_branch_upstream(
    canonical: Path, name: str, prev_remote: str | None, prev_merge: str | None
) -> str | None:
    """Restaura `branch.<name>.remote`/`.merge` exatos. Devolve erro ou None."""
    errors = []
    for suffix, prev in (("remote", prev_remote), ("merge", prev_merge)):
        key = f"branch.{name}.{suffix}"
        if prev is not None:
            proc = sk_unit.git(canonical, "config", key, prev)
            if proc.returncode != 0:
                errors.append(f"{key}: {sk_unit.tail(proc, 3)}")
        else:
            proc = sk_unit.git(canonical, "config", "--unset-all", key)
            if proc.returncode not in (0, 5):
                errors.append(f"{key} unset: {sk_unit.tail(proc, 3)}")
    return "; ".join(errors) if errors else None


def _github_repo_slug(canonical: Path) -> str | None:
    proc = sk_unit.git(canonical, "remote", "get-url", "origin")
    if proc.returncode != 0:
        return None
    url = (proc.stdout or "").strip()
    match = GITHUB_REMOTE_RE.match(url)
    return match.group(1) if match else None


# ---------------------------------------------------------------- 1. coleta


def _candidate_state_roots(canonical: Path, config: dict) -> list[Path]:
    roots: list[Path] = []
    env_root = os.environ.get("SKIPPER_EXEC_ROOT") or os.environ.get("ACHEI_EXEC_ROOT")
    if isinstance(env_root, str) and env_root.strip():
        roots.append(_expand_root(env_root, canonical))
    paths_cfg = config.get("paths") or {}
    state_root_raw = paths_cfg.get("state_root")
    if isinstance(state_root_raw, str) and state_root_raw.strip():
        roots.append(_expand_root(state_root_raw, canonical))
    for raw in paths_cfg.get("legacy_state_roots") or ():
        if isinstance(raw, str) and raw.strip():
            roots.append(_expand_root(raw, canonical))
    return roots


def _scan_states(canonical: Path, config: dict) -> dict:
    canonical_real = canonical.resolve()
    roots = _candidate_state_roots(canonical, config)
    seen_roots: set[Path] = set()

    registered_branches: set[str] = set()
    branch_records: dict[str, dict] = {}
    known_worktree_bases: set[Path] = set()

    for root in roots:
        try:
            root_resolved = root.resolve()
        except (OSError, ValueError):
            root_resolved = root
        if root_resolved in seen_roots:
            continue
        seen_roots.add(root_resolved)
        try:
            st = root.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise Blocked("state_unreadable", f"{root}: {exc}") from exc
        if not stat.S_ISDIR(st.st_mode):
            raise Blocked("state_unreadable", f"{root}: não é um diretório")
        try:
            children = sorted(root.iterdir())
        except OSError as exc:
            raise Blocked("state_unreadable", f"{root}: {exc}") from exc
        for child in children:
            state_path = child / "state.json"
            try:
                lst = os.lstat(state_path)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise Blocked("state_unreadable", f"{state_path}: {exc}") from exc
            if stat.S_ISLNK(lst.st_mode):
                try:
                    target_st = os.stat(state_path)
                except OSError as exc:
                    raise Blocked("state_unreadable", f"{state_path}: symlink inválido ({exc})") from exc
                if not stat.S_ISREG(target_st.st_mode):
                    raise Blocked("state_unreadable", f"{state_path}: symlink não aponta para arquivo regular")
            elif not stat.S_ISREG(lst.st_mode):
                raise Blocked("state_unreadable", f"{state_path}: não é arquivo regular")
            try:
                data = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise Blocked("state_unreadable", f"{state_path}: {exc}") from exc
            if not isinstance(data, dict):
                raise Blocked("state_unreadable", f"{state_path}: não é um objeto JSON")
            repo_info = data.get("repo")
            if not isinstance(repo_info, dict):
                raise Blocked("state_unreadable", f"{state_path}: repo ausente ou inválido")
            repo_canonical = repo_info.get("canonical_dir")
            if not isinstance(repo_canonical, str) or not repo_canonical.strip():
                raise Blocked("state_unreadable", f"{state_path}: repo.canonical_dir ausente ou inválido")
            try:
                if Path(repo_canonical).expanduser().resolve() != canonical_real:
                    continue
            except (OSError, ValueError) as exc:
                raise Blocked("state_unreadable", f"{state_path}: repo.canonical_dir inválido ({exc})") from exc
            raw_queue = data.get("queue")
            if raw_queue is None:
                queue_items = []
            elif isinstance(raw_queue, list):
                queue_items = raw_queue
            else:
                raise Blocked("state_unreadable", f"{state_path}: queue deve ser lista")
            base = repo_info.get("worktrees_base")
            if isinstance(base, str) and base.strip():
                worktrees_base = base
            else:
                run_id = data.get("run_id") if isinstance(data.get("run_id"), str) and data.get("run_id").strip() else child.name
                worktrees_base = str(sk_state.default_worktrees_base(str(canonical_real), run_id))
            try:
                known_worktree_bases.add(Path(worktrees_base).expanduser().resolve())
            except (OSError, ValueError):
                pass
            for unit in queue_items:
                if not isinstance(unit, dict):
                    raise Blocked("state_unreadable", f"{state_path}: item de queue não é objeto")
                branch = unit.get("branch")
                if isinstance(branch, str) and branch.strip():
                    registered_branches.add(branch)
                    candidate = {
                        "run_dir": child,
                        "unit": unit,
                        "worktrees_base": worktrees_base,
                    }
                    existing = branch_records.get(branch)
                    if existing is None or (
                        _KEEP_PRIORITY[_unit_kept_reason(unit, config)]
                        >= _KEEP_PRIORITY[_unit_kept_reason(existing["unit"], config)]
                    ):
                        branch_records[branch] = candidate

    known_worktree_bases.add(canonical.parent / f"{canonical.name}-worktrees")
    return {
        "registered_branches": registered_branches,
        "branch_records": branch_records,
        "known_worktree_bases": known_worktree_bases,
    }


def collect(canonical: Path, config: dict) -> dict:
    main_branch = sk_config.main_branch(config)
    origin_main = f"origin/{main_branch}"

    fetch = sk_unit.git(canonical, "fetch", "--prune", "origin")
    if fetch.returncode != 0:
        raise Blocked("fetch_failed", sk_unit.tail(fetch, 5))

    main_sha = sk_unit.rev(canonical, origin_main)
    if not main_sha:
        raise Blocked("main_missing", f"{origin_main} não encontrada após o fetch")

    ls_remote = sk_unit.git(canonical, "ls-remote", "--heads", "origin")
    if ls_remote.returncode != 0:
        raise Blocked("ls_remote_failed", sk_unit.tail(ls_remote, 5))
    remote_branches = {}
    for ln in sk_unit.lines(ls_remote):
        sha, _, ref = ln.partition("\t")
        if ref.startswith("refs/heads/"):
            remote_branches[ref[len("refs/heads/"):]] = sha

    refs = sk_unit.git(
        canonical, "for-each-ref", "--format=%(refname:short)%09%(objectname)", "refs/heads"
    )
    if refs.returncode != 0:
        raise Blocked("local_refs_failed", sk_unit.tail(refs, 5))
    local_branches = {}
    for ln in sk_unit.lines(refs):
        name, _, sha = ln.partition("\t")
        local_branches[name] = sha

    wt_proc = sk_unit.git(canonical, "worktree", "list", "--porcelain")
    if wt_proc.returncode != 0:
        raise Blocked("worktree_list_failed", sk_unit.tail(wt_proc, 5))
    worktrees = _parse_worktrees(wt_proc.stdout or "")

    first_parent = sk_unit.git(canonical, "rev-list", "--first-parent", origin_main)
    if first_parent.returncode != 0:
        raise Blocked("first_parent_failed", sk_unit.tail(first_parent, 5))
    first_parent_shas = set(sk_unit.lines(first_parent))

    current_branch = sk_unit.branch_of(canonical)

    data = {
        "main_branch": main_branch,
        "origin_main": origin_main,
        "main_sha": main_sha,
        "remote_branches": remote_branches,
        "local_branches": local_branches,
        "worktrees": worktrees,
        "first_parent_shas": first_parent_shas,
        "current_branch": current_branch,
    }
    data.update(_scan_states(canonical, config))
    return data


# ---------------------------------------------------------------- 2. plano


def build_plan(canonical: Path, config: dict, data: dict) -> dict:
    origin_main = data["origin_main"]
    first_parent_shas = data["first_parent_shas"]
    local_branches = data["local_branches"]
    remote_branches = data["remote_branches"]
    branch_records = data["branch_records"]
    registered_branches = data["registered_branches"]
    known_bases = data["known_worktree_bases"]
    canonical_real = os.path.realpath(canonical)

    patterns = _scope_patterns(config)
    kept: list[dict] = []
    orphan_worktrees: list[dict] = []
    live_worktrees: list[dict] = []
    blocked_branches: set[str] = set()

    for entry in data["worktrees"]:
        if entry["path_real"] == canonical_real:
            continue
        branch = entry.get("branch_name")
        label = branch or f"(worktree sem branch: {entry.get('worktree')})"
        if "locked" in entry:
            kept.append({"kind": "worktree", "name": label, "reason": "locked"})
            if branch:
                blocked_branches.add(branch)
            continue
        if "detached" in entry:
            kept.append({"kind": "worktree", "name": label, "reason": "detached"})
            continue
        if not branch:
            kept.append({"kind": "worktree", "name": label, "reason": "no_branch"})
            continue
        record = branch_records.get(branch)
        if record is None:
            kept.append({"kind": "worktree", "name": branch, "reason": "not_registered"})
            blocked_branches.add(branch)
            continue
        unit = record["unit"]
        reason = _unit_kept_reason(unit, config)
        if reason:
            kept.append({"kind": "worktree", "name": branch, "reason": reason})
            blocked_branches.add(branch)
            continue
        owned = sk_unit.worktree_provenance_matches(
            unit.get("worktree_provenance"), unit.get("worktree"), branch, record.get("worktrees_base")
        )
        registered_real = None
        wt_raw = unit.get("worktree")
        if isinstance(wt_raw, str) and wt_raw.strip():
            registered_real = os.path.realpath(wt_raw)
        if not owned or registered_real != entry["path_real"]:
            kept.append({"kind": "worktree", "name": branch, "reason": "not_owned"})
            blocked_branches.add(branch)
            continue
        if not _within_any_base(Path(entry["path_real"]), known_bases):
            kept.append({"kind": "worktree", "name": branch, "reason": "outside_worktree_root"})
            blocked_branches.add(branch)
            continue
        branch_sha = local_branches.get(branch)
        if not branch_sha or not _merge_proof(canonical, branch_sha, origin_main, first_parent_shas):
            kept.append({"kind": "worktree", "name": branch, "reason": "not_merged"})
            blocked_branches.add(branch)
            continue
        if "prunable" in entry:
            orphan_worktrees.append({"path": entry.get("worktree"), "branch": branch, "sha": branch_sha})
            continue
        status = sk_unit.git(entry["worktree"], "status", "--porcelain")
        if status.returncode != 0:
            kept.append({"kind": "worktree", "name": branch, "reason": "unreadable"})
            blocked_branches.add(branch)
            continue
        if (status.stdout or "").strip():
            kept.append({"kind": "worktree", "name": branch, "reason": "dirty"})
            blocked_branches.add(branch)
            continue
        live_worktrees.append({"path": entry.get("worktree"), "branch": branch, "sha": branch_sha})

    local_candidates: list[dict] = []
    remote_candidates: list[dict] = []
    for name in sorted(set(local_branches) | set(remote_branches)):
        if sk_config.is_main_branch(name, config):
            continue
        record = branch_records.get(name)
        unit = record["unit"] if record else None
        reason = _unit_kept_reason(unit, config) if unit else None
        if reason is None and (name in blocked_branches or name == data["current_branch"]):
            reason = "in_use"
        if reason is None and not _in_scope(name, patterns, registered_branches):
            reason = "out_of_scope"
        if reason is not None:
            if name in local_branches:
                kept.append({"kind": "local_branch", "name": name, "reason": reason})
            if name in remote_branches:
                kept.append({"kind": "remote_branch", "name": name, "reason": reason})
            continue
        local_sha = local_branches.get(name)
        if local_sha is not None:
            if _merge_proof(canonical, local_sha, origin_main, first_parent_shas):
                local_candidates.append({"name": name, "sha": local_sha})
            else:
                kept.append({"kind": "local_branch", "name": name, "reason": "not_merged"})
        remote_sha = remote_branches.get(name)
        if remote_sha is not None:
            if _merge_proof(canonical, remote_sha, origin_main, first_parent_shas):
                remote_candidates.append({"name": name, "sha": remote_sha})
            else:
                kept.append({"kind": "remote_branch", "name": name, "reason": "not_merged"})

    return {
        "orphan_worktrees": orphan_worktrees,
        "worktrees": live_worktrees,
        "local_branches": local_candidates,
        "remote_branches": remote_candidates,
        "kept": kept,
    }


# ---------------------------------------------------------------- 3. aplicação


def _gh_pr_list(canonical: Path, repo_slug: str | None, *args) -> list[dict]:
    cmd = ["pr", "list"]
    if repo_slug:
        cmd.extend(["--repo", repo_slug])
    cmd.extend(["--limit", str(GH_PR_LIMIT), *args])
    data = sk_unit.gh_json(canonical, *cmd)
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ValueError("resposta de gh pr list não é lista de objetos")
    return data


def _remote_delete_safe(canonical: Path, branch: str, sha: str, config: dict) -> tuple[bool, str | None]:
    main_branch = sk_config.main_branch(config)
    repo_slug = _github_repo_slug(canonical)
    try:
        merged = _gh_pr_list(
            canonical, repo_slug, "--head", branch, "--state", "merged",
            "--json", "number,headRefOid,baseRefName",
        )
        if not any(
            p.get("headRefOid") == sha and p.get("baseRefName") == main_branch
            for p in merged
        ):
            return False, f"nenhum PR mesclado em {main_branch} com head exato {sha[:12]}"
        open_head = _gh_pr_list(
            canonical, repo_slug, "--head", branch, "--state", "open", "--json", "number"
        )
        if open_head:
            return False, "há PR aberto usando a branch como head"
        open_base = _gh_pr_list(
            canonical, repo_slug, "--base", branch, "--state", "open", "--json", "number"
        )
        if open_base:
            return False, "há PR aberto usando a branch como base"
        return True, None
    except (Usage, ValueError) as exc:
        return False, str(exc)


def apply_plan(canonical: Path, config: dict, planned: dict) -> dict:
    origin_main = f"origin/{sk_config.main_branch(config)}"
    removed: list[dict] = []
    kept: list[dict] = list(planned["kept"])
    warnings: list[str] = []
    unapplied = 0

    for item in planned["orphan_worktrees"]:
        path, branch, sha = item["path"], item.get("branch"), item.get("sha")
        if not branch or not sha or sk_unit.rev(canonical, branch) != sha:
            unapplied += 1
            kept.append({"kind": "worktree", "name": branch or path, "reason": "changed_since_plan"})
            warnings.append(f"worktree órfã {branch or path} mudou desde o plano; mantida")
            continue
        proc = sk_unit.git(canonical, "worktree", "remove", path)
        if proc.returncode == 0:
            removed.append({"kind": "worktree_orphan", "path": path, "branch": branch})
        else:
            unapplied += 1
            kept.append({
                "kind": "worktree", "name": branch or path,
                "reason": "prune_failed", "detail": sk_unit.tail(proc, 5),
            })

    for item in planned["worktrees"]:
        path, branch, sha = item["path"], item["branch"], item.get("sha")
        if not sha or sk_unit.rev(canonical, branch) != sha:
            unapplied += 1
            kept.append({"kind": "worktree", "name": branch, "reason": "changed_since_plan"})
            warnings.append(f"worktree {branch} mudou desde o plano; mantida")
            continue
        status = sk_unit.git(path, "status", "--porcelain")
        if status.returncode != 0 or (status.stdout or "").strip():
            unapplied += 1
            kept.append({"kind": "worktree", "name": branch, "reason": "dirty"})
            warnings.append(f"worktree {branch} ficou suja/ilegível antes da remoção; mantida")
            continue
        proc = sk_unit.git(canonical, "worktree", "remove", path)
        if proc.returncode == 0:
            removed.append({"kind": "worktree", "path": path, "branch": branch})
        else:
            unapplied += 1
            kept.append({
                "kind": "worktree", "name": branch,
                "reason": "remove_failed", "detail": sk_unit.tail(proc, 5),
            })

    for item in planned["local_branches"]:
        name, sha = item["name"], item["sha"]
        if sk_unit.rev(canonical, name) != sha:
            unapplied += 1
            kept.append({"kind": "local_branch", "name": name, "reason": "changed_since_plan"})
            warnings.append(f"branch local {name} mudou desde o plano; mantida")
            continue
        prev_remote = _git_config_get(canonical, f"branch.{name}.remote")
        prev_merge = _git_config_get(canonical, f"branch.{name}.merge")
        set_up = sk_unit.git(canonical, "branch", f"--set-upstream-to={origin_main}", name)
        if set_up.returncode != 0:
            unapplied += 1
            kept.append({
                "kind": "local_branch", "name": name,
                "reason": "upstream_failed", "detail": sk_unit.tail(set_up, 5),
            })
            continue
        proc = sk_unit.git(canonical, "branch", "-d", name)
        if proc.returncode == 0:
            removed.append({"kind": "local_branch", "name": name, "sha": sha})
        else:
            unapplied += 1
            restore_err = _restore_branch_upstream(canonical, name, prev_remote, prev_merge)
            if restore_err:
                warnings.append(f"falha ao restaurar upstream de {name}: {restore_err}")
            kept.append({
                "kind": "local_branch", "name": name,
                "reason": "delete_refused", "detail": sk_unit.tail(proc, 5),
            })

    for item in planned["remote_branches"]:
        name, sha = item["name"], item["sha"]
        try:
            cur_remote = sk_unit.remote_head(canonical, name)
        except Usage as exc:
            unapplied += 1
            kept.append({"kind": "remote_branch", "name": name, "reason": "pr_unverified", "detail": str(exc)})
            warnings.append(f"branch remota {name} não verificada: {exc}")
            continue
        if cur_remote != sha:
            unapplied += 1
            kept.append({"kind": "remote_branch", "name": name, "reason": "changed_since_plan"})
            warnings.append(f"branch remota {name} mudou desde o plano; mantida")
            continue
        safe, detail = _remote_delete_safe(canonical, name, sha, config)
        if not safe:
            unapplied += 1
            kept.append({
                "kind": "remote_branch", "name": name,
                "reason": "pr_unverified", "detail": detail,
            })
            warnings.append(f"branch remota {name} mantida (pr_unverified): {detail}")
            continue
        proc = sk_unit.git(
            canonical, "push", f"--force-with-lease=refs/heads/{name}:{sha}",
            "origin", f":refs/heads/{name}",
        )
        if proc.returncode == 0:
            removed.append({"kind": "remote_branch", "name": name, "sha": sha})
        else:
            unapplied += 1
            kept.append({
                "kind": "remote_branch", "name": name,
                "reason": "delete_refused", "detail": sk_unit.tail(proc, 5),
            })

    return {"removed": removed, "kept": kept, "warnings": warnings, "unapplied": unapplied}


# ---------------------------------------------------------------- orquestração/CLI


def _status_and_exit(applied: bool, planned: dict, outcome: dict | None) -> tuple[str, int]:
    candidates = bool(
        planned["orphan_worktrees"] or planned["worktrees"]
        or planned["local_branches"] or planned["remote_branches"]
    )
    if not applied:
        return ("pending" if candidates else "clean"), 0
    removed = outcome["removed"] if outcome else []
    unapplied = outcome.get("unapplied", 0) if outcome else 0
    failed = [k for k in (outcome["kept"] if outcome else []) if k.get("reason") in FAILURE_REASONS]
    if removed and failed:
        return "partial", 1
    if not removed and failed:
        return "blocked", 1
    if removed:
        return "swept", 0
    if unapplied:
        return "pending", 0
    return "clean", 0


def sweep(repo, *, apply: bool = False, blocking: bool = False) -> dict:
    repo_path = Path(repo).expanduser().resolve()
    if not repo_path.is_dir():
        raise Usage(f"repositório não existe ou não é diretório: {repo_path}")
    config = sk_config.load_config(repo_path)
    common = sk_unit.git(repo_path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common.returncode != 0:
        raise Usage(f"{repo_path} não é um checkout git: {sk_unit.tail(common, 5)}")
    canonical = Path(sk_unit.text(common)).resolve().parent

    try:
        with sk_merge_lock.repository_lock(canonical, config=config, blocking=blocking):
            try:
                data = collect(canonical, config)
            except Blocked as exc:
                return {
                    "command": "sweep", "schema": SCHEMA, "repo": str(canonical), "applied": apply,
                    "status": "blocked", "removed": [], "candidates": None, "kept": [],
                    "warnings": [f"{exc.reason}: {exc.detail}"], "ok": False, "exit_code": 1,
                }
            planned = build_plan(canonical, config, data)
            outcome = apply_plan(canonical, config, planned) if apply else None
            status, exit_code = _status_and_exit(apply, planned, outcome)
            removed = outcome["removed"] if outcome else []
            kept = outcome["kept"] if outcome else planned["kept"]
            warnings = outcome["warnings"] if outcome else []
            candidates = None
            if not apply:
                candidates = {
                    "worktrees_orphan": planned["orphan_worktrees"],
                    "worktrees": planned["worktrees"],
                    "local_branches": planned["local_branches"],
                    "remote_branches": planned["remote_branches"],
                }
            return {
                "command": "sweep", "schema": SCHEMA, "repo": str(canonical), "applied": apply,
                "status": status, "removed": removed, "candidates": candidates, "kept": kept,
                "warnings": warnings, "ok": exit_code == 0, "exit_code": exit_code,
            }
    except sk_merge_lock.LockBusy as exc:
        return {
            "command": "sweep", "schema": SCHEMA, "repo": str(canonical), "applied": apply,
            "status": "busy", "removed": [], "candidates": None, "kept": [],
            "warnings": [str(exc)], "ok": False, "exit_code": 1,
        }
    except ValueError as exc:
        return {
            "command": "sweep", "schema": SCHEMA, "repo": str(canonical), "applied": apply,
            "status": "blocked", "removed": [], "candidates": None, "kept": [],
            "warnings": [f"lock_config_invalid: {exc}"], "ok": False, "exit_code": 1,
        }


def print_human(payload: dict) -> None:
    print(f"sweep {payload['repo']}: {payload['status']}"
          + (" (aplicado)" if payload["applied"] else " (plano)"))
    for item in payload["removed"]:
        print(f"  removido: {item['kind']} {item.get('branch') or item.get('name') or item.get('path')}")
    by_reason: dict[str, list[str]] = {}
    for item in payload["kept"]:
        by_reason.setdefault(item["reason"], []).append(item["name"])
    for reason, names in sorted(by_reason.items()):
        print(f"  mantido ({reason}): {', '.join(names)}")
    for warning in payload["warnings"]:
        print(f"  aviso: {warning}", file=sys.stderr)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="sk_sweep.py", description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", required=True, help="raiz absoluta do repositório do projeto")
    parser.add_argument("--apply", action="store_true", help="aplica as remoções (sem isto, só planeja)")
    parser.add_argument("--json", action="store_true", help="saída JSON")
    args = parser.parse_args(argv)
    try:
        payload = sweep(args.repo, apply=args.apply)
    except (Usage, sk_config.ConfigError) as exc:
        message = str(exc)
        if args.json:
            repo_str = str(Path(args.repo).expanduser())
            print(json.dumps(_input_error_payload(repo_str, message), ensure_ascii=False, indent=2))
        print(f"uso inválido: {message}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print_human(payload)
    return payload["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
