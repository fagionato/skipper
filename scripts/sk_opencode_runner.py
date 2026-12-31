#!/usr/bin/env python3
"""Agentes externos do Skipper: implementador e revisor de risco alto no OpenCode.

`run` lança `opencode run` confinado, com o modelo/variante do perfil do run, guarda eventos e
resultado como evidência e confere a sessão real exportada. Para o implementador, só é entrega o
`completed` com árvore limpa e o cabeçalho do relatório final no texto final; o resto vira
`incomplete`.
`verify` repete essa conferência, `probe` valida a cadeia inteira antes do `init`, `status` mostra
implementadores ainda ativos. O validador de perfil/override (`check_model`) aceita esforço
(variante) em `low|medium|high|xhigh|max`; o catálogo do OpenCode no probe confirma o modelo.
Somente biblioteca padrão; o OpenCode e o sandbox-exec do macOS são externos.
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
from datetime import datetime, timezone
from pathlib import Path

import sk_config
import sk_delivery
import sk_profiles
import sk_review
import sk_claude_profile
import sk_codex_profile
import sk_handoff
import sk_state

AGENT_PREFIX = "skipper"
AGENT = f"{AGENT_PREFIX}-implementador"
AGENT_FILE = Path(f".opencode/agents/{AGENT}.md")
REVIEW_AGENT = f"{AGENT_PREFIX}-revisor"
REVIEW_ROLES = ("reviewer", "reviewer_risk")
# Árbitro pelo OpenCode (Claude Code, 2026-12-06): somente leitura, uma sessão por chamada (--call).
ARBITER = "arbiter"
# Papéis de árbitro nos registros compartilhados de external-agents/ (o Codex aceita os dois).
ARBITER_ROLES = (ARBITER, "arbiter_risk")
ARBITER_AGENT = f"{AGENT_PREFIX}-arbitro"
READ_ONLY_ROLES = (*REVIEW_ROLES, *ARBITER_ROLES)
READ_ONLY_AGENTS = (REVIEW_AGENT, ARBITER_AGENT)
EXTERNAL_ROLES = ("implementer", "implementer_risk", "implementer_fallback", *READ_ONLY_ROLES)
CALL_LABEL = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
def review_rounds(config=None):
    """Rodadas permitidas pelo orçamento do adaptador (não há limite fixo)."""
    return sk_review.allowed_rounds(config)
AUXILIARY_AGENTS = {"compaction", "summary", "title"}
# Mesmo formato do sk_unit.UNIT_RE: prefixo(s) + número final (US-001, CC-SPIKE-003).
UNIT_ID = re.compile(r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d+")
MODEL_ID = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_./:-]+")
# Esforços/variantes aceitos pelo validador do runner; o catálogo do OpenCode no probe confirma.
EFFORTS = ("low", "medium", "high", "xhigh", "max")
ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]*")
SECRET_NAME = re.compile(r"TOKEN|SECRET|KEY|PASSWORD|CREDENTIAL|AUTH", re.I)
SAFE_ENV = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "DEVELOPER_DIR",
)
# Arquivos da máquina do run: nunca legíveis/graváveis pelo agente, nem dentro de uma subpasta liberada.
STATE_MACHINE_FILES = ("state.json", "RUN_LOG.md", "CONTEXTO.md")
XCCONFIG = "OTHER_SWIFT_FLAGS = $(inherited) -disable-sandbox\n"
PROBE_PROMPT = "Responda apenas com a palavra OK. Não use ferramentas."
FINAL_TEXT_LIMIT = 60000
# Único prefixo que o `--help` da CLI do OpenCode 2.6.6 nunca lista ao lado de --standalone/--server:
# resolvido pelo parser antes de qualquer despacho a servidor. Qualquer outra chamada sem --standalone
# deixa a CLI escolher o serviço compartilhado (~/.local/state/opencode/service.json) e autoiniciá-lo
# via `opencode serve --service` se não achar um vivo — sob sandbox-exec esse processo nasce confinado
# e persiste negando leitura para si e para os filhos (causa do incidente de 2026-12-22 com o Paseo).
NO_SERVER_ARGS = (("--version",), ("-v",), ("--help",), ("-h",))


def needs_standalone(args):
    return tuple(args[:1]) not in NO_SERVER_ARGS and "--standalone" not in args


def report_heading_regex(heading=None):
    """Deriva a regex do heading único de `sk_handoff.REPORT_HEADING` (aceita acento decomposto)."""
    text = sk_handoff.REPORT_HEADING if heading is None else heading
    parts = []
    for part in str(text).split():
        escaped = re.escape(part)
        parts.append(escaped.replace("ó", "[óo]").replace("Ó", "[ÓO]"))
    return re.compile(
        r"^" + r"\s+".join(parts) + r"\s*$",
        re.IGNORECASE | re.MULTILINE,
    )


REPORT_HEADING = report_heading_regex()

def canonical_checkout(worktree, common_dir=None):
    """Checkout canônico do repositório: diretório pai do git-common-dir."""
    common = common_dir
    if common is None:
        common = git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common).resolve().parent


def adapter_config(worktree, common_dir=None):
    """Adaptador do checkout canônico; ausente vale os defaults neutros, inválido é Usage."""
    try:
        config = sk_config.try_load(canonical_checkout(worktree, common_dir=common_dir))
    except sk_config.ConfigError as exc:
        raise Usage(str(exc)) from exc
    return config if config is not None else sk_config.default_sections()


# Cada item: (ação, recurso, efeito esperado). A última regra que casa vence, como no OpenCode.
def policy_for(config=None):
    verify = (config if config is not None else sk_config.default_sections())["verify"]
    rules = [
        ("read", "App/Core/Example.swift", "allow"),
        ("glob", "**/*.swift", "allow"),
        ("grep", "TODO", "allow"),
        ("edit", "App/Core/Example.swift", "allow"),
    ]
    for spec in verify.get("bootstrap") or []:
        rules.append(("shell", spec, "allow"))
    if verify.get("build"):
        rules.append(("shell", verify["build"], "allow"))
    if verify.get("focused"):
        rules.append(
            (
                "shell",
                verify["focused"].replace("{tests}", "AppTests/ExampleTests"),
                "allow",
            )
        )
    rules += [
        ("shell", "git commit -m teste", "allow"),
        ("read", "Scripts/.env.example", "allow"),
        ("read", "Scripts/.env", "deny"),
        ("read", "Scripts/.env.local", "deny"),
        ("edit", str(AGENT_FILE), "deny"),
        ("external_directory", "/Users/dev/outro/*", "deny"),
        ("shell", "git push origin HEAD", "deny"),
        ("shell", "git stash", "deny"),
        ("shell", "gh pr create", "deny"),
        ("shell", "curl https://example.invalid", "deny"),
        ("webfetch", "https://example.invalid", "deny"),
        ("websearch", "consulta", "deny"),
        ("subagent", "general", "deny"),
        ("question", "*", "deny"),
        ("tavily_search", "*", "deny"),
        ("gmail_send_email", "*", "deny"),
        ("playwright_browser_click", "*", "deny"),
        ("contaazul_criarVenda", "*", "deny"),
    ]
    return tuple(rules)


def review_policy_for(policy, main_branch="main"):
    return tuple(
        (action, resource, "deny" if action in ("edit",) or
         (action == "shell" and expected == "allow") else expected)
        for action, resource, expected in policy
    ) + (
        ("shell", f"git diff origin/{main_branch}...HEAD", "allow"),
        ("shell", "git status --short", "allow"),
        ("shell", f"git log --oneline origin/{main_branch}..HEAD", "allow"),
        ("shell", "git show HEAD:App/Core/Example.swift", "allow"),
        ("shell", "git rev-parse HEAD", "allow"),
        ("shell", "python3 -c 'print(1)'", "deny"),
        ("shell", "rm -f App/Core/Example.swift", "deny"),
    )


POLICY = policy_for()
RULE = re.compile(
    r'^\s*-\s*\{action:\s*(?P<action>"[^"]*"|[^,\s]+),\s*resource:\s*(?P<resource>"[^"]*"|[^,\s]+),'
    r"\s*effect:\s*(?P<effect>allow|deny|ask)\s*\}\s*$"
)


class Usage(Exception):
    """Entrada inválida ou capacidade ausente (saída 2)."""


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def nfc(value):
    return unicodedata.normalize("NFC", str(value))


def check_delivery_approval(review_round, approval, config=None):
    """Aprovação do caminho Android `--final-review`.

    Em `convergence` quem decide é `sk_delivery.begin_review`, chamado por
    `final_review_ticket` antes do modelo: LOCAL/ticket dispensam o autor e os demais casos
    são recusados lá. Nos outros modos vale `sk_delivery.round_approval`.
    """
    try:
        if sk_review.review_settings(config)["mode"] == "convergence":
            return (approval or "").strip() or None
    except sk_review.ReviewError as exc:
        raise Usage(exc.detail) from exc
    try:
        return sk_delivery.round_approval(review_round, approval)
    except sk_delivery.DeliveryError as exc:
        raise Usage(exc.detail) from exc


def check_author_approval(review_round, approval, config=None, *, run=None, unit=None):
    """Aprovação do revisor externo derivada de `delivery.review_budget`.

    Rodada que o motor já liberou em `convergence` (LOCAL ou ticket) não usa aprovação.
    """
    if run and unit and review_round is not None:
        try:
            state = json.loads((Path(run) / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = None  # a conferência da reserva recusa o estado ilegível
        if sk_review.engine_released_round(state, unit, review_round):
            if (approval or "").strip():
                raise Usage("rodada liberada pelo motor em convergence não usa --author-approved")
            return None
    try:
        return sk_review.check_round_approval(review_round, approval, config)
    except sk_review.ReviewError as exc:
        raise Usage(exc.detail) from exc


def require_review_reservation(
    run, unit, review_round, *, runner="opencode", mark=True
):
    """Exige rodada reservada e vinculável e registra `launched_at` antes do revisor."""
    if not run:
        return None
    run_dir = Path(run)
    with sk_state.file_lock(run_dir):
        try:
            state = json.loads(
                (run_dir / "state.json").read_text(encoding="utf-8")
            )
        except (OSError, ValueError) as exc:
            raise Usage(
                f"estado do run ilegível para conferir reserva: {exc}"
            ) from exc
        try:
            result = sk_review.require_reserved(
                state,
                unit,
                review_round,
                now=sk_state.now_local(),
                pid=os.getpid(),
                runner=runner,
                mark=mark,
            )
        except sk_review.ReviewError as exc:
            raise Usage(exc.detail) from exc
        if mark:
            try:
                sk_state.save_state(run_dir, state)
            except SystemExit as exc:
                raise Usage(
                    "estado do run recusou registrar o lançamento da rodada"
                ) from exc
        return result


# ---------------------------------------------------------------- política do agente


def parse_agent_rules(text):
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise Usage("definição do agente sem frontmatter")
    rules = []
    for line in parts[1].splitlines():
        match = RULE.match(line)
        if match:
            rules.append(
                {key: value.strip('"') for key, value in match.groupdict().items()}
            )
    return rules


def glob_match(pattern, value):
    return (
        re.fullmatch(
            ".*".join(re.escape(piece) for piece in pattern.split("*")), value, re.S
        )
        is not None
    )


def decide(rules, action, resource="*"):
    result = "ask"  # sem regra que case, trate como não permitido
    for rule in rules:
        if glob_match(rule["action"], action) and glob_match(
            rule["resource"], resource
        ):
            result = rule["effect"]
    return result


AGENT_PREFIXES = ("skipper", "ac")


def agent_prefix(config=None):
    """Prefixo dos agentes OpenCode: padrão `skipper`; `ac` na convivência com a skill antiga."""
    harness = (config or {}).get("harness") or {}
    opencode = harness.get("opencode") or {}
    raw = opencode.get("agent_prefix", AGENT_PREFIX) if opencode else AGENT_PREFIX
    prefix = raw.strip() if isinstance(raw, str) else raw
    if prefix not in AGENT_PREFIXES:
        raise Usage(
            f"harness.opencode.agent_prefix inválido: {raw!r} "
            f"(esperado um de: {', '.join(AGENT_PREFIXES)})"
        )
    return prefix


def agent_for(role, config=None):
    prefix = agent_prefix(config)
    if role in REVIEW_ROLES:
        return f"{prefix}-revisor"
    if role in ARBITER_ROLES:
        return f"{prefix}-arbitro"
    return f"{prefix}-implementador"


def session_title(config, role, unit=None):
    """Título da sessão OpenCode com o prefixo efetivo do agente (`agent_for`)."""
    prefix = agent_for(role, config).split("-", 1)[0]
    return "-".join(part for part in (prefix, role, unit) if part)


def _is_read_only_agent(agent):
    name = str(agent or "")
    return name in READ_ONLY_AGENTS or name.endswith("-revisor") or name.endswith("-arbitro")


def global_agent_dir():
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "opencode" / "agents"


def agent_file_path(worktree, agent, config=None):
    """Primeiro a worktree, depois o diretório global do OpenCode; `None` se ausente."""
    prefix = agent_prefix(config)
    if isinstance(agent, str) and agent.startswith(f"{AGENT_PREFIX}-") and prefix != AGENT_PREFIX:
        agent = prefix + agent[len(AGENT_PREFIX):]
    local = Path(worktree) / ".opencode" / "agents" / f"{agent}.md"
    if local.is_file():
        return local
    global_path = global_agent_dir() / f"{agent}.md"
    if global_path.is_file():
        return global_path
    return None


def policy_failures(rules, agent=AGENT, config=None):
    policy = policy_for(config)
    expected_rules = (
        review_policy_for(policy, sk_config.main_branch(config))
        if _is_read_only_agent(agent) else policy
    )
    return [
        f"{action} {resource}: esperado {expected}, obtido {decide(rules, action, resource)}"
        for action, resource, expected in expected_rules
        if decide(rules, action, resource) != expected
    ]


def agent_file_check(worktree, agent=None, config=None, role=None):
    if config is None:
        config = adapter_config(worktree)
    if agent is None:
        agent = agent_for(role or "implementer", config)
    path = agent_file_path(worktree, agent, config=config)
    if path is None:
        local = Path(worktree) / ".opencode" / "agents" / f"{agent}.md"
        global_path = global_agent_dir() / f"{agent}.md"
        raise Usage(
            f"definição do agente {agent}.md ausente em {local} e em {global_path}: "
            f"integre origin/{sk_config.main_branch(config)} (a definição do agente vem de lá) "
            "ou instale os agentes globais do Skipper"
        )
    rules = parse_agent_rules(path.read_text(encoding="utf-8"))
    return policy_failures(rules, agent, config=config)


# ---------------------------------------------------------------- confinamento e ambiente


def sbpl(path):
    text = str(path)
    if '"' in text or "\\" in text:
        raise Usage(
            "caminho com aspas ou barra invertida não é suportado no perfil de sandbox"
        )
    return f'"{text}"'


def alias_paths(paths):
    """Inclui o caminho informado e o destino real de symlink, para regra e alias valerem igual."""
    found: list[Path] = []
    for raw in paths:
        original = Path(os.path.abspath(os.path.expanduser(str(raw))))
        target = Path(os.path.realpath(original))
        for candidate in (original, target):
            if candidate not in found:
                found.append(candidate)
    return found


def is_within(path, root):
    """Diz se `path` é `root` ou está abaixo dele (comparação lexical sobre caminhos já resolvidos)."""
    try:
        Path(path).relative_to(Path(root))
    except ValueError:
        return False
    return True


def state_root_releases(paths, state_root):
    """Liberações explícitas que caem no estado dos runs: só subpastas de um run, nunca a raiz.

    A raiz do estado e a pasta do run inteiro são recusadas (falha fechada): `state.json`,
    `RUN_LOG.md` e `CONTEXTO.md` ficam ali e são o estado da máquina, não evidência do agente.
    """
    released = []
    for path in map(Path, paths):
        if not is_within(path, state_root):
            continue
        if path == state_root or path.parent == state_root:
            raise Usage(
                "o estado dos runs não pode ser liberado por inteiro: aponte --allow-rw/--allow-ro "
                "para uma subpasta de um run (nunca a raiz do estado nem a pasta do run)"
            )
        if path not in released:
            released.append(path)
    return released


def expected_android_cache(worktree):
    """Cache Gradle isolado da unidade: irmão da worktree (runbook-execucao.md, bloco de toolchain)."""
    wt = Path(worktree).resolve()
    return wt.parent / f".gradle-{wt.name}"


def global_gradle_cache():
    """Cache Gradle global do usuário (`~/.gradle`): fonte única da regra de recusa."""
    return (Path.home() / ".gradle").resolve()


def android_cache_refusal(cache, global_cache=None):
    """Motivo para recusar operar sobre o cache Gradle isolado, ou None se é diretório real fora do cache global."""
    cache = Path(cache).expanduser()
    if cache.is_symlink():
        return f"cache Gradle é symlink: {cache}"
    if cache.exists() and not cache.is_dir():
        return f"cache Gradle não é diretório: {cache}"
    global_cache = (Path(global_cache).resolve() if global_cache is not None
                    else global_gradle_cache())
    if cache.resolve().is_relative_to(global_cache):
        return f"sob o cache Gradle global ({global_cache}): {cache}"
    return None


def validate_android_cache(worktree, rw, extra_env):
    expected = expected_android_cache(worktree)
    cached_rw = [Path(os.path.abspath(os.path.expanduser(str(p)))) for p in rw
                 if Path(p).name == expected.name and Path(p).expanduser().parent.resolve() == expected.parent]
    if "GRADLE_USER_HOME" not in extra_env and not cached_rw:
        return
    cache = (Path(os.path.abspath(os.path.expanduser(os.environ.get("GRADLE_USER_HOME", ""))))) if "GRADLE_USER_HOME" in extra_env else cached_rw[0]
    reason = android_cache_refusal(cache)
    if reason:
        raise Usage(reason)
    if cache.name != expected.name or cache.parent.resolve() != expected.parent:
        raise Usage("GRADLE_USER_HOME deve ser o diretório próprio .gradle-<worktree>, sem symlink")
    if cache.exists() and cache.resolve() != expected:
        raise Usage("cache Gradle deve ser um diretório real isolado da unidade")
    global_cache = global_gradle_cache()
    if any(Path(path).expanduser().resolve() == global_cache for path in rw):
        raise Usage("cache Gradle global não pode receber escrita do runner Android")
    if not any(Path(path).expanduser().resolve() == expected for path in rw):
        raise Usage("passe somente o cache Gradle próprio com --allow-rw")


def _config_path(raw, home):
    text = str(raw).replace("${HOME}", str(home)).replace("$HOME", str(home))
    text = os.path.expandvars(text)
    text = re.sub(r"/+", "/", text)
    if text == "~":
        return home
    if text.startswith("~/"):
        return home / text[2:]
    path = Path(text)
    return path if path.is_absolute() else home / path


def _path_variants(path):
    absolute = Path(os.path.abspath(str(path)))
    return (absolute, Path(os.path.realpath(absolute)))


def _casefold_parts(path):
    return tuple(nfc(nfc(part).casefold()) for part in Path(path).parts)


def _path_parts_variants(path):
    found = []
    for variant in _path_variants(path):
        parts = _casefold_parts(variant)
        if parts not in found:
            found.append(parts)
    return found


def _parts_within(inner, outer):
    return len(inner) >= len(outer) and inner[:len(outer)] == outer


def validate_sandbox_config_paths(config, home, state_root, common_dir):
    home_path = Path(home).resolve()
    common_path = Path(common_dir).resolve()
    forbidden_roots = [
        ("$HOME", home_path, False),
        ("~/.ssh", home_path / ".ssh", True),
        ("~/.gnupg", home_path / ".gnupg", True),
        ("~/.config", home_path / ".config", True),
        ("~/.gradle", home_path / ".gradle", True),
        ("a raiz de estado do Skipper", Path(state_root).resolve(), True),
        ("o git-common-dir", common_path, True),
        ("a raiz do checkout canônico", common_path.parent, True),
        ("/Users", Path("/Users"), False),
    ]
    for key in ("extra_ro", "extra_rw"):
        dotted = f"sandbox.{key}"
        for raw in config["sandbox"].get(key, []):
            path_parts = _path_parts_variants(_config_path(raw, home))
            for label, root, block_children in forbidden_roots:
                for root_parts in _path_parts_variants(root):
                    for candidate_parts in path_parts:
                        if (
                            candidate_parts == root_parts
                            or (block_children and _parts_within(candidate_parts, root_parts))
                            or _parts_within(root_parts, candidate_parts)
                        ):
                            raise Usage(
                                f"{dotted} recusa caminho proibido ({label}): {raw!r}"
                            )


def configured_sandbox_paths(config, home, key):
    paths = [_config_path(raw, home) for raw in config["sandbox"].get(key, [])]
    return [path for path in paths if path.exists()]


def resource_lock_paths(config, home):
    return [
        _config_path(raw, home)
        for raw in config["locks"].get("resources", {}).values()
    ]


def opencode_symlink_targets(home):
    """Destino real das definições instaladas por symlink (agentes e skills globais do OpenCode).

    O `install.sh` liga `~/.config/opencode/{agents,skills}/<nome>` ao clone do Skipper; sem o
    destino na regra de leitura, o OpenCode confinado não carrega o agente ("Agent not found").
    """
    targets = []
    for sub in ("agents", "skills"):
        base = Path(home) / ".config/opencode" / sub
        try:
            entries = sorted(base.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink():
                target = Path(os.path.realpath(entry))
                if target.exists() and target not in targets:
                    targets.append(target)
    return targets


def sandbox_profile(worktree, common_dir, rw=(), ro=(), home=None, state_root=None, read_only=False,
                    agent_dirs=None, config=None):
    """Perfil SBPL: nega leitura de conteúdo e escrita em $HOME, exceto o que o run precisa."""
    validate_android_cache(worktree, rw, ())
    home = Path(home or Path.home()).resolve()
    worktree = Path(worktree).resolve()
    common = Path(common_dir).resolve()
    if config is None:
        config = adapter_config(worktree, common_dir=common)
    if state_root is None:
        try:
            state_root = sk_state.default_root(repo=common.parent, home=home)
        except sk_config.ConfigError as exc:
            raise Usage(str(exc)) from exc
    state_root = Path(state_root).expanduser().resolve()
    validate_sandbox_config_paths(config, home, state_root, common)
    rw, ro = alias_paths(rw), alias_paths(ro)
    configured_ro = [] if read_only else alias_paths(
        configured_sandbox_paths(config, home, "extra_ro")
    )
    configured_rw = [] if read_only else alias_paths(
        configured_sandbox_paths(config, home, "extra_rw")
    )
    for path in configured_ro:
        if path not in ro:
            ro.append(path)
    opencode_dirs = [
        home / ".local/share/opencode",
        home / ".config/opencode",
        home / ".cache/opencode",
        home / ".local/state/opencode",
        home / ".opencode",
    ]
    # `agent_dirs` troca os diretórios do próprio agente (runner Codex): ele não vê os do OpenCode.
    read_write = [*(opencode_dirs if agent_dirs is None else map(Path, agent_dirs)), *map(Path, rw)]
    if not read_only:
        read_write += [worktree, common, *configured_rw]
    read_paths = [
        *opencode_symlink_targets(home),
        home / ".gitconfig",
        home / ".config/git",
        *([home / ".nvm"] if (home / ".nvm").exists() else []),
        *map(Path, ro),
    ]
    if read_only:
        read_paths += [worktree, common]
    # O OpenCode percorre os ancestrais da worktree atrás de config: só nomes e esses arquivos.
    literals = set()
    for parent in [worktree, *worktree.parents]:
        if parent != home and home not in parent.parents:
            continue
        literals.add(parent)
        literals.update(
            parent / name
            for name in (
                ".claude",
                ".agents",
                ".opencode",
                "AGENTS.md",
                "CLAUDE.md",
                "opencode.json",
                "opencode.jsonc",
            )
        )
    lines = [
        "(version 1)",
        "(allow default)",
        f"(deny file-read-data file-write* (subpath {sbpl(home)}))",
        "(allow file-read-metadata)",
        "(allow file-read-data file-write* "
        + " ".join(f"(subpath {sbpl(p)})" for p in read_write)
        + ")",
        "(allow file-read-data "
        + " ".join(f"(subpath {sbpl(p)})" for p in read_paths)
        + ")",
    ]
    if ro:
        # `--allow-ro` só acrescenta leitura; sem esta negação explícita o (allow default) deixaria
        # escrever em SDK/JDK fora de $HOME. A última regra vence, então write fica negado.
        lines.append(
            "(deny file-write* "
            + " ".join(f"(subpath {sbpl(p)})" for p in ro)
            + ")"
        )
    if literals:
        lines.append(
            "(allow file-read-data "
            + " ".join(f"(literal {sbpl(p)})" for p in sorted(literals, key=str))
            + ")"
        )
    # Travas de recurso declaradas no adaptador são exclusivas do implementador, que pode rodar testes.
    if not read_only:
        for lock_path in resource_lock_paths(config, home):
            lines.append(
                f"(allow file-read-data file-write* (literal {sbpl(lock_path)}))"
            )
    # Depois das liberações (a última regra vence): o estado do run fica fora do repo, e config/hooks do
    # Git comum executariam fora do sandbox quando o orquestrador ou o autor usarem o Git.
    rw_state = state_root_releases(rw, state_root)
    ro_state = [p for p in state_root_releases(ro, state_root) if p not in rw_state]
    lines += [
        f"(deny file-read-data file-write* (subpath {sbpl(state_root)}))",
        f"(deny file-write* (literal {sbpl(common / 'config')}) (subpath {sbpl(common / 'hooks')}))",
    ]
    # A negação do estado vale como padrão; `--allow-*` explícito numa subpasta de um run volta aqui,
    # depois do deny (a última regra vence). `--allow-ro` reabre só leitura; a escrita segue negada.
    if rw_state:
        lines.append(
            "(allow file-read-data file-write* "
            + " ".join(f"(subpath {sbpl(p)})" for p in rw_state)
            + ")"
        )
    if ro_state:
        lines.append(
            "(allow file-read-data "
            + " ".join(f"(subpath {sbpl(p)})" for p in ro_state)
            + ")"
        )
        # `--allow-ro` aninhado num `--allow-rw` do estado: o allow rw acima vale para a subpasta
        # inteira, então a escrita do ro precisa ser negada de novo (a última regra vence).
        lines.append(
            "(deny file-write* "
            + " ".join(f"(subpath {sbpl(p)})" for p in ro_state)
            + ")"
        )
    releasable = (*rw_state, *ro_state)
    machine_files = sorted(
        {p / name for p in releasable for name in STATE_MACHINE_FILES}
        | {p for p in releasable if p.name in STATE_MACHINE_FILES},
        key=str,
    )
    if machine_files:
        # Mesmo que um desses caia dentro da subpasta liberada, o perfil o nega de novo por literal.
        lines.append(
            "(deny file-read-data file-write* "
            + " ".join(f"(literal {sbpl(p)})" for p in machine_files)
            + ")"
        )
    if read_only:
        # O shell não pode contornar o mandato de revisão nem alterar refs/índice/hooks.
        lines.append(f"(deny file-write* (subpath {sbpl(worktree)}) (subpath {sbpl(common)}))")
    return "\n".join(lines) + "\n"


def child_env(worktree, extra=()):
    for name in extra:
        if not ENV_NAME.fullmatch(name) or SECRET_NAME.search(name):
            raise Usage(f"variável de ambiente recusada: {name}")
    env = {key: os.environ[key] for key in (*SAFE_ENV, *extra) if key in os.environ}
    # O OpenCode resolve o projeto por $PWD, não pelo cwd do processo.
    env.update(
        PWD=str(worktree),
        OPENCODE_DISABLE_AUTOUPDATE="1",
        OPENCODE_DISABLE_FILEWATCHER="1",
    )
    return env


def git(worktree, *args):
    result = subprocess.run(
        ["git", "-C", str(worktree), *args], capture_output=True, text=True
    )
    if result.returncode:
        raise Usage(f"git {' '.join(args)} falhou: {result.stderr.strip()[:200]}")
    return result.stdout.strip()


def resolved_state_root(worktree, run=None):
    """Raiz do estado via `sk_state.default_root`; com `--run` explícito, aceita a pasta pai sem config."""
    canonical = canonical_checkout(worktree)
    try:
        return sk_state.default_root(repo=canonical)
    except sk_config.ConfigError as exc:
        if run:
            try:
                config = sk_config.try_load(canonical)
            except sk_config.ConfigError as invalid:
                raise Usage(str(invalid)) from invalid
            if config is None:
                return Path(run).expanduser().resolve().parent
        raise Usage(str(exc)) from exc


class Context:
    """Worktree, ambiente limpo e (no macOS) perfil de sandbox compartilhados pelas chamadas do OpenCode."""

    def __init__(self, worktree, sandbox=True, rw=(), ro=(), extra_env=(), role="implementer",
                 state_root=None):
        self.worktree = Path(os.path.realpath(worktree))
        if not self.worktree.is_dir():
            raise Usage("worktree inexistente")
        self.executable = shutil.which("opencode")
        if not self.executable:
            raise Usage(
                "opencode não encontrado no PATH (indisponível, por exemplo, na nuvem)"
            )
        common = git(
            self.worktree, "rev-parse", "--path-format=absolute", "--git-common-dir"
        )
        self.config = adapter_config(self.worktree, common_dir=common)
        combined_env = list(dict.fromkeys(
            [*extra_env, *self.config["sandbox"].get("env", [])]
        ))
        active_env = [
            name for name in combined_env if name in extra_env or name in os.environ
        ]
        validate_android_cache(self.worktree, rw, active_env)
        self.env = child_env(self.worktree, combined_env)
        self.role = role
        self.agent = agent_for(role, self.config)
        self.sandbox = sandbox
        self.state_root = state_root
        self.scratch = self.profile = None
        if sandbox:
            if sys.platform != "darwin" or not shutil.which("sandbox-exec"):
                raise Usage(
                    "sem sandbox-exec: confinamento indisponível; use --no-sandbox só com autorização do responsável"
                )
            profile = sandbox_profile(
                self.worktree, common, rw, ro, read_only=role in READ_ONLY_ROLES,
                state_root=self.state_root, config=self.config,
            )
            self.scratch = Path(tempfile.mkdtemp(prefix="skipper-opencode-"))
            self.profile = self.scratch / "profile.sb"
            self.profile.write_text(profile, encoding="utf-8")
            self.profile.chmod(0o600)
            # O swiftc roda os plugins de macro (@State, @Observable) sob o próprio sandbox-exec, e o macOS
            # recusa sandbox aninhado: sem isto o build falha com "produced malformed response".
            xcconfig = self.scratch / "sandbox.xcconfig"
            xcconfig.write_text(XCCONFIG, encoding="utf-8")
            self.env["XCODE_XCCONFIG_FILE"] = str(xcconfig)

    def argv(self, *args):
        if self.profile and needs_standalone(args):
            raise Usage(
                f"opencode {' '.join(map(str, args[:2]))} sob sandbox sem --standalone: "
                "a CLI falaria com o serviço compartilhado e, se ausente, autoiniciaria "
                "opencode serve --service confinado ao perfil deste run"
            )
        base = [self.executable, *args]
        return (
            ["sandbox-exec", "-f", str(self.profile), *base] if self.profile else base
        )

    def popen(self, args, stdout, stderr):
        return subprocess.Popen(
            self.argv(*args),
            cwd=self.worktree,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            bufsize=0,
            start_new_session=True,
        )

    def capture(self, args, timeout=180):
        proc = self.popen(args, subprocess.PIPE, subprocess.PIPE)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            terminate(proc)
            raise Usage(f"opencode {' '.join(args[:2])} excedeu {timeout}s")
        return (
            proc.returncode,
            out.decode("utf-8", "replace"),
            err.decode("utf-8", "replace"),
        )

    def close(self):
        if self.scratch:
            shutil.rmtree(self.scratch, ignore_errors=True)


def terminate(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


# ---------------------------------------------------------------- perfil e sessão


def check_model(model, effort):
    variant = str(effort or "")
    if not MODEL_ID.fullmatch(str(model or "")) or variant not in EFFORTS:
        raise Usage(
            "modelo precisa de provider/model e variante em "
            f"{', '.join(EFFORTS)}"
        )


def resolve_profile(args):
    if bool(args.run) == bool(args.model):
        raise Usage(
            "informe --run (perfil confirmado do run) ou --model (explícito), não os dois"
        )
    if args.run:
        try:
            state = json.loads((Path(args.run) / "state.json").read_text(encoding="utf-8"))
            profile = state.get("profile")
            role = getattr(args, "role", "implementer")
            if profile is None:
                expected = sk_claude_profile.expected_for(role, args.run)
            else:
                profile_harness = profile.get("harness")
                if (
                    profile_harness in ("codex", "dsh", "muse", "antigravity")
                    and getattr(args, "unit", None)
                ):
                    sk_codex_profile.check_unit_role(args.run, args.unit, role)
                expected = sk_profiles.state_role_spec(state, role)
        except (KeyError, LookupError, OSError, ValueError) as exc:
            raise Usage(f"perfil do run ilegível: {exc}")
        if expected.get("runner") != "opencode":
            other = expected.get("runner")
            raise Usage(
                f"o perfil deste papel usa o runner {other}; use sk_{other}_runner.py"
                if other else "o perfil deste papel é nativo; use o subagente do harness"
            )
        model, variant = expected["model"], expected["effort"]
    else:
        model, variant = args.model, args.variant or ""
    check_model(model, variant)
    return model, variant


def model_arg(model, variant):
    return f"{model}#{variant}" if variant else model


def check_session(data, model, variant, worktree, agent=AGENT):
    info = data.get("info") or {}
    messages = [m for m in data.get("messages") or [] if m.get("type") == "assistant"]
    models = sorted(
        {
            f"{(m.get('model') or {}).get('providerID')}/{(m.get('model') or {}).get('id')}"
            for m in messages
        }
    )
    # Sem variante pedida, o OpenCode registra "default".
    variants = sorted(
        {str((m.get("model") or {}).get("variant") or "default") for m in messages}
    )
    agents = sorted({m.get("agent") or "" for m in messages})
    directory = (info.get("location") or {}).get("directory", "")
    reasons = []
    if not messages:
        reasons.append("sessão sem resposta do modelo")
    if messages and models != [model]:
        reasons.append(f"modelo observado {models}, esperado {model}")
    if messages and variants != [variant or "default"]:
        reasons.append(
            f"variante observada {variants}, esperada {variant or 'default'}"
        )
    if messages and (agent not in agents or set(agents) - {agent} - AUXILIARY_AGENTS):
        reasons.append(f"agentes observados {agents}, esperado {agent}")
    if nfc(os.path.realpath(directory)) != nfc(worktree):
        reasons.append(f"diretório da sessão {directory!r}, esperado a worktree")
    return {
        "match": not reasons,
        "reasons": reasons,
        "session": info.get("id"),
        "outcome": info.get("outcome"),
        "assistant_messages": len(messages),
        "observed": {
            "models": models,
            "variants": variants,
            "agents": agents,
            "directory": directory,
        },
        "expected": {
            "model": model,
            "variant": variant,
            "agent": agent,
            "directory": str(worktree),
        },
    }


def verify_session(ctx, session, model, variant):
    try:
        code, out, err = ctx.capture(["session", "export", session, "--standalone"])
        if code:
            raise Usage(f"session export saiu com {code}: {err.strip()[:200]}")
        return check_session(json.loads(out), model, variant, ctx.worktree, ctx.agent)
    except (Usage, ValueError) as exc:
        return {
            "match": False,
            "reasons": [f"exportação indisponível: {exc}"],
            "session": session,
        }


def resolved_rules(ctx):
    # `debug agents` fala com o serviço (seu próprio --help lista --standalone/--server): sem a flag,
    # a CLI autoiniciaria o serviço compartilhado confinado ao sandbox deste run.
    code, out, err = ctx.capture(["debug", "agents", "--standalone"])
    if code:
        raise Usage(f"debug agents saiu com {code}: {err.strip()[:200]}")
    for agent in json.loads(out):
        if agent.get("id") == ctx.agent:
            return agent["permissions"]
    raise Usage(f"agente {ctx.agent} não encontrado pelo OpenCode nesta worktree")


# ---------------------------------------------------------------- registro dos implementadores ativos


def record_path(run, unit, role="implementer", review_round=None, call=None):
    # Árbitro (runner Codex): um registro por chamada, identificada por um rótulo curto.
    suffix = (f"-{role}-final-{call}" if role in REVIEW_ROLES and call
              else f"-{role}-r{review_round}" if role in REVIEW_ROLES
              else f"-{role}-{call}" if role in ARBITER_ROLES and call else "")
    return Path(run) / "external-agents" / f"{unit}{suffix}.json"


def record_kind(name, unit, data=None):
    """Modo do agente: write|round|final|arbiter. Usa `role`/`call` do registro (`write_record`);
    o nome do arquivo só vale para registro sem `role` (rótulo de árbitro pode terminar em `-r1`)."""
    role = (data or {}).get("role")
    if role in ARBITER_ROLES:
        return "arbiter"
    if role in REVIEW_ROLES:
        return "final" if data.get("call") else "round"
    if role:
        return "write"
    rest = name[len(unit):-len(".json")]
    if not rest:
        return "write"
    if "-final-" in rest:
        return "final"
    if re.search(r"-r\d+$", rest):
        return "round"
    return "arbiter"


def active_conflict(run, unit, mode, alive_fn=None):
    """Registro vivo que impede lançar `mode` na unidade, ou None.

    Escrita (implementador/corretor) nunca coexiste com outro agente e o mesmo modo nunca roda duas
    vezes. Papéis somente leitura de modos diferentes coexistem: rodada de correção ‖ revisão final
    no mesmo SHA (runbook §4, bloco Android) e o árbitro enquanto um revisor ainda roda.
    """
    alive_fn = alive_fn or alive
    for path in sorted((Path(run) / "external-agents").glob(f"{unit}*.json")):
        previous = read_record(path)
        if not (previous and previous.get("unit") == unit and previous.get("status") == "running"
                and alive_fn(previous.get("pid", 0))):
            continue
        kind = record_kind(path.name, unit, previous)
        if "write" in (mode, kind) or kind == mode:
            return previous
    return None


def read_record(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_record(run, unit, role="implementer", review_round=None, call=None, **fields):
    path = record_path(run, unit, role, review_round, call)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {**(read_record(path) or {}), "unit": unit, "role": role, "review_round": review_round, **fields}
    if call:
        data["call"] = call
    fd, name = tempfile.mkstemp(prefix=".record-", dir=path.parent)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(name, path)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    command = subprocess.run(
        ["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True
    ).stdout
    # O registro em external-agents/ é compartilhado com os runners Codex e Claude.
    return any(name in command for name in
               ("sk_opencode_runner", "sk_codex_runner", "sk_claude_runner",
                "sk_muse_runner"))


# ---------------------------------------------------------------- execução


def read_stderr_tail(path, limit=200_000):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read(limit)
    except OSError:
        return ""


def limit_of_errors(errors, stderr_path, provider, extra_texts=()):
    """Classifica erros/eventos + stderr de um runner com o classificador comum (fail-safe)."""
    texts = [errors or []]
    for text in extra_texts or ():
        if isinstance(text, str) and text.strip():
            texts.append(text)
    stderr = read_stderr_tail(stderr_path)
    if stderr.strip():
        texts.append(stderr)
    try:
        import sk_quota

        return sk_quota.classify_limit(texts, provider=provider)
    except Exception:
        return None


def check_delivery(final_text, dirty):
    """O implementador só entregou se commitou tudo e abriu o relatório na primeira linha."""
    text = nfc(final_text or "").lstrip()
    first, _, rest = text.partition("\n")
    has_header = bool(REPORT_HEADING.fullmatch(first.strip()))
    body = rest.strip() if has_header else ""
    reasons = []
    if dirty:
        reasons.append(f"{len(dirty)} arquivo(s) não commitado(s) na worktree")
    if not has_header:
        reasons.append(
            "primeira linha não vazia sem o cabeçalho "
            f"'{sk_handoff.REPORT_HEADING}'"
        )
    elif not body:
        reasons.append(f"cabeçalho '{sk_handoff.REPORT_HEADING}' sem corpo")
    return {
        "checked": True,
        "report": has_header and bool(body),
        "report_body_chars": len(body),
        "dirty_files": len(dirty),
        "complete": not reasons,
        "reasons": reasons,
    }


def execute(
    ctx,
    model,
    variant,
    prompt,
    title,
    out_dir,
    label,
    session=None,
    run=None,
    unit=None,
    timeout_s=10800,
    idle_s=1800,
    review_round=None,
    author_approval=None,
    require_delivery=True,
    final_review=None,
    call=None,
):
    out_dir.mkdir(parents=True, exist_ok=True)
    label = f"{label}-final-{final_review['review_id']}" if final_review else label
    stem = f"{label}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    events_path, stderr_path = (
        out_dir / f"{stem}.events.jsonl",
        out_dir / f"{stem}.stderr.log",
    )
    result_path = out_dir / f"{stem}.result.json"
    (out_dir / f"{stem}.prompt.md").write_text(prompt, encoding="utf-8")
    args = [
        "run",
        "--standalone",
        "--agent",
        ctx.agent,
        "--model",
        model_arg(model, variant),
        "--format",
        "json",
        "--title",
        title,
    ]
    if session:
        args += ["--session", session]
    started = time.monotonic()
    result = {
        "schema": 1,
        "label": label,
        "unit": unit,
        "model": model,
        "variant": variant,
        "agent": ctx.agent,
        "role": ctx.role,
        "review_round": review_round,
        "worktree": str(ctx.worktree),
        "sandbox": ctx.sandbox,
        "started_at": now(),
        "events": str(events_path),
        "stderr": str(stderr_path),
        "session": session,
        "errors": [],
    }
    before = {"head": git(ctx.worktree, "rev-parse", "HEAD"),
              "branch": git(ctx.worktree, "branch", "--show-current"),
              "dirty_files": len(git(ctx.worktree, "status", "--porcelain").splitlines())}
    if final_review:
        result.update(delivery=final_review, git_before=before)
    if author_approval:
        result["author_approval"] = author_approval
    tracked = bool(run and unit)
    def record(**fields):
        if author_approval:
            fields["author_approval"] = author_approval
        write_record(run, unit, role=ctx.role, review_round=review_round,
                     call=final_review["review_id"] if final_review else call, **fields)

    if tracked:
        record(
            pid=os.getpid(),
            status="running",
            started_at=result["started_at"],
            worktree=str(ctx.worktree),
            model=model,
            variant=variant,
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
    parts, order, status, buffer = {}, [], "completed", b""
    with events_path.open("wb") as events, stderr_path.open("wb") as errors:
        try:
            proc = ctx.popen(args + [prompt], subprocess.PIPE, errors)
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
                    absorb(line, result, parts, order)
                if tracked and last_activity - last_record > 30:
                    last_record = last_activity
                    record(last_event_at=now(), session=result["session"])
            elif proc.poll() is not None:
                break
        if buffer.strip():
            absorb(buffer, result, parts, order)
    selector.close()
    proc.stdout.close()
    for sig, handler in previous.items():
        signal.signal(sig, handler)
    if status == "completed":
        try:
            proc.wait(60)  # EOF sem saída do processo: algo segurou o pipe aberto
        except subprocess.TimeoutExpired:
            terminate(proc)
            status = "stalled"
    code = proc.returncode
    if status == "completed" and (code != 0 or result["errors"]):
        status = "failed"
    last_message = order[-1][0] if order else None
    result["final_text"] = "\n".join(
        parts[key] for key in order if key[0] == last_message
    )[:FINAL_TEXT_LIMIT]
    head = git(ctx.worktree, "rev-parse", "HEAD")
    branch = git(ctx.worktree, "branch", "--show-current")
    dirty = [l for l in git(ctx.worktree, "status", "--porcelain").splitlines() if l]
    if final_review and before != {"head": head, "branch": branch, "dirty_files": len(dirty)}:
        status = "failed"
        result["errors"].append({"type": "worktree", "message": "worktree mudou durante a revisão final"})
    if status == "completed" and require_delivery:
        result["delivery"] = check_delivery(result["final_text"], dirty)
        if not result["delivery"]["complete"]:
            status = "incomplete"
    result.update(
        status=status,
        exit_code=code,
        ended_at=now(),
        duration_s=round(time.monotonic() - started),
    )
    result["limit"] = (
        limit_of_errors(
            [
                entry
                for entry in result["errors"]
                if isinstance(entry, dict) and entry.get("source") == "provider"
            ],
            stderr_path,
            "opencode",
        )
        if result["status"] != "completed"
        else None
    )
    result["verification"] = (
        verify_session(ctx, result["session"], model, variant)
        if result["session"]
        else {"match": False, "reasons": ["nenhum evento com sessão"]}
    )
    result["git"] = {
        "head": head,
        "branch": branch,
        "dirty_files": len(dirty),
        "dirty_paths": dirty[:50],
    }
    result["result_file"] = str(result_path)
    result_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    register_final_result(run, unit, final_review, result)
    if tracked:
        fields = {
            "status": result["status"],
            "ended_at": result["ended_at"],
            "session": result["session"],
            "verified": result["verification"].get("match"),
            "dirty_files": result["git"]["dirty_files"],
        }
        if result.get("delivery"):
            fields["delivery"] = result["delivery"]
        record(**fields)
    return result


def absorb(line, result, parts, order):
    try:
        event = json.loads(line)
    except ValueError:
        return
    if not isinstance(event, dict):
        return
    if event.get("sessionID") and not result["session"]:
        result["session"] = event["sessionID"]
    if event.get("type") == "error":
        error = event.get("error") or {}
        if not isinstance(error, dict):
            error = {"message": str(error)}
        entry = {
            "type": error.get("type"),
            "message": str(error.get("message"))[:500],
            "status": error.get("status"),
            "source": "provider",
        }
        for key in (
            "resets_at", "resetsAt", "reset_at", "resetAt", "retry_after", "retryAfter"
        ):
            if key in error:
                entry[key] = error[key]
        result["errors"].append(entry)
    if event.get("type") == "text":
        part = event.get("part") or {}
        key = (part.get("messageID"), part.get("id"))
        if key not in parts:
            order.append(key)
        parts[key] = part.get("text") or ""


# ---------------------------------------------------------------- comandos


def make_context(args):
    role = getattr(args, "role", "implementer")
    if role in READ_ONLY_ROLES and args.no_sandbox:
        raise Usage("revisor e árbitro externos exigem sandbox somente leitura; --no-sandbox não é permitido")
    state_root = (
        resolved_state_root(args.worktree, getattr(args, "run", None))
        if not args.no_sandbox
        else None
    )
    return Context(
        args.worktree, not args.no_sandbox, args.allow_rw, args.allow_ro, args.env, role=role,
        state_root=state_root,
    )


def out_dir_for(args):
    if args.run:
        return Path(args.run) / "evidence"
    return (
        Path(args.out_dir)
        if args.out_dir
        else Path(tempfile.mkdtemp(prefix="skipper-opencode-out-"))
    )


def final_review_ticket(args):
    if not args.final_review or args.dry_run:
        return None
    import sk_unit
    import sk_delivery
    try:
        return sk_unit.final_review_start(args.run, args.unit, args.worktree,
                                         args.correction_round, args.author_approved)
    except (sk_unit.Fail, sk_unit.Usage, sk_delivery.DeliveryError) as exc:
        raise Usage(str(exc)) from exc


def final_prompt(ticket, prompt):
    if not ticket:
        return prompt
    integration = (ticket.get("candidate") or {}).get("identity", {}).get("kind") == "integration"
    context = ("Validação posterior ao merge: o PR já está MERGED. pr_head_sha/pr_head_branch identificam "
               "a origem; head_sha é o commit efetivamente integrado, na branch local de validação. "
               "Não exija PR aberto nem publicação dessa branch local.\n") if integration else ""
    return (context + "Revisão final somente leitura do candidato abaixo. Audite exatamente este PR/head/base; "
            "se as instruções antigas divergirem desta identidade, reporte a divergência.\n"
            + json.dumps(ticket, ensure_ascii=False, sort_keys=True) + "\n\n" + prompt)


def register_final_result(run, unit, ticket, result):
    if not ticket:
        return
    import sk_unit
    import sk_delivery
    try:
        proof = sk_unit.final_review_finish(run, unit, ticket, result["result_file"])
        if proof["status"] != "completed":
            raise Usage("resultado não concluiu/verificou a revisão final do candidato")
    except (sk_unit.Fail, sk_unit.Usage, sk_delivery.DeliveryError, Usage) as exc:
        result["status"] = "failed"
        result["errors"].append({"type": "delivery", "message": str(exc)})
        # Não reescreva a prova imutável já importada; o retorno/registro do runner informa a falha.


def validate_final_mode(args, review):
    if args.final_review:
        if not review or not args.run or args.review_round is not None or getattr(args, "session", None):
            raise Usage("--final-review exige revisor Android, --run, sessão nova e dispensa --review-round")
    elif args.correction_round is not None:
        raise Usage("--correction-round só existe em --final-review após achados que pedem correção")


def cmd_run(args):
    if not UNIT_ID.fullmatch(args.unit):
        raise Usage("unidade inválida")
    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    if not prompt.strip() or prompt.lstrip().startswith("-"):
        raise Usage("prompt vazio ou iniciado por '-' (seria lido como opção)")
    if not (args.run or args.out_dir or args.dry_run):
        raise Usage("informe --run ou --out-dir para guardar a evidência")
    review = args.role in REVIEW_ROLES
    arbiter = args.role in ARBITER_ROLES
    if arbiter:
        if not args.call or not CALL_LABEL.fullmatch(args.call):
            raise Usage("árbitro exige --call <rótulo curto> (minúsculas, dígitos e hífen)")
        if args.session or args.review_round is not None or args.final_review or args.author_approved:
            raise Usage("árbitro é sessão nova por chamada: sem --session, --review-round, "
                        "--final-review ou --author-approved")
    elif args.call:
        raise Usage("--call só é usado pelo árbitro")
    validate_final_mode(args, review)
    if review and not args.final_review and (args.session or not args.review_round):
        raise Usage("revisão exige --review-round e sessão nova; não use --session")
    if not review and args.review_round is not None:
        raise Usage("--review-round só é usado pelo revisor")
    config = adapter_config(args.worktree)
    if args.final_review:
        approval = check_delivery_approval(args.correction_round, args.author_approved, config)
    else:
        approval = check_author_approval(
            args.review_round, args.author_approved, config,
            run=args.run, unit=args.unit,
        )
    model, variant = resolve_profile(args)
    agent = agent_for(args.role, config)
    failures = agent_file_check(args.worktree, agent, config=config)
    if failures:
        raise Usage("política do agente fora do esperado: " + "; ".join(failures))
    branch = git(args.worktree, "branch", "--show-current")
    if not branch or sk_config.is_main_branch(branch, config):
        raise Usage(
            f"worktree em {branch or 'HEAD destacado'}: o implementador só trabalha em branch de escopo"
        )
    if args.run:
        mode = ("arbiter" if arbiter else "final" if args.final_review else "round" if review else "write")
        previous = active_conflict(args.run, args.unit, mode)
        if previous:
            raise Usage(f"agente de {args.unit} já está ativo (pid {previous['pid']}); aguarde ou use status")
        previous = read_record(record_path(args.run, args.unit, args.role, args.review_round, args.call))
        if review and not args.final_review and previous and previous.get("status") == "completed":
            raise Usage("esta rodada já tem resultado; reconcilie-o antes de criar outra revisão")
        if arbiter and previous and previous.get("status") == "completed":
            raise Usage("esta chamada do árbitro já tem resultado; use outro --call")
    quota = None
    if args.run and not args.dry_run:
        import sk_quota

        quota = sk_quota.check(args.run)
        if quota["action"] != "continue":
            return {
                "status": "quota_paused"
                if quota["action"] == "wait"
                else "run_stopped",
                "quota": quota,
            }
    title = session_title(config, args.role, args.unit)
    ctx = make_context(args)
    try:
        if review and not args.final_review and args.run:
            require_review_reservation(
                args.run,
                args.unit,
                args.review_round,
                runner="opencode",
                mark=not args.dry_run,
            )
        if args.dry_run:
            return {
                "dry_run": True,
                "argv": ctx.argv(
                    "run",
                    "--standalone",
                    "--agent",
                    agent,
                    "--model",
                    model_arg(model, variant),
                    "--format",
                    "json",
                    "--title",
                    title,
                    *(["--session", args.session] if args.session else []),
                    f"<prompt de {len(prompt)} caracteres>",
                ),
                "cwd": str(ctx.worktree),
                "env": sorted(ctx.env),
                "sandbox_profile": ctx.profile.read_text() if ctx.profile else None,
            }
        ticket = final_review_ticket(args)
        prompt = final_prompt(ticket, prompt)
        result = execute(
            ctx,
            model,
            variant,
            prompt,
            title,
            out_dir_for(args),
            f"{args.role}-{args.unit}" + (f"-r{args.review_round}" if review
                                           else f"-{args.call}" if arbiter else ""),
            args.session,
            args.run,
            args.unit,
            int(args.timeout_minutes * 60),
            int(args.idle_minutes * 60),
            review_round=args.review_round,
            author_approval=approval,
            require_delivery=not (review or arbiter),
            final_review=ticket,
            call=args.call if arbiter else None,
        )
        if quota is not None:
            result["quota"] = quota
        return result
    finally:
        ctx.close()


def cmd_verify(args):
    model, variant = resolve_profile(args)
    ctx = make_context(args)
    try:
        return verify_session(ctx, args.session, model, variant)
    finally:
        ctx.close()


def cmd_probe(args):
    model, variant = resolve_profile(args)
    import sk_quota

    rows, warnings = sk_quota.collect(
        args.out_dir or args.worktree,
        "opencode",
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

    ctx = make_context(args)
    try:
        code, out, _ = ctx.capture(["--version"], 60)
        check("opencode", code == 0, out.strip())
        # Sem sandbox só chega aqui por --no-sandbox explícito; o contexto já falhou se faltasse o sandbox-exec.
        check(
            "sandbox",
            True,
            "sandbox-exec ativo"
            if ctx.sandbox
            else "DESLIGADO por --no-sandbox (sem confinamento)",
        )
        failures = agent_file_check(args.worktree, ctx.agent, config=ctx.config)
        check("agente (arquivo)", not failures, "; ".join(failures) or ctx.agent)
        failures = policy_failures(resolved_rules(ctx), ctx.agent, config=ctx.config)
        check(
            "agente (permissões resolvidas)",
            not failures,
            "; ".join(failures) or "config global incluída",
        )
        out_dir = out_dir_for(args)
        limit = None
        if all(item["ok"] for item in checks):
            result = execute(
                ctx,
                model,
                variant,
                PROBE_PROMPT,
                session_title(ctx.config, "probe"),
                out_dir,
                "probe",
                require_delivery=False,
            )
            limit = result.get("limit")
            failed = result["errors"][0] if result["errors"] else None
            check(
                "modelo responde",
                result["status"] == "completed" and bool(result["final_text"].strip()),
                f"{failed['type']}: {failed['message']}"
                if failed
                else result["final_text"][:40],
            )
            check(
                "sessão confere",
                result["verification"]["match"],
                "; ".join(result["verification"]["reasons"]),
            )
            if result["session"]:
                ctx.capture(
                    ["session", "delete", result["session"], "--standalone"], 60
                )
    finally:
        ctx.close()
    return {
        "ok": all(item["ok"] for item in checks),
        "quota": quota,
        "limit": limit,
        "model": model_arg(model, variant),
        "out_dir": str(out_dir),
        "checks": checks,
    }


def cmd_status(args):
    groups = {"active": [], "finished": [], "lost": []}
    directory = Path(args.run) / "external-agents"
    for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        record = read_record(path)
        if record is None:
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
        p.add_argument("--model", help="provider/model explícito (sem --run)")
        p.add_argument("--variant", help="Variante do modelo explícito")
        p.add_argument("--worktree", required=True)
        p.add_argument("--no-sandbox", action="store_true")
        p.add_argument(
            "--allow-rw",
            action="append",
            default=[],
            help="Caminho extra de leitura e escrita no sandbox",
        )
        p.add_argument(
            "--allow-ro",
            action="append",
            default=[],
            help="Caminho extra só de leitura no sandbox",
        )
        p.add_argument(
            "--env",
            action="append",
            default=[],
            help="Variável de ambiente extra a repassar",
        )
        if name == "verify":
            p.add_argument("--session", required=True)
        if name == "probe":
            p.add_argument("--out-dir")
        if name == "run":
            p.add_argument("--review-round", type=int)
            p.add_argument("--final-review", action="store_true")
            p.add_argument("--correction-round", type=int, choices=range(2, 10), metavar="{2..9}")
            p.add_argument(
                "--author-approved",
                help="Texto literal da aprovação do autor; vale só para a rodada extra (ou rodada 3 do final-review Android)",
            )
            p.add_argument("--unit", required=True)
            p.add_argument("--call", help="Rótulo da chamada do árbitro (só --role arbiter/arbiter_risk)")
            p.add_argument("--prompt-file", required=True)
            p.add_argument(
                "--session",
                help="Continua esta sessão (rodada de correção ou retomada)",
            )
            p.add_argument("--out-dir")
            p.add_argument("--timeout-minutes", type=float, default=180)
            p.add_argument("--idle-minutes", type=float, default=30)
            p.add_argument("--dry-run", action="store_true")
    return top


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = args.handler(args)
    except (Usage, OSError, sk_config.ConfigError) as exc:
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
        else (
            result.get("match")
            if args.command == "verify"
            else result["status"] == "completed" and result["verification"]["match"]
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
