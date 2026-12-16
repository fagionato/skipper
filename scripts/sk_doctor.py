#!/usr/bin/env python3
"""Doctor do Skipper: scaffold do adaptador, validação e ambiente.

Uso:
  sk_doctor.py init  --repo <abs> [--write] [--json]
  sk_doctor.py check --repo <abs> [--json]
  sk_doctor.py env   [--repo <abs>] [--json]

`init` detecta stack, fila, docs, CI e branch principal e imprime um `.skipper.toml`
proposto com `# CONFIRMAR` onde não houve certeza; com `--write`, grava o arquivo e
recusa sobrescrever um adaptador existente.

`check` valida o adaptador (schema do `sk_config`, caminhos de docs, resolução da fila
em `queue.ref`, comandos de build/teste, guardrails, cobertura de `verify.map` e golden
do handoff).

`env` confere symlinks da skill por harness, agentes globais (hash contra o repo),
definições locais divergentes, CLIs, hook Stop do Codex, Telegram (`notify.sh --dry-run`),
presença/versão dos leitores de cota e apenas aponta os probes do Muse (não os executa).

Saída humana: checklist com `✓`/`⚠`/`✗`; todo comando de correção usa caminho absoluto.
Saída `--json`: `{"command", "repo", "ok", "exit_code", "counts", "items", ...}`.
Exit: 0 sem `✗` (ok ou só avisos), 1 com `✗`.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import sk_config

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


def _detect_queue(repo):
    found = []
    if (repo / "STORIES.md").is_file():
        found.append("stories_md")
    if (repo / "docs" / "product" / "backlog").is_dir():
        found.append("backlog_dir")
    if (repo / "docs" / "execution").is_dir():
        found.append("cc_plan")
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
    if parser in ("stories_md", "backlog_dir", "cc_plan"):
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
            "Co-Authored-By: {model} <noreply@example.test>",
            confirm=True,
            note="troque o e-mail do trailer",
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
    raise ValueError(f"parser sem descoberta de seletor: {parser}")


def _check_queue(repo, config, queue_mod):
    import sk_queue

    queue = config.get("queue") or {}
    parser = str(queue.get("parser") or "").strip()
    ref = str(queue.get("ref") or "").strip()
    if not parser:
        return _fail(
            "queue",
            "queue.parser vazio no adaptador",
            fix=f"python3 {shlex.quote(str(DOCTOR_SCRIPT))} init --repo {shlex.quote(str(repo))}",
        )
    try:
        canonical = sk_queue.normalize_parser_name(parser)
        module = sk_queue.load_parser(canonical)
        options = queue.get("options") or {}
        if hasattr(module, "parser_options"):
            module.parser_options(options)
        selector = _queue_selector(repo, ref, canonical, options, module)
        envelope = sk_queue.resolve_queue(repo, selector)
    except Exception as exc:  # falha de fila vira item, nunca traceback
        message = str(exc) or exc.__class__.__name__
        config_path = repo / ".skipper.toml"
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
                    f"grep -n 'ref' {shlex.quote(str(config_path))}"
                )
                message += (
                    f" (confira queue.ref em {config_path} e as refs listadas "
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
                f"grep -n 'queue' {shlex.quote(str(config_path))}"
            )
        return _fail(
            "queue",
            f"parser {parser!r} não resolveu a fila em {ref or 'diretório'}: {message}",
            fix=fix,
        )
    sha = envelope.get("source_sha") or ""
    sha_note = f" @ {sha[:12]}" if sha else ""
    return _ok(
        "queue",
        f"parser {canonical} resolveu {len(envelope.get('units') or [])} unidade(s) "
        f"em {envelope.get('source_ref') or 'diretório'}{sha_note}",
    )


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
    return items


def cmd_check(args):
    repo = _resolve_repo(args.repo)
    items = run_check(repo)
    code = _exit_code(items)
    payload = {
        "command": "check",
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
        detail = " ".join((proc.stderr or proc.stdout or "").split())[:200]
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


def _check_stop_hook(repo):
    home = _home_dir()
    candidates = []
    if repo is not None:
        candidates.append(repo / ".codex" / "hooks.json")
    home_hooks = home / ".codex" / "hooks.json"
    if home_hooks not in candidates:
        candidates.append(home_hooks)
    target = candidates[0]
    existing = [path for path in candidates if path.is_file()]
    if not existing:
        return _fail(
            "codex_hook_stop",
            f"hook Stop do Codex não configurado (esperado {target})",
            fix=_stop_hook_fix(target),
        )
    chosen = next((path for path in existing if path == target), existing[0])
    try:
        data = json.loads(chosen.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _fail(
            "codex_hook_stop",
            f"hooks.json inválido em {chosen}: {exc}",
            fix=f"python3 -m json.tool {shlex.quote(str(chosen))}",
        )
    commands = _stop_hook_commands(data)
    matching = [
        command for command in commands
        if "sk_codex_quota.py" in command and re.search(r"(?:^|\s)hook(?:\s|$)", command)
    ]
    if not matching:
        return _fail(
            "codex_hook_stop",
            f"hook Stop do Codex ausente em {chosen}",
            fix=_stop_hook_fix(chosen),
        )
    command = matching[0]
    literal = re.search(r"(/[^\s\"']*)sk_codex_quota\.py", command)
    if literal and "$" not in literal.group(1) and "(" not in literal.group(1):
        return _ok("codex_hook_stop", f"hook Stop configurado em {chosen}")
    script_path = str(SCRIPTS_DIR / "sk_codex_quota.py")
    return _warn(
        "codex_hook_stop",
        f"hook Stop presente em {chosen}, mas o caminho do script não é absoluto literal",
        fix=f"ls -l {shlex.quote(script_path)}",
    )


def _check_telegram():
    notify = SCRIPTS_DIR / "notify.sh"
    proc = _run(
        [
            "bash", str(notify), "--project", "Skipper", "--tag", "doctor",
            "--message", "verificacao", "--dry-run",
        ],
        timeout=15,
    )
    if proc is None or proc.returncode != 0:
        detail = ""
        if proc is not None:
            detail = " ".join((proc.stderr or proc.stdout or "").split())[:160]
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
        f"probes Muse não executados pelo doctor; apontados para rodar manualmente: {command}",
    )]


def run_env(repo):
    repo = Path(repo).resolve() if repo is not None else None
    items = []
    if repo is not None and not repo.is_dir():
        items.append(_fail(
            "repo",
            f"repositório não existe ou não é diretório: {repo}",
            fix=f"ls -ld {shlex.quote(str(repo))}",
        ))
        return items
    items.extend(_check_skill_links())
    items.extend(_check_global_agents())
    items.extend(_check_local_agents(repo))
    items.append(_cli_status("gh", check_auth=True))
    for cli in ("opencode", "codex", "muse", "paseo"):
        items.append(_cli_status(cli))
    items.append(_check_stop_hook(repo))
    items.append(_check_telegram())
    items.extend(_check_quota_readers())
    items.extend(_check_muse_probes())
    return items


def cmd_env(args):
    repo = _resolve_repo(args.repo) if args.repo else None
    items = run_env(repo)
    code = _exit_code(items)
    payload = {
        "command": "env",
        "repo": str(repo) if repo is not None else None,
        "skill_repo": str(SKIPPER_ROOT),
        "home": str(_home_dir()),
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
    p_env.add_argument("--json", action="store_true", help="saída JSON")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "init":
        return cmd_init(args)
    if args.command == "check":
        return cmd_check(args)
    if args.command == "env":
        return cmd_env(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())
