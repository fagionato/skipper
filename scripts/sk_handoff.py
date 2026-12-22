#!/usr/bin/env python3
"""Montador dos handoffs do Skipper a partir de `skill/references/handoff-templates.md`.

Uso:
  sk_handoff.py render --config <toml> --role <papel> [--harness <nome>]
                       [--unit-json <envelope S2>] [--var chave=valor ...]
                       [--repo <checkout>]

Imprime a moldura preenchida do papel e falha fechado (saída 2) quando falta placeholder
obrigatório, quando o template tem placeholder desconhecido ou quando um papel que exige o
perfil `android_candidate` é pedido sem `[delivery.android]` configurado. O heading do relatório
final fica nesta constante única para os runners/templates da S3b.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import subprocess
import sys
from pathlib import Path

import sk_config
import sk_queue
import sk_review

REPORT_HEADING = "## Relatório final"
# Caminho apenas calculado no import; o template é lido sob demanda em render_handoff/CLI.
# Os runners usam só constantes e format_trailer, então o runtime copiado não precisa do arquivo.
TEMPLATE_PATH = (
    Path(__file__).resolve().parents[1]
    / "skill"
    / "references"
    / "handoff-templates.md"
)

ROLES = (
    "implementer",
    "implementer_bug",
    "reviewer",
    "reviewer_round",
    "fixer",
    "arbiter_triage",
    "arbiter_criteria",
    "arbiter_briefing",
    "arbiter_structural",
    "final_review",
    "pr_body",
    "run_report",
)

ROLE_CAPS = {
    "implementer": "implementer_kb",
    "implementer_bug": "implementer_kb",
    "fixer": "implementer_kb",
    "reviewer": "reviewer_kb",
    "reviewer_round": "reviewer_kb",
    "final_review": "reviewer_kb",
    "arbiter_triage": "arbiter_kb",
    "arbiter_criteria": "arbiter_kb",
    "arbiter_briefing": "arbiter_kb",
    "arbiter_structural": "arbiter_kb",
}

ROLE_MARKER = re.compile(
    r"<!--\s*role:\s*([a-z_]+)\s*-->\s*```(?:text|markdown)?\n(.*?)\n```\s*<!--\s*/role\s*-->",
    re.S,
)
CONDITIONAL_TAG = re.compile(r"\{\{(#if [^}]+|else|/if)\}\}")
PLACEHOLDER_TOKEN = re.compile(r"\{\{([^{}]+)\}\}")
PLACEHOLDER_KEY = re.compile(r"^([A-Za-z0-9_][A-Za-z0-9_.-]*)(?:\[(\d+)\])?$")
TRUTHY = {"1", "true", "sim", "yes", "on"}


class HandoffError(Exception):
    """Erro de montagem do handoff (falha fechado)."""


def _template_roles(template_path=None) -> dict[str, str]:
    path = Path(template_path) if template_path is not None else TEMPLATE_PATH
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HandoffError(f"não foi possível ler o template {path}: {exc}") from exc
    roles = {}
    for name, block in ROLE_MARKER.findall(text):
        if name in roles:
            raise HandoffError(f"papel repetido no template: {name}")
        roles[name] = block
    if "reviewer_round" not in roles and "reviewer" in roles:
        roles["reviewer_round"] = roles["reviewer"]
    missing = [role for role in ROLES if role not in roles]
    if missing:
        raise HandoffError("papéis ausentes no template: " + ", ".join(missing))
    return roles


def _strip_md_extension(value: str) -> str:
    if "/" in value:
        return value
    return value[:-3] if value.endswith(".md") else value


def _blank(value) -> bool:
    return not isinstance(value, str) or not value.strip()


def _join_pt(items: list[str]) -> str:
    items = [item.strip() for item in items if isinstance(item, str) and item.strip()]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " e " + items[-1]


def _dedupe_docs(values, spec, exclude=()) -> list[str]:
    excluded = {str(spec).strip()} if spec is not None else set()
    for item in exclude or ():
        if isinstance(item, str) and item.strip():
            excluded.add(item.strip())
    result = []
    for value in values or ():
        if not isinstance(value, str):
            continue
        text = value.strip()
        if not text or text in excluded or text in result:
            continue
        result.append(text)
    return result


# E-mail do trailer por runtime que escreve o commit (runner externo ou harness do subagente nativo).
TRAILER_EMAILS = {
    "claude": "noreply@anthropic.com",
    "codex": "noreply@openai.com",
    "opencode": "noreply@opencode.ai",
    "muse": "noreply@meta.com",
    "dsh": "noreply@deepseek.com",
    "antigravity": "noreply@google.com",
}


def format_trailer(config: dict, model: str, runtime: str | None = None) -> str:
    """Formata `[commit].trailer_template` com o modelo real do papel; nunca tem fallback literal.

    `runtime` é quem de fato escreve o commit; só é exigido quando o template usa `{email}`.
    """
    template = ((config.get("commit") or {}).get("trailer_template")) or ""
    if not template:
        raise HandoffError("commit.trailer_template ausente/vazio no adaptador")
    if "{model}" not in template:
        raise HandoffError("commit.trailer_template deve conter {model}")
    if "{email}" in template:
        name = str(runtime or "").strip().casefold()
        email = TRAILER_EMAILS.get("antigravity" if name == "agy" else name)
        if not email:
            raise HandoffError(
                "commit.trailer_template usa {email} e o runtime do commit é "
                f"desconhecido: {name!r} (esperado um de: {', '.join(TRAILER_EMAILS)})"
            )
        template = template.replace("{email}", email)
    return template.replace("{model}", str(model))


def _has_android_candidate(config: dict) -> bool:
    android = (config.get("delivery") or {}).get("android") or {}
    return any(
        bool(android.get(key))
        for key in ("each_sha", "candidate", "integration", "device")
    )


def _format_branches(pattern: str) -> str:
    if not pattern.strip():
        return "<branch>"
    shown = (
        pattern.replace("{num}", "nnn")
        .replace("{slug}", "slug")
        .replace("{harness}", "harness")
        .replace("{id}", "ID")
    )
    return f"<{shown}>"


def _is_truthy(value) -> bool:
    return str(value or "").strip().casefold() in TRUTHY


def _parse_vars(raw_vars) -> dict[str, str]:
    result = {}
    for item in raw_vars or []:
        if "=" not in item:
            raise HandoffError(f"--var inválido (esperado chave=valor): {item!r}")
        key, value = item.split("=", 1)
        key = key.strip()
        if not key:
            raise HandoffError(f"--var inválido (chave vazia): {item!r}")
        result[key] = value
    return result


def _load_unit_json(path, vars_map: dict[str, str]) -> dict | None:
    if path is None:
        return None
    source = Path(path).expanduser()
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise HandoffError(f"não foi possível ler --unit-json {source}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise HandoffError(f"--unit-json {source} não é JSON válido: {exc}") from exc
    if isinstance(data, dict) and "units" in data:
        try:
            sk_queue.validate_envelope(data)
        except ValueError as exc:
            raise HandoffError(str(exc)) from exc
        units = data["units"]
        wanted = vars_map.get("unit.id")
        if wanted:
            matches = [unit for unit in units if unit.get("id") == wanted]
            if not matches:
                raise HandoffError(
                    f"--unit-json não contém a unidade pedida em --var unit.id={wanted}"
                )
            return matches[0]
        if len(units) != 1:
            raise HandoffError(
                "envelope --unit-json com várias unidades; passe --var unit.id=<ID> para escolher"
            )
        return units[0]
    if isinstance(data, dict) and "id" in data and "facets" in data:
        return data
    raise HandoffError("--unit-json precisa ser o envelope S2 (`schema: 1`, `units: [...]`)")


def _review_budget_values(config: dict) -> tuple[int, bool]:
    delivery = config.get("delivery") or {}
    budget = delivery.get("review_budget", 2)
    extra = delivery.get("review_extra_with_author", True)
    if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
        budget = 2
    if type(extra) is not bool:
        extra = True
    return budget, extra


def _review_mode_value(config: dict) -> str:
    delivery = config.get("delivery") or {}
    mode = str(delivery.get("review_mode", "convergence") or "convergence").strip()
    return mode if mode in ("budget", "shadow", "convergence") else "convergence"


def _round_value(vars_map: dict) -> int | None:
    raw = vars_map.get("run.round")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    text = str(raw or "").strip()
    return int(text) if text.isdigit() else None


def _condition_values(config: dict, role: str, harness: str | None, vars_map: dict) -> dict:
    harness_name = (harness or "").strip().casefold()
    harness_cfg = (config.get("harness") or {}).get(harness_name) or {}
    if "reviewer_may_run_tests" in harness_cfg:
        reviewer_may = bool(harness_cfg["reviewer_may_run_tests"])
    else:
        reviewer_may = harness_name == "claude"
    budget, extra = _review_budget_values(config)
    max_rounds = budget + (1 if extra else 0)
    mode = _review_mode_value(config)
    new_mode = mode in ("shadow", "convergence")
    round_val = _round_value(vars_map)
    convergence_mode = new_mode
    full_round3 = (
        new_mode
        and (
            (role in ("reviewer", "reviewer_round") and round_val is not None and round_val >= 3)
            or (role == "final_review" and round_val is not None and round_val >= 2)
        )
    )
    reviewer_round_cond = role == "reviewer_round" and not full_round3
    reviewer_full = role in ("reviewer", "reviewer_round", "final_review") and not reviewer_round_cond
    return {
        "android_candidate": _has_android_candidate(config),
        "reviewer_round": reviewer_round_cond,
        "reviewer_full": reviewer_full,
        "reviewer_full_round3": full_round3,
        "reviewer_needs_tags": (
            new_mode and role in ("reviewer", "reviewer_round", "final_review")
            and round_val is not None and round_val >= 2
        ),
        "convergence_mode": convergence_mode,
        "convergence_shadow": convergence_mode and mode == "shadow",
        "convergence_active": convergence_mode and mode == "convergence",
        "arbiter_structural": role == "arbiter_structural",
        "final_review": role == "final_review",
        "review_extra_with_author": extra,
        "review_budget_nondefault": not (budget == 2 and extra is True),
        "review_round3_extra": max_rounds >= 3 and budget < 3,
        "review_round3_in_budget": budget >= 3,
        "review_no_round3": max_rounds < 3,
        "run.diagnostic": _is_truthy(vars_map.get("run.diagnostic")),
        "run.final_review_correction": _is_truthy(
            vars_map.get("run.final_review_correction")
        ),
        "verify.selected": bool(str(vars_map.get("verify.selected", "")).strip()),
        "harness.reviewer_may_run_tests": reviewer_may,
    }


def _render_conditions(text: str, conditions: dict, unknown: list[str]) -> str:
    """Resolve `{{#if ...}}`/`{{else}}`/`{{/if}}` (tags em linha própria não deixam linha vazia)."""
    stack: list[dict] = []

    def active() -> bool:
        return all(entry["active"] for entry in stack)

    def condition(name: str) -> bool:
        if name not in conditions:
            unknown.append(name)
            return False
        return bool(conditions[name])

    def apply_tag(tag: str):
        if tag.startswith("#if "):
            name = tag[4:].strip()
            parent = active()
            value = condition(name) if parent else False
            stack.append(
                {"parent": parent, "value": value, "active": parent and value, "else": False}
            )
        elif tag == "else":
            if not stack:
                raise HandoffError("template com {{else}} sem {{#if}} correspondente")
            entry = stack[-1]
            if entry["else"]:
                raise HandoffError("template com mais de um {{else}} no mesmo bloco")
            entry["else"] = True
            entry["active"] = entry["parent"] and not entry["value"]
        elif tag == "/if":
            if not stack:
                raise HandoffError("template com {{/if}} sem {{#if}} correspondente")
            stack.pop()

    output = []
    for line in text.splitlines(keepends=True):
        has_newline = line.endswith("\n")
        body = line[:-1] if has_newline else line
        stripped = body.strip()
        only_tag = re.fullmatch(
            r"(\{\{#if [^}]+\}\}|\{\{else\}\}|\{\{/if\}\})(?:\s*(\{\{#if [^}]+\}\}|\{\{else\}\}|\{\{/if\}\}))*",
            stripped,
        )
        if only_tag and stripped:
            for tag in re.findall(r"\{\{(#if [^}]+|else|/if)\}\}", stripped):
                apply_tag(tag)
            continue
        if not stripped:
            if active() and has_newline:
                output.append("\n")
            continue
        cursor = 0
        for match in CONDITIONAL_TAG.finditer(body):
            chunk = body[cursor : match.start()]
            if chunk and active():
                output.append(chunk)
            apply_tag(match.group(1))
            cursor = match.end()
        tail = body[cursor:]
        if tail and active():
            output.append(tail)
        # A quebra de linha pertence ao ramo ativo no fim da linha; uma linha
        # que fecha um bloco condicional ainda termina a linha pendente.
        if has_newline and active():
            output.append("\n")
    if stack:
        raise HandoffError("template com {{#if}} sem {{/if}} correspondente")
    return "".join(output)


def _extract_placeholders(text: str):
    for match in PLACEHOLDER_TOKEN.finditer(text):
        token = match.group(1).strip()
        if token.startswith("#") or token in ("else", "/if"):
            continue
        yield token


def _placeholder_base(token: str) -> tuple[str, int | None]:
    match = PLACEHOLDER_KEY.fullmatch(token)
    if not match:
        raise HandoffError(f"placeholder inválido no template: {{{{{token}}}}}")
    index = int(match.group(2)) if match.group(2) is not None else None
    return match.group(1), index


def _list_value(values, index, key: str, missing: list, config_key: str | None = None) -> str:
    values = list(values or [])
    if not values or any(_blank(item) for item in values):
        missing.append(config_key or key)
        return ""
    if index is None:
        return "\n   ".join(values) if key == "guardrails.reviewer_checks" else " + ".join(values)
    if index >= len(values):
        missing.append(f"{key}[{index}]")
        return ""
    value = values[index]
    if _blank(value):
        missing.append(f"{key}[{index}]")
        return ""
    return value


def _resolve(
    token: str,
    config: dict,
    role: str,
    unit: dict | None,
    vars_map: dict,
    missing: list,
) -> str:
    base, index = _placeholder_base(token)
    docs = config.get("docs") or {}
    guardrails = config.get("guardrails") or {}
    verify = config.get("verify") or {}
    commit = config.get("commit") or {}
    caps = ((config.get("prompt") or {}).get("caps")) or {}
    delivery = config.get("delivery") or {}
    android = (delivery.get("android")) or {}
    branches = config.get("branches") or {}

    # --var tem precedência sobre o restante, inclusive unit.* e config.
    if index is None and base in vars_map:
        value = vars_map[base]
        if value != "":
            return value

    if base == "project.id":
        value = (config.get("project") or {}).get("id", "")
        if _blank(value):
            missing.append("project.id")
        return str(value).strip() if isinstance(value, str) else ""
    if base == "project.name":
        value = (config.get("project") or {}).get("name", "")
        if _blank(value):
            missing.append("project.name")
        return str(value).strip() if isinstance(value, str) else ""
    if base == "project.main_branch":
        value = (config.get("project") or {}).get("main_branch", "")
        if _blank(value):
            missing.append("project.main_branch")
        return str(value).strip() if isinstance(value, str) else ""
    if base.startswith("branches."):
        kind = base.split(".", 1)[1]
        pattern = branches.get(kind, "")
        if _blank(pattern):
            missing.append(base)
            return ""
        return _format_branches(str(pattern).strip())

    def required_text(key: str):
        value = docs.get(key, "")
        if _blank(value):
            missing.append(f"docs.{key}")
            return ""
        return str(value).strip()

    if base == "docs.agent_rules":
        return required_text("agent_rules")
    if base == "docs.agent_rules_name":
        value = required_text("agent_rules")
        return re.split(r"\s|,", value, maxsplit=1)[0] if value else ""
    if base == "docs.spec":
        return required_text("spec")
    if base == "docs.spec_stem":
        value = required_text("spec")
        return _strip_md_extension(value) if value else ""
    if base == "docs.spec_read_protocol":
        return required_text("spec_read_protocol")
    if base == "docs.quality_reuse_rule":
        return required_text("quality_reuse_rule")
    if base == "docs.stories":
        return required_text("stories")
    if base == "docs.bugs":
        return required_text("bugs")
    if base in ("docs.architecture", "docs.development", "docs.quality"):
        key = base.split(".", 1)[1]
        value = docs.get(key, "")
        if not _blank(value):
            return str(value).strip()
        canonical = docs.get("canonical") or []
        if not canonical or any(_blank(item) for item in canonical):
            missing.append("docs.canonical")
            return ""
        for item in canonical:
            stem = _strip_md_extension(str(item)).rsplit("/", 1)[-1].casefold()
            if key in stem:
                return str(item).strip()
        return "os docs canônicos do adaptador"
    if base in (
        "docs.other_docs",
        "docs.other_docs_sentence",
        "docs.reviewer_docs",
        "docs.reviewer_docs_clause",
    ):
        spec = str(docs.get("spec", "")).strip()
        if base in ("docs.other_docs", "docs.other_docs_sentence"):
            named = [
                docs.get("development", ""),
                docs.get("quality", ""),
                docs.get("architecture", ""),
            ]
            if any(isinstance(item, str) and item.strip() for item in named):
                items = _dedupe_docs(named, spec)
            else:
                canonical = docs.get("canonical") or []
                if canonical and any(_blank(item) for item in canonical):
                    missing.append("docs.canonical")
                    return ""
                items = _dedupe_docs(canonical, spec)
            if base == "docs.other_docs":
                return _join_pt(items)
            if not items:
                return ""
            return (
                f"Consulte outras seções de {_join_pt(items)} quando precisar; "
                "não leia\nesses documentos inteiros."
            )
        named = [docs.get("quality", ""), docs.get("development", "")]
        if any(isinstance(item, str) and item.strip() for item in named):
            items = _dedupe_docs(
                named, spec, exclude=(guardrails.get("source"),)
            )
        else:
            canonical = docs.get("canonical") or []
            if not canonical or any(_blank(item) for item in canonical):
                missing.append("docs.canonical")
                return ""
            items = _dedupe_docs(
                canonical, spec, exclude=(guardrails.get("source"),)
            )
        if base == "docs.reviewer_docs":
            return _join_pt(items)
        if not items:
            return ""
        return f"; {_join_pt(items)} só nas seções\nque o diff tocar"
    if base == "docs.learnings_example":
        spec_stem = _strip_md_extension(str(docs.get("spec", "")).strip())
        if _blank(spec_stem):
            missing.append("docs.spec")
            return ""
        architecture = docs.get("architecture", "")
        if not _blank(architecture):
            example = _strip_md_extension(str(architecture).strip())
        else:
            canonical = docs.get("canonical") or []
            if canonical and any(_blank(item) for item in canonical):
                missing.append("docs.canonical")
                return ""
            spec = str(docs.get("spec", "")).strip()
            others = [str(item).strip() for item in canonical if str(item).strip() != spec]
            if not others:
                missing.append("docs.canonical[1]")
                return ""
            example = _strip_md_extension(others[0])
        return f'<{spec_stem} §0 #NNN (resumo) / {example} / ... / "nenhum">'
    if base == "docs.canonical":
        canonical = docs.get("canonical") or []
        if not canonical or any(_blank(item) for item in canonical):
            missing.append("docs.canonical")
            return ""
        if index is not None:
            if index >= len(canonical):
                missing.append(f"docs.canonical[{index}]")
                return ""
            return str(canonical[index]).strip()
        if all(re.fullmatch(r"[A-Za-z0-9_-]+", str(item).strip()) for item in canonical):
            return "/".join(str(item).strip() for item in canonical)
        return ", ".join(str(item).strip() for item in canonical)
    if base == "docs.canonical_stems":
        canonical = docs.get("canonical") or []
        if not canonical or any(_blank(item) for item in canonical):
            missing.append("docs.canonical")
            return ""
        stems = [_strip_md_extension(str(item).strip()) for item in canonical]
        if index is not None:
            if index >= len(stems):
                missing.append(f"docs.canonical_stems[{index}]")
                return ""
            return stems[index]
        looks_like_path = any("/" in item for item in stems)
        if looks_like_path:
            return ", ".join(stems)
        if len(stems) >= 2:
            return "/".join(stems[:-1]) + "/\n  " + stems[-1]
        return stems[0]
    if base == "docs.canonical_short":
        canonical = docs.get("canonical") or []
        if not canonical or any(_blank(item) for item in canonical):
            missing.append("docs.canonical")
            return ""
        stems = [_strip_md_extension(str(item).strip()) for item in canonical]
        if len(stems) < 2:
            missing.append("docs.canonical[1]")
            return ""
        if any("/" in item for item in stems):
            return stems[0] + ", " + stems[1] + ", …"
        return stems[0] + "/" + stems[1] + "/…"

    if base == "guardrails.source":
        value = guardrails.get("source", "")
        if _blank(value):
            missing.append("guardrails.source")
            return ""
        return str(value).strip()
    if base == "guardrails.reviewer_checks":
        return _list_value(
            guardrails.get("reviewer_checks") or [],
            index,
            base,
            missing,
            "guardrails.reviewer_checks",
        )

    if base == "commit.lang":
        value = commit.get("lang", "")
        if _blank(value):
            missing.append("commit.lang")
            return ""
        return str(value).strip()
    if base == "commit.trailer_template":
        value = commit.get("trailer_template", "")
        if _blank(value):
            missing.append("commit.trailer_template")
            return ""
        return str(value).strip()
    if base == "commit.trailer":
        template = commit.get("trailer_template", "")
        if _blank(template):
            missing.append("commit.trailer_template")
            return ""
        model = vars_map.get("model", "").strip()
        if model:
            runtime = vars_map.get("runner", "").strip() or vars_map.get("harness", "")
            return format_trailer(config, model, runtime)
        return "<trailer>"

    if base.startswith("prompt.caps."):
        key = base.split(".", 2)[2]
        if key not in caps:
            missing.append(base)
            return ""
        return str(caps[key])

    if base == "verify.bootstrap":
        return _list_value(
            verify.get("bootstrap") or [], index, base, missing, "verify.bootstrap"
        )
    if base == "verify.build":
        value = verify.get("build", "")
        if _blank(value):
            missing.append("verify.build")
            return ""
        return str(value).strip()
    if base == "verify.focused":
        value = verify.get("focused", "")
        if _blank(value):
            missing.append("verify.focused")
            return ""
        return str(value).strip()
    if base == "verify.full":
        value = verify.get("full", "")
        if _blank(value):
            missing.append("verify.full")
            return ""
        return str(value).strip()
    if base == "verify.focused_short":
        value = verify.get("focused", "")
        if _blank(value):
            missing.append("verify.focused")
            return ""
        value = str(value).strip()
        marker = value.find("TEST_ONLY=")
        if marker != -1:
            return value[: marker + len("TEST_ONLY=")] + "..."
        return value
    if base == "verify.focused_label":
        value = verify.get("focused", "")
        if _blank(value):
            missing.append("verify.focused")
            return ""
        return "TEST_ONLY" if "TEST_ONLY" in str(value) else "testes focados"
    if base == "verify.long_cmd_timeout_s":
        return str(verify.get("long_cmd_timeout_s", ""))
    if base == "verify.long_cmd_timeout_ms":
        seconds = verify.get("long_cmd_timeout_s")
        if not seconds:
            missing.append("verify.long_cmd_timeout_s")
            return ""
        return str(int(seconds) * 1000)
    if base == "verify.selected":
        # Opcional: o orquestrador preenche via --var com os alvos do `sk_tests.py select`.
        return str(vars_map.get("verify.selected") or "").strip()
    if base == "verify.long_cmds":
        build = verify.get("build", "")
        focused = verify.get("focused", "")
        if _blank(build):
            missing.append("verify.build")
        if _blank(focused):
            missing.append("verify.focused")
        if _blank(build) or _blank(focused):
            return ""
        build = str(build).strip()
        focused = str(focused).strip()
        focused_short = (
            focused[: focused.find("TEST_ONLY=") + len("TEST_ONLY=")] + "..."
            if "TEST_ONLY=" in focused
            else focused
        )
        return f"`{build}`, `{focused_short}`"

    if base == "delivery.review_budget":
        value = delivery.get("review_budget")
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            missing.append("delivery.review_budget")
            return ""
        return str(value)
    if base in ("review.rounds_phrase", "review.budget_line"):
        budget, extra = _review_budget_values(config)
        if base == "review.rounds_phrase":
            max_rounds = budget + (1 if extra else 0)
            if max_rounds <= 1:
                return "1"
            if max_rounds == 2:
                return "2"
            if max_rounds == 3:
                return "2 ou 3"
            return f"2 a {max_rounds}"
        if extra:
            return (
                f"até {budget} rodada(s); a rodada extra ({budget}+1) só com "
                "aprovação explícita do autor"
            )
        return f"até {budget} rodada(s); sem rodada extra"

    if base.startswith("delivery.android."):
        key = base.split(".", 2)[2]
        if key not in android:
            missing.append(base)
            return ""
        value = android[key]
        if isinstance(value, list):
            if not value or any(_blank(item) for item in value):
                missing.append("delivery.android." + key)
                return ""
            if index is not None:
                if index >= len(value):
                    missing.append(f"{base}[{index}]")
                    return ""
                item = value[index]
                if _blank(item):
                    missing.append(f"{base}[{index}]")
                    return ""
                return str(item).strip()
            return " + ".join(f"`{str(item).strip()}`" for item in value)
        if value is None or (isinstance(value, str) and _blank(value)):
            missing.append("delivery.android." + key)
            return ""
        return str(value).strip()

    if base == "harness.reviewer_may_run_tests":
        # Usado sobretudo como condição; como placeholder devolve texto vazio e não quebra.
        return ""

    if base.startswith("unit."):
        return _resolve_unit(base, role, unit, vars_map, config, missing)
    if base.startswith("run."):
        return _resolve_run(base, role, config, vars_map, missing)

    raise HandoffError(f"placeholder desconhecido no template: {{{{{token}}}}}")


def _resolve_unit(base, role, unit, vars_map, config, missing) -> str:
    unit = unit or {}
    facets = unit.get("facets") or {}
    extra = unit.get("extra") or {}
    docs = config.get("docs") or {}
    if base == "unit.id":
        if unit.get("id"):
            return str(unit["id"])
        if role == "implementer_bug":
            return "<BUG-NNN>"
        if role == "final_review":
            return "<ID>"
        return "<US-NNN>"
    if base == "unit.title":
        return str(unit.get("title") or "<título>")
    if base == "unit.label":
        if unit.get("id"):
            return f"{unit['id']} — {unit.get('title') or '<título>'}"
        if role == "implementer_bug":
            return "<BUG-NNN — título>"
        if role == "final_review":
            return "<ID — título>"
        return "<US-NNN — título>"
    if base == "unit.kind":
        return str(unit.get("kind") or "<kind>")
    if base == "unit.platform":
        value = facets.get("platform") or ""
        if value:
            return str(value)
        return "<ios|android>" if _has_android_candidate(config) else "<plataforma>"
    if base == "unit.phase":
        value = facets.get("phase") or extra.get("phase") or ""
        return str(value) if value else "<...>"
    if base == "unit.refs":
        value = extra.get("refs") or ""
        return str(value) if value else "§x.y"
    if base == "unit.spec_refs":
        value = extra.get("spec_refs") or ""
        return str(value) if value else "§x.y da US"
    if base == "unit.risk":
        value = (unit.get("risk") or {}).get("level") or ""
        return str(value) if value else "<normal/alto>"
    if base == "unit.open_marker":
        return "[ ]"
    if base == "unit.done_marker":
        return "[x]"
    if base == "unit.open_criteria":
        return "<lista dos `[ ]`>"
    if base == "unit.block":
        if isinstance(unit.get("block"), str) and unit["block"].strip():
            return unit["block"].strip()
        if role == "implementer":
            return (
                f"<bloco da US colado literal de {docs.get('stories', '')}, "
                "com casos de borda e notas>"
            )
        if role == "implementer_bug":
            return f"<bloco do bug colado literal de {docs.get('bugs', '')}>"
        return "<bloco da US colado literal, com casos de borda>"
    raise HandoffError(f"placeholder desconhecido no template: {{{{{base}}}}}")


RUNTIME_DEFAULTS = {
    "run.worktree": "<WT absoluto>",
    "run.wt": "<WT>",
    "run.branch": "<branch>",
    "run.round": "<n>",
    "run.previous_sha": "<sha da rodada anterior>",
    "run.previous_review_sha": "<sha anterior>",
    "run.constraints": "<state.constraints literal>",
    "run.context": "<trecho pertinente do contexto do run>",
    "run.context_name": "contexto do run",
    "run.directed_reading": "<campo 7 do briefing: documento § seção — por que importa aqui>",
    "run.non_objectives": "<campo 5>",
    "run.rejected_findings": "<achados já rejeitados no contexto do run>",
    "run.android_brief_context": "os artefatos e fixtures de referência do pacote",
    "run.evidence": "<build e testes focados: comandos + resultado; `sk_unit.py hygiene` ok>",
    "run.accepted_findings": "<somente os aceitos, copiados literalmente do revisor, com a nota de triagem se houver>",
    "run.accepted_refs": "<lista com ref>",
    "run.decisions_and_non_objectives": "<literais>",
    "run.breaker_signals": "<sinais que abriram o disjuntor (B1..B4, rodada, achados)>",
    "run.cycle_history": "<histórico do ciclo: rodadas, achados com ids/tags/desfecho, correções>",
    "run.convergence_section": "<tabela por rodada B/M/N, escopo, ticket converge, disjuntores e informativos>",
    "run.previous_findings": "<achados anteriores com id, severidade, tags e veredito>",
    "run.focus": "<<CAMPO 9>>",
    "run.rejected_refs": "<achados rejeitados da rodada anterior com motivo>",
    "run.correction_commits": "<commits de correção desde a rodada anterior>",
    "run.finding_severity": "<severidade>",
    "run.finding_location": "<arquivo:linha>",
    "run.finding_text": "<texto literal do revisor>",
    "run.rejection_reason": "<motivo>",
    "run.full_suite_result": "<resultado; caminho do run.json; flakes>",
    "run.criterion": "<critério literal>",
    "run.criterion_evidence": "<teste/comando/arquivo:linha>",
    "run.read_checkout": "<caminho com origin/<main_branch> atual>",
    "run.queue_summary": "<IDs, títulos, fase, critérios abertos>",
    "run.pr_repo": "<repositório>",
    "run.pr_id": "<pr_id>",
    "run.candidate_id": "<candidate_id>",
    "run.head_sha": "<SHA completo>",
    "run.base_sha": "<SHA completo incorporado>",
    "run.brief_excerpt": "<conteúdo/trecho do brief compilado>",
    "run.correction_sha": "<sha>",
    "run.accepted_previous": "<lista com ref>",
    "run.rejected_previous": "<lista com motivo>",
    "run.pr_changes": "<2–4 bullets por área>",
    "run.criteria_evidence": "<critério> → <evidência: teste/comando/arquivo:linha>",
    "run.gate_result": "<verde / retry registrado: ...>",
    "run.arbiter_outcome": "<critérios comprovados / divergência e como foi resolvida>",
    "run.implementation_summary": "<papel/modelo/esforço conforme perfil do run>",
    "run.review_meta": "<harness/modelo/esforço>",
    "run.review_round1": "<n achados>",
    "run.review_accepted": "<lista>",
    "run.review_rejected": "<achado — motivo>",
    "run.review_final_id": "<review_id>",
    "run.review_final_outcome": "<veredito, achados,\n  aceitos/rejeitados>",
    "run.review_final_correction": "<fechamento + auditoria completa>",
    "run.review_round2": "<fechamento>",
    "run.review_round2_diff": "<sha>..<sha>",
    "run.review_round3": "<fechamento — aprovação registrada\n  no registro da rodada>",
    "run.rejected_majors": "<achado — motivo da rejeição — árbitro: confirmou/não houve> (ou \"nenhum\")",
    "run.base_commit": "<sha>",
    "run.authorization_date": "<data>",
    "run.run_id": "<run-id>",
    "run.scope": "<input>",
    "run.period": "<início>→<fim>",
    "run.result_summary": "<x US mergeadas / y aguardando autor / z puladas (já entregues)>",
    "run.outcome": "<desfecho>",
    "run.summary": "<3–6 bullets: funcionalidades, docs canônicos atualizados, decisões registradas>",
    "run.pending_line": "<US>: <pergunta/QA/asset> — <o que fazer>",
    "run.rejected_majors_line": "<unidade> — PR #<n> — <achado> — <motivo> (ou \"nenhum\")",
    "run.new_bug_runbook": "<runbook>",
    "run.metrics_output": (
        '<saída de `sk_metrics.py report --run "$RUN_DIR"`: tokens por papel e por unidade, achados aceitos/\n'
        "rejeitados por severidade, rodadas; fontes sem leitura aparecem como indisponíveis, não como zero>"
    ),
    "run.another_run": "<sim/não (motivo)>",
}


def _resolve_run(base, role, config, vars_map, missing) -> str:
    if base in vars_map:
        return vars_map[base]
    docs = config.get("docs") or {}
    if base == "run.context":
        run_context = str(docs.get("run_context") or "").strip()
        if run_context:
            return f"<trecho pertinente do {run_context}>"
        return RUNTIME_DEFAULTS["run.context"]
    if base == "run.context_name":
        run_context = str(docs.get("run_context") or "").strip()
        return run_context or RUNTIME_DEFAULTS["run.context_name"]
    if base == "run.rejected_findings":
        run_context = str(docs.get("run_context") or "").strip()
        if run_context:
            return f"<{run_context} § Achados rejeitados>"
        return RUNTIME_DEFAULTS["run.rejected_findings"]
    if base == "run.decisions":
        if role in ("reviewer", "reviewer_round", "final_review"):
            return "<campo 8 do briefing + state.decisions da unidade, literais>"
        return "<literais>"
    if base == "run.pr_number":
        if role == "final_review":
            return "<número>"
        return "<n>"
    if base == "run.pending":
        if role == "pr_body":
            return "<QA do autor: checklist resumido / asset: ...>"
        return "<pendência se houver>"
    if base == "run.main_initial_verification":
        main = (config.get("project") or {}).get("main_branch") or "main"
        return f"<sha origin/{main}>"
    if base == "run.read_checkout":
        main = (config.get("project") or {}).get("main_branch") or "main"
        return f"<caminho com origin/{main} atual>"
    if base == "run.implementation_summary":
        return RUNTIME_DEFAULTS[base]
    if base in RUNTIME_DEFAULTS:
        return RUNTIME_DEFAULTS[base]
    # Placeholders run.* vindos de --var já foram tratados acima; um run.* novo
    # sem default é preenchido pelo orquestrador via --var.
    return f"<<{base[4:].upper()}>>"


KNOWN_BASE_KEYS = set(RUNTIME_DEFAULTS) | {
    "project.id",
    "project.name",
    "project.main_branch",
    "branches.story",
    "branches.bug",
    "branches.task",
    "branches.spike",
    "branches.docs",
    "docs.agent_rules",
    "docs.agent_rules_name",
    "docs.spec",
    "docs.spec_stem",
    "docs.spec_read_protocol",
    "docs.quality_reuse_rule",
    "docs.stories",
    "docs.bugs",
    "docs.architecture",
    "docs.development",
    "docs.quality",
    "docs.other_docs",
    "docs.other_docs_sentence",
    "docs.reviewer_docs",
    "docs.reviewer_docs_clause",
    "docs.learnings_example",
    "docs.canonical",
    "docs.canonical_stems",
    "docs.canonical_short",
    "guardrails.source",
    "guardrails.reviewer_checks",
    "commit.lang",
    "commit.trailer",
    "commit.trailer_template",
    "prompt.caps.briefing_lines",
    "prompt.caps.implementer_kb",
    "prompt.caps.reviewer_kb",
    "prompt.caps.arbiter_kb",
    "verify.bootstrap",
    "verify.build",
    "verify.focused",
    "verify.focused_short",
    "verify.focused_label",
    "verify.full",
    "verify.long_cmd_timeout_s",
    "verify.long_cmd_timeout_ms",
    "verify.long_cmds",
    "verify.selected",
    "delivery.review_budget",
    "delivery.review_mode",
    "delivery.review_hard_cap",
    "delivery.review_total_cap",
    "review.rounds_phrase",
    "review.budget_line",
    "delivery.android.each_sha",
    "delivery.android.candidate",
    "delivery.android.integration",
    "delivery.android.device",
    "delivery.android.device_lock_script",
    "delivery.android.build",
    "delivery.android.brief_max_tokens",
    "delivery.android.candidate_timeout_s",
    "harness.reviewer_may_run_tests",
    "unit.id",
    "unit.title",
    "unit.label",
    "unit.kind",
    "unit.platform",
    "unit.phase",
    "unit.refs",
    "unit.spec_refs",
    "unit.risk",
    "unit.open_criteria",
    "unit.open_marker",
    "unit.done_marker",
    "unit.block",
    "run.decisions",
    "run.pr_number",
    "run.pending",
    "run.main_initial_verification",
    "run.context",
    "run.rejected_findings",
    "run.diagnostic",
    "run.final_review_correction",
}

KNOWN_CONDITIONS = {
    "android_candidate",
    "reviewer_round",
    "reviewer_full",
    "reviewer_full_round3",
    "reviewer_needs_tags",
    "convergence_mode",
    "convergence_shadow",
    "convergence_active",
    "arbiter_structural",
    "final_review",
    "review_extra_with_author",
    "review_budget_nondefault",
    "review_round3_extra",
    "review_round3_in_budget",
    "review_no_round3",
    "run.diagnostic",
    "run.final_review_correction",
    "verify.selected",
    "harness.reviewer_may_run_tests",
}


def _validate_template_text(text: str) -> None:
    unknown_conditions = []
    for match in CONDITIONAL_TAG.finditer(text):
        tag = match.group(1)
        if tag.startswith("#if "):
            name = tag[4:].strip()
            if name not in KNOWN_CONDITIONS:
                unknown_conditions.append(name)
    if unknown_conditions:
        raise HandoffError(
            "condições desconhecidas no template: "
            + ", ".join(sorted(set(unknown_conditions)))
        )
    unknown_placeholders = []
    for token in _extract_placeholders(text):
        match = PLACEHOLDER_KEY.fullmatch(token)
        if not match or match.group(1) not in KNOWN_BASE_KEYS:
            unknown_placeholders.append(token)
    if unknown_placeholders:
        names = []
        for token in unknown_placeholders:
            if token not in names:
                names.append(token)
        raise HandoffError(
            "placeholder(s) desconhecido(s) no template: " + ", ".join(names)
        )


def _missing_docs_paths(config: dict, repo) -> list[str]:
    root = Path(repo).expanduser().resolve()
    if not root.is_dir():
        return [f"--repo inexistente ({root})"]
    docs = config.get("docs") or {}
    missing = []
    candidates = (
        ("docs.agent_rules", docs.get("agent_rules", ""), True),
        ("docs.spec", docs.get("spec", ""), False),
        ("docs.stories", docs.get("stories", ""), False),
        ("docs.bugs", docs.get("bugs", ""), False),
    )
    candidates = list(candidates) + [
        ("docs.architecture", docs.get("architecture", ""), False),
        ("docs.development", docs.get("development", ""), False),
        ("docs.quality", docs.get("quality", ""), False),
    ]
    for key, value, take_token in candidates:
        if not value.strip():
            continue
        rel = re.split(r"\s|,", value.strip(), maxsplit=1)[0] if take_token else value.strip()
        if not (root / rel).exists():
            missing.append(f"{key} ({rel})")
    for index, item in enumerate(docs.get("canonical") or []):
        looks_like_path = "/" in item or bool(
            re.search(r"\.[A-Za-z0-9]{1,6}$", item)
        )
        if looks_like_path and not (root / item).exists():
            missing.append(f"docs.canonical[{index}] ({item})")
    return missing



# ---------------------------------------------------------------- estado do run -> prompt


def _state_from_run(run_dir):
    path = Path(run_dir).expanduser().resolve()
    state_path = path / "state.json"
    if not state_path.is_file():
        raise HandoffError(f"state.json não encontrado em {path}")
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HandoffError(f"state.json ilegível em {path}: {exc}") from exc
    if not isinstance(state, dict):
        raise HandoffError(f"state.json inválido em {path}")
    return path, state


def _select_state_unit(state, unit_id):
    units = [u for u in state.get("queue") or [] if isinstance(u, dict)]
    wanted = str(unit_id or "").strip()
    if wanted:
        found = [u for u in units if str(u.get("id") or "") == wanted]
        if not found:
            found = [
                u for u in units
                if str(u.get("id") or "").upper() == wanted.upper()
            ]
        if not found:
            raise HandoffError(f"unidade {wanted!r} não pertence à fila do run")
        return found[0]
    if len(units) != 1:
        raise HandoffError("--run com várias unidades exige --unit <ID>")
    return units[0]


def _envelope_unit(run_path, unit_id):
    path = run_path / "queue-origin-main.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HandoffError(f"queue-origin-main.json ilegível em {run_path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != 1:
        return None
    for unit in data.get("units") or []:
        if isinstance(unit, dict) and str(unit.get("id") or "") == str(unit_id):
            return copy.deepcopy(unit)
    return None


def _state_unit_view(run_path, state, item):
    unit_id = str(item.get("id") or "")
    env_unit = _envelope_unit(run_path, unit_id)
    view = env_unit if isinstance(env_unit, dict) else {}
    facets = dict(view.get("facets") or {})
    if item.get("platform") is not None:
        facets["platform"] = item.get("platform") or ""
    if item.get("phase"):
        facets["phase"] = item.get("phase")
    if "phase" not in facets or facets.get("phase") is None:
        facets["phase"] = item.get("phase") or ""
    for key in ("foundation", "opus", "opus_marker"):
        if key not in facets:
            facets[key] = bool(item.get(key, False))
    risk = dict(view.get("risk") or {})
    risk_level = "complexo" if item.get("risk") == "alto" else risk.get("level") or "normal"
    if risk_level not in ("normal", "complexo"):
        risk_level = "complexo" if item.get("risk") == "alto" else "normal"
    risk["level"] = risk_level
    risk.setdefault("source", item.get("risk_source") or "run")
    risk.setdefault("reasons", list(item.get("risk_reasons") or []))
    extra = dict(view.get("extra") or {})
    if item.get("phase"):
        extra["phase"] = item.get("phase")
    view.update(
        {
            "id": unit_id,
            "title": item.get("title") or view.get("title") or "",
            "kind": item.get("kind") or view.get("kind") or "story",
            "facets": facets,
            "risk": risk,
            "extra": extra,
        }
    )
    return view


def _briefing_lines(text, unit_id):
    lines = text.splitlines()
    wanted = str(unit_id or "").casefold()
    starts = [
        index
        for index, line in enumerate(lines)
        if line.lstrip().startswith("#") and wanted and wanted in line.casefold()
    ]
    if not starts:
        return lines
    start = starts[0]
    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line.lstrip().startswith("#"):
            end = index
            break
    return lines[start:end]


_LABEL_PATTERNS = {
    5: re.compile(r"^(?:não[- ]objetivos|nao[- ]objetivos)\s*:\s*", re.IGNORECASE),
    9: re.compile(
        r"^(?:risco\s*(?:/|e)\s*foco\s+da\s+revis[aã]o|campo\s*9|foco\s+da\s+revis[aã]o)[^:]*:\s*",
        re.IGNORECASE,
    ),
}


def _briefing_field(text, unit_id, number):
    lines = _briefing_lines(text, unit_id)
    marker = re.compile(rf"^\s*{number}\.\s*(.*)$")
    for index, line in enumerate(lines):
        match = marker.match(line)
        if not match:
            continue
        parts = [match.group(1).strip()]
        for following in lines[index + 1:]:
            if re.match(r"^\s*\d+\.\s", following) or following.lstrip().startswith("#"):
                break
            if not following.strip():
                if len(parts) > 1:
                    break
                continue
            parts.append(following.strip())
        value = " ".join(part for part in parts if part).strip()
        if number in _LABEL_PATTERNS:
            value = _LABEL_PATTERNS[number].sub("", value).strip()
        if value:
            return value
    return None


def _context_rejected_findings(run_path):
    path = run_path / "CONTEXTO.md"
    if not path.is_file():
        return None
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    captured, output = False, []
    for line in lines:
        if line.startswith("## "):
            if captured:
                break
            captured = "achados rejeitados" in line.casefold()
            continue
        if captured and line.strip():
            output.append(line.rstrip())
    value = "\n".join(output).strip()
    return value or None


def _review_rounds(state, unit_id):
    entry = (state.get("reviews") or {}).get(unit_id)
    if not isinstance(entry, dict):
        return []
    cycles = entry.get("cycles") or []
    cycle = cycles[-1] if cycles and isinstance(cycles[-1], dict) else {}
    return [r for r in cycle.get("rounds") or [] if isinstance(r, dict)]


def _git_output(worktree, *args):
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree), *args],
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise HandoffError(f"git indisponível: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        suffix = f": {detail[-1][:200]}" if detail else ""
        raise HandoffError(
            f"git {' '.join(args)} falhou em {worktree}{suffix}"
        )
    return (proc.stdout or "").strip()


def _review_round_for_delivery(review, reviews, seen=None):
    correction = review.get("correction_round")
    if isinstance(correction, int) and not isinstance(correction, bool) and correction >= 1:
        return correction
    by_id = {r.get("id"): r for r in reviews if isinstance(r, dict) and r.get("id")}
    previous_id = review.get("correction_of")
    if previous_id and previous_id in by_id:
        seen = set(seen or ())
        if previous_id not in seen and previous_id != review.get("id"):
            seen.add(review.get("id"))
            return _review_round_for_delivery(by_id[previous_id], reviews, seen) + 1
    return 1


def _format_previous_findings(round_record, round_no):
    findings = sk_review_findings(round_record)
    if not findings:
        return "nenhum"
    verdicts = {}
    triage = round_record.get("triage") if isinstance(round_record, dict) else None
    items = triage.get("findings") if isinstance(triage, dict) else triage
    for item in items or []:
        if isinstance(item, dict) and item.get("id"):
            verdicts[str(item["id"])] = item.get("verdict")
    lines = []
    for item in findings:
        fid = str(item.get("id") or "?")
        tags = ", ".join(item.get("tags") or []) or "-"
        verdict = verdicts.get(fid) or "sem triagem"
        parent = item.get("parent") or "-"
        lines.append(
            f"- {fid} [{item.get('severity')}] veredito={verdict} tags={tags} "
            f"parent={parent} {item.get('file')}:{item.get('line')}"
        )
    return "\n".join(lines) if lines else "nenhum"


def _format_legacy_final_findings(delivery):
    """Achados da última revisão final feita em `budget`, que não tem ids estruturados."""
    previous = next(
        (
            r for r in reversed(delivery.get("reviews") or [])
            if isinstance(r, dict) and r.get("status") == "completed"
            and isinstance(r.get("triage"), dict)
        ),
        None,
    )
    findings = ((previous or {}).get("triage") or {}).get("findings") or []
    if not findings:
        return "nenhum"
    return (
        "rodada anterior em modo budget, sem ids estruturados: o que seguir aberto entra com a "
        "tag `novo` e `parent: null`\n"
        f"Aceitos:\n{_format_findings(findings, True)}\n"
        f"Rejeitados:\n{_format_findings(findings, False)}"
    )


def sk_review_findings(record):
    if not isinstance(record, dict):
        return []
    findings = record.get("findings_structured")
    return findings if isinstance(findings, list) else []


def _breaker_signals_text(cycle):
    breakers = []
    if isinstance(cycle, dict):
        breakers = [
            item
            for item in (cycle.get("breakers") or []) + (cycle.get("shadow_breakers") or [])
            if isinstance(item, dict)
        ]
    if not breakers:
        return "nenhum disjuntor registrado no ciclo"
    lines = []
    for item in breakers:
        signals = ", ".join(item.get("signals") or [])
        lines.append(
            f"- {item.get('id')}: sinais={signals} rodada={item.get('round')} "
            f"head={item.get('head_sha')} aberto_em={item.get('opened_at')} "
            f"veredito={item.get('verdict')} fechado_por={item.get('closed_by')} "
            f"fechado_em={item.get('closed_at')} head_drifted={bool(item.get('head_drifted'))}"
        )
    return "\n".join(lines)


def _cycle_history_text(entry):
    if not isinstance(entry, dict):
        return "sem histórico de revisão"
    lines = []
    cycles = entry.get("cycles") or []
    for cycle in cycles:
        if not isinstance(cycle, dict):
            continue
        lines.append(
            f"Ciclo {cycle.get('cycle')} (aberto {cycle.get('opened_at')})"
            + (
                f" diagnóstico={json.dumps(cycle.get('diagnosis'), ensure_ascii=False)}"
                if cycle.get("diagnosis")
                else ""
            )
        )
        for record in cycle.get("rounds") or []:
            if not isinstance(record, dict):
                continue
            findings = sk_review_findings(record)
            triage = record.get("triage")
            verdicts = {}
            items = triage.get("findings") if isinstance(triage, dict) else triage
            for item in items or []:
                if isinstance(item, dict) and item.get("id"):
                    verdicts[str(item["id"])] = item.get("verdict")
            summary = ", ".join(
                f"{item.get('id')}[{item.get('severity')}|"
                f"{'+'.join(item.get('tags') or []) or '-'}|"
                f"{verdicts.get(str(item.get('id')), 'sem triagem')}]"
                for item in findings
            ) or "sem achados estruturados"
            lines.append(
                f"- R{record.get('round')}: status={record.get('status')} "
                f"resultado={record.get('result')} audit_mode={record.get('audit_mode')} "
                f"head_sha={record.get('head_sha')} short_circuit={bool(record.get('short_circuit'))} "
                f"achados: {summary}"
            )
        for breaker in (cycle.get("breakers") or []) + (cycle.get("shadow_breakers") or []):
            if isinstance(breaker, dict):
                lines.append(
                    f"- disjuntor {breaker.get('id')}: sinais={breaker.get('signals')} "
                    f"rodada={breaker.get('round')} veredito={breaker.get('verdict')} "
                    f"fechado_por={breaker.get('closed_by')} head_drifted={bool(breaker.get('head_drifted'))}"
                )
    return "\n".join(lines) if lines else "sem histórico de revisão"


def _round_findings(item, round_no):
    findings, seen, review_rounds = [], set(), {}

    def add(entry, extra=None):
        if not isinstance(entry, dict):
            return
        merged = dict(entry)
        if extra:
            merged.update(extra)
        key = (
            str(merged.get("severity") or ""),
            str(merged.get("ref") or ""),
            str(merged.get("verdict") or ""),
            str(merged.get("motivo") or ""),
        )
        if key in seen:
            return
        seen.add(key)
        findings.append(merged)

    delivery = item.get("delivery") if isinstance(item.get("delivery"), dict) else {}
    reviews = [r for r in (delivery.get("reviews") or []) if isinstance(r, dict)]
    for review in reviews:
        triage = review.get("triage") if isinstance(review.get("triage"), dict) else {}
        items = triage.get("findings") if isinstance(triage, dict) else None
        if items:
            review_rounds[review.get("id")] = _review_round_for_delivery(review, reviews)
    unrounded = []
    for entry in item.get("findings") or []:
        if not isinstance(entry, dict):
            continue
        raw_round = entry.get("round")
        if isinstance(raw_round, bool):
            continue
        if isinstance(raw_round, str) and raw_round.strip().isdigit():
            raw_round = int(raw_round.strip())
        if raw_round is None:
            if entry.get("review_id") in review_rounds:
                raw_round = review_rounds[entry["review_id"]]
            else:
                unrounded.append(entry)
        if raw_round == round_no:
            add(entry)
    if not findings and unrounded:
        if round_no != 1:
            raise HandoffError(
                f"achados sem campo `round` no estado não podem ser atribuídos com segurança "
                f"à rodada {round_no}; registre `round` em queue.<i>.findings para montar "
                f"reviewer_round da rodada {round_no + 1}"
            )
        # Estado antigo/manual sem campo `round`: sem ambiguidade apenas na rodada 1.
        for entry in unrounded:
            add(entry)
    for review in reviews:
        triage = review.get("triage") if isinstance(review.get("triage"), dict) else {}
        items = triage.get("findings") if isinstance(triage, dict) else None
        if not items or review_rounds.get(review.get("id")) != round_no:
            continue
        for entry in items:
            add(entry, {"round": round_no, "review_id": review.get("id")})
    return findings


def _format_findings(findings, accepted):
    selected = []
    for entry in findings:
        verdict = str(entry.get("verdict") or "").strip().casefold()
        is_accepted = verdict.startswith("aceit") or verdict.startswith("accept")
        if is_accepted != accepted:
            continue
        severity = str(entry.get("severity") or "?").strip().lower() or "?"
        ref = str(entry.get("ref") or "?").strip() or "?"
        motive = str(entry.get("motivo") or "").strip()
        line = f"- [{severity}] {ref}"
        if motive:
            line += f" — {motive}"
        selected.append(line)
    return "\n".join(selected) if selected else "nenhum"


def _unit_decisions(state, unit_id):
    raw = state.get("decisions")
    if not isinstance(raw, list) or not raw:
        return "nenhuma"
    matching = []
    for entry in raw:
        if not isinstance(entry, dict):
            matching.append(entry)
            continue
        unit = str(entry.get("unit") or "").strip()
        if not unit or unit.upper() == str(unit_id).upper():
            matching.append(entry)
    if not matching:
        return "nenhuma"
    return json.dumps(matching, ensure_ascii=False)


def _resolve_brief_excerpt(run_path, item, overrides):
    explicit = str(overrides.get("run.brief_excerpt") or "").strip()
    if explicit:
        return explicit
    unit_id = str(item.get("id") or "")
    candidates = []
    if isinstance(item.get("brief_path"), str) and item["brief_path"].strip():
        candidates.append(Path(item["brief_path"]).expanduser())
    candidates.extend(
        [
            run_path / f"brief-{unit_id.lower()}.md",
            run_path / f"brief-{unit_id}.md",
            run_path / "briefing.md",
        ]
    )
    raw_brief = str(item.get("brief_path") or "").strip()
    normalized = []
    for path in candidates:
        if not path.is_absolute() and raw_brief and path == Path(raw_brief).expanduser():
            path = run_path / path
        normalized.append(path)
    for path in normalized:
        if path.is_file():
            try:
                content = path.read_text(encoding="utf-8").strip()
            except OSError as exc:
                raise HandoffError(f"brief ilegível em {path}: {exc}") from exc
            return f"`{path}`\n{content}"
        if raw_brief and str(path) in {raw_brief, str(Path(raw_brief).expanduser())}:
            # Caminho registrado no estado pode ser lido pelo revisor mesmo se o
            # arquivo estiver fora do run dir; use-o como referência explícita.
            return f"`{path}`"
    return None


def _unit_block(run_path, state, item, overrides, block_file, config_path, config):
    explicit = str(overrides.get("unit.block") or "").strip()
    if explicit:
        return explicit
    for key in ("block", "unit_block"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if block_file:
        path = Path(block_file).expanduser()
        if not path.is_file():
            raise HandoffError(f"--block-file inexistente: {path}")
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise HandoffError(f"--block-file ilegível: {exc}") from exc
    unit_id = str(item.get("id") or "")
    for name in (f"bloco-{unit_id.lower()}.md", f"bloco-{unit_id}.md", "bloco.md"):
        path = run_path / name
        if path.is_file():
            try:
                value = path.read_text(encoding="utf-8").strip()
            except OSError:
                value = ""
            if value:
                return value
    canonical = ((state.get("repo") or {}).get("canonical_dir") or "").strip()
    source_sha = ((state.get("queue_source") or {}).get("source_sha") or "").strip() or None
    if canonical and Path(canonical).is_dir() and config_path:
        try:
            text_ = sk_queue.show_unit(
                canonical, str(item.get("id") or ""), config=config_path, ref=source_sha
            )
            if isinstance(text_, str) and text_.strip():
                return text_.strip()
        except Exception:
            pass
    return None


def state_handoff_data(
    config: dict,
    run_dir,
    unit_id=None,
    *,
    role: str = "reviewer",
    round_no: int | None = None,
    overrides: dict | None = None,
    block_file=None,
    config_path=None,
):
    """Carrega estado/git/briefing do run e devolve `(unidade, vars)` para o render."""
    overrides = dict(overrides or {})
    run_path, state = _state_from_run(run_dir)
    item = _select_state_unit(state, unit_id)
    unit_view = _state_unit_view(run_path, state, item)
    resolved_id = str(item.get("id") or "")
    worktree = str(item.get("worktree") or "").strip()
    branch = str(item.get("branch") or "").strip()
    if not worktree or not branch:
        raise HandoffError(
            f"{resolved_id}: worktree/branch ausentes no estado; rode `open` antes de montar o prompt"
        )
    values: dict[str, str] = {}
    values["run.worktree"] = worktree
    values["run.wt"] = worktree
    values["run.branch"] = branch
    # No modo estado o prompt mostra a branch real, não o padrão do adaptador.
    values["branches.story"] = branch
    values["branches.bug"] = branch
    constraints = state.get("constraints")
    if isinstance(constraints, list) and constraints:
        values["run.constraints"] = json.dumps(constraints, ensure_ascii=False)
    else:
        values["run.constraints"] = "nenhuma"
    values["run.decisions"] = _unit_decisions(state, resolved_id)
    rejected_context = _context_rejected_findings(run_path)
    if rejected_context:
        values["run.rejected_findings"] = rejected_context
    briefing_path = None
    if overrides.get("_briefing_file"):
        briefing_path = Path(overrides["_briefing_file"]).expanduser()
    elif (run_path / "briefing.md").is_file():
        briefing_path = run_path / "briefing.md"
    if briefing_path is not None:
        if not briefing_path.is_file():
            raise HandoffError(f"--briefing-file inexistente: {briefing_path}")
        try:
            briefing_text = briefing_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise HandoffError(f"briefing ilegível em {briefing_path}: {exc}") from exc
        for number, key in ((5, "run.non_objectives"), (9, "run.focus")):
            value = _briefing_field(briefing_text, resolved_id, number)
            if value:
                values[key] = value
    block = _unit_block(
        run_path, state, item, overrides, block_file, config_path, config
    )
    if block:
        unit_view["block"] = block
        refs = ((unit_view.get("extra") or {}).get("refs") or "").strip()
        if not refs:
            match = re.search(r"\bRefs?:\s*([^|\n]+)", block)
            if match:
                unit_view.setdefault("extra", {})["refs"] = match.group(1).strip()

    outer_delivery = item.get("delivery") if isinstance(item.get("delivery"), dict) else {}
    is_inner_delivery = outer_delivery.get("phase") == "merged_pending_validation"
    integration_info = outer_delivery.get("integration") if isinstance(outer_delivery.get("integration"), dict) else {}
    inner_delivery = integration_info.get("validation") if isinstance(integration_info.get("validation"), dict) else None
    active_delivery = inner_delivery if (is_inner_delivery and inner_delivery is not None) else outer_delivery
    review_key = str(overrides.get("run.review_key") or "").strip() or resolved_id
    if role == "final_review" and "run.review_key" not in overrides:
        if is_inner_delivery and inner_delivery is not None:
            ident = (inner_delivery.get("candidate") or {}).get("identity") or {}
            iid = ident.get("integration_id") or (inner_delivery.get("candidate") or {}).get("id") or "int"
            review_key = f"{resolved_id}#final@{iid}"
        else:
            review_key = f"{resolved_id}#final"
    review_entry = (state.get("reviews") or {}).get(review_key)
    entry_wt = str((review_entry or {}).get("worktree") or "").strip() if isinstance(review_entry, dict) else ""
    if entry_wt and Path(entry_wt).is_dir() and role in ("final_review", "arbiter_structural"):
        worktree = entry_wt
        values["run.worktree"] = entry_wt
        values["run.wt"] = entry_wt
    elif is_inner_delivery and role == "final_review":
        int_wt = str(integration_info.get("worktree") or "").strip()
        if int_wt and Path(int_wt).is_dir():
            worktree = int_wt
            values["run.worktree"] = int_wt
            values["run.wt"] = int_wt
    if is_inner_delivery and role in ("final_review", "arbiter_structural"):
        int_branch = str(
            integration_info.get("branch")
            or ((active_delivery.get("candidate") or {}).get("identity") or {}).get("branch")
            or ""
        ).strip()
        if int_branch:
            values["branches.story"] = int_branch
            values["run.branch"] = int_branch
    rounds = _review_rounds(state, review_key)
    if (
        not rounds
        and review_key != resolved_id
        and role != "final_review"
        and not review_key.startswith(f"{resolved_id}#final")
    ):
        rounds = _review_rounds(state, resolved_id)
    current_round = None
    open_round = next(
        (r for r in reversed(rounds) if r.get("status") in ("reserved", "bound")),
        None,
    )
    if open_round and isinstance(open_round.get("round"), int):
        current_round = open_round["round"]
    if round_no is not None:
        current_round = round_no
    elif current_round is None:
        raw_override_round = str(overrides.get("run.round") or "").strip()
        if raw_override_round.isdigit():
            current_round = int(raw_override_round)
    if role == "reviewer_round":
        if current_round is None:
            raise HandoffError(
                "reviewer_round exige --round N (>=2) ou rodada reservada com review-begin"
            )
        if current_round < 2:
            raise HandoffError("reviewer_round só existe para rodada >= 2 (rodada 1 usa --role reviewer)")
        previous_round = next(
            (r for r in rounds if r.get("round") == current_round - 1), None
        )
        previous_sha = None
        if previous_round is not None:
            for key in ("head_sha", "sha", "head", "commit"):
                candidate = str(previous_round.get(key) or "").strip()
                if candidate:
                    previous_sha = candidate
                    break
        previous_sha = (
            str(overrides.get("run.previous_sha") or "").strip()
            or previous_sha
        )
        if not previous_sha:
            raise HandoffError(
                f"rodada {current_round - 1} sem head_sha registrado (run antigo/sem "
                "review-begin atual); passe --var run.previous_sha=<sha> para renderizar"
            )
        values["run.round"] = str(current_round)
        values["run.previous_sha"] = previous_sha
        findings = _round_findings(item, current_round - 1)
        values["run.accepted_refs"] = _format_findings(findings, True)
        values["run.rejected_refs"] = _format_findings(findings, False)
        if _review_mode_value(config) in ("shadow", "convergence") and current_round >= 3:
            values["run.previous_findings"] = _format_previous_findings(
                previous_round, current_round - 1
            )
        commits = _git_output(worktree, "log", "--oneline", f"{previous_sha}..HEAD")
        values["run.correction_commits"] = commits or "nenhum commit novo desde a rodada anterior"
    elif role in ("reviewer", "final_review"):
        if role == "reviewer":
            values["run.round"] = str(current_round) if current_round is not None else "1"
            if _review_mode_value(config) in ("shadow", "convergence") and (
                current_round is not None and current_round >= 3
            ):
                previous = next(
                    (
                        r for r in reversed(rounds)
                        if isinstance(r, dict)
                        and isinstance(r.get("round"), int)
                        and r.get("round") < current_round
                    ),
                    None,
                )
                values["run.previous_findings"] = _format_previous_findings(
                    previous, current_round - 1
                )
        if role == "final_review":
            delivery = active_delivery
            candidate = delivery.get("candidate") if isinstance(delivery.get("candidate"), dict) else None
            if not candidate:
                raise HandoffError(
                    f"{resolved_id}: final_review exige candidato Android (delivery.candidate) no estado"
                )
            identity = candidate.get("identity") if isinstance(candidate.get("identity"), dict) else {}
            required = {
                "run.pr_repo": identity.get("repo"),
                "run.pr_number": identity.get("pr"),
                "run.pr_id": identity.get("pr_id"),
                "run.head_sha": identity.get("head_sha"),
                "run.base_sha": identity.get("base_sha"),
                "run.candidate_id": candidate.get("id"),
            }
            missing = [key for key, value in required.items() if value in (None, "")]
            if missing:
                raise HandoffError(
                    "candidato Android incompleto para final_review: " + ", ".join(missing)
                )
            for key, value in required.items():
                values[key] = str(value)
            head_short = str(identity.get("head_sha") or "")[:8]
            if _review_mode_value(config) in ("shadow", "convergence"):
                final_rounds = _review_rounds(state, review_key)
                active_rid = delivery.get("active_review_id")
                active_rec = next(
                    (
                        r for r in (delivery.get("reviews") or [])
                        if isinstance(r, dict) and active_rid and r.get("id") == active_rid
                    ),
                    None,
                )
                active_cycle_round = (
                    active_rec.get("cycle_round")
                    if isinstance(active_rec, dict)
                    and active_rec.get("status") != "completed"
                    and isinstance(active_rec.get("cycle_round"), int)
                    and not isinstance(active_rec.get("cycle_round"), bool)
                    and active_rec.get("cycle_round") >= 1
                    else None
                )
                completed_final = [r for r in final_rounds if r.get("status") == "completed"]
                if isinstance(review_entry, dict) and review_entry.get("cycles"):
                    legacy_final = int(review_entry["cycles"][-1].get("legacy_rounds") or 0)
                else:
                    legacy_final = sk_review.final_rounds_consumed(delivery)
                numeric_round = (
                    round_no
                    if round_no is not None
                    else (active_cycle_round if active_cycle_round is not None else (legacy_final + len(completed_final) + 1))
                )
                values["run.round"] = str(numeric_round)
                if numeric_round >= 2:
                    prev_final = next(
                        (
                            r for r in reversed(final_rounds)
                            if isinstance(r.get("round"), int) and r["round"] < numeric_round
                        ),
                        None,
                    )
                    if prev_final is None and legacy_final:
                        values["run.previous_findings"] = _format_legacy_final_findings(delivery)
                    else:
                        values["run.previous_findings"] = _format_previous_findings(
                            prev_final, numeric_round - 1
                        )
            else:
                values["run.round"] = f"revisão final (SHA {head_short})"
            values["run.head_short"] = head_short
            brief = _resolve_brief_excerpt(run_path, item, overrides)
            if not brief:
                raise HandoffError(
                    f"{resolved_id}: final_review exige brief (registre `artifacts --brief` "
                    "ou passe --var run.brief_excerpt=...)"
                )
            values["run.brief_excerpt"] = brief
            if _is_truthy(overrides.get("run.final_review_correction")):
                reviews = [
                    r for r in (delivery.get("reviews") or [])
                    if isinstance(r, dict)
                ]
                completed = [
                    r for r in reviews
                    if r.get("status") == "completed"
                    and r.get("id") != delivery.get("active_review_id")
                ]
                previous = completed[-1] if completed else None
                if previous:
                    previous_sha = str(previous.get("head_sha") or "").strip()
                    if previous_sha:
                        values["run.previous_review_sha"] = previous_sha
                        values["run.correction_sha"] = previous_sha
                    triage = previous.get("triage") if isinstance(previous.get("triage"), dict) else {}
                    findings = triage.get("findings") if isinstance(triage, dict) else None
                    if not findings:
                        round_of_previous = _review_round_for_delivery(previous, reviews)
                        findings = _round_findings(item, round_of_previous)
                    values["run.accepted_previous"] = _format_findings(findings or [], True)
                    values["run.rejected_previous"] = _format_findings(findings or [], False)
    elif role == "arbiter_structural":
        values["run.head_sha"] = _git_output(worktree, "rev-parse", "HEAD")
        entry = (state.get("reviews") or {}).get(review_key)
        if not isinstance(entry, dict) and review_key != resolved_id:
            entry = (state.get("reviews") or {}).get(resolved_id)
        cycle = {}
        if isinstance(entry, dict) and entry.get("cycles"):
            cycle = entry["cycles"][-1] if isinstance(entry["cycles"][-1], dict) else {}
        values["run.breaker_signals"] = _breaker_signals_text(cycle)
        values["run.cycle_history"] = _cycle_history_text(entry)
        decisions = values.get("run.decisions") or "nenhuma"
        non_objectives = values.get("run.non_objectives") or "ver briefing da unidade"
        values["run.decisions_and_non_objectives"] = (
            f"Decisões do autor: {decisions}; Não-objetivos: {non_objectives}"
        )
    return unit_view, values

def render_handoff(
    config: dict,
    role: str,
    *,
    harness: str | None = None,
    unit: dict | None = None,
    vars: dict | None = None,
    template_path=None,
    repo=None,
    stderr=None,
    run_dir=None,
    unit_id=None,
    round_no=None,
    block_file=None,
    briefing_file=None,
    config_path=None,
) -> str:
    if role not in ROLES:
        raise HandoffError(
            f"papel inválido: {role!r} (esperado um de: {', '.join(ROLES)})"
        )
    vars_map = dict(vars or {})
    if harness:
        vars_map.setdefault("harness", harness)
    if round_no is not None and "run.round" not in vars_map:
        vars_map["run.round"] = str(round_no)
    if run_dir is not None or unit_id is not None:
        if run_dir is None:
            raise HandoffError("--unit exige --run <RUN_DIR>")
        base_unit_id = unit_id
        explicit_review_key = None
        if isinstance(unit_id, str) and "#" in unit_id:
            left, right = unit_id.split("#", 1)
            if left.strip() and right.strip():
                base_unit_id = left.strip()
                explicit_review_key = unit_id.strip()
        if explicit_review_key and "run.review_key" not in vars_map:
            vars_map["run.review_key"] = explicit_review_key
        unit_id = base_unit_id
        _, state_obj = _state_from_run(run_dir)
        override = state_obj.get("review_mode_override") if isinstance(state_obj, dict) else None
        if override in ("budget", "shadow", "convergence"):
            config = dict(config or {})
            delivery_copy = dict(config.get("delivery") or {})
            delivery_copy["review_mode"] = override
            config["delivery"] = delivery_copy
        overrides = dict(vars_map)
        if briefing_file:
            overrides["_briefing_file"] = briefing_file
        state_unit, state_vars = state_handoff_data(
            config,
            run_dir,
            unit_id,
            role=role,
            round_no=round_no,
            overrides=overrides,
            block_file=block_file,
            config_path=config_path,
        )
        if unit is None:
            unit = state_unit
        else:
            merged_unit = dict(state_unit)
            merged_unit.update(unit)
            unit = merged_unit
        combined = dict(state_vars)
        combined.update(vars_map)
        vars_map = combined
    elif block_file:
        path = Path(block_file).expanduser()
        if not path.is_file():
            raise HandoffError(f"--block-file inexistente: {path}")
        try:
            vars_map.setdefault("unit.block", path.read_text(encoding="utf-8").strip())
        except OSError as exc:
            raise HandoffError(f"--block-file ilegível: {exc}") from exc
    if briefing_file and run_dir is None:
        raise HandoffError("--briefing-file exige --run")
    path = Path(template_path) if template_path is not None else TEMPLATE_PATH
    try:
        full_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HandoffError(f"não foi possível ler o template {path}: {exc}") from exc
    _validate_template_text(full_text)
    roles = _template_roles(path)
    conditions = _condition_values(config, role, harness, vars_map)

    missing_paths = _missing_docs_paths(config, repo) if repo is not None else []

    def render_block(raw: str, block_role: str | None = None) -> tuple[str, list[str]]:
        actual_role = block_role or role
        unknown_conditions: list[str] = []
        active_text = _render_conditions(raw, conditions, unknown_conditions)
        if unknown_conditions:
            raise HandoffError(
                "condições desconhecidas no template: "
                + ", ".join(sorted(set(unknown_conditions)))
            )
        missing: list[str] = []
        values = {}
        for token in _extract_placeholders(active_text):
            match = PLACEHOLDER_KEY.fullmatch(token)
            if not match or match.group(1) not in KNOWN_BASE_KEYS:
                raise HandoffError(f"placeholder desconhecido no template: {{{{{token}}}}}")
            if token not in values:
                values[token] = _resolve(
                    token, config, actual_role, unit, vars_map, missing
                )

        def replace(match):
            token = match.group(1).strip()
            return values.get(token, match.group(0))

        rendered = PLACEHOLDER_TOKEN.sub(replace, active_text)
        focus_value = str(vars_map.get("run.focus") or "").strip()
        if focus_value:
            rendered = rendered.replace("<<CAMPO 9>>", focus_value)
        leftover = list(_extract_placeholders(rendered))
        if leftover:
            raise HandoffError(
                "placeholder(s) desconhecido(s) no template: "
                + ", ".join(sorted(set(leftover)))
            )
        return rendered, missing

    missing: list[str] = []
    missing_profile = False
    if role == "final_review":
        if not conditions["android_candidate"]:
            missing_profile = True
        reviewer_text, reviewer_missing = render_block(roles["reviewer"], "reviewer")
        addendum_text, addendum_missing = render_block(
            roles["final_review"], "final_review"
        )
        missing.extend(reviewer_missing)
        missing.extend(addendum_missing)
        rendered = reviewer_text.rstrip("\n") + "\n\n" + addendum_text.lstrip("\n")
    else:
        rendered, block_missing = render_block(roles[role])
        missing.extend(block_missing)

    unique_missing = list(dict.fromkeys(missing))
    parts = []
    if missing_profile:
        parts.append(
            "perfil de entrega android_candidate ausente (configure [delivery.android])"
        )
    if unique_missing:
        parts.append(
            "chaves obrigatórias ausentes/vazias: " + ", ".join(unique_missing)
        )
    if missing_paths:
        parts.append("docs inexistentes no repositório: " + "; ".join(missing_paths))
    if parts:
        raise HandoffError("; ".join(parts))

    rendered = rendered.rstrip("\n")
    cap_key = ROLE_CAPS.get(role)
    if cap_key:
        cap_kb = int(((config.get("prompt") or {}).get("caps") or {}).get(cap_key, 0))
        size_kb = len(rendered.encode("utf-8")) / 1024.0
        if cap_kb and size_kb > cap_kb:
            stream = stderr if stderr is not None else sys.stderr
            print(
                f"sk_handoff: aviso: prompt '{role}' tem {size_kb:.1f} KB, "
                f"acima do teto ~{cap_kb} KB (prompt.caps.{cap_key}); não foi cortado",
                file=stream,
            )
    return rendered


render = render_handoff


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sk_handoff.py", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    render = sub.add_parser("render", help="renderiza um papel dos handoffs")
    render.add_argument("--config", help="caminho do .skipper.toml (obrigatório sem --run)")
    render.add_argument("--role", required=True, choices=ROLES)
    render.add_argument("--harness", help="harness do papel (capacidades em [harness.*])")
    render.add_argument("--unit-json", help="arquivo do envelope schema 1 da fila (S2)")
    render.add_argument(
        "--var",
        action="append",
        default=[],
        metavar="chave=valor",
        help="preenche placeholder runtime (unit.*, run.*, model...)",
    )
    render.add_argument(
        "--repo",
        help="checkout para conferir existência dos caminhos de docs.*",
    )
    render.add_argument(
        "--run",
        help="RUN_DIR: preenche o prompt com estado, triagem, git real e brief",
    )
    render.add_argument(
        "--unit",
        help="ID da unidade no estado do run (aceita ID#ETAPA ou ID#final)",
    )
    render.add_argument(
        "--step",
        help="etapa de bug (ex.: E1); usa chave <ID>#<ETAPA> nas revisões",
    )
    render.add_argument(
        "--key",
        "--review-key",
        dest="review_key",
        help="chave explícita em state.reviews (ex.: US-001#final ou BUG-001#E1)",
    )
    render.add_argument(
        "--round",
        "--review-round",
        dest="round",
        type=int,
        help="número da rodada (reviewer_round exige >= 2)",
    )
    render.add_argument(
        "--block-file",
        help="arquivo com o bloco da unidade (quando não vem do estado/parser)",
    )
    render.add_argument(
        "--briefing-file",
        help="arquivo briefing.md alternativo (campos 5 e 9 do briefing)",
    )
    render.add_argument("--template", help=argparse.SUPPRESS)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        vars_map = _parse_vars(args.var)
        config_path = args.config
        if args.config:
            config = sk_config.load_config(config=args.config)
        elif args.run:
            _run_path, state = _state_from_run(args.run)
            canonical = ((state.get("repo") or {}).get("canonical_dir") or "").strip()
            if not canonical or not Path(canonical).is_dir():
                raise HandoffError(
                    "--config é obrigatório quando o run não aponta um canonical_dir válido"
                )
            config = sk_config.load_config(repo=canonical)
            config_path = str(Path(canonical) / ".skipper.toml")
        else:
            raise HandoffError("--config é obrigatório")
        unit = _load_unit_json(args.unit_json, vars_map)
        unit_id = args.unit
        if args.step:
            if not unit_id:
                raise HandoffError("--step exige --unit <ID>")
            if "#" in unit_id:
                raise HandoffError("--step não pode ser combinado com --unit contendo '#'")
            vars_map.setdefault("run.review_key", f"{unit_id.strip()}#{args.step.strip()}")
        if args.review_key:
            vars_map["run.review_key"] = str(args.review_key).strip()
        rendered = render_handoff(
            config,
            args.role,
            harness=args.harness,
            unit=unit,
            vars=vars_map,
            template_path=args.template,
            repo=args.repo,
            run_dir=args.run,
            unit_id=unit_id,
            round_no=args.round,
            block_file=args.block_file,
            briefing_file=args.briefing_file,
            config_path=config_path,
        )
    except (sk_config.ConfigError, HandoffError) as exc:
        print(f"sk_handoff: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"sk_handoff: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(rendered + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
