#!/usr/bin/env python3
"""Resolve a fila de user stories (STORIES.md) ou de bugs (BUG_REPORTS.md).

Uso:
  sk_queue_stories.py resolve --file STORIES.md --phase 12
  sk_queue_stories.py resolve --file STORIES.md --from US-100 --to US-105
  sk_queue_stories.py resolve --file STORIES.md --us US-317
  sk_queue_stories.py resolve --file STORIES.md --phase 13 --spec SPEC.md   # + "opus" por US (marca [Opus] da §16)
  sk_queue_stories.py resolve --file STORIES.md --phase 13 --spec SPEC.md --bug-reports BUG_REPORTS.md
  sk_queue_stories.py resolve --file BUG_REPORTS.md --bugs BUG-170,BUG-164
  sk_queue_stories.py show    --file STORIES.md --us US-317
  sk_queue_stories.py show    --file BUG_REPORTS.md --bug BUG-170
  sk_queue_stories.py slug    --text "Título da user story"

`resolve` imprime JSON:
{"scope": {...}, "us": [{id,title,phase,platform,foundation,opus_marker,done,open,total[,opus]}]}.
`platform` vem de `**Plataformas:**` da US (default `ios` antes da US-406) e de `plataformas:` do bug;
`foundation`/`opus_marker` marcam os metadados `**[fundação]**`/`**[Opus]**` no título ou no fim da
prosa da US (não menções em código/citação/nota descritiva) fora dos critérios (`opus` é a marca da
§16, só com `--spec`). No Android, `foundation` e as marcas `[Opus]` selecionam
`implementer_risk` + `reviewer_risk` (D-029/D1); `[Opus]` da §16 eleva o risco em ambas as
plataformas e a seleção de papéis sobe implementador e revisor para toda unidade complexa. `ambos` ainda não
é suportado: o resolve encerra com erro citando o P5.1, sem degradar para um lado.
Com `--spec`, `opus` vale para a US ou o bug citado num item da §16 marcado `[Opus]` (notas em itálico
não contam).
Bugs da fase entram por padrão: com `--phase` e `--spec`, os BUG-NNN citados nos itens da subseção
`### Fase N` da §16 vão ao fim da fila, na ordem dos itens, lidos de `--bug-reports`. Se a fase cita bug
e falta `--bug-reports`, é erro; só `--without-phase-bugs` (pedido do autor) os deixa de fora.
Um cabeçalho de US é `## US-NNN — título`; o bloco termina no próximo cabeçalho.
Um bug é `## BUG-NNN` + bloco yaml; `--bugs` mantém a ordem informada, o título é a 1ª linha do
`sintoma` e `done` vale para `status: resolved|wont_fix` (o bug conta como um critério só).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata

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
SECTION_16_RE = re.compile(r"^##\s+16\.")
SECTION_RE = re.compile(r"^##\s+\d+\.")
ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*)[^*]+(?<!\*)\*(?!\*)|_\([^)]*\)_")
US_REF_RE = re.compile(r"\bUS-(\d+)")
BUG_REF_RE = re.compile(r"\bBUG-(\d+)")
PHASE_SECTION_RE = re.compile(r"^###\s+Fase\s+([0-9]+(?:\.[0-9]+)*)\b")
ITEM_NUMBER_RE = re.compile(r"^-\s*\[[ xX]\]\s*\*\*([0-9]+(?:\.[0-9]+)*)\s")


class PlatformError(ValueError):
    """Plataforma inválida ou `ambos`, que a skill ainda não executa (P5.1)."""


def normalize_platform(raw: str, unit_id: str = "") -> str:
    """`Plataformas`/`plataformas` → `ios`|`android`; campo ausente é `ios` (US anteriores à US-406)."""
    value = (raw or "").strip().lower()
    if not value:
        return "ios"
    if value in PLATFORMS:
        return value
    prefix = f"{unit_id}: " if unit_id else ""
    if value == PLATFORM_BOTH:
        raise PlatformError(
            f"{prefix}Plataformas: ambos ainda não é suportado pela skipper "
            "(disponível no P5.1); execute a unidade quando o P5.1 estiver entregue"
        )
    raise PlatformError(
        f"{prefix}Plataformas inválido: {raw!r} (esperado ios ou android; ambos fica para o P5.1)"
    )


def checked_platform(block: dict) -> str:
    """Valida a plataforma da unidade escolhida; só o escopo do run é recusado, nunca o arquivo todo."""
    try:
        return normalize_platform(block.get("platform", ""), block["id"])
    except PlatformError as exc:
        die(str(exc))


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
            if match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not match[2].strip():
                fence = None
        elif match and not (match[1][0] == "`" and "`" in match[2]):
            fence = match[1]
            yield line, True
        else:
            yield line, False


def prose_lines(lines: list[str]) -> list[str]:
    """Linhas fora de critério e das continuações indentadas dele.

    Marcador dentro de `- [ ] …` ou da continuação Markdown do item não conta; prosa antes/depois da
    lista de critérios continua valendo. Uma linha não indentada encerra a continuação.
    """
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


def die(msg: str, code: int = 2):
    print(f"sk_queue_stories: {msg}", file=sys.stderr)
    sys.exit(code)


def canonical_us_id(raw: str) -> str:
    match = US_ID_RE.match(raw.strip())
    if not match:
        die(f"id de US inválido: {raw!r} (esperado US-NNN)")
    return f"US-{int(match.group(1)):03d}"


def canonical_bug_id(raw: str) -> str:
    match = BUG_ID_RE.match(raw.strip())
    if not match:
        die(f"id de bug inválido: {raw!r} (esperado BUG-NNN)")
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
                    inline
                    if inline not in ("", "|", ">")
                    else (rest[0] if rest else "")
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


def select_bugs(blocks: list[dict], raw: str) -> tuple[list[dict], dict]:
    wanted = [canonical_bug_id(item) for item in raw.split(",") if item.strip()]
    if len(set(wanted)) != len(wanted):
        die("bug repetido em --bugs")
    index = {block["id"]: block for block in blocks}
    missing = [bug for bug in wanted if bug not in index]
    if missing:
        die(f"não encontrado(s) na BUG_REPORTS.md: {', '.join(missing)}")
    return [index[bug] for bug in wanted], {"kind": "bugs", "bugs": wanted}


def parse_stories(text: str) -> list[dict]:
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
            for match in (CHECK_RE.match(line) for line, code in markdown_lines(block["lines"]) if not code)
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


def select(blocks: list[dict], args) -> tuple[list[dict], dict]:
    if args.phase:
        scope = {"kind": "phase", "phase": args.phase}
        return [
            b for b in blocks if phase_matches(b.get("phase", ""), args.phase)
        ], scope
    if args.us:
        wanted = canonical_us_id(args.us)
        scope = {"kind": "single", "us": wanted}
        chosen = [b for b in blocks if b["id"] == wanted]
        if not chosen:
            die(f"{wanted} não encontrada na STORIES.md")
        return chosen, scope
    if args.from_us or args.to_us:
        if not (args.from_us and args.to_us):
            die("informe --from e --to juntos")
        start, end = canonical_us_id(args.from_us), canonical_us_id(args.to_us)
        index = {block["id"]: i for i, block in enumerate(blocks)}
        if start not in index:
            die(f"{start} não encontrada na STORIES.md")
        if end not in index:
            die(f"{end} não encontrada na STORIES.md")
        lo, hi = sorted((index[start], index[end]))
        scope = {"kind": "range", "from": blocks[lo]["id"], "to": blocks[hi]["id"]}
        return blocks[lo : hi + 1], scope
    die("informe --phase, --us ou --from/--to")


def opus_us_ids(spec_text: str) -> set[str]:
    """US e bugs citados nos itens da §16 marcados [Opus] (a marca da política de modelo do CLAUDE.md)."""
    ids: set[str] = set()
    inside = False
    for line in spec_text.splitlines():
        if SECTION_RE.match(line):
            inside = bool(SECTION_16_RE.match(line))
            continue
        if inside and line.lstrip().startswith("- [") and "[Opus]" in line:
            clean = ITALIC_RE.sub("", line)
            ids.update(f"US-{int(n):03d}" for n in US_REF_RE.findall(clean))
            ids.update(f"BUG-{int(n):03d}" for n in BUG_REF_RE.findall(clean))
    return ids


def phase_bug_ids(spec_text: str, phase: str) -> list[str]:
    """Bugs citados nos itens da subseção `### Fase N` da §16, na ordem dos itens.

    Com `phase` de prefixo (`13.13`), só os itens numerados que casam com ele."""
    wanted = phase.strip()
    top = wanted.split(".")[0]
    ids: list[str] = []
    in_16 = in_phase = False
    for line in spec_text.splitlines():
        if SECTION_RE.match(line):
            in_16, in_phase = bool(SECTION_16_RE.match(line)), False
            continue
        if not in_16:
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


def cmd_resolve(args) -> int:
    text = open(args.file, encoding="utf-8").read()
    if args.bugs:
        chosen, scope = select_bugs(parse_bugs(text), args.bugs)
    else:
        blocks = parse_stories(text)
        if not blocks:
            die(f"nenhuma US encontrada em {args.file}")
        chosen, scope = select(blocks, args)
    out = {
        "scope": {**scope, "file": args.file},
        "us": [
            {
                "id": b["id"],
                "title": b["title"],
                "phase": b.get("phase", ""),
                "platform": checked_platform(b),
                "foundation": bool(b.get("foundation", False)),
                "opus_marker": bool(b.get("opus_marker", False)),
                "done": b["done"],
                "open": b["open"],
                "total": b["total"],
            }
            for b in chosen
        ],
    }
    spec_text = open(args.spec, encoding="utf-8").read() if args.spec else ""
    if getattr(args, "bug_reports", None) and not (args.phase and args.spec):
        die("--bug-reports exige --phase e --spec")
    if args.phase and args.spec and not getattr(args, "without_phase_bugs", False):
        bugs = phase_bug_ids(spec_text, args.phase)
        if bugs and not getattr(args, "bug_reports", None):
            die(
                f"a fase cita {', '.join(bugs)} na §16: passe --bug-reports "
                "(ou --without-phase-bugs, só por pedido do autor)"
            )
        if bugs:
            reports = open(args.bug_reports, encoding="utf-8").read()
            chosen_bugs, _ = select_bugs(parse_bugs(reports), ",".join(bugs))
            out["scope"].update(bugs=bugs, bug_file=args.bug_reports)
            out["us"].extend(
                {
                    "id": b["id"],
                    "title": b["title"],
                    "phase": args.phase,
                    "platform": checked_platform(b),
                    "foundation": False,
                    "opus_marker": False,
                    "done": b["done"],
                    "open": b["open"],
                    "total": b["total"],
                }
                for b in chosen_bugs
            )
    if not out["us"]:
        die("escopo resolvido ficou vazio (fase inexistente?)")
    if args.spec:
        opus = opus_us_ids(spec_text)
        for item in out["us"]:
            item["opus"] = item["id"] in opus
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_show(args) -> int:
    text = open(args.file, encoding="utf-8").read()
    if args.bug:
        chosen, _ = select_bugs(parse_bugs(text), args.bug)
        print(chosen[0]["text"], end="")
        return 0
    if not args.us:
        die("informe --us ou --bug")
    blocks = parse_stories(text)
    wanted = canonical_us_id(args.us)
    chosen = [b for b in blocks if b["id"] == wanted]
    if not chosen:
        die(f"{wanted} não encontrada na STORIES.md")
    print(chosen[0]["text"], end="")
    return 0


def cmd_slug(args) -> int:
    print(slugify(args.text))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sk_queue_stories.py", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_resolve = sub.add_parser(
        "resolve", help="resolve a fila de US ou de bugs do escopo"
    )
    p_resolve.add_argument("--file", required=True)
    p_resolve.add_argument("--phase")
    p_resolve.add_argument("--us")
    p_resolve.add_argument("--from", dest="from_us")
    p_resolve.add_argument("--to", dest="to_us")
    p_resolve.add_argument(
        "--bugs", help="BUG-NNN separados por vírgula, na ordem da fila"
    )
    p_resolve.add_argument(
        "--spec", help="SPEC.md: marca `opus` nas US de itens [Opus] da §16"
    )
    p_resolve.add_argument(
        "--bug-reports",
        help="BUG_REPORTS.md: com --phase e --spec, junta à fila os bugs da fase na §16",
    )
    p_resolve.add_argument(
        "--without-phase-bugs",
        action="store_true",
        help="deixa fora os bugs da fase (só por pedido explícito do autor)",
    )
    p_resolve.set_defaults(func=cmd_resolve)

    p_show = sub.add_parser("show", help="imprime o bloco de uma US ou de um bug")
    p_show.add_argument("--file", required=True)
    p_show.add_argument("--us")
    p_show.add_argument("--bug")
    p_show.set_defaults(func=cmd_show)

    p_slug = sub.add_parser("slug", help="gera um slug kebab-case")
    p_slug.add_argument("--text", required=True)
    p_slug.set_defaults(func=cmd_slug)

    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
