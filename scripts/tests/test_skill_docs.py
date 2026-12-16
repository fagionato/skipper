#!/usr/bin/env python3
"""Valida o contrato documental da skill: frontmatter, referências e comandos citados.

Limitação declarada do validador: as flags são conferidas contra o `--help` do script; em
script com comando posicional e parser único (`sk_quota.py`), o `--help` é o mesmo para todos os
comandos e as flags são validadas contra esse help global, não por comando. CLIs externos
(`muse`, `paseo`, `opencode`, `codex`, `claude`) não são conferidos aqui.
"""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import re
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"
SKILL_DIR = REPO / "skill"
REFERENCES = SKILL_DIR / "references"
SKILL_MD = SKILL_DIR / "SKILL.md"

# Referências de harness/runner entregues na S6d; o teste de subcomandos valida
# todas as referências existentes (REFERENCES.glob("*.md")) contra o --help real.
S6D_REFERENCES = {
    "harness-e-modelos.md",
    "harness-claude.md",
    "harness-codex.md",
    "harness-dsh.md",
    "harness-opencode.md",
    "runner-claude.md",
    "runner-codex.md",
    "runner-muse.md",
    "runner-opencode.md",
}
# Pendências da S6c zeradas depois da entrega da S6d.
PENDING_S6D = set()
# Referência de harness entregue na S7 (Muse como orquestrador).
S7_REFERENCES = {
    "harness-muse.md",
}

REFERENCE_RE = re.compile(r"references/([A-Za-z0-9_.-]+\.md)\b")
SCRIPT_NAME_RE = re.compile(r"(?<![A-Za-z0-9_])(sk_[a-z0-9_]+\.py)\b")
COMMAND_RE = re.compile(
    r"(?<![A-Za-z0-9_])(sk_[a-z0-9_]+\.py|notify\.sh|watchdog\.sh)\b"
)
FLAG_RE = re.compile(r"(?<![\w-])(--[a-z][a-z0-9-]*)")
OPTION_LINE_RE = re.compile(
    r"^  (?:-[A-Za-z],\s*)?(--[A-Za-z][A-Za-z0-9-]*)"
    r"(?:,\s*(--[A-Za-z][A-Za-z0-9-]*))?"
)
FENCED_BLOCK_RE = re.compile(r"(?ms)^[ \t]*```[^\n]*\n(.*?)^[ \t]*```[ \t]*$")
INLINE_CODE_RE = re.compile(r"`([^`]+)`", re.S)


class FrontmatterParseError(AssertionError):
    pass


def unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def parse_frontmatter(text: str):
    if not text.startswith("---\n"):
        raise FrontmatterParseError("SKILL.md sem frontmatter '---' inicial")
    end = text.find("\n---\n", 4)
    if end < 0:
        raise FrontmatterParseError("frontmatter sem delimitador '---' de fechamento")
    raw = text[4:end]
    top = {}
    metadata = {}
    section = None
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0] in (" ", "\t"):
            if section != "metadata":
                raise FrontmatterParseError(f"linha indentada fora de metadata: {line!r}")
            key, sep, value = line.strip().partition(":")
            if not sep:
                raise FrontmatterParseError(f"linha de metadata inválida: {line!r}")
            metadata[key.strip()] = unquote(value)
            continue
        key, sep, value = line.partition(":")
        if not sep:
            raise FrontmatterParseError(f"linha de frontmatter inválida: {line!r}")
        key = key.strip()
        value = value.strip()
        if key == "metadata" and not value:
            section = "metadata"
            continue
        section = None
        top[key] = unquote(value)
    return top, metadata, text[end + len("\n---\n"):]


def parse_help_flags(help_text: str) -> set[str]:
    flags = set()
    for line in help_text.splitlines():
        match = OPTION_LINE_RE.match(line)
        if not match:
            continue
        for group in match.groups():
            if group:
                flags.add(group)
    return flags


def bash_flags(text: str) -> set[str]:
    return set(FLAG_RE.findall(text))


def logical_lines(body: str):
    buffer = ""
    for line in body.splitlines():
        line = line.strip()
        if buffer:
            line = f"{buffer} {line}"
            buffer = ""
        if line.endswith("\\"):
            buffer = line[:-1].rstrip()
            continue
        if line:
            yield line
    if buffer:
        yield buffer


_TOP_SPEC_CACHE = {}
_SUBCOMMAND_SPEC_CACHE = {}


class CliContractValidator:
    """Compara citações dos documentos com o --help real dos helpers.

    Scripts com comando posicional e parser único (sk_quota.py) expõem o mesmo --help para
    qualquer comando; as flags são validadas contra esse help global, não por comando (limitação
    declarada no docstring do módulo, junto com a exclusão de CLIs externos).
    """

    def __init__(self, scripts_dir: Path):
        self.scripts_dir = Path(scripts_dir)
        self._top_cache = _TOP_SPEC_CACHE.setdefault(str(self.scripts_dir), {})
        self._sub_cache = _SUBCOMMAND_SPEC_CACHE.setdefault(str(self.scripts_dir), {})

    def top_spec(self, command: str):
        if command in self._top_cache:
            return self._top_cache[command]
        path = self.scripts_dir / command
        if not path.is_file():
            spec = None
        elif command.startswith("sk_") and command.endswith(".py"):
            proc = subprocess.run(
                [sys.executable, "-B", str(path), "--help"],
                cwd=str(self.scripts_dir),
                capture_output=True,
                text=True,
                timeout=30,
            )
            if proc.returncode != 0:
                raise AssertionError(
                    f"{command} --help falhou: {(proc.stderr or proc.stdout).strip()}"
                )
            spec = {"flags": parse_help_flags(proc.stdout), "subcommands": None}
        elif command == "notify.sh":
            proc = subprocess.run(
                ["bash", str(path), "--help"],
                cwd=str(self.scripts_dir),
                capture_output=True,
                text=True,
                timeout=30,
            )
            output = (proc.stdout or "") + (proc.stderr or "")
            subcommands = set()
            for match in re.finditer(
                r"(?m)^\s*notify\.sh\s+([a-z][a-z0-9-]+)\b", output
            ):
                subcommands.add(match.group(1))
            spec = {"flags": bash_flags(output), "subcommands": subcommands}
        elif command == "watchdog.sh":
            proc = subprocess.run(
                ["bash", str(path)],
                cwd=str(self.scripts_dir),
                capture_output=True,
                text=True,
                timeout=30,
            )
            spec = {
                "flags": bash_flags((proc.stdout or "") + (proc.stderr or "")),
                "subcommands": set(),
            }
        else:
            spec = None
        self._top_cache[command] = spec
        return spec

    def subcommand_flags(self, command: str, token: str):
        key = (command, token)
        if key in self._sub_cache:
            return self._sub_cache[key]
        top = self.top_spec(command)
        if top is None:
            self._sub_cache[key] = None
            return None
        if command.endswith(".sh"):
            value = top["flags"] if token in (top["subcommands"] or set()) else None
            self._sub_cache[key] = value
            return value
        path = self.scripts_dir / command
        proc = subprocess.run(
            [sys.executable, "-B", str(path), token, "--help"],
            cwd=str(self.scripts_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0 or "usage:" not in proc.stdout:
            value = None
        else:
            value = parse_help_flags(proc.stdout)
        self._sub_cache[key] = value
        return value

    def check_snippet(self, snippet: str, label: str) -> list[str]:
        problems = []
        occurrences = list(COMMAND_RE.finditer(snippet))
        for index, match in enumerate(occurrences):
            command = match.group(1)
            segment_end = (
                occurrences[index + 1].start()
                if index + 1 < len(occurrences)
                else len(snippet)
            )
            rest = snippet[match.end():segment_end]
            sep = re.match(r"""[`"']*(\s+)""", rest)
            if not sep:
                continue
            tail_start = match.end() + sep.end()
            tail = snippet[tail_start:segment_end]
            if not tail or tail[0] in "()[]{}.,;:":
                continue
            top = self.top_spec(command)
            if top is None:
                problems.append(f"{label}: {command} não existe em scripts/")
                continue
            subcommand = None
            if command == "watchdog.sh":
                flags_text = tail
                spec_flags = top["flags"]
            elif tail.startswith("-"):
                flags_text = tail
                spec_flags = top["flags"]
            else:
                token_match = re.match(r"([A-Za-z][A-Za-z0-9-]*)", tail)
                if not token_match:
                    continue
                subcommand = token_match.group(1)
                flags_text = tail[token_match.end():]
                allowed = self.subcommand_flags(command, subcommand)
                if allowed is None:
                    problems.append(
                        f"{label}: {command} {subcommand}: subcomando inexistente"
                    )
                    continue
                spec_flags = allowed
            for flag in sorted(set(FLAG_RE.findall(flags_text))):
                if flag not in spec_flags:
                    where = command + (f" {subcommand}" if subcommand else "")
                    problems.append(f"{label}: {where} {flag}: flag inexistente no --help")
        return problems


def validate_text(text: str, label: str, validator: CliContractValidator) -> list[str]:
    problems = []
    fenced_spans = []
    for match in FENCED_BLOCK_RE.finditer(text):
        fenced_spans.append((match.start(), match.end()))
        for line in logical_lines(match.group(1)):
            problems.extend(validator.check_snippet(line, label))
    chars = list(text)
    for start, end in fenced_spans:
        for index in range(start, end):
            if chars[index] != "\n":
                chars[index] = " "
    without_fences = "".join(chars)
    inline_spans = []
    for match in INLINE_CODE_RE.finditer(without_fences):
        inline_spans.append((match.start(), match.end()))
        problems.extend(validator.check_snippet(match.group(1), label))
    # Forma com crase entre o nome do script e o token (`` `sk_state.py` find ``):
    # o token fica fora do code span, então é conferido no texto original da linha.
    for match in re.finditer(
        r"(?<![A-Za-z0-9_])(sk_[a-z0-9_]+\.py|notify\.sh|watchdog\.sh)`[ \t]+"
        r"([A-Za-z][A-Za-z0-9-]*|--[a-z][a-z0-9-]*)",
        without_fences,
    ):
        line_end = without_fences.find("\n", match.end())
        if line_end < 0:
            line_end = len(without_fences)
        problems.extend(
            validator.check_snippet(
                without_fences[match.start():line_end], label
            )
        )
    chars = list(without_fences)
    for start, end in inline_spans:
        for index in range(start, end):
            if chars[index] != "\n":
                chars[index] = " "
    plain = "".join(chars)
    for line in plain.splitlines():
        if COMMAND_RE.search(line):
            problems.extend(validator.check_snippet(line, label))
    return sorted(set(problems))


def validate_documents(texts: dict[str, str], scripts_dir: Path = SCRIPTS) -> list[str]:
    validator = CliContractValidator(scripts_dir)
    problems = []
    for label, text in texts.items():
        problems.extend(validate_text(text, label, validator))
    return sorted(set(problems))


def doc_files():
    files = [SKILL_MD]
    files.extend(sorted(REFERENCES.glob("*.md")))
    return [path for path in files if path.is_file()]


class FrontmatterTests(unittest.TestCase):
    def setUp(self):
        self.text = SKILL_MD.read_text(encoding="utf-8")
        self.top, self.metadata, self.body = parse_frontmatter(self.text)

    def test_frontmatter_contract(self):
        self.assertEqual(self.top.get("name"), "skipper")
        self.assertEqual(self.metadata.get("opencode/autoinvoke"), "false")
        description = self.top.get("description", "")
        for token in (
            "fila de unidades",
            "user stories",
            "bugs",
            "itens de backlog",
            ".skipper.toml",
            "Claude Code",
            "Codex",
            "OpenCode",
            "DSH",
            "Muse",
            "SOMENTE",
            "/skipper",
            "$skipper",
            "@skipper",
        ):
            with self.subTest(token=token):
                self.assertIn(token, description)
        self.assertTrue(self.body.lstrip().startswith("# "), "corpo deve começar no título")
        self.assertIn("SKIPPER_DIR", self.body)
        self.assertIn("realpath", self.body)


class ReferenceTests(unittest.TestCase):
    def test_every_reference_cited_in_skill_exists(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        cited = set()
        problems = []
        for number, line in enumerate(text.splitlines(), 1):
            for name in REFERENCE_RE.findall(line):
                cited.add(name)
                if (REFERENCES / name).is_file():
                    continue
                problems.append(f"linha {number}: references/{name} não existe")
        self.assertEqual(problems, [])
        self.assertTrue(cited)

    def test_every_existing_reference_is_cited_in_skill(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        cited = set(REFERENCE_RE.findall(text))
        existing = {path.name for path in REFERENCES.glob("*.md")}
        self.assertEqual(sorted(existing - cited), [])
        self.assertIn("handoff-templates.md", cited)
        self.assertIn("contrato-saida.md", cited)

    def test_pending_s6d_list_is_empty_and_s6d_references_exist(self):
        self.assertEqual(PENDING_S6D, set())
        doc_names = {path.name for path in doc_files()}
        for name in S6D_REFERENCES:
            with self.subTest(name=name):
                self.assertRegex(name, r"^(harness|runner)-[a-z0-9-]+\.md$")
                self.assertTrue((REFERENCES / name).is_file())
                self.assertIn(name, doc_names)

    def test_cli_validation_covers_every_s6d_reference(self):
        texts = {
            str((REFERENCES / name).relative_to(REPO)): (REFERENCES / name).read_text(
                encoding="utf-8"
            )
            for name in S6D_REFERENCES | S7_REFERENCES
        }
        for label, text in texts.items():
            with self.subTest(label=label):
                self.assertTrue(COMMAND_RE.search(text), f"{label} não cita comando/flag")
        self.assertEqual(validate_documents(texts), [])

    def test_s7_reference_exists_and_is_cited_in_skill(self):
        cited = set(REFERENCE_RE.findall(SKILL_MD.read_text(encoding="utf-8")))
        for name in S7_REFERENCES:
            with self.subTest(name=name):
                self.assertTrue((REFERENCES / name).is_file())
                self.assertIn(name, cited)


class CliCitationTests(unittest.TestCase):
    def test_every_sk_script_cited_exists(self):
        problems = []
        for path in doc_files():
            text = path.read_text(encoding="utf-8")
            for name in sorted(set(SCRIPT_NAME_RE.findall(text))):
                if not (SCRIPTS / name).is_file():
                    problems.append(
                        f"{path.relative_to(REPO)}: {name} não existe em scripts/"
                    )
        self.assertEqual(problems, [])

    def test_documented_commands_and_flags_match_cli_help(self):
        texts = {
            str(path.relative_to(REPO)): path.read_text(encoding="utf-8")
            for path in doc_files()
        }
        problems = validate_documents(texts)
        self.assertEqual(problems, [])

    def test_validator_covers_bash_helpers_and_standalone_scripts(self):
        valid = (
            "bash notify.sh setup-telegram\n"
            "bash notify.sh discover-chat\n"
            "bash notify.sh test\n"
            "bash notify.sh --run /tmp/run --tag evento --message texto --project app --dry-run --no-local --require-telegram\n"
            "bash watchdog.sh /tmp/run --poll 1800 --stall 600 --cooldown 600 --max-hours 24 --once --dry-run\n"
            "python3 sk_sentinel.py --run /tmp/run --poll 300 --stall 3600 --once --dry-run\n"
            "python3 sk_wait.py --run /tmp/run --pid 1 --paseo-agent abc --timeout 540 --interval 5 --paseo-bin paseo\n"
        )
        self.assertEqual(validate_documents({"valid": valid}), [])
        cases = {
            "notify.sh setup-telegram --flag-fantasma": (
                "notify.sh setup-telegram --flag-fantasma",
                "notify.sh setup-telegram --flag-fantasma",
            ),
            "notify.sh comando-fantasma": (
                "notify.sh comando-fantasma",
                "notify.sh comando-fantasma",
            ),
            "watchdog.sh --flag-fantasma": (
                "watchdog.sh /tmp/run --flag-fantasma",
                "watchdog.sh --flag-fantasma",
            ),
            "sk_sentinel.py --flag-fantasma": (
                "python3 sk_sentinel.py --run /tmp/run --flag-fantasma",
                "sk_sentinel.py --flag-fantasma",
            ),
            "sk_wait.py --flag-fantasma": (
                "python3 sk_wait.py --run /tmp/run --flag-fantasma",
                "sk_wait.py --flag-fantasma",
            ),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(case=name):
                problems = validate_documents({"synthetic": text})
                self.assertTrue(problems, f"verificador não acusou: {text!r}")
                self.assertTrue(
                    any(expected in problem for problem in problems),
                    problems,
                )

    def test_validator_accuses_phantom_flag_and_subcommand_in_memory(self):
        validator = CliContractValidator(SCRIPTS)
        samples = {
            "phantom flag": "python3 \"$S/sk_state.py\" find --flag-fantasma-xyz --run /tmp/run",
            "phantom flag backtick": "`sk_state.py find --flag-fantasma-xyz`",
            "phantom flag backtick between": "`sk_state.py` find --flag-fantasma-xyz",
            "flag from another subcommand": "`sk_state.py find --unit US-001`",
            "phantom subcommand": "`sk_state.py comando-fantasma --run /tmp/run`",
            "phantom subcommand quoted": (
                "python3 \"$S/sk_state.py\" comando-fantasma --run /tmp/run"
            ),
            "phantom subcommand backtick": "`sk_state.py` comando-fantasma --run /tmp/run",
        }
        for name, snippet in samples.items():
            with self.subTest(case=name):
                problems = validate_text(snippet, "sintetico", validator)
                self.assertTrue(problems, f"verificador não acusou: {snippet!r}")


if __name__ == "__main__":
    unittest.main()
