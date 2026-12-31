#!/usr/bin/env python3
"""Fila de bugs e marca [Opus] do `sk_queue_stories.py`, e papéis por risco/fallback no perfil do run."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_claude_profile
import sk_state
import sk_queue_stories

REPORTS = """# BUG_REPORTS.md

## BUG-012

```yaml
id: BUG-012
status: in_progress
sintoma: |
  Balão nasce fora da tela no iPad.
  Passos: abrir a celebração.
```

---

## BUG-011

```yaml
id: BUG-011
status: resolved
sintoma: Toque engolido no re-target do mapa.
```

## BUG-010

```yaml
id: BUG-010
status: wont_fix
motivo: |
  Decisão do autor.
sintoma: |
  Fonte de sistema nas telas infantis.
```

## BUG-013

```yaml
id: BUG-013
status: in_progress
plataformas: android
sintoma: Botão de voltar ignorado no Android.
```
"""


def resolve(raw):
    with tempfile.NamedTemporaryFile(
        "w", suffix=".md", delete=False, encoding="utf-8"
    ) as fh:
        fh.write(REPORTS)
    args = SimpleNamespace(
        file=fh.name, bugs=raw, phase=None, us=None, from_us=None, to_us=None, spec=None
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        sk_queue_stories.cmd_resolve(args)
    return json.loads(out.getvalue())


class BugQueueTests(unittest.TestCase):
    def test_keeps_given_order_and_reads_status_and_title(self):
        data = resolve("BUG-11, bug-12,BUG-10")
        self.assertEqual(data["scope"]["kind"], "bugs")
        self.assertEqual(
            [b["id"] for b in data["us"]], ["BUG-011", "BUG-012", "BUG-010"]
        )
        by_id = {b["id"]: b for b in data["us"]}
        self.assertEqual(by_id["BUG-012"]["title"], "Balão nasce fora da tela no iPad.")
        self.assertEqual(
            by_id["BUG-011"]["title"], "Toque engolido no re-target do mapa."
        )
        self.assertEqual(
            (by_id["BUG-012"]["done"], by_id["BUG-012"]["open"]), (False, 1)
        )
        self.assertTrue(by_id["BUG-011"]["done"])
        self.assertTrue(by_id["BUG-010"]["done"])

    def test_missing_or_repeated_bug_is_an_error(self):
        for raw in ("BUG-012,BUG-099", "BUG-012,BUG-12", "US-012"):
            with (
                self.subTest(raw=raw),
                self.assertRaises(SystemExit),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                resolve(raw)

    def test_state_queue_marks_closed_bugs_as_merged(self):
        queue = sk_state.queue_from_resolved(resolve("BUG-012,BUG-011"))
        self.assertEqual(
            [(q["id"], q["status"]) for q in queue],
            [("BUG-012", "pending"), ("BUG-011", "merged")],
        )

    def test_init_of_bug_queue_creates_context_and_empty_constraints(self):
        root = Path(tempfile.mkdtemp())
        queue_file = root / "queue.json"
        queue_file.write_text(json.dumps(resolve("BUG-012")), encoding="utf-8")
        args = sk_state.build_parser().parse_args(
            [
                "init",
                "--root",
                str(root),
                "--scope",
                "BUG-012",
                "--kind",
                "bugs",
                "--queue-file",
                str(queue_file),
                "--canonical",
                str(root),
                "--author-confirmation", "Confirmo (teste)", "--orchestrator-session",
                "teste",
                "--effort",
                "high",
            ]
        )
        with contextlib.redirect_stdout(io.StringIO()) as out:
            args.func(args)
        run_dir = Path(out.getvalue().strip())
        state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(
            (state["scope"]["kind"], state["constraints"], state["decisions"]),
            ("bugs", [], []),
        )
        self.assertIn(
            "## Achados rejeitados",
            (run_dir / "CONTEXTO.md").read_text(encoding="utf-8"),
        )


SPEC = """## 15. Estrutura

- [ ] **[Opus]** fora da §16 — US-900

## 16. Fases

- [x] **[Opus]** `RoundManager` como máquina de estados — US-101. *Substituído por #9/US-150.*
- [ ] **13.5 [Opus] Convite de continuação** — US-370 (§5.10.1)
- [ ] **13.6 Entrada pela Montar** — US-371 (§5.9)

## 17. Decisões

- [ ] **[Opus]** depois da §16 — US-901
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


def resolve_phase(phase, bug_reports=True, without=False):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "stories.md").write_text(PHASE_STORIES, encoding="utf-8")
    (tmp / "spec.md").write_text(PHASE_SPEC, encoding="utf-8")
    (tmp / "bugs.md").write_text(REPORTS, encoding="utf-8")
    args = SimpleNamespace(
        file=str(tmp / "stories.md"), bugs=None, phase=phase, us=None, from_us=None,
        to_us=None, spec=str(tmp / "spec.md"),
        bug_reports=str(tmp / "bugs.md") if bug_reports else None,
        without_phase_bugs=without,
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        sk_queue_stories.cmd_resolve(args)
    return json.loads(out.getvalue())


class PhaseBugsTests(unittest.TestCase):
    def test_phase_bugs_join_the_queue_by_default_in_item_order(self):
        data = resolve_phase("13")
        self.assertEqual([u["id"] for u in data["us"]], ["US-130", "BUG-012", "BUG-011"])
        self.assertEqual(data["scope"]["bugs"], ["BUG-012", "BUG-011"])
        by_id = {u["id"]: u for u in data["us"]}
        self.assertEqual((by_id["BUG-012"]["done"], by_id["BUG-011"]["done"]), (False, True))
        self.assertTrue(by_id["BUG-011"]["opus"])
        self.assertFalse(by_id["BUG-012"]["opus"])
        queue = sk_state.queue_from_resolved(data)
        self.assertEqual([q["status"] for q in queue], ["pending", "pending", "merged"])

    def test_phase_prefix_keeps_only_matching_items(self):
        data = resolve_phase("13.2")
        self.assertEqual([u["id"] for u in data["us"]], ["BUG-012"])

    def test_missing_bug_reports_is_an_error_unless_the_author_opted_out(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            resolve_phase("13", bug_reports=False)
        data = resolve_phase("13", bug_reports=False, without=True)
        self.assertEqual([u["id"] for u in data["us"]], ["US-130"])
        self.assertNotIn("bugs", data["scope"])

    def test_phase_bug_ids_ignore_other_phases_blockquotes_and_italic(self):
        self.assertEqual(sk_queue_stories.phase_bug_ids(PHASE_SPEC, "13"), ["BUG-012", "BUG-011"])
        self.assertEqual(sk_queue_stories.phase_bug_ids(PHASE_SPEC, "12"), ["BUG-099"])
        self.assertEqual(sk_queue_stories.phase_bug_ids(PHASE_SPEC, "17"), [])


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

## US-914 — Menção narrativa ao pacote

**Fase 16.14**
**Plataformas:** android

Reusa o pacote marcado **[fundação]**.

## US-909 — Fundação no título **[fundação]**

**Fase 16.9**
**Plataformas:** android

- [ ] critério

## US-910 — Opus no título **[Opus]**

**Fase 16.10**
**Plataformas:** android

- [ ] critério
"""


def resolve_stories(from_us=None, to_us=None, us=None, phase=None):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "stories.md").write_text(PLATFORM_STORIES, encoding="utf-8")
    args = SimpleNamespace(
        file=str(tmp / "stories.md"), bugs=None, phase=phase, us=us,
        from_us=from_us, to_us=to_us, spec=None,
    )
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        sk_queue_stories.cmd_resolve(args)
    return json.loads(out.getvalue())


class PlatformQueueTests(unittest.TestCase):
    def test_reads_ios_android_and_missing_field_defaults_to_ios(self):
        data = resolve_stories(from_us="US-901", to_us="US-903")
        self.assertEqual(
            [(u["id"], u["platform"]) for u in data["us"]],
            [("US-901", "ios"), ("US-902", "android"), ("US-903", "ios")],
        )
        self.assertEqual([u["foundation"] for u in data["us"]], [False, True, False])

    def test_opus_marker_reaches_the_resolved_queue(self):
        data = resolve_stories(us="US-906")
        item = data["us"][0]
        self.assertEqual(
            (item["platform"], item["foundation"], item["opus_marker"]),
            ("android", False, True),
        )

    def test_ambos_of_the_scope_is_refused_with_p5_1_and_not_degraded(self):
        with (
            self.assertRaises(SystemExit),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            resolve_stories(us="US-904")
        message = err.getvalue()
        self.assertIn("ambos", message)
        self.assertIn("P5.1", message)
        self.assertIn("US-904", message)

    def test_ambos_outside_the_scope_does_not_block_the_queue(self):
        data = resolve_stories(phase="16.1")
        self.assertEqual([u["id"] for u in data["us"]], ["US-901"])

    def test_foundation_and_opus_markers_outside_acceptance_lines(self):
        blocks = {b["id"]: b for b in sk_queue_stories.parse_stories(PLATFORM_STORIES)}
        self.assertTrue(blocks["US-902"]["foundation"])
        self.assertFalse(blocks["US-906"]["foundation"])
        self.assertTrue(blocks["US-906"]["opus_marker"])
        self.assertFalse(blocks["US-905"]["foundation"])
        self.assertFalse(blocks["US-905"]["opus_marker"])
        # Marcador na continuação indentada do critério não conta; na prosa depois dos critérios, sim.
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
        self.assertFalse(blocks["US-914"]["foundation"])
        self.assertFalse(blocks["US-914"]["opus_marker"])

    def test_titles_are_metadata_even_with_narrative_words(self):
        blocks = sk_queue_stories.parse_stories("## US-999 — Referência de áudio **[fundação]**\n\n**Plataformas:** android\n- [ ] c\n")
        self.assertTrue(blocks[0]["foundation"])

    def test_fenced_markers_headings_and_platform_fields_are_literal(self):
        for fence in ("```", "~~~", "````"):
            text = ("## US-999 — Rotina\n\n**Plataformas:** android\n" + fence + "markdown\n"
                    "**[fundação]**\n**[Opus]**\n## US-998 — exemplo **[fundação]**\n"
                    "**Plataformas:** ambos\n- [x] exemplo\n" + fence + "\n- [ ] critério real\n")
            with self.subTest(fence=fence):
                blocks = sk_queue_stories.parse_stories(text)
                self.assertEqual(len(blocks), 1)
                self.assertEqual(blocks[0]["platform"], "android")
                self.assertFalse(blocks[0]["foundation"])
                self.assertFalse(blocks[0]["opus_marker"])
                self.assertEqual((blocks[0]["total"], blocks[0]["open"]), (1, 1))

    def test_unknown_platform_and_invalid_values_are_errors(self):
        block = sk_queue_stories.parse_stories("## US-999 — x\n\n**Plataformas:** web\n\n- [ ] c\n")[0]
        with (
            self.assertRaises(SystemExit),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            sk_queue_stories.checked_platform(block)
        self.assertIn("Plataformas inválido", err.getvalue())

    def test_bug_platform_reads_the_yaml_field_and_defaults_to_ios(self):
        data = resolve("BUG-013,BUG-012,BUG-011")
        self.assertEqual(
            [b["platform"] for b in data["us"]], ["android", "ios", "ios"]
        )


class OpusTagTests(unittest.TestCase):
    def test_only_us_cited_in_opus_items_of_section_16_outside_italic_notes(self):
        self.assertEqual(sk_queue_stories.opus_us_ids(SPEC), {"US-101", "US-370"})

    def test_queue_carries_the_opus_flag(self):
        resolved = {
            "us": [
                {"id": "US-370", "opus": True, "open": 1, "total": 1},
                {"id": "US-371", "open": 1, "total": 1},
            ]
        }
        self.assertEqual(
            [q["opus"] for q in sk_state.queue_from_resolved(resolved)], [True, False]
        )


class ReviewerRiskProfileTests(unittest.TestCase):
    def run_dir(self, roles):
        tmp = Path(tempfile.mkdtemp())
        profile = {"harness": "claude", "source": "teste", "roles": roles}
        (tmp / "state.json").write_text(
            json.dumps({"profile": profile}), encoding="utf-8"
        )
        return tmp

    def test_reviewer_risk_uses_its_own_profile_and_the_reviewer_agent(self):
        run = self.run_dir(
            {
                "reviewer": {"model": "claude-sonnet-5-5", "effort": "medium"},
                "reviewer_risk": {"model": "claude-opus-5-5", "effort": "xhigh"},
            }
        )
        self.assertEqual(
            sk_claude_profile.expected_for("reviewer_risk", run),
            {"model": "claude-opus-5-5", "effort": "xhigh", "agent_type": "skipper-revisor"},
        )
        self.assertEqual(
            sk_claude_profile.expected_for("reviewer", run)["effort"], "medium"
        )

    def test_reviewer_risk_absent_from_profile_is_an_error(self):
        run = self.run_dir(
            {"reviewer": {"model": "claude-sonnet-5-5", "effort": "medium"}}
        )
        with self.assertRaises(LookupError):
            sk_claude_profile.expected_for("reviewer_risk", run)

    def test_native_implementer_roles_for_opus_units_and_capacity_fallback(self):
        run = self.run_dir(
            {
                "implementer": {
                    "model": "opencode-go/deepseek-v4.1-flash",
                    "effort": "max",
                    "runner": "opencode",
                },
                "implementer_risk": {"model": "claude-opus-5-5", "effort": "xhigh"},
                "implementer_fallback": {
                    "model": "claude-sonnet-5-5",
                    "effort": "high",
                },
            }
        )
        for role, model, effort in (
            ("implementer_risk", "claude-opus-5-5", "xhigh"),
            ("implementer_fallback", "claude-sonnet-5-5", "high"),
        ):
            with self.subTest(role=role):
                self.assertEqual(
                    sk_claude_profile.expected_for(role, run),
                    {
                        "model": model,
                        "effort": effort,
                        "agent_type": "skipper-implementador",
                    },
                )
        without = self.run_dir(
            {"implementer": {"model": "claude-opus-5-5", "effort": "xhigh"}}
        )
        with self.assertRaises(LookupError):
            sk_claude_profile.expected_for("implementer_fallback", without)

    def test_default_profile_reviews_with_sonnet_and_escalates_to_sol_on_codex(self):
        self.assertEqual(
            sk_claude_profile.expected_for("orchestrator", None)["effort"], "medium"
        )
        self.assertEqual(
            {
                k: sk_claude_profile.expected_for(k, None)["model"]
                for k in ("reviewer", "reviewer_risk")
            },
            {"reviewer": "claude-sonnet-5-5", "reviewer_risk": "gpt-6.2-sol"},
        )
        risk = sk_claude_profile.expected_for("reviewer_risk", None)
        self.assertEqual((risk["effort"], risk["runner"]), ("xhigh", "codex"))


class ArbiterProfileTests(unittest.TestCase):
    def test_default_profile_and_expected_for_arbiter(self):
        self.assertEqual(
            sk_claude_profile.PROFILE["arbiter"],
            {"model": "claude-opus-5-5", "effort": "high", "agent_type": "skipper-arbitro"},
        )
        self.assertEqual(sk_claude_profile.expected_for("arbiter", None)["agent_type"], "skipper-arbitro")
        tmp = Path(tempfile.mkdtemp())
        profile = {"harness": "claude", "roles": {"arbiter": {"model": "claude-sonnet-5-5", "effort": "xhigh"}}}
        (tmp / "state.json").write_text(json.dumps({"profile": profile}), encoding="utf-8")
        self.assertEqual(
            sk_claude_profile.expected_for("arbiter", tmp),
            {"model": "claude-sonnet-5-5", "effort": "xhigh", "agent_type": "skipper-arbitro"},
        )
        (tmp / "state.json").write_text(json.dumps({"profile": None}), encoding="utf-8")
        with self.assertRaises(LookupError):
            sk_claude_profile.expected_for("arbiter", tmp)

    def test_validate_profile_accepts_native_arbiter_and_rejects_runner(self):
        for harness in ("claude", "codex"):
            roles = {
                "orchestrator": {"model": "m", "effort": "e"},
                "implementer": {"model": "m", "effort": "e"},
                "reviewer": {"model": "m", "effort": "e"},
                "arbiter": {"model": "claude-opus-5-5", "effort": "high"},
            }
            sk_state.validate_profile({"harness": harness, "roles": roles})
            roles["arbiter"] = {**roles["arbiter"], "runner": "opencode", "model": "opencode-go/x"}
            if harness == "claude":  # Claude Code aceita o árbitro no OpenCode (2026-12-06).
                sk_state.validate_profile({"harness": harness, "roles": roles})
                continue
            with self.assertRaises(ValueError):
                sk_state.validate_profile({"harness": harness, "roles": roles})
        # No OpenCode o Claude nativo não existe: sem runner é recusado e o runner Claude é o caminho.
        roles = {
            "orchestrator": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "high"},
            "implementer": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"},
            "reviewer": {"model": "opencode-go/glm-5.3-flash", "effort": "max"},
            "arbiter": {"model": "claude-opus-5-5", "effort": "high"},
        }
        with self.assertRaises(ValueError):
            sk_state.validate_profile({"harness": "opencode", "roles": roles})
        roles["arbiter"] = {**roles["arbiter"], "runner": "claude"}
        sk_state.validate_profile({"harness": "opencode", "roles": roles})

    def test_claude_profile_accepts_reviewers_and_arbiter_on_opencode(self):
        """Escolha do autor (2026-12-06): revisor de risco no DeepSeek e árbitro no GLM, pelo OpenCode."""
        roles = {
            "orchestrator": {"model": "claude-opus-5-5", "effort": "medium"},
            "implementer": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max", "runner": "opencode"},
            "implementer_risk": {"model": "gpt-6.2-sol", "effort": "high", "runner": "codex"},
            "reviewer": {"model": "claude-sonnet-5-5", "effort": "high"},
            "reviewer_risk": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max", "runner": "opencode"},
            "arbiter": {"model": "opencode-go/glm-5.3", "effort": "medium", "runner": "opencode"},
            "arbiter_risk": {"model": "opencode-go/glm-5.3", "effort": "high", "runner": "opencode"},
        }
        sk_state.validate_profile({"harness": "claude", "roles": roles})
        tmp = Path(tempfile.mkdtemp())
        (tmp / "state.json").write_text(json.dumps({"profile": {"harness": "claude", "roles": roles}}))
        for role in ("reviewer_risk", "arbiter", "arbiter_risk"):
            self.assertEqual(sk_claude_profile.expected_for(role, tmp)["runner"], "opencode")
        # Implementador de risco e orquestrador continuam fora do OpenCode no Claude Code.
        for role in ("implementer_risk", "orchestrator"):
            bad = {**roles, role: {"model": "opencode-go/x", "effort": "max", "runner": "opencode"}}
            with self.subTest(role=role), self.assertRaises(ValueError):
                sk_state.validate_profile({"harness": "claude", "roles": bad})
        bad = {**roles, "reviewer_risk": {"model": "gpt-6.1-sol", "effort": "xhigh", "runner": "opencode"}}
        with self.assertRaises(ValueError):
            sk_state.validate_profile({"harness": "claude", "roles": bad})

    def test_validate_profile_accepts_the_opencode_risk_matrix(self):
        """Perfil documentado em harness-opencode.md § OpenCode — perfil default."""
        roles = {
            "orchestrator": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "high"},
            "implementer": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"},
            "implementer_risk": {"model": "gemini-helium", "effort": "xhigh", "runner": "antigravity"},
            "implementer_fallback": {"model": "gemini-helium", "effort": "high", "runner": "antigravity"},
            "reviewer": {"model": "gemini-helium", "effort": "high", "runner": "antigravity"},
            "reviewer_risk": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "high"},
            "arbiter": {"model": "claude-sonnet-5-5", "effort": "high", "runner": "claude"},
            "arbiter_risk": {"model": "claude-opus-5-5", "effort": "high", "runner": "claude"},
        }
        sk_state.validate_profile({"harness": "opencode", "orchestrator_scope": "run", "roles": roles})
        # OpenAI continua exigindo runner: codex, e o runner não vale no revisor do OpenCode.
        for role in ("reviewer", "reviewer_risk"):
            with self.subTest(role=role), self.assertRaises(ValueError):
                sk_state.validate_profile(
                    {"harness": "opencode", "roles": {**roles, role: {"model": "gpt-6.1-sol", "effort": "high"}}}
                )

    def test_validate_profile_codex_runner_for_arbiter_on_claude_and_opencode(self):
        def profile(harness, **arbiter):
            roles = {r: {"model": "m", "effort": "e"} for r in ("orchestrator", "implementer", "reviewer")}
            roles["arbiter"] = arbiter
            return {"harness": harness, "roles": roles}

        sol = {"model": "gpt-6.1-sol", "effort": "high", "runner": "codex"}
        sk_state.validate_profile(profile("opencode", **sol))
        # Claude no OpenCode só pelo runner Claude; Sonnet é o default do papel no risco normal.
        claude = {"model": "claude-sonnet-5-5", "effort": "high", "runner": "claude"}
        sk_state.validate_profile(profile("opencode", **claude))
        with self.assertRaises(ValueError):
            sk_state.validate_profile(profile("opencode", model="claude-sonnet-5-5", effort="high"))
        with self.assertRaises(ValueError):
            sk_state.validate_profile(profile("opencode", model="opencode/claude-sonnet-5-5", effort="high"))
        sk_state.validate_profile(profile("claude", **sol))
        with self.assertRaises(ValueError):
            sk_state.validate_profile(profile("codex", **sol))
        for bad in (
            {**sol, "model": "openai/gpt-6.1-sol"},
            {"model": "opencode/claude-sonnet-5-5", "effort": "high", "runner": "opencode"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sk_state.validate_profile(profile("opencode", **bad))
        # No OpenCode o runner Codex vale para arbiter/arbiter_risk, não para revisor.
        base = profile("opencode", **sol)
        sk_state.validate_profile({**base, "roles": {**base["roles"], "arbiter_risk": sol}})
        with self.assertRaises(ValueError):
            sk_state.validate_profile(profile("opencode", **sol) | {"roles": {
                **profile("opencode", **sol)["roles"], "reviewer_risk": sol}})

    def test_arbiter_roles_runner_matrix_by_harness(self):
        def profile(harness, role, spec):
            roles = {
                "orchestrator": {"model": "gemini-helium", "effort": "e"},
                "implementer": {"model": "deepseek-v4.1-flash", "effort": "e"},
                "reviewer": {"model": "glm-5.3", "effort": "e"},
            }
            roles[role] = spec
            return {"harness": harness, "roles": roles}

        all_harnesses = ("claude", "codex", "opencode", "dsh", "muse", "antigravity")
        sol = {"model": "gpt-6.1-sol", "effort": "high", "runner": "codex"}
        claude = {"model": "claude-sonnet-5-5", "effort": "high", "runner": "claude"}
        opencode = {"model": "opencode-go/glm-5.3", "effort": "high", "runner": "opencode"}
        antigravity = {"model": "gemini-4-hydrogen", "effort": "high", "runner": "antigravity"}
        dsh = {"model": "opencode-go/glm-5.3", "effort": "high", "runner": "dsh"}
        muse = {"model": "muse-ember-1.1", "effort": "max", "runner": "muse"}
        valid = (
            (sol, ("claude", "opencode", "dsh", "muse", "antigravity")),
            (claude, ("opencode",)),
            (opencode, ("claude", "dsh", "muse", "antigravity")),
            (antigravity, all_harnesses),
            (dsh, all_harnesses),
        )
        for spec, harnesses in valid:
            for role in ("arbiter", "arbiter_risk"):
                for harness in harnesses:
                    with self.subTest(runner=spec["runner"], role=role, harness=harness):
                        sk_state.validate_profile(profile(harness, role, spec))
        invalid = (
            (sol, "codex"),
            (claude, "claude"),
            (claude, "codex"),
            (claude, "dsh"),
            (opencode, "opencode"),
            (opencode, "codex"),
            *((muse, harness) for harness in all_harnesses),
        )
        for spec, harness in invalid:
            for role in ("arbiter", "arbiter_risk"):
                with self.subTest(runner=spec["runner"], role=role, harness=harness,
                                  invalid=True):
                    with self.assertRaises(ValueError) as caught:
                        sk_state.validate_profile(profile(harness, role, spec))
                    message = str(caught.exception)
                    self.assertIn("runner", message)
                    if spec["runner"] != "muse":
                        self.assertIn("arbiter", message)

    def test_risk_arbiter_codex_runner_on_opencode_harness_message(self):
        sol = {"model": "gpt-6.1-sol", "effort": "high", "runner": "codex"}
        opencode = {r: {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max"}
                    for r in ("orchestrator", "implementer", "reviewer")}
        sk_state.validate_profile(
            {"harness": "opencode", "roles": {**opencode, "arbiter_risk": sol}})
        with self.assertRaises(ValueError) as caught:
            sk_state.validate_profile({"harness": "opencode", "roles": {
                **opencode, "arbiter_risk": {**sol, "model": "openai/gpt-6.1-sol"}}})
        self.assertIn("arbiter/arbiter_risk", str(caught.exception))
        with self.assertRaises(ValueError) as caught:
            sk_state.validate_profile(
                {"harness": "codex", "roles": {**opencode, "arbiter_risk": sol}})
        self.assertIn("arbiter/arbiter_risk", str(caught.exception))


if __name__ == "__main__":
    unittest.main()


class StatusPrTests(unittest.TestCase):
    """BUG-218: o resumo aceita `pr` como número (estado antigo) e como dicionário."""

    def test_status_accepts_integer_and_dict_pr(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "run"
            run.mkdir()
            (run / "state.json").write_text(json.dumps({
                "run_id": "run-teste",
                "status": "completed",
                "scope": {"input": "fase 14"},
                "queue": [
                    {"id": "US-1", "status": "merged", "title": "a", "pr": 569},
                    {"id": "US-2", "status": "merged", "title": "b",
                     "pr": {"number": 570}},
                    {"id": "US-3", "status": "merged", "title": "c", "pr": None},
                ],
            }), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                sk_state.cmd_status(SimpleNamespace(run=str(run)))
            text = out.getvalue()
            self.assertIn("US-1 — merged (PR #569)", text)
            self.assertIn("US-2 — merged (PR #570)", text)
            self.assertIn("US-3 — merged — c", text)
