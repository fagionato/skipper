#!/usr/bin/env python3
"""Parser de fila `plan_table`: as unidades são linhas de uma tabela Markdown de um plano.

Serve a repositórios que já controlam pacotes de trabalho numa tabela (`| WP | Depende de |
Entrega | Aceite | Estado |`) e não querem um segundo backlog. A entrega é marcada na própria
célula de estado (`queue.on_done = "markdown_before_pr"`).

Fail closed: estado, ID ou dependência que não dá para interpretar é erro, nunca suposição.
Colunas além das configuradas são ignoradas na resolução e aparecem inteiras no `show`.
"""

from __future__ import annotations

import argparse
import json
import re
import sys

if __package__ in (None, ""):
    from pathlib import Path as _Path

    sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
    from queue_parsers.common import RepoSource, default_ref, ordering_digest_for, sha256_text
else:
    from .common import RepoSource, default_ref, ordering_digest_for, sha256_text

DEFAULTS = {
    "plan_file": "docs/plan.md",
    "id_prefix": "WP",
    "id_column": "WP",
    "title_column": "Entrega",
    "depends_column": "Depende de",
    "acceptance_column": "Aceite",
    "status_column": "Estado",
    # Coluna opcional: ausente na tabela, o marco fica vazio e `--milestone` não casa.
    "milestone_column": "Marco",
    "done_states": ["concluído", "concluido", "entregue"],
    "in_progress_states": ["em andamento", "em revisão"],
    "ready_states": ["pendente", "planejado", "registrado", "desbloqueado", "a fazer", "pronto"],
    "not_ready_states": ["bloqueado", "proposto", "rascunho", "aguardando"],
    "dropped_states": ["descartado", "cancelado", "abandonado"],
}
STATE_KEYS = (
    "done_states",
    "in_progress_states",
    "ready_states",
    "not_ready_states",
    "dropped_states",
)
STATUS_BY_KEY = {
    "done_states": "delivered",
    "in_progress_states": "in_progress",
    "ready_states": "ready",
    "not_ready_states": "todo",
    "dropped_states": "dropped",
}
NO_DEPENDENCY = {"", "-", "—", "–", "nada", "nenhum", "nenhuma"}
LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
CELL_SPLIT_RE = re.compile(r"(?<!\\)\|")
SEPARATOR_CELL_RE = re.compile(r"^:?-+:?$")


def parser_options(options=None) -> dict:
    if options is not None and not isinstance(options, dict):
        raise ValueError("queue.options deve ser uma tabela")
    raw = dict(options or {})
    unknown = sorted(str(key) for key in raw if key not in DEFAULTS)
    if unknown:
        raise ValueError("queue.options tem chave(s) desconhecida(s): " + ", ".join(unknown))
    merged = {**DEFAULTS, **raw}
    for key, value in merged.items():
        if key in STATE_KEYS:
            if not isinstance(value, (list, tuple)) or not all(
                isinstance(item, str) and item.strip() for item in value
            ):
                raise ValueError(f"queue.options.{key} deve ser uma lista de textos não vazios")
            merged[key] = [item.strip().casefold() for item in value]
        else:
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"queue.options.{key} deve ser texto não vazio")
            merged[key] = value.strip()
    prefix = merged["id_prefix"].rstrip("-")
    if not re.fullmatch(r"[A-Z][A-Z0-9]*", prefix):
        raise ValueError(f"queue.options.id_prefix inválido: {merged['id_prefix']!r}")
    merged["id_prefix"] = prefix
    return merged


def id_patterns(options=None) -> dict[str, str]:
    prefix = parser_options(options)["id_prefix"]
    return {"task": rf"{prefix}-\d+"}


def _cells(line: str) -> list[str]:
    parts = CELL_SPLIT_RE.split(line.strip())
    if parts and not parts[0].strip():
        parts = parts[1:]
    if parts and not parts[-1].strip():
        parts = parts[:-1]
    return [part.strip() for part in parts]


def _plain(cell: str) -> str:
    text = LINK_RE.sub(r"\1", cell)
    return text.replace("\\|", "|").replace("**", "").replace("`", "").strip()


def _number(raw: str, prefix: str) -> int | None:
    match = re.fullmatch(rf"(?:{re.escape(prefix)}[- ]?)?(\d+)", raw.strip(), re.IGNORECASE)
    return int(match.group(1)) if match else None


def table_rows(text: str, opts: dict) -> list[dict]:
    """Linhas de todas as tabelas cujo cabeçalho tem as colunas obrigatórias."""
    required = [
        opts[key]
        for key in (
            "id_column",
            "title_column",
            "depends_column",
            "acceptance_column",
            "status_column",
        )
    ]
    lines = text.splitlines()
    rows: list[dict] = []
    header: list[str] | None = None
    header_block = ""
    fenced = False
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            fenced, header = not fenced, None
            continue
        if fenced or not stripped.startswith("|"):
            header = None
            continue
        cells = _cells(line)
        if header is None:
            following = lines[index + 1] if index + 1 < len(lines) else ""
            names = [_plain(cell) for cell in cells]
            if all(name in names for name in required) and following.strip().startswith("|"):
                header, header_block = names, f"{line}\n{following}"
            continue
        if cells and all(SEPARATOR_CELL_RE.match(cell) for cell in cells):
            continue
        if len(cells) != len(header):
            raise ValueError(
                f"linha {index + 1} do plano tem {len(cells)} colunas, o cabeçalho tem "
                f"{len(header)} (há um '|' sem escape?)"
            )
        rows.append(
            {
                "cells": dict(zip(header, cells)),
                "line": line,
                "header": header_block,
                "number": index + 1,
            }
        )
    return rows


def _status(cell: str, opts: dict, ident: str) -> str:
    text = _plain(cell).casefold()
    if not text:
        return "todo"
    for key in STATE_KEYS:
        for state in opts[key]:
            # O estado é o começo da célula ("Concluído (#12)", "Concluído, aprovado em…").
            if re.match(rf"{re.escape(state)}(?!\w)", text):
                return STATUS_BY_KEY[key]
    raise ValueError(
        f"{ident}: estado não reconhecido {_plain(cell)!r}; ajuste a célula ou as listas "
        "*_states de queue.options"
    )


def _dependencies(cell: str, opts: dict, ident: str) -> tuple[list[int], list[str]]:
    """`07, 12` → dependências; `81 + aprovação do dono` → dependência e gate de decisão."""
    text = _plain(cell)
    if text.casefold() in NO_DEPENDENCY:
        return [], []
    numbers: list[int] = []
    gates: list[str] = []
    for part in re.split(r"[,;]", text):
        head, *extras = part.split("+")
        number = _number(head, opts["id_prefix"])
        if number is None:
            raise ValueError(
                f"{ident}: dependência não reconhecida {part.strip()!r} em "
                f"{opts['depends_column']!r}"
            )
        numbers.append(number)
        gates.extend(extra.strip() for extra in extras if extra.strip())
    return list(dict.fromkeys(numbers)), list(dict.fromkeys(gates))


def catalog(repo, ref, options=None) -> dict:
    opts = parser_options(options)
    source = RepoSource(repo, ref)
    text = source.read(opts["plan_file"])
    units: dict[int, dict] = {}
    for row in table_rows(text, opts):
        cells = row["cells"]
        raw_id = _plain(cells[opts["id_column"]])
        number = _number(raw_id, opts["id_prefix"])
        if number is None or not raw_id.upper().startswith(opts["id_prefix"]):
            raise ValueError(f"linha {row['number']} do plano: ID inválido {raw_id!r}")
        ident = raw_id.upper()
        if number in units:
            raise ValueError(f"unidade duplicada no plano: {ident}")
        depends, gates = _dependencies(cells[opts["depends_column"]], opts, ident)
        units[number] = {
            "id": ident,
            "title": _plain(cells[opts["title_column"]]),
            "milestone": _plain(cells.get(opts["milestone_column"], "")),
            "source_status": _plain(cells[opts["status_column"]]),
            "status": _status(cells[opts["status_column"]], opts, ident),
            "depends": depends,
            "gates": gates,
            "rank": len(units),
            "row": row,
        }
    if not units:
        raise ValueError(f"nenhuma unidade {opts['id_prefix']}-NN em {opts['plan_file']}")
    for unit in units.values():
        for number in unit["depends"]:
            if number not in units:
                raise ValueError(f"{unit['id']}: dependência inexistente no plano: {number}")
    return {"units": units, "source": source, "opts": opts}


def _lookup(catalog_data: dict, raw: str) -> int:
    opts, units = catalog_data["opts"], catalog_data["units"]
    number = _number(str(raw), opts["id_prefix"])
    if number is None:
        raise ValueError(f"id inválido: {raw!r} (esperado {opts['id_prefix']}-NN)")
    if number not in units:
        raise ValueError(f"{raw} não encontrado em {opts['plan_file']}")
    return number


def _select(data: dict, selector: dict) -> tuple[list[int], str, str]:
    units = data["units"]
    kind = str(selector.get("kind") or "").strip()
    if kind in {"single", "unit"}:
        raw = selector.get("id", selector.get("unit", selector.get("value")))
        if raw is None:
            raise ValueError("informe --unit")
        return [_lookup(data, raw)], "single", str(raw)
    if kind in {"units", "list"}:
        raw = selector.get("units", selector.get("value"))
        if isinstance(raw, (list, tuple)):
            raw = ",".join(str(item) for item in raw)
        wanted = [_lookup(data, item) for item in str(raw or "").split(",") if item.strip()]
        if not wanted:
            raise ValueError("--units vazio")
        if len(set(wanted)) != len(wanted):
            raise ValueError("unidade repetida em --units")
        return wanted, "units" if len(wanted) > 1 else "single", str(raw)
    if kind == "range":
        start = selector.get("from", selector.get("from_id"))
        end = selector.get("to", selector.get("to_id"))
        if not (start and end):
            raise ValueError("informe --from e --to juntos")
        low, high = _lookup(data, start), _lookup(data, end)
        if low > high:
            raise ValueError("intervalo invertido")
        return [n for n in sorted(units) if low <= n <= high], "range", f"{start}..{end}"
    if kind in {"milestone", "phase"}:
        raw = str(selector.get("phase", selector.get("milestone", selector.get("value", "")))).strip()
        chosen = [n for n, unit in units.items() if unit["milestone"].casefold() == raw.casefold()]
        if not raw or not chosen:
            names = dict.fromkeys(u["milestone"] for u in units.values() if u["milestone"])
            raise ValueError(f"marco inexistente: {raw!r}; disponíveis: {', '.join(names)}")
        return chosen, "milestone", raw
    raise ValueError("informe exatamente um: --unit, --units, --from/--to ou --milestone")


def _order(data: dict, selected: set[int]) -> list[int]:
    """Kahn estável: dependências primeiro, ordem das linhas do plano entre itens liberados."""
    units, remaining, order = data["units"], set(selected), []
    while remaining:
        ready = [n for n in remaining if not set(units[n]["depends"]) & remaining]
        if not ready:
            cycle = ", ".join(sorted(units[n]["id"] for n in remaining))
            raise ValueError(f"ciclo de dependências: {cycle}")
        chosen = min(ready, key=lambda n: units[n]["rank"])
        remaining.remove(chosen)
        order.append(chosen)
    return order


def _contract(data: dict, number: int, selected: set[int]) -> dict:
    units, opts = data["units"], data["opts"]
    unit = units[number]
    status = unit["status"]
    done, dropped = status == "delivered", status == "dropped"
    pending = [n for n in unit["depends"] if n not in selected and units[n]["status"] != "delivered"]
    return {
        "id": unit["id"],
        "kind": "task",
        "title": unit["title"],
        "source_path": opts["plan_file"],
        "source_status": unit["source_status"],
        "status": status,
        "done": done,
        "dropped": dropped,
        "runnable": status in {"ready", "in_progress"},
        "checks": {"total": 1, "open": 0 if (done or dropped) else 1},
        "depends_on": [units[n]["id"] for n in unit["depends"]],
        # Gate escrito na célula ("+ aprovação do dono") já foi resolvido se a unidade fechou.
        "decision_gates": [] if (done or dropped) else list(unit["gates"]),
        # Só o que ainda falta entregar fora da seleção bloqueia a unidade.
        "external_dependencies": [
            {
                "id": units[n]["id"],
                "declared_status": units[n]["source_status"],
                "path": opts["plan_file"],
            }
            for n in pending
        ],
        "risk": {"level": "normal", "source": "pre_voo", "reasons": []},
        "facets": {
            "platform": "",
            "epic": "",
            "milestone": unit["milestone"],
            "workstream": "",
            "priority": "",
            "severity": "",
            "foundation": False,
        },
        "definition_digest": sha256_text(unit["row"]["line"]),
        "extra": {"phase": unit["milestone"], "line": unit["row"]["number"]},
    }


def resolve(repo, ref: str | None = None, options=None, selector=None) -> dict:
    if not isinstance(selector, dict):
        raise ValueError("selector obrigatório")
    if ref is None:
        ref = default_ref(repo)
    data = catalog(repo, ref, options)
    requested, kind, default_raw = _select(data, selector)
    include_deps = selector.get("include_deps", False)
    if type(include_deps) is not bool:
        raise ValueError("inclusão de pré-requisitos deve ser booleana e autorizada")
    selected = set(requested)
    if include_deps:
        queue = list(requested)
        while queue:
            for number in data["units"][queue.pop()]["depends"]:
                if number not in selected and data["units"][number]["status"] != "delivered":
                    selected.add(number)
                    queue.append(number)
    order = _order(data, selected)
    contract = [_contract(data, number, selected) for number in order]
    ids = [unit["id"] for unit in contract]
    priority = [data["units"][n]["id"] for n in sorted(selected, key=lambda n: data["units"][n]["rank"])]
    raw = selector.get("raw")
    input_raw = default_raw if raw is None else str(raw)
    source = data["source"]
    return {
        "schema": 1,
        "repo": str(source.repo),
        "parser": "plan_table",
        "source_ref": source.ref,
        "source_sha": source.sha,
        "selector": {"kind": kind, "raw": input_raw, "include_deps": include_deps},
        "scope": {
            "input": input_raw,
            "requested_ids": [data["units"][n]["id"] for n in requested],
            "unit_ids": ids,
        },
        "ordering": {
            "policy": "plan-table-order-v1",
            "digest": ordering_digest_for(priority, contract),
            "priority_ids": priority,
        },
        "units": contract,
    }


def show(repo, ref: str | None = None, options=None, unit_id: str = "") -> str:
    if ref is None:
        ref = default_ref(repo)
    data = catalog(repo, ref, options)
    row = data["units"][_lookup(data, unit_id)]["row"]
    return f"{row['header']}\n{row['line']}\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="plan_table.py", description=__doc__)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--ref")
    parser.add_argument("--config")
    parser.add_argument("--unit", required=True)
    args = parser.parse_args(argv)
    try:
        import sk_config

        loaded = sk_config.load_config(args.repo, config=args.config)
        ref = args.ref if args.ref is not None else loaded["queue"].get("ref", "")
        print(json.dumps(
            resolve(args.repo, ref, loaded["queue"]["options"], {"kind": "single", "id": args.unit}),
            ensure_ascii=False,
            indent=2,
        ))
    except Exception as exc:
        print(f"plan_table: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
