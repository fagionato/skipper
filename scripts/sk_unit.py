#!/usr/bin/env python3
"""Mecânica determinística de uma unidade (US-NNN ou BUG-NNN) do run da `skipper`.

Uso: sk_unit.py <subcomando> --run <RUN_DIR> --unit <US-NNN|BUG-NNN> [opções]

Subcomandos (um por etapa do runbook-execucao.md; cada um faz TODAS as checagens da etapa e para no
primeiro problema com um diagnóstico em JSON):
  open        §1 (pré-existência) + §2 (worktree, bootstrap do adaptador)
  hygiene     checagens mecânicas de review (somente leitura)
  publish     §7.2 portão de identidade e publicação (push com refspec explícito)
  sync-main   §7.1 merge de origin/<main_branch> na branch (nunca rebase; conflito fica com o orquestrador)
  pr          §7.3 portão de completude + PR (reaproveita PR aberto)
  evidence    §5.5 coleta a evidência da suíte pelo perfil de entrega
  artifacts   brief/relatório/revisão da unidade no run dir + `*_path` no estado
  review-report  grava report-reviewer-<chave>-c<ciclo>-r<rodada>.md validado do revisor nativo (ou --stdin)
  design-review  revisão de desenho D-029 (perfil com gate de desenho)
  merge       §7.6 merge do PR pelo perfil + higiene pós-merge
  reconcile   reavalia CI/merge pendente registrado pelo perfil (sem bloquear o turno)
  qa-prepare  §7.5 prepara a QA pelo perfil de entrega
  qa-green    registra o verde do autor e conclui a entrega pelo perfil
  review-final  revisão final identificada (perfil que exige gate final)
  test-gate   gate do candidato no SHA (perfil que exige prova de gate)
  integration-supersede/prepare/checks/complete  integração concorrente (perfil Android)

Saída: UM JSON em stdout: {"ok", "step", "unit", "done": [...], "failed": {"check","detail"}|null, ...}.
Código de saída: 0 ok · 1 checagem do procedimento falhou (o orquestrador decide) · 2 uso/ambiente
· 3 pendente (CI/merge observado sem bloquear; reavalie com `reconcile` ou repetindo o comando).
Contrato completo (JSON, códigos, `pending_ci` e retomada): `skill/references/contrato-saida.md`.
O script nunca força (sem --force, sem rebase), nunca adota o que não é da unidade e nunca troca a
branch do checkout principal por conta própria fora do `qa-prepare`/`qa-green`.
Todos os comandos git/gh/adaptador passam por `run()` (lista de argumentos, sem shell).
Somente biblioteca padrão.

Alvos de patch: `sk_unit.run`, `sk_unit.git`, `sk_unit.gh_json`, `sk_unit.observe_delivery`,
constantes Android (`sk_unit.GRADLE_STOP_POLL_SECONDS` etc.) e os aliases explícitos de
`sk_unit.<nome>`. Cada alias resolve o atributo a cada chamada; os novos alvos equivalentes são
`delivery_profiles.android_candidate.<nome>` e `delivery_profiles.standard.<nome>` (substituir lá
também alcança as chamadas internas). O núcleo compartilhado de exceções/execução fica em
`sk_unit_core.py` (`Fail`, `Usage`, `run`); nenhum nome fora dessa lista é exposto por união.
"""

from __future__ import annotations

import argparse
import copy
import fnmatch
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

if __name__ == "__main__":
    # Script executado direto: perfis que fizerem `import sk_unit` recebem este mesmo módulo
    # (mesmas exceções/helpers patcháveis), nunca uma segunda cópia.
    sys.modules.setdefault("sk_unit", sys.modules[__name__])

import sk_config
import sk_done
import sk_review
import sk_state
import sk_delivery
import sk_merge_lock
import sk_opencode_runner
import sk_queue_stories
from sk_unit_core import Fail, Usage, run

# ID de unidade do parser: prefixo(s) alfanuméricos + número final (US-1, BUG-2, CC-SPIKE-003).
UNIT_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d+$")
TEMP_FILE_RE = re.compile(r"(\.orig|\.rej)$")
PENDING_EXIT = 3
# Compatibilidade dos nomes/constantes públicos antigos e alvos de patch desta fachada.
ANDROID_MIN_FREE_BYTES = 5 * 1024**3
GRADLE_STOP_WAIT_SECONDS = 30
GRADLE_STOP_POLL_SECONDS = 0.5
CACHE_REMOVE_ATTEMPTS = 3
CACHE_REMOVE_PAUSE_SECONDS = 0.5
REVIEW_VERDICT_RE = sk_review.REVIEW_VERDICT_RE

ARTIFACT_FILES = {
    "brief_path": "brief-{unit}.md",
    "report_path": "report-{unit}.md",
    "review_path": "review-{unit}.md",
}
COAUTHOR_RE = re.compile(r"^co-authored-by:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


# ---------------------------------------------------------------- execução de comandos


def command_argv(spec, key: str) -> list[str]:
    try:
        argv = shlex.split(str(spec))
    except ValueError as exc:
        raise Usage(f"{key} inválido no .skipper.toml: {exc}") from exc
    if not argv:
        raise Usage(f"{key} está vazio no .skipper.toml")
    return argv


def done_tag(argv) -> str:
    tag = "_".join(
        re.sub(r"[^A-Za-z0-9_.-]+", "_", str(part)).strip("_")
        for part in argv if str(part).strip()
    ).strip("_")
    return tag or "comando"


def matches_ignored_generated(path: str, patterns) -> bool:
    parts = Path(path).parts
    candidates = ["/".join(parts[:index]) for index in range(1, len(parts) + 1)]
    return any(
        fnmatch.fnmatchcase(candidate, pattern)
        for pattern in patterns for candidate in candidates
    )


def has_ignored_generated(wt, patterns) -> bool:
    root = Path(wt)
    for pattern in patterns:
        try:
            if any(root.glob(pattern)):
                return True
        except (NotImplementedError, ValueError, OSError):
            continue
    return False


def git(cwd, *args):
    return run(["git", *args], cwd)


def text(proc) -> str:
    return (proc.stdout or "").strip()


def lines(proc) -> list[str]:
    return [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]


def tail(proc, n=20) -> str:
    merged = ((proc.stdout or "") + (proc.stderr or "")).splitlines()
    return "\n".join(merged[-n:])


def must(proc, what: str):
    """Para comandos que, falhando, indicam problema de ambiente (não do procedimento)."""
    if proc.returncode != 0:
        raise Usage(f"{what} falhou: {tail(proc, 5)}")
    return proc


def gh_json(cwd, *args):
    proc = run(["gh", *args], cwd)
    if proc.returncode != 0:
        raise Usage(f"gh {' '.join(args[:2])} falhou: {tail(proc, 5)}")
    try:
        return json.loads(proc.stdout or "null")
    except ValueError:
        raise Usage(f"gh {' '.join(args[:2])}: JSON inválido")


# ---------------------------------------------------------------- contexto da unidade


class Ctx:
    def __init__(self, args):
        self.step = args.cmd
        self.run_dir = Path(args.run).expanduser().resolve()
        match = UNIT_RE.match(args.unit.strip().upper())
        if not match:
            raise Usage(f"unidade inválida: {args.unit!r} (esperado PREFIXO-NNN, ex.: US-NNN, BUG-NNN)")
        self.unit_id = match.group(0)
        self.unit_l = self.unit_id.lower()
        self.state = sk_state.load_state(self.run_dir)
        self.idx = next(
            (i for i, u in enumerate(self.state.get("queue", [])) if u.get("id") == self.unit_id),
            None,
        )
        if self.idx is None:
            raise Usage(f"{self.unit_id} não pertence à fila do run")
        repo = self.state.get("repo") or {}
        self.canonical = repo.get("canonical_dir")
        self.base = repo.get("worktrees_base")
        if not self.canonical or not Path(self.canonical).is_dir():
            raise Usage("state.repo.canonical_dir ausente ou inexistente")
        try:
            loaded = sk_config.try_load(self.canonical)
        except sk_config.ConfigError as exc:
            raise Usage(str(exc)) from exc
        if loaded is not None:
            self.config = loaded
        else:
            self.config = sk_config.default_sections()
            project = self.state.get("project")
            if isinstance(project, dict) and project:
                self.config["project"] = dict(project)
        _refresh_context(self)
        self.author_green = False
        self.done: list[str] = []
        self.data: dict = {}
        self.warnings: list[str] = []
        if not self.base:
            self.base = str(
                sk_state.default_worktrees_base(
                    self.canonical, self.state.get("run_id") or self.run_dir.name
                )
            )
            self.warnings.append(
                f"state.repo.worktrees_base ausente; usando a base padrão {self.base}"
            )

    @property
    def unit(self) -> dict:
        return self.state["queue"][self.idx]

    @property
    def branch(self):
        return self.unit.get("branch")

    @property
    def main_branch(self) -> str:
        return sk_config.main_branch(self.config)

    @property
    def origin_main(self) -> str:
        return f"origin/{self.main_branch}"

    @property
    def wt(self):
        return self.unit.get("worktree")

    def reload(self):
        """Relê o state.json (após soltar a trava de entrega) e reposiciona a unidade."""
        self.state = sk_state.load_state(self.run_dir)
        self.idx = next(i for i, unit in enumerate(self.state["queue"]) if unit["id"] == self.unit_id)
        _refresh_context(self)

    def mutate(self, fn):
        """Aplica fn(state, unit) sob file_lock e grava; notifica fora da trava."""
        with sk_state.file_lock(self.run_dir):
            state = sk_state.load_state(self.run_dir)
            before = sk_state.unit_snapshots(state)
            self.idx = next(i for i, unit in enumerate(state["queue"]) if unit["id"] == self.unit_id)
            fn(state, state["queue"][self.idx])
            sk_state.save_state(self.run_dir, state)
            self.state = state
        return sk_state.emit_unit_transitions(self.run_dir, state, before)

    def heartbeat(self):
        def beat(state, _unit):
            state["last_heartbeat"] = sk_state.now_local()
            state["last_heartbeat_epoch"] = sk_state.now_epoch()

        try:
            self.mutate(beat)
        except SystemExit:
            self.warnings.append("heartbeat não gravado (sk_state recusou salvar o estado)")

    def log(self, text_: str):
        sk_state.log_line(self.run_dir, self.unit_id, f"[{self.step}] {text_}")

    def need_open(self):
        if not self.branch or not self.wt:
            raise Fail("not_opened", f"{self.unit_id} sem branch/worktree no estado; rode `open` antes")

    def need_worktree(self):
        self.need_open()
        if not Path(self.wt).is_dir():
            raise Fail("worktree_missing", f"worktree registrada não existe: {self.wt}")

    def worktree_owned(self) -> bool:
        """A worktree registrada foi criada por este run no `open` (proveniência + base + branch)."""
        state_repo = self.state.get("repo") if isinstance(self.state, dict) else None
        base = state_repo.get("worktrees_base") if isinstance(state_repo, dict) else None
        return worktree_provenance_matches(
            self.unit.get("worktree_provenance"), self.wt, self.branch, base
        )

    def out(self, **extra):
        self.data.update(extra)

    def run(self, cmd, cwd=None, timeout=300, env=None):
        return run(cmd, cwd=cwd, timeout=timeout, env=env)

    def git(self, *args):
        return git(self.canonical, *args)

    def gh_json(self, *args):
        return gh_json(self.canonical, *args)


def _context_platform(config, raw, unit_id):
    try:
        return sk_queue_stories.normalize_platform(raw, unit_id)
    except sk_queue_stories.PlatformError:
        text_ = str(raw or "").strip()
        mapping = (config.get("delivery") or {}).get("by_platform") or {}
        if text_ and text_ in mapping:
            return text_
        raise


def _refresh_context(ctx: "Ctx"):
    """Recalcula plataforma normalizada e perfil; usado no Ctx e após o reload sob trava."""
    try:
        ctx.platform = _context_platform(
            ctx.config, ctx.unit.get("platform", ""), ctx.unit_id
        )
    except sk_queue_stories.PlatformError as exc:
        raise Usage(str(exc))
    try:
        from delivery_profiles import ProfileError, resolve_profile
    except ImportError:
        raise Usage("pacote delivery_profiles ausente")
    try:
        ctx.profile = resolve_profile(ctx.config, ctx.unit, platform=ctx.platform)
    except ProfileError as exc:
        raise Usage(str(exc)) from exc
    ctx.profile_name = ctx.profile.name


def branch_of(cwd) -> str:
    return text(git(cwd, "branch", "--show-current"))


def dirty_files(cwd) -> list[str]:
    return lines(git(cwd, "status", "--porcelain"))


def rev(cwd, ref) -> str | None:
    proc = git(cwd, "rev-parse", "--verify", "-q", ref)
    return text(proc) if proc.returncode == 0 else None


def snapshot_worktree(worktree) -> dict:
    """Snapshot mínimo da worktree (head/branch/dirty_files) para provas de revisão."""
    wt = Path(worktree)
    head_proc = git(wt, "rev-parse", "HEAD")
    if head_proc.returncode != 0:
        raise Usage(f"git rev-parse HEAD falhou em {wt}: {tail(head_proc, 5)}")
    status_proc = git(wt, "status", "--porcelain")
    if status_proc.returncode != 0:
        raise Usage(f"git status falhou em {wt}: {tail(status_proc, 5)}")
    dirty = [line for line in (status_proc.stdout or "").splitlines() if line.strip()]
    return {
        "head": text(head_proc),
        "branch": branch_of(wt),
        "dirty_files": len(dirty),
    }


def remote_head(cwd, branch) -> str | None:
    proc = git(cwd, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    if proc.returncode != 0:
        raise Usage(f"git ls-remote falhou: {tail(proc, 5)}")
    for ln in lines(proc):
        sha, _, ref = ln.partition("\t")
        if ref.strip() == f"refs/heads/{branch}":
            return sha
    return None


def is_ancestor(cwd, anc, desc) -> bool:
    return git(cwd, "merge-base", "--is-ancestor", anc, desc).returncode == 0


def worktrees(cwd) -> list[dict]:
    items, cur = [], {}
    for ln in (git(cwd, "worktree", "list", "--porcelain").stdout or "").splitlines():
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


def worktree_listed(cwd, path) -> bool:
    real = os.path.realpath(path)
    return any(w["path_real"] == real for w in worktrees(cwd))


def worktree_provenance_matches(provenance, worktree, branch, worktrees_base) -> bool:
    """A worktree/branch bate com a proveniência gravada por `open` (sem Ctx nem run aberto).

    Usado por `Ctx.worktree_owned` e por `sk_sweep.py`, que não tem um `Ctx` vivo: só dados
    já lidos do `state.json` (possivelmente de outro run/sessão).
    """
    if not isinstance(provenance, dict) or provenance.get("created_by") != "open":
        return False
    if not worktree or not branch:
        return False
    if str(provenance.get("branch") or "") != str(branch):
        return False
    try:
        proven = Path(str(provenance.get("worktree") or "")).resolve()
        wt_path = Path(str(worktree)).resolve()
    except (OSError, ValueError):
        return False
    if proven != wt_path:
        return False
    if not isinstance(worktrees_base, str) or not worktrees_base.strip():
        return False
    try:
        base_path = Path(worktrees_base).expanduser().resolve()
    except (OSError, ValueError):
        return False
    if wt_path == base_path:
        return False
    try:
        wt_path.relative_to(base_path)
    except ValueError:
        return False
    if wt_path.is_dir() and branch_of(wt_path) != branch:
        return False
    return True


# ---------------------------------------------------------------- portões compartilhados


def gate_basic(ctx: Ctx, coauthor=False, trailer=None):
    """Branch registrada, árvore limpa, ≥1 commit (e, se pedido, Co-Authored-By em todos)."""
    wt = ctx.wt
    cur = branch_of(wt)
    if not cur:
        raise Fail("branch", "HEAD solto (sem branch) na worktree")
    if sk_config.is_main_branch(cur, ctx.config):
        raise Fail("branch", f"worktree está na {cur}")
    if cur != ctx.branch:
        raise Fail("branch", f"branch atual {cur!r} difere da registrada {ctx.branch!r}")
    ctx.done.append("branch")
    dirty = dirty_files(wt)
    if dirty:
        raise Fail("dirty", "árvore de trabalho suja", files=dirty)
    ctx.done.append("clean")
    count = git(wt, "rev-list", "--count", f"{ctx.origin_main}..HEAD")
    if count.returncode != 0:
        raise Usage(f"{ctx.origin_main} não encontrada na worktree (rode fetch)")
    n = int(text(count) or 0)
    if n < 1:
        raise Fail("no_commits", f"nenhum commit em {ctx.origin_main}..HEAD")
    ctx.done.append("commits")
    ctx.out(commits=n)
    if coauthor:
        log = git(wt, "log", "--no-merges", "--format=%H%x00%B%x01", f"{ctx.origin_main}..HEAD").stdout or ""
        missing, other = [], []
        for chunk in log.split("\x01"):
            if not chunk.strip():
                continue
            sha, _, body = chunk.strip().partition("\x00")
            trailers = COAUTHOR_RE.findall(body)
            if not trailers:
                missing.append(sha[:12])
            elif trailer and not any(t.strip().lower() == trailer_value(trailer) for t in trailers):
                other.append(sha[:12])
        if missing:
            raise Fail("missing_coauthor", "commits sem linha Co-Authored-By", commits_sem_trailer=missing)
        ctx.done.append("coauthor")
        for sha in other:
            ctx.warnings.append(f"commit {sha} tem Co-Authored-By diferente do trailer esperado")
    return n


def trailer_value(trailer: str) -> str:
    m = re.match(r"^\s*co-authored-by:\s*(.+?)\s*$", trailer, re.IGNORECASE)
    return (m.group(1) if m else trailer.strip()).lower()


def need_published(ctx: Ctx, cwd) -> str:
    head = text(git(cwd, "rev-parse", "HEAD"))
    remote = remote_head(cwd, ctx.branch)
    if remote != head:
        raise Fail(
            "not_published",
            f"origin/{ctx.branch} ({remote or 'inexistente'}) difere do HEAD ({head[:12]})",
            head=head, remote=remote,
        )
    ctx.done.append("published")
    return head


def open_prs(cwd, branch, repository=None, base=None) -> list[dict]:
    extra = []
    if repository:
        extra += ["--repo", repository]
    if base:
        extra += ["--base", base]
    data = gh_json(cwd, "pr", "list", "--head", branch, "--state", "open",
                   "--json", "number,url,headRefName", *extra)
    return [p for p in (data or []) if p.get("headRefName", branch) == branch]


# ---------------------------------------------------------------- 1. open


BRANCH_PLACEHOLDER_RE = re.compile(r"\{([^{}]*)\}")


def _render_branch_placeholders(pattern: str, fields: dict, *, regex=False):
    invalid = []

    def replace(match):
        key = match.group(1)
        if key not in fields:
            invalid.append(key)
            return ""
        value = fields[key]
        return value if regex else str(value)

    rendered = BRANCH_PLACEHOLDER_RE.sub(replace, pattern)
    if invalid or "{" in rendered or "}" in rendered:
        return None
    return rendered


def _compile_branch_pattern(pattern: str, fields: dict):
    parts, pos = [], 0
    for match in BRANCH_PLACEHOLDER_RE.finditer(pattern):
        key, literal = match.group(1), pattern[pos:match.start()]
        if key not in fields or "{" in literal or "}" in literal:
            return None
        parts += [re.escape(literal), fields[key]]
        pos = match.end()
    literal = pattern[pos:]
    if "{" in literal or "}" in literal:
        return None
    parts.append(re.escape(literal))
    return re.compile("^" + "".join(parts) + "$", re.IGNORECASE)


def branch_pattern_regex(pattern: str, unit_id: str):
    num = unit_id.rsplit("-", 1)[-1] if "-" in unit_id else unit_id
    # {harness} casa qualquer prefixo: a branch pode ter nascido noutro harness.
    fields = {"id": re.escape(unit_id), "num": re.escape(num), "slug": "[^/]+", "harness": "[^/]+"}
    return _compile_branch_pattern(pattern, fields)


def branch_pattern_scope_regex(pattern: str):
    """Como `branch_pattern_regex`, mas sem unidade concreta.

    Usada pelo `sk_sweep.py` para reconhecer branches que vieram de um padrão configurado
    (`[branches]`/default) sem precisar saber qual unidade as gerou. `{id}`/`{num}` casam
    qualquer unidade (forma de `UNIT_RE`/dígitos); `{slug}`/`{harness}` continuam livres.
    """
    fields = {
        "id": UNIT_RE.pattern[1:-1],
        "num": r"\d+",
        "slug": "[^/]+",
        "harness": "[^/]+",
    }
    return _compile_branch_pattern(pattern, fields)


def preexisting(ctx: Ctx, branch: str, target: Path, registered, patterns=None) -> list[dict]:
    pats = [re.compile(rf"^(feat|fix)/{re.escape(ctx.unit_l)}(-|$)", re.IGNORECASE)]
    if branch:
        pats.append(re.compile("^" + re.escape(branch) + "$", re.IGNORECASE))
    for pattern in patterns or ():
        pat_text = str(pattern or "").strip()
        # Padrão sem {id}/{num} não identifica a unidade: casaria branches de outras
        # unidades. Nesse caso só a branch exata renderizada (acima) conta.
        if "{id}" not in pat_text and "{num}" not in pat_text:
            continue
        matcher = branch_pattern_regex(pat_text, ctx.unit_id)
        if matcher is not None:
            pats.append(matcher)

    def matches(name: str) -> bool:
        return any(pat.match(name) for pat in pats)

    cands: dict[str, dict] = {}

    def entry(name):
        return cands.setdefault(name, {"branch": name, "where": []})

    ls = git(ctx.canonical, "ls-remote", "--heads", "origin")
    if ls.returncode != 0:
        raise Usage(f"git ls-remote falhou: {tail(ls, 5)}")
    for ln in lines(ls):
        sha, _, ref = ln.partition("\t")
        name = ref.strip()[len("refs/heads/"):]
        if matches(name):
            e = entry(name)
            e["where"].append("remote")
            e["remote_sha"] = sha
    refs = git(ctx.canonical, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    for name in lines(refs):
        if matches(name.strip()):
            entry(name.strip())["where"].append("local")
    for w in worktrees(ctx.canonical):
        name = w.get("branch_name")
        if name and matches(name):
            e = entry(name)
            e["where"].append("worktree")
            e["worktree"] = w.get("worktree")
        elif w["path_real"] == os.path.realpath(target):
            e = entry(name or f"(sem branch em {target})")
            e["where"].append("worktree")
            e["worktree"] = w.get("worktree")
    if target.exists() and not worktree_listed(ctx.canonical, target):
        e = entry(f"(diretório {target})")
        e["where"].append("diretório existente")
    if registered:
        cands.pop(registered, None)
    for name in {branch, *cands}:
        if name == registered or name.startswith("("):
            continue
        prs = open_prs(ctx.canonical, name)
        if prs:
            entry(name)["where"].append("pr_aberto")
            cands[name]["pr"] = prs[0]
    for name, e in cands.items():
        if name.startswith("("):
            continue
        sha = rev(ctx.canonical, name) if "local" in e["where"] else e.get("remote_sha")
        if sha and "local" not in e["where"]:
            git(ctx.canonical, "fetch", "origin", name)
        ahead = git(ctx.canonical, "rev-list", "--count", f"{ctx.origin_main}..{sha}") if sha else None
        e["ahead_of_main"] = int(text(ahead)) if ahead is not None and ahead.returncode == 0 else None
    return list(cands.values())


def _apply_hook_result(ctx: Ctx, result, include_data: bool = True) -> dict:
    if not result:
        return {}
    ctx.done.extend(result.get("done") or [])
    ctx.warnings.extend(result.get("warnings") or [])
    data = result.get("data") or {}
    if include_data:
        ctx.data.update(data)
    return data


def _run_hook(ctx: Ctx, name: str, *args, include_data: bool = True, **kwargs):
    result = getattr(ctx.profile, name)(ctx, *args, **kwargs)
    _apply_hook_result(ctx, result, include_data)
    return result


def _run_hook_data(ctx: Ctx, name: str, *args, **kwargs) -> dict:
    result = _run_hook(ctx, name, *args, include_data=False, **kwargs)
    return (result or {}).get("data") or {}


DEFAULT_BRANCH_PATTERNS = {
    "story": "feat/us-{num}-{slug}",
    "bug": "fix/bug-{num}-{slug}",
    "task": "feat/us-{num}-{slug}",
    "spike": "feat/us-{num}-{slug}",
}


def branch_kind(ctx: Ctx, args) -> str:
    if getattr(args, "kind", None) == "bug":
        return "bug"
    if getattr(args, "kind", None) == "us":
        return "story"
    unit_kind = str(ctx.unit.get("kind") or "").strip().lower()
    if unit_kind == "us":
        return "story"
    if unit_kind in DEFAULT_BRANCH_PATTERNS:
        return unit_kind
    return "bug" if ctx.unit_id.startswith("BUG") else "story"


def branch_pattern(ctx: Ctx, kind_key: str):
    patterns = ctx.config.get("branches") or {}
    pattern = str(patterns.get(kind_key) or "").strip()
    source = f"branches.{kind_key}"
    if not pattern:
        pattern = DEFAULT_BRANCH_PATTERNS[kind_key]
        source = f"padrão do tipo {kind_key}"
    return pattern, source


def render_branch(ctx: Ctx, kind_key: str, slug: str) -> str:
    pattern, source = branch_pattern(ctx, kind_key)
    num = ctx.unit_id.rsplit("-", 1)[-1] if "-" in ctx.unit_id else ctx.unit_id
    fields = {"id": ctx.unit_id, "num": num, "slug": slug}
    if "{harness}" in pattern:
        harness = str((ctx.state.get("orchestrator") or {}).get("harness") or "").strip()
        if not re.fullmatch(r"[a-z][a-z0-9-]*", harness):
            raise Fail("branch", f"padrão {pattern!r} usa {{harness}}, mas o estado não registra o harness do orquestrador")
        fields["harness"] = harness
    rendered = _render_branch_placeholders(pattern, fields)
    if rendered is None:
        raise Fail(
            "branch",
            f"padrão de branch inválido em {source}: {pattern!r} "
            "(placeholders permitidos: {id}, {num}, {slug}, {harness})",
        )
    branch = rendered.strip()
    if not branch or sk_config.is_main_branch(branch, ctx.config) or branch == "HEAD":
        raise Fail("branch", f"padrão de branch gerou branch inválida: {branch!r}")
    check = git(ctx.canonical, "check-ref-format", "--branch", branch)
    if check.returncode != 0:
        raise Fail(
            "branch",
            f"padrão de branch inválido em {source}: {branch!r} ({tail(check, 2)})",
        )
    return branch


def cmd_open(ctx: Ctx, args):
    _run_hook(ctx, "pre_open", args)
    recorded_branch, recorded_wt = ctx.branch, ctx.wt
    if recorded_branch and not recorded_wt:
        raise Fail(
            "worktree_missing",
            f"estado registra a branch {recorded_branch} sem worktree; "
            "reconcilie o estado antes de reabrir a unidade",
        )
    if recorded_wt and not recorded_branch:
        raise Fail(
            "reconciliation",
            f"estado registra a worktree {recorded_wt} sem branch; "
            "reconcilie o estado antes de reabrir a unidade",
        )
    fetch = git(ctx.canonical, "fetch", "--prune", "origin", ctx.main_branch)
    if fetch.returncode != 0:
        raise Usage(f"git fetch origin {ctx.main_branch} falhou: {tail(fetch, 5)}")
    ctx.done.append("fetch")
    registered = recorded_branch if recorded_branch else None
    slug = sk_queue_stories.slugify(args.slug or ctx.unit.get("title") or ctx.unit_id)
    kind_key = branch_kind(ctx, args)
    if registered:
        branch, patterns = registered, []
    else:
        pattern, _source = branch_pattern(ctx, kind_key)
        branch, patterns = render_branch(ctx, kind_key, slug), [pattern]
    target = Path(ctx.base).expanduser() / ctx.unit_id
    found = preexisting(ctx, branch, target, registered, patterns)
    if found:
        resumo = "; ".join(
            f"{e['branch']} [{', '.join(e['where'])}"
            + (f", {e['ahead_of_main']} à frente" if e.get("ahead_of_main") is not None else "")
            + (f", PR #{e['pr']['number']}" if e.get("pr") else "") + "]"
            for e in found
        )
        raise Fail("preexisting", f"branch/worktree/PR pré-existente para {ctx.unit_id}: {resumo}",
                   preexisting=found)
    ctx.done.append("preexisting")

    reuse = bool(registered) and Path(ctx.wt).is_dir() and worktree_listed(ctx.canonical, ctx.wt)
    if registered and not reuse:
        raise Fail("worktree_missing", f"estado registra {registered} em {ctx.wt}, mas a worktree não existe")
    if reuse:
        current_branch = branch_of(ctx.wt)
        if current_branch != registered:
            raise Fail(
                "branch",
                f"worktree registrada {ctx.wt} está na branch {current_branch!r}, "
                f"não na registrada {registered!r}",
            )
        prov = ctx.unit.get("worktree_provenance")
        if prov is not None and not ctx.worktree_owned():
            raise Fail(
                "reconciliation",
                f"proveniência da worktree registrada {ctx.wt} diverge do estado",
            )
        wt, base_main = ctx.wt, ctx.unit.get("base_main")
        ctx.done.append("worktree_reutilizada")
    else:
        wt = str(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        base_main = text(git(ctx.canonical, "rev-parse", ctx.origin_main))
        add = git(ctx.canonical, "worktree", "add", "--no-track", "-b", branch, wt, ctx.origin_main)
        if add.returncode != 0:
            raise Fail("worktree_add", f"git worktree add falhou: {tail(add, 5)}")
        ctx.done.append("worktree_add")

    # Unidade aberta antes da proveniência: adota só a worktree no caminho derivado
    # do próprio run e na branch registrada (já conferida acima).
    adopt_legacy = (
        reuse
        and ctx.unit.get("worktree_provenance") is None
        and Path(wt).resolve() == Path(target).resolve()
    )

    def record(state, unit):
        if not reuse or adopt_legacy:
            unit["worktree_provenance"] = {
                "created_by": "open",
                "worktree": str(Path(wt).resolve()),
                "branch": branch,
            }
        unit["worktree"], unit["branch"], unit["base_main"] = wt, branch, base_main
        unit["status"] = "in_progress"
        unit["delivery_profile"] = ctx.profile.name
        if state.get("current_us") not in (None, ctx.unit_id):
            ctx.warnings.append(f"current_us era {state['current_us']}; substituído")
        state["current_us"] = ctx.unit_id

    ctx.mutate(record)
    ctx.done.append("estado")
    dirty = dirty_files(wt)
    if dirty:
        raise Fail("dirty", "worktree nova não está limpa", files=dirty)
    ctx.done.append("clean")
    _run_hook(ctx, "prepare_worktree", wt, reuse, args)
    ctx.out(
        worktree=wt, branch=branch, base_main=base_main, platform=ctx.platform,
        profile=ctx.profile.name, reused=reuse,
    )

def cmd_hygiene(ctx: Ctx, args):
    ctx.need_worktree()
    gate_basic(ctx, coauthor=True, trailer=args.trailer)
    wt = ctx.wt
    names = lines(git(wt, "diff", "--name-only", f"{ctx.origin_main}...HEAD"))
    added = lines(git(wt, "diff", "--name-only", "--diff-filter=A", f"{ctx.origin_main}...HEAD"))
    _run_hook(ctx, "hygiene_extra", wt, names, added)
    ctx.out(files_changed=len(names))

def cmd_publish(ctx: Ctx, args):
    if ctx.profile.integration_pending(ctx.unit):
        raise Fail("integration_pending", "PR já mesclado; use o fluxo integration-* sem alterar a branch fonte")
    ctx.need_worktree()
    gate_basic(ctx)
    wt, branch = ctx.wt, ctx.branch
    fetch = git(wt, "fetch", "origin", ctx.main_branch)
    if fetch.returncode != 0:
        raise Usage(f"git fetch origin {ctx.main_branch} falhou: {tail(fetch, 5)}")
    main_before = text(git(wt, "rev-parse", ctx.origin_main))
    head = text(git(wt, "rev-parse", "HEAD"))
    pushed = False
    if remote_head(wt, branch) == head:
        ctx.done.append("push_ja_feito")
    else:
        spec = f"HEAD:refs/heads/{branch}"
        dry = git(wt, "push", "--dry-run", "origin", spec)
        if dry.returncode != 0:
            raise Fail("push_dry_run", f"git push --dry-run falhou:\n{tail(dry)}")
        ctx.done.append("push_dry_run")
        push = git(wt, "push", "-u", "origin", spec)
        if push.returncode != 0:
            raise Fail("push", f"git push falhou:\n{tail(push)}")
        pushed = True
        ctx.done.append("push")
    fetch = git(wt, "fetch", "origin", ctx.main_branch)
    if fetch.returncode != 0:
        raise Usage(f"git fetch origin {ctx.main_branch} falhou: {tail(fetch, 5)}")
    main_after = text(git(wt, "rev-parse", ctx.origin_main))
    ctx.out(head=head, pushed=pushed, main=main_after)
    if main_after != main_before:
        raise Fail("main_moved", f"{ctx.origin_main} mudou durante a publicação: {main_before[:12]} -> {main_after[:12]}",
                   main_before=main_before)
    ctx.done.append("main_estavel")
    _run_hook(ctx, "publish_after", head, pushed)

def unmerged(cwd) -> list[str]:
    return lines(git(cwd, "diff", "--name-only", "--diff-filter=U"))


def cmd_sync_main(ctx: Ctx, args):
    if ctx.profile.integration_pending(ctx.unit):
        raise Fail("integration_pending", "PR já mesclado; use o fluxo integration-* sem alterar a branch fonte")
    ctx.need_worktree()
    wt = ctx.wt
    if branch_of(wt) != ctx.branch:
        raise Fail("branch", "branch atual difere da registrada; sync-main recusado")
    if git(wt, "rev-parse", "-q", "--verify", "MERGE_HEAD").returncode == 0:
        files = unmerged(wt)
        if files:
            raise Fail("conflict", "merge em andamento com conflitos", files=files)
        raise Fail("merge_in_progress", "merge sem conflitos pendentes, mas não commitado; commite-o")
    fetch = git(wt, "fetch", "--prune", "origin", ctx.main_branch)
    if fetch.returncode != 0:
        raise Usage(f"git fetch origin {ctx.main_branch} falhou: {tail(fetch, 5)}")
    ctx.done.append("fetch")
    main = text(git(wt, "rev-parse", ctx.origin_main))
    if is_ancestor(wt, ctx.origin_main, "HEAD"):
        ctx.out(merged=False, main=main)
        ctx.done.append("ja_atualizada")
        return
    _run_hook(ctx, "on_base_advanced", f"{ctx.origin_main} avançou", "sync_required")
    dirty = dirty_files(wt)
    if dirty:
        raise Fail("dirty", f"árvore suja impede o merge de {ctx.origin_main}", files=dirty)
    merge = git(wt, "merge", "--no-edit", ctx.origin_main)
    if merge.returncode != 0:
        files = unmerged(wt)
        ctx.out(merged=False, main=main)
        if files:
            raise Fail("conflict", f"conflito no merge de {ctx.origin_main} (merge deixado aberto)", files=files)
        raise Fail("merge", f"git merge falhou:\n{tail(merge)}")
    ctx.done.append("merge")
    ctx.out(merged=True, main=main)

def pr_check_label(checker: str) -> str:
    stem = Path(checker).stem
    if stem.startswith("check_"):
        stem = stem[len("check_"):]
    return re.sub(r"[^A-Za-z0-9_]+", "_", stem).strip("_") or "pr_check"


def check_pr_checks(ctx: Ctx, wt):
    """Checagens pré-PR declaradas em `[gate] pr_checks`; script ausente na branch e presente na main falha."""
    for checker_rel in ctx.config["gate"]["pr_checks"]:
        checker = Path(wt) / checker_rel
        label = pr_check_label(checker_rel)
        if not checker.is_file():
            if git(wt, "cat-file", "-e", f"{ctx.origin_main}:{checker_rel}").returncode == 0:
                raise Fail(f"{label}_ausente", f"{checker_rel} existe na {ctx.origin_main} e sumiu da branch")
            continue
        check = run([sys.executable, str(checker)], wt)
        if check.returncode == 1:
            raise Fail(label, f"{checker_rel} falhou no portão de PR:\n{tail(check)}")
        if check.returncode != 0:
            raise Fail(f"{label}_erro", f"{checker_rel} não conseguiu checar (git/uso):\n{tail(check)}")
        ctx.done.append(label)


def cmd_pr(ctx: Ctx, args):
    if ctx.profile.integration_pending(ctx.unit):
        raise Fail("integration_pending", "PR já mesclado; use o fluxo integration-* sem alterar a branch fonte")
    ctx.need_worktree()
    body = Path(args.body_file).expanduser()
    if not body.is_file():
        raise Usage(f"--body-file inexistente: {body}")
    plan = ctx.unit.get("execution_plan")
    if plan and any(s.get("status") != "completed" for s in plan.get("steps", [])):
        raise Fail("steps_pending", "etapas do plano ainda pendentes; não publicar PR")
    wt = ctx.wt
    cur = branch_of(wt)
    if cur != ctx.branch:
        raise Fail("branch", f"branch atual {cur!r} difere da registrada {ctx.branch!r}")
    dirty = dirty_files(wt)
    if dirty:
        raise Fail("dirty", "árvore de trabalho suja", files=dirty)
    ctx.done.append("clean")
    head = need_published(ctx, wt)
    _run_hook(ctx, "pr_extra_checks", wt, head)
    identity = _run_hook_data(ctx, "pr_identity", wt, args)
    repository = identity.get("repository")
    prs = identity.get("prs") or []
    registered = identity.get("registered")
    if registered and (not prs or prs[0]["number"] != registered):
        raise Fail("pr_identity", "o PR registrado não corresponde ao PR aberto; use --replace-closed --reason")
    if args.update_body and not prs:
        raise Usage("--update-body exige o PR da unidade já aberto")
    if prs:
        pr = prs[0]
        ctx.done.append("pr_existente")
        event = "reused" if registered == pr["number"] else "adopted"
        _run_hook(ctx, "pr_event", pr, event, repository=repository, registered=registered)
        if args.update_body:
            # O PR abre antes da revisão (runbook §7.3); o corpo final entra antes do merge.
            edit = run(["gh", "pr", "edit", str(pr["number"]), "--body-file", str(body),
                        *(["--repo", repository] if repository else [])], wt)
            if edit.returncode != 0:
                raise Fail("pr_edit", f"gh pr edit falhou:\n{tail(edit)}")
            ctx.done.append("pr_corpo_atualizado")
            _run_hook(ctx, "pr_event", pr, "updated", repository=repository, registered=registered)
    else:
        create = run(["gh", "pr", "create", "--base", ctx.main_branch, "--head", ctx.branch,
                      "--title", args.title, "--body-file", str(body),
                      *(["--repo", repository] if repository else [])], wt)
        if create.returncode != 0:
            raise Fail("pr_create", f"gh pr create falhou:\n{tail(create)}")
        prs = open_prs(wt, ctx.branch, repository, base=ctx.main_branch)
        if not prs:
            raise Usage("PR criado, mas não encontrado por `gh pr list --head`")
        pr = prs[0]
        ctx.done.append("pr_create")
        _run_hook(ctx, "pr_event", pr, "created", repository=repository, registered=registered)
    record = {"number": pr["number"], "url": pr.get("url"), "state": "OPEN"}
    ctx.mutate(lambda _s, unit: unit.__setitem__("pr", record))
    ctx.done.append("estado")
    commits = lines(git(wt, "log", "--oneline", f"{ctx.origin_main}..HEAD"))
    files = lines(git(wt, "diff", "--name-status", f"{ctx.origin_main}...HEAD"))
    ctx.out(pr=record, commits=commits, files=files)
    observe_delivery(ctx)

def cmd_evidence(ctx: Ctx, args):
    ctx.need_open()
    _run_hook(ctx, "evidence_collect")

def estimate_tokens(content: str) -> int:
    """Estimativa do teto do brief pela regra de bolso de ≈4 caracteres por token."""
    return (len(content) + 3) // 4


def same_file(a, b) -> bool:
    """Mesmo arquivo no disco; em APFS o caminho pode diferir só na caixa."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return Path(a).resolve() == Path(b).resolve()


def brief_tokens(path) -> int:
    return estimate_tokens(Path(path).read_text(encoding="utf-8"))


def cmd_artifacts(ctx: Ctx, args):
    """Registra brief/relatório/revisão da unidade no run (estado + cópia em $RUN_DIR)."""
    picked = {
        "brief_path": args.brief,
        "report_path": args.report,
        "review_path": args.review,
    }
    if not any(picked.values()):
        raise Usage("informe --brief, --report e/ou --review")
    sources: dict[str, Path] = {}
    for field, raw in picked.items():
        if not raw:
            continue
        source = Path(raw).expanduser()
        if not source.is_file():
            raise Usage(f"{field}: arquivo inexistente: {source}")
        _run_hook(ctx, "validate_artifact", field, source)
        sources[field] = source
    copied: dict[str, str] = {}
    for field, source in sources.items():
        dest = ctx.run_dir / ARTIFACT_FILES[field].format(unit=ctx.unit_l)
        if not same_file(source, dest):
            shutil.copy2(source, dest)
        copied[field] = str(dest)
        ctx.mutate(lambda _s, unit, field=field, dest=dest: unit.__setitem__(field, str(dest)))
    ctx.done.append("artifacts")
    ctx.out(paths=copied)

def read_review_text(text_file=None, use_stdin=False):
    """Lê o relatório/resultado textual do revisor de arquivo ou stdin (UTF-8)."""
    if bool(text_file) == bool(use_stdin):
        raise Usage("informe exatamente um de --text-file <F> ou --stdin")
    if text_file:
        path = Path(text_file).expanduser()
        if not path.is_file():
            raise Usage(f"--text-file inexistente: {path}")
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise Usage(f"--text-file ilegível: {exc}") from exc
    else:
        stream = getattr(sys.stdin, "buffer", None)
        try:
            raw = stream.read() if stream is not None else sys.stdin.read().encode("utf-8")
        except OSError as exc:
            raise Usage(f"falha ao ler --stdin: {exc}") from exc
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
    try:
        value = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Fail("review_report", f"texto do revisor não é UTF-8 válido: {exc}") from exc
    if not value.strip():
        raise Fail("review_report", "texto do revisor vazio")
    return value, raw


def review_verdict(text_: str) -> str:
    match = REVIEW_VERDICT_RE.search(text_ or "")
    if not match:
        raise Fail(
            "review_verdict",
            "texto do revisor sem `## Veredito` seguido de APROVAR ou MUDANÇAS NECESSÁRIAS",
        )
    return match.group(1).upper()


def validate_started_at(raw):
    value = str(raw or "").strip()
    if not value:
        raise Usage("--started-at não pode ser vazio")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise Usage(f"--started-at inválido (ISO-8601): {value!r}") from exc
    return value


def reviewer_profile_spec(state, unit):
    """Papel/modelo/esforço do revisor no perfil do run (normal x risco)."""
    profile = state.get("profile") if isinstance(state, dict) else None
    roles = profile.get("roles") if isinstance(profile, dict) else None
    if not isinstance(roles, dict) or not roles:
        raise Fail(
            "review_profile",
            "run sem perfil confirmado (state.profile.roles); não é possível registrar a verificação",
        )
    raw_risk = unit.get("risk")
    if isinstance(raw_risk, dict):
        raw_risk = raw_risk.get("level")
    risk_level = str(raw_risk or "").strip().lower()
    high_risk = (
        risk_level in ("alto", "complexo", "high")
        or bool(unit.get("opus"))
        or bool(unit.get("opus_marker"))
        or bool(unit.get("foundation"))
    )
    order = ("reviewer_risk", "reviewer") if high_risk else ("reviewer", "reviewer_risk")
    role = next((name for name in order if isinstance(roles.get(name), dict)), None)
    if role is None:
        raise Fail("review_profile", "perfil do run sem papel reviewer/reviewer_risk")
    spec = roles[role]
    model = str(spec.get("model") or "").strip()
    effort = str(spec.get("effort") or "").strip()
    if not model or not effort:
        raise Fail("review_profile", f"perfil do run sem model/effort no papel {role}")
    return role, model, effort


def cmd_review_report(ctx: Ctx, args):
    round_no = getattr(args, "round", None)
    if isinstance(round_no, bool) or not isinstance(round_no, int) or round_no < 1:
        raise Usage("review-report exige --round N com N >= 1")
    value, raw = read_review_text(
        getattr(args, "text_file", None), bool(getattr(args, "stdin", False))
    )
    verdict = review_verdict(value)
    digest = hashlib.sha256(raw).hexdigest()
    try:
        effective_config = sk_review.apply_state_mode(ctx.config, ctx.state)
        mode = sk_review.review_mode(effective_config)
    except sk_review.ReviewError as exc:
        raise Fail(exc.check, exc.detail)
    step_arg = str(getattr(args, "step", "") or "").strip()
    if step_arg and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", step_arg):
        raise Usage(f"etapa inválida em --step: {step_arg!r}")
    review_key = f"{ctx.unit_id}#{step_arg}" if step_arg else ctx.unit_id
    entry = (ctx.state.get("reviews") or {}).get(review_key)
    cycle_no = 1
    cycle = {}
    record = None
    if isinstance(entry, dict):
        cycles = entry.get("cycles") or []
        cycle = cycles[-1] if cycles and isinstance(cycles[-1], dict) else {}
        cycle_no = cycle.get("cycle") if isinstance(cycle.get("cycle"), int) else 1
        record = next(
            (
                item for item in cycle.get("rounds") or []
                if isinstance(item, dict) and item.get("round") == round_no
            ),
            None,
        )
        if record and record.get("status") == "completed":
            pinned = record.get("report_sha256")
            if pinned and pinned != digest:
                raise Fail(
                    "review_immutable",
                    f"rodada {round_no} já registrada com outro relatório; não sobrescreva",
                )
    if mode in ("shadow", "convergence") and record is None:
        raise Fail(
            "review_reservation",
            f"rodada {round_no} não reservada no ciclo {cycle_no}; rode `review-begin` "
            "antes de `review-report` nos modos shadow/convergence",
        )
    dest = sk_review.report_path(ctx.run_dir, review_key, cycle_no, round_no)
    legacy = sk_review.legacy_report_path(ctx.run_dir, round_no)
    if (
        cycle_no == 1
        and not dest.exists()
        and legacy.is_file()
    ):
        # Run antigo com o nome legado: lê o existente; conteúdo diferente nunca sobrescreve.
        try:
            existing = legacy.read_bytes()
        except OSError as exc:
            raise Usage(f"não foi possível ler {legacy}: {exc}") from exc
        if existing != raw:
            raise Fail(
                "review_immutable",
                f"{legacy.name} já existe com outro conteúdo; não sobrescreva",
            )
        dest = legacy
    if dest.exists():
        try:
            existing = dest.read_bytes()
        except OSError as exc:
            raise Usage(f"não foi possível ler {dest}: {exc}") from exc
        if existing != raw:
            raise Fail(
                "review_immutable",
                f"{dest.name} já existe com outro conteúdo; não sobrescreva",
            )
    def write_report():
        if dest.exists():
            return
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_name(dest.name + ".tmp")
            tmp.write_bytes(raw)
            os.replace(tmp, dest)
        except OSError as exc:
            raise Usage(f"não foi possível gravar {dest}: {exc}") from exc

    result = "approved" if verdict == "APROVAR" else "changes"
    findings = None
    short_circuit = None
    audit_mode = None
    signals = []
    if mode in ("shadow", "convergence"):
        prev_record = sk_review._previous_round_record(cycle, round_no) if cycle else None
        prev_findings = sk_review._findings_from_record(prev_record)
        accepted_ids = sk_review._accepted_ids_from_triage(prev_record)
        try:
            findings = sk_review.validate_findings_block(
                value,
                round_no,
                verdict=verdict,
                previous_findings=prev_findings,
                accepted_ids=accepted_ids,
            )
        except sk_review.ReviewError as exc:
            if round_no == 1 and exc.extra.get("structural_rejection"):
                now = sk_state.now_local()
                def record_rejection(state, _unit):
                    sk_review.record_structural_rejection(
                        state,
                        ctx.unit_id,
                        round_no,
                        now,
                        key=(review_key if step_arg else None),
                        detail=exc.detail,
                        finding_id=exc.extra.get("finding_id"),
                    )
                ctx.mutate(record_rejection)
            extra = {
                key: val
                for key, val in exc.extra.items()
                if key != "structural_rejection"
            }
            raise Fail("review_findings", exc.detail, **extra)
        short_circuit = bool(
            round_no == 1
            and findings
            and all("estrutural" in item.get("tags", []) for item in findings)
            and any(
                item.get("severity") in ("blocker", "major") for item in findings
            )
        )
        forced = record.get("forced_audit_mode") if isinstance(record, dict) else None
        audit_mode = (
            getattr(args, "audit_mode", None)
            or (forced if forced in ("full", "narrow") else None)
            or ("narrow" if round_no == 2 else "full")
        )
        write_report()
        now = sk_state.now_local()
        captured = {}

        def persist(state, _unit):
            entry_state = (state.get("reviews") or {}).get(review_key)
            cycles = entry_state.get("cycles") if isinstance(entry_state, dict) else None
            cycle_state = cycles[-1] if cycles and isinstance(cycles[-1], dict) else None
            rec = next(
                (
                    item for item in (cycle_state or {}).get("rounds") or []
                    if isinstance(item, dict) and item.get("round") == round_no
                ),
                None,
            )
            if rec is not None:
                rec.update(
                    findings_structured=findings,
                    audit_mode=audit_mode,
                    short_circuit=short_circuit,
                    verdict=verdict,
                )
            found_signals = []
            structural = [
                item["id"]
                for item in findings
                if "estrutural" in item.get("tags", [])
                and item.get("severity") in ("blocker", "major")
            ]
            head_sha = rec.get("head_sha") if isinstance(rec, dict) else None
            if structural:
                found_signals.append("B1")
                sk_review.record_breaker_signal(
                    state,
                    ctx.unit_id,
                    ctx.config,
                    "B1",
                    round_no,
                    now,
                    key=(review_key if step_arg else None),
                    head_sha=head_sha,
                    finding_ids=structural,
                    detail="achado blocker/major [estrutural] do revisor",
                )
            recurrences = (
                sk_review.recurrence_finding_ids(cycle_state or {}, round_no, findings)
                if cycle_state is not None
                else []
            )
            if recurrences:
                found_signals.append("B3")
                sk_review.record_breaker_signal(
                    state,
                    ctx.unit_id,
                    ctx.config,
                    "B3",
                    round_no,
                    now,
                    key=(review_key if step_arg else None),
                    head_sha=head_sha,
                    finding_ids=recurrences,
                    detail="recorrência de nao_fechado com parent nao_fechado",
                )
            if rec is not None:
                rec["breaker_signals"] = sorted(found_signals)
            captured["signals"] = found_signals

        ctx.mutate(persist)
        signals = captured.get("signals") or []
        if signals:
            if mode == "shadow":
                ctx.warnings.append(
                    "shadow: sinal(is) de disjuntor "
                    + ", ".join(signals)
                    + " registrado(s) sem bloquear"
                )
                ctx.log(f"shadow: sinal(is) de disjuntor {', '.join(signals)} (aviso)")
            else:
                ctx.log(f"disjuntor aberto por {', '.join(signals)} na rodada {round_no}")
    write_report()
    ctx.log(f"relatório da rodada {round_no} salvo em {dest} (veredito {verdict})")
    payload = dict(
        report_path=str(dest),
        report=str(dest),
        path=str(dest),
        round=round_no,
        verdict=verdict,
        result=result,
        digest=digest,
        sha256=digest,
        bytes=len(raw),
    )
    if mode in ("shadow", "convergence"):
        payload.update(
            audit_mode=audit_mode,
            short_circuit=bool(short_circuit),
            findings_structured=findings,
            signals=signals,
            review_mode=mode,
        )
    ctx.out(**payload)
    ctx.done.append("review_report")


def cmd_integration_supersede(ctx, args):
    _run_hook(ctx, "integration_capability", "supersede", args)

def cmd_integration_prepare(ctx, args):
    _run_hook(ctx, "integration_capability", "prepare", args)

def cmd_integration_checks(ctx, args):
    _run_hook(ctx, "integration_checks", args)

def cmd_test_gate(ctx: Ctx, args):
    _run_hook(ctx, "candidate_gate", args)

def cmd_integration_complete(ctx, args):
    _run_hook(ctx, "integration_capability", "complete", args)

def observe_delivery(ctx):
    _run_hook(ctx, "observe")

def cmd_review_final(ctx: Ctx, args):
    _run_hook(ctx, "final_review", args)

def final_review_start(run_dir, unit_id, worktree, correction_round=None, author_approved=None):
    """Adaptador comum aos runners oficiais e ao comando usado para revisão nativa."""
    with sk_state.notify_batch(), sk_state.delivery_lock(Path(run_dir)):
        ctx = Ctx(argparse.Namespace(cmd="review-final", run=str(run_dir), unit=unit_id))
        if Path(worktree).resolve() != Path(ctx.profile.review_worktree(ctx)).resolve():
            raise Usage("worktree da revisão difere da registrada")
        cmd_review_final(ctx, argparse.Namespace(start=True, finish=None, cancel=None, triage=None,
                          correction_round=correction_round, author_approved=author_approved))
        return {"review_id": ctx.data["review_id"], "candidate": ctx.data["candidate"]}


def final_review_finish(run_dir, unit_id, ticket, result_file):
    with sk_state.notify_batch(), sk_state.delivery_lock(Path(run_dir)):
        ctx = Ctx(argparse.Namespace(cmd="review-final", run=str(run_dir), unit=unit_id))
        cmd_review_final(ctx, argparse.Namespace(start=False, finish=ticket["review_id"], cancel=None, triage=None,
                                                result=str(result_file)))
        return ctx.data["review"]


def cmd_design_review(ctx: Ctx, args):
    _run_hook(ctx, "design_review", args)

def merge_pr(ctx: Ctx) -> dict:
    with sk_merge_lock.repository_lock(ctx.canonical):
        return merge_pr_locked(ctx)


def merge_pr_locked(ctx: Ctx) -> dict:
    """§7.6: confirma/realiza o merge pelo perfil. Devolve o bloco data do gancho."""
    result = ctx.profile.merge(ctx)
    _apply_hook_result(ctx, result)
    return (result or {}).get("data") or {}

def finish_merged(ctx: Ctx, pr: dict, pending: bool):
    info = _run_hook_data(
        ctx, "project_status", ctx.unit, event="already", pr=pr
    )
    already = bool(info.get("already"))
    completion_notified = bool(info.get("completion_notified"))
    post_merge = sk_done.is_post_merge(ctx.config)

    def record(state, unit):
        if post_merge and not unit.get("documentation_synced"):
            unit["status"] = "implemented"
        else:
            unit["status"] = "merged"
        if completion_notified:
            unit["completion_notified"] = True
        unit["pr"] = {**(unit.get("pr") if isinstance(unit.get("pr"), dict) else {}),
                      "number": pr["number"], "state": "MERGED", "merged_at": pr["merged_at"]}
        if state.get("current_us") == ctx.unit_id:
            state["current_us"] = None

    ctx.mutate(record)
    ctx.done.append("estado")
    delivered_now = not (post_merge and not ctx.unit.get("documentation_synced"))
    if delivered_now and not already:
        # O "notificado" só entra depois do envio confirmado no ledger (main, pós-batch).
        ctx.notification_requested = True
    ctx.out(pr=ctx.unit["pr"], cleanup_pending=pending)

def output_docs_sync(ctx: Ctx, cleanup_data):
    """Expõe no JSON de `merge`/`reconcile`/`qa-green` o resultado do `sync-docs`."""
    if not isinstance(cleanup_data, dict):
        return
    docs_sync = cleanup_data.get("docs_sync")
    if not isinstance(docs_sync, dict):
        return
    ctx.out(
        docs_sync=docs_sync,
        documentation_synced=bool(docs_sync.get("documentation_synced")),
        needs_review=bool(docs_sync.get("needs_review")),
    )


def cmd_merge(ctx: Ctx, args):
    ctx.need_open()
    data = merge_pr(ctx)
    if data.get("pending"):
        ctx.out(
            pending=True,
            status="pending",
            pending_ci=data.get("pending_ci"),
        )
        return
    pr = data.get("pr")
    if not pr:
        raise Usage("merge do perfil não devolveu o PR")
    cleanup_data = _run_hook_data(ctx, "post_merge_cleanup", pr)
    pending = bool(cleanup_data.get("pending", False))
    output_docs_sync(ctx, cleanup_data)
    finish_merged(ctx, pr, pending)

def cmd_reconcile(ctx: Ctx, args):
    ctx.need_open()
    ctx.external_merge_approval = getattr(args, "author_approved", None)
    with sk_merge_lock.repository_lock(ctx.canonical):
        result = ctx.profile.reconcile(ctx)
    _apply_hook_result(ctx, result)
    data = (result or {}).get("data") or {}
    if data.get("pending"):
        ctx.out(
            pending=True,
            status="pending",
            pending_ci=data.get("pending_ci"),
        )
        return
    pr = data.get("pr")
    if not pr:
        raise Usage("reconcile do perfil não devolveu o PR")
    cleanup_data = _run_hook_data(ctx, "post_merge_cleanup", pr)
    pending = bool(cleanup_data.get("pending", False))
    output_docs_sync(ctx, cleanup_data)
    finish_merged(ctx, pr, pending)


def cmd_qa_prepare(ctx: Ctx, args):
    ctx.need_open()
    _run_hook(ctx, "qa_prepare", args)


def cmd_qa_green(ctx: Ctx, args):
    _run_hook(ctx, "qa_green", args)


HANDLERS = {
    "open": cmd_open, "hygiene": cmd_hygiene, "publish": cmd_publish, "sync-main": cmd_sync_main,
    "pr": cmd_pr, "evidence": cmd_evidence, "artifacts": cmd_artifacts,
    "review-report": cmd_review_report,
    "design-review": cmd_design_review, "merge": cmd_merge, "reconcile": cmd_reconcile,
    "qa-prepare": cmd_qa_prepare, "qa-green": cmd_qa_green, "review-final": cmd_review_final,
    "integration-supersede": cmd_integration_supersede,
    "integration-prepare": cmd_integration_prepare, "integration-checks": cmd_integration_checks,
    "integration-complete": cmd_integration_complete, "test-gate": cmd_test_gate,
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name, help_):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--run", required=True, help="diretório do run (state.json)")
        p.add_argument("--unit", required=True, help="US-NNN ou BUG-NNN")
        return p

    p = add("open", "branch + worktree + bootstrap do adaptador (§1/§2)")
    p.add_argument("--slug")
    p.add_argument("--kind", choices=("us", "bug"))
    p.add_argument("--no-gen", action="store_true")
    p = add("hygiene", "checagens mecânicas de review (somente leitura)")
    p.add_argument("--trailer", help='ex.: "Co-Authored-By: Nome <e-mail>"')
    add("publish", "portão de publicação + push (§7.2)")
    add("sync-main", "merge de origin/<main_branch> na branch (§7.1)")
    p = add("pr", "portão de completude + PR (§7.3)")
    p.add_argument("--title", required=True)
    p.add_argument("--body-file", required=True)
    p.add_argument("--replace-closed", action="store_true")
    p.add_argument("--reason")
    p.add_argument("--update-body", action="store_true",
                   help="PR já aberto: substitui o corpo pelo --body-file (corpo final antes do merge)")
    add("evidence", "copia a evidência da suíte (§5.5)")
    p = add("artifacts", "registra brief/relatório/revisão da unidade (§2.1/§3)")
    p.add_argument("--brief", help="brief do pacote Android (teto de delivery.android.brief_max_tokens)")
    p.add_argument("--report", help="relatório do implementador")
    p.add_argument("--review", help="revisão adversarial (última rodada)")
    p = add("review-report", "grava report-reviewer-<chave>-c<ciclo>-r<rodada>.md validado do relatório do revisor")
    p.add_argument("--round", type=int, required=True, help="número da rodada (>= 1)")
    p.add_argument("--step", help="etapa do bug (ex.: E1); usa chave <ID>#<ETAPA>")
    p.add_argument("--audit-mode", choices=("full", "narrow"))
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--text-file", help="arquivo com o relatório completo do revisor")
    source.add_argument("--stdin", action="store_true", help="lê o relatório da entrada padrão")
    p = add("review-final", "tentativa final Android vinculada ao candidato/PR/SHA")
    choice = p.add_mutually_exclusive_group(required=True)
    choice.add_argument("--start", action="store_true")
    choice.add_argument("--finish", metavar="REVIEW_ID")
    choice.add_argument("--cancel", metavar="REVIEW_ID")
    choice.add_argument("--triage", metavar="REVIEW_ID")
    choice.add_argument("--native-result", action="store_true",
                        help="monta o JSON de resultado da tentativa a partir do texto do revisor")
    p.add_argument("--review-id", metavar="REVIEW_ID",
                   help="tentativa da revisão final (modo --native-result)")
    p.add_argument("--text-file", help="texto do revisor nativo (com --native-result ou --finish)")
    p.add_argument("--started-at", help="ISO-8601 do início da revisão (default: --start)")
    p.add_argument("--findings-file")
    p.add_argument("--result")
    p.add_argument("--reason")
    p.add_argument("--paired-round1", action="store_true",
                   help="--triage dos achados da rodada 1 no mesmo SHA de uma revisão final APROVAR (runbook §4, bloco Android)")
    p.add_argument("--correction-round", type=int, choices=range(2, 10), metavar="{2..9}")
    p.add_argument("--author-approved")
    p = add("design-review", "pede/aprova a revisão de desenho D-029 (Android [fundação])")
    choice = p.add_mutually_exclusive_group(required=True)
    choice.add_argument("--request", action="store_true", help="registra o pedido e aguarda o autor")
    choice.add_argument("--approve", help="texto literal da aprovação do autor")
    p.add_argument("--question", help="pergunta ao autor no pedido")
    p.add_argument("--request-id", help="ID exato do pedido apresentado ao autor")
    add("merge", "merge do PR + higiene (§7.6)")
    p = add("reconcile", "reavalia CI/merge pendente registrado pelo perfil de entrega")
    p.add_argument("--author-approved", help="autorização literal do autor para registrar merge feito fora do motor (Android)")
    p = add("integration-supersede", "reconcilia PR corretivo já mesclado sem perder evidências")
    p.add_argument("--integration-id", required=True)
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--sha", required=True)
    p.add_argument("--reason", required=True)
    add("integration-prepare", "prepara worktree do merge já realizado com base concorrente")
    add("integration-checks", "executa checks Android no commit efetivamente mesclado")
    add("test-gate", "gate do candidato no SHA atual, com prova vinculada (global e D-065)")
    add("integration-complete", "conclui após checks/review/D-029/QA da integração")
    p = add("qa-prepare", "prepara a QA no checkout principal (§7.5)")
    p.add_argument("--no-build", action="store_true")
    p.add_argument("--checklist-file", help="checklist JSON da QA Android")
    p = add("qa-green", "commit, push e merge após o verde (§8.1)")
    p.add_argument("--message")
    p.add_argument("--message-file")
    p.add_argument("--request-id", help="ID exato do pedido de QA Android")
    p.add_argument("--approve", help="resposta literal do autor à QA Android")
    return parser


def _profile_alias(module_name: str, attr_name: str):
    """Alias explícito que resolve o atributo do perfil a cada chamada."""

    def alias(*args, **kwargs):
        module = __import__(module_name, fromlist=[attr_name])
        return getattr(module, attr_name)(*args, **kwargs)

    alias.__name__ = attr_name
    alias.__qualname__ = attr_name
    return alias


# Compatibilidade fechada (lista explícita, sem união de namespaces): nomes públicos antigos
# delegam ao módulo do perfil; substituir o atributo aqui OU no módulo do perfil intercepta.
android_qa_checklist = _profile_alias("delivery_profiles.android_candidate", "android_qa_checklist")
warn_android_disk_space = _profile_alias("delivery_profiles.android_candidate", "warn_android_disk_space")
require_android_each_sha = _profile_alias("delivery_profiles.android_candidate", "require_android_each_sha")
android_foundation = _profile_alias("delivery_profiles.android_candidate", "android_foundation")
delivery_update = _profile_alias("delivery_profiles.android_candidate", "delivery_update")
project_delivery = _profile_alias("delivery_profiles.android_candidate", "project_delivery")
invalidate_delivery = _profile_alias("delivery_profiles.android_candidate", "invalidate_delivery")
integration_pending = _profile_alias("delivery_profiles.android_candidate", "integration_pending")
evidence_state = _profile_alias("delivery_profiles.android_candidate", "evidence_state")
evidence_worktree = _profile_alias("delivery_profiles.android_candidate", "evidence_worktree")
android_merge_receipt = _profile_alias("delivery_profiles.android_candidate", "android_merge_receipt")
observe_integration = _profile_alias("delivery_profiles.android_candidate", "observe_integration")
corrective_receipt = _profile_alias("delivery_profiles.android_candidate", "corrective_receipt")
checked_integration_checks = _profile_alias("delivery_profiles.android_candidate", "checked_integration_checks")
checked_test_gate = _profile_alias("delivery_profiles.android_candidate", "checked_test_gate")
android_pr = _profile_alias("delivery_profiles.android_candidate", "android_pr")
checked_final_review = _profile_alias("delivery_profiles.android_candidate", "checked_final_review")
require_design_approval = _profile_alias("delivery_profiles.android_candidate", "require_design_approval")
merge_android = _profile_alias("delivery_profiles.android_candidate", "merge_android")
cleanup_android = _profile_alias("delivery_profiles.android_candidate", "cleanup_android")
gradle_cache_processes = _profile_alias("delivery_profiles.android_candidate", "gradle_cache_processes")
_path_token_present = _profile_alias("delivery_profiles.android_candidate", "_path_token_present")
_wait_gradle_cache_idle = _profile_alias("delivery_profiles.android_candidate", "_wait_gradle_cache_idle")
_tree_size = _profile_alias("delivery_profiles.android_candidate", "_tree_size")
_human_size = _profile_alias("delivery_profiles.android_candidate", "_human_size")
_remove_tree = _profile_alias("delivery_profiles.android_candidate", "_remove_tree")
_stop_gradle = _profile_alias("delivery_profiles.android_candidate", "_stop_gradle")
android_build_targets = _profile_alias("delivery_profiles.android_candidate", "android_build_targets")
android_cleanup_plan = _profile_alias("delivery_profiles.android_candidate", "android_cleanup_plan")
cleanup_merged_android = _profile_alias("delivery_profiles.android_candidate", "cleanup_merged_android")
sweep_integration_android_cache = _profile_alias("delivery_profiles.android_candidate", "sweep_integration_android_cache")
sweep_merged_android_caches = _profile_alias("delivery_profiles.android_candidate", "sweep_merged_android_caches")
qa_awaiting = _profile_alias("delivery_profiles.android_candidate", "qa_awaiting")
cmd_qa_prepare_android = _profile_alias("delivery_profiles.android_candidate", "cmd_qa_prepare_android")
cmd_qa_green_android = _profile_alias("delivery_profiles.android_candidate", "cmd_qa_green_android")
cleanup = _profile_alias("delivery_profiles.standard", "cleanup")


def emit(ctx_or_none, step, unit, ok, failed, extra=None, done=None):
    payload = {"ok": ok, "step": step, "unit": unit, "done": done or [], "failed": failed}
    payload.update(extra or {})
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def unit_notification_confirmed(batch, unit_id) -> bool:
    """Envio de conclusão da unidade confirmado no batch.

    Credita pela união das chaves pré-gravadas (staged): o laço de pendings de
    um item pode confirmar a chave staged por outro item do mesmo batch.
    """
    staged = set()
    for item in batch:
        staged |= set(item.get("staged_keys") or ())
    return any(
        result.get("key") in staged
        and result.get("status") == "confirmed"
        and result.get("event") in ("unit_done", "user_story_done")
        and str(result.get("unit") or "") == unit_id
        for item in batch
        for result in item.get("results") or []
    )


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    ctx = None
    try:
        ctx = Ctx(args)
        code, failed = 0, None
        batch = None
        try:
            with sk_state.notify_batch() as batch, sk_state.delivery_lock(ctx.run_dir):
                ctx.state = sk_state.load_state(ctx.run_dir)
                ctx.idx = next(i for i, unit in enumerate(ctx.state["queue"]) if unit["id"] == ctx.unit_id)
                _refresh_context(ctx)
                HANDLERS[args.cmd](ctx, args)
                if ctx.data.get("pending") is True and "pending_ci" in ctx.data:
                    code = PENDING_EXIT
        except (Fail, sk_delivery.DeliveryError) as exc:
            code, failed = 1, {"check": exc.check, "detail": exc.detail}
            ctx.data.update(getattr(exc, "extra", {}))
        if getattr(ctx, "notification_requested", False) and batch:
            confirmed = unit_notification_confirmed(batch, ctx.unit_id)
            if confirmed:
                ctx.done.append("notificado")
        ctx.heartbeat()
        if code or args.cmd != "hygiene":
            if failed:
                ctx.log(f"falhou em {failed['check']}: {failed['detail'].splitlines()[0]}")
            elif code == PENDING_EXIT:
                ctx.log("pendente: " + ", ".join(ctx.done))
            else:
                ctx.log("ok: " + ", ".join(ctx.done))
        extra = dict(ctx.data)
        if ctx.warnings or args.cmd == "hygiene":
            extra["warnings"] = ctx.warnings
        emit(ctx, args.cmd, ctx.unit_id, code in (0, PENDING_EXIT), failed, extra, ctx.done)
        return code
    except Usage as exc:
        emit(ctx, args.cmd, getattr(ctx, "unit_id", args.unit), False,
             {"check": "uso_ou_ambiente", "detail": str(exc)}, done=getattr(ctx, "done", []))
        return 2
    except SystemExit as exc:  # sk_state.die (estado ilegível, etapas pendentes...)
        if exc.code in (0, None):
            raise
        emit(ctx, args.cmd, args.unit, False,
             {"check": "estado", "detail": "sk_state recusou a operação (ver stderr)"},
             done=getattr(ctx, "done", []))
        return 2


if __name__ == "__main__":
    sys.exit(main())
