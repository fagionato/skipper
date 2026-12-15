#!/usr/bin/env python3
"""Mecânica determinística de uma unidade (US-NNN ou BUG-NNN) do run da `skipper`.

Uso: sk_unit.py <subcomando> --run <RUN_DIR> --unit <US-NNN|BUG-NNN> [opções]

Subcomandos (um por etapa do runbook-execucao.md; cada um faz TODAS as checagens da etapa e para no
primeiro problema com um diagnóstico em JSON):
  open        §1 (pré-existência) + §2 (worktree, bootstrap do adaptador)
  hygiene     checagens mecânicas de review (somente leitura)
  publish     §7.2 portão de identidade e publicação (push com refspec explícito)
  sync-main   §7.1 merge de origin/main na branch (nunca rebase; conflito fica com o orquestrador)
  pr          §7.3 portão de completude + PR (reaproveita PR aberto)
  evidence    §5.5 copia a evidência da suíte para fora da worktree (iOS)
  artifacts   brief/relatório/revisão da unidade no run dir + `*_path` no estado
  design-review  pede/aprova a revisão de desenho D-029 (Android [fundação])
  merge       §7.6 merge do PR (--merge) + higiene (pull ff-only, remove branch/worktree)
  qa-prepare  §7.5 QA: no iOS libera a worktree e põe a branch no principal; no Android
              mantém PR/worktree e não roda build nem switch
  qa-green    iOS: commit/push/merge; Android: registra verde do pedido exato, sem escrever no git
  review-final  Android: inicia/conclui/cancela tentativa final do candidato/PR/SHA

Saída: UM JSON em stdout: {"ok", "step", "unit", "done": [...], "failed": {"check","detail"}|null, ...}.
Código de saída: 0 ok · 1 checagem do procedimento falhou (o orquestrador decide) · 2 uso/ambiente.
O script nunca força (sem --force, sem rebase), nunca adota o que não é da unidade e nunca troca a
branch do checkout principal por conta própria fora do `qa-prepare`/`qa-green`.
Todos os comandos git/gh/adaptador passam por `run()` (lista de argumentos, sem shell).
Somente biblioteca padrão.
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
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

import sk_config
import sk_state
import sk_delivery
import sk_merge_lock
import sk_opencode_runner
import sk_queue_stories

UNIT_RE = re.compile(r"^(US|BUG)-(\d+)$")
TEMP_FILE_RE = re.compile(r"(\.orig|\.rej)$")
# Mínimo de espaço livre na base de worktrees para abrir unidade Android sem risco de ENOSPC (BUG-287).
ANDROID_MIN_FREE_BYTES = 5 * 1024**3
# BUG-290: o `./gradlew --stop` só pede a parada e retorna; o daemon Gradle (e o daemon do compilador
# Kotlin, que o `--stop` não encerra) pode continuar gravando no cache da unidade por alguns segundos.
# Antes do rmtree, esperar os processos Java saírem (com prazo) e repetir a remoção evita o ENOTEMPTY.
GRADLE_STOP_WAIT_SECONDS = 30
GRADLE_STOP_POLL_SECONDS = 0.5
CACHE_REMOVE_ATTEMPTS = 3
CACHE_REMOVE_PAUSE_SECONDS = 0.5

def android_qa_checklist(config):
    android = config["delivery"]["android"]
    gate = list(android["integration"]) or [*android["each_sha"], *android["candidate"]]
    gate_how = " + ".join(gate) if gate else (
        "configure delivery.android.integration/each_sha/candidate no .skipper.toml"
    )
    device = android.get("device") or ""
    lock_script = android.get("device_lock_script") or ""
    if device and lock_script:
        device_how = f"{device} via {lock_script}"
    elif device:
        device_how = device
    elif lock_script:
        device_how = lock_script
    else:
        device_how = "configure delivery.android.device no .skipper.toml"
    return [
        {"item": "PR/worktree da branch Android",
         "how": "conferir o PR e testar o build/APK gerado da worktree, sem simulador"},
        {"item": "Gate Android na worktree", "how": gate_how},
        {"item": "Device/emulador somente se a US exigir", "how": device_how},
    ]
ARTIFACT_FILES = {
    "brief_path": "brief-{unit}.md",
    "report_path": "report-{unit}.md",
    "review_path": "review-{unit}.md",
}
COAUTHOR_RE = re.compile(r"^co-authored-by:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)


class Fail(Exception):
    """Checagem do procedimento falhou (exit 1)."""

    def __init__(self, check: str, detail: str, **extra):
        super().__init__(detail)
        self.check, self.detail, self.extra = check, detail, extra


class Usage(Exception):
    """Erro de uso ou de ambiente (exit 2)."""


# ---------------------------------------------------------------- execução de comandos


def run(cmd, cwd=None, timeout=300, env=None):
    """Único ponto de execução de processos externos (git/gh/make). Sem shell."""
    full_env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_EDITOR="true", GH_PROMPT_DISABLED="1")
    if env:
        full_env.update(env)
    try:
        return subprocess.run(
            list(cmd), cwd=str(cwd) if cwd else None, capture_output=True, text=True,
            timeout=timeout, env=full_env,
        )
    except FileNotFoundError as exc:
        raise Usage(f"comando não encontrado: {cmd[0]} ({exc})")
    except subprocess.TimeoutExpired:
        raise Usage(f"tempo esgotado: {' '.join(map(str, cmd))}")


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
            raise Usage(f"unidade inválida: {args.unit!r} (esperado US-NNN ou BUG-NNN)")
        self.unit_id = f"{match.group(1)}-{match.group(2)}"
        self.unit_l = self.unit_id.lower()
        self.state = sk_state.load_state(self.run_dir)
        self.idx = next(
            (i for i, u in enumerate(self.state.get("queue", [])) if u.get("id") == self.unit_id),
            None,
        )
        if self.idx is None:
            raise Usage(f"{self.unit_id} não pertence à fila do run")
        try:
            self.platform = sk_queue_stories.normalize_platform(
                self.unit.get("platform", ""), self.unit_id
            )
        except sk_queue_stories.PlatformError as exc:
            raise Usage(str(exc))
        repo = self.state.get("repo") or {}
        self.canonical = repo.get("canonical_dir")
        self.base = repo.get("worktrees_base")
        if not self.canonical or not Path(self.canonical).is_dir():
            raise Usage("state.repo.canonical_dir ausente ou inexistente")
        try:
            loaded = sk_config.try_load(self.canonical)
        except sk_config.ConfigError as exc:
            raise Usage(str(exc)) from exc
        self.config = loaded if loaded is not None else sk_config.default_sections()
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
    def wt(self):
        return self.unit.get("worktree")

    def mutate(self, fn):
        """Aplica fn(state, unit) sob file_lock e grava."""
        with sk_state.file_lock(self.run_dir):
            state = sk_state.load_state(self.run_dir)
            self.idx = next(i for i, unit in enumerate(state["queue"]) if unit["id"] == self.unit_id)
            fn(state, state["queue"][self.idx])
            sk_state.save_state(self.run_dir, state)
            self.state = state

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

    def out(self, **extra):
        self.data.update(extra)


def branch_of(cwd) -> str:
    return text(git(cwd, "branch", "--show-current"))


def dirty_files(cwd) -> list[str]:
    return lines(git(cwd, "status", "--porcelain"))


def rev(cwd, ref) -> str | None:
    proc = git(cwd, "rev-parse", "--verify", "-q", ref)
    return text(proc) if proc.returncode == 0 else None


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


# ---------------------------------------------------------------- portões compartilhados


def gate_basic(ctx: Ctx, coauthor=False, trailer=None):
    """Branch registrada, árvore limpa, ≥1 commit (e, se pedido, Co-Authored-By em todos)."""
    wt = ctx.wt
    cur = branch_of(wt)
    if not cur:
        raise Fail("branch", "HEAD solto (sem branch) na worktree")
    if cur in ("main", "master"):
        raise Fail("branch", f"worktree está na {cur}")
    if cur != ctx.branch:
        raise Fail("branch", f"branch atual {cur!r} difere da registrada {ctx.branch!r}")
    ctx.done.append("branch")
    dirty = dirty_files(wt)
    if dirty:
        raise Fail("dirty", "árvore de trabalho suja", files=dirty)
    ctx.done.append("clean")
    count = git(wt, "rev-list", "--count", "origin/main..HEAD")
    if count.returncode != 0:
        raise Usage("origin/main não encontrada na worktree (rode fetch)")
    n = int(text(count) or 0)
    if n < 1:
        raise Fail("no_commits", "nenhum commit em origin/main..HEAD")
    ctx.done.append("commits")
    ctx.out(commits=n)
    if coauthor:
        log = git(wt, "log", "--no-merges", "--format=%H%x00%B%x01", "origin/main..HEAD").stdout or ""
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


def open_prs(cwd, branch, repository=None) -> list[dict]:
    data = gh_json(cwd, "pr", "list", "--head", branch, "--state", "open",
                   "--json", "number,url,headRefName",
                   *(["--repo", repository, "--base", "main"] if repository else []))
    return [p for p in (data or []) if p.get("headRefName", branch) == branch]


# ---------------------------------------------------------------- 1. open


def preexisting(ctx: Ctx, branch: str, target: Path, registered) -> list[dict]:
    pat = re.compile(rf"^(feat|fix)/{re.escape(ctx.unit_l)}(-|$)")
    cands: dict[str, dict] = {}

    def entry(name):
        return cands.setdefault(name, {"branch": name, "where": []})

    ls = git(ctx.canonical, "ls-remote", "--heads", "origin")
    if ls.returncode != 0:
        raise Usage(f"git ls-remote falhou: {tail(ls, 5)}")
    for ln in lines(ls):
        sha, _, ref = ln.partition("\t")
        name = ref.strip()[len("refs/heads/"):]
        if pat.match(name):
            e = entry(name)
            e["where"].append("remote")
            e["remote_sha"] = sha
    refs = git(ctx.canonical, "for-each-ref", "--format=%(refname:short)", "refs/heads")
    for name in lines(refs):
        if pat.match(name.strip()):
            entry(name.strip())["where"].append("local")
    for w in worktrees(ctx.canonical):
        name = w.get("branch_name")
        if name and pat.match(name):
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
        ahead = git(ctx.canonical, "rev-list", "--count", f"origin/main..{sha}") if sha else None
        e["ahead_of_main"] = int(text(ahead)) if ahead is not None and ahead.returncode == 0 else None
    return list(cands.values())


def warn_android_disk_space(ctx: Ctx):
    """Aviso não bloqueante de pouco espaço livre na base de worktrees (BUG-287)."""
    probe = Path(ctx.base).expanduser()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free = shutil.disk_usage(probe).free
    except OSError:
        return
    if free >= ANDROID_MIN_FREE_BYTES:
        return
    ctx.warnings.append(
        f"espaço livre baixo na base de worktrees ({free / 1024**3:.1f} GiB livres, "
        f"mínimo {ANDROID_MIN_FREE_BYTES / 1024**3:.0f} GiB): uma unidade Android pode "
        "encher o disco (cache Gradle isolado + builds); libere espaço antes de continuar — "
        "a limpeza automática só remove .gradle-<unidade>, build/ e android/build/ das "
        "unidades mescladas, nunca ~/.gradle nem o AVD"
    )


def require_android_each_sha(ctx: Ctx):
    if not ctx.config["delivery"]["android"]["each_sha"]:
        raise Usage(
            "delivery.android.each_sha ausente/vazio no .skipper.toml: unidade Android "
            "exige os checks de cada SHA"
        )


def cmd_open(ctx: Ctx, args):
    if ctx.platform == "android":
        require_android_each_sha(ctx)
        # Pré-voo: caches de unidades Android já mescladas que ficaram para trás saem antes de abrir
        # a próxima (a limpeza pós-merge pode ter falhado); depois o aviso de espaço usa o valor real.
        sweep_merged_android_caches(ctx)
        warn_android_disk_space(ctx)
        # O passo de brief precede a worktree (runbook §2.1): sem ele o pacote Android não começa.
        brief_max_tokens = ctx.config["delivery"]["android"]["brief_max_tokens"]
        brief = ctx.unit.get("brief_path")
        if not brief:
            raise Fail(
                "missing_brief",
                f"{ctx.unit_id} é android e não tem brief; compile e registre com "
                "`sk_unit.py artifacts --brief` (runbook §2.1)",
            )
        if not Path(brief).is_file():
            raise Fail("brief_missing", f"brief registrado não existe mais: {brief}")
        try:
            tokens = brief_tokens(brief)
        except (OSError, UnicodeDecodeError) as exc:
            ctx.mutate(lambda _s, unit: unit.__setitem__("brief_path", None))
            raise Fail("brief_ilegivel", f"brief registrado ilegível: {exc}")
        if tokens > brief_max_tokens:
            ctx.mutate(lambda _s, unit: unit.__setitem__("brief_path", None))
            raise Fail(
                "brief_grande",
                f"brief registrado com ~{tokens} tokens (teto {brief_max_tokens}); "
                "registre um brief novo com `artifacts --brief`",
            )
    fetch = git(ctx.canonical, "fetch", "--prune", "origin", "main")
    if fetch.returncode != 0:
        raise Usage(f"git fetch origin main falhou: {tail(fetch, 5)}")
    ctx.done.append("fetch")
    kind = args.kind or ("bug" if ctx.unit_id.startswith("BUG") else "us")
    prefix = "fix" if kind == "bug" else "feat"
    registered = ctx.branch if (ctx.branch and ctx.wt) else None
    slug = sk_queue_stories.slugify(args.slug or ctx.unit.get("title") or ctx.unit_id)
    branch = registered or f"{prefix}/{ctx.unit_l}-{slug}"
    target = Path(ctx.base).expanduser() / ctx.unit_id
    found = preexisting(ctx, branch, target, registered)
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
        wt, base_main = ctx.wt, ctx.unit.get("base_main")
        ctx.done.append("worktree_reutilizada")
    else:
        wt = str(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        base_main = text(git(ctx.canonical, "rev-parse", "origin/main"))
        add = git(ctx.canonical, "worktree", "add", "--no-track", "-b", branch, wt, "origin/main")
        if add.returncode != 0:
            raise Fail("worktree_add", f"git worktree add falhou: {tail(add, 5)}")
        ctx.done.append("worktree_add")

    def record(state, unit):
        unit["worktree"], unit["branch"], unit["base_main"] = wt, branch, base_main
        unit["status"] = "in_progress"
        if state.get("current_us") not in (None, ctx.unit_id):
            ctx.warnings.append(f"current_us era {state['current_us']}; substituído")
        state["current_us"] = ctx.unit_id

    ctx.mutate(record)
    ctx.done.append("estado")
    dirty = dirty_files(wt)
    if dirty:
        raise Fail("dirty", "worktree nova não está limpa", files=dirty)
    ctx.done.append("clean")
    if ctx.platform == "android":
        # O gate Android está configurado no adaptador; o bootstrap não roda na unidade Android.
        ctx.done.append("sem_gen_android")
    elif not args.no_gen:
        verify = ctx.config["verify"]
        bootstrap = verify["bootstrap"]
        if reuse and has_ignored_generated(wt, ctx.config["hygiene"]["ignore_generated"]):
            pass
        elif not bootstrap:
            ctx.done.append("sem_bootstrap")
        else:
            for spec in bootstrap:
                gen = run(command_argv(spec, "verify.bootstrap"), wt,
                          timeout=verify["bootstrap_timeout_s"])
                if gen.returncode != 0:
                    raise Fail("gen", f"{spec} falhou:\n{tail(gen)}")
            ctx.done.append("gen")
    ctx.out(
        worktree=wt, branch=branch, base_main=base_main, platform=ctx.platform, reused=reuse
    )


# ---------------------------------------------------------------- 2. hygiene


def cmd_hygiene(ctx: Ctx, args):
    ctx.need_worktree()
    gate_basic(ctx, coauthor=True, trailer=args.trailer)
    wt = ctx.wt
    names = lines(git(wt, "diff", "--name-only", "origin/main...HEAD"))
    added = lines(git(wt, "diff", "--name-only", "--diff-filter=A", "origin/main...HEAD"))
    generated = ctx.config["hygiene"]["ignore_generated"]
    for path in added:
        base = path.rsplit("/", 1)[-1]
        if (TEMP_FILE_RE.search(base) or base == ".DS_Store"
                or matches_ignored_generated(path, generated)):
            ctx.warnings.append(f"arquivo temporário/gerado adicionado no diff: {path}")
    ctx.done.append("temp_files")
    ctx.out(files_changed=len(names))


# ---------------------------------------------------------------- 3. publish


def cmd_publish(ctx: Ctx, args):
    if integration_pending(ctx.unit):
        raise Fail("integration_pending", "PR já mesclado; use o fluxo integration-* sem alterar a branch fonte")
    ctx.need_worktree()
    gate_basic(ctx)
    wt, branch = ctx.wt, ctx.branch
    fetch = git(wt, "fetch", "origin", "main")
    if fetch.returncode != 0:
        raise Usage(f"git fetch origin main falhou: {tail(fetch, 5)}")
    main_before = text(git(wt, "rev-parse", "origin/main"))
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
    fetch = git(wt, "fetch", "origin", "main")
    if fetch.returncode != 0:
        raise Usage(f"git fetch origin main falhou: {tail(fetch, 5)}")
    main_after = text(git(wt, "rev-parse", "origin/main"))
    ctx.out(head=head, pushed=pushed, main=main_after)
    if main_after != main_before:
        raise Fail("main_moved", f"origin/main mudou durante a publicação: {main_before[:12]} -> {main_after[:12]}",
                   main_before=main_before)
    ctx.done.append("main_estavel")
    if ctx.platform == "android" and ctx.unit.get("pr"):
        observe_delivery(ctx)


# ---------------------------------------------------------------- 4. sync-main


def unmerged(cwd) -> list[str]:
    return lines(git(cwd, "diff", "--name-only", "--diff-filter=U"))


def cmd_sync_main(ctx: Ctx, args):
    if integration_pending(ctx.unit):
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
    fetch = git(wt, "fetch", "--prune", "origin", "main")
    if fetch.returncode != 0:
        raise Usage(f"git fetch origin main falhou: {tail(fetch, 5)}")
    ctx.done.append("fetch")
    main = text(git(wt, "rev-parse", "origin/main"))
    if is_ancestor(wt, "origin/main", "HEAD"):
        ctx.out(merged=False, main=main)
        ctx.done.append("ja_atualizada")
        return
    invalidate_delivery(ctx, "origin/main avançou", "sync_required")
    dirty = dirty_files(wt)
    if dirty:
        raise Fail("dirty", "árvore suja impede o merge de origin/main", files=dirty)
    merge = git(wt, "merge", "--no-edit", "origin/main")
    if merge.returncode != 0:
        files = unmerged(wt)
        ctx.out(merged=False, main=main)
        if files:
            raise Fail("conflict", "conflito no merge de origin/main (merge deixado aberto)", files=files)
        raise Fail("merge", f"git merge falhou:\n{tail(merge)}")
    ctx.done.append("merge")
    ctx.out(merged=True, main=main)


# ---------------------------------------------------------------- 5. pr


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
            if git(wt, "cat-file", "-e", f"origin/main:{checker_rel}").returncode == 0:
                raise Fail(f"{label}_ausente", f"{checker_rel} existe na origin/main e sumiu da branch")
            continue
        check = run([sys.executable, str(checker)], wt)
        if check.returncode == 1:
            raise Fail(label, f"{checker_rel} falhou no portão de PR:\n{tail(check)}")
        if check.returncode != 0:
            raise Fail(f"{label}_erro", f"{checker_rel} não conseguiu checar (git/uso):\n{tail(check)}")
        ctx.done.append(label)


def cmd_pr(ctx: Ctx, args):
    if integration_pending(ctx.unit):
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
    need_published(ctx, wt)
    check_pr_checks(ctx, wt)
    repository = text(git(wt, "remote", "get-url", "origin")) if ctx.platform == "android" else None
    prs = open_prs(wt, ctx.branch, repository)
    if ctx.platform == "android" and len(prs) > 1:
        raise Fail("ambiguous_pr", "mais de um PR corresponde à branch/base; registre a identidade correta explicitamente")
    registered = sk_state.pr_number(ctx.unit.get("pr")) if ctx.platform == "android" else None
    if args.replace_closed:
        if ctx.platform != "android" or not registered or not (args.reason or "").strip():
            raise Fail("pr_replacement", "substituição exige PR Android registrado e --reason")
        old_info, old_identity = android_pr(ctx)
        if old_info.get("state") != "closed" or old_info.get("merged"):
            raise Fail("pr_replacement", "só PR fechado sem merge pode ser substituído")
        def replace(_run, unit):
            state = copy.deepcopy(unit.get("delivery") or sk_delivery.initial())
            state.setdefault("pr_replacements", []).append({"identity": old_identity,
                "reason": args.reason.strip(), "recorded_at": sk_state.now_local()})
            sk_delivery.invalidate(state, "PR fechado substituído explicitamente", "review_required")
            unit["delivery"], unit["pr"] = state, None
            project_delivery(unit)
        # Registro atômico antes da criação; retry sem --replace-closed completa a operação.
        ctx.mutate(replace)
        registered = None
    if registered and (not prs or prs[0]["number"] != registered):
        raise Fail("pr_identity", "o PR registrado não corresponde ao PR aberto; use --replace-closed --reason")
    if args.update_body and not prs:
        raise Usage("--update-body exige o PR da unidade já aberto")
    if prs:
        pr = prs[0]
        ctx.done.append("pr_existente")
        if ctx.platform == "android" and registered != pr["number"]:
            # PR não registrado (retomada após o create ou PR adotado) nasce sob D-065, como o criado aqui.
            delivery_update(ctx, lambda state: state.__setitem__("test_gate_required", True))
        if args.update_body:
            # O PR abre antes da revisão (runbook §7.3); o corpo final entra antes do merge.
            edit = run(["gh", "pr", "edit", str(pr["number"]), "--body-file", str(body),
                        *(["--repo", repository] if repository else [])], wt)
            if edit.returncode != 0:
                raise Fail("pr_edit", f"gh pr edit falhou:\n{tail(edit)}")
            ctx.done.append("pr_corpo_atualizado")
    else:
        create = run(["gh", "pr", "create", "--base", "main", "--head", ctx.branch,
                      "--title", args.title, "--body-file", str(body),
                      *(["--repo", repository] if repository else [])], wt)
        if create.returncode != 0:
            raise Fail("pr_create", f"gh pr create falhou:\n{tail(create)}")
        prs = open_prs(wt, ctx.branch, repository)
        if not prs:
            raise Usage("PR criado, mas não encontrado por `gh pr list --head`")
        pr = prs[0]
        ctx.done.append("pr_create")
        if ctx.platform == "android":
            # D-065: o PR abre antes do gate do candidato; o merge passa a exigir a prova do test-gate.
            delivery_update(ctx, lambda state: state.__setitem__("test_gate_required", True))
    record = {"number": pr["number"], "url": pr.get("url"), "state": "OPEN"}
    ctx.mutate(lambda _s, unit: unit.__setitem__("pr", record))
    ctx.done.append("estado")
    commits = lines(git(wt, "log", "--oneline", "origin/main..HEAD"))
    files = lines(git(wt, "diff", "--name-status", "origin/main...HEAD"))
    ctx.out(pr=record, commits=commits, files=files)
    if ctx.platform == "android":
        observe_delivery(ctx)


# ---------------------------------------------------------------- 6. evidence


def cmd_evidence(ctx: Ctx, args):
    ctx.need_open()
    if ctx.platform == "android":
        android = ctx.config["delivery"]["android"]
        gate_commands = android["integration"] or [*android["each_sha"], *android["candidate"]]
        gate_text = "`, `".join(gate_commands) if gate_commands else (
            "comandos de delivery.android no .skipper.toml"
        )
        raise Fail(
            "android_evidence",
            f"unidade android: a evidência do gate é a saída de `{gate_text}` no RUN_LOG.md; "
            "`evidence` copia só o run.json da suíte iOS",
        )
    runs = sorted(Path(ctx.wt).glob("build/validation/test-*/run.json"), key=lambda p: p.stat().st_mtime)
    if not runs:
        raise Fail("no_suite_evidence", f"nenhum build/validation/test-*/run.json em {ctx.wt}")
    latest = runs[-1]
    suite = ctx.run_dir / f"evidence-{ctx.unit_l}-suite.json"
    shutil.copy2(latest, suite)
    ctx.done.append("suite")
    out = {"suite": str(suite), "source": str(latest)}
    flakes = latest.parent / "flakes.txt"
    if flakes.is_file():
        dest = ctx.run_dir / f"evidence-{ctx.unit_l}-flakes.txt"
        shutil.copy2(flakes, dest)
        out["flakes"] = str(dest)
        ctx.done.append("flakes")
    ctx.out(evidence=out)


# ---------------------------------------------------------------- 7. artifacts (brief/report/review)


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
        if field == "brief_path":
            try:
                tokens = brief_tokens(source)
            except (OSError, UnicodeDecodeError) as exc:
                raise Usage(f"brief ilegível: {exc}")
            brief_max_tokens = ctx.config["delivery"]["android"]["brief_max_tokens"]
            if tokens > brief_max_tokens:
                # Um brief anterior válido não pode sobreviver à tentativa recusada: sem a invalidação,
                # `open` Android aceitaria a referência velha depois desta falha.
                ctx.mutate(lambda _s, unit: unit.__setitem__("brief_path", None))
                raise Fail(
                    "brief_grande",
                    f"brief com ~{tokens} tokens (teto {brief_max_tokens}); corte contexto "
                    "acessório sem remover os campos 2–6 (handoff-templates.md §0.2)",
                )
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


# ---------------------------------------------------------------- design review (D-029)


def android_foundation(unit) -> bool:
    return unit.get("platform") == "android" and bool(unit.get("foundation"))


REVIEW_VERDICT_RE = re.compile(r"(?im)^##\s*Veredito\s*$\s*(APROVAR|MUDANÇAS NECESSÁRIAS)\b")


def delivery_update(ctx, operation, outer=False):
    def record(_state, unit):
        state = copy.deepcopy(unit.get("delivery") or sk_delivery.initial())
        if not outer and state.get("phase") == "merged_pending_validation":
            validation = (state.get("integration") or {}).get("validation")
            if not validation:
                raise Fail("integration_prepare_required", "rode integration-prepare antes das evidências da integração")
            operation(validation)
            sk_delivery.refresh_phase(validation, android_foundation(unit))
            sk_delivery.touch(state)
        else:
            operation(state)
            sk_delivery.refresh_phase(state, android_foundation(unit))
        unit["delivery"] = state
        project_delivery(unit)
    ctx.mutate(record)


def project_delivery(unit):
    """Projeções para status/watchdogs antigos; os gates só consultam delivery."""
    outer = unit["delivery"]
    pending = integration_pending(unit)
    state = ((outer.get("integration") or {}).get("validation") or sk_delivery.initial()) if pending else outer
    if pending and not (outer.get("integration") or {}).get("validation"):
        previous = (outer.get("integration") or {}).get("previous_validation") or {}
        state["qa_required"] = outer["qa_required"] or bool(previous.get("qa_required"))
    candidate = state.get("candidate") or {}
    identity = candidate.get("identity") or {}
    current_review = state.get("active_review_id")
    valid = not state.get("invalidated_reason")
    for kind, field in (("design", "design_review"), ("qa", "user_test")):
        records = state[f"{kind}_requests"]
        item = copy.deepcopy(records[-1]) if records else {}
        matching = valid and item.get("candidate_id") == candidate.get("id") and item.get("review_id") == current_review
        approved = matching and bool(item.get("approved"))
        if kind == "design":
            if android_foundation(unit):
                unit[field] = {**item, "needed": True, "approved": approved,
                               "sha": identity.get("head_sha"), "pr": identity.get("pr"),
                               "branch": identity.get("branch")}
        elif state["qa_required"]:
            item = item or {"checklist": (unit.get(field) or {}).get("checklist", [])}
            unit[field] = {**item, "needed": True, "awaiting": not approved,
                           "prepared_head": identity.get("head_sha") if matching else None}
    phase = state["phase"]
    if pending:
        pr = unit["pr"]
        unit["pr"] = {**(pr if isinstance(pr, dict) else {}), "number": sk_state.pr_number(pr),
                      "state": "MERGED", "merged_at": outer["merge"]["receipt"]["merged_at"]}
        unit["status"] = "merged_pending_validation"
        return
    unit["status"] = ("awaiting_user_qa" if phase in ("design_pending", "qa_pending")
                      else "review" if phase in ("review_required", "review_running")
                      else "fixing" if phase == "changes_required"
                      else "merged" if phase == "merged" else "verifying")


def invalidate_delivery(ctx, reason, phase="editing"):
    if ctx.platform == "android":
        delivery_update(ctx, lambda state: sk_delivery.invalidate(state, reason, phase))


def integration_pending(unit):
    return (unit.get("delivery") or {}).get("phase") == "merged_pending_validation"


def evidence_state(unit):
    outer = unit.get("delivery") or sk_delivery.initial()
    if integration_pending(unit):
        validation = (outer.get("integration") or {}).get("validation")
        if not validation:
            raise Fail("integration_prepare_required", "merge já ocorreu; rode integration-prepare para validar o commit efetivo")
        return validation
    return outer


def evidence_worktree(ctx):
    if integration_pending(ctx.unit):
        path = (ctx.unit["delivery"].get("integration") or {}).get("worktree")
        if not path:
            raise Fail("integration_prepare_required", "rode integration-prepare antes de lançar o revisor da integração")
        return path
    return ctx.wt


def android_merge_receipt(ctx):
    info, identity = android_pr(ctx)
    if not info.get("merged"):
        raise Fail("pr_not_merged", "o PR ainda não foi mesclado")
    outer = ctx.unit.get("delivery") or sk_delivery.initial()
    expected = (outer.get("candidate") or {}).get("identity") or {}
    compared = {**identity, "base_sha": expected.get("base_sha")}
    if compared != expected:
        raise Fail("merge_identity", "PR/head do recibo difere do candidato aprovado")
    commit = info.get("merge_commit_sha")
    if not commit:
        raise Fail("merge_receipt", "PR mesclado sem SHA do merge")
    must(git(ctx.canonical, "fetch", "origin", "main"), "fetch do recibo de merge")
    parents = text(git(ctx.canonical, "show", "-s", "--format=%P", commit)).split()
    if len(parents) != 2 or parents[1] != expected.get("head_sha"):
        raise Fail("merge_receipt", "merge não tem exatamente o head aprovado como segundo pai")
    if (not is_ancestor(ctx.canonical, commit, "origin/main")
            or not is_ancestor(ctx.canonical, expected["base_sha"], parents[0])):
        raise Fail("merge_receipt", "merge não está na main ou sua base reescreveu o histórico validado")
    receipt = {"merge_commit": commit, "base_sha": parents[0], "head_sha": parents[1],
               "merged_at": info.get("merged_at")}
    return compared, receipt


def observe_integration(ctx):
    compared, receipt = android_merge_receipt(ctx)
    outer = ctx.unit["delivery"]
    if receipt != outer["merge"].get("receipt"):
        raise Fail("merge_receipt", "recibo da integração divergiu")
    integration = outer["integration"]
    wt, branch = integration.get("worktree"), integration.get("branch")
    if not wt or not Path(wt).is_dir() or not integration.get("validation"):
        raise Fail("integration_prepare_required", "rode integration-prepare antes de validar a integração")
    if integration.get("corrective"):
        checked = corrective_receipt(ctx, integration["corrective"]["identity"]["pr"], integration["merge_commit"])
        if checked != integration["corrective"]:
            raise Fail("integration_receipt", "identidade/recibo do PR corretivo divergiu")
    if (not is_ancestor(ctx.canonical, receipt["merge_commit"], integration["merge_commit"])
            or not is_ancestor(ctx.canonical, integration["merge_commit"], "origin/main")):
        raise Fail("integration_receipt", "alvo integrado não descende do merge original na main")
    if branch_of(wt) != branch or rev(wt, "HEAD") != integration["merge_commit"] or dirty_files(wt):
        invalidate_delivery(ctx, "worktree de integração divergiu do commit mesclado")
        raise Fail("integration_worktree", "restaure branch/HEAD/árvore da worktree de integração registrada")
    identity = {**compared, "kind": "integration", "branch": branch,
                "pr_head_branch": compared["branch"], "pr_head_sha": compared["head_sha"],
                "head_sha": integration["merge_commit"], "base_sha": integration["base_sha"],
                "integration_id": integration["id"], "corrective": integration.get("corrective")}
    delivery_update(ctx, lambda state: sk_delivery.synchronize(state, identity, sk_state.now_local(), outer["qa_required"]))
    return identity


def corrective_receipt(ctx, number, target):
    info, identity = android_pr(ctx, number, expected_branch=False)
    if not info.get("merged") or info.get("merge_commit_sha") != target:
        raise Fail("integration_correction", "PR corretivo deve estar mesclado na main exatamente em --sha")
    must(git(ctx.canonical, "fetch", "origin", "main"), "fetch da correção integrada")
    parents = text(git(ctx.canonical, "show", "-s", "--format=%P", target)).split()
    if (len(parents) != 2 or parents[1] != identity["head_sha"]
            or not is_ancestor(ctx.canonical, target, "origin/main")):
        raise Fail("integration_correction", "merge corretivo não está na main ou não contém o head exato do PR")
    # A base da API acompanha main; a identidade arquivada usa a base efetiva imutável.
    identity["base_sha"] = parents[0]
    return {"identity": identity, "receipt": {"merge_commit": target, "base_sha": parents[0],
            "head_sha": parents[1], "merged_at": info.get("merged_at")}}


def cmd_integration_supersede(ctx, args):
    if ctx.platform != "android" or not integration_pending(ctx.unit):
        raise Fail("integration_not_pending", "não há integração Android pendente para reconciliar")
    if not args.reason.strip():
        raise Fail("integration_reason", "registre o diagnóstico e o motivo da substituição")
    _, receipt = android_merge_receipt(ctx)
    outer = ctx.unit["delivery"]
    current = outer["integration"]
    if receipt != outer["merge"]["receipt"]:
        raise Fail("merge_receipt", "recibo original divergiu")
    if current["id"] != args.integration_id:
        if (current.get("supersedes") == args.integration_id
                and current.get("corrective", {}).get("identity", {}).get("pr") == args.pr
                and current["merge_commit"] == args.sha and current.get("reason") == args.reason.strip()):
            # Revalidar também no retry; não trocar IDs nem apagar trabalho já feito.
            if corrective_receipt(ctx, args.pr, args.sha) != current["corrective"]:
                raise Fail("integration_receipt", "recibo corretivo divergiu")
            ctx.out(integration_id=current["id"], next_step="integration-prepare")
            return
        raise Fail("integration_stale", "ID não corresponde à integração pendente vigente")
    validation = current.get("validation") or {}
    if any(r.get("status") == "running" for r in validation.get("reviews", [])):
        raise Fail("review_running", "conclua/cancele o revisor antes de substituir o alvo")
    correction = corrective_receipt(ctx, args.pr, args.sha)
    if (args.pr == sk_state.pr_number(ctx.unit["pr"]) or args.sha == current["merge_commit"]
            or not is_ancestor(ctx.canonical, current["merge_commit"], args.sha)):
        raise Fail("integration_correction", "correção exige outro PR e merge descendente do alvo vigente")
    def replace(state):
        previous = state["integration"]
        state.setdefault("integration_history", []).append(copy.deepcopy(previous))
        state["integration"] = {"id": sk_delivery.identifier(), "merge_commit": args.sha,
            "base_sha": correction["receipt"]["base_sha"], "corrective": correction,
            "supersedes": previous["id"], "reason": args.reason.strip(), "created_at": sk_state.now_local(),
            "worktree": None, "branch": None, "validation": None,
            "previous_validation": copy.deepcopy(previous.get("validation"))}
        sk_delivery.touch(state)
    delivery_update(ctx, replace, outer=True)
    ctx.out(integration_id=ctx.unit["delivery"]["integration"]["id"], next_step="integration-prepare")


def cmd_integration_prepare(ctx, args):
    if ctx.platform != "android" or not integration_pending(ctx.unit):
        raise Fail("integration_not_pending", "não há integração Android concorrente pendente")
    _, receipt = android_merge_receipt(ctx)
    current = ctx.unit["delivery"]["integration"]
    if receipt != ctx.unit["delivery"]["merge"].get("receipt"):
        raise Fail("merge_receipt", "recibo divergiu")
    target_sha = current["merge_commit"]
    if current.get("corrective"):
        if corrective_receipt(ctx, current["corrective"]["identity"]["pr"], target_sha) != current["corrective"]:
            raise Fail("integration_receipt", "recibo corretivo divergiu")
    if not current.get("worktree"):
        target = Path(ctx.base) / f"{ctx.unit_id}-integration-{target_sha[:12]}"
        branch = f"codex/integration-{ctx.unit_l}-{target_sha[:12]}"
        if target.exists() or rev(ctx.canonical, f"refs/heads/{branch}"):
            raise Fail("integration_preexisting", "worktree/branch de integração preexistente não registrada")
        def register(state):
            state["integration"].update(worktree=str(target), branch=branch)
            sk_delivery.touch(state)
        delivery_update(ctx, register, outer=True)
    current = ctx.unit["delivery"]["integration"]
    wt, branch = current["worktree"], current["branch"]
    if not Path(wt).exists():
        if rev(ctx.canonical, f"refs/heads/{branch}"):
            # Recuperação de queda entre criação da branch e registro da worktree.
            if rev(ctx.canonical, branch) != target_sha:
                raise Fail("integration_worktree", "branch de integração registrada divergiu")
            command = ["worktree", "add", wt, branch]
        else:
            command = ["worktree", "add", "--no-track", "-b", branch, wt, target_sha]
        must(git(ctx.canonical, *command), "criação da worktree de integração")
    if (not worktree_listed(ctx.canonical, wt) or branch_of(wt) != branch
            or rev(wt, "HEAD") != target_sha or dirty_files(wt)):
        raise Fail("integration_worktree", "worktree registrada não corresponde ao merge efetivo/árvore limpa")
    if not current.get("validation"):
        def initialize(state):
            validation = copy.deepcopy(state["integration"].pop("previous_validation", None)) or sk_delivery.initial()
            validation.setdefault("correction_round", state.get("correction_round", 1))
            validation.setdefault("budget_import", copy.deepcopy(state.get("budget_import", {"legacy_review_round": 0})))
            validation["verification"] = None
            sk_delivery.invalidate(validation, "novo alvo de integração", "review_required")
            state["integration"]["validation"] = validation
            sk_delivery.touch(state)
        delivery_update(ctx, initialize, outer=True)
    identity = observe_integration(ctx)
    ctx.out(worktree=wt, branch=branch, merge_commit=target_sha,
            candidate=evidence_state(ctx.unit)["candidate"], next_step="integration-checks")


def checked_integration_checks(ctx):
    if not integration_pending(ctx.unit):
        return
    state = evidence_state(ctx.unit)
    proof = state.get("verification") or {}
    candidate = state["candidate"]
    if proof.get("candidate_id") != candidate["id"] or proof.get("passed") is not True:
        raise Fail("integration_checks_pending", "rode integration-checks no commit efetivamente mesclado")
    for command in proof.get("commands") or []:
        path = Path(command["log"])
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != command["digest"]:
            raise Fail("integration_checks_pending", "log da validação de integração ausente/alterado")


def cmd_integration_checks(ctx, args):
    if not integration_pending(ctx.unit):
        raise Fail("integration_not_pending", "não há integração Android concorrente pendente")
    observe_integration(ctx)
    # Reexecutar checks após review exige outra revisão das evidências vigentes.
    def reset(state):
        state["verification"] = None
        if state.get("active_review_id"):
            sk_delivery.invalidate(state, "nova execução de checks de integração", "verifying")
        sk_delivery.touch(state)
    delivery_update(ctx, reset)
    observe_integration(ctx)
    candidate = copy.deepcopy(evidence_state(ctx.unit)["candidate"])
    wt = evidence_worktree(ctx)
    require_android_each_sha(ctx)
    android = ctx.config["delivery"]["android"]
    specs = android["integration"]
    if not specs:
        raise Usage(
            "delivery.android.integration vazio/ausente no .skipper.toml: declare os "
            "comandos de validação da integração"
        )
    spec_argvs = [
        command_argv(spec, "delivery.android.integration") for spec in specs
    ]
    required = []
    for key in ("each_sha", "candidate"):
        for spec in android[key]:
            required.append((spec, command_argv(spec, f"delivery.android.{key}")))
    missing = [spec for spec, argv in required if argv not in spec_argvs]
    if missing:
        raise Usage(
            "delivery.android.integration deve conter todos os comandos de "
            "delivery.android.each_sha e delivery.android.candidate; faltam: "
            + ", ".join(missing)
        )
    records = []
    attempt = sk_delivery.identifier()
    ctx.heartbeat()
    seen_suffixes = set()
    for index, (spec, command) in enumerate(zip(specs, spec_argvs)):
        result = run(command, wt, timeout=android["candidate_timeout_s"])
        suffix = re.sub(r"[^A-Za-z0-9_.-]+", "_", command[-1]).strip("_") or f"check-{index}"
        if suffix in seen_suffixes:
            suffix = f"{index}-{suffix}"
        seen_suffixes.add(suffix)
        path = ctx.run_dir / "evidence" / f"integration-{candidate['id']}-{attempt}-{suffix}.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        content = (result.stdout or "") + (result.stderr or "")
        path.write_text(content, encoding="utf-8")
        records.append({"argv": command, "exit_code": result.returncode, "log": str(path),
                        "digest": hashlib.sha256(path.read_bytes()).hexdigest()})
        if result.returncode:
            def failed(state):
                state["verification"] = {"candidate_id": candidate["id"], "passed": False,
                    "commands": records, "verified_at": sk_state.now_local()}
                state.setdefault("verification_attempts", []).append(copy.deepcopy(state["verification"]))
                sk_delivery.touch(state)
            delivery_update(ctx, failed)
            raise Fail("integration_checks_failed", f"{spec} falhou; integração permanece pendente", log=str(path))
    observe_integration(ctx)
    if evidence_state(ctx.unit)["candidate"] != candidate:
        raise Fail("candidate_stale", "candidato mudou durante os checks")
    def record(state):
        state["verification"] = {"candidate_id": candidate["id"], "passed": True,
                                 "commands": records, "verified_at": sk_state.now_local()}
        state.setdefault("verification_attempts", []).append(copy.deepcopy(state["verification"]))
        sk_delivery.touch(state)
    delivery_update(ctx, record)
    ctx.out(candidate=candidate, verification=evidence_state(ctx.unit)["verification"], next_step="review-final")


def checked_test_gate(ctx):
    """Log da prova do test-gate intacto (como as provas da revisão final e da integração)."""
    state = evidence_state(ctx.unit)
    if not state.get("test_gate_required"):
        return
    gate = state.get("test_gate") or {}
    path = Path(gate.get("log") or "")
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != gate.get("digest"):
        raise Fail("test_gate_pending", "log da prova do test-gate ausente/alterado; rode test-gate de novo")


def cmd_test_gate(ctx, args):
    """D-065: gate do candidato no SHA atual, com prova vinculada ao candidato (runbook §5.3)."""
    if ctx.platform != "android":
        raise Fail("not_android", "test-gate é o portão do candidato Android; iOS conserva o gate atual")
    if integration_pending(ctx.unit):
        raise Fail("integration_pending", "PR já mesclado; use integration-checks")
    require_android_each_sha(ctx)
    android = ctx.config["delivery"]["android"]
    specs = android["candidate"]
    if not specs:
        raise Usage(
            "delivery.android.candidate vazio/ausente no .skipper.toml: declare o comando "
            "do candidato Android"
        )
    observe_delivery(ctx)
    candidate = copy.deepcopy(sk_delivery.require_candidate(evidence_state(ctx.unit)))
    wt = ctx.wt
    head = rev(wt, "HEAD")
    if head != candidate["identity"]["head_sha"]:
        raise Fail("candidate_stale", "HEAD da worktree difere do candidato; publique/registre antes")
    attempt = sk_delivery.identifier()
    path = ctx.run_dir / "evidence" / f"test-gate-{candidate['id']}-{attempt}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    ctx.heartbeat()
    chunks, exit_code = [], 0
    for spec in specs:
        result = run(command_argv(spec, "delivery.android.candidate"), wt,
                     timeout=android["candidate_timeout_s"])
        chunks.append((result.stdout or "") + (result.stderr or ""))
        if result.returncode:
            exit_code = result.returncode
            break
    path.write_text("".join(chunks), encoding="utf-8")
    candidate_text = " + ".join(specs)
    observe_delivery(ctx)
    if rev(wt, "HEAD") != head or evidence_state(ctx.unit)["candidate"] != candidate:
        raise Fail("candidate_stale", f"candidato mudou durante {candidate_text}; rode de novo no novo SHA", log=str(path))
    record = {"candidate_id": candidate["id"], "head_sha": head, "passed": exit_code == 0,
              "exit_code": exit_code, "log": str(path),
              "digest": hashlib.sha256(path.read_bytes()).hexdigest(), "verified_at": sk_state.now_local()}
    delivery_update(ctx, lambda state: sk_delivery.record_test_gate(state, record))
    ctx.log(f"test-gate {head[:12]}: {'verde' if record['passed'] else 'vermelho'} ({path})")
    ctx.out(test_gate=record)
    if not record["passed"]:
        raise Fail("test_gate_failed", f"{candidate_text} falhou no SHA do candidato", log=str(path))


def cmd_integration_complete(ctx, args):
    if not integration_pending(ctx.unit):
        if (ctx.unit.get("delivery") or {}).get("phase") == "merged":
            cmd_merge(ctx, args)
            return
        raise Fail("integration_not_pending", "não há integração Android concorrente pendente")
    observe_integration(ctx)
    checked_integration_checks(ctx)
    checked_final_review(ctx)
    delivery_update(ctx, lambda state: sk_delivery.complete_integration(state, android_foundation(ctx.unit),
                    sk_state.now_local()), outer=True)
    receipt = ctx.unit["delivery"]["merge"]["receipt"]
    record = {"number": sk_state.pr_number(ctx.unit["pr"]), "state": "MERGED", "merged_at": receipt["merged_at"]}
    cleanup_merged_android(ctx)
    sweep_merged_android_caches(ctx)
    pending = cleanup_android(ctx)
    finish_merged(ctx, record, pending)



def android_pr(ctx, number=None, expected_branch=True):
    number = number if number is not None else sk_state.pr_number(ctx.unit.get("pr"))
    if number is None:
        raise Fail("no_pr", f"{ctx.unit_id}: abra e registre o PR antes da entrega Android")
    origin = text(git(ctx.canonical, "remote", "get-url", "origin"))
    if not origin:
        raise Fail("repository_unknown", "origin ausente")
    repository = gh_json(ctx.canonical, "repo", "view", origin, "--json", "id,nameWithOwner,url")
    name = repository.get("nameWithOwner")
    if not repository.get("id") or not name or not re.fullmatch(r"[\w.-]+/[\w.-]+", name):
        raise Fail("repository_unknown", "não foi possível identificar o repositório do origin")
    host = urlparse(repository.get("url") or "").hostname
    if not host or not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        raise Fail("repository_unknown", "host do origin ausente/inválido")
    info = gh_json(ctx.canonical, "api", f"repos/{name}/pulls/{number}", "--hostname", host)
    base, head = info.get("base") or {}, info.get("head") or {}
    base_repo, head_repo = base.get("repo") or {}, head.get("repo") or {}
    if base_repo.get("node_id") != repository["id"] or base_repo.get("full_name", "").lower() != name.lower():
        raise Fail("pr_repository_mismatch", "repositório base do PR diverge do origin registrado")
    if head_repo.get("node_id") != repository["id"]:
        raise Fail("pr_repository_mismatch", "head do PR pertence a outro repositório")
    if info.get("number") != number or not info.get("node_id"):
        raise Fail("pr_identity", "identidade estável do PR ausente/divergente")
    if base.get("ref") != "main":
        raise Fail("pr_base_mismatch", "a base do PR deve ser main")
    if expected_branch and head.get("ref") != ctx.branch:
        raise Fail("pr_branch_mismatch", "a branch head do PR difere da branch registrada")
    identity = {"host": host, "repo": name, "repo_id": repository["id"], "head_repo_id": head_repo["node_id"],
                "pr": number, "pr_id": info["node_id"], "branch": head["ref"],
                "head_sha": head.get("sha"), "base_ref": "main", "base_sha": base.get("sha")}
    if not all(identity.values()):
        raise Fail("pr_identity", "PR sem SHA de head/base ou identidade completa")
    return info, identity


def observe_delivery(ctx):
    if integration_pending(ctx.unit):
        return observe_integration(ctx)
    ctx.need_worktree()
    try:
        if branch_of(ctx.wt) != ctx.branch:
            raise Fail("branch", "branch atual da worktree difere da registrada")
        dirty = dirty_files(ctx.wt)
        if dirty:
            raise Fail("dirty", "worktree suja; evidências do candidato não podem ser usadas", files=dirty)
        if git(ctx.wt, "fetch", "origin", "main").returncode != 0:
            raise Usage("git fetch origin main falhou")
        local = rev(ctx.wt, "HEAD")
        remote = remote_head(ctx.wt, ctx.branch)
        if not remote:
            raise Fail("branch_missing", "branch remota ausente com entrega Android pendente")
        if remote != local:
            raise Fail("branch_remote_mismatch", "HEAD local e branch remota divergem; publique antes de revisar")
        info, identity = android_pr(ctx)
        if info.get("state") != "open" or info.get("merged"):
            raise Fail("pr_not_open", "PR não está aberto")
        if identity["head_sha"] != local:
            raise Fail("pr_head_mismatch", "SHA do PR difere do HEAD local/remoto")
        main = rev(ctx.wt, "origin/main")
        if identity["base_sha"] != main or not is_ancestor(ctx.wt, main, local):
            raise Fail("main_not_synced", "main avançou; rode sync-main, valide, publique e revise o novo candidato")
    except Fail as exc:
        invalidate_delivery(ctx, str(exc), "sync_required" if getattr(exc, "check", "") == "main_not_synced" else "editing")
        raise
    needed = bool((ctx.unit.get("user_test") or {}).get("needed"))
    def synchronize(state):
        sk_delivery.synchronize(state, identity, sk_state.now_local(), needed)
    delivery_update(ctx, synchronize)
    return info, identity


def checked_final_review(ctx):
    state = evidence_state(ctx.unit)
    checked_integration_checks(ctx)
    review = sk_delivery.active_review(state)
    path = Path(review.get("result_file") or "")
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != review.get("proof_digest"):
        raise Fail("review_evidence_changed", "resultado da revisão final ausente/alterado; registre nova tentativa")
    return review


def cmd_review_final(ctx, args):
    if ctx.platform != "android":
        raise Fail("not_android", "review-final é o gate de entrega Android; iOS conserva suas rodadas")
    if args.triage:
        if not args.findings_file:
            raise Usage("--triage exige --findings-file")
        try:
            findings = json.loads(Path(args.findings_file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Usage(f"triagem ilegível: {exc}")
        review = next((r for r in evidence_state(ctx.unit).get("reviews", []) if r["id"] == args.triage), {})
        proof = Path(review.get("result_file") or "")
        if not proof.is_file() or hashlib.sha256(proof.read_bytes()).hexdigest() != review.get("proof_digest"):
            raise Fail("review_evidence_changed", "triagem exige a prova original da revisão final")
        delivery_update(ctx, lambda state: sk_delivery.triage_review(state, args.triage, findings,
                         args.author_approved, sk_state.now_local(), paired=args.paired_round1))
        ctx.log(f"triagem final {args.triage}: {json.dumps(findings, ensure_ascii=False)}")
        ctx.out(delivery_phase=ctx.unit["delivery"]["phase"])
        return
    if args.cancel:
        if not args.reason:
            raise Usage("--cancel exige --reason")
        delivery_update(ctx, lambda state: sk_delivery.cancel_review(state, args.cancel, args.reason, sk_state.now_local()))
        ctx.out(delivery=ctx.unit["delivery"])
        return
    if args.start and ctx.state.get("status") != "running":
        raise Fail("run_stopped", "run pausado; revisão final nativa exige retomada explicitamente autorizada")
    observe_delivery(ctx)
    checked_integration_checks(ctx)
    if args.start:
        ticket = {}
        def begin(state):
            sk_delivery.import_budget(state, (ctx.unit.get("rounds") or {}).get("review", 0))
            ticket.update(sk_delivery.begin_review(state, sk_state.now_local(),
                                                  args.correction_round, args.author_approved))
        delivery_update(ctx, begin)
        ctx.out(review_id=ticket["id"], candidate=evidence_state(ctx.unit)["candidate"])
        return
    if not args.result:
        raise Usage("--finish exige --result com o resultado identificado da tentativa")
    path = Path(args.result).expanduser()
    try:
        raw = path.read_bytes()
        result = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise Usage(f"resultado ilegível: {exc}")
    state = evidence_state(ctx.unit)
    ticket = result.get("delivery") or {}
    if ticket.get("review_id") != args.finish or ticket.get("candidate") != state["candidate"]:
        raise Fail("review_stale", "resultado não identifica a tentativa e o candidato exatos")
    expected = state["candidate"]["identity"]
    verdict = REVIEW_VERDICT_RE.search(result.get("final_text") or "")
    before, after = result.get("git_before") or {}, result.get("git") or {}
    unchanged = all(snapshot.get("head") == expected["head_sha"] and snapshot.get("branch") == expected["branch"]
                    and snapshot.get("dirty_files") == 0 for snapshot in (before, after))
    valid = (result.get("status") == "completed" and (result.get("verification") or {}).get("match") is True
             and unchanged and verdict is not None)
    dest = ctx.run_dir / "evidence" / f"final-{args.finish}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.read_bytes() != raw:
        raise Fail("review_finished", "resultado imutável já existe para essa tentativa")
    if not same_file(path, dest):
        dest.write_bytes(raw)
    proof = {"status": "completed" if valid else "failed", "verified": valid,
             "verdict": verdict.group(1).upper() if valid else None,
             "result_file": str(dest), "proof_digest": hashlib.sha256(raw).hexdigest()}
    delivery_update(ctx, lambda state: sk_delivery.finish_review(state, args.finish, proof, sk_state.now_local()))
    ctx.out(review=next(r for r in evidence_state(ctx.unit)["reviews"] if r["id"] == args.finish),
            delivery_phase=ctx.unit["delivery"]["phase"])


def final_review_start(run_dir, unit_id, worktree, correction_round=None, author_approved=None):
    """Adaptador comum aos runners oficiais e ao comando usado para revisão nativa."""
    with sk_state.delivery_lock(Path(run_dir)):
        ctx = Ctx(argparse.Namespace(cmd="review-final", run=str(run_dir), unit=unit_id))
        if Path(worktree).resolve() != Path(evidence_worktree(ctx)).resolve():
            raise Usage("worktree da revisão difere da registrada")
        cmd_review_final(ctx, argparse.Namespace(start=True, finish=None, cancel=None, triage=None,
                          correction_round=correction_round, author_approved=author_approved))
        return {"review_id": ctx.data["review_id"], "candidate": ctx.data["candidate"]}


def final_review_finish(run_dir, unit_id, ticket, result_file):
    with sk_state.delivery_lock(Path(run_dir)):
        ctx = Ctx(argparse.Namespace(cmd="review-final", run=str(run_dir), unit=unit_id))
        cmd_review_final(ctx, argparse.Namespace(start=False, finish=ticket["review_id"], cancel=None, triage=None,
                                                result=str(result_file)))
        return ctx.data["review"]


def require_design_approval(ctx):
    if not android_foundation(ctx.unit):
        return
    observe_delivery(ctx)
    checked_final_review(ctx)
    item = sk_delivery.current_request(evidence_state(ctx.unit), "design")
    if not item.get("approved"):
        raise Fail("design_pending", "peça design-review --request e registre a resposta ao pedido exato")


def cmd_design_review(ctx: Ctx, args):
    if not android_foundation(ctx.unit):
        raise Fail("not_foundation", "D-029 só se aplica a fundação Android")
    revision = evidence_state(ctx.unit).get("revision")
    observe_delivery(ctx)
    checked_final_review(ctx)
    if args.request:
        item, already = {}, []
        def make_request(state):
            request, repeated = sk_delivery.request(state, "design", sk_state.now_local(),
                                                    question=args.question or "Aprova o desenho deste candidato/revisão?")
            item.update(request)
            already.append(repeated)
        delivery_update(ctx, make_request)
        ctx.log(f"D-029 pedido {item['id']}, candidato {item['candidate_id']}, review {item['review_id']}")
        ctx.out(design_review=ctx.unit["design_review"], already=already[0])
    else:
        delivery_update(ctx, lambda state: sk_delivery.approve(state, "design", args.request_id,
                         args.approve, revision, sk_state.now_local()))
        ctx.log(f"D-029 resposta ao pedido {args.request_id}: {args.approve}")
        ctx.out(design_review=ctx.unit["design_review"])



def merge_android(ctx, confirm_only=False):
    try:
        info, identity = android_pr(ctx)
    except Fail as exc:
        if not integration_pending(ctx.unit):
            invalidate_delivery(ctx, str(exc))
        raise
    if info.get("merged"):
        compared, receipt = android_merge_receipt(ctx)
        delivery_update(ctx, lambda state: sk_delivery.reconcile_receipt(state, compared, receipt,
                        sk_state.now_local()), outer=True)
        ctx.done.append("pr_ja_mesclado")
        if integration_pending(ctx.unit):
            raise Fail("integration_pending", "merge realizado com base concorrente; valide a integração antes de concluir",
                       merge_commit=receipt["merge_commit"], next_step="integration-prepare")
        return {"number": identity["pr"], "state": "MERGED", "merged_at": info.get("merged_at")}
    if confirm_only:
        raise Fail("not_merged", "GitHub ainda não confirmou o merge; reconcilie antes de repetir")
    observe_delivery(ctx)
    checked_final_review(ctx)
    state = ctx.unit["delivery"]
    if (ctx.unit.get("user_test") or {}).get("needed") and not state["qa_required"]:
        raise Fail("qa_pending", "QA obrigatório ainda não foi registrado")
    sk_delivery.eligibility(state, android_foundation(ctx.unit))
    identity = state["candidate"]["identity"]
    # Releitura imediatamente antes do merge sob a trava compartilhada do repositório; derivações/flags anteriores não autorizam outro candidato.
    expected_candidate = state["candidate"]["id"]
    observe_delivery(ctx)
    if ctx.unit["delivery"]["candidate"]["id"] != expected_candidate:
        raise Fail("candidate_stale", "candidato mudou antes do merge; nova revisão é obrigatória")
    checked_final_review(ctx)
    checked_test_gate(ctx)
    delivery_update(ctx, lambda state: sk_delivery.begin_merge(state, android_foundation(ctx.unit), sk_state.now_local()))
    merge = run(["gh", "pr", "merge", str(identity["pr"]), "--repo", f"{identity['host']}/{identity['repo']}",
                 "--merge", "--match-head-commit", identity["head_sha"]], ctx.canonical)
    if merge.returncode != 0:
        raise Fail("not_mergeable", f"GitHub recusou o merge do candidato: {tail(merge)}")
    # Reconcilia também o caso em que a resposta se perdeu após o merge remoto.
    return merge_android(ctx, confirm_only=True)


# ---------------------------------------------------------------- merge (compartilhado com qa-green)


def merge_pr(ctx: Ctx) -> dict:
    with sk_merge_lock.repository_lock(ctx.canonical):
        return merge_pr_locked(ctx)


def merge_pr_locked(ctx: Ctx) -> dict:
    """§7.6: confirma/realiza o merge do PR registrado. Devolve {state, merged_at}."""
    if ctx.platform == "android":
        return merge_android(ctx)
    number = sk_state.pr_number(ctx.unit.get("pr"))
    if number is None:
        raise Fail("no_pr", f"{ctx.unit_id} sem PR registrado no estado")
    cwd = ctx.canonical
    fields = "state,mergedAt,mergeable,headRefOid,headRefName,baseRefName"
    info = gh_json(cwd, "pr", "view", str(number), "--json", fields)
    if info.get("state") == "CLOSED":
        raise Fail("pr_closed", f"PR #{number} fechado sem merge")
    if info.get("state") == "MERGED":
        # Retomada pós-merge: o GitHub pode já ter apagado a branch remota; não passe pelos
        # gates de branch/design antes de reconhecer o estado final.
        ctx.done.append("pr_ja_mesclado")
        return {"number": number, "state": "MERGED", "merged_at": info.get("mergedAt")}
    if info.get("headRefName") != ctx.branch:
        raise Fail(
            "pr_branch_mismatch",
            f"PR #{number} aponta para {info.get('headRefName')!r}, não {ctx.branch!r}",
            pr=number,
        )
    if info.get("baseRefName") != "main":
        raise Fail(
            "pr_base_mismatch",
            f"PR #{number} tem base {info.get('baseRefName')!r}, esperado 'main'",
            pr=number,
        )
    if info.get("mergeable") == "CONFLICTING":
        raise Fail("not_mergeable", f"PR #{number} com conflito com a main", pr=number)
    expected = info.get("headRefOid")
    actual = info.get("headRefOid")
    if not expected or not actual:
        raise Fail("pr_head_unknown", f"PR #{number} sem SHA de head para conferir", pr=number)
    if actual != expected:
        raise Fail(
            "pr_head_mismatch",
            f"PR #{number} está no head {actual[:12]}, esperado {expected[:12]}",
            pr=number,
        )
    merge = run(
        ["gh", "pr", "merge", str(number), "--merge", "--match-head-commit", expected], cwd
    )
    if merge.returncode != 0:
        raise Fail(
            "not_mergeable",
            f"gh pr merge #{number} recusado (head aprovado {expected[:12]}):\n{tail(merge)}",
            pr=number,
        )
    info = gh_json(cwd, "pr", "view", str(number), "--json", "state,mergedAt")
    if info.get("state") != "MERGED":
        raise Fail("not_merged", f"PR #{number} continua {info.get('state')} após gh pr merge", pr=number)
    ctx.done.append("pr_merge")
    return {"number": number, "state": "MERGED", "merged_at": info.get("mergedAt")}


def cleanup(ctx: Ctx, switch_canonical=False) -> bool:
    """Higiene pós-merge. Devolve cleanup_pending (nunca força nem troca a branch por conta própria)."""
    can, branch = ctx.canonical, ctx.branch
    pending = False
    if git(can, "fetch", "origin", "main").returncode != 0:
        ctx.warnings.append("git fetch origin main falhou no canonical")
        return True
    if switch_canonical and branch_of(can) == branch:
        dirty = dirty_files(can)
        if dirty:
            ctx.warnings.append("canonical sujo na branch da unidade: não voltei para a main")
            return True
        sw = git(can, "switch", "main")
        if sw.returncode != 0:
            ctx.warnings.append(f"git switch main falhou: {tail(sw, 3)}")
            return True
        ctx.done.append("canonical_na_main")
    cur, dirty = branch_of(can), dirty_files(can)
    can_pull = cur == "main" and not dirty
    if can_pull:
        pull = git(can, "pull", "--ff-only", "origin", "main")
        if pull.returncode != 0:
            ctx.warnings.append(f"git pull --ff-only falhou: {tail(pull, 3)}")
            pending = True
        else:
            ctx.done.append("pull_main")
    else:
        ctx.warnings.append(
            f"canonical em {cur or 'HEAD solto'}{' e sujo' if dirty else ''}: pull, remoção da worktree e da "
            "branch local pulados")
        pending = True
    if remote_head(can, branch):
        delete = git(can, "push", "origin", "--delete", branch)
        if delete.returncode != 0:
            ctx.warnings.append(f"git push origin --delete falhou: {tail(delete, 3)}")
            pending = True
        else:
            ctx.done.append("branch_remota_removida")
    if not can_pull:
        return pending
    if ctx.wt and Path(ctx.wt).exists() and worktree_listed(can, ctx.wt):
        rm = git(can, "worktree", "remove", ctx.wt)
        if rm.returncode != 0:
            ctx.warnings.append(f"git worktree remove recusou (sem --force): {tail(rm, 3)}")
            return True
        ctx.done.append("worktree_removida")
    local = rev(can, f"refs/heads/{branch}")
    if local:
        if not is_ancestor(can, local, "origin/main"):
            ctx.warnings.append(f"HEAD de {branch} não é ancestral de origin/main: branch local mantida")
            return True
        if any(w["branch_name"] == branch for w in worktrees(can)):
            ctx.warnings.append(f"{branch} ainda está em uso por uma worktree: branch local mantida")
            return True
        bd = git(can, "branch", "-D", branch)
        if bd.returncode != 0:
            ctx.warnings.append(f"git branch -D falhou: {tail(bd, 3)}")
            return True
        ctx.done.append("branch_local_removida")
    return pending


def cleanup_android(ctx: Ctx) -> bool:
    """Higiene Android: atualiza a main quando possível, mas preserva a worktree e a branch local."""
    can = ctx.canonical
    if git(can, "fetch", "origin", "main").returncode != 0:
        ctx.warnings.append("git fetch origin main falhou no canonical")
        return True
    cur, dirty = branch_of(can), dirty_files(can)
    if cur != "main" or dirty:
        ctx.warnings.append(
            f"canonical em {cur or 'HEAD solto'}{' e sujo' if dirty else ''}: pull da main pulado; "
            "worktree Android preservada"
        )
        return True
    pull = git(can, "pull", "--ff-only", "origin", "main")
    if pull.returncode != 0:
        ctx.warnings.append(f"git pull --ff-only falhou: {tail(pull, 3)}")
        return True
    ctx.done.extend(["pull_main", "worktree_android_preservada"])
    return False


def _path_token_present(info: str, target: str) -> bool:
    """O caminho aparece como token próprio, com limites dos dois lados.

    `/outro/base/.gradle-US-001/x.jar` não casa com o alvo `/base/.gradle-US-001`, e
    `.gradle-US-0010` não casa com `.gradle-US-001`.
    """
    prefix = ("", " ", "\t", "=", ":", "/", '"', "'")
    suffix = ("", " ", "\t", "/", ":", "=")
    start = 0
    while True:
        index = info.find(target, start)
        if index < 0:
            return False
        before = info[index - 1:index] if index else ""
        after = info[index + len(target):index + len(target) + 1]
        if before in prefix and after in suffix:
            return True
        start = index + 1


def gradle_cache_processes(cache: Path, deadline: float | None = None) -> list[int]:
    """PIDs de processos Java que ainda referenciam o cache Gradle da unidade (BUG-290).

    `./gradlew --stop` só pede a parada e retorna: o daemon Gradle pode continuar gravando
    logs/locks no GRADLE_USER_HOME e o daemon do compilador Kotlin nem é encerrado por ele. Os
    classpaths dos dois vivem dentro do cache (wrapper/dists e caches/modules-2), então o caminho
    aparece na linha de comando; `ps -E` acrescenta o ambiente dos processos do mesmo usuário
    quando a plataforma o suporta. `deadline` limita a consulta (e o fallback sem `-E`) ao orçamento
    restante da espera. Nunca mata processo: quem chama só espera com prazo.
    """
    target = str(cache)
    commands = (["ps", "-A", "-E", "-ww", "-o", "pid=,ucomm=,command="],
                ["ps", "-A", "-ww", "-o", "pid=,ucomm=,command="])
    proc = None
    for command in commands:
        if deadline is None:
            timeout = 60
        else:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise OSError("prazo da espera esgotado ao consultar processos com o cache")
            timeout = min(timeout, 60)
        proc = run(command, timeout=timeout)
        if proc.returncode == 0:
            break
    if proc.returncode != 0:
        raise OSError(f"ps falhou (exit {proc.returncode}): {tail(proc, 3)}")
    pids = []
    for line in (proc.stdout or "").splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) < 3 or not fields[0].isdigit():
            continue
        # `ucomm` é o nome da contabilidade e não quebra com espaços no caminho do executável
        # (ex.: `/Applications/Android Studio.app/.../bin/java`).
        if fields[1].lower() in ("java", "java.exe") and _path_token_present(fields[2], target):
            pids.append(int(fields[0]))
    return pids


def _wait_gradle_cache_idle(ctx: Ctx, cache: Path) -> bool:
    """Espera, com prazo, o cache Gradle ficar sem processo Java que o use (BUG-290).

    O prazo cobre as consultas a `ps` e as pausas; se a consulta estourar o orçamento, avisa e a
    remoção segue (nunca bloqueia o merge).
    """
    deadline = time.monotonic() + GRADLE_STOP_WAIT_SECONDS
    while True:
        if deadline - time.monotonic() <= 0:
            ctx.warnings.append(
                f"prazo de {GRADLE_STOP_WAIT_SECONDS}s esgotado na espera do cache Gradle {cache}; "
                "remoção tentada mesmo assim")
            return False
        try:
            pids = gradle_cache_processes(cache, deadline=deadline)
        except (Usage, OSError) as exc:
            ctx.warnings.append(
                f"não conferiu processos Java com o cache Gradle {cache} ({exc}); "
                "remoção segue sem espera")
            return False
        if not pids:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            ctx.warnings.append(
                f"processos Java ainda usam o cache Gradle {cache} após "
                f"{GRADLE_STOP_WAIT_SECONDS}s (pids {', '.join(map(str, pids))}); "
                "remoção tentada mesmo assim")
            return False
        time.sleep(min(GRADLE_STOP_POLL_SECONDS, remaining))


def _tree_size(path: Path) -> int:
    """Tamanho em bytes do que restou na árvore (só para o aviso de resíduo do BUG-290)."""
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda _exc: None):
        for name in files:
            try:
                total += (Path(root) / name).lstat().st_size
            except OSError:
                continue
    return total


def _human_size(size: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"  # inalcançável: o GiB fecha o laço


def _remove_tree(ctx: Ctx, target: Path, what: str) -> bool:
    """rmtree com 2–3 tentativas curtas; o daemon pode recriar arquivos entre a espera e a remoção.

    Sucesso exige o alvo realmente ausente: `FileNotFoundError` de um arquivo interno apagado pelo
    daemon (Python < 3.13) não é sucesso se a raiz ou outros arquivos ficaram — nesse caso repete.
    Falha final não usa ignore_errors: o que sobrou fica no disco e o aviso informa o tamanho do
    resíduo (BUG-290). Nunca mata processo.
    """
    error = None
    for attempt in range(CACHE_REMOVE_ATTEMPTS):
        try:
            shutil.rmtree(target)
            return True
        except OSError as exc:
            error = exc
            if (isinstance(exc, FileNotFoundError)
                    and not target.exists() and not target.is_symlink()):
                return True
            if attempt + 1 < CACHE_REMOVE_ATTEMPTS:
                time.sleep(CACHE_REMOVE_PAUSE_SECONDS)
    residual = _tree_size(target) if target.exists() else 0
    ctx.warnings.append(
        f"não removeu {what} {target} após {CACHE_REMOVE_ATTEMPTS} tentativas ({error}); "
        f"resíduo de {_human_size(residual)} mantido")
    return False


def _stop_gradle(ctx: Ctx, wt: Path, cache: Path) -> bool:
    """Para o daemon Gradle da unidade antes de remover o cache; sem gradlew, nada a parar."""
    gradlew = wt / "android" / "gradlew"
    if not gradlew.is_file():
        return True
    try:
        proc = run([str(gradlew), "--stop"], cwd=str(wt / "android"), timeout=120,
                   env={"GRADLE_USER_HOME": str(cache)})
    except (Usage, OSError) as exc:
        ctx.warnings.append(f"./gradlew --stop falhou ({exc}); cache Gradle mantido: {cache}")
        return False
    if proc.returncode != 0:
        ctx.warnings.append(
            f"./gradlew --stop falhou (exit {proc.returncode}); cache Gradle mantido: {cache}")
        return False
    # O `--stop` retorna antes de o daemon sair; esperar evita remover o cache em corrida (BUG-290).
    _wait_gradle_cache_idle(ctx, cache)
    return True


def android_build_targets(wt: Path, android_dir: Path) -> tuple[list[Path], str | None]:
    """Alvos `build` da unidade: raiz, `android/build` e todo `android/<módulo>/build` (BUG-290).

    Devolve `(alvos, motivo de recusa)`. Qualquer alvo inválido recusa a limpeza inteira, como no
    BUG-287: nada é apagado (nem o cache) e o wrapper não roda. Um `build` alcançado por diretório
    symlink resolveria fora da worktree e também é recusado.
    """
    targets = [wt / "build", android_dir / "build"]
    try:
        for candidate in sorted(android_dir.glob("*/build")):
            if candidate not in targets:
                targets.append(candidate)
    except OSError as exc:
        return [], f"não listou os builds por módulo em {android_dir}: {exc}"
    for target in targets:
        if target.is_symlink():
            return [], f"build é symlink: {target}"
        if target.exists() and not target.is_dir():
            return [], f"build não é diretório: {target}"
        if not target.resolve().is_relative_to(wt):
            return [], f"build resolve fora da worktree: {target}"
    return targets, None


def android_cleanup_plan(wt_raw: Path, base: Path, unit_id: str | None, global_cache=None,
                         builds: bool = True):
    """Pré-validação completa da limpeza de uma unidade Android (BUG-287/BUG-290).

    Devolve `((wt, cache, builds), None)` quando tudo é seguro e `(None, motivo)` na primeira
    recusa. Compartilhada pela limpeza pós-merge e pela varredura: qualquer alvo inválido recusa a
    unidade inteira — nada é apagado nem o wrapper roda. Exceções de filesystem ficam para o
    chamador (a mensagem de falha difere entre os dois caminhos). Com `builds=False` (cache de
    integração, review #782), os builds da worktree não são validados nem entram no plano: só o
    cache é alvo, e um build inválido ali não recusa a remoção do cache.
    """
    if wt_raw.is_symlink():
        return None, f"worktree é symlink: {wt_raw}"
    wt = wt_raw.resolve()
    cache = sk_opencode_runner.expected_android_cache(wt_raw)
    if not wt.is_relative_to(base) or not cache.is_relative_to(base):
        return None, f"worktree/cache fora da base do run ({base}): {wt}"
    if unit_id is not None and wt.name != unit_id:
        return None, f"worktree {wt.name} diverge da unidade {unit_id}; nada removido: {wt}"
    global_cache = (Path(global_cache).resolve() if global_cache is not None
                    else sk_opencode_runner.global_gradle_cache())
    for path in (wt, cache):
        reason = sk_opencode_runner.android_cache_refusal(path, global_cache)
        if reason:
            return None, reason
    android_dir = wt / "android"
    gradlew = android_dir / "gradlew"
    if android_dir.is_symlink():
        return None, f"android/ é symlink: {android_dir}"
    if android_dir.exists() and not android_dir.is_dir():
        return None, f"android/ não é diretório: {android_dir}"
    if gradlew.is_symlink():
        return None, f"gradlew é symlink: {gradlew}"
    if gradlew.exists() and not gradlew.is_file():
        return None, f"gradlew não é arquivo regular: {gradlew}"
    if builds:
        builds, reason = android_build_targets(wt, android_dir)
        if reason:
            return None, reason
    else:
        builds = []
    return (wt, cache, builds), None


def cleanup_merged_android(ctx: Ctx):
    """Remove cache Gradle isolado e builds da unidade Android já mesclada (BUG-287/BUG-290).

    Depende só do merge confirmado (quem chama já o confirmou); nunca do estado do canonical.
    Não apaga a worktree nem a branch. Recusa symlink, caminho fora da base do run e o cache
    global ~/.gradle. Idempotente e nunca levanta: falha vira aviso em `ctx.warnings`.
    Pré-valida `android/`, `gradlew` e todos os builds antes de qualquer `--stop`/remoção
    (`android_cleanup_plan`): alvo inválido recusa a limpeza inteira, sem apagar nada nem executar
    o wrapper. Depois do `--stop`, espera o daemon Gradle/Kotlin parar de usar o cache e repete o
    rmtree (falha final mantém o cache e informa o resíduo) — BUG-290.
    """
    if ctx.platform != "android" or not ctx.wt:
        return
    try:
        wt_raw = Path(ctx.wt).expanduser()

        def refuse(reason: str):
            ctx.warnings.append(f"limpeza pós-merge Android recusada: {reason}")

        base = Path(ctx.base).expanduser().resolve()
        plan, reason = android_cleanup_plan(
            wt_raw, base, getattr(ctx, "unit_id", None),
            sk_opencode_runner.global_gradle_cache())
        if reason:
            refuse(reason)
            return
        wt, cache, build_targets = plan
        if cache.is_dir() and _stop_gradle(ctx, wt, cache):
            if _remove_tree(ctx, cache, "cache Gradle"):
                ctx.done.append("cache_gradle_removido")
        removed_builds = False
        for target in build_targets:
            if not target.is_dir():
                continue
            if _remove_tree(ctx, target, "build"):
                removed_builds = True
        if removed_builds:
            ctx.done.append("builds_removidos")
    except (OSError, RuntimeError) as exc:
        ctx.warnings.append(
            f"limpeza pós-merge Android falhou ({exc}); merge confirmado não é afetado")


def sweep_integration_android_cache(ctx: Ctx, unit: dict, base: Path, global_cache) -> bool:
    """Remove o cache Gradle da worktree de integração de unidade já mesclada (BUG-293).

    A worktree de integração (`<unidade>-integration-<sha12>`) tem cache irmão próprio e a
    varredura do BUG-290 não o alcançava (o nome diverge do id da unidade). Só roda com a entrega
    `merged` (integração concluída), valida o nome pelo padrão registrado em
    `delivery.integration.worktree` e nos alvos arquivados de `delivery.integration_history`
    (review #782), pula QA pendente e usa a pré-validação em modo cache-only
    (`android_cleanup_plan(builds=False)`, sem exigência de nome já conferida aqui), `_stop_gradle`
    e `_remove_tree`. Nunca levanta; sem cache sobrando, não faz nada.
    """
    unit_id = unit.get("id")
    delivery = unit.get("delivery") or {}
    if delivery.get("phase") != "merged":
        return False
    if qa_awaiting(unit):
        ctx.warnings.append(
            f"varredura de cache de integração pulou {unit_id}: QA do autor ainda pendente")
        return False
    # Alvo vigente + arquivados por supersede (review #782): cada integration-supersede deixa a
    # worktree anterior em integration_history, com o mesmo cache irmão esquecido.
    targets = [(delivery.get("integration") or {}).get("worktree")]
    targets += [(h or {}).get("worktree") for h in delivery.get("integration_history") or []]
    removed_any = False
    for raw in targets:
        if not raw:
            continue
        wt_raw = Path(str(raw)).expanduser()
        if not re.fullmatch(rf"{re.escape(str(unit_id))}-integration-[0-9a-f]{{12}}", wt_raw.name):
            ctx.warnings.append(
                f"varredura de cache de integração recusada para {unit_id}: worktree {wt_raw.name} "
                f"fora do padrão <unidade>-integration-<sha12>")
            continue
        try:
            cache = sk_opencode_runner.expected_android_cache(wt_raw)
            if not cache.is_dir():
                continue
            # builds=False: só o cache é alvo aqui (review #782) — build inválido na worktree de
            # integração não recusa a remoção do cache dela.
            plan, reason = android_cleanup_plan(wt_raw, base, None, global_cache, builds=False)
        except (OSError, RuntimeError) as exc:
            ctx.warnings.append(f"varredura de cache de integração pulou {unit_id}: {exc}")
            continue
        if reason:
            ctx.warnings.append(f"varredura de cache de integração recusada para {unit_id}: {reason}")
            continue
        wt, cache, _builds = plan
        if not _stop_gradle(ctx, wt, cache):
            continue
        if _remove_tree(ctx, cache, f"cache Gradle de integração de {unit_id}"):
            removed_any = True
    return removed_any


def sweep_merged_android_caches(ctx: Ctx):
    """Remove cache Gradle de unidade Android já mesclada que ficou para trás (BUG-290).

    Chamada no `open` (pré-voo de cada unidade) e na limpeza pós-merge: um cache que falhou numa
    unidade anterior (ou que ficou antes do BUG-290) sai na unidade seguinte, sem esperar o fim do
    run. Cobre também o cache da worktree de integração registrada na entrega (BUG-293). Usa a
    mesma pré-validação integral de `cleanup_merged_android` (`android_cleanup_plan`), é
    idempotente e nunca levanta.
    """
    if ctx.platform != "android":
        return
    removed = []
    try:
        base = Path(ctx.base).expanduser().resolve()
        global_cache = sk_opencode_runner.global_gradle_cache()
        for unit in ctx.state.get("queue", []):
            unit_id, worktree = unit.get("id"), unit.get("worktree")
            if not unit_id or unit.get("platform") != "android":
                continue
            delivery = unit.get("delivery") or {}
            if unit.get("status") != "merged" and delivery.get("phase") != "merged":
                continue
            # Cache principal: a unidade corrente acabou de passar por `cleanup_merged_android`
            # neste mesmo comando; repetir aqui só repetiria espera/tentativas de falha recente.
            if unit_id != ctx.unit_id and worktree:
                wt_raw = Path(str(worktree)).expanduser()
                # Sem cache sobrando não há o que varrer; evita recusa/aviso sem alvo. A resolução
                # do caminho fica dentro do try: symlink loop de uma unidade pula só ela (review #782).
                plan = reason = None
                try:
                    has_cache = sk_opencode_runner.expected_android_cache(wt_raw).is_dir()
                except (OSError, RuntimeError) as exc:
                    ctx.warnings.append(f"varredura de cache Android pulou {unit_id}: {exc}")
                    has_cache = False
                if has_cache:
                    try:
                        plan, reason = android_cleanup_plan(wt_raw, base, unit_id, global_cache)
                    except (OSError, RuntimeError) as exc:
                        ctx.warnings.append(f"varredura de cache Android pulou {unit_id}: {exc}")
                    if reason:
                        ctx.warnings.append(
                            f"varredura de cache Android recusada para {unit_id}: {reason}")
                    elif plan is not None:
                        wt, cache, _builds = plan
                        # QA Android usa a worktree preservada: o autor pode estar com um build em
                        # curso, então a varredura não para o daemon nem remove o cache de unidade
                        # com QA pendente.
                        if qa_awaiting(unit):
                            ctx.warnings.append(
                                f"varredura de cache Android pulou {unit_id}: QA do autor ainda pendente")
                        elif _stop_gradle(ctx, wt, cache) and _remove_tree(
                                ctx, cache, f"cache Gradle remanescente de {unit_id}"):
                            removed.append(unit_id)
            # Cache da worktree de integração (BUG-293): vale também para a corrente quando a
            # entrega já está merged (integration-complete chama a varredura após concluir).
            if sweep_integration_android_cache(ctx, unit, base, global_cache):
                if unit_id not in removed:
                    removed.append(unit_id)
    except (OSError, RuntimeError, Usage) as exc:
        ctx.warnings.append(f"varredura de caches Android falhou ({exc}); unidades seguem")
        return
    if removed:
        ctx.done.append("caches_gradle_remanescentes_removidos")


def finish_merged(ctx: Ctx, pr: dict, pending: bool):
    already = (bool(ctx.unit.get("completion_notified")) if ctx.platform == "android" else
               ctx.unit.get("status") == "merged" and (ctx.unit.get("pr") or {}).get("state") == "MERGED")

    def record(state, unit):
        unit["status"] = "merged"
        if ctx.platform == "android":
            unit["completion_notified"] = True
        unit["pr"] = {**(unit.get("pr") if isinstance(unit.get("pr"), dict) else {}),
                      "number": pr["number"], "state": "MERGED", "merged_at": pr["merged_at"]}
        if state.get("current_us") == ctx.unit_id:
            state["current_us"] = None

    ctx.mutate(record)
    ctx.done.append("estado")
    if not already:
        sk_state.notify(ctx.run_dir, "US concluída",
                        f"{ctx.unit_id} — {ctx.unit.get('title', '')} (PR #{pr['number']})")
        ctx.done.append("notificado")
    ctx.out(pr=ctx.unit["pr"], cleanup_pending=pending)


def cmd_merge(ctx: Ctx, args):
    ctx.need_open()
    pr = merge_pr(ctx)
    if ctx.platform == "android":
        cleanup_merged_android(ctx)
        sweep_merged_android_caches(ctx)
    pending = cleanup_android(ctx) if ctx.platform == "android" else cleanup(ctx)
    finish_merged(ctx, pr, pending)


# ---------------------------------------------------------------- 8. qa-prepare


def qa_awaiting(unit) -> bool:
    test = unit.get("user_test") or {}
    return bool(test.get("needed")) and bool(test.get("awaiting"))


def cmd_qa_prepare_android(ctx: Ctx, args):
    observe_delivery(ctx)
    checked_final_review(ctx)
    checklist = (ctx.unit.get("user_test") or {}).get("checklist") or android_qa_checklist(ctx.config)
    if args.checklist_file:
        try:
            checklist = json.loads(Path(args.checklist_file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Usage(f"checklist ilegível: {exc}")
    if not isinstance(checklist, list) or not checklist or any(not isinstance(i, dict) or not i.get("item") for i in checklist):
        raise Usage("checklist deve ser uma lista não vazia de objetos com item/how")
    output = {}
    def prepare(state):
        item, already = sk_delivery.request(state, "qa", sk_state.now_local(), checklist=checklist)
        output.update(request_id=item["id"], already=already, checklist=item["checklist"])
    delivery_update(ctx, prepare)
    ctx.out(android=True, queued=False, worktree=evidence_worktree(ctx), branch=evidence_state(ctx.unit)["candidate"]["identity"]["branch"],
            pr=sk_state.pr_number(ctx.unit.get("pr")), head=rev(evidence_worktree(ctx), "HEAD"), **output)


def cmd_qa_prepare(ctx: Ctx, args):
    ctx.need_open()
    if ctx.platform == "android":
        cmd_qa_prepare_android(ctx, args)
        return
    can, branch = ctx.canonical, ctx.branch
    cur = branch_of(can)
    wt_alive = Path(ctx.wt).is_dir() and worktree_listed(can, ctx.wt)
    if not wt_alive and cur == branch:
        # retomada: a worktree já foi liberada e a branch já está no principal
        head = need_published(ctx, can)
        if ctx.unit.get("status") == "awaiting_user_qa":
            ctx.out(already=True, queued=False, head=head)
            return
        head_wt = head
        ctx.done.append("worktree_ja_liberada")
    else:
        ctx.need_worktree()
        wt = ctx.wt
        if branch_of(wt) != branch:
            raise Fail("branch", f"branch da worktree {branch_of(wt)!r} difere da registrada {branch!r}")
        dirty = dirty_files(wt)
        if dirty:
            raise Fail("dirty", "worktree suja", files=dirty)
        ctx.done.append("clean")
        if git(wt, "fetch", "origin", "main").returncode != 0:
            raise Usage("git fetch origin main falhou")
        head_wt = need_published(ctx, wt)
        if not is_ancestor(wt, "origin/main", "HEAD"):
            raise Fail("main_not_synced", "origin/main não é ancestral de HEAD; rode sync-main e publish")
        ctx.done.append("main_sincronizada")
        dirty_can = dirty_files(can)
        if cur != "main" or dirty_can:
            other = next((u for u in ctx.state["queue"] if u["id"] != ctx.unit_id
                          and u.get("status") == "awaiting_user_qa" and u.get("branch") == cur), None)
            if other:
                ctx.mutate(lambda _s, unit: unit.__setitem__("status", "qa_queued"))
                ctx.done.append("enfileirada")
                ctx.out(queued=True, behind=other["id"])
                return
            raise Fail("canonical_busy",
                       f"checkout principal em {cur or 'HEAD solto'}"
                       f"{' com alterações' if dirty_can else ''}; libere-o (não forço nada)",
                       canonical_branch=cur, files=dirty_can)
        ctx.done.append("canonical_livre")
        rm = git(can, "worktree", "remove", wt)
        if rm.returncode != 0:
            raise Fail("worktree_remove", f"git worktree remove recusou (sem --force):\n{tail(rm)}")
        ctx.done.append("worktree_removida")
        sw = git(can, "switch", branch)
        if sw.returncode != 0:
            raise Fail("switch", f"git switch {branch} falhou:\n{tail(sw)}")
        ctx.done.append("switch")
    head_can = text(git(can, "rev-parse", "HEAD"))
    if head_can != head_wt:
        raise Fail("head_mismatch", f"HEAD do principal {head_can[:12]} difere do registrado {head_wt[:12]}")
    dirty = dirty_files(can)
    if dirty:
        raise Fail("dirty_canonical", "checkout principal sujo após o switch", files=dirty)
    ctx.done.append("head_conferido")
    if not args.no_build:
        verify = ctx.config["verify"]
        commands = [("verify.bootstrap", spec) for spec in verify["bootstrap"]]
        if verify["build"]:
            commands.append(("verify.build", verify["build"]))
        for key, spec in commands:
            argv = command_argv(spec, key)
            proc = run(argv, can, timeout=verify["qa_build_timeout_s"])
            if proc.returncode != 0:
                raise Fail("build", f"{spec} falhou no principal:\n{tail(proc)}", target=spec)
            ctx.done.append(done_tag(argv))
    ctx.mutate(lambda _s, unit: unit.__setitem__("status", "awaiting_user_qa"))
    ctx.done.append("estado")
    ctx.out(queued=False, head=head_can)


# ---------------------------------------------------------------- 9. qa-green


def cmd_qa_green_android(ctx: Ctx, args):
    revision = evidence_state(ctx.unit).get("revision")
    observe_delivery(ctx)
    checked_final_review(ctx)
    if android_foundation(ctx.unit):
        item = sk_delivery.current_request(evidence_state(ctx.unit), "design")
        if not item.get("approved"):
            raise Fail("design_pending", "D-029 pendente; verde de QA não substitui aprovação de desenho")
    delivery_update(ctx, lambda state: sk_delivery.approve(state, "qa", args.request_id,
                    args.approve or "", revision, sk_state.now_local()))
    ctx.log(f"QA resposta ao pedido {args.request_id}: {args.approve}")
    ctx.out(android=True, worktree=evidence_worktree(ctx), head=rev(evidence_worktree(ctx), "HEAD"),
            delivery_phase=ctx.unit["delivery"]["phase"], next_step="integration-complete" if integration_pending(ctx.unit) else "merge")


def cmd_qa_green(ctx: Ctx, args):
    if ctx.platform == "android":
        cmd_qa_green_android(ctx, args)
        return
    ctx.need_open()
    if bool(args.message) == bool(args.message_file):
        raise Usage("informe --message ou --message-file (um só)")
    message = args.message or Path(args.message_file).expanduser().read_text(encoding="utf-8")
    can, branch = ctx.canonical, ctx.branch
    if branch_of(can) == branch:
        unstaged = lines(git(can, "diff", "--name-only"))
        untracked = lines(git(can, "ls-files", "--others", "--exclude-standard"))
        if unstaged or untracked:
            raise Fail("unexpected_changes", "há mudanças não staged ou arquivos não rastreados no principal",
                       unstaged=unstaged, untracked=untracked)
        ctx.done.append("so_staged")
        staged = lines(git(can, "diff", "--cached", "--name-only"))
        head = text(git(can, "rev-parse", "HEAD"))
        if staged:
            fd, tmp = tempfile.mkstemp(prefix="qa-green-", suffix=".txt")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(message.rstrip("\n") + "\n")
                commit = git(can, "commit", "-F", tmp)
            finally:
                os.unlink(tmp)
            if commit.returncode != 0:
                raise Fail("commit", f"git commit falhou:\n{tail(commit)}")
            head = text(git(can, "rev-parse", "HEAD"))
            ctx.done.append("commit")
        elif head != ctx.unit.get("qa_green_head") and remote_head(can, branch) == head:
            raise Fail("nothing_staged", "nada staged para commitar (nem commit pendente de push)")
        if remote_head(can, branch) != head:
            push = git(can, "push", "origin", f"HEAD:refs/heads/{branch}")
            if push.returncode != 0:
                raise Fail("push", f"git push falhou:\n{tail(push)}")
            ctx.done.append("push")
        ctx.mutate(lambda _s, unit: unit.__setitem__("qa_green_head", head))
        ctx.out(head=head)
    else:
        pr_info = sk_state.pr_number(ctx.unit.get("pr"))
        if pr_info is None or ctx.unit.get("qa_green_head") is None:
            raise Fail("not_on_branch", f"checkout principal em {branch_of(can) or 'HEAD solto'}, "
                                        f"não em {branch}")
        ctx.done.append("retomada_apos_push")
    pr = merge_pr(ctx)
    pending = cleanup(ctx, switch_canonical=True)
    finish_merged(ctx, pr, pending)
    queued = next((u["id"] for u in ctx.state["queue"] if u.get("status") == "qa_queued"), None)
    ctx.out(next_queued=queued)


# ---------------------------------------------------------------- CLI


HANDLERS = {
    "open": cmd_open, "hygiene": cmd_hygiene, "publish": cmd_publish, "sync-main": cmd_sync_main,
    "pr": cmd_pr, "evidence": cmd_evidence, "artifacts": cmd_artifacts,
    "design-review": cmd_design_review, "merge": cmd_merge, "qa-prepare": cmd_qa_prepare,
    "qa-green": cmd_qa_green, "review-final": cmd_review_final,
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
    add("sync-main", "merge de origin/main na branch (§7.1)")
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
    p = add("review-final", "tentativa final Android vinculada ao candidato/PR/SHA")
    choice = p.add_mutually_exclusive_group(required=True)
    choice.add_argument("--start", action="store_true")
    choice.add_argument("--finish", metavar="REVIEW_ID")
    choice.add_argument("--cancel", metavar="REVIEW_ID")
    choice.add_argument("--triage", metavar="REVIEW_ID")
    p.add_argument("--findings-file")
    p.add_argument("--result")
    p.add_argument("--reason")
    p.add_argument("--paired-round1", action="store_true",
                   help="--triage dos achados da rodada 1 no mesmo SHA de uma revisão final APROVAR (runbook §4.1)")
    p.add_argument("--correction-round", type=int, choices=(2, 3))
    p.add_argument("--author-approved")
    p = add("design-review", "pede/aprova a revisão de desenho D-029 (Android [fundação])")
    choice = p.add_mutually_exclusive_group(required=True)
    choice.add_argument("--request", action="store_true", help="registra o pedido e aguarda o autor")
    choice.add_argument("--approve", help="texto literal da aprovação do autor")
    p.add_argument("--question", help="pergunta ao autor no pedido")
    p.add_argument("--request-id", help="ID exato do pedido apresentado ao autor")
    add("merge", "merge do PR + higiene (§7.6)")
    p = add("integration-supersede", "reconcilia PR corretivo já mesclado sem perder evidências")
    p.add_argument("--integration-id", required=True)
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--sha", required=True)
    p.add_argument("--reason", required=True)
    add("integration-prepare", "prepara worktree do merge já realizado com base concorrente")
    add("integration-checks", "executa checks Android no commit efetivamente mesclado")
    add("test-gate", "gate do candidato Android no SHA atual, com prova para o merge (D-065)")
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


def emit(ctx_or_none, step, unit, ok, failed, extra=None, done=None):
    payload = {"ok": ok, "step": step, "unit": unit, "done": done or [], "failed": failed}
    payload.update(extra or {})
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    ctx = None
    try:
        ctx = Ctx(args)
        code, failed = 0, None
        try:
            with sk_state.delivery_lock(ctx.run_dir):
                ctx.state = sk_state.load_state(ctx.run_dir)
                ctx.idx = next(i for i, unit in enumerate(ctx.state["queue"]) if unit["id"] == ctx.unit_id)
                ctx.platform = sk_queue_stories.normalize_platform(ctx.unit.get("platform", ""), ctx.unit_id)
                HANDLERS[args.cmd](ctx, args)
        except (Fail, sk_delivery.DeliveryError) as exc:
            code, failed = 1, {"check": exc.check, "detail": exc.detail}
            ctx.data.update(getattr(exc, "extra", {}))
        ctx.heartbeat()
        if code or args.cmd != "hygiene":
            ctx.log(f"falhou em {failed['check']}: {failed['detail'].splitlines()[0]}" if failed
                    else "ok: " + ", ".join(ctx.done))
        extra = dict(ctx.data)
        if ctx.warnings or args.cmd == "hygiene":
            extra["warnings"] = ctx.warnings
        emit(ctx, args.cmd, ctx.unit_id, code == 0, failed, extra, ctx.done)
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
