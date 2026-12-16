#!/usr/bin/env python3
"""Parser de fila `cc_plan`: plano versionado com frontmatter JSON estrito e DAG validada.

Porte fiel do parser `cc_queue.py`: valida a DAG inteira, aplica `plan-order-v1` (Kahn estável
+ rank do plano), resolve marco/workstream/faixa/unidade e só inclui pré-requisitos com
`include_deps` explícito. O prefixo de ID (`CC-`) vem de `[queue.options].id_prefix`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from queue_parsers.common import RepoSource, default_ref, git_blob_hash_bytes, ordering_digest_for, sha256_text
else:
    from .common import RepoSource, default_ref, git_blob_hash_bytes, ordering_digest_for, sha256_text

STATUSES = {
    "proposed",
    "blocked",
    "ready",
    "in_progress",
    "implemented",
    "delivered",
    "retired",
}
REVIEW_LIMIT = 3

DEFAULTS = {
    "execution_dir": "docs/execution",
    "plan_file": "docs/execution/plan.md",
    "units_dir": "docs/execution/units",
    "spikes_dir": "docs/execution/spikes",
    "id_prefix": "CC",
    "order_policy": "plan-order-v1",
}


def parser_options(options=None) -> dict:
    if options is not None and not isinstance(options, dict):
        raise ValueError("queue.options deve ser uma tabela")
    raw = dict(options or {})
    unknown = [key for key in raw if key not in DEFAULTS]
    if unknown:
        raise ValueError(
            "queue.options tem chave(s) desconhecida(s): "
            + ", ".join(str(key) for key in sorted(unknown))
        )
    merged = dict(DEFAULTS)
    execution_dir = raw.get("execution_dir")
    if isinstance(execution_dir, str) and execution_dir.strip():
        clean = execution_dir.strip().strip("/")
        merged["execution_dir"] = clean
        if "plan_file" not in raw:
            merged["plan_file"] = f"{clean}/plan.md"
        if "units_dir" not in raw:
            merged["units_dir"] = f"{clean}/units"
        if "spikes_dir" not in raw:
            merged["spikes_dir"] = f"{clean}/spikes"
    for key in merged:
        if key in raw:
            merged[key] = raw[key]
    for key in (
        "execution_dir",
        "plan_file",
        "units_dir",
        "spikes_dir",
        "id_prefix",
        "order_policy",
    ):
        value = merged.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"queue.options.{key} deve ser texto não vazio")
        merged[key] = value.strip().strip("/") if key != "id_prefix" else value.strip()
    prefix = merged["id_prefix"]
    if prefix.endswith("-"):
        prefix = prefix[:-1]
    if not prefix or not re.fullmatch(r"[A-Za-z0-9_.]+", prefix):
        raise ValueError(f"queue.options.id_prefix inválido: {merged['id_prefix']!r}")
    merged["id_prefix"] = prefix
    return merged


def _patterns(options=None):
    opts = parser_options(options)
    prefix = re.escape(opts["id_prefix"])
    ident = rf"{prefix}-(?:US|SPIKE)-\d{{3}}"
    return {
        "opts": opts,
        "id": ident,
        "id_re": re.compile(rf"^{ident}$"),
        "normalize": re.compile(
            rf"^(?:{prefix}[- ]?)?(US|SPIKE)[- ]?0*(\d+)$", re.I
        ),
        "normalize_plain": re.compile(r"^(US|SPIKE)[- ]?0*(\d+)$", re.I),
    }


def id_patterns(options=None) -> dict[str, str]:
    """Padrões regex dos IDs canônicos deste parser (`<prefixo>-US/SPIKE-NNN`)."""
    opts = parser_options(options)
    prefix = re.escape(opts["id_prefix"])
    return {
        "story": rf"{prefix}-US-\d{{3}}",
        "spike": rf"{prefix}-SPIKE-\d{{3}}",
        "bug": rf"(?:{prefix}-)?BUG-\d{{3}}",
    }


def git(repo, *args):
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or "falha ao ler Git")
    return result.stdout.strip()


def normalize(raw, options=None):
    pat = _patterns(options)
    opts = pat["opts"]
    match = pat["normalize"].fullmatch(raw.strip())
    if not match:
        # Aceita também a forma sem prefixo quando o prefixo não vem colado.
        match = pat["normalize_plain"].fullmatch(raw.strip())
    if not match or not 0 < int(match[2]) < 1000:
        raise ValueError(
            f"ID inválido: {raw}; informe {opts['id_prefix']}-US-NNN ou "
            f"{opts['id_prefix']}-SPIKE-NNN"
        )
    return f"{opts['id_prefix']}-{match[1].upper()}-{int(match[2]):03d}"


def metadata(text, path, options=None):
    pat = _patterns(options)
    if not text.startswith("---\n") or "\n---\n" not in text[4:]:
        raise ValueError(f"frontmatter ausente em {path}")
    head, body = text[4:].split("\n---\n", 1)
    fields = {}
    for line in head.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        key, sep, value = line.partition(":")
        if not sep:
            raise ValueError(f"frontmatter inválido em {path}")
        if key in fields:
            raise ValueError(f"campo duplicado no frontmatter de {path}: {key}")
        try:
            fields[key] = json.loads(value.strip())
        except json.JSONDecodeError:
            fields[key] = value.strip()
    required = {
        "id",
        "type",
        "status",
        "workstream",
        "implements",
        "depends_on",
        "decisions",
        "checks",
    }
    if (
        not required <= fields.keys()
        or not isinstance(fields["status"], str)
        or fields["status"] not in STATUSES
        or any(
            not isinstance(fields[key], str) or not fields[key].strip()
            for key in ("type", "workstream")
        )
    ):
        raise ValueError(f"metadados incompletos/inválidos em {path}")
    for key in ("implements", "depends_on", "decisions", "checks"):
        if not isinstance(fields[key], list) or any(
            not isinstance(v, str) or not v.strip() for v in fields[key]
        ):
            raise ValueError(f"{path}: {key} deve ser lista de IDs")
        if len(fields[key]) != len(set(fields[key])):
            raise ValueError(f"{path}: IDs duplicados em {key}")
    ident = fields["id"]
    if (
        not isinstance(ident, str)
        or not pat["id_re"].fullmatch(ident)
        or ident.endswith("-000")
        or Path(path).stem != ident
    ):
        raise ValueError(f"identidade inválida em {path}")
    heading = re.search(rf"^# {re.escape(ident)} — (.+)$", body, re.M)
    if not heading:
        raise ValueError(f"título da unidade ausente em {path}")
    return {
        "id": ident,
        "title": heading[1],
        "path": path,
        "type": fields["type"],
        "workstream": fields["workstream"],
        "declared_status": fields["status"],
        "depends_on": fields["depends_on"],
        "decision_gates": fields["decisions"],
        "implements": fields["implements"],
        "checks": fields["checks"],
    }


def table_ids(cell, options=None):
    """Lê IDs, intervalos compactos e spikes numéricos da célula de um marco."""
    pat = _patterns(options)
    opts = pat["opts"]
    prefix = opts["id_prefix"]
    ident_re = pat["id"]
    cell = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cell)
    member_head = rf"\s*(?:{ident_re}|spikes?\s+\d{{3}})"
    cell = ";".join(
        part for part in cell.split(";") if re.match(member_head, part, re.I)
    )
    cell = re.sub(
        rf"({re.escape(prefix)}-(?:US|SPIKE)-)"
        rf"(\d{{3}}(?:[–—]\d{{3}})?(?:/\d{{3}}(?:[–—]\d{{3}})?)+)",
        lambda m: " ".join(m[1] + part for part in m[2].split("/")),
        cell,
    )
    segments = []
    range_re = re.compile(
        rf"({ident_re})(?:\s*[–—]\s*(?:({re.escape(prefix)}-(?:US|SPIKE)-))?(\d{{3}}))?"
    )
    for match in range_re.finditer(cell):
        start = match[1]
        if match[3]:
            expected_prefix = start.rsplit("-", 1)[0] + "-"
            if match[2] and match[2] != expected_prefix:
                raise ValueError("intervalo de marco mistura tipos")
            lo, hi = int(start[-3:]), int(match[3])
            if hi < lo:
                raise ValueError("intervalo de marco invertido")
            segments.append(
                (match.start(), [f"{expected_prefix}{n:03d}" for n in range(lo, hi + 1)])
            )
        else:
            segments.append((match.start(), [start]))
    span = r"\d{3}(?:\s*[–—]\s*\d{3})?"
    for match in re.finditer(
        r"\bspikes?\s+(" + span + r"(?:(?:\s*/\s*|\s+e\s+|\s*,\s*)" + span + r")*)",
        cell,
        re.I,
    ):
        members = []
        for group in re.finditer(r"(\d{3})(?:\s*[–—]\s*(\d{3}))?", match[1]):
            lo, hi = int(group[1]), int(group[2] or group[1])
            if hi < lo:
                raise ValueError("intervalo de spikes invertido")
            members.extend(f"{prefix}-SPIKE-{n:03d}" for n in range(lo, hi + 1))
        segments.append((match.start(), members))
    selected = [ident for _, members in sorted(segments) for ident in members]
    if len(selected) != len(set(selected)):
        raise ValueError("membro duplicado na célula de marco")
    return selected


def milestones(plan, options=None):
    found = {}
    for line in plan.splitlines():
        cells = [part.strip() for part in line.split("|")[1:-1]]
        if len(cells) != 3:
            continue
        match = re.match(r"(M-DESIGN|M\d+)\b", cells[0])
        if match:
            if match[1] in found:
                raise ValueError(f"marco duplicado: {match[1]}")
            found[match[1]] = table_ids(cells[2], options)
    return found


def catalog(repo, ref, options=None):
    opts = parser_options(options)
    pat = _patterns(opts)
    repo_path = Path(repo).resolve()
    source = RepoSource(repo_path, ref)
    if source.ref:
        common = git(repo_path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        common_path = str(Path(common).resolve())
        raw_paths = git(repo_path, "ls-tree", "-r", source.sha, opts["execution_dir"]).splitlines()
        entries = []
        for entry in raw_paths:
            info, path = entry.split("\t", 1)
            entries.append((path, info.split()[2]))
    else:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo_path),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            capture_output=True,
            text=True,
        )
        common_path = (
            str(Path(proc.stdout.strip()).resolve())
            if proc.returncode == 0 and proc.stdout.strip()
            else str(repo_path)
        )
        entries = [(path, "") for path in source.list_tree(opts["execution_dir"])]
    units = {}
    unit_dirs = (opts["units_dir"], opts["spikes_dir"])
    for path, blob in entries:
        if not any(
            re.fullmatch(
                re.escape(directory.rstrip("/")) + "/" + pat["id"] + r"\.md", path
            )
            for directory in unit_dirs
        ):
            continue
        text = source.read(path)
        if not blob:
            blob = git_blob_hash_bytes((repo_path / path).read_bytes())
        unit = metadata(text, path, opts)
        unit["definition_blob"] = blob
        unit["definition_digest"] = sha256_text(text)
        unit["definition_text"] = text
        if unit["id"] in units:
            raise ValueError(f"unidade duplicada: {unit['id']}")
        units[unit["id"]] = unit
    if not units:
        raise ValueError("nenhuma unidade de execução na base informada")
    done, visiting = set(), set()

    def visit(ident):
        if ident not in units:
            raise ValueError(f"dependência inexistente: {ident}")
        if ident in visiting:
            raise ValueError(f"ciclo de dependências: {ident}")
        if ident in done:
            return
        visiting.add(ident)
        for dep in units[ident]["depends_on"]:
            if (
                dep in units
                and units[dep]["declared_status"] == "retired"
                and units[ident]["declared_status"] != "retired"
            ):
                raise ValueError(f"dependência retirada: {ident} → {dep}")
            visit(dep)
        visiting.remove(ident)
        done.add(ident)

    for ident in units:
        visit(ident)
    plan = source.read(opts["plan_file"])
    available = milestones(plan, opts)
    priority = []
    for members in available.values():
        if not members:
            raise ValueError("marco vazio/ilegível no plano")
        for ident in members:
            if ident not in units:
                raise ValueError(f"membro de marco inexistente: {ident}")
            if ident not in priority:
                priority.append(ident)
    missing = set(units) - set(priority)
    if any(units[ident]["declared_status"] != "retired" for ident in missing):
        raise ValueError(
            f"unidades sem marco/prioridade no plano: {', '.join(sorted(missing))}"
        )
    return {
        "sha": source.sha,
        "common": common_path,
        "units": units,
        "milestones": available,
        "rank": {ident: n for n, ident in enumerate(priority)},
    }


def ordered(selected, source):
    """Kahn estável: dependências primeiro, prioridade do plano entre itens liberados."""
    remaining, order = set(selected), []
    while remaining:
        ready = [
            ident
            for ident in remaining
            if not (set(source["units"][ident]["depends_on"]) & remaining)
        ]
        if not ready:
            raise ValueError("ciclo na seleção")
        ident = min(ready, key=lambda value: source["rank"][value])
        remaining.remove(ident)
        order.append(ident)
    return order


def ordering(source, ids, options=None):
    opts = parser_options(options)
    priority = sorted(ids, key=lambda ident: source["rank"][ident])
    digest = ordering_digest_for(priority, list(source["units"].values()))
    return {
        "policy": opts["order_policy"],
        "digest": digest,
        "priority_ids": priority,
    }


def args_for(repo, ref, selector, include_deps):
    args = argparse.Namespace(
        repo=repo,
        ref=ref,
        phase=None,
        workstream=None,
        unit=None,
        from_unit=None,
        to_unit=None,
        include_deps=include_deps,
    )
    kind = selector.get("kind")
    if kind in {"phase", "workstream", "single"}:
        setattr(
            args,
            {"phase": "phase", "workstream": "workstream", "single": "unit"}[kind],
            selector["value"],
        )
    elif kind == "range":
        args.from_unit, args.to_unit = selector["from"], selector["to"]
    else:
        raise ValueError("selector inválido")
    return args


def _selector_from_namespace(args):
    if args.phase:
        return {
            "kind": "milestone",
            "phase": args.phase,
            "raw": args.phase,
            "include_deps": args.include_deps,
        }
    if args.workstream:
        return {
            "kind": "workstream",
            "workstream": args.workstream,
            "raw": args.workstream,
            "include_deps": args.include_deps,
        }
    if args.unit:
        return {
            "kind": "single",
            "unit": args.unit,
            "raw": args.unit,
            "include_deps": args.include_deps,
        }
    return {
        "kind": "range",
        "from": args.from_unit,
        "to": args.to_unit,
        "raw": f"{args.from_unit}..{args.to_unit}",
        "include_deps": args.include_deps,
    }


def _resolve_envelope(repo, ref, opts, selector):
    if not isinstance(selector, dict):
        raise ValueError("selector obrigatório")
    include_deps = selector.get("include_deps", False)
    if type(include_deps) is not bool:
        raise ValueError("inclusão de pré-requisitos deve ser booleana e autorizada")
    kind = str(selector.get("kind") or "").strip()
    source = catalog(repo, ref, opts)
    units, available = source["units"], source["milestones"]
    if kind in {"phase", "milestone"}:
        phase = str(
            selector.get("phase", selector.get("milestone", selector.get("value", "")))
        ).strip().upper()
        if phase.isdigit():
            phase = "M" + phase
        if phase not in available:
            raise ValueError(
                f"marco inexistente: {phase}; disponíveis: {', '.join(available)}"
            )
        chosen = list(available[phase])
        selector_kind = "milestone"
        raw_default = phase
    elif kind == "workstream":
        ws = str(
            selector.get("workstream", selector.get("value", ""))
        ).strip().upper()
        if not ws:
            raise ValueError("informe --workstream")
        chosen = [u["id"] for u in units.values() if u["workstream"] == ws]
        selector_kind = "workstream"
        raw_default = ws
    elif kind in {"single", "unit"}:
        raw_id = selector.get(
            "unit", selector.get("id", selector.get("value"))
        )
        if raw_id is None:
            raise ValueError("informe --unit")
        chosen = [normalize(str(raw_id), opts)]
        selector_kind = "single"
        raw_default = str(raw_id)
    elif kind == "range":
        from_raw = selector.get("from", selector.get("from_unit"))
        to_raw = selector.get("to", selector.get("to_unit"))
        if not (from_raw and to_raw):
            raise ValueError("informe --from e --to juntos")
        lo, hi = normalize(str(from_raw), opts), normalize(str(to_raw), opts)
        if lo.rsplit("-", 1)[0] != hi.rsplit("-", 1)[0] or lo > hi:
            raise ValueError("intervalo invertido ou mistura US/spike")
        if lo not in units or hi not in units:
            raise ValueError("extremo do intervalo inexistente")
        chosen = sorted(ident for ident in units if lo <= ident <= hi)
        selector_kind = "range"
        raw_default = f"{from_raw}..{to_raw}"
    else:
        raise ValueError("selector inválido")
    if not chosen:
        raise ValueError("seleção vazia")
    for ident in chosen:
        if ident not in units:
            raise ValueError(f"unidade do escopo inexistente: {ident}")
    requested = list(chosen)
    selected = set(chosen)
    if include_deps:
        def include(ident):
            for dep in units[ident]["depends_on"]:
                if dep not in selected:
                    selected.add(dep)
                    chosen.append(dep)
                    include(dep)

        for ident in requested:
            include(ident)
    for ident in selected:
        if units[ident]["declared_status"] == "retired":
            raise ValueError(f"unidade retirada no escopo: {ident}")
    order = ordered(selected, source)
    order_info = ordering(source, selected, opts)
    milestone_of = {}
    for milestone, members in available.items():
        for ident in members:
            milestone_of.setdefault(ident, milestone)
    contract_units = []
    for ident in order:
        unit = units[ident]
        declared = unit["declared_status"]
        delivery_proof_required = declared == "delivered"
        if delivery_proof_required:
            # `delivered` declarado no frontmatter não é prova: fica implementado pendente
            # até `delivery_proven` (marca/worktree documental) comprovar; o init não o pula.
            status = "implemented"
        elif declared in {"proposed", "blocked"}:
            status = "todo"
        elif declared in {"ready", "in_progress", "implemented", "retired"}:
            status = declared
        else:
            status = "todo"
        done = status == "delivered"
        dropped = status in {"dropped", "retired"}
        runnable = status in {"ready", "in_progress"}
        external = [
            {
                "id": dep,
                "declared_status": units[dep]["declared_status"],
                "path": units[dep]["path"],
            }
            for dep in unit["depends_on"]
            if dep not in selected
        ]
        contract_units.append(
            {
                "id": ident,
                "kind": "spike" if f"{opts['id_prefix']}-SPIKE-" in ident else "story",
                "title": unit["title"],
                "source_path": unit["path"],
                "source_status": declared,
                "status": status,
                "done": done,
                "dropped": dropped,
                "runnable": runnable,
                "checks": {
                    "total": 1,
                    "open": 0 if (done or dropped) else 1,
                },
                "depends_on": list(unit["depends_on"]),
                "decision_gates": list(unit["decision_gates"]),
                "external_dependencies": external,
                "risk": {"level": "normal", "source": "pre_voo", "reasons": []},
                "facets": {
                    "platform": "",
                    "epic": "",
                    "milestone": milestone_of.get(ident, ""),
                    "workstream": unit["workstream"],
                    "priority": "",
                    "severity": "",
                    "foundation": False,
                    "type": unit["type"],
                    "implements": list(unit["implements"]),
                    "declared_status": declared,
                },
                "definition_digest": unit["definition_digest"],
                "extra": {
                    "definition_blob": unit.get("definition_blob", ""),
                    "type": unit["type"],
                    "workstream": unit["workstream"],
                    "implements": list(unit["implements"]),
                    "declared_status": declared,
                    "checks": list(unit["checks"]),
                    "delivery_proof_required": delivery_proof_required,
                },
            }
        )
    raw_selector = selector.get("raw")
    input_raw = "" if raw_selector is None else str(raw_selector)
    if raw_selector is None:
        input_raw = raw_default
    return {
        "schema": 1,
        "repo": str(Path(repo).resolve()),
        "parser": "cc_plan",
        "source_ref": source_ref(ref),
        "source_sha": source["sha"],
        "selector": {
            "kind": selector_kind,
            "raw": input_raw,
            "include_deps": include_deps,
        },
        "scope": {
            "input": input_raw,
            "requested_ids": requested,
            "unit_ids": [unit["id"] for unit in contract_units],
        },
        "ordering": order_info,
        "units": contract_units,
    }


def source_ref(ref):
    return "" if ref is None else str(ref)


def resolve(repo, ref=None, options=None, selector=None):
    if isinstance(repo, argparse.Namespace) or (
        hasattr(repo, "repo") and not isinstance(repo, (str, Path))
    ):
        args = repo
        opts = parser_options(options)
        selector = _selector_from_namespace(args)
        repo_path = args.repo
        chosen_ref = args.ref if ref is None else ref
    else:
        repo_path = repo
        chosen_ref = ref
    opts = parser_options(options)
    if chosen_ref is None:
        chosen_ref = default_ref(repo_path)
    return _resolve_envelope(repo_path, chosen_ref, opts, selector)


def delivery_proven(repo, source, ident, proof, require_documentation=True):
    """Valida vínculo Git/documental da prova; o conteúdo dos aceites exige revisão."""
    if ident not in source["units"] or (
        require_documentation
        and source["units"][ident]["declared_status"] != "delivered"
    ):
        return False
    if (
        not isinstance(proof, dict)
        or not isinstance(proof.get("evidence"), str)
        or not proof["evidence"].strip()
    ):
        return False
    sha = proof.get("main_sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        return False
    result = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", sha, source["sha"]],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def _review_control(item):
    if "review_control" in item:
        return item["review_control"]
    total = (item.get("rounds") or {}).get("review", 0)
    return {
        "legacy_reviews": total,
        "budget_start": max(0, total - REVIEW_LIMIT),
        "active_round": None,
        "history": [],
        "diagnoses": [],
    }


def _item_stage(item):
    """Estágio cc (estados antigos) ou status do estado do Skipper."""
    if isinstance(item.get("stage"), str):
        return item["stage"]
    status = item.get("status")
    if status == "merged":
        return "delivered"
    if status in {
        "in_progress",
        "review",
        "fixing",
        "verifying",
        "implemented",
        "awaiting_test",
        "awaiting_green",
        "qa_queued",
        "awaiting_user_qa",
        "merged_pending_validation",
    }:
        return "in_progress"
    return "pending"


def _review_blocked(item):
    if _item_stage(item) in {"delivered", "already_delivered"}:
        return False
    control = _review_control(item)
    attempts = (item.get("rounds") or {}).get("review", 0) - control["budget_start"]
    return attempts >= REVIEW_LIMIT and control["active_round"] is None


def next_unit(state, repo, ref, assessment=None, options=None):
    """Somente leitura: nenhuma decisão humana/prova é inferida de um status."""
    project = state.get("project") if isinstance(state, dict) else None
    main_branch = "main"
    if isinstance(project, dict) and isinstance(project.get("main_branch"), str):
        main_branch = project["main_branch"].strip() or "main"
    if ref not in {f"origin/{main_branch}", main_branch}:
        raise ValueError(
            f"elegibilidade exige origin/{main_branch} ou {main_branch} local; "
            "não use a feature"
        )
    source = catalog(repo, ref, options)
    state_repo = state.get("repo") or {}
    expected_common = state_repo.get("common_dir")
    if not expected_common and state_repo.get("canonical_dir"):
        try:
            expected_common = str(
                Path(
                    git(
                        state_repo["canonical_dir"],
                        "rev-parse",
                        "--path-format=absolute",
                        "--git-common-dir",
                    )
                ).resolve()
            )
        except (ValueError, OSError):
            expected_common = None
    if expected_common and source["common"] != expected_common:
        raise ValueError("repositório da elegibilidade diverge do run")
    scope = state.get("scope") or {}
    ids = scope.get("us_ids")
    if not isinstance(ids, list) or not ids:
        ids = scope.get("unit_ids")
    if not isinstance(ids, list) or not ids:
        raise ValueError("escopo do run sem scope.us_ids/scope.unit_ids")
    if any(
        ident not in source["units"]
        or source["units"][ident]["declared_status"] == "retired"
        for ident in ids
    ):
        raise ValueError(
            "unidade do run removida/retirada; preserve escopo e reconcilie"
        )
    current_order = ordering(source, ids, options)
    state_ordering = (state.get("queue_source") or {}).get("ordering")
    if not isinstance(state_ordering, dict):
        state_ordering = state.get("ordering")
    result = {
        "source_ref": ref,
        "source_sha": source["sha"],
        "scope_ids": ids,
        "ordering": current_order,
        "schedule_changed": (state_ordering or {}).get("digest")
        != current_order["digest"],
        "requirements": {
            ident: {
                "definition_blob": source["units"][ident]["definition_blob"],
                "decision_gates": source["units"][ident]["decision_gates"],
                "depends_on": source["units"][ident]["depends_on"],
            }
            for ident in ids
        },
        "eligible": [],
        "blocked": [],
    }
    result["selection_token"] = hashlib.sha256(
        json.dumps(
            {"state": state, "source_sha": source["sha"], "ordering": current_order},
            sort_keys=True,
        ).encode()
    ).hexdigest()

    def outcome(action, unit=None, reason=None):
        return {**result, "action": action, "unit": unit, "reason": reason}

    if state["status"] != "running":
        return outcome("stop", reason=state["status"])
    exhausted = [item for item in state["queue"] if _review_blocked(item)]
    if exhausted:
        return outcome("stop", exhausted[0]["id"], "review_limit")
    working = [
        item
        for item in state["queue"]
        if any(not agent.get("ended_at") for agent in item.get("agents", []))
    ]
    if working:
        if len(working) > 1:
            raise ValueError(
                "agentes de várias unidades ativos; reconcilie a propriedade"
            )
        item = working[0]
        return outcome(
            "reconcile"
            if _item_stage(item) in {"pending", "blocked"}
            else "wait_agent",
            item["id"],
            "recorded_agents_active",
        )
    if assessment is None:
        return outcome("blocked", reason="assessment_required")
    if (
        not isinstance(assessment, dict)
        or assessment.get("schema") != 1
        or assessment.get("source_sha") != source["sha"]
        or assessment.get("scope_ids") != ids
        or assessment.get("order_digest") != current_order["digest"]
    ):
        raise ValueError(
            "avaliação desatualizada ou de outro escopo/ordem; reconcilie a main atual"
        )
    if result["schedule_changed"] and not str(
        assessment.get("reconciliation_note") or ""
    ).strip():
        raise ValueError(
            "mudança de DAG/prioridade ou run legado exige motivo de reconciliação"
        )
    reviews, deliveries = assessment.get("units", {}), assessment.get(
        "deliveries", {}
    )
    if (
        not isinstance(reviews, dict)
        or not isinstance(deliveries, dict)
        or not set(reviews) <= set(ids)
    ):
        raise ValueError("avaliação de unidades inválida/fora do escopo")
    proof_ids = set(ids) | {
        dep for ident in ids for dep in source["units"][ident]["depends_on"]
    }
    if not set(deliveries) <= proof_ids:
        raise ValueError(
            "prova de unidade desconhecida/irrelevante; não amplie a avaliação"
        )
    items = {item["id"]: item for item in state["queue"]}
    terminal = {"delivered", "already_delivered"}
    completed = {
        ident
        for ident, item in items.items()
        if _item_stage(item) in terminal
        and item.get("documentation_synced")
        and delivery_proven(repo, source, ident, item.get("delivery_evidence"))
    }
    unconfirmed = [
        ident
        for ident in current_order["priority_ids"]
        if _item_stage(items[ident]) in terminal and ident not in completed
    ]
    if unconfirmed:
        return outcome(
            "finalize", unconfirmed[0], "delivery_or_documentation_unconfirmed"
        )
    active = [
        ident
        for ident, item in items.items()
        if _item_stage(item) not in terminal | {"pending", "blocked"}
    ]
    if len(active) > 1:
        raise ValueError(
            "mais de uma unidade iniciada; não escolha/duplique silenciosamente"
        )
    for ident in current_order["priority_ids"]:
        item, unit = items[ident], source["units"][ident]
        if ident in completed:
            continue
        stage = _item_stage(item)
        if stage in {"pending", "blocked"} and any(
            not agent.get("ended_at") for agent in item.get("agents", [])
        ):
            return outcome("reconcile", ident, "agents_without_admission")
        reasons = []
        if unit["declared_status"] == "delivered" and stage in {
            "pending",
            "blocked",
        }:
            if delivery_proven(repo, source, ident, deliveries.get(ident)):
                result["eligible"].append({"id": ident, "action": "recognize"})
            else:
                result["blocked"].append(
                    {"id": ident, "reasons": ["historical_delivery_proof_required"]}
                )
            continue
        review = reviews.get(ident)
        if (
            not isinstance(review, dict)
            or review.get("definition_blob") != unit["definition_blob"]
        ):
            reasons.append("unit_review_required")
        else:
            gates = review.get("gates")
            blockers = review.get("blockers")
            if (
                not isinstance(gates, list)
                or any(not isinstance(gate, dict) for gate in gates)
                or not isinstance(blockers, list)
                or any(
                    not isinstance(value, str) or not value.strip()
                    for value in blockers
                )
            ):
                raise ValueError(
                    f"avaliação de gates/bloqueios inválida: {ident}"
                )
            gate_ids = [gate.get("id") for gate in gates]
            if len(gate_ids) != len(set(gate_ids)) or set(gate_ids) != set(
                unit["decision_gates"]
            ):
                raise ValueError(f"gates omitidos/duplicados/desconhecidos: {ident}")
            for gate in gates:
                if (
                    gate.get("disposition")
                    not in {"resolved", "not_applicable", "blocked"}
                    or not isinstance(gate.get("evidence"), str)
                    or not gate["evidence"].strip()
                ):
                    raise ValueError(f"gate sem disposição/evidência: {ident}")
                if gate["disposition"] == "blocked":
                    reasons.append("decision:" + gate["id"])
            if review.get("ownership") not in {"clear", "this_run"}:
                reasons.append("ownership_unconfirmed")
            reasons.extend("review_blocker:" + value for value in blockers)
        reasons.extend("local_blocker:" + str(value) for value in item.get("blockers", []))
        for dep in unit["depends_on"]:
            if dep in items:
                if dep not in completed:
                    reasons.append("dependency_pending:" + dep)
            elif not delivery_proven(repo, source, dep, deliveries.get(dep)):
                reasons.append("external_dependency_unproven:" + dep)
        if reasons:
            result["blocked"].append({"id": ident, "reasons": reasons})
        else:
            result["eligible"].append(
                {
                    "id": ident,
                    "action": "resume" if ident in active else "start",
                }
            )
    if active:
        unit = active[0]
        if any(entry["id"] == unit for entry in result["eligible"]):
            if (
                not isinstance(assessment.get("resume_evidence"), str)
                or not assessment["resume_evidence"].strip()
            ):
                return outcome("reconcile", unit, "resume_activity_check_required")
            return outcome("resume", unit)
        return outcome("blocked", unit, "current_unit_blocked")
    if result["eligible"]:
        candidate = result["eligible"][0]
        return outcome(candidate["action"], candidate["id"])
    return outcome(
        "complete" if len(completed) == len(ids) else "blocked",
        reason="no_eligible_unit",
    )


def mark_delivered(repo, unit_id, options=None, ref="") -> str:
    """Marca `status: "delivered"` no frontmatter JSON da unidade (sync-docs)."""
    opts = parser_options(options)
    ident = normalize(str(unit_id or ""), opts)
    source = catalog(repo, ref, opts)
    unit = source["units"].get(ident)
    if unit is None:
        raise ValueError(f"{ident} não encontrado no plano de execução")
    path = Path(repo) / unit["path"]
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n") or "\n---\n" not in text[4:]:
        raise ValueError(f"frontmatter ausente em {unit['path']}")
    head, body = text[4:].split("\n---\n", 1)
    lines = head.splitlines()
    replaced = False
    output = []
    for line in lines:
        if line.startswith("status:"):
            output.append('status: "delivered"')
            replaced = True
        else:
            output.append(line)
    if not replaced:
        raise ValueError(f"frontmatter sem campo status em {unit['path']}")
    updated = "---\n" + "\n".join(output) + "\n---\n" + body
    path.write_text(updated, encoding="utf-8")
    return unit["path"]


def show(repo, ref=None, options=None, unit_id="") -> str:
    opts = parser_options(options)
    if ref is None:
        ref = default_ref(repo)
    ident = normalize(str(unit_id or ""), opts)
    source = catalog(repo, ref, opts)
    if ident not in source["units"]:
        raise ValueError(f"{ident} não encontrado no plano de execução")
    src = RepoSource(Path(repo).resolve(), source_ref(ref))
    return src.read(source["units"][ident]["path"])


def _build_cli():
    parser = argparse.ArgumentParser(prog="cc_plan.py", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("resolve")
    p.add_argument("--repo", required=True)
    p.add_argument("--ref", default=None)
    p.add_argument("--config")
    select = p.add_mutually_exclusive_group(required=True)
    select.add_argument("--phase")
    select.add_argument("--milestone")
    select.add_argument("--workstream")
    select.add_argument("--unit")
    select.add_argument("--from", dest="from_unit")
    p.add_argument("--to", dest="to_unit")
    p.add_argument("--include-deps", action="store_true")
    p = sub.add_parser("show")
    p.add_argument("--repo", required=True)
    p.add_argument("--ref", default=None)
    p.add_argument("--config")
    p.add_argument("--unit", required=True)
    return parser


def main(argv=None) -> int:
    args = _build_cli().parse_args(argv)
    try:
        import sk_config

        loaded = sk_config.load_config(args.repo, config=args.config)
        options = loaded["queue"]["options"]
        if args.cmd == "resolve":
            if args.to_unit and not args.from_unit:
                raise ValueError("--to exige --from")
            if args.phase or args.milestone:
                selector = {
                    "kind": "milestone",
                    "phase": args.phase or args.milestone,
                    "include_deps": args.include_deps,
                }
            elif args.workstream:
                selector = {
                    "kind": "workstream",
                    "workstream": args.workstream,
                    "include_deps": args.include_deps,
                }
            elif args.unit:
                selector = {
                    "kind": "single",
                    "unit": args.unit,
                    "include_deps": args.include_deps,
                }
            else:
                selector = {
                    "kind": "range",
                    "from": args.from_unit,
                    "to": args.to_unit,
                    "include_deps": args.include_deps,
                }
            ref = args.ref if args.ref is not None else loaded["queue"].get("ref", "")
            out = resolve(args.repo, ref, options, selector)
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            ref = args.ref if args.ref is not None else loaded["queue"].get("ref", "")
            sys.stdout.write(show(args.repo, ref, options, args.unit))
    except (ValueError, OSError, KeyError, TypeError) as exc:
        print(f"cc_plan: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
