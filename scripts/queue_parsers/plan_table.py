#!/usr/bin/env python3
"""Parser de fila `plan_table`: as unidades são linhas de uma tabela Markdown de um plano.

Serve a repositórios que já controlam pacotes de trabalho numa tabela (`| WP | Depende de |
Entrega | Aceite | Estado |`) e não querem um segundo backlog. A entrega é marcada na própria
célula de estado (`queue.on_done = "markdown_before_pr"`).

Fail closed: estado, ID ou dependência que não dá para interpretar é erro, nunca suposição; linha
com ID de unidade que ficou fora de uma tabela legível também é erro, nunca unidade omitida.
Colunas além das configuradas são ignoradas na resolução e aparecem inteiras no `show`.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata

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
REQUIRED_COLUMNS = (
    "id_column",
    "title_column",
    "depends_column",
    "acceptance_column",
    "status_column",
)
# Só estas aceitam "" (a tabela não tem a coluna). O nome inteiro, já passado por `fold`, casa com o
# padrão: o doctor o usa para sugerir e o parser para recusar `""` quando a coluna existe. Nome que
# só contém a palavra ("Data de aceite") é outra coluna.
OPTIONAL_COLUMNS = {
    "depends_column": re.compile(
        r"depende(?: de)?|depends(?: on)?|dependencias?|dependency|dependencies|deps?|"
        r"pre-? ?requisitos?|prerequisites?|blocked by|bloquead[oa] por|requer|requires"
    ),
    "acceptance_column": re.compile(
        r"(?:criterios? (?:de|do) )?(?:aceite|aceitacao)|criterios?|criteria|"
        r"acceptance(?: criteria| criterion)?|done when|definition of done|dod|pronto quando"
    ),
}
STATUS_BY_KEY = {
    "done_states": "delivered",
    "in_progress_states": "in_progress",
    "ready_states": "ready",
    "not_ready_states": "todo",
    "dropped_states": "dropped",
}
NO_DEPENDENCY = {"", "-", "—", "–", "nada", "nenhum", "nenhuma", "none", "nothing", "n/a", "na"}
LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
CELL_SPLIT_RE = re.compile(r"(?<!\\)\|")
SEPARATOR_CELL_RE = re.compile(r"^:?-+:?$")
ID_RE = re.compile(r"([A-Z][A-Z0-9]*?)[- ]?\d+")
FENCE_RE = re.compile(r"^(`{3,}(?=[^`]*$)|~{3,})")
BLOCK_START_RE = re.compile(r"^(?:#{1,6}\s|>|[-*+]\s|<)")
# Depois do estado só cabe anotação separada por pontuação: "Concluído (#12)", "Concluído, em…".
STATE_TAIL = r"(?:\s*[(\[,;:.]|\s+[-–—]\s|\s*$)"
EMPTY_CELL = {"", "-", "—", "–"}


def fold(text: str) -> str:
    """Nome de coluna sem acento, caixa, pontuação, parênteses, `_` nem espaço repetido."""
    norm = unicodedata.normalize("NFKD", text)
    plain = "".join(c for c in norm if not unicodedata.combining(c)).casefold()
    return " ".join(re.sub(r"\([^)]*\)|[^\w\s-]|_", " ", plain).split())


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
            if value == "" and key in OPTIONAL_COLUMNS:
                continue
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"queue.options.{key} deve ser texto não vazio")
            merged[key] = value.strip()
    owner: dict[str, str] = {}
    for key in STATE_KEYS:
        for state in merged[key]:
            if owner.setdefault(state, key) != key:
                raise ValueError(
                    f"queue.options: estado {state!r} está em {owner[state]} e em {key}"
                )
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


def _is_separator(line: str, columns: int) -> bool:
    cells = _cells(line)
    return (
        "|" in line
        and len(cells) == columns
        and all(SEPARATOR_CELL_RE.match(cell) for cell in cells)
    )


def _plain(cell: str) -> str:
    text = LINK_RE.sub(r"\1", cell)
    return text.replace("\\|", "|").replace("**", "").replace("`", "").strip()


def _number(raw: str, prefix: str) -> int | None:
    match = re.fullmatch(rf"(?:{re.escape(prefix)}[- ]?)?(\d+)", raw.strip(), re.IGNORECASE)
    return int(match.group(1)) if match else None


def _visible_lines(text: str) -> list[str]:
    """Linhas do plano com cercas de código e comentários HTML de bloco em branco."""
    lines: list[str] = []
    fence = ""
    comment = False
    opened = 0
    for index, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if fence:
            if set(stripped) == {fence[0]} and len(stripped) >= len(fence):
                fence = ""
            lines.append("")
        elif comment:
            comment = "-->" not in stripped
            lines.append("")
        elif match := FENCE_RE.match(stripped):
            fence, opened = match.group(1), index
            lines.append("")
        elif stripped.startswith("<!--"):
            comment, opened = "-->" not in stripped, index
            lines.append("")
        else:
            lines.append(line)
    if fence or comment:
        what = "cerca de código" if fence else "comentário HTML"
        raise ValueError(f"linha {opened} do plano: {what} sem fechamento")
    return lines


def scan_tables(text: str) -> tuple[list[dict], list[tuple[int, str]]]:
    """Tabelas Markdown do texto e as linhas com `|` que não pertencem a nenhuma."""
    lines = _visible_lines(text)
    tables: list[dict] = []
    loose: list[tuple[int, str]] = []
    current: dict | None = None
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not CELL_SPLIT_RE.search(stripped) or BLOCK_START_RE.match(stripped):
            current = None
        elif current is not None:
            current["rows"].append((index + 1, line))
        else:
            names = [_plain(cell) for cell in _cells(line)]
            following = lines[index + 1] if index + 1 < len(lines) else ""
            if _is_separator(following, len(names)):
                current = {"names": names, "header": f"{line}\n{following}", "rows": []}
                tables.append(current)
                index += 1
            else:
                loose.append((index + 1, line))
        index += 1
    return tables, loose


def _mentioned(cell: str, opts: dict) -> list[int]:
    pattern = rf"(?<![A-Z0-9-]){re.escape(opts['id_prefix'])}[- ]?(\d+)"
    return [int(raw) for raw in re.findall(pattern, _plain(cell), re.IGNORECASE)]


def foreign_prefix(table: dict, position: int, prefix: str) -> str:
    """Prefixo comum da tabela quando todos os IDs são de outro prefixo; senão, vazio."""
    found = set()
    for _, line in table["rows"]:
        cells = _cells(line)
        raw = _plain(cells[position]).upper() if position < len(cells) else ""
        match = ID_RE.fullmatch(raw)
        if not match:
            return ""
        found.add(match.group(1))
    return found.pop() if len(found) == 1 and prefix not in found else ""


def table_rows(text: str, opts: dict) -> list[dict]:
    """Linhas de todas as tabelas cujo cabeçalho tem as colunas obrigatórias.

    ID de unidade em linha solta, ou em outra tabela sem existir nas tabelas de unidades, é erro:
    seria uma unidade omitida em silêncio.
    """
    required = [opts[key] for key in REQUIRED_COLUMNS if opts[key]]
    tables, loose = scan_tables(text)
    for number, line in loose:
        cells = _cells(line)
        first = _plain(cells[0]) if cells else ""
        lone_id = not first.isdigit() and _number(first, opts["id_prefix"]) is not None
        # Prosa com `|` que só cita um ID não é linha de tabela.
        if lone_id or (line.strip().startswith("|") and _mentioned(first, opts)):
            raise ValueError(
                f"linha {number} do plano tem ID de unidade fora de uma tabela válida "
                "(linha em branco no meio da tabela, ou cabeçalho sem linha separadora?)"
            )
    rows: list[dict] = []
    others: list[tuple[int, int]] = []
    for table in tables:
        header = table["names"]
        if not all(name in header for name in required):
            position = header.index(opts["id_column"]) if opts["id_column"] in header else 0
            for number, line in table["rows"]:
                cells = _cells(line)
                if position < len(cells):
                    others.extend((number, unit) for unit in _mentioned(cells[position], opts))
            continue
        foreign = foreign_prefix(table, header.index(opts["id_column"]), opts["id_prefix"])
        if foreign:
            # `id_prefix` escolhe as unidades: tabela inteira de outro prefixo (riscos, decisões)
            # fica fora, com aviso; prefixo misturado na mesma tabela continua erro.
            print(
                f"plan_table: aviso: tabela na linha {table['rows'][0][0]} só tem IDs {foreign}-NN "
                f"e fica fora da fila {opts['id_prefix']}",
                file=sys.stderr,
            )
            continue
        for key, pattern in OPTIONAL_COLUMNS.items():
            present = [name for name in header if name not in required and pattern.fullmatch(fold(name))]
            if not opts[key] and present:
                raise ValueError(
                    f"queue.options.{key} está vazio, mas a tabela tem a coluna {present[0]!r}"
                )
        for name in (*required, opts["milestone_column"]):
            if header.count(name) > 1:
                raise ValueError(f"coluna {name!r} repetida no cabeçalho da tabela de unidades")
        for number, line in table["rows"]:
            cells = _cells(line)
            if len(cells) != len(header):
                raise ValueError(
                    f"linha {number} do plano tem {len(cells)} colunas, o cabeçalho tem "
                    f"{len(header)} (há um '|' sem escape?)"
                )
            rows.append(
                {
                    "cells": dict(zip(header, cells)),
                    "line": line,
                    "header": table["header"],
                    "number": number,
                }
            )
    if rows:
        known = {_number(_plain(row["cells"][opts["id_column"]]), opts["id_prefix"]) for row in rows}
        for number, unit in others:
            if unit not in known:
                raise ValueError(
                    f"linha {number} do plano cita {opts['id_prefix']}-{unit} numa tabela sem as "
                    f"colunas de unidade ({', '.join(required)}) e ela não existe nas demais"
                )
    return rows


def _status(cell: str, opts: dict, ident: str) -> str:
    text = _plain(cell).casefold()
    if not text:
        return "todo"
    for key in STATE_KEYS:
        for state in opts[key]:
            if re.match(re.escape(state) + STATE_TAIL, text):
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


def parse_units(text: str, opts: dict) -> dict[int, dict]:
    """Unidades do texto do plano, validadas; `opts` já passou por `parser_options`."""
    units: dict[int, dict] = {}
    for row in table_rows(text, opts):
        cells = row["cells"]
        raw_id = _plain(cells[opts["id_column"]])
        number = _number(raw_id, opts["id_prefix"])
        if number is None or not raw_id.upper().startswith(opts["id_prefix"]):
            raise ValueError(f"linha {row['number']} do plano: ID inválido {raw_id!r}")
        # Forma canônica que o resto do motor exige (`WP01` e `WP 01` viram `WP-01`).
        ident = f"{opts['id_prefix']}-{re.search(r'[0-9]+$', raw_id).group()}"
        if number in units:
            raise ValueError(f"unidade duplicada no plano: {ident}")
        title = _plain(cells[opts["title_column"]])
        if title in EMPTY_CELL:
            raise ValueError(f"{ident}: coluna {opts['title_column']!r} vazia")
        status = _status(cells[opts["status_column"]], opts, ident)
        reason = ""
        if (
            status in {"ready", "in_progress"}
            and opts["acceptance_column"]
            and _plain(cells[opts["acceptance_column"]]) in EMPTY_CELL
        ):
            status, reason = "todo", f"coluna {opts['acceptance_column']!r} vazia"
        depends, gates = (
            _dependencies(cells[opts["depends_column"]], opts, ident)
            if opts["depends_column"]
            else ([], [])
        )
        units[number] = {
            "id": ident,
            "title": title,
            "milestone": _plain(cells.get(opts["milestone_column"], "")),
            "source_status": _plain(cells[opts["status_column"]]),
            "status": status,
            "not_ready_reason": reason,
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
    return units


def catalog(repo, ref, options=None) -> dict:
    opts = parser_options(options)
    source = RepoSource(repo, ref)
    units = parse_units(source.read(opts["plan_file"]), opts)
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
        "extra": {
            "phase": unit["milestone"],
            "line": unit["row"]["number"],
            "not_ready_reason": unit["not_ready_reason"],
            # Lacuna declarada no adaptador: o pré-voo resolve, o parser não supõe.
            "undeclared": [
                field
                for key, field in (("depends_column", "depends_on"), ("acceptance_column", "acceptance"))
                if not opts[key]
            ],
        },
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
    if include_deps and not data["opts"]["depends_column"]:
        print(
            "plan_table: aviso: include_deps não expande dependências sem depends_column; "
            "o envelope grava include_deps=false",
            file=sys.stderr,
        )
        include_deps = False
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
