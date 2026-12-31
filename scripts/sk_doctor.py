#!/usr/bin/env python3
"""Doctor do Skipper: scaffold do adaptador, validação, ambiente e setup interativo.

Uso:
  sk_doctor.py init  --repo <abs> [--write] [--json]
  sk_doctor.py check --repo <abs> [--json]
  sk_doctor.py env   [--repo <abs>] [--probe] [--json]
  sk_doctor.py plan  --repo <abs> [--json]
  sk_doctor.py apply --repo <abs> --answers <json> [--write] [--replace] [--json]
  sk_doctor.py self-check [--repo <abs>] [--json]

`init` detecta stack, fila, docs, CI e branch principal e imprime um `.skipper.toml`
proposto com `# CONFIRMAR` onde não houve certeza; com `--write`, grava o arquivo e
recusa sobrescrever um adaptador existente.

`check` valida o adaptador (schema do `sk_config`, caminhos de docs, resolução da fila
em `queue.ref`, comandos de build/teste, guardrails, cobertura de `verify.map` e golden
do handoff).

`env` confere symlinks da skill por harness, agentes globais (hash contra o repo),
definições locais divergentes, CLIs de runner (`git`, `gh`, `opencode`, `codex`, `dsh`,
`agy`, `muse`, `claude`, `paseo`), hook Stop do Codex, retomada/helpers, Telegram
(`notify.sh --dry-run`), disco, `origin/HEAD`/branch principal, presença/versão dos
leitores de cota e os probes do Muse (que só são executados com `--probe`, assim como os
probes caros dos runners instalados).

`plan` não altera nada: detecta stack/plataformas, fila/parser, comandos de verificação,
docs canônicos e regra de divergência, CI e fluxo de git, valida o adaptador existente
e devolve a lista de perguntas que faltam (só o não dedutível; num repo já configurado
só o inválido/mudado). A tabela de agentes (`agents`; `--harness` limita ao da sessão) e o
tipo de code review com as opções (`review_mode`) são informativos e nunca viram pergunta.
Trailer fixo de harness em repo configurado também não vira pergunta: sai em `auto_fixes` e o
`apply` migra para `{model} <{email}>` sem resposta do autor. Cada pergunta traz `id`, `text`,
`options`, `recommendation`, `field`, `fields` e `reason`. O agente faz as perguntas na conversa,
uma por vez.

`apply` aplica um JSON de respostas sobre a proposta do `init` (ou sobre o adaptador
existente), mostra o TOML final e o diff contra o existente, valida com `sk_config`,
resolve a fila, faz o pré-voo em seco (sem criar run) e só grava com `--write`:
adaptador novo usa `O_CREAT|O_EXCL|O_NOFOLLOW`; existente exige `--replace` e grava por
arquivo temporário + rename atômico.

`self-check` faz `git fetch` no clone do Skipper (padrão: o checkout que contém este
script) e compara `HEAD` com `origin/main`. Se estiver atrás, mostra "Skipper N commits
atrás" com o comando de `pull` de caminho absoluto; sem rede (ou sem `origin/main`), avisa
"não verificado". É só aviso: nunca bloqueia, nunca faz `pull` automático e sai `0`.

Saída humana: checklist com `✓`/`⚠`/`✗`; todo comando de correção usa caminho absoluto.
Saída `--json`: envelopes estáveis `{"command", "repo", "ok", "exit_code", ...}`.
Exit: 0 sem falha (avisos e perguntas não falham), 1 com falha de diagnóstico/validação
ou escrita recusada, 2 em erro de uso/entrada (argumentos ou JSON de respostas inválido).
"""

from __future__ import annotations

import argparse
import difflib
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import sk_config
import sk_models
import sk_selfcheck

SCRIPTS_DIR = Path(__file__).resolve().parent
SKIPPER_ROOT = SCRIPTS_DIR.parent
INSTALL_SH = SKIPPER_ROOT / "install.sh"
SKILL_SRC = SKIPPER_ROOT / "skill"
DOCTOR_SCRIPT = Path(__file__).resolve()

STATUS_SYMBOL = {"ok": "✓", "warn": "⚠", "fail": "✗"}
STACK_NAMES = ("makefile", "package.json", "pyproject", "xcodegen", "gradle", "maven")
SKIP_WALK_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "vendor", "build", "dist", "target",
    "out", "__pycache__", ".venv", "venv", ".tox", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".cache", ".idea", ".vscode",
}
SHELL_BUILTINS = {
    "cd", "echo", "printf", "export", "set", "unset", "test", "[", "true", "false",
    "if", "then", "else", "elif", "fi", "for", "while", "do", "done", "case", "esac",
    "exit", "source", ".", "pwd", "read", "shift", "trap", "wait", "exec", "eval",
}
ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
PLACEHOLDER_TOKEN = re.compile(r"\{[A-Za-z0-9_.-]+\}")

DOCTOR_SCHEMA = 1
PARSERS = ("stories_md", "backlog_dir", "cc_plan", "plan_table")
ON_DONE_BY_PARSER = {
    "stories_md": "markdown_before_pr",
    "backlog_dir": "frontmatter_before_pr",
    "cc_plan": "post_merge_docs_branch",
    "plan_table": "markdown_before_pr",
}
ON_DONE_STRATEGIES = tuple(ON_DONE_BY_PARSER.values())
DELIVERY_PROFILES = ("standard", "android_candidate")
NOTIFY_EVENTS = (
    "needs_user", "error", "unit_done", "user_story_done", "run_done",
)
HARNESSES = ("claude", "codex", "opencode", "dsh", "muse", "antigravity")
RUNNER_CLIS = (
    ("opencode", "opencode", "sk_opencode_runner.py"),
    ("codex", "codex", "sk_codex_runner.py"),
    ("dsh", "dsh", "sk_dsh_runner.py"),
    ("antigravity", "agy", "sk_antigravity_runner.py"),
    ("muse", "muse", "sk_muse_runner.py"),
    ("claude", "claude", "sk_claude_runner.py"),
)
DISK_WARN_BYTES = 512 * 1024 * 1024
DISK_FAIL_BYTES = 128 * 1024 * 1024
PROBE_TIMEOUT_S = 600
DEFAULT_DIVERGENCE_RULE = (
    "em divergência entre a unidade e a especificação, a especificação vence"
)
DEFAULT_TRAILER = "Co-Authored-By: {model} <{email}>"
QUESTION_ORDER = (
    "project",
    "git_flow",
    "queue",
    "platforms",
    "verify",
    "docs",
    "delivery",
    "review_mode",
    "profile",
    "risk",
    "commit_trailer",
    "notifications",
    "paths",
)
QUESTION_IDS = frozenset(QUESTION_ORDER)
REVIEW_MODE_OPTIONS = (
    (
        "convergence",
        "review inteligente",
        "Review inteligente (padrão): libera rodadas extras automaticamente quando o ciclo "
        "converge (até review_hard_cap=5 / review_total_cap=8), com achados estruturados, "
        "triagem protegida, rodada ≥3 completa e disjuntor estrutural com árbitro em "
        "contexto frio (só LOCAL segue sozinho; ESTRUTURAL vai para você)",
    ),
    (
        "budget",
        "review fixo",
        "Review fixo (anterior): review_budget (padrão 2) rodadas livres, rodada 2 estreita "
        "e cada rodada adicional exige sua aprovação explícita (D7)",
    ),
    (
        "shadow",
        "observação",
        "Observação (opcional): segue as regras do review fixo e só registra o que o review "
        "inteligente teria feito, sem bloquear",
    ),
)
REVIEW_MODES = tuple(value for value, _name, _label in REVIEW_MODE_OPTIONS)
HEX64 = re.compile(r"^[0-9a-f]{64}$")


# ---------------------------------------------------------------- utilidades


def _item(ident, status, message, fix=None):
    if status not in STATUS_SYMBOL:
        raise ValueError(f"status inválido: {status}")
    return {"id": ident, "status": status, "message": message, "fix": fix}


def _ok(ident, message, fix=None):
    return _item(ident, "ok", message, fix)


def _warn(ident, message, fix=None):
    return _item(ident, "warn", message, fix)


def _fail(ident, message, fix=None):
    return _item(ident, "fail", message, fix)


def _counts(items):
    counts = {"ok": 0, "warn": 0, "fail": 0}
    for item in items:
        counts[item["status"]] += 1
    return counts


def _exit_code(items):
    return 1 if any(item["status"] == "fail" for item in items) else 0


def _print_checklist(items, stream=None):
    stream = stream or sys.stdout
    for item in items:
        print(f"{STATUS_SYMBOL[item['status']]} {item['id']}: {item['message']}", file=stream)
        if item.get("fix"):
            print(f"  corrigir: {item['fix']}", file=stream)


def _home_dir():
    raw = os.environ.get("HOME", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home()


def _xdg_config_home():
    raw = os.environ.get("XDG_CONFIG_HOME", "").strip()
    # XDG_CONFIG_HOME relativo não é válido pela especificação XDG: cai para ~/.config.
    if raw and raw.startswith("/"):
        return Path(raw)
    return _home_dir() / ".config"


def _expand_user_path(raw):
    text = str(raw or "").strip()
    if text == "~":
        return _home_dir()
    if text.startswith("~/"):
        return _home_dir() / text[2:]
    return Path(text)


def _resolve_repo(raw):
    if raw is None:
        return None
    return Path(raw).expanduser().resolve()


def _run(argv, *, timeout=10, env=None, cwd=None, input_text=None):
    kwargs = {
        "capture_output": True,
        "text": True,
        "timeout": timeout,
        "env": env,
        "cwd": str(cwd) if cwd is not None else None,
    }
    if input_text is None:
        kwargs["stdin"] = subprocess.DEVNULL
    else:
        kwargs["input"] = input_text
    try:
        return subprocess.run([str(part) for part in argv], **kwargs)
    except (OSError, subprocess.SubprocessError):
        return None


def _git(repo, *args, timeout=5):
    return _run(["git", "-C", str(repo), *args], timeout=timeout)


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _toml_string(value):
    text = str(value)
    if "'" not in text and ('"' in text or "\\" in text):
        return f"'{text}'"
    return json.dumps(text, ensure_ascii=False)


def _toml_array(values):
    return "[" + ", ".join(_toml_string(value) for value in values) + "]"


def _confirm_suffix(flag, note=None):
    if not flag:
        return ""
    return "  # CONFIRMAR" + (f": {note}" if note else "")


def _line(key, value, *, confirm=False, note=None, literal=False):
    rendered = _toml_string(value) if not literal else str(value)
    return f"{key} = {rendered}{_confirm_suffix(confirm, note)}"


def _line_array(key, values, *, confirm=False, note=None):
    return f"{key} = {_toml_array(values)}{_confirm_suffix(confirm, note)}"


def _slugify(value):
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value).strip())
    slug = re.sub(r"-{2,}", "-", slug).strip(".-_")
    if not slug or not re.match(r"[A-Za-z0-9]", slug):
        slug = "projeto"
    return slug


def _title_from_slug(slug):
    parts = re.split(r"[-_.]+", slug)
    return " ".join(part[:1].upper() + part[1:] for part in parts if part) or slug


# ---------------------------------------------------------------- detecção


def _makefile_path(repo):
    for name in ("GNUmakefile", "Makefile", "makefile"):
        path = repo / name
        if path.is_file():
            return path
    return None


def _makefile_targets(text):
    targets = set()
    for raw in text.splitlines():
        if not raw or raw.startswith("\t") or raw.lstrip().startswith("#"):
            continue
        line = raw.split("#", 1)[0]
        if ":" not in line:
            continue
        left, _, rest = line.partition(":")
        if rest.startswith("="):
            continue
        if left.strip() == ".PHONY":
            for token in rest.split():
                token = token.strip()
                if token and not token.startswith("$"):
                    targets.add(token)
            continue
        for token in left.split():
            token = token.strip()
            if (
                not token
                or token.startswith(".")
                or "%" in token
                or "$" in token
                or token in {
                    "export", "include", "sinclude", "-include", "override",
                    "define", "endef", "ifeq", "ifneq", "ifdef", "ifndef",
                    "else", "endif", "vpath",
                }
            ):
                continue
            targets.add(token)
    return targets


def _detect_main_branch(repo):
    proc = _git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if proc is not None and proc.returncode == 0:
        out = (proc.stdout or "").strip()
        if out:
            branch = out[len("origin/"):] if out.startswith("origin/") else out
            if branch.strip():
                return branch.strip(), True, "origin/HEAD"
    return "main", False, "origin/HEAD ausente"


def _detect_stack(repo):
    stacks = []
    if _makefile_path(repo):
        stacks.append("makefile")
    if (repo / "package.json").is_file():
        stacks.append("package.json")
    if (repo / "pyproject.toml").is_file():
        stacks.append("pyproject")
    if any((repo / name).is_file() for name in ("project.yml", "project.yaml")):
        stacks.append("xcodegen")
    if any(
        (repo / name).exists()
        for name in (
            "build.gradle", "build.gradle.kts", "settings.gradle",
            "settings.gradle.kts", "gradlew",
        )
    ):
        stacks.append("gradle")
    if (repo / "pom.xml").is_file():
        stacks.append("maven")
    return stacks


def _detect_plan_tables(repo):
    """`{arquivo: sugestão}` dos `*plan*.md` versionados com uma tabela de unidades."""
    from queue_parsers import plan_table_mapping

    proc = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z", "--", ":(icase)*plan*.md"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return {}
    found = {}
    for name in sorted(item for item in proc.stdout.split("\0") if item):
        try:
            suggestion = plan_table_mapping.suggest((repo / name).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if suggestion:
            found[name] = suggestion
    # Plano com as colunas padrão não disputa com tabela apenas parecida (testes, riscos).
    canonical = {name: item for name, item in found.items() if item["canonical"]}
    return canonical or found


def _plan_table_mapping(repo, plan, existing, plans, overrides=None):
    """`(options, descrição)` de um plano.

    O mapeamento do adaptador fica enquanto as colunas dele existirem no plano: linha ou estado que
    o parser recusa se corrige no plano ou nas listas, não trocando o mapeamento do autor.
    """
    from queue_parsers import plan_table, plan_table_mapping

    suggestion, text = plans.get(plan), ""
    try:
        text = (repo / plan).read_text(encoding="utf-8")
        suggestion = suggestion or plan_table_mapping.suggest(text)
    except (OSError, UnicodeDecodeError, ValueError):
        pass
    if existing is not None:
        kept = {**existing, "plan_file": plan}
        try:
            opts = plan_table.parser_options({**kept, **(overrides or {})})
        except ValueError:
            opts = None
        problem = ""
        try:
            if opts:
                plan_table.parse_units(text, opts)
        except ValueError as exc:
            problem = f"; o parser recusa o plano: {exc}"
        try:
            fits = bool(opts) and (not problem or plan_table_mapping.has_columns(text, opts))
        except ValueError:
            fits = True  # Markdown ilegível: o problema é do plano.
        if fits or suggestion is None:
            return kept, f"mantém o mapeamento atual do adaptador{problem}"
        states = plan_table_mapping.merge_states(existing, suggestion["options"]) if opts else {}
    else:
        states = {}
    if suggestion is None:
        return {"plan_file": plan}, "colunas padrão"
    detail = "; ".join([suggestion["summary"], *suggestion["notes"]])
    return {"plan_file": plan, **suggestion["options"], **states}, detail


def _configured_plan(repo, options):
    """`plan_file` do adaptador, se o arquivo existe no checkout."""
    plan = options.get("plan_file") if isinstance(options, dict) else None
    return plan if isinstance(plan, str) and plan and (repo / plan).is_file() else ""


def _plan_file_line(key, plans):
    names = list(plans)
    note = "mais de um plano com tabela de unidades: " + ", ".join(names) if len(names) > 1 else None
    return _line(key, names[0] if names else "", confirm=len(names) != 1, note=note)


def _plan_table_option_lines(plans):
    """`[queue.options]` do primeiro plano, com o mapeamento sugerido marcado para confirmar."""
    lines = [_plan_file_line("plan_file", plans)]
    if not plans:
        return lines
    suggestion = next(iter(plans.values()))
    for key, value in suggestion["options"].items():
        if isinstance(value, list):
            lines.append(_line_array(key, value, confirm=True, note="estados sugeridos"))
        else:
            note = "coluna ausente na tabela" if value == "" else "mapeamento sugerido"
            lines.append(_line(key, value, confirm=True, note=note))
    lines.extend(f"# CONFIRMAR: {note}" for note in suggestion["notes"])
    return lines


def _detect_queue(repo):
    found = []
    if (repo / "STORIES.md").is_file():
        found.append("stories_md")
    if (repo / "docs" / "product" / "backlog").is_dir():
        found.append("backlog_dir")
    if (repo / "docs" / "execution").is_dir():
        found.append("cc_plan")
    # Mapeamento por semelhança só vale sem formato dedicado: evita ruído em quem já tem fila.
    if any(item["canonical"] or not found for item in _detect_plan_tables(repo).values()):
        found.append("plan_table")
    return (found[0] if found else ""), found


def _detect_docs(repo):
    root_md = []
    docs_md = []
    try:
        for path in sorted(repo.iterdir(), key=lambda item: item.name):
            if path.is_file() and path.suffix.lower() == ".md":
                root_md.append(path.name)
    except OSError:
        pass
    docs_dir = repo / "docs"
    if docs_dir.is_dir():
        try:
            for path in sorted(docs_dir.iterdir(), key=lambda item: item.name):
                if path.is_file() and path.suffix.lower() == ".md":
                    docs_md.append(f"docs/{path.name}")
        except OSError:
            pass
    all_md = root_md + docs_md

    def exact(candidates):
        for candidate in candidates:
            if candidate in root_md:
                return candidate
        for candidate in candidates:
            for item in docs_md:
                if item.rsplit("/", 1)[-1] == candidate:
                    return item
        return ""

    def prefix(stems, prefixes):
        for item in all_md:
            stem = item.rsplit("/", 1)[-1].lower()
            if stem in stems:
                continue
            if stem.startswith(tuple(prefixes)):
                return item
        return ""

    reasons = {}
    agent_rules = exact(("AGENTS.md", "CLAUDE.md"))
    if not agent_rules:
        fallback = ""
        for item in all_md:
            stem = item.rsplit("/", 1)[-1].lower()
            if stem == "readme.md" or stem.startswith("readme"):
                fallback = item
                break
        if fallback:
            agent_rules = fallback
            reasons["agent_rules"] = "fallback README.md (confirme se é o doc de regras)"

    spec = exact(("SPEC.md",))
    if not spec:
        spec = prefix(("spec.md",), ("spec",))
        if spec:
            reasons["spec"] = "prefixo spec* (nome não canônico)"

    architecture = exact(("ARCHITECTURE.md", "ARQUITETURA.md"))
    if not architecture:
        architecture = prefix(("architecture.md", "arquitetura.md"), ("arch", "arq"))
        if architecture:
            reasons["architecture"] = "prefixo arch*/arq* (nome não canônico)"

    development = exact(("DEVELOPMENT.md", "DESENVOLVIMENTO.md"))
    if not development:
        development = prefix(("development.md", "desenvolvimento.md"), ("dev", "desenvolv"))
        if development:
            reasons["development"] = "prefixo dev* (nome não canônico)"

    quality = exact(("QUALITY.md", "QUALIDADE.md"))
    if not quality:
        quality = prefix(("quality.md", "qualidade.md"), ("qual",))
        if quality:
            reasons["quality"] = "prefixo qual* (nome não canônico)"

    canonical = []
    for item in (agent_rules, spec, architecture, development, quality):
        if item and item not in canonical:
            canonical.append(item)
    for item in root_md:
        if item in ("AGENTS.md", "CLAUDE.md", "README.md") and item not in canonical:
            canonical.append(item)
    return {
        "root_md": root_md,
        "docs_md": docs_md,
        "agent_rules": agent_rules,
        "spec": spec,
        "architecture": architecture,
        "development": development,
        "quality": quality,
        "canonical": canonical,
        "reasons": reasons,
    }


def _detect_ci(repo):
    workflows = repo / ".github" / "workflows"
    if not workflows.is_dir():
        return []
    try:
        return sorted(
            path.name for path in workflows.iterdir()
            if path.is_file() and path.suffix.lower() in (".yml", ".yaml")
        )
    except OSError:
        return []


def _is_code_file(path, extensions, basenames):
    return path.name in basenames or path.suffix.lower() in extensions


def _code_dirs(repo, config=None):
    verify = (config or {}).get("verify") or {}
    extensions = {
        str(ext).lower()
        for ext in (verify.get("code_extensions") or sk_config.DEFAULT_VERIFY_CODE_EXTENSIONS)
    }
    basenames = set(
        verify.get("code_basenames") or sk_config.DEFAULT_VERIFY_CODE_BASENAMES
    )
    result = {}
    try:
        top_entries = sorted(repo.iterdir(), key=lambda item: item.name)
    except OSError:
        return result
    for top in top_entries:
        if (
            not top.is_dir()
            or top.name.startswith(".")
            or top.name in SKIP_WALK_DIRS
            or top.name == "docs"
        ):
            continue
        files = []
        for dirpath, dirnames, filenames in os.walk(top):
            dirnames[:] = [
                name for name in dirnames
                if not name.startswith(".") and name not in SKIP_WALK_DIRS
            ]
            for filename in filenames:
                candidate = Path(dirpath) / filename
                if _is_code_file(candidate, extensions, basenames):
                    files.append(candidate.relative_to(repo).as_posix())
                    if len(files) >= 2000:
                        break
            if len(files) >= 2000:
                break
        if files:
            result[top.name] = sorted(files)
    return result


# ---------------------------------------------------------------- init


def _parse_package_manager(repo):
    if (repo / "pnpm-lock.yaml").is_file():
        return "pnpm"
    if (repo / "yarn.lock").is_file():
        return "yarn"
    if (repo / "bun.lockb").is_file() or (repo / "bun.lock").is_file():
        return "bun"
    return "npm"


def _propose_verify(repo, stacks):
    multiple = len(stacks) > 1
    bootstrap = None
    build = None
    focused = None
    full = None
    notes = []
    makefile = _makefile_path(repo)
    if makefile is not None:
        text = makefile.read_text(encoding="utf-8", errors="replace")
        targets = _makefile_targets(text)
        for candidate in ("gen", "generate", "setup", "bootstrap"):
            if candidate in targets:
                bootstrap = ([f"make {candidate}"], multiple)
                break
        for candidate in ("build", "compile"):
            if candidate in targets:
                build = (f"make {candidate}", multiple)
                break
        for candidate in ("test-shards", "test-all", "check-all", "test", "check"):
            if candidate in targets:
                full = (f"make {candidate}", multiple)
                break
        if "test" in targets:
            has_selector = "TEST_ONLY" in text or "TESTS" in text
            focused = ('make test TEST_ONLY="{tests}"', multiple or not has_selector)
        elif "check" in targets:
            has_selector = "TEST_ONLY" in text or "TESTS" in text
            focused = ('make check TESTS="{tests}"', multiple or not has_selector)
    package = repo / "package.json"
    if package.is_file():
        try:
            data = json.loads(package.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        scripts = data.get("scripts") if isinstance(data, dict) else None
        if isinstance(scripts, dict):
            manager = _parse_package_manager(repo)
            if "build" in scripts and build is None:
                build = (
                    f"{manager} run build" if manager != "npm" else "npm run build",
                    multiple,
                )
            if "test" in scripts and full is None:
                full = ("npm test" if manager == "npm" else f"{manager} test", multiple)
            if "test" in scripts and focused is None:
                focused = (
                    "npm test -- {tests}" if manager == "npm" else f"{manager} test {{tests}}",
                    True,
                )
    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        try:
            text = pyproject.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if "pytest" in text and full is None:
            full = ("pytest", True)
        if "pytest" in text and focused is None:
            focused = ("pytest {tests}", True)
    if "xcodegen" in stacks:
        if bootstrap is None:
            bootstrap = (["xcodegen generate"], True)
    if "gradle" in stacks:
        gradlew = (repo / "gradlew").is_file()
        prefix = "./gradlew" if gradlew else "gradle"
        if build is None:
            build = (f"{prefix} build", True)
        if full is None:
            full = (f"{prefix} test", True)
        if focused is None:
            focused = (f"{prefix} test --tests {{tests}}", True)
    if "maven" in stacks:
        if build is None:
            build = ("mvn package", True)
        if full is None:
            full = ("mvn test", True)
    if not bootstrap:
        bootstrap = ([], False)
    if build is None:
        build = ("", True)
    if focused is None:
        focused = ("", True)
    if full is None:
        full = ("", True)
    if multiple:
        notes.append("múltiplas stacks detectadas: confirme os comandos")
    return {
        "bootstrap": bootstrap,
        "build": build,
        "focused": focused,
        "full": full,
        "notes": notes,
    }


def _propose_queue(repo, parser, parser_found, docs, main_branch, main_certain):
    uncertain_parser = len(parser_found) > 1 or not parser
    lines = []
    lines.append("[queue]")
    if parser:
        note = None
        if len(parser_found) > 1:
            note = "mais de um formato detectado: " + ", ".join(parser_found)
        lines.append(_line("parser", parser, confirm=uncertain_parser, note=note))
    else:
        lines.append(_line("parser", "", confirm=True, note="nenhum formato reconhecido"))
    ref = f"origin/{main_branch}"
    lines.append(_line("ref", ref, confirm=not main_certain))
    on_done = {
        "stories_md": "markdown_before_pr",
        "backlog_dir": "frontmatter_before_pr",
        "cc_plan": "post_merge_docs_branch",
        "plan_table": "markdown_before_pr",
    }.get(parser, "")
    if on_done:
        lines.append(_line("on_done", on_done, confirm=True, note="estratégia sugerida para o parser"))
    else:
        lines.append(_line("on_done", "", confirm=True, note="sem parser detectado"))
    if parser == "stories_md":
        lines.append("")
        lines.append("[queue.options]")
        lines.append(_line("stories_file", "STORIES.md"))
        bugs_file = "BUG_REPORTS.md" if (repo / "BUG_REPORTS.md").is_file() else ""
        if bugs_file:
            lines.append(_line("bugs_file", bugs_file))
        else:
            lines.append(_line("bugs_file", "BUG_REPORTS.md", confirm=True, note="arquivo ausente"))
        if docs["spec"]:
            reason = (docs.get("reasons") or {}).get("spec")
            lines.append(_line("spec_file", docs["spec"], confirm=bool(reason), note=reason))
        else:
            lines.append(_line("spec_file", "SPEC.md", confirm=True, note="spec não encontrada"))
        lines.append(_line("phase_section", "16", confirm=True))
        lines.append(_line("default_platform", "ios", confirm=True))
        lines.append(_line_array("platforms", ["ios", "android"], confirm=True))
        lines.append(_line("include_phase_bugs", "true", confirm=True, literal=True))
    elif parser == "backlog_dir":
        lines.append("")
        lines.append("[queue.options]")
        lines.append(_line("root", "docs/product/backlog"))
    elif parser == "cc_plan":
        lines.append("")
        lines.append("[queue.options]")
        lines.append(_line("execution_dir", "docs/execution"))
        plan_file = "docs/execution/plan.md"
        lines.append(_line("plan_file", plan_file, confirm=not (repo / plan_file).is_file()))
        units_dir = "docs/execution/units"
        lines.append(_line("units_dir", units_dir, confirm=not (repo / units_dir).is_dir()))
        spikes_dir = "docs/execution/spikes"
        lines.append(_line("spikes_dir", spikes_dir, confirm=not (repo / spikes_dir).is_dir()))
        prefix, found_prefix = _detect_cc_prefix(repo)
        lines.append(_line("id_prefix", prefix, confirm=not found_prefix))
        lines.append(_line("order_policy", "plan-order-v1", confirm=True, note="política sugerida"))
    elif parser == "plan_table":
        lines.append("")
        lines.append("[queue.options]")
        lines.extend(_plan_table_option_lines(_detect_plan_tables(repo)))
    return lines, on_done


def _detect_cc_prefix(repo):
    units_dir = repo / "docs" / "execution" / "units"
    if units_dir.is_dir():
        for path in sorted(units_dir.iterdir()):
            match = re.match(r"^([A-Za-z0-9_.]+)-(?:US|SPIKE)-\d{3}\b", path.name)
            if match:
                return match.group(1), True
    return "CC", False


def build_init(repo):
    """Devolve (toml_text, detected, items) do scaffold proposto."""
    repo = Path(repo).resolve()
    items = []
    if not repo.is_dir():
        items.append(_fail(
            "repo",
            f"repositório não existe ou não é diretório: {repo}",
            fix=f"ls -ld {shlex.quote(str(repo))}",
        ))
        return "", {}, items
    items.append(_ok("repo", f"repositório: {repo}"))

    slug = _slugify(repo.name)
    title = _title_from_slug(slug)
    main_branch, main_certain, main_source = _detect_main_branch(repo)
    stacks = _detect_stack(repo)
    parser, parser_found = _detect_queue(repo)
    docs = _detect_docs(repo)
    workflows = _detect_ci(repo)
    verify = _propose_verify(repo, stacks)
    queue_lines, on_done = _propose_queue(
        repo, parser, parser_found, docs, main_branch, main_certain
    )
    code_dirs = _code_dirs(repo)

    lines = [
        "# Adaptador proposto pelo sk_doctor.py init; revise os campos com # CONFIRMAR.",
        "schema = 1",
        "",
        f"# stack detectada: {', '.join(stacks) if stacks else 'nenhuma'}",
        f"# fila detectada: {parser or 'nenhuma'}"
        + (f" ({', '.join(parser_found)})" if len(parser_found) > 1 else ""),
        f"# docs detectados: {', '.join(docs['root_md'] + docs['docs_md']) or 'nenhum'}",
        f"# CI detectado: .github/workflows ({len(workflows)} workflow(s))"
        if workflows else "# CI detectado: nenhum workflow em .github/workflows",
        f"# branch principal: {main_branch} ({main_source})",
        "",
        "[project]",
        _line("id", slug, confirm=slug != repo.name),
        _line("name", title),
        _line("main_branch", main_branch, confirm=not main_certain),
        "",
        "[branches]",
        _line("story", "feat/us-{num}-{slug}", confirm=True, note="padrão sugerido"),
        _line("bug", "fix/bug-{num}-{slug}", confirm=True, note="padrão sugerido"),
        _line("task", "chore/task-{num}-{slug}", confirm=True, note="padrão sugerido"),
        _line("spike", "spike/{slug}", confirm=True, note="padrão sugerido"),
        _line("docs", "docs/{slug}", confirm=True, note="padrão sugerido"),
        "",
        "[docs]",
    ]
    for key in ("agent_rules", "spec"):
        value = docs[key]
        reason = docs["reasons"].get(key, "")
        if value:
            lines.append(_line(key, value, confirm=bool(reason), note=reason or None))
        elif key == "agent_rules":
            lines.append(_line(key, "", confirm=True, note="não detectado"))
        else:
            lines.append(_line(key, "", confirm=True, note="SPEC* não encontrada"))
    lines.append(_line(
        "spec_read_protocol",
        "Leia o índice e só as seções indicadas para a unidade",
        confirm=True,
        note="protocolo sugerido",
    ))
    if docs["canonical"]:
        lines.append(_line_array(
            "canonical", docs["canonical"], confirm=True, note="ajuste a seleção"
        ))
    else:
        lines.append(_line_array("canonical", [], confirm=True, note="sem docs detectados"))
    lines.append(_line(
        "quality_reuse_rule",
        "seção de reuso do documento de qualidade",
        confirm=True,
        note="seção sugerida",
    ))
    if parser == "plan_table":
        lines.append(_plan_file_line("stories", _detect_plan_tables(repo)))
        lines.append(_line("bugs", "", confirm=True, note="plan_table não tem arquivo de bugs"))
    elif parser in ("stories_md", "backlog_dir", "cc_plan"):
        if parser == "stories_md":
            lines.append(_line("stories", "STORIES.md"))
            if (repo / "BUG_REPORTS.md").is_file():
                lines.append(_line("bugs", "BUG_REPORTS.md"))
            else:
                lines.append(_line("bugs", "", confirm=True, note="BUG_REPORTS.md ausente"))
        elif parser == "backlog_dir":
            root = "docs/product/backlog"
            stories_ok = (repo / root / "stories").is_dir()
            bugs_ok = (repo / root / "bugs").is_dir()
            lines.append(_line(
                "stories", f"{root}/stories", confirm=not stories_ok,
                note=None if stories_ok else "diretório ausente",
            ))
            lines.append(_line(
                "bugs", f"{root}/bugs", confirm=not bugs_ok,
                note=None if bugs_ok else "diretório ausente",
            ))
        else:
            plan_path = "docs/execution/plan.md"
            plan_ok = (repo / plan_path).is_file()
            lines.append(_line(
                "stories", plan_path, confirm=not plan_ok,
                note=None if plan_ok else "plan.md ausente",
            ))
            lines.append(_line("bugs", "", confirm=True, note="cc_plan não tem arquivo de bugs"))
    else:
        lines.append(_line("stories", "", confirm=True, note="sem parser detectado"))
        lines.append(_line("bugs", "", confirm=True, note="sem parser detectado"))
    for key in ("architecture", "development", "quality"):
        value = docs[key]
        reason = docs["reasons"].get(key, "")
        if value:
            lines.append(_line(key, value, confirm=bool(reason), note=reason or None))
        else:
            lines.append(_line(key, "", confirm=True, note="não detectado"))
    lines.append(_line("run_context", ""))
    lines.extend([
        "",
        "[guardrails]",
        _line("source", "", confirm=True, note="descreva o doc/seção de guardrails"),
        _line_array("reviewer_checks", [], confirm=True, note="liste as checagens do revisor"),
        "",
        "[commit]",
        _line("lang", "pt-BR", confirm=True, note="confirme o idioma dos commits"),
        _line(
            "trailer_template",
            DEFAULT_TRAILER,
        ),
        "",
    ])
    lines.extend(queue_lines)
    lines.extend(["", "[verify]"])
    bootstrap_values, bootstrap_confirm = verify["bootstrap"]
    build_value, build_confirm = verify["build"]
    focused_value, focused_confirm = verify["focused"]
    full_value, full_confirm = verify["full"]
    lines.append(_line_array(
        "bootstrap", bootstrap_values, confirm=bootstrap_confirm,
        note="; ".join(verify["notes"]) if bootstrap_confirm and verify["notes"] else None,
    ))
    lines.append(_line("build", build_value, confirm=build_confirm))
    lines.append(_line("focused", focused_value, confirm=focused_confirm))
    lines.append(_line("full", full_value, confirm=full_confirm))
    lines.extend(["", "[verify.map]"])
    if code_dirs:
        lines.append(
            "# diretórios de código detectados: " + ", ".join(sorted(code_dirs))
            + " — mapeie cada um para alvos de teste"
        )
    else:
        lines.append("# nenhum diretório de código detectado; adicione os globs de verify.map")
    lines.append('# CONFIRMAR: exemplo: "src/**" = ["tests"]')
    lines.append("")

    toml_text = "\n".join(lines).rstrip() + "\n"
    confirmations = []
    for number, line in enumerate(toml_text.splitlines(), 1):
        if "# CONFIRMAR" in line:
            confirmations.append({"line": number, "text": line.strip()})
    detected = {
        "stack": stacks,
        "queue": parser,
        "queue_found": parser_found,
        "docs": docs["root_md"] + docs["docs_md"],
        "agent_rules": docs["agent_rules"],
        "spec": docs["spec"],
        "canonical": docs["canonical"],
        "ci": {"dir": ".github/workflows", "workflows": workflows},
        "main_branch": main_branch,
        "main_branch_confident": main_certain,
        "code_dirs": {name: len(files) for name, files in sorted(code_dirs.items())},
    }
    if confirmations:
        items.append(_warn(
            "confirmacoes",
            f"{len(confirmations)} campo(s) marcados com # CONFIRMAR aguardam revisão",
            fix=f"grep -n CONFIRMAR {shlex.quote(str(repo / '.skipper.toml'))}",
        ))
    else:
        items.append(_ok("confirmacoes", "nenhum campo ficou marcado com # CONFIRMAR"))
    return toml_text, detected, items


def cmd_init(args):
    repo = _resolve_repo(args.repo)
    toml_text, detected, items = build_init(repo)
    repo_valid = bool(toml_text)
    target = repo / ".skipper.toml" if repo is not None else None
    written = False
    if repo_valid and args.write:
        if os.path.lexists(target):
            items.append(_fail(
                "arquivo",
                f"{target} já existe; --write recusa sobrescrever",
                fix=f"mv {shlex.quote(str(target))} {shlex.quote(str(target) + '.bak')}",
            ))
        else:
            flags = (
                os.O_WRONLY
                | os.O_CREAT
                | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
            )
            fd = None
            try:
                fd = os.open(target, flags, 0o644)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    fd = None
                    handle.write(toml_text)
                written = True
                items.append(_ok("arquivo", f"adaptador escrito em {target}"))
            except FileExistsError:
                items.append(_fail(
                    "arquivo",
                    f"{target} já existe; --write recusa sobrescrever",
                    fix=f"mv {shlex.quote(str(target))} {shlex.quote(str(target) + '.bak')}",
                ))
            except OSError as exc:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if exc.errno in (errno.EEXIST, errno.ELOOP):
                    items.append(_fail(
                        "arquivo",
                        f"{target} já existe; --write recusa sobrescrever",
                        fix=f"mv {shlex.quote(str(target))} {shlex.quote(str(target) + '.bak')}",
                    ))
                else:
                    items.append(_fail(
                        "arquivo",
                        f"não foi possível escrever {target}: {exc}",
                        fix=f"ls -ld {shlex.quote(str(repo))}",
                    ))
    elif repo_valid:
        items.append(_ok(
            "arquivo",
            f"modo somente impressão; use --write para gravar {target}",
        ))
    if repo_valid and written and detected and not any(
        item["status"] == "fail" for item in items
    ):
        items.append(_ok(
            "proximo_passo",
            "revise o adaptador e rode o check",
            fix=f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} check --repo {shlex.quote(str(repo))}",
        ))
    code = _exit_code(items) if args.write or not repo_valid else 0
    payload = {
        "command": "init",
        "schema": DOCTOR_SCHEMA,
        "repo": str(repo) if repo is not None else None,
        "path": str(target) if target is not None else None,
        "written": written,
        "ok": code == 0,
        "exit_code": code,
        "counts": _counts(items),
        "detected": detected,
        "toml": toml_text,
        "items": items,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return code
    if not repo_valid:
        _print_checklist(items)
        return code
    if args.write:
        _print_checklist(items)
        return code
    # Sem --write: stdout é o TOML proposto puro; o checklist vai para stderr.
    sys.stdout.write(toml_text)
    _print_checklist(items, stream=sys.stderr)
    return 0


# ---------------------------------------------------------------- check


def _looks_like_path(value):
    text = str(value or "").strip()
    return "/" in text or bool(re.search(r"\.[A-Za-z0-9]{1,8}$", text))


def _declared_doc_paths(config):
    docs = config.get("docs") or {}
    found = []
    for key in (
        "agent_rules", "spec", "stories", "bugs", "architecture",
        "development", "quality",
    ):  # run_context nomeia o CONTEXTO.md do run, não um arquivo do repo
        value = str(docs.get(key) or "").strip()
        if not value:
            continue
        rel = value
        if key == "agent_rules":
            rel = re.split(r"[\s,]", value, maxsplit=1)[0]
        found.append((f"docs.{key}", rel))
    for index, item in enumerate(docs.get("canonical") or []):
        if _looks_like_path(item):
            found.append((f"docs.canonical[{index}]", str(item)))
    return found


def _queue_selector(repo, ref, parser, options, module):
    from queue_parsers.common import RepoSource

    opts = module.parser_options(options) if hasattr(module, "parser_options") else dict(options or {})
    source = RepoSource(repo, "" if ref is None else ref)
    if parser == "stories_md":
        stories_file = opts.get("stories_file", "STORIES.md")
        if not stories_file:
            raise ValueError("queue.options.stories_file não configurado")
        text = source.read(stories_file)
        match = re.search(r"^##\s+(US-\d+)\s+[—–-]\s+", text, re.M)
        if not match:
            raise ValueError(f"nenhuma US encontrada em {stories_file}")
        return {"kind": "single", "id": match.group(1)}
    if parser == "backlog_dir":
        root = opts.get("root", "docs/product/backlog")
        kinds = [str(kind).upper() for kind in opts.get("kinds") or []]
        paths = source.list_tree(root)
        pattern = re.compile(r"(?:^|/)(US|TASK|BUG)-(\d+)(?:[-.]|$)")
        candidates = []
        for path in paths:
            match = pattern.search(path.rsplit("/", 1)[-1])
            if not match:
                continue
            prefix = match.group(1)
            if kinds and prefix not in kinds:
                continue
            candidates.append((0 if prefix == "US" else 1, prefix, int(match.group(2))))
        if not candidates:
            raise ValueError(f"nenhuma unidade encontrada em {root}")
        candidates.sort()
        _, prefix, number = candidates[0]
        return {"kind": "units", "units": f"{prefix}-{number:03d}"}
    if parser == "cc_plan":
        prefix = opts.get("id_prefix", "CC")
        units_dir = opts.get("units_dir", "docs/execution/units")
        pattern = re.compile(rf"{re.escape(prefix)}-(?:US|SPIKE)-\d{{3}}")
        for path in source.list_tree(units_dir):
            match = pattern.search(path.rsplit("/", 1)[-1])
            if match:
                return {"kind": "single", "unit": match.group(0)}
        raise ValueError(f"nenhuma unidade {prefix}-US/SPIKE encontrada em {units_dir}")
    if parser == "plan_table":
        units = module.catalog(repo, source.ref, opts)["units"]
        return {"kind": "single", "id": next(iter(units.values()))["id"]}
    raise ValueError(f"parser sem descoberta de seletor: {parser}")


def _queue_candidate(repo, config, config_path=None, display_path=None):
    """Tenta resolver a fila com o adaptador do repo ou um TOML candidato (temp)."""
    import sk_queue

    queue = config.get("queue") or {}
    parser = str(queue.get("parser") or "").strip()
    ref = str(queue.get("ref") or "").strip()
    if not parser:
        return _fail(
            "queue",
            "queue.parser vazio no adaptador",
            fix=f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} init --repo {shlex.quote(str(repo))}",
        ), None
    try:
        canonical = sk_queue.normalize_parser_name(parser)
        module = sk_queue.load_parser(canonical)
        options = queue.get("options") or {}
        if hasattr(module, "parser_options"):
            module.parser_options(options)
        selector = _queue_selector(repo, ref, canonical, options, module)
        envelope = sk_queue.resolve_queue(repo, selector, config=config_path)
    except Exception as exc:  # falha de fila vira item, nunca traceback
        message = str(exc) or exc.__class__.__name__
        config_file = Path(display_path) if display_path else (
            Path(config_path) if config_path else repo / ".skipper.toml"
        )
        git_probe = _git(repo, "rev-parse", "--is-inside-work-tree")
        is_git = (
            git_probe is not None
            and git_probe.returncode == 0
            and (git_probe.stdout or "").strip() == "true"
        )
        if not is_git and ref:
            fix = (
                f"git -C {shlex.quote(str(repo))} rev-parse --is-inside-work-tree || "
                f"echo {shlex.quote(f'clone o repositório em {repo} ou rode git -C {repo} init')}"
            )
        elif ref:
            ref_probe = _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
            ref_missing = ref_probe is None or ref_probe.returncode != 0
            if ref_missing:
                fix = (
                    f"git -C {shlex.quote(str(repo))} for-each-ref "
                    f"--format='%(refname)' refs/remotes refs/heads && "
                    f"grep -n 'ref' {shlex.quote(str(config_file))}"
                )
                message += (
                    f" (confira queue.ref em {config_file} e as refs listadas "
                    "por for-each-ref)"
                )
            else:
                fix = (
                    f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} check "
                    f"--repo {shlex.quote(str(repo))}"
                )
        else:
            fix = (
                f"ls -la {shlex.quote(str(repo))} && "
                f"grep -n 'queue' {shlex.quote(str(config_file))}"
            )
        return _fail(
            "queue",
            f"parser {parser!r} não resolveu a fila em {ref or 'diretório'}: {message}",
            fix=fix,
        ), None
    sha = envelope.get("source_sha") or ""
    sha_note = f" @ {sha[:12]}" if sha else ""
    item = _ok(
        "queue",
        f"parser {canonical} resolveu {len(envelope.get('units') or [])} unidade(s) "
        f"em {envelope.get('source_ref') or 'diretório'}{sha_note}",
    )
    info = {
        "parser": canonical,
        "source_ref": envelope.get("source_ref"),
        "source_sha": sha,
        "units": len(envelope.get("units") or []),
    }
    return item, info


def _check_queue(repo, config, queue_mod=None, config_path=None):
    item, _ = _queue_candidate(repo, config, config_path=config_path)
    return item


def _check_doc_paths(repo, config):
    declared = _declared_doc_paths(config)
    missing = []
    first_missing_path = None
    for label, rel in declared:
        if not (repo / rel).exists():
            missing.append(f"{label} ({rel})")
            if first_missing_path is None:
                first_missing_path = repo / rel
    if missing:
        return _fail(
            "paths",
            "caminhos de docs ausentes: " + "; ".join(missing),
            fix=(
                f"test -e {shlex.quote(str(first_missing_path))} || "
                f"ls {shlex.quote(str(repo))}"
            ),
        )
    if not declared:
        return _warn(
            "paths",
            "nenhum caminho de docs declarado no adaptador",
            fix=f"grep -n '\\[docs\\]' {shlex.quote(str(repo / '.skipper.toml'))}",
        )
    return _ok("paths", f"{len(declared)} caminho(s) de docs conferidos")


def _command_tokens(command):
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return command.split()


def _skip_env_assignments(tokens):
    index = 0
    while index < len(tokens) and ENV_ASSIGNMENT.match(tokens[index]):
        index += 1
    return tokens[index:]


def _make_executable_token_issue(repo, token, issue):
    if token in SHELL_BUILTINS:
        return
    if token.startswith("~"):
        issue(f"comando usa caminho com ~: {token!r}")
        return
    if token.startswith("/"):
        if not Path(token).exists():
            issue(f"caminho absoluto inexistente: {token}")
        return
    if "/" in token:
        candidate = repo / token.lstrip("./")
        if not candidate.is_file():
            issue(f"arquivo do comando não existe: {token}")
        return
    if PLACEHOLDER_TOKEN.search(token):
        issue(f"executável não resolvido no adaptador: {token!r}")
        return
    if shutil.which(token) is None:
        issue(f"comando não encontrado no PATH: {token!r}")


def _check_verify_commands(repo, config):
    verify = config.get("verify") or {}
    delivery = config.get("delivery") or {}
    android = delivery.get("android") or {}
    gate = config.get("gate") or {}
    commands = []
    for command in verify.get("bootstrap") or []:
        commands.append(("verify.bootstrap", command))
    for key in ("build", "focused", "full"):
        if verify.get(key):
            commands.append((f"verify.{key}", verify[key]))
    for command in verify.get("docs_checks") or []:
        commands.append(("verify.docs_checks", command))
    for command in gate.get("pr_checks") or []:
        commands.append(("gate.pr_checks", command))
    for key in ("each_sha", "candidate", "integration"):
        for command in android.get(key) or []:
            commands.append((f"delivery.android.{key}", command))
    for key in ("build", "device"):
        if android.get(key):
            commands.append((f"delivery.android.{key}", android[key]))
    nonempty = [(label, str(command).strip()) for label, command in commands if str(command).strip()]
    if not nonempty:
        return _warn(
            "verify_commands",
            "nenhum comando de build/teste declarado",
            fix=f"grep -n '\\[verify\\]' {shlex.quote(str(repo / '.skipper.toml'))}",
        )
    issues = []
    first_fix = None
    makefile = _makefile_path(repo)
    makefile_text = ""
    makefile_targets = set()
    if makefile is not None:
        try:
            makefile_text = makefile.read_text(encoding="utf-8", errors="replace")
        except OSError:
            makefile_text = ""
        makefile_targets = _makefile_targets(makefile_text)

    def make_issue_for(label, command, tokens, token):
        nonlocal first_fix
        if token != "make":
            return False
        if makefile is None:
            issues.append(f"{label} ({command}): make sem Makefile no repositório")
            if first_fix is None:
                first_fix = f"test -e {shlex.quote(str(repo / 'Makefile'))}"
            return True
        if shutil.which("make") is None:
            issues.append(f"{label} ({command}): make não encontrado no PATH")
            if first_fix is None:
                first_fix = "command -v make || echo 'instale make'"
        target = None
        for candidate in tokens[1:]:
            if candidate.startswith("-") or "=" in candidate:
                continue
            target = candidate
            break
        if target and not target.startswith("$") and not PLACEHOLDER_TOKEN.search(target):
            if target not in makefile_targets:
                issues.append(
                    f"{label} ({command}): alvo make {target!r} ausente em {makefile.name}"
                )
                if first_fix is None:
                    first_fix = (
                        f"make -C {shlex.quote(str(repo))} -n {shlex.quote(target)}"
                    )
        return True

    for label, command in nonempty:
        tokens = _skip_env_assignments(_command_tokens(command))
        if not tokens:
            continue
        first = tokens[0]
        if make_issue_for(label, command, tokens, first):
            continue
        if first.startswith("./"):
            candidate = repo / first[2:]
            if not candidate.exists():
                issues.append(f"{label} ({command}): arquivo {first!r} não existe")
                if first_fix is None:
                    first_fix = f"test -e {shlex.quote(str(candidate))}"
            continue
        local_issues = []
        _make_executable_token_issue(repo, first, local_issues.append)
        for message in local_issues:
            issues.append(f"{label} ({command}): {message}")
        if local_issues and first_fix is None:
            if "PATH" in local_issues[0]:
                first_fix = f"command -v {shlex.quote(first)} || echo 'instale {first}'"
            else:
                first_fix = f"ls -l {shlex.quote(str(repo))}"
    if issues:
        shown = "; ".join(issues[:5])
        if len(issues) > 5:
            shown += f"; ... (+{len(issues) - 5})"
        return _fail(
            "verify_commands",
            f"comando(s) declarado(s) inválido(s): {shown}",
            fix=first_fix or f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} check --repo {shlex.quote(str(repo))}",
        )
    return _ok("verify_commands", f"{len(nonempty)} comando(s) de build/teste conferido(s)")


def _check_branches(repo, config):
    import sk_unit
    bad = []
    for kind, pattern in sorted((config.get("branches") or {}).items()):
        text = str(pattern or "").strip()
        if text and sk_unit.branch_pattern_regex(text, "X-001") is None:
            bad.append(f"branches.{kind} = {text!r}")
    if bad:
        return _fail(
            "branches",
            "padrão de branch inválido (placeholders aceitos: {id}, {num}, {slug}, {harness}): " + "; ".join(bad),
            f"corrija [branches] em {repo / '.skipper.toml'}",
        )
    return _ok("branches", "padrões de branch válidos")


def _check_guardrails(repo, config):
    guardrails = config.get("guardrails") or {}
    source = str(guardrails.get("source") or "").strip()
    checks = [str(item).strip() for item in (guardrails.get("reviewer_checks") or []) if str(item).strip()]
    missing = []
    if not source:
        missing.append("guardrails.source")
    if not checks:
        missing.append("guardrails.reviewer_checks")
    if missing:
        return _fail(
            "guardrails",
            "guardrails obrigatórios vazios: " + ", ".join(missing),
            fix=f"grep -n '\\[guardrails\\]' {shlex.quote(str(repo / '.skipper.toml'))}",
        )
    return _ok("guardrails", f"guardrails preenchidos ({len(checks)} checagem(ns))")


def _glob_to_regex(pattern):
    text = str(pattern).strip().replace("\\", "/")
    if text.startswith("./"):
        text = text[2:]
    if text.endswith("/"):
        text += "**"
    out = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "*":
            if index + 1 < len(text) and text[index + 1] == "*":
                if index + 2 < len(text) and text[index + 2] == "/":
                    out.append("(?:.*/)?")
                    index += 3
                    continue
                out.append(".*")
                index += 2
                continue
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(char))
        index += 1
    return re.compile("^" + "".join(out) + "$")


def _glob_matches(path, pattern):
    return bool(_glob_to_regex(pattern).match(path))


def _check_verify_map(repo, config):
    verify = config.get("verify") or {}
    mapping = verify.get("map") or {}
    code_dirs = _code_dirs(repo, config)
    if not code_dirs:
        return _ok("verify_map", "nenhum diretório de código top-level detectado")
    globs = list(mapping)
    uncovered = {}
    for name, files in sorted(code_dirs.items()):
        unmatched = [
            path for path in files
            if not any(_glob_matches(path, pattern) for pattern in globs)
        ]
        if unmatched:
            uncovered[name] = len(unmatched)
        if not globs:
            uncovered[name] = len(files)
    if uncovered:
        detail = ", ".join(f"{name} ({count} arquivo(s))" for name, count in sorted(uncovered.items()))
        return _warn(
            "verify_map",
            "verify.map não cobre diretório(s) de código: " + detail,
            fix=f"grep -n '\\[verify.map\\]' {shlex.quote(str(repo / '.skipper.toml'))}",
        )
    return _ok(
        "verify_map",
        f"verify.map cobre {len(code_dirs)} diretório(s) de código ({len(globs)} glob(s))",
    )


def _has_android_candidate(config):
    android = ((config.get("delivery") or {}).get("android") or {})
    return any(
        bool(android.get(key))
        for key in ("each_sha", "candidate", "integration", "device")
    )


def _check_handoff(repo, config):
    import sk_handoff

    roles = [
        "implementer", "implementer_bug", "reviewer", "reviewer_round", "fixer",
        "arbiter_triage", "arbiter_criteria", "arbiter_briefing", "pr_body", "run_report",
    ]
    if _has_android_candidate(config):
        roles.append("final_review")
    failures = []
    for role in roles:
        try:
            rendered = sk_handoff.render_handoff(config, role, repo=repo)
            if "{{" in rendered or "}}" in rendered:
                failures.append(f"{role}: template com placeholder não resolvido")
        except sk_handoff.HandoffError as exc:
            failures.append(f"{role}: {exc}")
    if failures:
        shown = failures[0]
        extra = f" (+{len(failures) - 1} papel(éis))" if len(failures) > 1 else ""
        return _fail(
            "handoff_golden",
            f"handoff não renderiza: {shown}{extra}",
            fix=(
                f"python3 {shlex.quote(str(SCRIPTS_DIR / 'sk_handoff.py'))} render "
                f"--config {shlex.quote(str(repo / '.skipper.toml'))} "
                f"--role implementer --repo {shlex.quote(str(repo))}"
            ),
        )
    return _ok("handoff_golden", f"handoff renderizou {len(roles)} papel(is) sem placeholder faltando")


def _portable_trailer(template):
    """Template sem e-mail nem nome de harness fixos; devolve o próprio texto se já serve."""
    import sk_handoff

    text = str(template or "")
    for email in (*sk_handoff.TRAILER_EMAILS.values(), "noreply@example.test"):
        pattern = r"(?<![\w.+-])" + re.escape(email) + r"(?![\w-]|\.\w)"
        text = re.sub(pattern, "{email}", text, flags=re.I)
    return re.sub(
        r"(Co-Authored-By:\s*)(?:(?:claude code|claude|codex|opencode|muse|dsh|antigravity)\s+)+"
        r"(?=\{model\})",
        r"\1",
        text,
        flags=re.I,
    )


def _auto_trailer_fix(raw_dict):
    """Migração determinística do trailer fixo de harness para `{email}` (D26)."""
    if not isinstance(raw_dict, dict):
        return None
    template = _get_dotted(raw_dict, "commit.trailer_template")
    if not isinstance(template, str) or not template.strip():
        return None
    portable = _portable_trailer(template)
    if portable == template or "{model}" not in portable:
        return None
    return {
        "id": "commit_trailer",
        "field": "commit.trailer_template",
        "current": template,
        "value": portable,
        "reason": (
            "e-mail ou nome de harness fixo trocado por {email} para o trailer "
            "seguir o runtime que de fato commitar"
        ),
    }


def _check_commit_trailer(repo, config):
    template = str((config.get("commit") or {}).get("trailer_template") or "")
    portable = _portable_trailer(template)
    if portable != template:
        return _warn(
            "commit_trailer",
            "commit.trailer_template fixa e-mail ou nome de harness; o doctor migra "
            f"automaticamente para {portable} no apply",
            fix=(
                f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} plan "
                f"--repo {shlex.quote(str(repo))}"
            ),
        )
    return _ok("commit_trailer", "trailer sem e-mail nem nome de harness fixos")


def run_check(repo):
    repo = Path(repo).resolve()
    items = []
    if not repo.is_dir():
        items.append(_fail(
            "repo",
            f"repositório não existe ou não é diretório: {repo}",
            fix=f"ls -ld {shlex.quote(str(repo))}",
        ))
        return items
    import sk_config
    import sk_queue

    config = None
    try:
        config = sk_config.load_config(repo)
        items.append(_ok("adapter", f"schema do adaptador válido: {repo / '.skipper.toml'}"))
    except sk_config.ConfigError as exc:
        items.append(_fail(
            "adapter",
            f"adaptador inválido: {exc}",
            fix=f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} init --repo {shlex.quote(str(repo))}",
        ))
    if config is None:
        return items
    config_path = repo / ".skipper.toml"
    try:
        confirmations = [
            str(number)
            for number, line in enumerate(config_path.read_text(encoding="utf-8").splitlines(), 1)
            if "# CONFIRMAR" in line
        ]
    except OSError:
        confirmations = []
    if confirmations:
        items.append(_warn(
            "confirmacoes",
            f"{len(confirmations)} campo(s) com # CONFIRMAR no adaptador (linhas {', '.join(confirmations[:8])})",
            fix=f"grep -n CONFIRMAR {shlex.quote(str(config_path))}",
        ))
    else:
        items.append(_ok("confirmacoes", "sem marcações # CONFIRMAR no adaptador"))
    items.append(_check_doc_paths(repo, config))
    items.append(_check_queue(repo, config, sk_queue))
    items.append(_check_verify_commands(repo, config))
    items.append(_check_branches(repo, config))
    items.append(_check_guardrails(repo, config))
    items.append(_check_verify_map(repo, config))
    items.append(_check_handoff(repo, config))
    items.append(_check_commit_trailer(repo, config))
    return items


def cmd_check(args):
    repo = _resolve_repo(args.repo)
    items = run_check(repo)
    code = _exit_code(items)
    payload = {
        "command": "check",
        "schema": DOCTOR_SCHEMA,
        "repo": str(repo) if repo is not None else None,
        "ok": code == 0,
        "exit_code": code,
        "counts": _counts(items),
        "items": items,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return code
    _print_checklist(items)
    return code


# ---------------------------------------------------------------- env


def _skill_link_status(path, expected):
    path = Path(path)
    expected = Path(expected)
    if not os.path.lexists(path):
        return "missing", f"symlink ausente: {path}"
    if not path.is_symlink():
        return "foreign", f"{path} existe e não é symlink"
    target = Path(os.path.realpath(path))
    if target == expected.resolve():
        return "ok", f"{path} -> {target}"
    return "wrong", f"{path} -> {target}, esperado {expected.resolve()}"


def _check_skill_links():
    home = _home_dir()
    xdg = _xdg_config_home()
    links = [
        ("agents", home / ".agents" / "skills" / "skipper"),
        ("claude", home / ".claude" / "skills" / "skipper"),
        ("codex", home / ".codex" / "skills" / "skipper"),
        ("opencode", xdg / "opencode" / "skills" / "skipper"),
        ("antigravity", home / ".gemini" / "config" / "skills" / "skipper"),
    ]
    items = []
    fix = f"bash {shlex.quote(str(INSTALL_SH))}"
    for harness, path in links:
        state, message = _skill_link_status(path, SKILL_SRC)
        ident = f"skill_{harness}"
        if state == "ok":
            items.append(_ok(ident, message))
        elif state in ("foreign", "wrong"):
            items.append(_fail(
                ident,
                message + " (install.sh não sobrescreve symlink alheio; inspecione antes)",
                fix=f"ls -l {shlex.quote(str(path))}",
            ))
        else:
            items.append(_fail(ident, message, fix=fix))
    for harness, env_names in (
        ("muse", ("SKIPPER_MUSE_SKILLS_DIR", "MUSE_SKILLS_DIR")),
        ("dsh", ("SKIPPER_DSH_SKILLS_DIR", "DSH_SKILLS_DIR")),
    ):
        raw = ""
        configured_name = env_names[0]
        for name in env_names:
            if os.environ.get(name, "").strip():
                raw = os.environ[name].strip()
                configured_name = name
                break
        if not raw:
            continue
        expanded = _expand_user_path(raw)
        ident = f"skill_{harness}"
        if not expanded.is_absolute():
            items.append(_warn(
                ident,
                f"{configured_name} deve ser absoluto após expandir ~: {raw}; ignorado",
                fix=(
                    "echo "
                    + shlex.quote(f"defina {configured_name} com caminho absoluto")
                ),
            ))
            continue
        path = expanded / "skipper"
        state, message = _skill_link_status(path, SKILL_SRC)
        if state == "ok":
            items.append(_ok(ident, message))
        elif state in ("foreign", "wrong"):
            items.append(_fail(
                ident,
                message + " (install.sh não sobrescreve symlink alheio; inspecione antes)",
                fix=f"ls -l {shlex.quote(str(path))}",
            ))
        else:
            items.append(_fail(ident, message, fix=fix))
    return items


def _check_global_agents():
    home = _home_dir()
    xdg = _xdg_config_home()
    items = []
    fix = f"bash {shlex.quote(str(INSTALL_SH))}"
    for harness, subdir, dest_dir in (
        ("claude", "claude", home / ".claude" / "agents"),
        ("opencode", "opencode", xdg / "opencode" / "agents"),
    ):
        source_dir = SKIPPER_ROOT / "agents" / subdir
        sources = sorted(source_dir.glob("skipper-*.md"))
        missing = []
        divergent = []
        for source in sources:
            dest = dest_dir / source.name
            if not os.path.lexists(dest):
                missing.append(source.name)
                continue
            if not dest.is_file():
                divergent.append(source.name)
                continue
            try:
                if _sha256(dest) != _sha256(source):
                    divergent.append(source.name)
            except OSError:
                divergent.append(source.name)
        ident = f"agents_global_{harness}"
        if not sources:
            items.append(_warn(ident, f"nenhuma definição de agente em {source_dir}"))
        elif missing or divergent:
            parts = []
            if missing:
                parts.append("ausente(s): " + ", ".join(missing))
            if divergent:
                parts.append("divergente(s): " + ", ".join(divergent))
            if divergent:
                first_divergent = dest_dir / divergent[0]
                item_fix = f"ls -l {shlex.quote(str(first_divergent))}"
                note = " (install.sh não sobrescreve conteúdo divergente; inspecione antes)"
            else:
                item_fix = fix
                note = ""
            items.append(_fail(
                ident,
                f"agentes globais em {dest_dir}: " + "; ".join(parts) + note,
                fix=item_fix,
            ))
        else:
            items.append(_ok(
                ident,
                f"{len(sources)} agente(s) em {dest_dir} com hash igual ao repo",
            ))
    return items


def _check_local_agents(repo):
    if repo is None:
        return []
    local_dir = repo / ".opencode" / "agents"
    if not local_dir.is_dir():
        return [_ok("agents_local", "sem definições locais em .opencode/agents")]
    files = sorted(local_dir.glob("skipper-*.md"))
    if not files:
        return [_ok("agents_local", "sem definições locais skipper-* em .opencode/agents")]
    xdg = _xdg_config_home()
    global_dir = xdg / "opencode" / "agents"
    divergent = []
    for path in files:
        global_path = global_dir / path.name
        if not global_path.is_file():
            divergent.append((path, global_path, "global ausente"))
            continue
        try:
            if _sha256(path) != _sha256(global_path):
                divergent.append((path, global_path, "hash diverge do global"))
        except OSError:
            divergent.append((path, global_path, "ilegível"))
    if not divergent:
        return [_ok("agents_local", f"{len(files)} definição(ões) local(is) igual(ais) à global")]
    details = ", ".join(f"{path.name} ({reason})" for path, _, reason in divergent)
    first_local, first_global, _ = divergent[0]
    if first_global.is_file():
        fix = (
            f"diff -u {shlex.quote(str(first_global))} "
            f"{shlex.quote(str(first_local))}"
        )
        message = (
            f"definição(ões) local(is) em {local_dir} divergem da global e "
            f"sombreiam a instalada: {details} (compare com diff antes de qualquer cp)"
        )
    else:
        fix = (
            f"ls -l {shlex.quote(str(first_local))} "
            f"{shlex.quote(str(first_global))}"
        )
        message = (
            f"definição(ões) local(is) em {local_dir} sem global correspondente: "
            f"{details} (compare/decida antes de qualquer cp)"
        )
    return [_warn("agents_local", message, fix=fix)]


def _cli_status(cli, *, check_auth=False):
    path = shutil.which(cli)
    ident = f"cli_{cli}"
    if not path:
        return _fail(
            ident,
            f"{cli} ausente no PATH",
            fix=f"/usr/bin/which {shlex.quote(cli)} || echo 'instale {cli} e garanta que está no PATH'",
        )
    if not check_auth:
        return _ok(ident, f"{cli}: {path}")
    proc = _run([path, "auth", "status"], timeout=10)
    if proc is None:
        return _fail(ident, f"gh auth status falhou ao executar", fix=f"{shlex.quote(path)} auth login")
    if proc.returncode != 0:
        detail = _redact_secrets(
            " ".join((proc.stderr or proc.stdout or "").split())
        )[:200]
        return _fail(
            ident,
            f"gh não autenticado: {detail or f'saída {proc.returncode}'}",
            fix=f"{shlex.quote(path)} auth login",
        )
    return _ok(ident, f"gh autenticado ({path})")


def _stop_hook_commands(data):
    if not isinstance(data, dict):
        return []
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return []
    entries = hooks.get("Stop")
    if not isinstance(entries, list):
        return []
    commands = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        nested = entry.get("hooks")
        if not isinstance(nested, list):
            continue
        for hook in nested:
            if isinstance(hook, dict) and isinstance(hook.get("command"), str):
                commands.append(hook["command"])
    return commands


def _stop_hook_fix(target):
    script = str(SCRIPTS_DIR / "sk_codex_quota.py")
    command = f'python3 -B "{script}" hook --wait-seconds 690000'
    code = "\n".join([
        "import json",
        "import pathlib",
        f"p = pathlib.Path({str(target)!r})",
        "p.parent.mkdir(parents=True, exist_ok=True)",
        "d = json.loads(p.read_text()) if p.is_file() else {}",
        "hooks = d.setdefault('hooks', {})",
        "def is_skipper_hook(hook):",
        "    return (",
        "        isinstance(hook, dict)",
        "        and 'sk_codex_quota.py' in str(hook.get('command', ''))",
        "        and 'hook' in str(hook.get('command', ''))",
        "    )",
        "kept = []",
        "for entry in hooks.setdefault('Stop', []):",
        "    if isinstance(entry, dict) and isinstance(entry.get('hooks'), list):",
        "        rest = [hook for hook in entry['hooks'] if not is_skipper_hook(hook)]",
        "        if rest:",
        "            kept.append({**entry, 'hooks': rest})",
        "    else:",
        "        kept.append(entry)",
        "kept.append({'hooks': [{",
        "    'type': 'command',",
        f"    'command': {command!r},",
        "    'timeout': 691200,",
        "    'statusMessage': 'Verificando pausa por cota do Skipper',",
        "}]})",
        "hooks['Stop'] = kept",
        "p.write_text(json.dumps(d, ensure_ascii=False, indent=2) + '\\n')",
    ])
    return f"python3 -c {shlex.quote(code)}"


def _codex_home():
    raw = os.environ.get("CODEX_HOME", "").strip()
    if not raw:
        return _home_dir() / ".codex"
    return Path(os.path.abspath(os.path.expanduser(raw)))


def _read_skipper_stop_hooks(path):
    """Comandos `Stop` do Skipper em `path` e o erro de leitura, se houver."""
    if not path.is_file():
        return [], None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], f"hooks.json inválido em {path}: {exc}"
    hooks = data.get("hooks", {}) if isinstance(data, dict) else None
    if not isinstance(hooks, dict) or not isinstance(hooks.get("Stop", []), list):
        return [], f"hooks.json com estrutura inválida em {path}"
    return [
        command for command in _stop_hook_commands(data)
        if "sk_codex_quota.py" in command and re.search(r"(?:^|\s)hook(?:\s|$)", command)
    ], None


def _is_literal_script(command):
    """O argumento do script é um caminho absoluto, sem expansão, de arquivo existente."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    return any(
        token.endswith("sk_codex_quota.py") and os.path.isabs(token)
        and "$" not in token and "`" not in token and os.path.isfile(token)
        for token in tokens
    )


def _check_stop_hook(repo):
    """O hook é do usuário (vale para todos os projetos); o do repo só é tolerado."""
    target = _codex_home() / "hooks.json"
    commands, error = _read_skipper_stop_hooks(target)
    if error:
        return _fail(
            "codex_hook_stop", error,
            fix=f"python3 -m json.tool {shlex.quote(str(target))}",
        )
    local = repo / ".codex" / "hooks.json" if repo is not None else None
    if local == target:
        local = None
    local_commands, local_error = (
        _read_skipper_stop_hooks(local) if local is not None else ([], None)
    )
    if not commands:
        if local_commands:
            return _warn(
                "codex_hook_stop",
                f"hook Stop só no projeto ({local}); instale o global em {target}",
                fix=_stop_hook_fix(target),
            )
        detail = f"; {local_error}" if local_error else ""
        return _fail(
            "codex_hook_stop",
            f"hook Stop do Codex não configurado em {target}{detail}",
            fix=_stop_hook_fix(target),
        )
    if not all(_is_literal_script(command) for command in commands):
        return _warn(
            "codex_hook_stop",
            f"hook Stop presente em {target}, mas o script não é um caminho absoluto literal existente",
            fix=_stop_hook_fix(target),
        )
    if local_error:
        return _warn(
            "codex_hook_stop", local_error,
            fix=f"python3 -m json.tool {shlex.quote(str(local))}",
        )
    return _ok("codex_hook_stop", f"hook Stop global configurado em {target}")


def _check_telegram():
    notify = SCRIPTS_DIR / "notify.sh"
    proc = _run(
        [
            "bash", str(notify), "--project", "Skipper", "--tag", "TESTE",
            "--message", "verificacao", "--dry-run",
        ],
        timeout=15,
    )
    if proc is None or proc.returncode != 0:
        detail = ""
        if proc is not None:
            raw_detail = " ".join((proc.stderr or proc.stdout or "").split())
            detail = _redact_secrets(raw_detail)[:160]
        return _warn(
            "telegram",
            f"notify.sh --dry-run falhou{': ' + detail if detail else ''}",
            fix=f"bash {shlex.quote(str(notify))} --project Skipper --tag doctor --message teste --dry-run",
        )
    output = proc.stdout or ""
    configured = "Telegram=configurado" in output
    token = "token=presente" in output
    if configured and token:
        return _ok("telegram", "Telegram configurado (notify.sh --dry-run)")
    missing = []
    if not configured:
        missing.append("config/chat_id")
    if not token:
        missing.append("token")
    return _warn(
        "telegram",
        "Telegram incompleto (falta " + ", ".join(missing) + ")",
        fix=(
            f"bash {shlex.quote(str(notify))} setup-telegram && "
            f"bash {shlex.quote(str(notify))} discover-chat"
        ),
    )


def _check_quota_readers():
    items = []
    for provider, cli in (
        ("claude", "claude"),
        ("codex", "codex"),
        ("opencode", "opencode"),
        ("muse", "muse"),
    ):
        path = shutil.which(cli)
        ident = f"quota_{provider}"
        if not path:
            items.append(_warn(
                ident,
                f"leitor de cota {provider}: CLI {cli} ausente (proteção degradada com aviso)",
                fix=f"/usr/bin/which {shlex.quote(cli)} || echo 'instale {cli} para leitura de cota'",
            ))
            continue
        proc = _run([path, "--version"], timeout=5)
        if proc is not None and proc.returncode == 0:
            version = " ".join((proc.stdout or proc.stderr or "").split())[:120]
            items.append(_ok(
                ident,
                f"leitor de cota {provider}: {cli} presente" + (f" ({version})" if version else ""),
            ))
        else:
            items.append(_warn(
                ident,
                f"leitor de cota {provider}: {cli} presente em {path}, versão indisponível",
                fix=f"{shlex.quote(path)} --version",
            ))
    return items


def _check_muse_probes():
    command = f"python3 {shlex.quote(str(SCRIPTS_DIR / 'sk_muse_probe.py'))} all"
    return [_ok(
        "muse_probes",
        f"probes Muse não executados pelo doctor; use --probe ou rode manualmente: {command}",
    )]


def _format_bytes(size):
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{size} B"


def _check_disk(repo):
    target = repo if repo is not None else _home_dir()
    try:
        usage = shutil.disk_usage(str(target))
    except OSError as exc:
        return _warn(
            "disk",
            f"não foi possível ler o espaço em disco de {target}: {exc}",
            fix=f"df -h {shlex.quote(str(target))}",
        )
    message = (
        f"disco em {target}: {_format_bytes(usage.free)} livres de "
        f"{_format_bytes(usage.total)}"
    )
    if usage.free < DISK_FAIL_BYTES:
        return _fail(
            "disk",
            message + " (espaço insuficiente para runs e worktrees)",
            fix=f"df -h {shlex.quote(str(target))}",
        )
    if usage.free < DISK_WARN_BYTES:
        return _warn(
            "disk",
            message + " (pouco espaço livre)",
            fix=f"df -h {shlex.quote(str(target))}",
        )
    return _ok("disk", message)


def _check_resume_helpers():
    scripts = (
        "watchdog.sh", "sk_sentinel.py", "sk_wait.py", "sk_state.py",
        "sk_codex_quota.py", "sk_notify_events.py",
    )
    missing = [name for name in scripts if not (SCRIPTS_DIR / name).is_file()]
    if missing:
        return _fail(
            "harness_resume",
            "helper(s) de retomada ausentes no checkout do Skipper: " + ", ".join(missing),
            fix=f"ls -l {shlex.quote(str(SCRIPTS_DIR))}",
        )
    return _ok(
        "harness_resume",
        "helpers de retomada presentes (hook Stop Codex, watchdog, sentinela e espera; "
        "Claude/Muse usam cron da sessão e DSH usa heartbeat Paseo)",
    )


def _check_repo_branch(repo):
    items = []
    if repo is None:
        return items
    probe = _git(repo, "rev-parse", "--is-inside-work-tree")
    is_git = (
        probe is not None
        and probe.returncode == 0
        and (probe.stdout or "").strip() == "true"
    )
    if not is_git:
        items.append(_fail(
            "repo_git",
            f"{repo} não é um checkout Git",
            fix=f"git -C {shlex.quote(str(repo))} init",
        ))
        items.append(_warn(
            "origin_head",
            "origin/HEAD não conferido: repositório Git ausente",
            fix=f"git -C {shlex.quote(str(repo))} init",
        ))
        items.append(_warn(
            "main_branch",
            "branch principal não conferida: repositório Git ausente",
            fix=f"git -C {shlex.quote(str(repo))} init",
        ))
        return items
    items.append(_ok("repo_git", f"checkout Git: {repo}"))
    head_probe = _git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    origin_head = ""
    if head_probe is not None and head_probe.returncode == 0:
        origin_head = (head_probe.stdout or "").strip()
    main_branch, main_certain, source = _detect_main_branch(repo)
    if origin_head:
        items.append(_ok(
            "origin_head",
            f"origin/HEAD presente ({origin_head or 'origin/main'})",
        ))
    else:
        items.append(_warn(
            "origin_head",
            "origin/HEAD ausente; branch principal assumida como "
            f"{main_branch!r} (confirme no pré-voo)",
            fix=(
                f"git -C {shlex.quote(str(repo))} symbolic-ref "
                "refs/remotes/origin/HEAD refs/remotes/origin/main"
            ),
        ))
    try:
        config = sk_config.try_load(repo)
    except sk_config.ConfigError as exc:
        items.append(_warn(
            "main_branch",
            f"branch principal do adaptador não conferida: adaptador inválido ({exc})",
            fix=(
                f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} check "
                f"--repo {shlex.quote(str(repo))}"
            ),
        ))
        return items
    if config is None:
        items.append(_ok(
            "main_branch",
            f"branch principal detectada: {main_branch} ({source}); sem adaptador",
        ))
        return items
    configured = str(((config.get("project") or {}).get("main_branch")) or "main")
    if main_certain and configured != main_branch:
        items.append(_fail(
            "main_branch",
            f"project.main_branch={configured!r} difere de origin/HEAD ({main_branch!r})",
            fix=(
                f"grep -n 'main_branch' {shlex.quote(str(repo / '.skipper.toml'))}"
            ),
        ))
    else:
        items.append(_ok(
            "main_branch",
            f"branch principal: {configured} (origem: {source})",
        ))
    return items


def _runner_installed(runner, cli):
    if cli == "dsh" and os.environ.get("SKIPPER_DSH", "").strip():
        return bool(Path(os.environ["SKIPPER_DSH"]).expanduser().is_file())
    if cli == "agy" and os.environ.get("SKIPPER_AGY", "").strip():
        return bool(Path(os.environ["SKIPPER_AGY"]).expanduser().is_file())
    if shutil.which(cli):
        return True
    if cli == "agy":
        local = _home_dir() / ".local" / "bin" / "agy"
        return local.is_file()
    return False


def _runner_probe_command(runner, script, repo, out_dir):
    worktree = str(repo) if repo is not None else str(out_dir)
    base = [sys.executable, "-B", str(SCRIPTS_DIR / script), "probe"]
    latest = sk_models.latest_or_same
    if runner == "opencode":
        return base + [
            "--worktree", worktree,
            "--model", latest("opencode", "opencode-go/deepseek-v4.1-flash", "max"),
            "--variant", "max",
            "--out-dir", str(out_dir),
        ]
    if runner == "codex":
        return base + [
            "--worktree", worktree,
            "--model", latest("codex", "gpt-6.2-sol", "medium"),
            "--effort", "medium",
            "--out-dir", str(out_dir),
        ]
    if runner == "claude":
        return base + [
            "--worktree", worktree,
            "--model", latest("claude", "claude-sonnet-5-5", "high"),
            "--effort", "high",
            "--out-dir", str(out_dir),
        ]
    if runner == "muse":
        return base + [
            "--worktree", worktree,
            "--model", latest("muse", "muse-ember-1.1", "high"),
            "--effort", "high",
            "--out-dir", str(out_dir),
        ]
    if runner == "antigravity":
        return base + ["--model", latest("antigravity", "gemini-4-hydrogen", "xhigh"), "--effort", "xhigh"]
    if runner == "dsh":
        return base + ["--timeout-minutes", "2"]
    return base


def _probe_runner(runner, script, repo, out_dir, timeout=PROBE_TIMEOUT_S):
    """Executa o probe caro de um runner instalado; devolve item de checklist."""
    argv = _runner_probe_command(runner, script, repo, out_dir)
    proc = _run(argv, timeout=timeout, cwd=repo if repo is not None else None)
    ident = f"probe_{runner}"
    fix = " ".join(shlex.quote(str(part)) for part in argv)
    if proc is None:
        return _fail(
            ident,
            f"probe do runner {runner} não pôde ser executado",
            fix=fix,
        )
    payload = None
    text = (proc.stdout or "").strip()
    if text:
        try:
            payload = json.loads(text)
        except ValueError:
            for line in reversed(text.splitlines()):
                try:
                    payload = json.loads(line)
                    break
                except ValueError:
                    continue
    status = payload.get("status") if isinstance(payload, dict) else None
    ok = payload.get("ok") if isinstance(payload, dict) else None
    limit = payload.get("limit") if isinstance(payload, dict) else None
    if proc.returncode == 10 or status == "quota_paused":
        return _warn(
            ident,
            f"probe {runner}: cota em pausa; tente novamente após o reset",
            fix=fix,
        )
    if proc.returncode == 4 or limit:
        return _warn(
            ident,
            f"probe {runner}: limite/cota detectado ({status or 'limit'})",
            fix=fix,
        )
    if proc.returncode == 0 and (ok is True or status == "ok"):
        detail = ""
        if isinstance(payload, dict):
            model = payload.get("model")
            effort = payload.get("effort")
            if model:
                detail = f" ({model}" + (f" {effort})" if effort else ")")
        return _ok(ident, f"probe {runner}: ok{detail}")
    detail = ""
    if isinstance(payload, dict):
        detail = str(
            payload.get("error")
            or payload.get("problems")
            or payload.get("response")
            or ""
        ).strip()
    if not detail:
        raw_detail = " ".join(((proc.stderr or "") + " " + text).split())
        detail = _redact_secrets(raw_detail)[:200]
    else:
        detail = _redact_secrets(detail)
    return _fail(
        ident,
        f"probe {runner} falhou (exit {proc.returncode})"
        + (f": {detail}" if detail else ""),
        fix=fix,
    )


def _env_probe_items(repo):
    items = []
    for runner, cli, script in RUNNER_CLIS:
        if not _runner_installed(runner, cli):
            continue
        with tempfile.TemporaryDirectory(prefix=f"sk-doctor-{runner}-") as tmp:
            out_dir = Path(tmp) / "evidence"
            items.append(_probe_runner(runner, script, repo, out_dir))
    return items


def run_env(repo, probe=False):
    repo = Path(repo).resolve() if repo is not None else None
    items = []
    if repo is not None and not repo.is_dir():
        items.append(_fail(
            "repo",
            f"repositório não existe ou não é diretório: {repo}",
            fix=f"ls -ld {shlex.quote(str(repo))}",
        ))
        return items
    items.append(_cli_status("git"))
    items.extend(_check_skill_links())
    items.extend(_check_global_agents())
    items.extend(_check_local_agents(repo))
    items.append(_cli_status("gh", check_auth=True))
    for cli in ("opencode", "codex", "dsh", "agy", "muse", "claude", "paseo"):
        items.append(_cli_status(cli))
    items.append(_check_stop_hook(repo))
    items.append(_check_resume_helpers())
    items.append(_check_telegram())
    items.extend(_check_quota_readers())
    items.append(_check_disk(repo))
    items.extend(_check_repo_branch(repo))
    if probe:
        items.extend(_env_probe_items(repo))
    items.extend(_check_muse_probes())
    return items


def cmd_env(args):
    repo = _resolve_repo(args.repo) if args.repo else None
    probe = bool(getattr(args, "probe", False))
    items = run_env(repo, probe=probe)
    code = _exit_code(items)
    payload = {
        "command": "env",
        "schema": DOCTOR_SCHEMA,
        "repo": str(repo) if repo is not None else None,
        "skill_repo": str(SKIPPER_ROOT),
        "home": str(_home_dir()),
        "probe": probe,
        "ok": code == 0,
        "exit_code": code,
        "counts": _counts(items),
        "items": items,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return code
    _print_checklist(items)
    return code


def cmd_self_check(args):
    raw = getattr(args, "repo", None)
    payload = sk_selfcheck.self_check(raw)
    payload["repo"] = payload["root"]
    code = 0
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return code
    item = _item(
        "skipper_clone",
        "warn" if payload.get("warning") else "ok",
        payload.get("message") or "Skipper não verificado",
    )
    _print_checklist([item])
    return code


# ---------------------------------------------------------------- TOML update


_HEADER_LINE_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(?:#.*)?$")
_ASSIGN_LINE_RE = re.compile(
    r"^\s*(?P<key>[A-Za-z0-9_-]+|\"[^\"]*\")\s*="
)


def _toml_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if isinstance(value, dict):
        if not value:
            return "{}"
        entries = []
        for key, item in value.items():
            text = str(key)
            rendered_key = (
                text if re.fullmatch(r"[A-Za-z0-9_-]+", text)
                else json.dumps(text, ensure_ascii=False)
            )
            entries.append(f"{rendered_key} = {_toml_value(item)}")
        return "{ " + ", ".join(entries) + " }"
    raise ValueError(f"valor TOML não suportado: {type(value).__name__}")


def _header_name(line):
    match = _HEADER_LINE_RE.match(line)
    return match.group(1).strip() if match else None


def _section_bounds(lines, section):
    header = None
    for index, line in enumerate(lines):
        if _header_name(line) == section:
            header = index
            break
    if header is None:
        return None
    end = len(lines)
    for index in range(header + 1, len(lines)):
        if _HEADER_LINE_RE.match(lines[index]):
            end = index
            break
    return header, end


def _remove_section(text, section):
    lines = text.splitlines()
    bounds = _section_bounds(lines, section)
    if bounds is None:
        return text
    header, end = bounds
    del lines[header:end]
    while header < len(lines) and lines[header].strip() == "" and header > 0:
        del lines[header]
    return "\n".join(lines).rstrip("\n") + "\n" if lines else ""


def _remove_table_tree(text, prefix):
    lines = text.splitlines()
    keep = []
    skip = False
    for line in lines:
        name = _header_name(line)
        if name is not None:
            skip = name == prefix or name.startswith(prefix + ".")
        if not skip:
            keep.append(line)
    return "\n".join(keep).rstrip("\n") + "\n" if keep else ""


def _assignment_span(lines, start, end, key):
    for index in range(start, end):
        match = _ASSIGN_LINE_RE.match(lines[index])
        if not match:
            continue
        found = match.group("key").strip('"')
        if found != key:
            continue
        offset = match.end()
        depth = 0
        quote = None
        escaped = False
        cursor = index
        position = offset
        while True:
            line = lines[cursor]
            while position < len(line):
                char = line[position]
                if quote:
                    if quote == '"' and escaped:
                        escaped = False
                    elif quote == '"' and char == "\\":
                        escaped = True
                    elif char == quote:
                        quote = None
                else:
                    if char == "#":
                        break
                    if char in ('"', "'"):
                        quote = char
                    elif char in "[{":
                        depth += 1
                    elif char in "]}":
                        depth = max(0, depth - 1)
                position += 1
            if quote is None and depth == 0:
                return index, cursor + 1
            cursor += 1
            position = 0
            if cursor >= end:
                return index, end
    return None


def _toml_set(text, dotted, value):
    """Define `dotted` no TOML preservando comentários/ordem das demais linhas."""
    parts = [part for part in str(dotted).split(".") if part]
    if len(parts) < 1 or len(parts) != len(str(dotted).split(".")):
        raise ValueError(f"campo TOML inválido: {dotted!r}")
    if isinstance(value, dict):
        text = _remove_section(text, ".".join(parts))
    lines = text.splitlines()
    section = ".".join(parts[:-1])
    key = parts[-1]
    rendered_key = key if re.fullmatch(r"[A-Za-z0-9_-]+", key) else json.dumps(key, ensure_ascii=False)
    rendered = f"{rendered_key} = {_toml_value(value)}"
    if section:
        bounds = _section_bounds(lines, section)
        if bounds is None:
            while lines and lines[-1].strip() == "":
                lines.pop()
            if lines:
                lines.append("")
            lines.append(f"[{section}]")
            lines.append(rendered)
        else:
            header, end = bounds
            span = _assignment_span(lines, header + 1, end, key)
            if span:
                start, stop = span
                lines[start:stop] = [rendered]
            else:
                insert = end
                while insert > header + 1 and lines[insert - 1].strip() == "":
                    insert -= 1
                lines.insert(insert, rendered)
    else:
        first_header = next(
            (i for i, line in enumerate(lines) if _HEADER_LINE_RE.match(line)),
            len(lines),
        )
        span = _assignment_span(lines, 0, first_header, key)
        if span:
            start, stop = span
            lines[start:stop] = [rendered]
        else:
            insert = first_header
            while insert > 0 and lines[insert - 1].strip() == "":
                insert -= 1
            lines.insert(insert, rendered)
    return "\n".join(lines).rstrip("\n") + "\n"


def _toml_replace_section(text, section, mapping):
    text = _remove_section(text, section)
    if mapping is None:
        return text
    lines = text.splitlines()
    while lines and lines[-1].strip() == "":
        lines.pop()
    if lines:
        lines.append("")
    lines.append(f"[{section}]")
    for key, value in mapping.items():
        text_key = str(key)
        rendered_key = (
            text_key
            if re.fullmatch(r"[A-Za-z0-9_-]+", text_key)
            else json.dumps(text_key, ensure_ascii=False)
        )
        lines.append(f"{rendered_key} = {_toml_value(value)}")
    return "\n".join(lines).rstrip("\n") + "\n"


# ---------------------------------------------------------------- detecção estendida


def _is_git_repo(repo):
    if repo is None:
        return False
    proc = _git(repo, "rev-parse", "--is-inside-work-tree")
    return bool(
        proc is not None
        and proc.returncode == 0
        and (proc.stdout or "").strip() == "true"
    )


def _read_text_limited(path, limit=200_000):
    try:
        if Path(path).stat().st_size > limit:
            return ""
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


_DIVERGENCE_TERM_RE = re.compile(
    r"\b(?:diverg[eê]ncias?|divergir|divergem|divergente|"
    r"preced[eê]ncias?|preceder|precede)\b",
    re.IGNORECASE,
)
_DIVERGENCE_WIN_RE = re.compile(
    r"\b(?:vence|vencem|prevalece|prevalecem|precede|precedem)\b",
    re.IGNORECASE,
)
_SECRET_PATTERNS = (
    (re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{20,}\b"), "<REDACTED>"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer <REDACTED>"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "<REDACTED>"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "<REDACTED>"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "<REDACTED>"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "<REDACTED>"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<REDACTED>"),
    (
        re.compile(r"(?i)(https?://[^/\s:@]+:)[^@\s]+(@)"),
        r"\1<REDACTED>\2",
    ),
)
_SECRET_KEY_RE = re.compile(
    r"(?i)([\"']?(?:token|secret|password|passwd|api[_-]?key|"
    r"access[_-]?token|refresh[_-]?token|client[_-]?secret|bot[_-]?token)"
    r"[\"']?\s*[:=]\s*)([\"']?)([^\s\"',}]+)"
)


def _redact_secrets(text):
    """Redige tokens/segredos em saídas de erro externas antes de copiá-las."""
    result = str(text or "")
    for pattern, replacement in _SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    result = _SECRET_KEY_RE.sub(
        lambda match: match.group(1) + match.group(2) + "<REDACTED>",
        result,
    )
    return result


def _markdown_blocks(text):
    blocks = []
    current = []
    fence = None

    def flush():
        nonlocal current
        if current:
            blocks.append(" ".join(current))
            current = []

    for raw in str(text or "").splitlines():
        line = raw.strip()
        fence_match = re.match(r"^(`{3,}|~{3,})", line)
        if fence_match:
            flush()
            fence = None if fence else fence_match.group(1)
            continue
        if fence:
            continue
        if not line or re.match(r"^#{1,6}\s+", line):
            flush()
            continue
        if re.match(r"^(?:[-*+]|\d+[.)])\s+", line):
            flush()
            blocks.append(line)
            continue
        if line.startswith((">", "|")):
            flush()
            blocks.append(line.lstrip("> ").strip())
            continue
        current.append(line)
    flush()
    return blocks


def _sentence_around(text, start, end):
    boundaries = list(re.finditer(r"[.!?](?=\s|$)", text))
    begin = 0
    for item in boundaries:
        if item.end() <= start:
            begin = item.end()
        else:
            break
    finish = len(text)
    for item in boundaries:
        if item.start() >= end:
            finish = item.end()
            break
    return text[begin:finish].strip()


def _detect_divergence_rule(repo, docs):
    candidates = []
    for key in ("agent_rules", "spec", "quality", "development"):
        raw = str((docs or {}).get(key) or "").strip()
        if raw:
            rel = re.split(r"[\s,]", raw, maxsplit=1)[0]
            if rel and rel not in candidates:
                candidates.append(rel)
    for rel in _repo_markdown_paths(repo, docs):
        if rel not in candidates:
            candidates.append(rel)
    for rel in candidates:
        text = _read_text_limited(repo / rel)
        for block in _markdown_blocks(text):
            normalized = re.sub(r"\s+", " ", block).strip()
            if not normalized:
                continue
            for match in _DIVERGENCE_TERM_RE.finditer(normalized):
                sentence = _sentence_around(normalized, match.start(), match.end())
                if not _DIVERGENCE_WIN_RE.search(sentence):
                    continue
                sentence = re.sub(
                    r"^(?:[-*+]|\d+[.)])\s+", "", sentence
                ).strip()
                return {"found": True, "text": sentence, "source": rel}
    return {"found": False, "text": DEFAULT_DIVERGENCE_RULE, "source": "default"}


def _repo_markdown_paths(repo, docs=None):
    found = []
    for name in (
        "AGENTS.md", "CLAUDE.md", "README.md", "SPEC.md", "ARCHITECTURE.md",
        "ARQUITETURA.md", "DEVELOPMENT.md", "DESENVOLVIMENTO.md", "QUALITY.md",
        "QUALIDADE.md",
    ):
        if (repo / name).is_file() and name not in found:
            found.append(name)
    docs_dir = repo / "docs"
    if docs_dir.is_dir():
        try:
            for path in sorted(docs_dir.iterdir(), key=lambda item: item.name):
                if path.is_file() and path.suffix.lower() == ".md":
                    rel = f"docs/{path.name}"
                    if rel not in found:
                        found.append(rel)
        except OSError:
            pass
    if isinstance(docs, dict):
        for key in ("agent_rules", "spec", "architecture", "development", "quality"):
            raw = str(docs.get(key) or "").strip()
            if raw:
                rel = re.split(r"[\s,]", raw, maxsplit=1)[0]
                if rel and rel not in found and (repo / rel).is_file():
                    found.append(rel)
    return found


def _detect_platforms(repo, stacks):
    xcode_files = False
    try:
        xcode_files = any(
            path.suffix.lower() in (".xcodeproj", ".xcworkspace")
            for path in repo.iterdir()
        )
    except OSError:
        pass
    ios = (
        "xcodegen" in stacks
        or any((repo / name).is_file() for name in ("project.yml", "project.yaml", "Package.swift"))
        or xcode_files
    )
    android = (
        "gradle" in stacks
        or (repo / "android").is_dir()
        or any(
            (repo / name).exists()
            for name in (
                "build.gradle", "build.gradle.kts", "settings.gradle",
                "settings.gradle.kts", "gradlew",
            )
        )
        or (repo / "android" / "AndroidManifest.xml").is_file()
    )
    web = (
        (repo / "package.json").is_file()
        or (repo / "pyproject.toml").is_file()
        or any(
            (repo / name).is_file()
            for name in (
                "index.html", "vite.config.js", "vite.config.ts", "next.config.js",
                "tsconfig.json",
            )
        )
    )
    detected_count = sum(1 for flag in (ios, android, web) if flag)
    if detected_count > 1:
        kind = "mista"
    elif ios:
        kind = "ios"
    elif android:
        kind = "android"
    elif web:
        kind = "web"
    else:
        kind = "desconhecida"
    names = [name for name, flag in (("ios", ios), ("android", android), ("web", web)) if flag]
    return {"ios": ios, "android": android, "web": web, "kind": kind, "names": names}


def _detect_guardrails(repo, docs):
    heading_re = re.compile(r"^\s*#{1,6}\s+(.*)$")
    bullet_re = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
    wanted = re.compile(
        r"guardrail|regras?\s+(?:inegoci|obrigat|de\s+qualidade)|non-negotiable",
        re.IGNORECASE,
    )
    for rel in _repo_markdown_paths(repo, docs):
        text = _read_text_limited(repo / rel)
        lines = text.splitlines()
        for index, line in enumerate(lines):
            match = heading_re.match(line)
            if not match or not wanted.search(match.group(1)):
                continue
            checks = []
            for sub in lines[index + 1:]:
                if heading_re.match(sub):
                    break
                bullet = bullet_re.match(sub)
                if not bullet:
                    continue
                value = bullet.group(1).strip()
                if value and len(value) <= 300:
                    checks.append(value)
                if len(checks) >= 10:
                    break
            if checks:
                return {"found": True, "source": rel, "reviewer_checks": checks}
    fallback = str(
        (docs or {}).get("agent_rules")
        or (docs or {}).get("quality")
        or (docs or {}).get("spec")
        or ""
    ).strip()
    if fallback:
        fallback = re.split(r"[\s,]", fallback, maxsplit=1)[0]
    return {"found": False, "source": fallback, "reviewer_checks": []}


def _detect_git_flow(repo, docs, proposal_dict):
    is_git = _is_git_repo(repo)
    main_branch, main_certain, source = _detect_main_branch(repo) if is_git else ("main", False, "sem git")
    origin_head = None
    if is_git:
        proc = _git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
        if proc is not None and proc.returncode == 0:
            value = (proc.stdout or "").strip()
            if value:
                origin_head = value
    documented = []
    keyword = re.compile(
        r"\b(worktree|pull request|\bPR\b|merge|Co-Authored-By|git\s+flow|"
        r"fluxo\s+de\s+git|branch)\b",
        re.IGNORECASE,
    )
    for rel in _repo_markdown_paths(repo, docs)[:12]:
        if keyword.search(_read_text_limited(repo / rel)):
            documented.append(rel)
    branches = proposal_dict.get("branches") if isinstance(proposal_dict, dict) else {}
    patterns = []
    if isinstance(branches, dict):
        for kind in ("story", "bug", "task", "spike", "docs"):
            value = branches.get(kind)
            if isinstance(value, str):
                patterns.append(value)
    return {
        "is_git": is_git,
        "main_branch": main_branch,
        "origin_head": origin_head,
        "main_branch_confident": main_certain,
        "main_branch_source": source,
        "branch_patterns": patterns,
        "documented_in": documented,
        "has_git_flow_doc": bool(documented),
    }


def _detect_repo(repo):
    proposal_text, base_detected, init_items = build_init(repo)
    proposal_dict = tomllib.loads(proposal_text) if proposal_text else {}
    stacks = _detect_stack(repo)
    parser, parser_found = _detect_queue(repo)
    docs = _detect_docs(repo)
    ci = _detect_ci(repo)
    platforms = _detect_platforms(repo, stacks)
    divergence = _detect_divergence_rule(repo, docs)
    guardrails = _detect_guardrails(repo, docs)
    git_flow = _detect_git_flow(repo, docs, proposal_dict)
    verify_prop = proposal_dict.get("verify") or {}
    queue_sources = {
        "STORIES.md": (repo / "STORIES.md").is_file(),
        "BUG_REPORTS.md": (repo / "BUG_REPORTS.md").is_file(),
        "docs/product/backlog": (repo / "docs" / "product" / "backlog").is_dir(),
        "docs/execution": (repo / "docs" / "execution").is_dir(),
        "docs/execution/plan.md": (repo / "docs" / "execution" / "plan.md").is_file(),
        "docs/execution/units": (repo / "docs" / "execution" / "units").is_dir(),
    }
    docs_view = {key: docs.get(key) for key in (
        "agent_rules", "spec", "spec_read_protocol", "canonical",
        "quality_reuse_rule", "architecture", "development", "quality",
        "stories", "bugs", "run_context", "reasons",
    )}
    docs_view["divergence_rule"] = divergence
    docs_view["guardrails"] = guardrails
    detected = {
        "stack": stacks,
        "platforms": platforms,
        "queue": {
            "parser": parser,
            "found": parser_found,
            "on_done_suggested": ON_DONE_BY_PARSER.get(parser, ""),
            "sources": queue_sources,
        },
        "verify": {
            "bootstrap": verify_prop.get("bootstrap", []),
            "build": verify_prop.get("build", ""),
            "focused": verify_prop.get("focused", ""),
            "full": verify_prop.get("full", ""),
            "docs_checks": verify_prop.get("docs_checks", []),
            "map": verify_prop.get("map", {}),
            "source": stacks,
        },
        "docs": docs_view,
        "ci": {"dir": ".github/workflows", "workflows": ci},
        "git": git_flow,
        "code_dirs": base_detected.get("code_dirs", {}),
    }
    return {
        "proposal_text": proposal_text,
        "proposal_dict": proposal_dict,
        "detected": detected,
        "init_items": init_items,
        "docs": docs,
        "stacks": stacks,
        "parser": parser,
        "parser_found": parser_found,
        "platforms": platforms,
        "divergence": divergence,
        "guardrails": guardrails,
        "git_flow": git_flow,
    }


# ---------------------------------------------------------------- perguntas


def _get_dotted(data, dotted):
    current = data
    for part in str(dotted).split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _question(
    ident, text, options, recommendation, field, fields, reason,
    *, current=None, allow_custom=False,
):
    return {
        "id": ident,
        "text": text,
        "options": options,
        "recommendation": recommendation,
        "field": field,
        "fields": list(fields),
        "reason": reason,
        "allow_custom": bool(allow_custom),
        "current": current,
    }


def _review_mode_in_use(raw_dict):
    """Modo de code review em uso no adaptador: `{value, source, valid}`."""
    raw = _get_dotted(raw_dict, "delivery.review_mode")
    if raw is None:
        return {"value": sk_config.DEFAULT_DELIVERY_REVIEW_MODE, "source": "default", "valid": True}
    return {"value": raw, "source": "adapter", "valid": raw in REVIEW_MODES}


def _review_mode_info(raw_dict):
    """Tipo de code review em uso e opções: informação, nunca pergunta (D23)."""
    in_use = _review_mode_in_use(raw_dict)
    options = [
        {"value": value, "name": name, "label": label, "in_use": value == in_use["value"]}
        for value, name, label in REVIEW_MODE_OPTIONS
    ]
    if in_use["valid"]:
        origin = (
            "definido em .skipper.toml" if in_use["source"] == "adapter"
            else "padrão do Skipper; .skipper.toml não define"
        )
        current = next(option for option in options if option["in_use"])
        message = (
            f"Tipo de code review em uso: {current['value']} ({current['name']}; {origin}). "
            f"Como funciona: {current['label']}. Se quiser mudar, é só pedir."
        )
    else:
        message = (
            f"O tipo de code review em .skipper.toml é inválido ({in_use['value']!r}). "
            "Peça a troca para uma das opções."
        )
    return {**in_use, "options": options, "message": message}


def _agents_info(harness, raw_dict):
    """Tabela de agentes que o run usará (global + `[agents]` do repo): informação (D23)."""
    import sk_profiles

    table = sk_profiles.load_table()
    raw_agents = _get_dotted(raw_dict, "agents")
    rows, errors = [], []
    for name in [harness] if harness else list(sk_profiles.HARNESSES):
        source_config = {"agents": raw_agents}
        try:
            profile = sk_profiles.resolve(name, source_config)
            overrides = sk_profiles.normalize_overrides(raw_agents, table).get(name, {})
        except sk_profiles.ProfileError as exc:
            errors.append(str(exc))
            profile, overrides = sk_profiles.resolve(name), {}
        for key, spec in profile["roles"].items():
            level = "complexo" if key.endswith("_risk") else "normal"
            role = key.removesuffix("_risk")
            rows.append({
                "harness": name,
                "level": level,
                "role": role,
                "model": spec["model"],
                "effort": spec["effort"],
                "runner": spec.get("runner"),
                "source": "adapter" if role in overrides.get(level, {}) else "table",
            })
    return {
        "harness": harness,
        "rows": rows,
        "errors": errors,
        "message": (
            "Esta é a tabela de agentes que será usada. "
            "Se quiser algum ajuste no padrão, é só pedir aqui mesmo."
        ),
        "versions_note": (
            "As versões são o mínimo: cada run novo usa a mais recente da mesma linha."
        ),
    }


def _build_question(ident, repo, bundle, base_dict, raw_dict=None):
    detected = bundle["detected"]
    proposal = bundle["proposal_dict"] or {}
    current_source = base_dict if isinstance(base_dict, dict) else proposal
    if raw_dict is not None and isinstance(raw_dict, dict):
        current_source = raw_dict
    parser = detected["queue"]["parser"]
    if parser not in PARSERS:
        raw_parser = _get_dotted(current_source, "queue.parser")
        if isinstance(raw_parser, str) and raw_parser.strip() in PARSERS:
            parser = raw_parser.strip()
    platforms = detected["platforms"]
    git_det = detected["git"]
    main_branch = str(_get_dotted(current_source, "project.main_branch") or git_det["main_branch"] or "main")
    project_name = str(
        _get_dotted(current_source, "project.name")
        or _title_from_slug(_slugify(repo.name))
    )
    project_id = str(
        _get_dotted(current_source, "project.id")
        or _slugify(repo.name)
    )

    if ident == "queue":
        candidates = list(detected["queue"]["found"] or [])
        if parser in PARSERS and parser not in candidates:
            candidates.insert(0, parser)
        if not candidates:
            candidates = list(PARSERS)
        options = []
        descriptions = {
            "stories_md": "STORIES.md + BUG_REPORTS.md (+ SPEC.md)",
            "backlog_dir": "docs/product/backlog",
            "cc_plan": "docs/execution (plan/units/spikes)",
            "plan_table": "tabela de unidades dentro de um plano Markdown",
        }
        plans = _detect_plan_tables(repo)
        existing = None
        if _get_dotted(raw_dict, "queue.parser") == "plan_table":
            raw_options = _get_dotted(raw_dict, "queue.options")
            existing = raw_options if isinstance(raw_options, dict) else {}
        # O plano já configurado vem primeiro, mesmo que a detecção não o encontre.
        names = list(dict.fromkeys(filter(None, [_configured_plan(repo, existing), *plans])))
        for name in candidates:
            strategy = ON_DONE_BY_PARSER[name]
            if name == "plan_table" and names:
                for plan in names:
                    detail = _plan_table_mapping(repo, plan, existing, plans)[1]
                    options.append({
                        "value": f"{name}:{strategy}" + (f":{plan}" if len(names) > 1 else ""),
                        "label": f"{name} ({plan}: {detail}); on_done={strategy}",
                    })
                continue
            options.append({
                "value": f"{name}:{strategy}",
                "label": f"{name} ({descriptions[name]}); on_done={strategy}",
            })
        rec = next(
            (item["value"] for item in options if item["value"].split(":")[0] == parser),
            options[0]["value"],
        )
        reason = (
            "mais de um formato de fila detectado; confirme parser e estratégia on_done"
            if len(detected["queue"]["found"]) > 1
            else (
                "nenhum formato de fila detectado; escolha o formato e a estratégia on_done"
                if not detected["queue"]["found"]
                else "parser detectado, mas on_done é política do projeto e precisa de confirmação"
            )
        )
        if current_source is not proposal and _get_dotted(current_source, "queue.parser"):
            reason = "queue.parser/on_done inválido ou ausente no adaptador"
        return _question(
            "queue",
            "Qual é a fonte da fila (arquivo/formato) e a estratégia queue.on_done?",
            options, rec, "queue.parser",
            ["queue.parser", "queue.options", "queue.on_done", "queue.ref"],
            reason,
            current=_get_dotted(current_source, "queue.parser"),
            allow_custom=True,
        )

    if ident == "platforms":
        options = [
            {
                "value": "standard",
                "label": "Somente entrega standard (sem android_candidate)",
            },
            {
                "value": "android_candidate",
                "label": "Android usa android_candidate; demais plataformas standard",
            },
            {
                "value": "custom",
                "label": "Informar mapa delivery.by_platform, plataformas e comandos Android",
            },
        ]
        rec = "android_candidate" if platforms["android"] else "standard"
        if not platforms["android"] and platforms["kind"] in ("mista", "desconhecida"):
            reason = "plataformas detectadas de forma ambígua; confirme as plataformas"
        elif platforms["android"]:
            reason = (
                "Android detectado; a entrega android_candidate e os comandos "
                "delivery.android não são dedutíveis"
            )
        else:
            reason = "plataformas/entrega precisam de confirmação"
        return _question(
            "platforms",
            "Quais plataformas o repositório entrega e há entrega android_candidate?",
            options, rec, "delivery.by_platform",
            [
                "delivery.by_platform", "delivery.android",
                "queue.options.platforms", "queue.options.default_platform",
            ],
            reason,
            current=_get_dotted(current_source, "delivery.by_platform"),
            allow_custom=True,
        )

    if ident == "verify":
        verify = detected["verify"]
        summary = "; ".join([
            f"bootstrap={verify.get('bootstrap') or '[]'}",
            f"build={verify.get('build') or '<vazio>'}",
            f"focused={verify.get('focused') or '<vazio>'}",
            f"full={verify.get('full') or '<vazio>'}",
        ])
        options = [
            {"value": "detected", "label": f"Usar comandos detectados ({summary})"},
            {"value": "custom", "label": "Informar comandos por nível em objeto (bootstrap/build/focused/full/gate/map)"},
        ]
        complete = bool(
            verify.get("build") and verify.get("focused") and verify.get("full")
        )
        rec = "detected" if complete else "custom"
        reason = (
            "comandos heurísticos/múltiplas stacks: confirme os comandos por nível"
            if complete
            else "comandos de build/teste ausentes na detecção"
        )
        return _question(
            "verify",
            "Quais são os comandos de verificação por nível (rápido, completo e gate)?",
            options, rec, "verify.focused",
            [
                "verify.bootstrap", "verify.build", "verify.focused",
                "verify.full", "verify.docs_checks", "verify.map",
                "verify.full_when", "verify.focused_join", "verify.unmapped",
            ],
            reason,
            current=_get_dotted(current_source, "verify.focused"),
            allow_custom=True,
        )

    if ident == "docs":
        docs = detected["docs"]
        guardrails = docs["guardrails"]
        divergence = docs["divergence_rule"]
        found_docs = ", ".join(
            item for item in (
                docs.get("agent_rules"), docs.get("spec"),
                *(docs.get("canonical") or []),
            ) if item
        ) or "<nenhum>"
        options = [
            {
                "value": "detected",
                "label": f"Usar docs detectados ({found_docs}) e guardrails de "
                         f"{guardrails.get('source') or '<fonte>'}"
                         f" ({len(guardrails.get('reviewer_checks') or [])} checagem(ns))",
            },
            {
                "value": "custom",
                "label": "Informar documentos, regra de divergência e guardrails em objeto",
            },
        ]
        detected_ok = bool(
            docs.get("agent_rules")
            and docs.get("spec")
            and docs.get("canonical")
            and guardrails.get("source")
            and guardrails.get("reviewer_checks")
        )
        rec = "detected" if detected_ok else "custom"
        reason = (
            "confirme os docs canônicos, a regra de divergência e os guardrails não vazios"
            if detected_ok
            else "documentos/guardrails obrigatórios ausentes ou não detectados"
        )
        return _question(
            "docs",
            "Quais documentos o agente deve ler, qual a regra de divergência "
            "(docs.spec_read_protocol) e quais guardrails/checagens do revisor?",
            options, rec, "docs.canonical",
            [
                "docs.agent_rules", "docs.spec", "docs.spec_read_protocol",
                "docs.canonical", "docs.quality_reuse_rule", "docs.architecture",
                "docs.development", "docs.quality", "docs.stories", "docs.bugs",
                "docs.run_context", "guardrails.source", "guardrails.reviewer_checks",
            ],
            reason,
            current=_get_dotted(current_source, "docs.canonical"),
            allow_custom=True,
        )

    if ident == "delivery":
        options = [
            {"value": "auto_merge", "label": "Merge automático quando PR/CI verde"},
            {"value": "qa", "label": "QA do autor antes do merge (sem merge automático)"},
            {"value": "ok_only", "label": "Merge só com OK explícito do autor"},
        ]
        return _question(
            "delivery",
            "Como a entrega deve fechar: merge automático, QA do autor ou merge só com OK?",
            options, "auto_merge", "delivery.auto_merge",
            [
                "delivery.auto_merge", "delivery.merge", "delivery.merge_label",
                "delivery.ci", "delivery.ci_timeout_min", "delivery.review_budget",
                "delivery.review_extra_with_author", "delivery.review_mode",
                "delivery.review_hard_cap", "delivery.review_total_cap",
            ],
            "política de entrega não é dedutível do repositório",
            current=_get_dotted(current_source, "delivery.auto_merge"),
        )

    if ident == "risk":
        options = [
            {
                "value": "parser-markers",
                "label": "Rótulos do parser ([Opus]/[fundação] da spec §16; stories_md)",
            },
            {
                "value": "pre_voo",
                "label": "Orquestrador classifica a unidade como complexa no pré-voo",
            },
        ]
        rec = "parser-markers" if parser == "stories_md" else "pre_voo"
        return _question(
            "risk",
            "Quais rótulos/estratégia marcam uma unidade complexa ou de risco?",
            options, rec, "risk.seed",
            ["risk.levels", "risk.seed", "risk.complexo_when"],
            "estratégia de complexidade/risco precisa ser confirmada",
            current=_get_dotted(current_source, "risk.seed"),
            allow_custom=True,
        )

    if ident == "commit_trailer":
        template = _get_dotted(current_source, "commit.trailer_template")
        if not isinstance(template, str) or "{model}" not in template:
            template = DEFAULT_TRAILER
        options = [
            {"value": template, "label": f"Manter o trailer: {template}"},
        ]
        recommended = template
        reason = "idioma e trailer do projeto precisam ser confirmados"
        portable = _portable_trailer(template)
        if portable != template:
            recommended = portable
            options.insert(0, {
                "value": portable,
                "label": f"E-mail conforme quem commita: {portable}",
            })
            reason = (
                "e-mail ou nome de harness fixo atribui errado o commit dos outros; "
                "{email} usa o do runtime que commitou"
            )
        return _question(
            "commit_trailer",
            "Qual é o trailer de commit (com {model}) e o idioma dos commits?",
            options, recommended, "commit.trailer_template",
            ["commit.lang", "commit.trailer_template"],
            reason,
            current=_get_dotted(current_source, "commit.trailer_template"),
            allow_custom=True,
        )

    if ident == "notifications":
        options = [
            {"value": "default", "label": "Usar configuração global do notify.sh (Telegram se configurado)"},
            {"value": "telegram", "label": "Telegram com tópico/chat informado (informe o chat em objeto)"},
            {"value": "off", "label": "Sem notificações do projeto (notify.events = [])"},
        ]
        return _question(
            "notifications",
            "O projeto usa Telegram/notificações? Qual chat/tópico?",
            options, "default", "notify.events",
            ["notify.project_label", "notify.telegram_thread_id", "notify.events"],
            "notificação/chat é escolha do autor",
            current=_get_dotted(current_source, "notify.events"),
            allow_custom=True,
        )

    if ident == "paths":
        options = [
            {
                "value": "default",
                "label": "Usar padrões sugeridos (state_root em ~/Library/Developer/skipper/runs/<id>; worktree em {repo_parent}/{repo}-worktrees/{run_id})",
            },
            {"value": "custom", "label": "Informar state_root/worktree_root/legacy_state_roots em objeto"},
        ]
        return _question(
            "paths",
            "Quais caminhos de worktrees e de estado persistido do run?",
            options, "default", "paths.worktree_root",
            ["paths.state_root", "paths.worktree_root", "paths.legacy_state_roots"],
            "caminhos podem seguir o padrão sugerido ou ser personalizados",
            current=_get_dotted(current_source, "paths.worktree_root"),
            allow_custom=True,
        )

    if ident == "git_flow":
        detected_main = git_det["main_branch"] or "main"
        candidates = []
        for name in (detected_main, main_branch, "main", "master"):
            if name and name not in candidates:
                candidates.append(name)
        options = [
            {
                "value": name,
                "label": f"Branch principal {name} (fluxo documentado em "
                         f"{', '.join(git_det['documented_in'][:3]) or 'nenhum doc'})",
            }
            for name in candidates
        ]
        options.append({"value": "custom", "label": "Informar branch principal e padrões de branch em objeto"})
        rec = detected_main if git_det["main_branch_confident"] else main_branch
        reason = (
            "origin/HEAD ausente ou divergente: branch principal e padrões de branch a confirmar"
            if not git_det["main_branch_confident"]
            else "branch principal/padrões de branch inválidos ou mudaram"
        )
        return _question(
            "git_flow",
            "Qual é a branch principal e os padrões de branch do repositório?",
            options, rec, "project.main_branch",
            ["project.main_branch", "branches.story", "branches.bug", "branches.task",
             "branches.spike", "branches.docs"],
            reason,
            current=main_branch,
            allow_custom=True,
        )

    if ident == "project":
        options = [
            {
                "value": "detected",
                "label": f"Usar project.id={_slugify(repo.name)!r} e "
                         f"project.name={_title_from_slug(_slugify(repo.name))!r}",
            },
            {"value": "custom", "label": "Informar project.id/name/main_branch em objeto"},
        ]
        return _question(
            "project",
            "Qual é o project.id, project.name e a branch principal do adaptador?",
            options, "detected", "project.id",
            ["project.id", "project.name", "project.main_branch"],
            "bloco [project] ausente ou inválido no adaptador",
            current=_get_dotted(current_source, "project.id"),
            allow_custom=True,
        )

    return None


def _risk_raw_issue(value):
    if value is None:
        return False
    if not isinstance(value, dict):
        return True
    seed = value.get("seed")
    if seed is not None and seed not in ("parser-markers", "pre_voo"):
        return True
    levels = value.get("levels")
    if levels is not None and (
        not isinstance(levels, list)
        or not levels
        or not all(isinstance(item, str) and item.strip() for item in levels)
    ):
        return True
    complexo_when = value.get("complexo_when")
    if complexo_when is not None and (
        not isinstance(complexo_when, list)
        or not all(isinstance(item, str) and item.strip() for item in complexo_when)
    ):
        return True
    return False


def _validate_handoff_fields(repo, config):
    import sk_handoff

    roles = [
        "implementer", "implementer_bug", "reviewer", "reviewer_round", "fixer",
        "arbiter_triage", "arbiter_criteria", "arbiter_briefing", "pr_body",
        "run_report",
    ]
    if _has_android_candidate(config):
        roles.append("final_review")
    missing = set()
    for role in roles:
        try:
            sk_handoff.render_handoff(config, role, repo=repo)
        except sk_handoff.HandoffError as exc:
            message = str(exc)
            marker = "chaves obrigatórias ausentes/vazias:"
            if marker in message:
                tail = message.split(marker, 1)[1]
                for part in tail.split(","):
                    key = part.strip().split(" ", 1)[0]
                    if re.fullmatch(r"[A-Za-z0-9_.\[\]-]+", key):
                        missing.add(key)
            else:
                missing.add("handoff:" + message[:120])
    return sorted(missing)


def _needed_from_error(message):
    needed = set()
    low = str(message).lower()
    if "queue.options.platforms" in low:
        needed.add("platforms")
    if "delivery.by_platform" in low or "delivery.android" in low:
        needed.add("platforms")
    cleaned = (
        low.replace("queue.options.platforms", "")
        .replace("delivery.by_platform", "")
        .replace("delivery.android", "")
    )
    if "queue." in cleaned or "[queue" in cleaned or " queue " in cleaned or "queue.parser" in cleaned:
        needed.add("queue")
    if "verify." in cleaned or "[verify" in cleaned:
        needed.add("verify")
    if (
        "docs." in cleaned
        or "guardrails." in cleaned
        or "[docs" in cleaned
        or "[guardrails" in cleaned
    ):
        needed.add("docs")
    if "commit." in cleaned or "[commit" in cleaned:
        needed.add("commit_trailer")
    # review_mode e [agents] inválidos aparecem nos itens do check, sem pergunta (D23).
    cleaned = cleaned.replace("delivery.review_mode", "")
    if "delivery." in cleaned or "[delivery" in cleaned:
        needed.add("delivery")
    if "notify." in cleaned or "[notify" in cleaned:
        needed.add("notifications")
    if "paths." in cleaned or "[paths" in cleaned:
        needed.add("paths")
    if "branches." in cleaned or "[branches" in cleaned or "project.main_branch" in cleaned:
        needed.add("git_flow")
    cleaned_project = cleaned.replace("project.main_branch", "")
    if "project." in cleaned_project or "[project" in cleaned_project:
        needed.add("project")
    if "risk" in cleaned and "risco" not in cleaned:
        needed.add("risk")
    return needed


def _questions_for_configured(repo, bundle, raw_text, raw_dict, config, check_items, config_error):
    needed = set()
    for item in check_items:
        if item.get("status") != "fail":
            continue
        ident = item.get("id")
        if ident == "queue":
            needed.add("queue")
            message = str(item.get("message") or "").lower()
            if "platforms" in message or "queue.options" in message:
                if "platforms" in message:
                    needed.add("platforms")
        elif ident == "paths":
            needed.add("docs")
        elif ident == "guardrails":
            needed.add("docs")
        elif ident == "branches":
            needed.add("git_flow")
        elif ident == "verify_commands":
            needed.add("verify")
        elif ident == "handoff_golden":
            if config is not None:
                missing = _validate_handoff_fields(repo, config)
                for key in missing:
                    if key.startswith(("docs.", "guardrails.")):
                        needed.add("docs")
                    elif key.startswith("verify."):
                        needed.add("verify")
                    elif key.startswith("commit."):
                        needed.add("commit_trailer")
                    elif key.startswith("branches."):
                        needed.add("git_flow")
                    elif key.startswith("delivery.android.") or key.startswith("delivery.by_platform"):
                        needed.add("platforms")
                    elif key.startswith("delivery."):
                        needed.add("delivery")
                    elif key.startswith("project.main_branch"):
                        needed.add("git_flow")
                    elif key.startswith("project."):
                        needed.add("project")
                    elif key.startswith("queue."):
                        needed.add("queue")
                    elif key.startswith("notify."):
                        needed.add("notifications")
                    elif key.startswith("paths."):
                        needed.add("paths")
                    elif key.startswith("risk"):
                        needed.add("risk")
                    elif key.startswith("handoff:"):
                        message = str(item.get("message") or "")
                        if "trailer" in message:
                            needed.add("commit_trailer")
                        elif "docs" in message or "guardrail" in message:
                            needed.add("docs")
                        elif "verify" in message:
                            needed.add("verify")
        elif ident == "adapter":
            needed |= _needed_from_error(item.get("message") or "")
    if config_error:
        needed |= _needed_from_error(config_error)
    if isinstance(raw_dict, dict):
        if "risk" in raw_dict and _risk_raw_issue(raw_dict.get("risk")):
            needed.add("risk")
        if config is not None:
            try:
                sk_config.worktrees_base(config, repo, "doctor-preview")
            except sk_config.ConfigError:
                needed.add("paths")
            git_det = bundle["detected"]["git"]
            origin_head = git_det.get("origin_head")
            if origin_head:
                branch = (
                    origin_head[len("origin/"):]
                    if origin_head.startswith("origin/")
                    else origin_head
                )
                configured_main = str(
                    (config.get("project") or {}).get("main_branch") or "main"
                )
                if branch and configured_main != branch:
                    needed.add("git_flow")
            if "docs" in raw_dict and not isinstance(raw_dict.get("docs"), dict):
                needed.add("docs")
            if "queue" in raw_dict and not isinstance(raw_dict.get("queue"), dict):
                needed.add("queue")
            if "notify" in raw_dict and not isinstance(raw_dict.get("notify"), dict):
                needed.add("notifications")
            if "paths" in raw_dict and not isinstance(raw_dict.get("paths"), dict):
                needed.add("paths")
            if "delivery" in raw_dict and not isinstance(raw_dict.get("delivery"), dict):
                needed.add("delivery")
    order = {ident: index for index, ident in enumerate(QUESTION_ORDER)}
    questions = []
    for ident in sorted(needed, key=lambda value: order.get(value, 99)):
        question = _build_question(ident, repo, bundle, raw_dict or bundle["proposal_dict"], raw_dict)
        if question:
            questions.append(question)
    return questions


def _questions_for_new(repo, bundle):
    detected = bundle["detected"]
    parser = detected["queue"]["parser"]
    platforms = detected["platforms"]
    proposal_text = bundle["proposal_text"]
    proposal_dict = bundle["proposal_dict"]
    include = ["queue", "docs", "delivery", "risk", "commit_trailer", "notifications", "paths"]
    if (
        platforms["android"]
        or platforms["kind"] in ("mista", "desconhecida")
        or parser == "stories_md"
    ):
        include.append("platforms")
    verify = detected["verify"]
    verify_uncertain = (
        not (verify.get("build") and verify.get("focused") and verify.get("full"))
        or len(detected["stack"]) > 1
        or any(
            "# CONFIRMAR" in line
            for line in proposal_text.splitlines()
            if line.lstrip().startswith(("bootstrap", "build", "focused", "full"))
            and "=" in line
        )
    )
    if verify_uncertain:
        include.append("verify")
    if not detected["git"]["main_branch_confident"]:
        include.append("git_flow")
    questions = []
    for ident in QUESTION_ORDER:
        if ident not in include:
            continue
        question = _build_question(ident, repo, bundle, proposal_dict, None)
        if question:
            questions.append(question)
    return questions


# ---------------------------------------------------------------- apply


class InputError(ValueError):
    """Erro de uso/entrada do plan/apply (saída 2)."""


def _answers_mapping(payload):
    if not isinstance(payload, dict):
        raise InputError("ANSWERS.json deve ser um objeto JSON")
    if "answers" in payload:
        extra = set(payload) - {"answers", "schema"}
        if extra:
            raise InputError(
                "ANSWERS.json tem chave(s) desconhecida(s): " + ", ".join(sorted(extra))
            )
        if "schema" in payload and payload["schema"] != DOCTOR_SCHEMA:
            raise InputError("ANSWERS.json com schema inválido (esperado 1)")
        answers = payload["answers"]
        if not isinstance(answers, dict):
            raise InputError("ANSWERS.json.answers deve ser um objeto {id: resposta}")
        return answers
    return payload


def _load_answers(path):
    try:
        text = Path(path).expanduser().read_text(encoding="utf-8")
    except OSError as exc:
        raise InputError(f"não foi possível ler ANSWERS.json: {exc}") from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise InputError(f"ANSWERS.json não é JSON válido: {exc}") from exc
    return _answers_mapping(payload)


def _queue_default_options(parser, repo, bundle):
    docs = bundle["docs"]
    if parser == "stories_md":
        return {
            "stories_file": "STORIES.md",
            "bugs_file": "BUG_REPORTS.md",
            "spec_file": docs.get("spec") or "SPEC.md",
            "phase_section": "16",
            "default_platform": "ios",
            "platforms": ["ios", "android"],
            "include_phase_bugs": True,
        }
    if parser == "backlog_dir":
        return {"root": "docs/product/backlog"}
    if parser == "cc_plan":
        prefix, _ = _detect_cc_prefix(repo)
        return {
            "execution_dir": "docs/execution",
            "plan_file": "docs/execution/plan.md",
            "units_dir": "docs/execution/units",
            "spikes_dir": "docs/execution/spikes",
            "id_prefix": prefix,
            "order_policy": "plan-order-v1",
        }
    if parser == "plan_table":
        plans = _detect_plan_tables(repo)
        if len(plans) != 1:
            return {}
        [(plan_file, suggestion)] = plans.items()
        return {"plan_file": plan_file, **suggestion["options"]}
    raise InputError(f"parser desconhecido: {parser!r}")


def _require_object(ident, value):
    if not isinstance(value, dict):
        raise InputError(f"resposta de {ident} deve ser um objeto")
    return value


def _check_object_keys(ident, value, allowed):
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise InputError(
            f"resposta de {ident} tem chave(s) desconhecida(s): " + ", ".join(unknown)
        )


def _as_string_list(value, label):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise InputError(f"{label} deve ser texto ou lista de textos")
    return list(value)


def _apply_answer(ident, answer, text, repo, bundle, base_dict, base_text, configured):
    """Aplica uma resposta; devolve texto TOML atualizado."""
    proposal = bundle["proposal_dict"] or {}
    detected = bundle["detected"]
    current = base_dict if isinstance(base_dict, dict) else {}
    parser_current = _get_dotted(current, "queue.parser")
    if not isinstance(parser_current, str) or not parser_current.strip():
        parser_current = detected["queue"]["parser"]
    if parser_current not in PARSERS:
        parser_current = None

    if ident == "queue":
        chosen_plan = ""
        if isinstance(answer, str):
            if answer == "custom":
                raise InputError("resposta de queue 'custom' exige objeto {parser, on_done, ...}")
            if ":" in answer:
                parser, _, on_done = answer.partition(":")
            else:
                parser, on_done = answer, ""
            parser = parser.strip()
            on_done, _, chosen_plan = on_done.partition(":")
            on_done, chosen_plan = on_done.strip(), chosen_plan.strip()
            if chosen_plan and parser != "plan_table":
                raise InputError(f"queue: só plan_table aceita o arquivo do plano: {answer!r}")
            if parser not in PARSERS:
                raise InputError(f"queue: parser inválido {parser!r}")
            if not on_done:
                on_done = ON_DONE_BY_PARSER[parser]
            if on_done not in ON_DONE_STRATEGIES:
                raise InputError(f"queue: on_done inválido {on_done!r}")
            options = None
            ref = None
        elif isinstance(answer, dict):
            allowed = {
                "parser", "on_done", "options", "ref", "on_done_sections",
                "on_done_edit",
                "stories_file", "bugs_file", "spec_file", "phase_section",
                "default_platform", "platforms", "include_phase_bugs", "root",
                "execution_dir", "plan_file", "units_dir", "spikes_dir",
                "id_prefix", "order_policy",
            }
            _check_object_keys("queue", answer, allowed)
            parser = str(answer.get("parser") or parser_current or "").strip()
            if parser not in PARSERS:
                raise InputError(
                    "queue: informe parser válido (stories_md, backlog_dir, cc_plan ou plan_table)"
                )
            on_done = str(
                answer.get("on_done")
                or (
                    _get_dotted(current, "queue.on_done")
                    if parser == parser_current else ""
                )
                or ON_DONE_BY_PARSER[parser]
            ).strip()
            if on_done not in ON_DONE_STRATEGIES:
                raise InputError(f"queue: on_done inválido {on_done!r}")
            options = answer.get("options")
            if options is not None and not isinstance(options, dict):
                raise InputError("queue.options deve ser um objeto")
            ref = answer.get("ref")
            if ref is not None and (
                not isinstance(ref, str) or not ref.strip() or re.search(r"\s", ref)
            ):
                raise InputError("queue.ref deve ser texto não vazio sem espaços")
        else:
            raise InputError("resposta de queue deve ser texto ou objeto")
        existing_options = _get_dotted(current, "queue.options")
        if parser == parser_current and isinstance(existing_options, dict):
            merged_options = dict(existing_options)
        else:
            merged_options = _queue_default_options(parser, repo, bundle)
        if parser == "plan_table":
            plans = _detect_plan_tables(repo)
            wanted, overrides = chosen_plan, {}
            current_plan = (
                _configured_plan(repo, merged_options)
                if configured and parser == parser_current else ""
            )
            if isinstance(answer, dict):
                overrides = {
                    **(options or {}),
                    **{key: answer[key] for key in ("plan_file", "id_prefix") if key in answer},
                }
                wanted = overrides.get("plan_file", "")
                if not isinstance(wanted, str):
                    raise InputError("queue.options.plan_file deve ser texto")
            elif not wanted:
                wanted = current_plan or (next(iter(plans)) if len(plans) == 1 else "")
            if wanted:
                # O que o rótulo da opção mostrou é o que é gravado.
                kept = merged_options if configured and parser == parser_current else None
                merged_options = _plan_table_mapping(repo, wanted, kept, plans, overrides)[0]
        if isinstance(answer, dict):
            if isinstance(options, dict):
                merged_options.update(options)
            for key in (
                "stories_file", "bugs_file", "spec_file", "phase_section",
                "default_platform", "platforms", "include_phase_bugs", "root",
                "execution_dir", "plan_file", "units_dir", "spikes_dir",
                "id_prefix", "order_policy",
            ):
                if key in answer:
                    merged_options[key] = answer[key]
        explicit = chosen_plan or (
            isinstance(answer, dict) and ("plan_file" in answer or "plan_file" in (options or {}))
        )
        # Na primeira configuração a base é a proposta do init: o plano dela é palpite, não escolha.
        settled = configured and parser == parser_current and "plan_file" in merged_options
        if parser == "plan_table" and not explicit and not settled:
            if len(plans) > 1:
                raise InputError(
                    "queue: mais de um plano com tabela de unidades; informe plan_file: "
                    + ", ".join(plans)
                )
        import sk_queue

        try:
            module = sk_queue.load_parser(parser)
            if hasattr(module, "parser_options"):
                module.parser_options(merged_options)
        except Exception as exc:
            raise InputError(f"queue.options inválidas para {parser}: {exc}") from exc
        text = _toml_set(text, "queue.parser", parser)
        text = _toml_set(text, "queue.on_done", on_done)
        if existing_options != merged_options:
            text = _toml_replace_section(text, "queue.options", merged_options)
        if parser == "plan_table" and merged_options.get("plan_file"):
            stories = _get_dotted(current, "docs.stories")
            previous = (existing_options or {}).get("plan_file")
            if not configured or not stories or stories == previous:
                text = _toml_set(text, "docs.stories", merged_options["plan_file"])
        if isinstance(answer, dict) and "on_done_sections" in answer:
            sections = answer["on_done_sections"]
            if not isinstance(sections, dict):
                raise InputError("queue.on_done_sections deve ser um objeto")
            text = _toml_set(text, "queue.on_done_sections", sections)
        if isinstance(answer, dict) and "on_done_edit" in answer:
            edit = answer["on_done_edit"]
            if not isinstance(edit, dict) or set(edit) - {"command"}:
                raise InputError("queue.on_done_edit deve ser {command: ...}")
            text = _toml_set(text, "queue.on_done_edit", edit)
        if isinstance(answer, dict) and ref:
            text = _toml_set(text, "queue.ref", ref.strip())
        elif not isinstance(_get_dotted(current, "queue.ref"), str):
            main = str(_get_dotted(current, "project.main_branch") or "main")
            text = _toml_set(text, "queue.ref", f"origin/{main}")
        return text

    if ident == "platforms":
        by_platform = None
        platforms_list = None
        default_platform = None
        android = None
        if isinstance(answer, str):
            if answer == "standard":
                by_platform = {
                    "ios": "standard", "android": "standard",
                    "web": "standard", "": "standard",
                }
            elif answer == "android_candidate":
                by_platform = {
                    "ios": "standard", "android": "android_candidate",
                    "web": "standard", "": "standard",
                }
            elif answer == "custom":
                raise InputError("resposta de platforms 'custom' exige objeto")
            else:
                raise InputError(f"platforms: opção inválida {answer!r}")
        elif isinstance(answer, dict):
            allowed = {
                "platforms", "default_platform", "by_platform",
                "android_candidate", "android",
            }
            _check_object_keys("platforms", answer, allowed)
            if "platforms" in answer:
                platforms_list = _as_string_list(answer["platforms"], "platforms.platforms")
            if "default_platform" in answer:
                if not isinstance(answer["default_platform"], str) or not answer["default_platform"].strip():
                    raise InputError("platforms.default_platform deve ser texto não vazio")
                default_platform = answer["default_platform"].strip()
            if "by_platform" in answer:
                if not isinstance(answer["by_platform"], dict):
                    raise InputError("platforms.by_platform deve ser um objeto")
                by_platform = answer["by_platform"]
            if "android_candidate" in answer:
                if not isinstance(answer["android_candidate"], bool):
                    raise InputError("platforms.android_candidate deve ser booleano")
                if answer["android_candidate"]:
                    by_platform = {
                        "ios": "standard", "android": "android_candidate",
                        "web": "standard", "": "standard",
                    }
                elif by_platform is None:
                    by_platform = {
                        "ios": "standard", "android": "standard",
                        "web": "standard", "": "standard",
                    }
            if "android" in answer:
                if not isinstance(answer["android"], dict):
                    raise InputError("platforms.android deve ser um objeto")
                android = answer["android"]
        else:
            raise InputError("resposta de platforms deve ser texto ou objeto")
        if by_platform is not None:
            if not all(
                isinstance(key, str) and isinstance(value, str)
                for key, value in by_platform.items()
            ):
                raise InputError("delivery.by_platform deve mapear texto para texto")
            for platform_name, profile_name in by_platform.items():
                if profile_name not in DELIVERY_PROFILES:
                    raise InputError(
                        f"delivery.by_platform.{platform_name}: perfil desconhecido {profile_name!r}"
                    )
            text = _toml_set(text, "delivery.by_platform", by_platform)
        if platforms_list is not None:
            if parser_current == "stories_md" or _get_dotted(current, "queue.parser") == "stories_md":
                text = _toml_set(text, "queue.options.platforms", platforms_list)
            elif not all(item.strip() in ("ios", "android", "") for item in platforms_list):
                raise InputError("platforms.platforms contém plataforma inválida")
        if default_platform is not None:
            if parser_current == "stories_md" or _get_dotted(current, "queue.parser") == "stories_md":
                text = _toml_set(text, "queue.options.default_platform", default_platform)
        if android is not None:
            allowed_android = {
                "each_sha", "candidate", "integration", "device",
                "device_lock_script", "build", "candidate_timeout_s",
                "brief_max_tokens", "gradlew_path", "gradle_stop_timeout_s",
                "integration_branch_prefix", "integration_worktree_pattern",
            }
            _check_object_keys("platforms.android", android, allowed_android)
            for key, value in android.items():
                if key in ("each_sha", "candidate", "integration"):
                    value = _as_string_list(value, f"delivery.android.{key}")
                elif key in ("device", "device_lock_script", "build", "gradlew_path",
                             "integration_branch_prefix", "integration_worktree_pattern"):
                    if not isinstance(value, str):
                        raise InputError(f"delivery.android.{key} deve ser texto")
                elif key in ("candidate_timeout_s", "brief_max_tokens", "gradle_stop_timeout_s"):
                    if type(value) is not int or value <= 0:
                        raise InputError(f"delivery.android.{key} deve ser inteiro positivo")
                text = _toml_set(text, f"delivery.android.{key}", value)
        if by_platform is None and android is None and platforms_list is None and default_platform is None:
            raise InputError("resposta de platforms não informou nenhuma alteração")
        return text

    if ident == "verify":
        verify_prop = detected["verify"]
        updates = {}
        if isinstance(answer, str):
            if answer == "detected":
                updates = {
                    "bootstrap": list(verify_prop.get("bootstrap") or []),
                    "build": str(verify_prop.get("build") or ""),
                    "focused": str(verify_prop.get("focused") or ""),
                    "full": str(verify_prop.get("full") or ""),
                }
            elif answer == "custom":
                raise InputError("resposta de verify 'custom' exige objeto com comandos")
            else:
                raise InputError(f"verify: opção inválida {answer!r}")
        elif isinstance(answer, dict):
            allowed = {
                "bootstrap", "build", "focused", "full", "docs_checks", "gate",
                "map", "full_when", "focused_join", "unmapped",
            }
            _check_object_keys("verify", answer, allowed)
            if "bootstrap" in answer:
                updates["bootstrap"] = _as_string_list(answer["bootstrap"], "verify.bootstrap")
            for key in ("build", "focused", "full"):
                if key in answer:
                    if not isinstance(answer[key], str):
                        raise InputError(f"verify.{key} deve ser texto")
                    updates[key] = answer[key].strip()
            if "docs_checks" in answer or "gate" in answer:
                value = answer.get("docs_checks", answer.get("gate"))
                updates["docs_checks"] = _as_string_list(value, "verify.docs_checks")
            if "map" in answer:
                mapping = answer["map"]
                if not isinstance(mapping, dict) or not all(
                    isinstance(key, str) and isinstance(value, list)
                    and all(isinstance(item, str) for item in value)
                    for key, value in mapping.items()
                ):
                    raise InputError("verify.map deve ser {glob: [alvos]}")
                updates["map"] = mapping
            if "full_when" in answer:
                updates["full_when"] = _as_string_list(answer["full_when"], "verify.full_when")
            if "focused_join" in answer:
                if not isinstance(answer["focused_join"], str):
                    raise InputError("verify.focused_join deve ser texto")
                updates["focused_join"] = answer["focused_join"]
            if "unmapped" in answer:
                if answer["unmapped"] not in ("full", "none_warn"):
                    raise InputError("verify.unmapped deve ser full ou none_warn")
                updates["unmapped"] = answer["unmapped"]
        else:
            raise InputError("resposta de verify deve ser texto ou objeto")
        if not updates:
            raise InputError("resposta de verify não informou comandos")
        for key, value in updates.items():
            if key == "map":
                text = _toml_replace_section(text, "verify.map", {
                    glob: targets for glob, targets in value.items()
                })
                if not value:
                    text = _toml_replace_section(text, "verify.map", {})
            else:
                text = _toml_set(text, f"verify.{key}", value)
        return text

    if ident == "docs":
        docs_detected = detected["docs"]
        if isinstance(answer, str):
            if answer == "detected":
                proposal_docs = proposal.get("docs") or {}
                divergence = docs_detected["divergence_rule"]
                protocol = str(proposal_docs.get("spec_read_protocol") or "").strip()
                rule_text = divergence.get("text") or DEFAULT_DIVERGENCE_RULE
                if not protocol:
                    protocol = f"Leia o índice e só as seções indicadas. Regra de divergência: {rule_text}."
                elif "diverg" not in protocol.lower():
                    protocol = protocol.rstrip(". ") + f". Regra de divergência: {rule_text}"
                    if not protocol.endswith("."):
                        protocol += "."
                updates = {
                    "agent_rules": docs_detected.get("agent_rules") or "",
                    "spec": docs_detected.get("spec") or "",
                    "spec_read_protocol": protocol,
                    "canonical": list(docs_detected.get("canonical") or []),
                    "quality_reuse_rule": str(proposal_docs.get("quality_reuse_rule") or ""),
                    "architecture": docs_detected.get("architecture") or "",
                    "development": docs_detected.get("development") or "",
                    "quality": docs_detected.get("quality") or "",
                    "stories": docs_detected.get("stories") or str(proposal_docs.get("stories") or ""),
                    "bugs": docs_detected.get("bugs") or str(proposal_docs.get("bugs") or ""),
                    "run_context": str(proposal_docs.get("run_context") or ""),
                }
                guardrails = docs_detected["guardrails"]
                g_source = guardrails.get("source") or updates["agent_rules"] or updates["spec"]
                g_checks = list(guardrails.get("reviewer_checks") or [])
            elif answer == "custom":
                raise InputError("resposta de docs 'custom' exige objeto com documentos/guardrails")
            else:
                raise InputError(f"docs: opção inválida {answer!r}")
        elif isinstance(answer, dict):
            allowed = {
                "agent_rules", "spec", "spec_read_protocol", "divergence_rule",
                "canonical", "quality_reuse_rule", "architecture", "development",
                "quality", "run_context", "stories", "bugs",
                "guardrails_source", "source", "reviewer_checks", "guardrails",
            }
            _check_object_keys("docs", answer, allowed)
            updates = {}
            for key in (
                "agent_rules", "spec", "quality_reuse_rule", "architecture",
                "development", "quality", "run_context", "stories", "bugs",
            ):
                if key in answer:
                    if not isinstance(answer[key], str):
                        raise InputError(f"docs.{key} deve ser texto")
                    updates[key] = answer[key].strip()
            if "spec_read_protocol" in answer or "divergence_rule" in answer:
                value = answer.get("spec_read_protocol", answer.get("divergence_rule"))
                if not isinstance(value, str):
                    raise InputError("docs.spec_read_protocol deve ser texto")
                updates["spec_read_protocol"] = value.strip()
            if "canonical" in answer:
                updates["canonical"] = _as_string_list(answer["canonical"], "docs.canonical")
            guardrail_patch = {}
            if "guardrails" in answer:
                nested = answer["guardrails"]
                if not isinstance(nested, dict):
                    raise InputError("docs.guardrails deve ser objeto {source, reviewer_checks}")
                _check_object_keys("docs.guardrails", nested, {"source", "reviewer_checks"})
                guardrail_patch.update(nested)
            if "guardrails_source" in answer:
                guardrail_patch["source"] = answer["guardrails_source"]
            if "source" in answer:
                guardrail_patch["source"] = answer["source"]
            if "reviewer_checks" in answer:
                guardrail_patch["reviewer_checks"] = answer["reviewer_checks"]
            g_source = None
            g_checks = None
            if "source" in guardrail_patch:
                if not isinstance(guardrail_patch["source"], str):
                    raise InputError("guardrails.source deve ser texto")
                g_source = guardrail_patch["source"].strip()
            if "reviewer_checks" in guardrail_patch:
                g_checks = _as_string_list(
                    guardrail_patch["reviewer_checks"], "guardrails.reviewer_checks"
                )
        else:
            raise InputError("resposta de docs deve ser texto ou objeto")
        if not updates and g_source is None and g_checks is None:
            raise InputError("resposta de docs não informou nenhuma alteração")
        for key, value in updates.items():
            text = _toml_set(text, f"docs.{key}", value)
        if g_source is not None:
            text = _toml_set(text, "guardrails.source", g_source)
        if g_checks is not None:
            text = _toml_set(text, "guardrails.reviewer_checks", g_checks)
        return text

    if ident == "review_mode":
        allowed_modes = REVIEW_MODES
        if isinstance(answer, str):
            if answer not in allowed_modes:
                raise InputError(
                    "review_mode: opção inválida; use convergence, budget ou shadow"
                )
            text = _toml_set(text, "delivery.review_mode", answer)
            return text
        if isinstance(answer, dict):
            allowed = {
                "review_mode", "review_budget", "review_extra_with_author",
                "review_hard_cap", "review_total_cap",
            }
            _check_object_keys("review_mode", answer, allowed)
            updates = {}
            if "review_mode" in answer:
                if answer["review_mode"] not in allowed_modes:
                    raise InputError(
                        "delivery.review_mode deve ser convergence, budget ou shadow"
                    )
                updates["review_mode"] = answer["review_mode"]
            for key in ("review_budget", "review_hard_cap", "review_total_cap"):
                if key in answer:
                    if type(answer[key]) is not int or answer[key] <= 0:
                        raise InputError(f"delivery.{key} deve ser inteiro positivo")
                    updates[key] = answer[key]
            if "review_extra_with_author" in answer:
                if type(answer["review_extra_with_author"]) is not bool:
                    raise InputError("delivery.review_extra_with_author deve ser booleano")
                updates["review_extra_with_author"] = answer["review_extra_with_author"]
            if not updates:
                raise InputError("resposta de review_mode não informou nenhuma alteração")
            for key, value in updates.items():
                text = _toml_set(text, f"delivery.{key}", value)
            return text
        raise InputError("resposta de review_mode deve ser texto ou objeto")

    if ident == "delivery":
        if isinstance(answer, str):
            if answer not in ("auto_merge", "qa", "ok_only"):
                raise InputError(f"delivery: opção inválida {answer!r}")
            updates = {"auto_merge": answer == "auto_merge"}
        elif isinstance(answer, dict):
            allowed = {
                "mode", "auto_merge", "merge", "merge_label", "ci",
                "ci_timeout_min", "review_budget", "review_extra_with_author",
                "review_mode", "review_hard_cap", "review_total_cap",
            }
            _check_object_keys("delivery", answer, allowed)
            updates = {}
            if "mode" in answer:
                if answer["mode"] not in ("auto_merge", "qa", "ok_only"):
                    raise InputError("delivery.mode deve ser auto_merge, qa ou ok_only")
                updates["auto_merge"] = answer["mode"] == "auto_merge"
            if "auto_merge" in answer:
                if type(answer["auto_merge"]) is not bool:
                    raise InputError("delivery.auto_merge deve ser booleano")
                updates["auto_merge"] = answer["auto_merge"]
            if "merge" in answer:
                if answer["merge"] not in ("gh", "label"):
                    raise InputError("delivery.merge deve ser gh ou label")
                updates["merge"] = answer["merge"]
            if "merge_label" in answer:
                if not isinstance(answer["merge_label"], str) or not answer["merge_label"].strip():
                    raise InputError("delivery.merge_label deve ser texto não vazio")
                updates["merge_label"] = answer["merge_label"].strip()
            if "ci" in answer:
                if answer["ci"] not in ("watch", "reconcile"):
                    raise InputError("delivery.ci deve ser watch ou reconcile")
                updates["ci"] = answer["ci"]
            for key in ("ci_timeout_min", "review_budget", "review_hard_cap", "review_total_cap"):
                if key in answer:
                    if type(answer[key]) is not int or answer[key] <= 0:
                        raise InputError(f"delivery.{key} deve ser inteiro positivo")
                    updates[key] = answer[key]
            if "review_extra_with_author" in answer:
                if type(answer["review_extra_with_author"]) is not bool:
                    raise InputError("delivery.review_extra_with_author deve ser booleano")
                updates["review_extra_with_author"] = answer["review_extra_with_author"]
            if "review_mode" in answer:
                if answer["review_mode"] not in ("budget", "shadow", "convergence"):
                    raise InputError("delivery.review_mode deve ser budget, shadow ou convergence")
                updates["review_mode"] = answer["review_mode"]
        else:
            raise InputError("resposta de delivery deve ser texto ou objeto")
        if not updates:
            raise InputError("resposta de delivery não informou nenhuma alteração")
        for key, value in updates.items():
            text = _toml_set(text, f"delivery.{key}", value)
        return text

    if ident == "profile":
        if isinstance(answer, str):
            if answer == "global":
                text = _remove_table_tree(text, "agents")
                return text
            if answer == "override":
                raise InputError(
                    "resposta de profile 'override' exige objeto com overrides/harness"
                )
            raise InputError(f"profile: opção inválida {answer!r}")
        if not isinstance(answer, dict):
            raise InputError("resposta de profile deve ser texto ou objeto")
        allowed = {
            "overrides", "harness", "level", "role", "model", "effort",
            "runner", "fallback",
        }
        _check_object_keys("profile", answer, allowed)
        import sk_profiles

        entries = []

        def add_spec(harness, level, role, spec, label):
            if harness not in HARNESSES:
                raise InputError(f"{label}: harness inválido {harness!r}")
            if level not in ("normal", "complexo"):
                raise InputError(f"{label}: nível inválido {level!r}")
            if role not in sk_profiles.ROLES:
                raise InputError(f"{label}: papel inválido {role!r}")
            if not isinstance(spec, dict):
                raise InputError(f"{label}: spec deve ser objeto")
            _check_object_keys(label, spec, {"model", "effort", "runner"})
            if not isinstance(spec.get("model"), str) or not spec["model"].strip():
                raise InputError(f"{label}: model obrigatório")
            if not isinstance(spec.get("effort"), str) or not spec["effort"].strip():
                raise InputError(f"{label}: effort obrigatório")
            if "runner" in spec and not isinstance(spec["runner"], str):
                raise InputError(f"{label}: runner deve ser texto")
            entries.append((harness, level, role, {
                key: spec[key].strip() for key in ("model", "effort", "runner") if key in spec
            }))

        if "overrides" in answer:
            raw = answer["overrides"]
            if not isinstance(raw, dict):
                raise InputError("profile.overrides deve ser objeto {harness: {nível: {papel: spec}}}")
            for harness, levels in raw.items():
                if not isinstance(levels, dict):
                    raise InputError(f"profile.overrides.{harness} deve ser objeto")
                for level, roles in levels.items():
                    if not isinstance(roles, dict):
                        raise InputError(f"profile.overrides.{harness}.{level} deve ser objeto")
                    for role, spec in roles.items():
                        add_spec(harness, level, role, spec, f"profile.overrides.{harness}.{level}.{role}")
        if any(key in answer for key in ("harness", "level", "role", "model", "effort", "runner")):
            harness = answer.get("harness")
            level = answer.get("level")
            role = answer.get("role")
            spec = {
                key: answer[key]
                for key in ("model", "effort", "runner")
                if key in answer
            }
            add_spec(harness, level, role, spec, "profile")
        if "fallback" in answer:
            fallback = answer["fallback"]
            if not isinstance(fallback, dict):
                raise InputError("profile.fallback deve ser objeto")
            _check_object_keys("profile.fallback", fallback, {"harness", "level", "model", "effort", "runner"})
            harness = fallback.get("harness") or answer.get("harness")
            level = fallback.get("level") or answer.get("level") or "normal"
            spec = {key: fallback[key] for key in ("model", "effort", "runner") if key in fallback}
            add_spec(harness, level, "implementer_fallback", spec, "profile.fallback")
        if not entries:
            raise InputError("resposta de profile não informou overrides")
        for harness, level, role, spec in entries:
            for key, value in spec.items():
                text = _toml_set(text, f"agents.{harness}.{level}.{role}.{key}", value)
        return text

    if ident == "risk":
        if isinstance(answer, str):
            if answer not in ("parser-markers", "pre_voo"):
                raise InputError(f"risk: opção inválida {answer!r}")
            seed = answer
            complexo_when = (
                ["marker:[Opus]", "android_foundation", "pre_voo"]
                if answer == "parser-markers" else ["pre_voo"]
            )
            levels = ["normal", "complexo"]
        elif isinstance(answer, dict):
            allowed = {"seed", "levels", "complexo_when", "labels"}
            _check_object_keys("risk", answer, allowed)
            seed = str(answer.get("seed") or _get_dotted(current, "risk.seed") or "pre_voo")
            if seed not in ("parser-markers", "pre_voo"):
                raise InputError(f"risk.seed inválido: {seed!r}")
            levels = answer.get(
                "levels",
                _get_dotted(current, "risk.levels") or ["normal", "complexo"],
            )
            if not isinstance(levels, list) or not levels or not all(
                isinstance(item, str) and item.strip() for item in levels
            ):
                raise InputError("risk.levels deve ser lista não vazia de textos")
            if "complexo_when" in answer or "labels" in answer:
                complexo_when = answer.get("complexo_when", answer.get("labels"))
                if not isinstance(complexo_when, list) or not all(
                    isinstance(item, str) and item.strip() for item in complexo_when
                ):
                    raise InputError("risk.complexo_when deve ser lista de textos")
            elif "complexo_when" in (_get_dotted(current, "risk") or {}):
                complexo_when = _get_dotted(current, "risk.complexo_when")
            else:
                complexo_when = None
        else:
            raise InputError("resposta de risk deve ser texto ou objeto")
        text = _toml_set(text, "risk.levels", list(levels))
        text = _toml_set(text, "risk.seed", seed)
        if complexo_when is not None:
            text = _toml_set(text, "risk.complexo_when", list(complexo_when))
        return text

    if ident == "commit_trailer":
        if isinstance(answer, str):
            if not answer.strip() or "{model}" not in answer:
                raise InputError("commit.trailer_template deve conter {model}")
            return _toml_set(text, "commit.trailer_template", answer.strip())
        if not isinstance(answer, dict):
            raise InputError("resposta de commit_trailer deve ser texto ou objeto")
        _check_object_keys("commit_trailer", answer, {"lang", "trailer_template", "template"})
        updates = {}
        if "lang" in answer:
            if not isinstance(answer["lang"], str) or not answer["lang"].strip():
                raise InputError("commit.lang deve ser texto não vazio")
            updates["lang"] = answer["lang"].strip()
        template = answer.get("trailer_template", answer.get("template"))
        if template is not None:
            if not isinstance(template, str) or not template.strip() or "{model}" not in template:
                raise InputError("commit.trailer_template deve ser texto com {model}")
            updates["trailer_template"] = template.strip()
        if not updates:
            raise InputError("resposta de commit_trailer não informou trailer")
        for key, value in updates.items():
            text = _toml_set(text, f"commit.{key}", value)
        return text

    if ident == "notifications":
        project_name = str(
            _get_dotted(current, "project.name")
            or (proposal.get("project") or {}).get("name")
            or _title_from_slug(_slugify(repo.name))
        )
        updates = {}
        if isinstance(answer, str):
            if answer == "default":
                updates["project_label"] = project_name
            elif answer == "off":
                updates["events"] = []
            elif answer == "telegram":
                raise InputError(
                    "resposta de notifications 'telegram' exige objeto com telegram_thread_id/chat"
                )
            else:
                raise InputError(f"notifications: opção inválida {answer!r}")
        elif isinstance(answer, dict):
            allowed = {
                "mode", "project_label", "telegram_thread_id", "chat", "events",
            }
            _check_object_keys("notifications", answer, allowed)
            mode = answer.get("mode")
            if mode == "default":
                updates["project_label"] = project_name
            elif mode == "off":
                updates["events"] = []
            elif mode == "telegram" and "telegram_thread_id" not in answer and "chat" not in answer:
                raise InputError("notifications telegram exige telegram_thread_id/chat")
            if "project_label" in answer:
                if not isinstance(answer["project_label"], str) or not answer["project_label"].strip():
                    raise InputError("notify.project_label deve ser texto não vazio")
                updates["project_label"] = answer["project_label"].strip()
            raw_thread = answer.get("telegram_thread_id", answer.get("chat"))
            if raw_thread is not None:
                if isinstance(raw_thread, str) and raw_thread.strip().isdigit():
                    raw_thread = int(raw_thread.strip())
                if type(raw_thread) is not int or raw_thread <= 0:
                    raise InputError("notify.telegram_thread_id deve ser inteiro positivo")
                updates["telegram_thread_id"] = raw_thread
            if "events" in answer:
                events = _as_string_list(answer["events"], "notify.events")
                if any(event not in NOTIFY_EVENTS for event in events):
                    raise InputError(
                        "notify.events contém evento desconhecido (esperado: "
                        + ", ".join(NOTIFY_EVENTS) + ")"
                    )
                updates["events"] = events
        else:
            raise InputError("resposta de notifications deve ser texto ou objeto")
        if not updates:
            raise InputError("resposta de notifications não informou alteração")
        for key, value in updates.items():
            text = _toml_set(text, f"notify.{key}", value)
        return text

    if ident == "paths":
        if isinstance(answer, str):
            if answer != "default":
                if answer == "custom":
                    raise InputError("resposta de paths 'custom' exige objeto")
                raise InputError(f"paths: opção inválida {answer!r}")
            project_id = str(
                _get_dotted(current, "project.id")
                or (proposal.get("project") or {}).get("id")
                or _slugify(repo.name)
            )
            updates = {
                "state_root": f"~/Library/Developer/skipper/runs/{project_id}",
                "worktree_root": "{repo_parent}/{repo}-worktrees/{run_id}",
            }
        elif isinstance(answer, dict):
            _check_object_keys(
                "paths", answer, {"state_root", "worktree_root", "legacy_state_roots"}
            )
            updates = {}
            for key in ("state_root", "worktree_root"):
                if key in answer:
                    if not isinstance(answer[key], str) or not answer[key].strip():
                        raise InputError(f"paths.{key} deve ser texto não vazio")
                    updates[key] = answer[key].strip()
            if "legacy_state_roots" in answer:
                updates["legacy_state_roots"] = _as_string_list(
                    answer["legacy_state_roots"], "paths.legacy_state_roots"
                )
        else:
            raise InputError("resposta de paths deve ser texto ou objeto")
        if not updates:
            raise InputError("resposta de paths não informou alteração")
        for key, value in updates.items():
            text = _toml_set(text, f"paths.{key}", value)
        return text

    if ident == "git_flow":
        if isinstance(answer, str):
            if answer == "custom":
                raise InputError("resposta de git_flow 'custom' exige objeto")
            if not answer.strip() or re.search(r"\s", answer):
                raise InputError(f"git_flow: branch inválida {answer!r}")
            old_main = str(_get_dotted(current, "project.main_branch") or "main")
            text = _toml_set(text, "project.main_branch", answer.strip())
            old_ref = _get_dotted(current, "queue.ref")
            if not isinstance(old_ref, str) or not old_ref.strip() or old_ref.strip() == f"origin/{old_main}":
                text = _toml_set(text, "queue.ref", f"origin/{answer.strip()}")
            return text
        if not isinstance(answer, dict):
            raise InputError("resposta de git_flow deve ser texto ou objeto")
        _check_object_keys("git_flow", answer, {"main_branch", "branches"})
        updates = {}
        if "main_branch" in answer:
            if not isinstance(answer["main_branch"], str) or not answer["main_branch"].strip() or re.search(r"\s", answer["main_branch"]):
                raise InputError("git_flow.main_branch inválido")
            updates["project.main_branch"] = answer["main_branch"].strip()
            old_main = str(_get_dotted(current, "project.main_branch") or "main")
            old_ref = _get_dotted(current, "queue.ref")
            if not isinstance(old_ref, str) or not old_ref.strip() or old_ref.strip() == f"origin/{old_main}":
                updates["queue.ref"] = f"origin/{answer['main_branch'].strip()}"
        if "branches" in answer:
            branches = answer["branches"]
            if not isinstance(branches, dict):
                raise InputError("git_flow.branches deve ser objeto")
            _check_object_keys("git_flow.branches", branches, {"story", "bug", "task", "spike", "docs"})
            for kind, pattern in branches.items():
                if not isinstance(pattern, str):
                    raise InputError(f"branches.{kind} deve ser texto")
                updates[f"branches.{kind}"] = pattern
        if not updates:
            raise InputError("resposta de git_flow não informou alteração")
        for key, value in updates.items():
            text = _toml_set(text, key, value)
        return text

    if ident == "project":
        if isinstance(answer, str):
            if answer != "detected":
                if answer == "custom":
                    raise InputError("resposta de project 'custom' exige objeto")
                raise InputError(f"project: opção inválida {answer!r}")
            updates = {
                "id": _slugify(repo.name),
                "name": _title_from_slug(_slugify(repo.name)),
            }
        elif isinstance(answer, dict):
            _check_object_keys("project", answer, {"id", "name", "main_branch"})
            updates = {}
            for key in ("id", "name", "main_branch"):
                if key in answer:
                    if not isinstance(answer[key], str) or not answer[key].strip():
                        raise InputError(f"project.{key} deve ser texto não vazio")
                    updates[key] = answer[key].strip()
        else:
            raise InputError("resposta de project deve ser texto ou objeto")
        if not updates:
            raise InputError("resposta de project não informou alteração")
        for key, value in updates.items():
            text = _toml_set(text, f"project.{key}", value)
        return text

    raise InputError(f"pergunta desconhecida: {ident!r}")


def _apply_answers(text, answers, repo, bundle, base_dict, configured):
    applied = []
    fields = []
    auto_applied = []
    for ident in QUESTION_ORDER:
        if ident not in answers:
            continue
        if ident not in QUESTION_IDS:
            continue
        answer = answers[ident]
        before = text
        text = _apply_answer(
            ident, answer, text, repo, bundle, base_dict, text, configured
        )
        applied.append(ident)
        if text != before:
            fields.append(ident)
    answered_trailer = False
    if "commit_trailer" in answers:
        answer = answers["commit_trailer"]
        answered_trailer = isinstance(answer, str) or (
            isinstance(answer, dict)
            and ("trailer_template" in answer or "template" in answer)
        )
    if configured and not answered_trailer:
        fix = _auto_trailer_fix(base_dict)
        if fix is not None:
            before = text
            text = _toml_set(text, "commit.trailer_template", fix["value"])
            if text != before:
                auto_applied.append("commit_trailer")
                if "commit_trailer" not in applied:
                    applied.append("commit_trailer")
                fields.append("commit_trailer")
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise InputError(f"respostas geraram TOML inválido: {exc}") from exc
    return text, applied, fields, auto_applied


# ---------------------------------------------------------------- validação/pré-voo


def _check_candidate_extra(repo, config):
    items = []
    try:
        sk_config.worktrees_base(config, repo, "doctor-preview")
        items.append(_ok("worktree_root", "paths.worktree_root expande sem erro"))
    except sk_config.ConfigError as exc:
        items.append(_fail(
            "worktree_root",
            f"paths.worktree_root inválido: {exc}",
            fix=f"grep -n 'worktree_root' {shlex.quote(str(repo / '.skipper.toml'))}",
        ))
    by_platform = (config.get("delivery") or {}).get("by_platform") or {}
    uses_android = any(name == "android_candidate" for name in by_platform.values())
    if uses_android and not _has_android_candidate(config):
        items.append(_warn(
            "delivery_android",
            "entrega android_candidate configurada sem comandos delivery.android.* "
            "(each_sha/candidate/integration/device); informe-os no adaptador",
            fix=f"grep -n 'android' {shlex.quote(str(repo / '.skipper.toml'))}",
        ))
    else:
        items.append(_ok("delivery_android", "configuração android_candidate compatível"))
    return items


def _active_runs(repo, config):
    try:
        state_root = Path((config.get("paths") or {}).get("state_root") or "").expanduser()
    except (TypeError, ValueError):
        return []
    if not str(state_root) or not state_root.is_dir():
        return []
    active = []
    for child in sorted(state_root.iterdir()):
        state_path = child / "state.json"
        if not state_path.is_file():
            continue
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("status") in ("running", "waiting_user", "error"):
            active.append(str(child.resolve()))
    return active


def _validate_candidate(repo, candidate_path, config):
    """Roda os checks do adaptador e o pré-voo em seco sobre o TOML candidato."""
    validation_items = [_ok(
        "adapter",
        f"schema do adaptador válido (proposta para {repo / '.skipper.toml'})",
    )]
    queue_info = None
    queue_item, queue_info = _queue_candidate(
        repo, config, config_path=candidate_path,
        display_path=repo / ".skipper.toml",
    )
    validation_items.append(queue_item)
    validation_items.append(_check_doc_paths(repo, config))
    validation_items.append(_check_verify_commands(repo, config))
    validation_items.append(_check_branches(repo, config))
    validation_items.append(_check_guardrails(repo, config))
    validation_items.append(_check_verify_map(repo, config))
    validation_items.append(_check_handoff(repo, config))
    validation_items.extend(_check_candidate_extra(repo, config))
    preflight_items = [
        _ok(
            "queue_dry_run",
            (
                f"dry-run do pré-voo: fila resolveu {queue_info['units']} unidade(s) "
                f"em {queue_info.get('source_ref') or 'diretório'}; nenhum run criado"
                if queue_info
                else "dry-run do pré-voo: fila não resolvida; nenhum run criado"
            ),
        )
    ]
    active = _active_runs(repo, config)
    if active:
        preflight_items.append(_warn(
            "run_ativo",
            "run ativo no projeto (o doctor não cria nem altera runs): " + ", ".join(active),
            fix=(
                f"python3 {shlex.quote(str(SCRIPTS_DIR / 'sk_state.py'))} find "
                f"--repo {shlex.quote(str(repo))}"
            ),
        ))
    else:
        preflight_items.append(_ok(
            "run_ativo",
            "nenhum run ativo detectado; o doctor não cria run",
        ))
    preflight_items.append(_ok(
        "dry_run",
        "pré-voo seco concluído sem criar run",
    ))
    return validation_items, preflight_items, queue_info


def _input_error_payload(command, repo, message):
    return {
        "command": command,
        "schema": DOCTOR_SCHEMA,
        "repo": str(repo) if repo is not None else None,
        "ok": False,
        "exit_code": 2,
        "error": message,
        "counts": {"ok": 0, "warn": 0, "fail": 0},
        "items": [],
    }


# ---------------------------------------------------------------- plan


def build_plan(repo, harness=None):
    repo = Path(repo).resolve()
    bundle = _detect_repo(repo)
    adapter_path = repo / ".skipper.toml"
    configured = os.path.lexists(adapter_path)
    raw_text = ""
    raw_dict = {}
    raw_error = None
    config = None
    check_items = []
    if configured:
        try:
            raw_text = adapter_path.read_text(encoding="utf-8")
        except OSError as exc:
            raw_error = f"não foi possível ler {adapter_path}: {exc}"
        if raw_text:
            try:
                parsed = tomllib.loads(raw_text)
                raw_dict = parsed if isinstance(parsed, dict) else {}
            except tomllib.TOMLDecodeError as exc:
                raw_error = f"{adapter_path} não é um TOML válido: {exc}"
        if raw_error is None and raw_text:
            try:
                config = sk_config.load_config(repo)
            except sk_config.ConfigError as exc:
                raw_error = str(exc)
            check_items = run_check(repo)
            for item in check_items:
                if item["id"] == "adapter" and item["status"] == "fail":
                    raw_error = item["message"]
        if raw_error is not None and not check_items:
            check_items = [_fail(
                "adapter",
                f"adaptador inválido: {raw_error}",
                fix=(
                    f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} init "
                    f"--repo {shlex.quote(str(repo))}"
                ),
            )]
    auto_fixes = []
    if configured:
        items = list(check_items)
        if config is not None:
            items.extend(_check_candidate_extra(repo, config))
            git_det = bundle["detected"]["git"]
            origin_head = git_det.get("origin_head")
            configured_main = str(
                (config.get("project") or {}).get("main_branch") or "main"
            )
            if origin_head:
                branch = origin_head[len("origin/"):] if origin_head.startswith("origin/") else origin_head
                if branch and branch != configured_main:
                    items.append(_fail(
                        "main_branch",
                        f"project.main_branch={configured_main!r} difere de origin/HEAD ({branch!r})",
                        fix=f"grep -n 'main_branch' {shlex.quote(str(adapter_path))}",
                    ))
                else:
                    items.append(_ok("main_branch", f"project.main_branch={configured_main} confere com origin/HEAD"))
            else:
                items.append(_warn(
                    "main_branch",
                    f"origin/HEAD ausente; project.main_branch={configured_main} assumido",
                    fix=(
                        f"git -C {shlex.quote(str(repo))} symbolic-ref "
                        f"refs/remotes/origin/HEAD refs/remotes/origin/{configured_main}"
                    ),
                ))
        else:
            items.append(_warn(
                "not_checked",
                "demais checagens puladas enquanto o adaptador não for válido",
                fix=f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} check --repo {shlex.quote(str(repo))}",
            ))
        questions = _questions_for_configured(
            repo, bundle, raw_text, raw_dict, config, items, raw_error
        )
        fix = _auto_trailer_fix(raw_dict)
        if fix is not None:
            auto_fixes.append(fix)
        toml_text = raw_text
    else:
        items = [
            _ok("repo", f"repositório: {repo}"),
            _warn(
                "adapter",
                f"adaptador ausente em {adapter_path}; proposta do init pronta para apply",
                fix=(
                    f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} init "
                    f"--repo {shlex.quote(str(repo))}"
                ),
            ),
        ]
        questions = _questions_for_new(repo, bundle)
        toml_text = bundle["proposal_text"]
    return {
        "command": "plan",
        "schema": DOCTOR_SCHEMA,
        "repo": str(repo),
        "error": None,
        "configured": configured,
        "adapter": {
            "path": str(adapter_path),
            "exists": configured,
            "valid": bool(config is not None) if configured else None,
            "error": raw_error,
        },
        "detected": bundle["detected"],
        "items": items,
        "agents": _agents_info(harness, raw_dict if configured else bundle["proposal_dict"]),
        "review_mode": _review_mode_info(raw_dict if configured else bundle["proposal_dict"]),
        "questions": questions,
        "auto_fixes": auto_fixes,
        "toml": toml_text,
    }


def cmd_plan(args):
    repo = _resolve_repo(args.repo)
    if repo is None or not repo.is_dir():
        message = f"repositório não existe ou não é diretório: {repo}"
        payload = _input_error_payload("plan", repo, message)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"sk_doctor: {message}", file=sys.stderr)
        return 2
    payload = build_plan(repo, args.harness)
    items = payload["items"]
    code = _exit_code(items)
    payload.update({
        "ok": code == 0,
        "exit_code": code,
        "counts": {**_counts(items), "questions": len(payload["questions"])},
    })
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return code
    print(f"repo: {payload['repo']}")
    print(f"configurado: {'sim' if payload['configured'] else 'não'}")
    detected = payload["detected"]
    print(
        "detecção: stack=" + (", ".join(detected["stack"]) or "nenhuma")
        + f" · plataformas={detected['platforms']['kind']}"
        + f" · fila={detected['queue']['parser'] or 'nenhuma'}"
        + f" · CI={len(detected['ci']['workflows'])} workflow(s)"
        + f" · main={detected['git']['main_branch']}"
    )
    _print_checklist(items)
    agents = payload["agents"]
    print("agentes (harness · nível · papel · modelo · esforço · runner · origem):")
    for row in agents["rows"]:
        origin = ".skipper.toml" if row["source"] == "adapter" else "tabela global"
        print(
            f"  {row['harness']} · {row['level']} · {row['role']} · {row['model']} · "
            f"{row['effort']} · {row['runner'] or 'nativo'} · {origin}"
        )
    for error in agents["errors"]:
        print(f"  ⚠ override ignorado nesta tabela: {error}")
    print(agents["message"])
    review = payload["review_mode"]
    print(review["message"])
    for option in review["options"]:
        mark = " — EM USO" if option["in_use"] else ""
        print(f"  · {option['value']} — {option['label']}{mark}")
    for fix in payload["auto_fixes"]:
        print(
            f"correção automática · {fix['id']}: {fix['current']} -> {fix['value']} "
            f"({fix['reason']})"
        )
    print(f"perguntas: {len(payload['questions'])}")
    for question in payload["questions"]:
        print(f"- {question['id']}: {question['text']}")
        print(
            f"  campo: {question['field']} ({', '.join(question['fields'])}) · "
            f"recomendação: {question['recommendation']}"
        )
        for option in question["options"]:
            print(f"  · {option['value']} — {option['label']}")
    return code


# ---------------------------------------------------------------- apply


def cmd_apply(args):
    repo = _resolve_repo(args.repo)
    if repo is None or not repo.is_dir():
        message = f"repositório não existe ou não é diretório: {repo}"
        payload = _input_error_payload("apply", repo, message)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"sk_doctor: {message}", file=sys.stderr)
        return 2
    if args.replace and not args.write:
        message = "--replace exige --write"
        payload = _input_error_payload("apply", repo, message)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"sk_doctor: {message}", file=sys.stderr)
        return 2
    try:
        answers = _load_answers(args.answers)
        unknown = sorted(set(answers) - QUESTION_IDS)
        if unknown:
            raise InputError(
                "ANSWERS.json contém pergunta(s) desconhecida(s): " + ", ".join(unknown)
            )
    except InputError as exc:
        payload = _input_error_payload("apply", repo, str(exc))
        payload["answers_path"] = str(Path(args.answers).expanduser().resolve())
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"sk_doctor: {exc}", file=sys.stderr)
        return 2
    adapter_path = repo / ".skipper.toml"
    configured_before = os.path.lexists(adapter_path)
    existing_text = None
    existing_dict = {}
    if configured_before:
        if adapter_path.is_symlink():
            message = (
                f"{adapter_path} é symlink; apply recusa ler ou gravar symlink existente"
            )
            payload = {
                "command": "apply",
                "schema": DOCTOR_SCHEMA,
                "repo": str(repo),
                "path": str(adapter_path),
                "ok": False,
                "exit_code": 1,
                "error": message,
                "changed": False,
                "written": False,
                "replaced": False,
                "counts": {"ok": 0, "warn": 0, "fail": 1},
                "items": [_fail(
                    "arquivo",
                    message,
                    fix=f"ls -l {shlex.quote(str(adapter_path))}",
                )],
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                _print_checklist(payload["items"])
            return 1
        if adapter_path.is_dir():
            payload = {
                "command": "apply",
                "schema": DOCTOR_SCHEMA,
                "repo": str(repo),
                "path": str(adapter_path),
                "ok": False,
                "exit_code": 1,
                "error": f"{adapter_path} existe e é diretório",
                "changed": False,
                "written": False,
                "replaced": False,
                "counts": {"ok": 0, "warn": 0, "fail": 1},
                "items": [_fail(
                    "arquivo",
                    f"{adapter_path} existe e é diretório",
                    fix=f"ls -ld {shlex.quote(str(adapter_path))}",
                )],
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                _print_checklist(payload["items"])
            return 1
        fd = None
        try:
            fd = os.open(
                adapter_path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                fd = None
                existing_text = handle.read()
        except OSError as exc:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if getattr(exc, "errno", None) == errno.ELOOP:
                message = (
                    f"{adapter_path} é symlink; apply recusa ler ou gravar symlink existente"
                )
            else:
                message = f"não foi possível ler {adapter_path}: {exc}"
            payload = {
                "command": "apply",
                "schema": DOCTOR_SCHEMA,
                "repo": str(repo),
                "path": str(adapter_path),
                "ok": False,
                "exit_code": 1,
                "error": message,
                "changed": False,
                "written": False,
                "replaced": False,
                "counts": {"ok": 0, "warn": 0, "fail": 1},
                "items": [_fail(
                    "arquivo",
                    message,
                    fix=f"ls -ld {shlex.quote(str(adapter_path))}",
                )],
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                _print_checklist(payload["items"])
            return 1
        try:
            existing_dict = tomllib.loads(existing_text)
        except tomllib.TOMLDecodeError as exc:
            payload = {
                "command": "apply",
                "schema": DOCTOR_SCHEMA,
                "repo": str(repo),
                "path": str(adapter_path),
                "ok": False,
                "exit_code": 1,
                "error": f"{adapter_path} existente não é TOML válido: {exc}",
                "changed": False,
                "written": False,
                "replaced": False,
                "counts": {"ok": 0, "warn": 0, "fail": 1},
                "items": [_fail(
                    "adapter",
                    f"{adapter_path} existente não é TOML válido: {exc}",
                    fix=f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} check --repo {shlex.quote(str(repo))}",
                )],
            }
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                _print_checklist(payload["items"])
            return 1
        if not isinstance(existing_dict, dict):
            existing_dict = {}
    bundle = _detect_repo(repo)
    base_text = existing_text if configured_before else bundle["proposal_text"]
    base_dict = existing_dict if configured_before else bundle["proposal_dict"]
    try:
        final_text, applied, changed_fields, auto_applied = _apply_answers(
            base_text, answers, repo, bundle, base_dict, configured_before
        )
    except InputError as exc:
        payload = _input_error_payload("apply", repo, str(exc))
        payload["answers_path"] = str(Path(args.answers).expanduser().resolve())
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"sk_doctor: {exc}", file=sys.stderr)
        return 2

    if not final_text.endswith("\n"):
        final_text += "\n"
    if configured_before:
        changed = existing_text != final_text
        diff_text = "".join(difflib.unified_diff(
            existing_text.splitlines(keepends=True),
            final_text.splitlines(keepends=True),
            fromfile=f"a/{adapter_path}",
            tofile=f"b/{adapter_path}",
            n=3,
        ))
    else:
        changed = True
        diff_text = None

    validation_items = []
    preflight_items = []
    queue_info = None
    config = None
    with tempfile.TemporaryDirectory(prefix="sk-doctor-apply-") as tmp:
        candidate_path = Path(tmp) / ".skipper.toml"
        candidate_path.write_text(final_text, encoding="utf-8")
        try:
            config = sk_config.load_config(repo, config=candidate_path)
        except sk_config.ConfigError as exc:
            validation_items = [_fail(
                "adapter",
                f"adaptador inválido: {exc}",
                fix=(
                    f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} apply "
                    f"--repo {shlex.quote(str(repo))} --answers "
                    f"{shlex.quote(str(Path(args.answers).expanduser().resolve()))}"
                ),
            )]
        else:
            validation_items, preflight_items, queue_info = _validate_candidate(
                repo, candidate_path, config
            )
    validation_ok = not any(item["status"] == "fail" for item in validation_items)
    preflight_ok = validation_ok and not any(
        item["status"] == "fail" for item in preflight_items
    )
    write_items = []
    written = False
    replaced = False
    write_code = 0
    if validation_ok:
        if not args.write:
            write_items.append(_ok(
                "arquivo",
                f"modo somente impressão; use --write para gravar {adapter_path}"
                + (" (existente exige --replace após revisar o diff)" if configured_before else ""),
            ))
        elif configured_before:
            if not changed:
                write_items.append(_ok("arquivo", f"sem alterações; {adapter_path} preservado"))
            elif not args.replace:
                write_items.append(_fail(
                    "arquivo",
                    f"{adapter_path} já existe; --write recusa sobrescrever sem --replace",
                    fix=(
                        f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} apply "
                        f"--repo {shlex.quote(str(repo))} --answers "
                        f"{shlex.quote(str(Path(args.answers).expanduser().resolve()))} "
                        "--write --replace"
                    ),
                ))
                write_code = 1
            else:
                tmp_path = None
                try:
                    fd, tmp_name = tempfile.mkstemp(
                        prefix=".skipper.toml.", dir=str(repo)
                    )
                    tmp_path = Path(tmp_name)
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(final_text)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.chmod(tmp_path, 0o644)
                    os.replace(tmp_path, adapter_path)
                    tmp_path = None
                    written = True
                    replaced = True
                    write_items.append(_ok(
                        "arquivo",
                        f"adaptador substituído atomicamente em {adapter_path}",
                    ))
                except OSError as exc:
                    if tmp_path is not None:
                        try:
                            tmp_path.unlink()
                        except OSError:
                            pass
                    write_items.append(_fail(
                        "arquivo",
                        f"não foi possível substituir {adapter_path}: {exc}",
                        fix=f"ls -ld {shlex.quote(str(repo))}",
                    ))
                    write_code = 1
        else:
            flags = (
                os.O_WRONLY | os.O_CREAT | os.O_EXCL
                | getattr(os, "O_NOFOLLOW", 0)
            )
            fd = None
            try:
                fd = os.open(adapter_path, flags, 0o644)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    fd = None
                    handle.write(final_text)
                written = True
                write_items.append(_ok("arquivo", f"adaptador escrito em {adapter_path}"))
            except (FileExistsError, OSError) as exc:
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                exists = isinstance(exc, FileExistsError) or getattr(exc, "errno", None) in (
                    errno.EEXIST, errno.ELOOP,
                )
                write_items.append(_fail(
                    "arquivo",
                    (
                        f"{adapter_path} já existe; --write recusa sobrescrever"
                        if exists
                        else f"não foi possível escrever {adapter_path}: {exc}"
                    ),
                    fix=(
                        f"mv {shlex.quote(str(adapter_path))} "
                        f"{shlex.quote(str(adapter_path) + '.bak')}"
                        if exists else f"ls -ld {shlex.quote(str(repo))}"
                    ),
                ))
                write_code = 1
    # Em falha de validação o arquivo não é tocado; o resto do payload ainda mostra diff/toml.
    all_items = list(validation_items)
    if preflight_items:
        all_items.extend(preflight_items)
    all_items.extend(write_items)
    if not validation_ok or not preflight_ok:
        code = 1
    elif write_code:
        code = write_code
    else:
        code = 0
    payload = {
        "command": "apply",
        "schema": DOCTOR_SCHEMA,
        "repo": str(repo),
        "path": str(adapter_path),
        "answers_path": str(Path(args.answers).expanduser().resolve()),
        "configured_before": configured_before,
        "ok": code == 0,
        "exit_code": code,
        "error": None,
        "changed": changed,
        "written": written,
        "replaced": replaced,
        "counts": _counts(all_items),
        "answers": {
            "provided": sorted(answers),
            "applied": applied,
            "auto": auto_applied,
            "changed": changed_fields,
        },
        "toml": final_text,
        "diff": diff_text,
        "validation": {
            "ok": validation_ok,
            "items": validation_items,
            "queue": queue_info,
        },
        "preflight": {
            "ok": preflight_ok,
            "dry_run": True,
            "run_created": False,
            "items": preflight_items,
        },
        "items": all_items,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return code
    if not args.write:
        sys.stdout.write(final_text)
        if diff_text:
            sys.stderr.write(diff_text)
        _print_checklist(all_items, stream=sys.stderr)
    else:
        if diff_text:
            sys.stdout.write(diff_text)
        _print_checklist(all_items)
    return code



# ---------------------------------------------------------------- CLI


def build_parser():
    parser = argparse.ArgumentParser(prog="sk_doctor.py", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p_init = sub.add_parser("init", help="gera .skipper.toml proposto a partir de detecção")
    p_init.add_argument("--repo", required=True, help="raiz absoluta do repositório do projeto")
    p_init.add_argument("--write", action="store_true", help="grava .skipper.toml (recusa sobrescrever)")
    p_init.add_argument("--json", action="store_true", help="saída JSON")
    p_check = sub.add_parser("check", help="valida o adaptador do repositório")
    p_check.add_argument("--repo", required=True, help="raiz absoluta do repositório do projeto")
    p_check.add_argument("--json", action="store_true", help="saída JSON")
    p_env = sub.add_parser("env", help="confere ambiente, instalação e CLIs")
    p_env.add_argument("--repo", help="raiz absoluta do repositório do projeto (opcional)")
    p_env.add_argument(
        "--probe",
        action="store_true",
        help="executa os probes caros dos runners instalados (por padrão só confere presença/versão)",
    )
    p_env.add_argument("--json", action="store_true", help="saída JSON")
    p_plan = sub.add_parser(
        "plan",
        help="detecta o repositório e lista as perguntas não dedutíveis (só o que falta/inválido)",
    )
    p_plan.add_argument("--repo", required=True, help="raiz absoluta do repositório do projeto")
    p_plan.add_argument(
        "--harness",
        choices=("claude", "codex", "opencode", "dsh", "muse", "antigravity"),
        help="harness da sessão; limita a tabela de agentes (sem ele, mostra todos)",
    )
    p_plan.add_argument("--json", action="store_true", help="saída JSON")
    p_apply = sub.add_parser(
        "apply",
        help="aplica respostas ao TOML proposto, mostra diff e valida (sem criar run)",
    )
    p_apply.add_argument("--repo", required=True, help="raiz absoluta do repositório do projeto")
    p_apply.add_argument("--answers", required=True, help="JSON com as respostas das perguntas")
    p_apply.add_argument(
        "--write",
        action="store_true",
        help="grava .skipper.toml (novo usa O_EXCL; existente exige --replace)",
    )
    p_apply.add_argument(
        "--replace",
        action="store_true",
        help="permite substituir adaptador existente via arquivo temporário + rename (exige --write)",
    )
    p_apply.add_argument("--json", action="store_true", help="saída JSON")
    p_self = sub.add_parser(
        "self-check",
        help="confere se o clone do Skipper está atrás de origin/main (só aviso)",
    )
    p_self.add_argument(
        "--repo",
        "--root",
        dest="repo",
        help="raiz do clone do Skipper (padrão: checkout que contém este script)",
    )
    p_self.add_argument("--json", action="store_true", help="saída JSON")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "init":
        return cmd_init(args)
    if args.command == "check":
        return cmd_check(args)
    if args.command == "env":
        return cmd_env(args)
    if args.command == "plan":
        return cmd_plan(args)
    if args.command == "apply":
        return cmd_apply(args)
    if args.command == "self-check":
        return cmd_self_check(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
