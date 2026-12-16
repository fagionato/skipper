#!/usr/bin/env python3
"""Parser de fila `backlog_dir`: um arquivo Markdown por unidade com frontmatter simples.

Porte das regras de backlog em diretório (épico por refs no corpo + `epic:` do frontmatter,
faixa do mesmo tipo, lista mista na ordem dada, bug nunca em épico) adaptado ao envelope
`schema: 1`. Sem risco de unidade no parser: risco fica para o pré-voo.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata

if __package__ in (None, ""):
    import sys as _sys
    from pathlib import Path as _Path

    _sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
    from queue_parsers.common import RepoSource, default_ref, ordering_digest_for, sha256_text
else:
    from .common import RepoSource, default_ref, ordering_digest_for, sha256_text

BACKLOG = "docs/product/backlog"
KINDS = {
    "US": ("story", "stories"),
    "TASK": ("task", "tasks"),
    "BUG": ("bug", "bugs"),
    "EP": ("epic", "epics"),
}
ID_RE = re.compile(r"^(US|TASK|BUG|EP)-?(\d+)$", re.IGNORECASE)
FILE_RE = re.compile(r"^(US|TASK|BUG|EP)-(\d+)(?:-[^/]*)?\.md$")
REF_RE = re.compile(r"\b(US|TASK)-(\d{3,})\b")
CLOSED = {"done"}
SKIPPED = {"dropped"}
IN_PROGRESS_STATES = {"in-progress", "in_progress", "in progress", "doing"}

DEFAULTS = {
    "root": BACKLOG,
    "kinds": ["EP", "US", "TASK", "BUG"],
    "done_states": ["done"],
    "dropped_states": ["dropped"],
    "not_ready_states": ["backlog", ""],
    "include_epic_body_refs": True,
}


def parser_options(options=None) -> dict:
    merged = dict(DEFAULTS)
    if options:
        if not isinstance(options, dict):
            raise ValueError("queue.options deve ser uma tabela")
        unknown = [key for key in options if key not in DEFAULTS]
        if unknown:
            raise ValueError(
                "queue.options tem chave(s) desconhecida(s): "
                + ", ".join(str(key) for key in sorted(unknown))
            )
        merged.update(options)
    root = merged.get("root")
    if not isinstance(root, str) or not root.strip():
        raise ValueError("queue.options.root deve ser texto não vazio")
    merged["root"] = root.strip().strip("/")
    kinds_raw = merged.get("kinds")
    if not isinstance(kinds_raw, (list, tuple)) or not kinds_raw:
        raise ValueError("queue.options.kinds deve ser uma lista não vazia")
    kinds = []
    for item in kinds_raw:
        if not isinstance(item, str) or item.strip().upper() not in KINDS:
            raise ValueError(f"queue.options.kinds contém tipo inválido: {item!r}")
        kinds.append(item.strip().upper())
    merged["kinds"] = list(dict.fromkeys(kinds))
    for key in ("done_states", "dropped_states", "not_ready_states"):
        values = merged.get(key)
        if not isinstance(values, (list, tuple)) or not all(
            isinstance(item, str) for item in values
        ):
            raise ValueError(f"queue.options.{key} deve ser uma lista de textos")
        merged[key] = [item.strip() for item in values]
    if not isinstance(merged.get("include_epic_body_refs"), bool):
        raise ValueError("queue.options.include_epic_body_refs deve ser booleano")
    return merged


def id_patterns(options=None) -> dict[str, str]:
    """Padrões regex dos IDs canônicos dos tipos habilitados em `queue.options.kinds`."""
    opts = parser_options(options)
    mapping = {
        "US": ("story", r"US-\d+"),
        "TASK": ("task", r"TASK-\d+"),
        "BUG": ("bug", r"BUG-\d+"),
        "EP": ("epic", r"EP-\d+"),
    }
    patterns = {}
    for prefix in opts["kinds"]:
        kind, pattern = mapping[prefix]
        patterns[kind] = pattern
    return patterns


def canonical_id(raw: str, allowed=("US", "TASK", "BUG")) -> str:
    match = ID_RE.match(raw.strip())
    if not match or match.group(1).upper() not in allowed:
        raise ValueError(
            f"id inválido: {raw!r} (esperado {', '.join(a + '-NNN' for a in allowed)})"
        )
    return f"{match.group(1).upper()}-{int(match.group(2)):03d}"


class Source:
    """Lê arquivos do backlog de um ref do git ou, com ref vazio, do diretório."""

    def __init__(self, repo: str, ref: str, root: str = BACKLOG):
        self.source = RepoSource(repo, ref)
        self.repo, self.ref = self.source.repo, self.source.ref
        self.root = root.strip("/")
        self.sha = self.source.sha

    def files(self, sub: str, root: str | None = None) -> list[str]:
        base = f"{root or self.root}/{sub}"
        return [f"{base}/{name}" for name in self.source.list_dir(base) if name.strip()]

    def read(self, path: str) -> str:
        return self.source.read(path)


def frontmatter(text: str) -> dict:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    data = {}
    for line in text[3:end].splitlines():
        if ":" not in line or line.startswith((" ", "\t", "#")):
            continue
        key, _, value = line.partition(":")
        value = re.sub(r"\s+#.*$", "", value).strip().strip('"').strip("'")
        data[key.strip()] = value
    return data


def load_units(src: Source, prefix: str, options=None) -> dict[str, dict]:
    opts = parser_options(options)
    if prefix not in opts["kinds"]:
        return {}
    kind, sub = KINDS[prefix]
    units = {}
    for path in src.files(sub, opts["root"]):
        match = FILE_RE.match(path.rsplit("/", 1)[-1])
        if not match or match.group(1) != prefix:
            continue
        text = src.read(path)
        meta = frontmatter(text)
        uid = meta.get("id") or f"{prefix}-{int(match.group(2)):03d}"
        state = meta.get("state", "")
        dropped = state in opts["dropped_states"]
        done = state in opts["done_states"]
        not_ready = state in opts["not_ready_states"]
        units[uid] = {
            "id": uid,
            "kind": kind,
            "title": meta.get("title", ""),
            "epic": meta.get("epic", ""),
            "phase": meta.get("epic", ""),
            "state": state,
            "priority": meta.get("priority", ""),
            "severity": meta.get("severity", ""),
            "path": path,
            "done": done,
            "dropped": dropped,
            "ready": not not_ready,
            "total": 1,
            "open": 0 if (done or dropped) else 1,
            "text": text,
            "meta": meta,
        }
    return units


def number(uid: str) -> int:
    return int(uid.split("-", 1)[1])


def select_epic(src: Source, raw: str, options=None):
    opts = parser_options(options)
    epic_id = canonical_id(raw, ("EP",))
    epics = load_units(src, "EP", opts)
    if epic_id not in epics:
        raise ValueError(f"{epic_id} não encontrado em {opts['root']}/epics")
    pool = {**load_units(src, "US", opts), **load_units(src, "TASK", opts)}
    body = epics[epic_id]["text"]
    order = []
    if opts["include_epic_body_refs"]:
        for match in REF_RE.finditer(body.split("\n---", 1)[-1]):
            uid = f"{match.group(1)}-{int(match.group(2)):03d}"
            if uid in pool and uid not in order:
                order.append(uid)
    rest = sorted(
        (u for u in pool if pool[u]["epic"] == epic_id and u not in order),
        key=lambda u: (u.startswith("TASK"), number(u)),
    )
    foreign = [u for u in order if pool[u]["epic"] not in ("", epic_id)]
    if foreign:
        raise ValueError(
            f"{epic_id} cita unidade(s) de outro épico: {', '.join(foreign)}"
        )
    chosen = [pool[u] for u in order + rest]
    scope = {
        "kind": "epic",
        "epic": epic_id,
        "epic_title": epics[epic_id]["title"],
        "epic_state": epics[epic_id]["state"],
    }
    return chosen, scope


def select_range(src: Source, start_raw: str, end_raw: str, options=None):
    opts = parser_options(options)
    start, end = canonical_id(start_raw), canonical_id(end_raw)
    prefix = start.split("-")[0]
    if end.split("-")[0] != prefix:
        raise ValueError("--from e --to precisam ser do mesmo tipo (US, TASK ou BUG)")
    if prefix not in opts["kinds"]:
        raise ValueError(f"tipo {prefix} desabilitado em queue.options.kinds")
    units = load_units(src, prefix, opts)
    for uid in (start, end):
        if uid not in units:
            raise ValueError(f"{uid} não encontrado em {opts['root']}/{KINDS[prefix][1]}")
    lo, hi = sorted((number(start), number(end)))
    chosen = [
        units[u]
        for u in sorted(units, key=number)
        if lo <= number(u) <= hi
    ]
    scope = {"kind": "range", "from": chosen[0]["id"], "to": chosen[-1]["id"]}
    return chosen, scope


def select_units(src: Source, raw, options=None):
    opts = parser_options(options)
    if isinstance(raw, (list, tuple)):
        raw = ",".join(str(item) for item in raw)
    wanted = [canonical_id(item) for item in str(raw).split(",") if item.strip()]
    if not wanted:
        raise ValueError("--units vazio")
    if len(set(wanted)) != len(wanted):
        raise ValueError("unidade repetida em --units")
    pool = {}
    for prefix in {u.split("-")[0] for u in wanted}:
        pool.update(load_units(src, prefix, opts))
    missing = [u for u in wanted if u not in pool]
    if missing:
        raise ValueError(f"não encontrado(s) no backlog: {', '.join(missing)}")
    kinds = {u.split("-")[0] for u in wanted}
    kind = "single" if len(wanted) == 1 else ("bugs" if kinds == {"BUG"} else "units")
    return [pool[u] for u in wanted], {"kind": kind, "units": wanted}


def slugify(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text)
    ascii_text = norm.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_text).strip("-").lower()
    slug = re.sub(r"-{2,}", "-", slug)
    return slug[:48].strip("-") or "unidade"


def _contract_status(state: str, opts: dict) -> str:
    if state in opts["done_states"]:
        return "delivered"
    if state in opts["dropped_states"]:
        return "dropped"
    if state in opts["not_ready_states"]:
        return "todo"
    if state.lower() in IN_PROGRESS_STATES:
        return "in_progress"
    return "ready"


def _unit_to_contract(unit: dict, opts: dict) -> dict:
    meta = unit.get("meta") or {}
    state = unit["state"]
    status = _contract_status(state, opts)
    done = status == "delivered"
    dropped = status in {"dropped", "retired"}
    runnable = status in {"ready", "in_progress"}
    total = 1
    open_count = 0 if (done or dropped) else 1
    return {
        "id": unit["id"],
        "kind": unit["kind"],
        "title": unit["title"],
        "source_path": unit["path"],
        "source_status": state,
        "status": status,
        "done": done,
        "dropped": dropped,
        "runnable": runnable,
        "checks": {"total": total, "open": open_count},
        "depends_on": [],
        "decision_gates": [],
        "external_dependencies": [],
        "risk": {"level": "normal", "source": "pre_voo", "reasons": []},
        "facets": {
            "platform": meta.get("platform", ""),
            "epic": unit.get("epic", ""),
            "milestone": meta.get("milestone", ""),
            "workstream": meta.get("workstream", ""),
            "priority": unit.get("priority", ""),
            "severity": unit.get("severity", ""),
            "foundation": False,
            "type": meta.get("type", unit["kind"]),
            "state": state,
        },
        "definition_digest": sha256_text(unit["text"]),
        "extra": {
            "epic": unit.get("epic", ""),
            "phase": unit.get("epic", ""),
            "state": state,
            "path": unit["path"],
            "ready": bool(unit.get("ready", runnable)),
        },
    }


def resolve(repo, ref: str | None = None, options=None, selector=None) -> dict:
    opts = parser_options(options)
    if not isinstance(selector, dict):
        raise ValueError("selector obrigatório")
    if ref is None:
        ref = default_ref(repo)
    src = Source(repo, ref, opts["root"])
    kind = str(selector.get("kind") or "").strip()
    raw_selector = selector.get("raw")
    if kind == "epic":
        raw = selector.get("epic", selector.get("value"))
        if not raw:
            raise ValueError("informe --epic")
        chosen, scope = select_epic(src, str(raw), opts)
        raw_selector = raw_selector if raw_selector is not None else str(raw)
    elif kind == "range":
        from_raw = selector.get("from", selector.get("from_id"))
        to_raw = selector.get("to", selector.get("to_id"))
        if not (from_raw and to_raw):
            raise ValueError("informe --from e --to juntos")
        chosen, scope = select_range(src, str(from_raw), str(to_raw), opts)
        raw_selector = raw_selector if raw_selector is not None else f"{from_raw}..{to_raw}"
    elif kind in {"units", "list", "single", "unit", "bugs"}:
        raw = selector.get("units", selector.get("id", selector.get("unit", selector.get("value"))))
        if raw is None:
            raise ValueError("informe --units")
        if isinstance(raw, (list, tuple)):
            raw = ",".join(str(item) for item in raw)
        chosen, scope = select_units(src, str(raw), opts)
        raw_selector = raw_selector if raw_selector is not None else str(raw)
    else:
        raise ValueError("informe exatamente um: --epic, --from/--to ou --units")
    if not chosen:
        raise ValueError("escopo resolvido ficou vazio (épico sem histórias nem tarefas?)")
    units = [_unit_to_contract(unit, opts) for unit in chosen]
    ids = [unit["id"] for unit in units]
    input_raw = "" if raw_selector is None else str(raw_selector)
    requested_include_deps = selector.get("include_deps", False)
    if type(requested_include_deps) is not bool:
        raise ValueError("inclusão de pré-requisitos deve ser booleana e autorizada")
    include_deps = False
    if requested_include_deps:
        print(
            "backlog_dir: aviso: include_deps não expande dependências neste parser; "
            "o envelope grava include_deps=false",
            file=sys.stderr,
        )
    return {
        "schema": 1,
        "repo": str(src.repo),
        "parser": "backlog_dir",
        "source_ref": src.ref,
        "source_sha": src.sha,
        "selector": {
            "kind": scope["kind"],
            "raw": input_raw,
            "include_deps": include_deps,
        },
        "scope": {
            "input": input_raw,
            "requested_ids": list(ids),
            "unit_ids": list(ids),
        },
        "ordering": {
            "policy": "backlog-order-v1",
            "digest": ordering_digest_for(ids, units),
            "priority_ids": list(ids),
        },
        "units": units,
    }


def show(repo, ref: str | None = None, options=None, unit_id: str = "") -> str:
    opts = parser_options(options)
    if ref is None:
        ref = default_ref(repo)
    src = Source(repo, ref, opts["root"])
    uid = canonical_id(str(unit_id or ""))
    units = load_units(src, uid.split("-")[0], opts)
    if uid not in units:
        raise ValueError(f"{uid} não encontrado no backlog")
    return units[uid]["text"]


def _build_cli():
    parser = argparse.ArgumentParser(prog="backlog_dir.py", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("resolve")
    p.add_argument("--repo", required=True)
    p.add_argument("--ref", default=None)
    p.add_argument("--config")
    p.add_argument("--epic")
    p.add_argument("--from", dest="from_id")
    p.add_argument("--to", dest="to_id")
    p.add_argument("--units")
    p.add_argument("--unit")
    p = sub.add_parser("show")
    p.add_argument("--repo", required=True)
    p.add_argument("--ref", default=None)
    p.add_argument("--config")
    p.add_argument("--unit", required=True)
    p_slug = sub.add_parser("slug", help="gera um slug kebab-case")
    p_slug.add_argument("--text", required=True)
    return parser


def main(argv=None) -> int:
    args = _build_cli().parse_args(argv)
    if args.cmd == "slug":
        print(slugify(args.text))
        return 0
    try:
        import sk_config

        loaded = sk_config.load_config(args.repo, config=args.config)
        options = loaded["queue"]["options"]
        if args.cmd == "resolve":
            if args.epic:
                selector = {"kind": "epic", "epic": args.epic}
            elif args.from_id or args.to_id:
                selector = {"kind": "range", "from": args.from_id, "to": args.to_id}
            else:
                selector = {"kind": "units", "units": args.units or args.unit}
            ref = args.ref if args.ref is not None else loaded["queue"].get("ref", "")
            out = resolve(args.repo, ref, options, selector)
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            ref = args.ref if args.ref is not None else loaded["queue"].get("ref", "")
            sys.stdout.write(show(args.repo, ref, options, args.unit))
    except Exception as exc:
        print(f"backlog_dir: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
