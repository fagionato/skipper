#!/usr/bin/env python3
"""Parser de fila `stories_md`: blocos Markdown (`US-NNN`), bugs e marcas da SPEC.

Preserva as regras do parser histórico de STORIES.md/BUG_REPORTS.md adaptadas ao envelope
`schema: 1` do Skipper. As opções vêm de `[queue.options]` do adaptador.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from queue_parsers.common import RepoSource, default_ref, ordering_digest_for, sha256_text
else:
    from .common import RepoSource, default_ref, ordering_digest_for, sha256_text

HEADER_RE = re.compile(r"^##\s+(US-\d+)\s+[—–-]\s+(.+?)\s*$")
ANY_HEADING_RE = re.compile(r"^#{1,2}\s+")
PHASE_TAG_RE = re.compile(r"\*\*Fase\s+([^*]+?)\*\*")
PHASE_NUMBER_RE = re.compile(r"[0-9]+(?:\.[0-9]+)*")
CHECK_RE = re.compile(r"^-\s*\[( |x|X)\]\s*(.+?)\s*$")
PLATFORM_RE = re.compile(r"^\*\*Plataformas:\*\*\s*(.+?)\s*$")
BUG_PLATFORM_RE = re.compile(r"^plataformas:\s*(\S+)\s*$")
MARKER_RE = re.compile(r"\*\*\[(fundação|Opus)\]\*\*", re.IGNORECASE)
MARKER_END_RE = re.compile(
    r"((?:\s*\*\*\[(?:fundação|Opus)\]\*\*)+\s*[.!]?\s*)$", re.IGNORECASE
)
NARRATIVE_MARKER_RE = re.compile(
    r"\b(não é|nao é|não foi|nao foi|marcad[oa]|menciona\w*|descrev\w*|descrit[oa]|"
    r"referência|referencia|reusa|fora do escopo)\b",
    re.IGNORECASE,
)
PROSE_SUBSYSTEM_RE = re.compile(r"\bsubsistema\b", re.IGNORECASE)
PLATFORMS = ("ios", "android")
PLATFORM_BOTH = "ambos"
US_ID_RE = re.compile(r"^US-?(\d+)$", re.IGNORECASE)
BUG_HEADER_RE = re.compile(r"^##\s+(BUG-\d+)\s*$")
BUG_ID_RE = re.compile(r"^BUG-?(\d+)$", re.IGNORECASE)
BUG_STATUS_RE = re.compile(r"^status:\s*([a-z_]+)")
BUG_CLOSED = {"resolved", "wont_fix"}
SECTION_RE = re.compile(r"^##\s+\d+\.")
ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*)[^*]+(?<!\*)\*(?!\*)|_\([^)]*\)_")
US_REF_RE = re.compile(r"\bUS-(\d+)")
BUG_REF_RE = re.compile(r"\bBUG-(\d+)")
PHASE_SECTION_RE = re.compile(r"^###\s+Fase\s+([0-9]+(?:\.[0-9]+)*)\b")
ITEM_NUMBER_RE = re.compile(r"^-\s*\[[ xX]\]\s*\*\*([0-9]+(?:\.[0-9]+)*)\s")

DEFAULTS = {
    "stories_file": "STORIES.md",
    "bugs_file": "BUG_REPORTS.md",
    "spec_file": "SPEC.md",
    "phase_section": "16",
    "default_platform": "ios",
    "platforms": ["ios", "android"],
    "include_phase_bugs": True,
}


class PlatformError(ValueError):
    """Plataforma inválida ou `ambos`, que ainda não é executada (P5.1)."""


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
    platforms = merged.get("platforms")
    if not isinstance(platforms, (list, tuple)) or not all(
        isinstance(item, str) and item.strip() for item in platforms
    ):
        raise ValueError("queue.options.platforms deve ser uma lista de textos")
    merged["platforms"] = [item.strip().lower() for item in platforms]
    for key in ("stories_file", "bugs_file", "spec_file"):
        value = merged.get(key)
        if value is None:
            merged[key] = ""
        if not isinstance(merged[key], str):
            raise ValueError(f"queue.options.{key} deve ser texto")
        merged[key] = merged[key].strip()
    for key in ("default_platform", "phase_section"):
        if not isinstance(merged.get(key), str) or not merged[key].strip():
            raise ValueError(f"queue.options.{key} deve ser texto não vazio")
        merged[key] = merged[key].strip()
    merged["default_platform"] = merged["default_platform"].lower()
    if not isinstance(merged.get("include_phase_bugs"), bool):
        raise ValueError("queue.options.include_phase_bugs deve ser booleano")
    return merged


def id_patterns(options=None) -> dict[str, str]:
    """Padrões regex dos IDs canônicos deste parser (sem âncoras)."""
    parser_options(options)
    return {
        "story": r"US-\d+",
        "bug": r"BUG-\d+",
    }


def normalize_platform(raw: str, unit_id: str = "", options=None) -> str:
    """`Plataformas`/`plataformas` → plataforma validada; vazio usa o default do adaptador."""
    opts = parser_options(options)
    value = (raw or "").strip().lower()
    if not value:
        value = opts["default_platform"]
    platforms = opts["platforms"]
    if value in platforms:
        return value
    prefix = f"{unit_id}: " if unit_id else ""
    if value == PLATFORM_BOTH:
        raise PlatformError(
            f"{prefix}Plataformas: ambos ainda não é suportado pela skipper "
            "(disponível no P5.1); execute a unidade quando o P5.1 estiver entregue"
        )
    expected = " ou ".join(platforms)
    raise PlatformError(
        f"{prefix}Plataformas inválido: {raw!r} (esperado {expected}; "
        "ambos fica para o P5.1)"
    )


def checked_platform(block: dict, options=None) -> str:
    """Valida a plataforma da unidade escolhida; só o escopo do run é recusado."""
    try:
        return normalize_platform(block.get("platform", ""), block["id"], options)
    except PlatformError as exc:
        raise ValueError(str(exc)) from exc


def marker_set(line: str, require_end: bool = True, prose: bool = False) -> set[str]:
    """Metadado `**[fundação]**`/`**[Opus]**` no título ou no fim da prosa, não menção narrativa."""
    stripped = line.strip()
    if (
        stripped.startswith(">")
        or stripped.startswith("**Impl. notes:**")
        or stripped.startswith("**Fase ")
    ):
        return set()
    clean = re.sub(r"`[^`]*`", "", line)
    if prose and (NARRATIVE_MARKER_RE.search(clean) or PROSE_SUBSYSTEM_RE.search(clean)):
        return set()
    scope = clean
    if require_end:
        match = MARKER_END_RE.search(clean)
        if not match:
            return set()
        scope = match.group(1)
    return {value.lower() for value in MARKER_RE.findall(scope)}


def markdown_lines(lines):
    """Yield (linha, código): fences backtick/tilde, inclusive títulos/metadados literais."""
    fence = None
    for line in lines:
        match = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            yield line, True
            if (
                match
                and match[1][0] == fence[0]
                and len(match[1]) >= len(fence)
                and not match[2].strip()
            ):
                fence = None
        elif match and not (match[1][0] == "`" and "`" in match[2]):
            fence = match[1]
            yield line, True
        else:
            yield line, False


def prose_lines(lines: list[str]) -> list[str]:
    """Linhas fora de critério e das continuações indentadas dele."""
    prose: list[str] = []
    in_criterion = False
    for line, code in markdown_lines(lines):
        if code:
            continue
        if CHECK_RE.match(line):
            in_criterion = True
            continue
        if in_criterion:
            if not line.strip() or line[:1].isspace():
                continue
            in_criterion = False
        prose.append(line)
    return prose


def canonical_us_id(raw: str) -> str:
    match = US_ID_RE.match(raw.strip())
    if not match:
        raise ValueError(f"id de US inválido: {raw!r} (esperado US-NNN)")
    return f"US-{int(match.group(1)):03d}"


def canonical_bug_id(raw: str) -> str:
    match = BUG_ID_RE.match(raw.strip())
    if not match:
        raise ValueError(f"id de bug inválido: {raw!r} (esperado BUG-NNN)")
    return f"BUG-{int(match.group(1)):03d}"


def parse_bugs(text: str) -> list[dict]:
    blocks: list[dict] = []
    current: dict | None = None
    for line in text.splitlines():
        header = BUG_HEADER_RE.match(line)
        if header:
            current = {"id": header.group(1), "lines": [line]}
            blocks.append(current)
        elif current is not None and ANY_HEADING_RE.match(line):
            current = None
        elif current is not None:
            current["lines"].append(line)
    for block in blocks:
        status = next(
            (m.group(1) for m in map(BUG_STATUS_RE.match, block["lines"]) if m), ""
        )
        title = ""
        for i, line in enumerate(block["lines"]):
            if line.startswith("sintoma:"):
                inline = line.split(":", 1)[1].strip()
                rest = [l.strip() for l in block["lines"][i + 1 :] if l.strip()]
                title = (
                    inline if inline not in ("", "|", ">") else (rest[0] if rest else "")
                )
                break
        platform = ""
        for line in block["lines"]:
            match = BUG_PLATFORM_RE.match(line.strip())
            if match:
                platform = match.group(1)
                break
        block["title"] = title[:80].rstrip()
        block["phase"] = ""
        block["status"] = status
        block["platform"] = platform
        block["done"] = status in BUG_CLOSED
        block["total"] = 1
        block["open"] = 0 if block["done"] else 1
        block["text"] = "\n".join(block["lines"]).rstrip() + "\n"
    return blocks


def select_bugs(blocks: list[dict], raw) -> tuple[list[dict], dict]:
    if isinstance(raw, (list, tuple)):
        raw = ",".join(str(item) for item in raw)
    wanted = [canonical_bug_id(item) for item in str(raw).split(",") if item.strip()]
    if len(set(wanted)) != len(wanted):
        raise ValueError("bug repetido em --bugs")
    index = {block["id"]: block for block in blocks}
    missing = [bug for bug in wanted if bug not in index]
    if missing:
        raise ValueError(f"não encontrado(s) na BUG_REPORTS.md: {', '.join(missing)}")
    return [index[bug] for bug in wanted], {"kind": "bugs", "bugs": wanted}


def parse_stories(text: str, options=None) -> list[dict]:
    # `options` fica aceito para chamadas parametrizadas futuras; o parser de blocos não
    # depende de opções além das plataformas validadas no envelope.
    del options
    blocks: list[dict] = []
    current: dict | None = None
    for line, code in markdown_lines(text.splitlines()):
        if code:
            if current is not None:
                current["lines"].append(line)
            continue
        header = HEADER_RE.match(line)
        if header:
            title = header.group(2)
            title_markers = marker_set(title, require_end=True)
            current = {
                "id": header.group(1),
                "title": title,
                "lines": [line],
                "foundation": "fundação" in title_markers,
                "opus_marker": "opus" in title_markers,
            }
            blocks.append(current)
            continue
        if current is not None and ANY_HEADING_RE.match(line):
            current = None
            continue
        if current is not None:
            current["lines"].append(line)
            match = PLATFORM_RE.match(line)
            if match and not current.get("platform"):
                current["platform"] = match.group(1)
    for block in blocks:
        body = "\n".join(block["lines"][1:])
        block["platform"] = block.get("platform", "")
        prose = prose_lines(block["lines"][1:])
        prose_markers: set[str] = set()
        for line in prose:
            prose_markers |= marker_set(line, prose=True)
        block["foundation"] = bool(block.get("foundation")) or "fundação" in prose_markers
        block["opus_marker"] = bool(block.get("opus_marker")) or "opus" in prose_markers
        tag = PHASE_TAG_RE.search(body)
        tags = PHASE_NUMBER_RE.findall(tag.group(1)) if tag else []
        block["phase"] = ", ".join(tags)
        checks = [
            match
            for match in (
                CHECK_RE.match(line)
                for line, code in markdown_lines(block["lines"])
                if not code
            )
            if match
        ]
        block["total"] = len(checks)
        block["open"] = sum(1 for match in checks if match.group(1) == " ")
        block["done"] = block["total"] > 0 and block["open"] == 0
        block["text"] = "\n".join(block["lines"]).rstrip() + "\n"
    return blocks


def phase_matches(block_phase: str, wanted: str) -> bool:
    wanted = wanted.strip()
    if not block_phase:
        return False
    return any(
        tag.strip() == wanted or tag.strip().startswith(wanted + ".")
        for tag in block_phase.split(",")
    )


def _section_pattern(section: str) -> re.Pattern:
    value = str(section).strip()
    if value.startswith("§"):
        value = value[1:]
    if not value:
        raise ValueError("queue.options.phase_section vazio")
    return re.compile(rf"^##\s+{re.escape(value)}\.")


def opus_us_ids(spec_text: str, phase_section: str = "16") -> set[str]:
    """US e bugs citados nos itens da seção marcados `[Opus]` (notas em itálico não contam)."""
    target = _section_pattern(phase_section)
    ids: set[str] = set()
    inside = False
    for line in spec_text.splitlines():
        if SECTION_RE.match(line):
            inside = bool(target.match(line))
            continue
        if inside and line.lstrip().startswith("- [") and "[Opus]" in line:
            clean = ITALIC_RE.sub("", line)
            ids.update(f"US-{int(n):03d}" for n in US_REF_RE.findall(clean))
            ids.update(f"BUG-{int(n):03d}" for n in BUG_REF_RE.findall(clean))
    return ids


def phase_bug_ids(spec_text: str, phase: str, phase_section: str = "16") -> list[str]:
    """Bugs citados nos itens da subseção `### Fase N` da seção, na ordem dos itens."""
    target = _section_pattern(phase_section)
    wanted = phase.strip()
    top = wanted.split(".")[0]
    ids: list[str] = []
    in_section = in_phase = False
    for line in spec_text.splitlines():
        if SECTION_RE.match(line):
            in_section, in_phase = bool(target.match(line)), False
            continue
        if not in_section:
            continue
        section = PHASE_SECTION_RE.match(line)
        if section or line.startswith("### "):
            in_phase = bool(section) and section.group(1) == top
            continue
        if not (in_phase and line.lstrip().startswith("- [")):
            continue
        number = ITEM_NUMBER_RE.match(line.lstrip())
        if wanted != top and not (number and phase_matches(number.group(1), wanted)):
            continue
        for n in BUG_REF_RE.findall(ITALIC_RE.sub("", line)):
            bug = f"BUG-{int(n):03d}"
            if bug not in ids:
                ids.append(bug)
    return ids


def slugify(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text)
    ascii_text = norm.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_text).strip("-").lower()
    slug = re.sub(r"-{2,}", "-", slug)
    return slug[:48].strip("-") or "us"


def _unit_from_block(
    block: dict,
    *,
    is_bug: bool,
    options: dict,
    source_path: str,
    phase_hint: str = "",
    opus: bool = False,
    has_spec: bool = False,
) -> dict:
    platform = checked_platform(block, options)
    if is_bug:
        kind = "bug"
        raw_status = block.get("status", "")
        closed = bool(block.get("done"))
        total = 1
        open_count = 0 if closed else 1
        status = "delivered" if closed else "ready"
        source_status = raw_status or ("done" if closed else "open")
        phase_value = phase_hint or block.get("phase", "")
    else:
        kind = "story"
        total = int(block.get("total", 0) or 0)
        open_count = int(block.get("open", 0) or 0)
        if total > 0 and open_count == 0:
            status, source_status = "delivered", "done"
        elif total == 0:
            status, source_status = "todo", "no_checks"
        else:
            status = "ready"
            source_status = "partial" if open_count < total else "open"
        phase_value = block.get("phase", "")
    foundation = bool(block.get("foundation", False))
    opus_marker = bool(block.get("opus_marker", False))
    # Global: `[Opus]` da spec eleva em qualquer plataforma; marcador de título/prosa e
    # fundação só elevam no Android (D-029). No iOS ficam `normal` como antes.
    android_markers = platform == "android" and (opus_marker or foundation)
    complexo = bool(opus) or android_markers
    reasons = []
    if complexo:
        if opus or (platform == "android" and opus_marker):
            reasons.append("[Opus]")
        if platform == "android" and foundation:
            reasons.append("[fundação]")
    level = "complexo" if complexo else "normal"
    return {
        "id": block["id"],
        "kind": kind,
        "title": block.get("title", ""),
        "source_path": source_path,
        "source_status": source_status,
        "status": status,
        "done": status == "delivered",
        "dropped": status in {"dropped", "retired"},
        "runnable": status in {"ready", "in_progress"},
        "checks": {"total": total, "open": open_count},
        "depends_on": [],
        "decision_gates": [],
        "external_dependencies": [],
        "risk": {"level": level, "source": "parser", "reasons": reasons},
        "facets": {
            "platform": platform,
            "epic": "",
            "milestone": "",
            "workstream": "",
            "priority": "",
            "severity": "",
            "foundation": foundation,
            "opus": bool(opus) if has_spec else False,
            "opus_marker": opus_marker,
            "phase": phase_value,
            "type": kind,
        },
        "definition_digest": sha256_text(block.get("text", "")),
        "extra": {
            "phase": phase_value,
            "file": source_path,
            "open": open_count,
            "total": total,
        },
    }


def resolve(repo, ref: str | None = None, options=None, selector=None) -> dict:
    opts = parser_options(options)
    if not isinstance(selector, dict):
        raise ValueError("selector obrigatório")
    kind = str(selector.get("kind") or "").strip()
    if ref is None:
        ref = default_ref(repo)
    source = RepoSource(repo, ref)
    spec_file = selector.get("spec", opts["spec_file"])
    if spec_file is None:
        spec_file = ""
    spec_text = source.read_optional(str(spec_file)) if spec_file else None
    has_spec = spec_text is not None
    entries: list[tuple[dict, bool, str]] = []
    raw_selector = selector.get("raw")
    selector_kind = kind

    if kind == "bugs":
        bugs_raw = selector.get("bugs", selector.get("value", ""))
        if isinstance(bugs_raw, (list, tuple)):
            bugs_raw = ",".join(str(x) for x in bugs_raw)
        bugs_file = opts["bugs_file"]
        if not bugs_file:
            raise ValueError("queue.options.bugs_file não configurado")
        bugs_text = source.read(bugs_file)
        chosen_bugs, _scope = select_bugs(parse_bugs(bugs_text), bugs_raw)
        entries = [(b, True, "") for b in chosen_bugs]
        raw_selector = raw_selector if raw_selector is not None else str(bugs_raw)
    else:
        stories_file = opts["stories_file"]
        if not stories_file:
            raise ValueError("queue.options.stories_file não configurado")
        text = source.read(stories_file)
        blocks = parse_stories(text, opts)
        if not blocks:
            raise ValueError(f"nenhuma US encontrada em {stories_file}")
        if kind == "phase":
            phase = str(selector.get("phase", selector.get("value", "")) or "").strip()
            if not phase:
                raise ValueError("informe --phase")
            chosen = [b for b in blocks if phase_matches(b.get("phase", ""), phase)]
            entries = [(b, False, "") for b in chosen]
            raw_selector = raw_selector if raw_selector is not None else phase
        elif kind in {"single", "unit"}:
            raw_id = selector.get("id", selector.get("unit", selector.get("us", selector.get("value"))))
            if raw_id is None:
                raise ValueError("informe --us/--unit")
            raw_id = str(raw_id).strip()
            if BUG_ID_RE.match(raw_id):
                canonical = canonical_bug_id(raw_id)
                bugs_file = opts["bugs_file"]
                if not bugs_file:
                    raise ValueError("queue.options.bugs_file não configurado")
                bugs_text = source.read(bugs_file)
                chosen_bugs, _ = select_bugs(parse_bugs(bugs_text), canonical)
                entries = [(b, True, "") for b in chosen_bugs]
                selector_kind = "bugs"
                raw_selector = raw_selector if raw_selector is not None else canonical
            else:
                wanted = canonical_us_id(raw_id)
                chosen = [b for b in blocks if b["id"] == wanted]
                if not chosen:
                    raise ValueError(f"{wanted} não encontrada na STORIES.md")
                entries = [(b, False, "") for b in chosen]
                selector_kind = "single"
                raw_selector = raw_selector if raw_selector is not None else wanted
        elif kind == "range":
            from_raw = selector.get("from", selector.get("from_us"))
            to_raw = selector.get("to", selector.get("to_us"))
            if not (from_raw and to_raw):
                raise ValueError("informe --from e --to juntos")
            start, end = canonical_us_id(str(from_raw)), canonical_us_id(str(to_raw))
            index = {block["id"]: i for i, block in enumerate(blocks)}
            if start not in index:
                raise ValueError(f"{start} não encontrada na STORIES.md")
            if end not in index:
                raise ValueError(f"{end} não encontrada na STORIES.md")
            lo, hi = sorted((index[start], index[end]))
            entries = [(b, False, "") for b in blocks[lo : hi + 1]]
            raw_selector = raw_selector if raw_selector is not None else f"{from_raw}..{to_raw}"
        else:
            raise ValueError("informe --phase, --us/--unit ou --from/--to")

        if kind == "phase":
            phase = str(selector.get("phase", selector.get("value", "")) or "").strip()
            include_bugs = opts["include_phase_bugs"] and not bool(
                selector.get("without_phase_bugs", False)
            )
            if has_spec and include_bugs:
                bugs = phase_bug_ids(spec_text, phase, opts["phase_section"])
                if bugs:
                    bugs_file = selector.get("bug_reports", opts["bugs_file"])
                    if not bugs_file:
                        raise ValueError(
                            f"a fase cita {', '.join(bugs)} na §{opts['phase_section']}: "
                            "defina queue.options.bugs_file (ou desligue include_phase_bugs)"
                        )
                    reports = source.read_optional(str(bugs_file))
                    if reports is None:
                        raise ValueError(
                            f"a fase cita {', '.join(bugs)} na §{opts['phase_section']}: "
                            f"arquivo de bugs não encontrado: {bugs_file}"
                        )
                    chosen_bugs, _ = select_bugs(parse_bugs(reports), ",".join(bugs))
                    entries.extend((b, True, phase) for b in chosen_bugs)

    if not entries:
        raise ValueError("escopo resolvido ficou vazio (fase inexistente?)")

    opus_ids = opus_us_ids(spec_text, opts["phase_section"]) if has_spec else set()
    units = []
    for block, is_bug, phase_hint in entries:
        units.append(
            _unit_from_block(
                block,
                is_bug=is_bug,
                options=opts,
                source_path=opts["bugs_file"] if is_bug else opts["stories_file"],
                phase_hint=phase_hint,
                opus=block["id"] in opus_ids,
                has_spec=has_spec,
            )
        )
    requested = [unit["id"] for unit in units]
    input_raw = "" if raw_selector is None else str(raw_selector)
    requested_include_deps = selector.get("include_deps", False)
    if type(requested_include_deps) is not bool:
        raise ValueError("inclusão de pré-requisitos deve ser booleana e autorizada")
    include_deps = False
    if requested_include_deps:
        print(
            "stories_md: aviso: include_deps não expande dependências neste parser; "
            "o envelope grava include_deps=false",
            file=sys.stderr,
        )
    return {
        "schema": 1,
        "repo": source.env_repo,
        "parser": "stories_md",
        "source_ref": source.ref,
        "source_sha": source.sha,
        "selector": {
            "kind": selector_kind,
            "raw": input_raw,
            "include_deps": include_deps,
        },
        "scope": {
            "input": input_raw,
            "requested_ids": requested,
            "unit_ids": requested,
        },
        "ordering": {
            "policy": "document-order-v1",
            "digest": ordering_digest_for(requested, units),
            "priority_ids": list(requested),
        },
        "units": units,
    }


def show(repo, ref: str | None = None, options=None, unit_id: str = "") -> str:
    opts = parser_options(options)
    if ref is None:
        ref = default_ref(repo)
    source = RepoSource(repo, ref)
    raw = str(unit_id or "").strip()
    if BUG_ID_RE.match(raw):
        wanted = canonical_bug_id(raw)
        text = source.read(opts["bugs_file"])
        chosen, _ = select_bugs(parse_bugs(text), wanted)
        return chosen[0]["text"]
    wanted = canonical_us_id(raw)
    text = source.read(opts["stories_file"])
    blocks = parse_stories(text, opts)
    chosen = [b for b in blocks if b["id"] == wanted]
    if not chosen:
        raise ValueError(f"{wanted} não encontrada na STORIES.md")
    return chosen[0]["text"]


def _build_cli():
    parser = argparse.ArgumentParser(prog="stories_md.py", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("resolve", "show"):
        p = sub.add_parser(name)
        p.add_argument("--repo", required=True)
        p.add_argument("--ref", default=None)
        p.add_argument("--config")
        if name == "resolve":
            p.add_argument("--phase")
            p.add_argument("--us")
            p.add_argument("--unit")
            p.add_argument("--from", dest="from_us")
            p.add_argument("--to", dest="to_us")
            p.add_argument("--bugs")
            p.add_argument("--without-phase-bugs", action="store_true")
        else:
            p.add_argument("--unit", "--us", "--bug", dest="unit_id", required=True)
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
            if args.phase:
                selector = {"kind": "phase", "phase": args.phase}
            elif args.bugs:
                selector = {"kind": "bugs", "bugs": args.bugs}
            elif args.us or args.unit:
                selector = {"kind": "single", "id": args.us or args.unit}
            else:
                selector = {
                    "kind": "range",
                    "from": args.from_us,
                    "to": args.to_us,
                }
            selector["without_phase_bugs"] = args.without_phase_bugs
            ref = args.ref if args.ref is not None else loaded["queue"].get("ref", "")
            out = resolve(args.repo, ref, options, selector)
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            ref = args.ref if args.ref is not None else loaded["queue"].get("ref", "")
            sys.stdout.write(show(args.repo, ref, options, args.unit_id))
    except Exception as exc:
        print(f"stories_md: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
