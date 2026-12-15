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
import json
import re
import sys
from pathlib import Path

import sk_config
import sk_queue

REPORT_HEADING = "## Relatório final"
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
    return value[:-3] if value.endswith(".md") else value


def format_trailer(config: dict, model: str) -> str:
    """Formata `[commit].trailer_template` com o modelo real do papel; nunca tem fallback literal."""
    template = ((config.get("commit") or {}).get("trailer_template")) or ""
    if not template:
        raise HandoffError("commit.trailer_template ausente/vazio no adaptador")
    if "{model}" not in template:
        raise HandoffError("commit.trailer_template deve conter {model}")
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


def _condition_values(config: dict, role: str, harness: str | None, vars_map: dict) -> dict:
    harness_name = (harness or "").strip().casefold()
    harness_cfg = (config.get("harness") or {}).get(harness_name) or {}
    if "reviewer_may_run_tests" in harness_cfg:
        reviewer_may = bool(harness_cfg["reviewer_may_run_tests"])
    else:
        reviewer_may = harness_name == "claude"
    return {
        "android_candidate": _has_android_candidate(config),
        "reviewer_round": role == "reviewer_round",
        "run.diagnostic": _is_truthy(vars_map.get("run.diagnostic")),
        "run.final_review_correction": _is_truthy(
            vars_map.get("run.final_review_correction")
        ),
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
        emitted = False
        cursor = 0
        for match in CONDITIONAL_TAG.finditer(body):
            chunk = body[cursor : match.start()]
            if chunk and active():
                output.append(chunk)
                emitted = True
            apply_tag(match.group(1))
            cursor = match.end()
        tail = body[cursor:]
        if tail and active():
            output.append(tail)
            emitted = True
        # A quebra de linha acompanha a linha que produziu conteúdo, mesmo que
        # um `#if` inline tenha aberto um ramo inativo até a próxima linha.
        if emitted and has_newline:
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
    if not values:
        missing.append(config_key or key)
        return ""
    if index is None:
        return "\n   ".join(values) if key == "guardrails.reviewer_checks" else " + ".join(values)
    if index >= len(values):
        return ""
    return values[index]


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
    android = ((config.get("delivery") or {}).get("android")) or {}
    branches = config.get("branches") or {}

    # --var tem precedência sobre o restante, inclusive unit.* e config.
    if index is None and base in vars_map:
        value = vars_map[base]
        if value != "":
            return value

    if base == "project.id":
        value = (config.get("project") or {}).get("id", "")
        if not value:
            missing.append("project.id")
        return value
    if base == "project.name":
        value = (config.get("project") or {}).get("name", "")
        if not value:
            missing.append("project.name")
        return value
    if base == "project.main_branch":
        value = (config.get("project") or {}).get("main_branch", "")
        if not value:
            missing.append("project.main_branch")
        return value
    if base.startswith("branches."):
        kind = base.split(".", 1)[1]
        pattern = branches.get(kind, "")
        if not pattern.strip():
            missing.append(base)
            return ""
        return _format_branches(pattern)

    if base == "docs.agent_rules":
        value = docs.get("agent_rules", "")
        if not value:
            missing.append("docs.agent_rules")
        return value
    if base == "docs.agent_rules_name":
        value = docs.get("agent_rules", "")
        if not value:
            missing.append("docs.agent_rules")
            return ""
        return re.split(r"\s|,", value.strip(), maxsplit=1)[0]
    if base == "docs.spec":
        value = docs.get("spec", "")
        if not value:
            missing.append("docs.spec")
        return value
    if base == "docs.spec_stem":
        value = docs.get("spec", "")
        if not value:
            missing.append("docs.spec")
            return ""
        return _strip_md_extension(value)
    if base == "docs.spec_read_protocol":
        value = docs.get("spec_read_protocol", "")
        if not value:
            missing.append("docs.spec_read_protocol")
        return value
    if base == "docs.quality_reuse_rule":
        value = docs.get("quality_reuse_rule", "")
        if not value:
            missing.append("docs.quality_reuse_rule")
        return value
    if base == "docs.stories":
        value = docs.get("stories", "")
        if not value:
            missing.append("docs.stories")
        return value
    if base == "docs.bugs":
        value = docs.get("bugs", "")
        if not value:
            missing.append("docs.bugs")
        return value
    if base == "docs.canonical":
        canonical = docs.get("canonical") or []
        if not canonical:
            missing.append("docs.canonical")
            return ""
        if index is not None:
            return canonical[index] if index < len(canonical) else ""
        if all(re.fullmatch(r"[A-Za-z0-9_-]+", item) for item in canonical):
            return "/".join(canonical)
        return ", ".join(canonical)
    if base == "docs.canonical_stems":
        canonical = docs.get("canonical") or []
        if not canonical:
            missing.append("docs.canonical")
            return ""
        stems = [_strip_md_extension(item) for item in canonical]
        if index is not None:
            return stems[index] if index < len(stems) else ""
        looks_like_path = any("/" in item or "." in item for item in stems)
        if looks_like_path:
            return ", ".join(stems)
        if len(stems) >= 2:
            return "/".join(stems[:-1]) + "/\n  " + stems[-1]
        return stems[0]
    if base == "docs.canonical_short":
        canonical = docs.get("canonical") or []
        if not canonical:
            missing.append("docs.canonical")
            return ""
        stems = [_strip_md_extension(item) for item in canonical]
        if len(stems) >= 2:
            return stems[0] + "/" + stems[1] + "/…"
        return stems[0] + "/…"

    if base == "guardrails.source":
        value = guardrails.get("source", "")
        if not value:
            missing.append("guardrails.source")
        return value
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
        if not value:
            missing.append("commit.lang")
        return value
    if base == "commit.trailer_template":
        value = commit.get("trailer_template", "")
        if not value:
            missing.append("commit.trailer_template")
        return value
    if base == "commit.trailer":
        template = commit.get("trailer_template", "")
        if not template:
            missing.append("commit.trailer_template")
            return ""
        model = vars_map.get("model", "").strip()
        if model:
            return format_trailer(config, model)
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
        if not value:
            missing.append("verify.build")
        return value
    if base == "verify.focused":
        value = verify.get("focused", "")
        if not value:
            missing.append("verify.focused")
        return value
    if base == "verify.full":
        value = verify.get("full", "")
        if not value:
            missing.append("verify.full")
        return value
    if base == "verify.focused_short":
        value = verify.get("focused", "")
        if not value:
            missing.append("verify.focused")
            return ""
        marker = value.find("TEST_ONLY=")
        if marker != -1:
            return value[: marker + len("TEST_ONLY=")] + "..."
        return value
    if base == "verify.focused_label":
        value = verify.get("focused", "")
        if not value:
            missing.append("verify.focused")
            return ""
        return "TEST_ONLY" if "TEST_ONLY" in value else "testes focados"
    if base == "verify.long_cmd_timeout_s":
        return str(verify.get("long_cmd_timeout_s", ""))
    if base == "verify.long_cmd_timeout_ms":
        seconds = verify.get("long_cmd_timeout_s")
        if not seconds:
            missing.append("verify.long_cmd_timeout_s")
            return ""
        return str(int(seconds) * 1000)
    if base == "verify.long_cmds":
        build = verify.get("build", "")
        focused = verify.get("focused", "")
        if not build:
            missing.append("verify.build")
        if not focused:
            missing.append("verify.focused")
        if not build or not focused:
            return ""
        focused_short = (
            focused[: focused.find("TEST_ONLY=") + len("TEST_ONLY=")] + "..."
            if "TEST_ONLY=" in focused
            else focused
        )
        return f"`{build}`, `{focused_short}`"

    if base.startswith("delivery.android."):
        key = base.split(".", 2)[2]
        if key not in android:
            missing.append(base)
            return ""
        value = android[key]
        if isinstance(value, list):
            if not value:
                missing.append("delivery.android." + key)
                return ""
            if index is not None:
                return value[index] if index < len(value) else ""
            return " + ".join(f"`{item}`" for item in value)
        if value in ("", None):
            missing.append("delivery.android." + key)
            return ""
        return str(value)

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
        if role == "implementer":
            return (
                f"<bloco da US colado literal de {docs.get('stories', '')}, "
                "com casos de borda e notas>"
            )
        if role == "implementer_bug":
            return (
                f"<bloco do bug colado literal de {docs.get('bugs', '')}, "
                "com sintoma, causa_raiz, impacto e regressão esperada>"
            )
        return "<bloco da US colado literal, com casos de borda>"
    raise HandoffError(f"placeholder desconhecido no template: {{{{{base}}}}}")


RUNTIME_DEFAULTS = {
    "run.worktree": "<WT absoluto>",
    "run.wt": "<WT>",
    "run.branch": "<branch>",
    "run.round": "<n>",
    "run.previous_sha": "<sha da rodada anterior>",
    "run.constraints": "<state.constraints literal>",
    "run.context": "<trecho pertinente do CONTEXTO.md>",
    "run.directed_reading": "<campo 7 do briefing: documento § seção — por que importa aqui>",
    "run.non_objectives": "<campo 5>",
    "run.rejected_findings": "<CONTEXTO.md § Achados rejeitados>",
    "run.evidence": "<build e testes focados: comandos + resultado; `sk_unit.py hygiene` ok>",
    "run.accepted_findings": "<somente os aceitos, copiados literalmente do revisor, com a nota de triagem se houver>",
    "run.accepted_refs": "<lista com ref>",
    "run.decisions_and_non_objectives": "<literais>",
    "run.finding_severity": "<severidade>",
    "run.finding_location": "<arquivo:linha>",
    "run.finding_text": "<texto literal do revisor>",
    "run.rejection_reason": "<motivo>",
    "run.full_suite_result": "<resultado; caminho do run.json; flakes>",
    "run.criterion": "<critério literal>",
    "run.criterion_evidence": "<teste/comando/arquivo:linha>",
    "run.read_checkout": "<caminho com origin/main atual>",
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
    "run.implementation_summary": (
        "<papel: implementer (DeepSeek V4.1 Flash max) | implementer_risk (perfil do run; unidade [Opus]\n"
        "  ou fundação Android) | implementer_fallback (Sonnet high, motivo: <erro de capacidade do runner>)>"
    ),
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
    if base == "run.implementation_summary":
        if role == "pr_body" and _has_android_candidate(config):
            return RUNTIME_DEFAULTS[base]
        return "<papel/modelo/esforço conforme perfil do run>"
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
    "delivery.android.each_sha",
    "delivery.android.candidate",
    "delivery.android.integration",
    "delivery.android.device",
    "delivery.android.device_lock_script",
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
    "run.diagnostic",
    "run.final_review_correction",
}

KNOWN_CONDITIONS = {
    "android_candidate",
    "reviewer_round",
    "run.diagnostic",
    "run.final_review_correction",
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
) -> str:
    if role not in ROLES:
        raise HandoffError(
            f"papel inválido: {role!r} (esperado um de: {', '.join(ROLES)})"
        )
    vars_map = dict(vars or {})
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
    render.add_argument("--config", required=True, help="caminho do .skipper.toml")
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
    render.add_argument("--template", help=argparse.SUPPRESS)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        vars_map = _parse_vars(args.var)
        config = sk_config.load_config(config=args.config)
        unit = _load_unit_json(args.unit_json, vars_map)
        rendered = render_handoff(
            config,
            args.role,
            harness=args.harness,
            unit=unit,
            vars=vars_map,
            template_path=args.template,
            repo=args.repo,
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
