#!/usr/bin/env python3
"""Sugestão de `queue.options` do `plan_table` a partir das tabelas de um plano.

Usado só pelo doctor: propõe, o autor confirma. O parser nunca adivinha coluna nem estado, e toda
sugestão passa por ele antes de ser mostrada: o que ele ainda recusa vai em `notes`.
"""

from __future__ import annotations

import contextlib
import io
import re

from . import plan_table

DATE_RE = re.compile(r"[\d/.\-\s:]*")
NOT_ID_RE = re.compile(r"\b(?:prioridade|priority|severidade|severity|estimativa|estimate|versao|version)\b")
ID_NAMES = ("id", "wp", "key", "chave", "codigo", "code", "ticket")
COLUMN_ALIASES = {
    "title_column": (
        "titulo", "title", "nome", "name", "tarefa", "task", "historia", "story", "feature",
        "funcionalidade", "entrega", "deliverable", "resumo", "summary", "descricao",
        "description", "item", "escopo", "scope",
    ),
    "status_column": ("estado", "status", "situacao", "state"),
    "milestone_column": ("marco", "milestone", "fase", "phase", "etapa", "sprint"),
}
STATE_ALIASES = {
    "done_states": (
        "feito", "finalizado", "done", "completed", "complete", "delivered", "shipped", "closed",
        "merged", "✅", "[x]",
    ),
    "in_progress_states": (
        "in progress", "in-progress", "in review", "doing", "wip", "started", "fazendo",
        "em progresso", "🚧",
    ),
    "ready_states": (
        "todo", "to do", "to-do", "ready", "planned", "pending", "open", "not started",
        "não iniciado", "aberto", "[ ]",
    ),
    "not_ready_states": ("blocked", "draft", "proposed", "waiting", "on hold", "backlog"),
    "dropped_states": ("cancelled", "canceled", "dropped", "abandoned", "won't do"),
}
LABELS = {
    "id_column": "ID",
    "title_column": "título",
    "depends_column": "dependências",
    "acceptance_column": "aceite",
    "status_column": "estado",
    "milestone_column": "marco",
}


def _rows(table: dict) -> list[list[str]]:
    rows = [plan_table._cells(line) for _, line in table["rows"]]
    return [
        [plan_table._plain(cell) for cell in cells]
        for cells in rows
        if len(cells) == len(table["names"])
    ]


def _is_other_role(name: str) -> bool:
    folded = plan_table.fold(name)
    return (
        folded in COLUMN_ALIASES["milestone_column"]
        or bool(NOT_ID_RE.search(folded))
        or any(pattern.fullmatch(folded) for pattern in plan_table.OPTIONAL_COLUMNS.values())
    )


def _id_columns(table: dict) -> list[tuple[int, str]]:
    """Colunas em que toda linha tem um ID `PREFIXO-NN` único e do mesmo prefixo.

    Nome conhecido de ID vem antes: `Epic` ou `Issue` também podem ter valores assim.
    """
    rows = _rows(table)
    found = []
    for position, name in enumerate(table["names"]):
        if not name or _is_other_role(name):
            continue
        cells = [row[position].upper() for row in rows]
        matches = [plan_table.ID_RE.fullmatch(cell) for cell in cells]
        prefixes = {match.group(1) for match in matches if match}
        if cells and all(matches) and len(prefixes) == 1 and len(set(cells)) == len(cells):
            found.append((position, prefixes.pop()))
    return sorted(found, key=lambda item: plan_table.fold(table["names"][item[0]]) not in ID_NAMES)


def _columns(table: dict, id_position: int) -> tuple[dict, list[str]]:
    """Papel → nome da coluna; mais de uma candidata para o papel vira aviso."""
    header, rows = table["names"], _rows(table)
    names = {name: plan_table.fold(name) for i, name in enumerate(header) if i != id_position}
    chosen: dict[str, str] = {}
    notes: list[str] = []
    for role, pattern in plan_table.OPTIONAL_COLUMNS.items():
        found = [name for name, folded in names.items() if pattern.fullmatch(folded)]
        _choose(role, found, chosen, notes)
    for role, aliases in COLUMN_ALIASES.items():
        found = [
            name
            for name, _ in sorted(names.items(), key=lambda item: aliases.index(item[1])
                                  if item[1] in aliases else len(aliases))
            if names[name] in aliases and name not in chosen.values()
        ]
        if role == "title_column":
            # "Entrega" costuma ser prazo: coluna só com datas ou vazia não é título.
            found = [
                name for name in found
                if not all(DATE_RE.fullmatch(row[header.index(name)]) for row in rows)
            ]
        _choose(role, found, chosen, notes)
    return chosen, notes


def _choose(role: str, found: list[str], chosen: dict, notes: list[str]) -> None:
    if found:
        chosen[role] = found[0]
    if len(found) > 1:
        notes.append(f"mais de uma coluna para {LABELS[role]}: " + ", ".join(found))


def _state_options(cells: list[str]) -> tuple[dict, list[str], bool]:
    """Listas `*_states` que precisam crescer, estados sem correspondência e se há emoji.

    Plano que usa um sinônimo recebe todos: a célula vai mudar para estados que ainda não aparecem.
    """
    aliases = {}
    for key in plan_table.STATE_KEYS:
        for state in (*plan_table.DEFAULTS[key], *STATE_ALIASES[key]):
            aliases[state] = key
    known = {state for key in plan_table.STATE_KEYS for state in plan_table.DEFAULTS[key]}
    extra: dict[str, list[str]] = {}
    unknown: list[str] = []
    decorated = False
    for cell in dict.fromkeys(plan_table._plain(cell).casefold() for cell in cells):
        # Mesma fronteira do parser: a anotação depois da pontuação não faz parte do estado.
        state = re.split(r"\s*[(\[,;:.]|\s+[-–—]\s", cell, maxsplit=1)[0].strip() or cell
        if not state or state in known:
            continue
        key = aliases.get(state)
        if key is None:
            key = aliases.get(re.sub(r"^[^\w\[]+", "", state))
            decorated = decorated or key is not None
        if key is None:
            unknown.append(state)
        elif state not in extra.setdefault(key, []):
            extra[key].append(state)
    if not extra:
        return {}, unknown, decorated
    options = {
        key: list(dict.fromkeys(
            [*plan_table.DEFAULTS[key], *extra.get(key, []), *STATE_ALIASES[key]]
        ))
        for key in plan_table.STATE_KEYS
    }
    return options, unknown, decorated


def _suggest_for(text: str, tables: list[dict], table: dict) -> dict | None:
    defaults = plan_table.DEFAULTS
    header = table["names"]
    is_canonical = {defaults[key] for key in plan_table.REQUIRED_COLUMNS} <= set(header)
    candidates = _id_columns(table)
    located = candidates[0] if candidates else None
    if is_canonical:
        # Linha inválida não esconde um plano que já usa as colunas do parser.
        position = header.index(defaults["id_column"])
        prefix = dict(candidates).get(position, defaults["id_prefix"])
        columns = {key: defaults[key] for key in plan_table.REQUIRED_COLUMNS}
        milestone = _columns(table, position)[0].get("milestone_column")
        if milestone:
            columns["milestone_column"] = milestone
        notes: list[str] = []
    elif located:
        position, prefix = located
        columns, notes = _columns(table, position)
        columns["id_column"] = header[position]
        if "title_column" not in columns or "status_column" not in columns:
            return None
        if len(candidates) > 1:
            notes.append("mais de uma coluna para ID: " + ", ".join(header[i] for i, _ in candidates))
        absent = [key for key in plan_table.OPTIONAL_COLUMNS if key not in columns]
        for key in absent:
            columns[key] = ""
            notes.append(f"tabela sem coluna de {LABELS[key]}")
        unmapped = [name for name in header if name and name not in columns.values()]
        if absent and unmapped:
            notes.append("colunas não mapeadas, confira se alguma é a que falta: " + ", ".join(unmapped))
        if "depends_column" in absent:
            opts = {"id_prefix": prefix}
            for name in unmapped:
                if any(plan_table._mentioned(row[header.index(name)], opts) for row in _rows(table)):
                    notes.append(f"a coluna {name!r} cita IDs {prefix}-NN e parece ser de dependências")
    else:
        return None

    # Mesmo critério do parser: toda tabela com as colunas mapeadas é da fila.
    required = [columns[key] for key in plan_table.REQUIRED_COLUMNS if columns[key]]
    statuses: list[str] = []
    for other in tables:
        names = other["names"]
        if not set(required) <= set(names):
            continue
        foreign = plan_table.foreign_prefix(other, names.index(columns["id_column"]), prefix)
        if foreign:
            notes.append(f"há tabela com IDs {foreign}-NN, que fica fora da fila {prefix}")
            continue
        statuses.extend(row[names.index(columns["status_column"])] for row in _rows(other))
    states, unknown, decorated = _state_options(statuses)
    if decorated:
        notes.append("estados com emoji: inclua também as formas que ainda não aparecem no plano")
    if unknown:
        notes.append(
            "estados sem correspondência, inclua nas listas *_states: " + ", ".join(unknown)
        )
    proposed = {"id_prefix": prefix, **columns, **states}
    options = {
        key: proposed[key] for key in defaults if key in proposed and proposed[key] != defaults[key]
    }
    accepted = not unknown
    if accepted:
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                plan_table.parse_units(text, plan_table.parser_options(options))
        except ValueError as exc:
            accepted = False
            notes.append(f"com este mapeamento o parser ainda recusa o plano: {exc}")
    return {
        "options": options,
        "notes": list(dict.fromkeys(notes)),
        "summary": ", ".join(
            f"{label}={columns[key]}" if columns.get(key) else f"sem {label}"
            for key, label in LABELS.items()
            if key != "milestone_column" or columns.get(key)
        ),
        "canonical": is_canonical,
        "rank": (is_canonical, accepted, sum(bool(name) for name in columns.values())),
    }


def suggest(text: str) -> dict | None:
    """`{"options", "notes", "summary", "canonical"}` da melhor tabela de unidades, ou None.

    `options` só traz o que difere do padrão do parser; coluna de dependência ou de aceite
    ausente vira `""` com aviso. Tabela com as colunas padrão (`canonical`) tem precedência; entre
    as demais, vence a que o parser aceita e que tem mais colunas mapeadas.
    """
    tables, _ = plan_table.scan_tables(text)
    found = [item for item in (_suggest_for(text, tables, table) for table in tables) if item]
    return max(found, key=lambda item: item["rank"]) if found else None


def has_columns(text: str, opts: dict) -> bool:
    """O plano tem tabela de unidades com as colunas e o prefixo de `opts` (linha ruim não conta)."""
    required = [opts[key] for key in plan_table.REQUIRED_COLUMNS if opts[key]]
    for table in plan_table.scan_tables(text)[0]:
        names = table["names"]
        if set(required) <= set(names) and not plan_table.foreign_prefix(
            table, names.index(opts["id_column"]), opts["id_prefix"]
        ):
            return True
    return False


def merge_states(existing: dict, suggested: dict) -> dict:
    """Listas de estado do adaptador mais as sugeridas, sem mover estado que o autor já colocou."""
    chosen = {
        state.strip().casefold()
        for key in plan_table.STATE_KEYS
        for state in existing.get(key, [])
    }
    merged = {}
    for key in plan_table.STATE_KEYS:
        if key in existing or key in suggested:
            extra = [state for state in suggested.get(key, []) if state not in chosen]
            merged[key] = [*existing.get(key, []), *extra]
    return merged
