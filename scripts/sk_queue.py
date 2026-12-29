#!/usr/bin/env python3
"""Contrato único de fila do Skipper: resolve/show pelo parser declarado no adaptador.

Uso:
  sk_queue.py resolve --repo <checkout> [--config <arquivo>] [--ref <ref>] <seletor>
  sk_queue.py show    --repo <checkout> [--config <arquivo>] [--ref <ref>] --unit <ID>

O parser e as opções vêm de `[queue] parser`, `[queue] ref` e `[queue.options]` do
`.skipper.toml` do checkout canônico (ou do arquivo passado em `--config`). A leitura sempre usa
o ref Git congelado no SHA (default `[queue].ref` / `origin/<main_branch>`), nunca a árvore de trabalho; `--ref ""` lê o
diretório para testes.

`resolve` imprime o envelope `schema: 1` validado por `validate_envelope`; `show` imprime o
texto da unidade no formato de origem.
"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sys

import sk_config
from queue_parsers.common import ordering_digest_for

SCHEMA = 1
PARSERS = {"stories_md", "backlog_dir", "cc_plan", "plan_table"}
PARSER_ALIASES = {
    "stories-md": "stories_md",
    "stories_md": "stories_md",
    "backlog-dir": "backlog_dir",
    "backlog_dir": "backlog_dir",
    "cc-plan": "cc_plan",
    "cc_plan": "cc_plan",
    "plan-table": "plan_table",
    "plan_table": "plan_table",
}
KINDS = {"story", "task", "bug", "spike", "epic"}
STATUSES = {
    "todo",
    "ready",
    "in_progress",
    "implemented",
    "delivered",
    "dropped",
    "retired",
}
RISK_LEVELS = {"normal", "complexo"}
RISK_SOURCES = {"parser", "pre_voo", "override"}
SELECTOR_KINDS = {
    "phase",
    "milestone",
    "workstream",
    "range",
    "single",
    "units",
    "bugs",
    "epic",
}
TOP_KEYS = {
    "schema",
    "repo",
    "parser",
    "source_ref",
    "source_sha",
    "selector",
    "scope",
    "ordering",
    "units",
}
SELECTOR_KEYS = {"kind", "raw", "include_deps"}
SCOPE_KEYS = {"input", "requested_ids", "unit_ids"}
ORDERING_KEYS = {"policy", "digest", "priority_ids"}
UNIT_KEYS = {
    "id",
    "kind",
    "title",
    "source_path",
    "source_status",
    "status",
    "done",
    "dropped",
    "runnable",
    "checks",
    "depends_on",
    "decision_gates",
    "external_dependencies",
    "risk",
    "facets",
    "definition_digest",
    "extra",
}
CHECK_KEYS = {"total", "open"}
RISK_KEYS = {"level", "source", "reasons"}
EXTERNAL_KEYS = {"id", "declared_status", "path"}
FACET_CORE = {
    "platform",
    "epic",
    "milestone",
    "workstream",
    "priority",
    "severity",
    "foundation",
}
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _invalid(message: str):
    raise ValueError(f"envelope inválido: {message}")


def _is_text(value) -> bool:
    return isinstance(value, str)


def _is_bool(value) -> bool:
    return type(value) is bool


def _is_nonneg_int(value) -> bool:
    return type(value) is int and value >= 0


def _check_keys(obj, expected: set, label: str):
    if not isinstance(obj, dict):
        _invalid(f"{label} deve ser objeto")
    got = set(obj)
    missing = sorted(expected - got)
    extra = sorted(got - expected)
    if missing:
        _invalid(f"{label} sem campo(s): {', '.join(missing)}")
    if extra:
        _invalid(f"{label} com campo(s) inesperado(s): {', '.join(extra)}")


def _check_text_list(value, label: str, unique: bool = True):
    if not isinstance(value, list) or any(
        not _is_text(item) or not item.strip() for item in value
    ):
        _invalid(f"{label} deve ser lista de textos não vazios")
    if unique and len(value) != len(set(value)):
        _invalid(f"{label} tem itens repetidos")


def validate_envelope(data) -> dict:
    """Valida o envelope único (`schema: 1`) em um ponto só; devolve o próprio envelope."""
    _check_keys(data, TOP_KEYS, "envelope")
    if type(data["schema"]) is not int or data["schema"] != SCHEMA:
        _invalid("schema deve ser 1")
    if not _is_text(data["repo"]) or not data["repo"].strip():
        _invalid("repo deve ser texto não vazio")
    parser = data["parser"]
    if parser not in PARSERS:
        _invalid(f"parser inválido: {parser!r}")
    if not _is_text(data["source_ref"]):
        _invalid("source_ref deve ser texto")
    if not _is_text(data["source_sha"]):
        _invalid("source_sha deve ser texto")
    if data["source_ref"] and not data["source_sha"].strip():
        _invalid("source_sha vazio com source_ref preenchido")

    selector = data["selector"]
    _check_keys(selector, SELECTOR_KEYS, "selector")
    if selector["kind"] not in SELECTOR_KINDS:
        _invalid(f"selector.kind inválido: {selector['kind']!r}")
    if not _is_text(selector["raw"]):
        _invalid("selector.raw deve ser texto")
    if not _is_bool(selector["include_deps"]):
        _invalid("selector.include_deps deve ser booleano")

    scope = data["scope"]
    _check_keys(scope, SCOPE_KEYS, "scope")
    if not _is_text(scope["input"]):
        _invalid("scope.input deve ser texto")
    _check_text_list(scope["requested_ids"], "scope.requested_ids")
    _check_text_list(scope["unit_ids"], "scope.unit_ids")
    if not scope["unit_ids"]:
        _invalid("scope.unit_ids não pode ser vazio")
    unit_id_set = set(scope["unit_ids"])
    if not set(scope["requested_ids"]) <= unit_id_set:
        _invalid("scope.requested_ids contém ID fora de scope.unit_ids")

    ordering = data["ordering"]
    _check_keys(ordering, ORDERING_KEYS, "ordering")
    if not _is_text(ordering["policy"]) or not ordering["policy"].strip():
        _invalid("ordering.policy deve ser texto não vazio")
    if not _is_text(ordering["digest"]) or not HEX64.fullmatch(ordering["digest"]):
        _invalid("ordering.digest deve ser SHA-256 hexadecimal")
    _check_text_list(ordering["priority_ids"], "ordering.priority_ids")
    if not set(ordering["priority_ids"]) <= unit_id_set:
        _invalid("ordering.priority_ids contém ID fora de scope.unit_ids")
    if set(ordering["priority_ids"]) != unit_id_set:
        _invalid("ordering.priority_ids deve listar o mesmo conjunto de scope.unit_ids")

    units = data["units"]
    if not isinstance(units, list) or not units:
        _invalid("units deve ser lista não vazia")
    seen = []
    for index, unit in enumerate(units):
        label = f"units[{index}]"
        _check_keys(unit, UNIT_KEYS, label)
        if not _is_text(unit["id"]) or not unit["id"].strip():
            _invalid(f"{label}.id deve ser texto não vazio")
        if unit["id"] in seen:
            _invalid(f"ID repetido em units: {unit['id']}")
        seen.append(unit["id"])
        if unit["kind"] not in KINDS:
            _invalid(f"{label}.kind inválido: {unit['kind']!r}")
        if not _is_text(unit["title"]):
            _invalid(f"{label}.title deve ser texto")
        if not _is_text(unit["source_path"]):
            _invalid(f"{label}.source_path deve ser texto")
        if not _is_text(unit["source_status"]):
            _invalid(f"{label}.source_status deve ser texto")
        status = unit["status"]
        if status not in STATUSES:
            _invalid(f"{label}.status inválido: {status!r}")
        for field in ("done", "dropped", "runnable"):
            if not _is_bool(unit[field]):
                _invalid(f"{label}.{field} deve ser booleano")
        if unit["done"] != (status == "delivered"):
            _invalid(f"{label}.done diverge do status {status!r}")
        if unit["dropped"] != (status in {"dropped", "retired"}):
            _invalid(f"{label}.dropped diverge do status {status!r}")
        if unit["runnable"] != (status in {"ready", "in_progress"}):
            _invalid(f"{label}.runnable diverge do status {status!r}")
        checks = unit["checks"]
        _check_keys(checks, CHECK_KEYS, f"{label}.checks")
        if not _is_nonneg_int(checks["total"]) or not _is_nonneg_int(checks["open"]):
            _invalid(f"{label}.checks total/open devem ser inteiros não negativos")
        if checks["open"] > checks["total"]:
            _invalid(f"{label}.checks.open maior que total")
        _check_text_list(unit["depends_on"], f"{label}.depends_on")
        _check_text_list(unit["decision_gates"], f"{label}.decision_gates")
        external = unit["external_dependencies"]
        if not isinstance(external, list):
            _invalid(f"{label}.external_dependencies deve ser lista")
        for dep_index, dep in enumerate(external):
            dep_label = f"{label}.external_dependencies[{dep_index}]"
            _check_keys(dep, EXTERNAL_KEYS, dep_label)
            for key in sorted(EXTERNAL_KEYS):
                if not _is_text(dep[key]):
                    _invalid(f"{dep_label}.{key} deve ser texto")
        risk = unit["risk"]
        _check_keys(risk, RISK_KEYS, f"{label}.risk")
        if risk["level"] not in RISK_LEVELS:
            _invalid(f"{label}.risk.level inválido: {risk['level']!r}")
        if risk["source"] not in RISK_SOURCES:
            _invalid(f"{label}.risk.source inválido: {risk['source']!r}")
        if not isinstance(risk["reasons"], list) or any(
            not _is_text(reason) for reason in risk["reasons"]
        ):
            _invalid(f"{label}.risk.reasons deve ser lista de textos")
        facets = unit["facets"]
        if not isinstance(facets, dict):
            _invalid(f"{label}.facets deve ser objeto")
        if not FACET_CORE <= facets.keys():
            _invalid(
                f"{label}.facets sem campo(s): "
                + ", ".join(sorted(FACET_CORE - facets.keys()))
            )
        if not _is_bool(facets["foundation"]):
            _invalid(f"{label}.facets.foundation deve ser booleano")
        for key in ("platform", "epic", "milestone", "workstream", "priority", "severity"):
            if not _is_text(facets[key]):
                _invalid(f"{label}.facets.{key} deve ser texto")
        # O texto canônico da unidade não integra o envelope; a garantia de conteúdo do
        # `definition_digest` é do parser (testes conferem o SHA-256 do texto de origem).
        digest = unit["definition_digest"]
        if not _is_text(digest) or not HEX64.fullmatch(digest):
            _invalid(f"{label}.definition_digest deve ser SHA-256 hexadecimal")
        if not isinstance(unit["extra"], dict):
            _invalid(f"{label}.extra deve ser objeto")
    if seen != scope["unit_ids"]:
        _invalid("scope.unit_ids deve listar units na ordem final")
    expected_digest = ordering_digest_for(ordering["priority_ids"], units)
    if ordering["digest"] != expected_digest:
        _invalid("ordering.digest diverge dos fatos de ordem (priority_ids/deps/gates)")
    return data


def normalize_parser_name(name: str) -> str:
    key = str(name or "").strip().lower()
    if key in PARSER_ALIASES:
        return PARSER_ALIASES[key]
    if key in PARSER_ALIASES.values():
        return key
    raise ValueError(f"parser desconhecido: {name!r} (esperado stories_md, backlog_dir, cc_plan ou plan_table)")


def load_parser(name: str):
    canonical = normalize_parser_name(name)
    return importlib.import_module(f"queue_parsers.{canonical}")


def _queue_settings(repo=None, config=None):
    loaded = sk_config.load_config(repo, config=config)
    queue = loaded.get("queue") or {}
    parser_name = str(queue.get("parser") or "").strip()
    if not parser_name:
        raise ValueError("queue.parser ausente no .skipper.toml")
    canonical = normalize_parser_name(parser_name)
    options = queue.get("options") or {}
    if not isinstance(options, dict):
        raise ValueError("queue.options deve ser uma tabela")
    ref_default = queue.get("ref")
    if not isinstance(ref_default, str):
        ref_default = f"origin/{sk_config.main_branch(loaded)}"
    return canonical, options, ref_default


def resolve_queue(repo, selector, config=None, ref=None) -> dict:
    canonical, options, ref_default = _queue_settings(repo, config)
    module = load_parser(canonical)
    chosen_ref = ref_default if ref is None else ref
    envelope = module.resolve(repo, chosen_ref, options, selector)
    validate_envelope(envelope)
    return envelope


def show_unit(repo, unit_id, config=None, ref=None) -> str:
    canonical, options, ref_default = _queue_settings(repo, config)
    module = load_parser(canonical)
    chosen_ref = ref_default if ref is None else ref
    return module.show(repo, chosen_ref, options, unit_id)


def _selector_from_args(args) -> dict:
    if args.phase is not None:
        selector = {"kind": "phase", "phase": args.phase}
    elif args.milestone is not None:
        selector = {"kind": "milestone", "phase": args.milestone}
    elif args.epic is not None:
        selector = {"kind": "epic", "epic": args.epic}
    elif args.workstream is not None:
        selector = {"kind": "workstream", "workstream": args.workstream}
    elif args.bugs is not None:
        selector = {"kind": "bugs", "bugs": args.bugs}
    elif args.units is not None:
        selector = {"kind": "units", "units": args.units}
    elif args.from_id is not None or args.to_id is not None:
        selector = {"kind": "range", "from": args.from_id, "to": args.to_id}
    elif args.us is not None or args.unit is not None:
        selector = {"kind": "single", "id": args.us if args.us is not None else args.unit}
    else:
        selector = {"kind": ""}
    if args.include_deps is not None:
        selector["include_deps"] = args.include_deps
    if getattr(args, "without_phase_bugs", False):
        selector["without_phase_bugs"] = True
    return selector


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sk_queue.py", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_resolve = sub.add_parser("resolve", help="resolve a fila e imprime o envelope schema 1")
    p_resolve.add_argument("--repo", help="checkout canônico (default: diretório atual)")
    p_resolve.add_argument("--config", help="caminho explícito do adaptador .skipper.toml")
    p_resolve.add_argument(
        "--ref", help='ref Git (default: [queue] ref = "origin/<main_branch>"; "" lê o diretório)'
    )
    p_resolve.add_argument("--phase")
    p_resolve.add_argument("--milestone")
    p_resolve.add_argument("--epic")
    p_resolve.add_argument("--workstream")
    p_resolve.add_argument("--us")
    p_resolve.add_argument("--unit")
    p_resolve.add_argument("--units")
    p_resolve.add_argument("--bugs")
    p_resolve.add_argument("--from", dest="from_id")
    p_resolve.add_argument("--to", dest="to_id")
    p_resolve.add_argument(
        "--include-deps",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="inclui pré-requisitos explicitamente (default do adaptador)",
    )
    p_resolve.add_argument("--without-phase-bugs", action="store_true")

    p_show = sub.add_parser("show", help="imprime o texto/bloco da unidade")
    p_show.add_argument("--repo", help="checkout canônico (default: diretório atual)")
    p_show.add_argument("--config", help="caminho explícito do adaptador .skipper.toml")
    p_show.add_argument("--ref", help='ref Git (default: [queue] ref; "" lê o diretório)')
    p_show.add_argument("--unit", "--us", "--bug", dest="unit_id", required=True)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    repo = args.repo or os.getcwd()
    try:
        if args.cmd == "resolve":
            out = resolve_queue(repo, _selector_from_args(args), config=args.config, ref=args.ref)
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            sys.stdout.write(show_unit(repo, args.unit_id, config=args.config, ref=args.ref))
    except (sk_config.ConfigError, ValueError, OSError) as exc:
        print(f"sk_queue: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
