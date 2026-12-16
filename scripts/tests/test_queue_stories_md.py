#!/usr/bin/env python3
"""Parser `stories_md`: regras do formato Markdown de histórias e bugs no envelope único."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sk_queue
import sk_state
from queue_parsers import stories_md
from queue_helpers import FIXTURES, resolve_cli, write_file

REPORTS = """# BUG_REPORTS.md

## BUG-012

```yaml
id: BUG-012
status: in_progress
plataformas: android
sintoma: |
  Lista nasce fora da tela no tablet.
  Passos: abrir a tela de fixture.
```

---

## BUG-011

```yaml
id: BUG-011
status: resolved
sintoma: Toque engolido no alvo sintético.
```

## BUG-010

```yaml
id: BUG-010
status: wont_fix
motivo: |
  Decisão sintética do autor.
sintoma: |
  Fonte de sistema na tela de exemplo.
```
"""

PHASE_SPEC = """## 16. Fases

### Fase 12 — Outra

- [ ] **12.1 Item** — US-120, BUG-099

### Fase 13 — Escolha

> Ordem: US-130 → BUG-012 → BUG-011. Nota em blockquote não conta: BUG-098.

- [ ] **13.1 Item da US** — US-130 (§5.9). *Ver BUG-097.*
- [ ] **13.2 Bug aberto** — BUG-012 (§5.6)
- [x] **13.3 [Opus] Bug resolvido** — BUG-011

## 17. Decisões

- [ ] **17.1** — BUG-010
"""

PHASE_STORIES = """# Stories

## US-130 — Item

**Fase 13.1**

- [ ] critério
"""

PLATFORM_STORIES = """# Stories

## US-901 — iOS explícita

**Fase 16.1**
**Plataformas:** ios

- [ ] critério

## US-902 — Android de fundação

**Fase 16.2**
**Plataformas:** android

Porta um pacote. **[fundação]**

- [ ] critério

## US-903 — Sem campo

**Fase 16.3**

- [ ] critério

## US-904 — Ambos

**Fase 16.4**
**Plataformas:** ambos

- [ ] critério

## US-905 — Fundação só citada no critério

**Fase 16.5**
**Plataformas:** android

- [ ] Item marcado **[fundação]** ou **[Opus]** numa fase Android.

## US-906 — Opus sem fundação

**Fase 16.6**
**Plataformas:** android

Porta um trecho de núcleo. **[Opus]**

- [ ] critério

## US-907 — Marcadores só na continuação do critério

**Fase 16.7**
**Plataformas:** android

- [ ] Critério com
  **[fundação]** e **[Opus]** na continuação indentada.

## US-908 — Marcadores na prosa depois dos critérios

**Fase 16.8**
**Plataformas:** android

- [ ] critério

Nota final: **[fundação]** **[Opus]**.

## US-911 — Menção descritiva em código

**Fase 16.11**
**Plataformas:** android

Linha `**[fundação]**` no meio e não é tarefa **[Opus]**.

## US-912 — Descrição com marcador no fim

**Fase 16.12**
**Plataformas:** android

Esta nota não é tarefa **[Opus]**.

## US-913 — Subsistema de áudio **[fundação]**

**Fase 16.13**
**Plataformas:** android

- [ ] critério

## US-909 — Fundação no título **[fundação]**

**Fase 16.9**
**Plataformas:** android

- [ ] critério

## US-910 — Opus no título **[Opus]**

**Fase 16.10**
**Plataformas:** android

- [ ] critério
"""

SPEC = """## 15. Estrutura

- [ ] **[Opus]** fora da §16 — US-900

## 16. Fases

- [x] **[Opus]** máquina de estados — US-101. *Substituído por #9/US-150.*
- [ ] **13.5 [Opus] Convite de continuação** — US-370 (§5.10.1)
- [ ] **13.6 Entrada pela Montar** — US-371 (§5.9)

## 17. Decisões

- [ ] **[Opus]** depois da §16 — US-901
"""


class StoriesMdTestBase(unittest.TestCase):
    def temp_repo(self, files):
        tmp = tempfile.mkdtemp()
        for rel, text in files.items():
            write_file(Path(tmp) / rel, text)
        return tmp

    def resolve_files(self, files, selector, options=None):
        repo = self.temp_repo(files)
        opts = {"spec_file": "SPEC.md", "bugs_file": "BUG_REPORTS.md"}
        if options:
            opts.update(options)
        envelope = stories_md.resolve(repo, "", opts, selector)
        sk_queue.validate_envelope(envelope)
        return envelope

    def by_id(self, envelope):
        return {unit["id"]: unit for unit in envelope["units"]}


class BugQueueTests(StoriesMdTestBase):
    def resolve_bugs(self, raw):
        return self.resolve_files(
            {"BUG_REPORTS.md": REPORTS}, {"kind": "bugs", "bugs": raw}
        )

    def test_keeps_given_order_and_reads_status_and_title(self):
        data = self.resolve_bugs("BUG-11, bug-12,BUG-10")
        self.assertEqual(data["selector"]["kind"], "bugs")
        self.assertEqual(
            [b["id"] for b in data["units"]], ["BUG-011", "BUG-012", "BUG-010"]
        )
        by_id = self.by_id(data)
        self.assertEqual(
            by_id["BUG-012"]["title"], "Lista nasce fora da tela no tablet."
        )
        self.assertEqual(
            by_id["BUG-011"]["title"], "Toque engolido no alvo sintético."
        )
        self.assertEqual(
            (by_id["BUG-012"]["done"], by_id["BUG-012"]["checks"]["open"]),
            (False, 1),
        )
        self.assertEqual(by_id["BUG-012"]["status"], "ready")
        self.assertTrue(by_id["BUG-011"]["done"])
        self.assertEqual(by_id["BUG-011"]["status"], "delivered")
        self.assertTrue(by_id["BUG-010"]["done"])
        self.assertEqual(by_id["BUG-010"]["source_status"], "wont_fix")
        self.assertEqual(by_id["BUG-011"]["kind"], "bug")
        self.assertEqual(by_id["BUG-011"]["source_path"], "BUG_REPORTS.md")

    def test_missing_or_repeated_bug_is_an_error(self):
        for raw in ("BUG-012,BUG-099", "BUG-012,BUG-12", "US-012"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.resolve_bugs(raw)

    def test_bug_platform_reads_the_yaml_field_and_defaults_to_ios(self):
        data = self.resolve_bugs("BUG-012,BUG-011,BUG-010")
        self.assertEqual(
            [b["facets"]["platform"] for b in data["units"]],
            ["android", "ios", "ios"],
        )


class PhaseBugsTests(StoriesMdTestBase):
    def resolve_phase(self, phase, options=None):
        files = {
            "STORIES.md": PHASE_STORIES,
            "SPEC.md": PHASE_SPEC,
            "BUG_REPORTS.md": REPORTS,
        }
        opts = {"spec_file": "SPEC.md", "bugs_file": "BUG_REPORTS.md"}
        if options:
            opts.update(options)
        return self.resolve_files(files, {"kind": "phase", "phase": phase}, opts)

    def test_phase_bugs_join_the_queue_by_default_in_item_order(self):
        data = self.resolve_phase("13")
        self.assertEqual(
            [u["id"] for u in data["units"]], ["US-130", "BUG-012", "BUG-011"]
        )
        by_id = self.by_id(data)
        self.assertFalse(by_id["BUG-012"]["done"])
        self.assertTrue(by_id["BUG-011"]["done"])
        self.assertTrue(by_id["BUG-011"]["facets"]["opus"])
        self.assertFalse(by_id["BUG-012"]["facets"]["opus"])
        self.assertIn("[Opus]", by_id["BUG-011"]["risk"]["reasons"])
        queue = sk_state.queue_from_resolved(data)
        self.assertEqual([q["status"] for q in queue], ["pending", "pending", "merged"])

    def test_phase_prefix_keeps_only_matching_items(self):
        data = self.resolve_phase("13.2")
        self.assertEqual([u["id"] for u in data["units"]], ["BUG-012"])

    def test_missing_bug_reports_is_an_error_unless_disabled(self):
        with self.assertRaises(ValueError):
            self.resolve_phase("13", {"bugs_file": ""})
        data = self.resolve_phase("13", {"include_phase_bugs": False})
        self.assertEqual([u["id"] for u in data["units"]], ["US-130"])
        data = self.resolve_files(
            {
                "STORIES.md": PHASE_STORIES,
                "SPEC.md": PHASE_SPEC,
                "BUG_REPORTS.md": REPORTS,
            },
            {"kind": "phase", "phase": "13", "without_phase_bugs": True},
        )
        self.assertEqual([u["id"] for u in data["units"]], ["US-130"])

    def test_phase_bug_ids_ignore_other_phases_blockquotes_and_italic(self):
        self.assertEqual(
            stories_md.phase_bug_ids(PHASE_SPEC, "13"), ["BUG-012", "BUG-011"]
        )
        self.assertEqual(stories_md.phase_bug_ids(PHASE_SPEC, "12"), ["BUG-099"])
        self.assertEqual(stories_md.phase_bug_ids(PHASE_SPEC, "17"), [])

    def test_opus_flags_come_only_from_section_16_without_italic_notes(self):
        self.assertEqual(stories_md.opus_us_ids(SPEC), {"US-101", "US-370"})
        custom = SPEC.replace("## 16. Fases", "## 20. Fases")
        self.assertEqual(
            stories_md.opus_us_ids(custom, phase_section="20"), {"US-101", "US-370"}
        )
        self.assertEqual(stories_md.opus_us_ids(custom, phase_section="16"), set())


class PlatformAndMarkerTests(StoriesMdTestBase):
    def resolve_stories(self, selector, options=None):
        files = {"STORIES.md": PLATFORM_STORIES}
        opts = {"spec_file": "NO_SPEC.md", "bugs_file": "BUG_REPORTS.md"}
        if options:
            opts.update(options)
        return self.resolve_files(files, selector, opts)

    def test_reads_ios_android_and_missing_field_defaults_to_ios(self):
        data = self.resolve_stories(
            {"kind": "range", "from": "US-901", "to": "US-903"}
        )
        self.assertEqual(
            [(u["id"], u["facets"]["platform"]) for u in data["units"]],
            [("US-901", "ios"), ("US-902", "android"), ("US-903", "ios")],
        )
        self.assertEqual(
            [u["facets"]["foundation"] for u in data["units"]], [False, True, False]
        )
        self.assertTrue(data["units"][0]["runnable"])
        self.assertTrue(data["units"][0]["facets"]["platform"] == "ios")

    def test_custom_default_platform_and_platforms(self):
        data = self.resolve_stories(
            {"kind": "single", "id": "US-903"},
            {"default_platform": "android", "platforms": ["ios", "android"]},
        )
        self.assertEqual(data["units"][0]["facets"]["platform"], "android")
        with self.assertRaises(ValueError):
            self.resolve_stories(
                {"kind": "single", "id": "US-901"},
                {"default_platform": "ios", "platforms": ["android"]},
            )

    def test_opus_marker_reaches_the_resolved_queue_as_complex(self):
        data = self.resolve_stories({"kind": "single", "id": "US-906"})
        item = data["units"][0]
        self.assertEqual(
            (
                item["facets"]["platform"],
                item["facets"]["foundation"],
                item["facets"]["opus_marker"],
            ),
            ("android", False, True),
        )
        self.assertEqual(item["risk"]["level"], "complexo")
        self.assertEqual(item["risk"]["source"], "parser")
        self.assertIn("[Opus]", item["risk"]["reasons"])

    def test_foundation_only_raises_risk_on_android(self):
        data = self.resolve_stories(
            {"kind": "range", "from": "US-901", "to": "US-903"}
        )
        ios, android, missing = data["units"]
        self.assertEqual(ios["risk"], {"level": "normal", "source": "parser", "reasons": []})
        self.assertEqual(android["risk"]["level"], "complexo")
        self.assertIn("[fundação]", android["risk"]["reasons"])
        self.assertEqual(missing["risk"]["level"], "normal")
        text = "## US-999 — Fundação iOS\n\n**Plataformas:** ios\n\nPorta. **[fundação]**\n\n- [ ] c\n"
        data = self.resolve_files(
            {"STORIES.md": text},
            {"kind": "single", "id": "US-999"},
            {"spec_file": "NO_SPEC.md"},
        )
        self.assertTrue(data["units"][0]["facets"]["foundation"])
        self.assertEqual(data["units"][0]["risk"]["level"], "normal")
        self.assertEqual(data["units"][0]["risk"]["reasons"], [])

    def test_ios_opus_marker_does_not_raise_risk_but_spec_opus_does(self):
        marker_text = (
            "## US-998 — Opus iOS\n\n**Plataformas:** ios\n\n"
            "Trecho. **[Opus]**\n\n- [ ] c\n"
        )
        marker = self.resolve_files(
            {"STORIES.md": marker_text},
            {"kind": "single", "id": "US-998"},
            {"spec_file": "NO_SPEC.md"},
        )
        self.assertEqual(marker["units"][0]["risk"], {"level": "normal", "source": "parser", "reasons": []})
        self.assertTrue(marker["units"][0]["facets"]["opus_marker"])
        self.assertFalse(marker["units"][0]["facets"]["opus"])
        spec = (
            "## 16. Fases\n\n"
            "- [ ] **16.1 [Opus] Item iOS** — US-998\n"
        )
        from_spec = self.resolve_files(
            {"STORIES.md": marker_text, "SPEC.md": spec},
            {"kind": "single", "id": "US-998"},
            {"spec_file": "SPEC.md"},
        )
        unit = from_spec["units"][0]
        self.assertEqual(unit["facets"]["platform"], "ios")
        self.assertTrue(unit["facets"]["opus"])
        self.assertEqual(unit["risk"]["level"], "complexo")
        self.assertEqual(unit["risk"]["source"], "parser")
        self.assertIn("[Opus]", unit["risk"]["reasons"])

    def test_android_marker_or_foundation_raise_risk_on_android_only(self):
        text = (
            "## US-997 — Fundação Android\n\n**Plataformas:** android\n\n"
            "Porta. **[fundação]**\n\n- [ ] c\n\n"
            "## US-996 — Opus Android\n\n**Plataformas:** android\n\n"
            "Núcleo. **[Opus]**\n\n- [ ] c\n"
        )
        data = self.resolve_files(
            {"STORIES.md": text},
            {"kind": "range", "from": "US-996", "to": "US-997"},
            {"spec_file": "NO_SPEC.md"},
        )
        by_id = self.by_id(data)
        self.assertEqual(by_id["US-997"]["risk"]["level"], "complexo")
        self.assertIn("[fundação]", by_id["US-997"]["risk"]["reasons"])
        self.assertEqual(by_id["US-996"]["risk"]["level"], "complexo")
        self.assertIn("[Opus]", by_id["US-996"]["risk"]["reasons"])

    def test_ambos_of_the_scope_is_refused_with_p5_1_and_not_degraded(self):
        with self.assertRaises(ValueError) as caught:
            self.resolve_stories({"kind": "single", "id": "US-904"})
        message = str(caught.exception)
        self.assertIn("ambos", message)
        self.assertIn("P5.1", message)
        self.assertIn("US-904", message)

    def test_ambos_outside_the_scope_does_not_block_the_queue(self):
        data = self.resolve_stories({"kind": "phase", "phase": "16.1"})
        self.assertEqual([u["id"] for u in data["units"]], ["US-901"])

    def test_foundation_and_opus_markers_outside_acceptance_lines(self):
        blocks = {
            b["id"]: b for b in stories_md.parse_stories(PLATFORM_STORIES)
        }
        self.assertTrue(blocks["US-902"]["foundation"])
        self.assertFalse(blocks["US-906"]["foundation"])
        self.assertTrue(blocks["US-906"]["opus_marker"])
        self.assertFalse(blocks["US-905"]["foundation"])
        self.assertFalse(blocks["US-905"]["opus_marker"])
        self.assertFalse(blocks["US-907"]["foundation"])
        self.assertFalse(blocks["US-907"]["opus_marker"])
        self.assertTrue(blocks["US-908"]["foundation"])
        self.assertTrue(blocks["US-908"]["opus_marker"])
        self.assertTrue(blocks["US-909"]["foundation"])
        self.assertFalse(blocks["US-909"]["opus_marker"])
        self.assertTrue(blocks["US-910"]["opus_marker"])
        self.assertFalse(blocks["US-910"]["foundation"])
        self.assertFalse(blocks["US-911"]["foundation"])
        self.assertFalse(blocks["US-911"]["opus_marker"])
        self.assertFalse(blocks["US-912"]["foundation"])
        self.assertFalse(blocks["US-912"]["opus_marker"])
        self.assertTrue(blocks["US-913"]["foundation"])
        self.assertFalse(blocks["US-913"]["opus_marker"])

    def test_titles_are_metadata_even_with_narrative_words(self):
        blocks = stories_md.parse_stories(
            "## US-999 — Referência de áudio **[fundação]**\n\n**Plataformas:** android\n- [ ] c\n"
        )
        self.assertTrue(blocks[0]["foundation"])

    def test_fenced_markers_headings_and_platform_fields_are_literal(self):
        for fence in ("```", "~~~", "````"):
            text = (
                "## US-999 — Rotina\n\n**Plataformas:** android\n"
                + fence
                + "markdown\n**[fundação]**\n**[Opus]**\n"
                "## US-998 — exemplo **[fundação]**\n"
                "**Plataformas:** ambos\n- [x] exemplo\n"
                + fence
                + "\n- [ ] critério real\n"
            )
            with self.subTest(fence=fence):
                blocks = stories_md.parse_stories(text)
                self.assertEqual(len(blocks), 1)
                self.assertEqual(blocks[0]["platform"], "android")
                self.assertFalse(blocks[0]["foundation"])
                self.assertFalse(blocks[0]["opus_marker"])
                self.assertEqual((blocks[0]["total"], blocks[0]["open"]), (1, 1))

    def test_unknown_platform_and_invalid_values_are_errors(self):
        block = stories_md.parse_stories(
            "## US-999 — x\n\n**Plataformas:** web\n\n- [ ] c\n"
        )[0]
        with self.assertRaises(ValueError) as caught:
            stories_md.checked_platform(block)
        self.assertIn("Plataformas inválido", str(caught.exception))

    def test_state_mapping_for_no_checks_partial_and_done(self):
        data = self.resolve_stories(
            {"kind": "range", "from": "US-901", "to": "US-903"}
        )
        self.assertEqual([u["status"] for u in data["units"]], ["ready", "ready", "ready"])
        text = (
            "## US-950 — Vazia\n\n- sem critérios\n\n"
            "## US-951 — Mista\n\n- [x] a\n- [ ] b\n\n"
            "## US-952 — Feita\n\n- [x] a\n- [x] b\n"
        )
        data = self.resolve_files(
            {"STORIES.md": text},
            {"kind": "range", "from": "US-950", "to": "US-952"},
            {"spec_file": "NO_SPEC.md"},
        )
        by_id = self.by_id(data)
        self.assertEqual(by_id["US-950"]["status"], "todo")
        self.assertFalse(by_id["US-950"]["runnable"])
        self.assertEqual(by_id["US-951"]["status"], "ready")
        self.assertEqual(by_id["US-951"]["checks"], {"total": 2, "open": 1})
        self.assertEqual(by_id["US-952"]["status"], "delivered")
        self.assertTrue(by_id["US-952"]["done"])
        queue = sk_state.queue_from_resolved(data)
        self.assertEqual(
            [q["status"] for q in queue], ["pending", "partial", "merged"]
        )

    def test_custom_file_names_and_section(self):
        files = {
            "minhas/stories.md": (
                "## US-001 — Item\n\n**Fase 20.1**\n**Plataformas:** android\n\n"
                "- [ ] critério\n"
            ),
            "minhas/spec.md": (
                "## 20. Fases\n\n- [ ] **20.1 [Opus] Item** — US-001\n"
            ),
        }
        data = self.resolve_files(
            files,
            {"kind": "phase", "phase": "20"},
            {
                "stories_file": "minhas/stories.md",
                "spec_file": "minhas/spec.md",
                "phase_section": "20",
            },
        )
        unit = data["units"][0]
        self.assertEqual(unit["source_path"], "minhas/stories.md")
        self.assertTrue(unit["facets"]["opus"])
        self.assertEqual(unit["risk"]["level"], "complexo")


class MiscStoriesTests(StoriesMdTestBase):
    def test_selector_include_deps_is_false_with_warning(self):
        repo = self.temp_repo(
            {"STORIES.md": "## US-010 — Item\n\n**Fase 16.1**\n\n- [ ] c\n"}
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            data = stories_md.resolve(
                repo,
                "",
                {"spec_file": "NO_SPEC.md"},
                {"kind": "single", "id": "US-010", "include_deps": True},
            )
        self.assertFalse(data["selector"]["include_deps"])
        self.assertIn("include_deps", err.getvalue())
        self.assertEqual(data["units"][0]["depends_on"], [])

    def test_show_and_slug_and_definition_digest(self):
        repo = self.temp_repo(
            {
                "STORIES.md": "## US-010 — Título legível\n\n- [ ] c\n",
                "BUG_REPORTS.md": "## BUG-001\n```yaml\nstatus: resolved\nsintoma: oi\n```\n",
            }
        )
        self.assertIn("Título legível", stories_md.show(repo, "", {}, "US-010"))
        self.assertIn("BUG-001", stories_md.show(repo, "", {}, "BUG-001"))
        self.assertEqual(stories_md.slugify("Título legível"), "titulo-legivel")
        first = stories_md.resolve(
            repo, "", {"spec_file": ""}, {"kind": "single", "id": "US-010"}
        )
        digest = first["units"][0]["definition_digest"]
        expected_text = "## US-010 — Título legível\n\n- [ ] c\n"
        self.assertEqual(
            digest, hashlib.sha256(expected_text.encode("utf-8")).hexdigest()
        )
        write_file(
            Path(repo) / "STORIES.md",
            "## US-010 — Título legível\n\n- [ ] critério alterado\n",
        )
        second = stories_md.resolve(
            repo, "", {"spec_file": ""}, {"kind": "single", "id": "US-010"}
        )
        self.assertNotEqual(digest, second["units"][0]["definition_digest"])
        self.assertEqual(len(digest), 64)


if __name__ == "__main__":
    unittest.main()
