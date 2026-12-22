try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sk_metrics as m  # noqa: E402

UUID = "01a18735-cd0d-7d72-8cc7-bfb09cfd9775"


def jl(*entries):
    return [json.dumps(e) for e in entries]


def claude_line(mid, ts, inp, out, cr, cw, model="claude-x"):
    return {
        "type": "assistant",
        "timestamp": ts,
        "message": {
            "id": mid,
            "model": model,
            "usage": {
                "input_tokens": inp,
                "output_tokens": out,
                "cache_read_input_tokens": cr,
                "cache_creation_input_tokens": cw,
            },
        },
    }


def oc_step(pid, ts_ms, inp, out, reasoning, cr, cw=0, sid="ses_a"):
    return {
        "type": "step_finish",
        "timestamp": ts_ms,
        "sessionID": sid,
        "part": {
            "id": pid,
            "type": "step-finish",
            "tokens": {"input": inp, "output": out, "reasoning": reasoning, "cache": {"read": cr, "write": cw}},
        },
    }


def codex_count(ts, inp, cached, out, reasoning=0):
    return {
        "timestamp": ts,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {
                "total_token_usage": {
                    "input_tokens": inp,
                    "cached_input_tokens": cached,
                    "cache_write_input_tokens": 0,
                    "output_tokens": out,
                    "reasoning_output_tokens": reasoning,
                }
            },
        },
    }


class ParserTests(unittest.TestCase):
    def test_normalize_role_counts_arbiter_risk_as_arbiter(self):
        for role in ("arbiter", "arbiter_risk", "arbiter_triage", "arbitro", "árbitro", "judge"):
            with self.subTest(role=role):
                self.assertEqual(m.normalize_role(role), "árbitro")
        self.assertEqual(m.normalize_role("reviewer_risk"), "revisor")
        self.assertEqual(m.normalize_role("implementer_risk"), "implementador")

    def test_claude_dedupes_by_message_id_and_skips_synthetic(self):
        lines = jl(
            claude_line("m1", "2026-11-01T10:00:00Z", 2, 10, 100, 5),
            claude_line("m1", "2026-11-01T10:00:01Z", 2, 40, 100, 5),
            claude_line("m2", "2026-11-01T10:05:00Z", 1, 7, 200, 0),
            claude_line("m3", "2026-11-01T10:06:00Z", 9, 9, 9, 9, model="<synthetic>"),
            {"type": "user", "message": {"role": "user"}},
        )
        samples = m.parse_claude_lines(lines + ["lixo"])
        self.assertEqual(len(samples), 2)
        self.assertEqual(m.sum_samples(samples)["output"], 47)
        self.assertEqual(m.sum_samples(samples)["cache_read"], 300)

    def test_opencode_events_sum_reasoning_into_output_and_dedupe(self):
        lines = jl(
            oc_step("p1", 1793147792000, 100, 10, 5, 50),
            oc_step("p1", 1793147792000, 100, 10, 5, 50),
            oc_step("p2", 1793147793000, 20, 3, 0, 70, 4),
            {"type": "text", "part": {"id": "x"}},
        )
        samples = m.parse_opencode_events(lines)
        tokens = m.sum_samples(samples)
        self.assertEqual(len(samples), 2)
        self.assertEqual((tokens["input"], tokens["output"], tokens["cache_read"], tokens["cache_write"]), (120, 18, 120, 4))
        self.assertEqual(tokens["reasoning"], 5)

    def test_opencode_export(self):
        data = {
            "messages": [
                {"type": "user", "id": "u"},
                {
                    "type": "assistant",
                    "id": "a1",
                    "time": {"created": 1794587676960},
                    "model": {"id": "deepseek", "providerID": "opencode-go"},
                    "tokens": {"input": 10, "output": 3, "reasoning": 2, "cache": {"read": 7, "write": 0}},
                },
            ]
        }
        samples = m.parse_opencode_export(data)
        self.assertEqual(m.sum_samples(samples)["output"], 5)
        self.assertEqual(samples[0]["model"], "opencode-go/deepseek")

    def test_codex_rollout_uses_deltas_and_subtracts_cache(self):
        lines = jl(
            codex_count("2026-11-01T10:00:00Z", 1000, 800, 50),
            codex_count("2026-11-01T10:00:01Z", 1000, 800, 50),  # repetido
            codex_count("2026-11-01T10:10:00Z", 3000, 2500, 120),
        )
        samples = m.parse_codex_rollout(lines)
        self.assertEqual(len(samples), 2)
        self.assertEqual([s["input"] for s in samples], [200, 300])
        self.assertEqual(m.sum_samples(samples)["cache_read"], 2500)
        self.assertEqual(m.sum_samples(samples)["output"], 120)

    def test_codex_events_turn_completed(self):
        lines = jl({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 9}})
        tokens = m.sum_samples(m.parse_codex_events(lines))
        self.assertEqual((tokens["input"], tokens["cache_read"], tokens["output"]), (40, 60, 9))

    def test_muse_session_subtracts_cache_and_dedupes(self):
        def frame(ts_us, inp, out, cached, reasoning):
            # Formato real: `usage` no topo do registro (o `record_json` do Muse não traz usage).
            return {
                "recorded_at": ts_us,
                "payload": {"event": {"usage": {
                    "input_tokens": inp, "output_tokens": out,
                    "cached_tokens": cached, "cache_read_tokens": cached,
                    "reasoning_tokens": reasoning,
                }}},
            }

        lines = [
            json.dumps(frame(1796849735000000, 100, 10, 60, 4)),
            json.dumps(frame(1796849735000123, 100, 10, 60, 4)),  # repetição do mesmo passo
            json.dumps(frame(1796849739000000, 200, 30, 150, 0)),
        ]
        samples = m.parse_muse_session(lines)
        tokens = m.sum_samples(samples)
        self.assertEqual(len(samples), 2)
        self.assertEqual((tokens["input"], tokens["output"], tokens["cache_read"], tokens["cache_write"]),
                         (40 + 50, 40, 210, 0))
        self.assertEqual(tokens["reasoning"], 4)

    def test_dsh_session_reads_only_message_usage(self):
        usage = {"inputTokens": 120, "outputTokens": 30, "totalTokens": 200, "cacheReadTokens": 50}
        lines = jl(
            {"type": "session", "seq": 0, "time": 1796849800000, "cwd": "/wt", "createdAt": 1796849800000},
            {"type": "assistant/message", "seq": 19, "time": 1796849842971,
             "data": {"turn": 1, "step": 1, "usage": usage,
                      "stream": [{"chunk": {"usage": usage}}]}},
            {"type": "assistant/message", "seq": 30, "time": 1796849846284,
             "data": {"turn": 1, "step": 2, "usage": {"inputTokens": 10, "outputTokens": 2}}},
        )
        samples = m.parse_dsh_session(lines)
        tokens = m.sum_samples(samples)
        self.assertEqual(len(samples), 2)
        self.assertEqual((tokens["input"], tokens["output"], tokens["cache_read"]), (130, 32, 50))

    def test_pick_session_by_end_and_rejects_far(self):
        from pathlib import Path as P
        near = (P("/a"), 1000.0)
        far = (P("/b"), 1400.0)
        self.assertEqual(m.pick_session([near, far], 1005.0), P("/a"))
        self.assertIsNone(m.pick_session([near], 1000.0 + m.END_SLACK + 1))
        self.assertIsNone(m.pick_session([near], None))

    def test_assign_sessions_never_repeats_a_file(self):
        from pathlib import Path as P
        from unittest import mock
        agents = [
            {"runner": "muse exec", "started_at": "2026-12-09T10:00:00Z", "ended_at": "2026-12-09T10:10:00Z"},
            {"runner": "muse exec", "started_at": "2026-12-09T10:11:00Z", "ended_at": "2026-12-09T10:20:00Z"},
        ]
        start = m.parse_ts("2026-12-09T10:00:00Z")
        candidates = [(P("/s1"), start + 610), (P("/s2"), start + 1210)]
        with mock.patch.object(m, "find_muse_sessions", return_value=candidates):
            assigned = m.assign_sessions(agents, "/wt", run_dir="/run")
        self.assertEqual([assigned[0][1], assigned[1][1]], [P("/s1"), P("/s2")])

    def test_muse_schema_b_prefers_non_cached_input(self):
        lines = [
            json.dumps({"recorded_at": 1796849735000000,
                        "payload": {"event": {"usage": {
                            "cached_input_tokens": 90, "non_cached_input_tokens": 10,
                            "total_tokens": 120, "output_tokens": 20}}}}),
        ]
        samples = m.parse_muse_session(lines)
        self.assertEqual(len(samples), 1)
        tokens = m.sum_samples(samples)
        self.assertEqual((tokens["input"], tokens["cache_read"], tokens["output"]), (10, 90, 20))

    def test_assign_sessions_rejects_session_ended_before_start(self):
        from pathlib import Path as P
        from unittest import mock
        start = m.parse_ts("2026-12-09T10:00:00Z")
        anchor = start + 300  # agente curto: a candidata "velha" fica DENTRO de END_SLACK
        agent = [{"runner": "muse exec", "started_at": "2026-12-09T10:00:00Z",
                  "ended_at": "2026-12-09T10:05:00Z"}]
        old_session = [(P("/velha"), start - m.START_SLACK - 30)]  # 150 s antes do início, 450 da âncora
        self.assertLess(abs(old_session[0][1] - anchor), m.END_SLACK)
        with mock.patch.object(m, "find_muse_sessions", return_value=old_session):
            self.assertEqual(m.assign_sessions(agent, "/wt", run_dir="/run"), {})
        inside = [(P("/dentro"), start + 60)]
        with mock.patch.object(m, "find_muse_sessions", return_value=inside):
            self.assertEqual(m.assign_sessions(agent, "/wt", run_dir="/run")[0][1], P("/dentro"))

    def test_pick_session_tie_is_unassigned(self):
        from pathlib import Path as P
        self.assertIsNone(m.pick_session([(P("/a"), 1000.0), (P("/b"), 1002.0)], 1001.0))

    def test_assign_sessions_without_muse_index_does_not_crash(self):
        import tempfile
        from pathlib import Path as P
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            home = P(tmp) / "muse-sem-indice"
            home.mkdir()
            # sem `session-index.db`: o caminho real devolve lista vazia, nunca `None`
            self.assertEqual(m.find_muse_sessions("/wt", home), [])
            agents = [{"runner": "muse exec", "started_at": "2026-12-09T10:00:00Z",
                       "ended_at": "2026-12-09T10:10:00Z"}]
            with mock.patch.object(m, "muse_home", return_value=home):
                self.assertEqual(m.assign_sessions(agents, "/wt", run_dir="/run"), {})

    def test_dsh_skips_corrupt_candidate(self):
        import tempfile
        from pathlib import Path as P
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            root = P(tmp).resolve()
            worktree = root / "BUG-1"
            worktree.mkdir()
            bad = root / "sessions" / "--tmp-BUG-1--" / "session-a" / "session.v4.jsonl.zstd"
            good = root / "sessions" / "--tmp-BUG-1--" / "session-b" / "session.v4.jsonl.zstd"
            for path in (bad, good):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x", encoding="utf-8")
            with mock.patch.object(m, "dsh_session_files", return_value=[bad, good]):
                with mock.patch.object(m, "read_first_line",
                                       side_effect=[m.MetricsError("corrompido"),
                                                    json.dumps({"cwd": str(worktree)})]):
                    picked = m.find_dsh_sessions(str(worktree))
        self.assertEqual([path for path, _ in picked], [good])

    def test_read_first_line_on_corrupt_zstd_raises_metrics_error(self):
        import tempfile
        from pathlib import Path as P
        with tempfile.TemporaryDirectory() as tmp:
            path = P(tmp) / "session.v4.jsonl.zstd"
            path.write_bytes(b"isto nao e zstd")
            with self.assertRaises(m.MetricsError):
                m.read_first_line(path)

    def test_slice_by_interval(self):
        samples = m.parse_claude_lines(
            jl(
                claude_line("a", "2026-11-01T10:00:00Z", 1, 1, 0, 0),
                claude_line("b", "2026-11-01T11:00:00Z", 1, 2, 0, 0),
                claude_line("c", "2026-11-01T12:00:00Z", 1, 4, 0, 0),
            )
        )
        kept, undated = m.slice_samples(samples, m.parse_ts("2026-11-01T10:30:00Z"), m.parse_ts("2026-11-01T11:30:00Z"))
        self.assertEqual((m.sum_samples(kept)["output"], undated), (2, 0))

    def test_findings_count(self):
        counted = m.count_findings(
            [
                {"severity": "major", "verdict": "aceito"},
                {"severity": "major", "verdict": "rejeitado"},
                {"severity": "minor", "verdict": "aceito"},
                {"verdict": "parcial"},
            ]
        )
        self.assertEqual(counted["major"], {"aceito": 1, "rejeitado": 1, "outro": 0})
        self.assertEqual(counted["desconhecida"]["outro"], 1)

    def test_run_log_day_rollover(self):
        text = "- [23:59:00] [us-1] a\n- [00:10:00] [us-1] b\n"
        events = m.parse_run_log(text, "2026-11-01T23:00:00+00:00")
        self.assertEqual(m.iso(events[1][0]), "2026-11-02T00:10:00Z")


class RunFixture(unittest.TestCase):
    """Run sintético Claude: orquestrador (transcrição por host id), revisor Claude e implementador OpenCode."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.run = root / "run-1"
        (self.run / "evidence").mkdir(parents=True)
        self.projects = root / "projects"
        project = self.projects / "-cwd-x"
        (project / "sess-1" / "subagents").mkdir(parents=True)
        orch = [
            claude_line("o1", "2026-11-01T09:00:00Z", 1, 100, 1000, 10),  # antes da unidade
            claude_line("o2", "2026-11-01T10:05:00Z", 1, 20, 2000, 0),
            claude_line("o3", "2026-11-01T10:50:00Z", 1, 30, 3000, 0),
            claude_line("o4", "2026-11-01T13:00:00Z", 1, 500, 5000, 0),  # depois
        ]
        orch[1]["note"] = "local_hostid"
        (project / "aaaaaaaa-0000-0000-0000-000000000000.jsonl").write_text(
            "\n".join(jl(*orch)) + "\nlocal_hostid\n", encoding="utf-8"
        )
        (project / "sess-1" / "subagents" / "agent-abcd1234ef567890.jsonl").write_text(
            "\n".join(jl(claude_line("r1", "2026-11-01T10:30:00Z", 3, 60, 900, 40))), encoding="utf-8"
        )
        (self.run / "evidence" / "implementer-US-1-1.events.jsonl").write_text(
            "\n".join(jl(oc_step("p1", 1793527500000, 100, 10, 0, 50), oc_step("p2", 1793527700000, 10, 1, 0, 5))),
            encoding="utf-8",
        )
        state = {
            "run_id": "run-1",
            "created_at": "2026-11-01T10:00:00+00:00",
            "status": "completed",
            "orchestrator": {"harness": "claude", "session_id": "local_hostid", "model": "claude-opus", "cwd": "/cwd/x"},
            "queue": [
                {
                    "id": "US-1",
                    "title": "um",
                    "status": "merged",
                    "pr": {"number": 77, "state": "MERGED", "merged_at": "2026-11-01T10:55:00Z"},
                    "rounds": {"review": 1, "fix": 0},
                    "findings": [
                        {"round": 1, "severity": "major", "verdict": "aceito"},
                        {"round": 1, "severity": "minor", "verdict": "rejeitado"},
                    ],
                    "agents": [
                        {"role": "coder", "runner": "opencode", "session": "ses_a", "started_at": "2026-11-01T10:00:00Z", "ended_at": "2026-11-01T10:20:00Z"},
                        {"role": "reviewer", "session": "abcd1234ef567890", "started_at": "2026-11-01T10:25:00Z"},
                        {"role": "reviewer", "session": "ses_missing", "started_at": "2026-11-01T10:40:00Z"},
                    ],
                }
            ],
        }
        (self.run / "state.json").write_text(json.dumps(state), encoding="utf-8")
        (self.run / "RUN_LOG.md").write_text(
            "# x\n\n## Log\n- [10:00:10] [us-1] inicio\n- [10:56:00] [us-1] fim\n- [12:00:00] [done] fora\n", encoding="utf-8"
        )

    def sources(self):
        return m.Sources(self.run, projects=self.projects, codex=Path(self.tmp.name) / "nocodex", opencode_export=None)

    def test_collect_unit(self):
        data = m.collect_unit(self.run, "US-1", sources=self.sources())
        by = {a["papel"]: a for a in data["agents"] if a["session"] != "ses_missing"}
        self.assertEqual(by["orquestrador"]["tokens"]["output"], 50)  # só o→ 10:00–10:56
        self.assertEqual(by["orquestrador"]["turns"], 2)
        self.assertEqual(by["implementador"]["tokens"]["output"], 11)
        self.assertEqual(by["implementador"]["tokens"]["cache_read"], 55)
        reviewer = [a for a in data["agents"] if a["session"] == "abcd1234ef567890"][0]
        self.assertEqual(reviewer["tokens"]["cache_write"], 40)
        self.assertEqual(data["rounds"], {"review": 1, "fix": 0})
        self.assertEqual(data["findings"]["by_severity"]["major"]["aceito"], 1)
        self.assertEqual(data["wall_seconds"], 3360)

    def test_arbiter_risk_profile_role_is_counted_as_arbiter(self):
        state = json.loads((self.run / "state.json").read_text())
        state["queue"][0]["agents"].append({
            "role": "arbiter", "profile_role": "arbiter_risk",
            "session": "ses_missing", "started_at": "2026-11-01T10:00:00Z",
        })
        (self.run / "state.json").write_text(json.dumps(state))
        data = m.collect_unit(self.run, "US-1", sources=self.sources())
        entry = [a for a in data["agents"] if a.get("profile_role") == "arbiter_risk"][0]
        self.assertEqual(entry["papel"], "árbitro")
        self.assertIn("árbitro", data["by_role"])

    def test_external_codex_arbiter_falls_in_arbiter_role_with_rollout_tokens(self):
        home = Path(self.tmp.name) / "codex"
        day = home / "sessions" / "2026" / "11" / "01"
        day.mkdir(parents=True)
        (day / f"rollout-2026-11-01T10-30-00-{UUID}.jsonl").write_text(
            "\n".join(jl(codex_count("2026-11-01T10:31:00Z", 1000, 800, 50),
                         codex_count("2026-11-01T10:32:00Z", 3000, 2500, 120))), encoding="utf-8")
        state = json.loads((self.run / "state.json").read_text())
        state["queue"][0]["agents"] = [{
            "role": "arbiter", "runner": "codex", "session": UUID, "call": "triagem-r1",
            "model": "gpt-6.1-sol", "effort": "high", "started_at": "2026-11-01T10:30:00Z"}]
        (self.run / "state.json").write_text(json.dumps(state))
        sources = m.Sources(self.run, projects=self.projects, codex=home, opencode_export=None)
        data = m.collect_unit(self.run, "US-1", sources=sources)
        arbiter = [a for a in data["agents"] if a["role"] == "arbiter"][0]
        self.assertEqual((arbiter["papel"], arbiter["runner"]), ("árbitro", "codex"))
        self.assertEqual((arbiter["tokens"]["output"], arbiter["tokens"]["cache_read"]), (120, 2500))
        self.assertEqual(data["by_role"]["árbitro"]["tokens"]["output"], 120)

    def test_missing_source_is_null_with_warning(self):
        data = m.collect_unit(self.run, "US-1", sources=self.sources())
        missing = [a for a in data["agents"] if a["session"] == "ses_missing"][0]
        self.assertIsNone(missing["tokens"])
        self.assertTrue(any("coder[0]" not in w and "reviewer[2]" in w for w in data["warnings"]))
        # o papel revisor soma só o medido e fica marcado como incompleto
        self.assertFalse(data["by_role"]["revisor"]["complete"])
        self.assertEqual(data["by_role"]["revisor"]["tokens"]["output"], 60)

    def test_since_until_override(self):
        data = m.collect_unit(
            self.run, "US-1", since="2026-11-01T08:00:00Z", until="2026-11-01T09:30:00Z", sources=self.sources()
        )
        orch = data["agents"][0]
        self.assertEqual(orch["tokens"]["output"], 100)

    def test_orchestrator_unlocated_is_null(self):
        empty = m.Sources(self.run, projects=Path(self.tmp.name) / "vazio", opencode_export=None)
        data = m.collect_unit(self.run, "US-1", sources=empty)
        self.assertIsNone(data["agents"][0]["tokens"])
        self.assertIsNone(data["by_role"]["orquestrador"]["tokens"])

    def test_shared_session_is_split_by_start(self):
        state = json.loads((self.run / "state.json").read_text())
        state["queue"][0]["agents"] = [
            {"role": "coder", "runner": "opencode", "session": "ses_a", "started_at": "2026-11-01T10:00:00Z"},
            {"role": "fixer", "runner": "opencode", "session": "ses_a", "started_at": "2026-11-01T10:05:30Z"},
        ]
        (self.run / "state.json").write_text(json.dumps(state))
        data = m.collect_unit(self.run, "US-1", sources=self.sources())
        coder, fixer = data["agents"][1], data["agents"][2]
        self.assertEqual((coder["tokens"]["output"], fixer["tokens"]["output"]), (10, 1))

    def test_write_only_touches_metrics(self):
        before = (self.run / "state.json").read_text()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            m.main(["collect", "--run", str(self.run), "--unit", "US-1", "--write", "--no-opencode-export"])
        self.assertTrue((self.run / "metrics" / "US-1.json").is_file())
        self.assertEqual((self.run / "state.json").read_text(), before)
        self.assertEqual(json.loads(buffer.getvalue())["unit"], "US-1")

    def test_report_uses_written_and_computes_missing(self):
        state = json.loads((self.run / "state.json").read_text())
        second = json.loads(json.dumps(state["queue"][0]))
        second.update(id="US-2", agents=[], findings=[], pr=None, status="pending")
        state["queue"].append(second)
        (self.run / "state.json").write_text(json.dumps(state))
        m.write_metrics(self.run, m.collect_unit(self.run, "US-1", sources=self.sources()))
        report = m.build_report(self.run, self.sources())
        self.assertEqual(report["computed_on_the_fly"], ["US-2"])
        self.assertEqual(report["findings"]["major"]["aceito"], 1)
        md = m.render_markdown(report)
        self.assertIn("| US-1 |", md)
        self.assertIn("**Total**", md)
        self.assertIn("% do total", md)
        self.assertEqual(round(sum(s["total_pct"] for s in report["shares"].values() if s["total_pct"] is not None)), 100)


class S6aReviewMetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.projects = self.root / "projects"
        self.codex = self.root / "codex"
        self.projects.mkdir()
        self.codex.mkdir()

    def run_with_agent(self, agent):
        run = self.root / "run"
        run.mkdir(exist_ok=True)
        state = {
            "run_id": "metrics-review",
            "created_at": "2026-11-01T09:00:00+00:00",
            "status": "completed",
            "orchestrator": {"harness": "claude", "session_id": "local_hostid", "model": "x"},
            "queue": [{
                "id": "US-1", "title": "x", "status": "merged",
                "agents": [{"started_at": "2026-11-01T10:00:00Z",
                            "ended_at": "2026-11-01T10:20:00Z", **agent}],
            }],
        }
        (run / "state.json").write_text(json.dumps(state), encoding="utf-8")
        (run / "RUN_LOG.md").write_text("# run\n\n## Log\n", encoding="utf-8")
        return run

    def test_transcript_without_origin_is_null_and_never_codex(self):
        session = "55555555-5555-5555-5555-555555555555"
        unknown = self.root / "sem-origem.bin"
        agent = {"role": "reviewer", "session": session,
                 "verification": {"transcript": str(unknown)}}
        run = self.run_with_agent(agent)
        sources = m.Sources(run, projects=self.projects, codex=self.codex,
                            opencode_export=None)
        with mock.patch.dict(os.environ, {"MUSE_HOME": str(self.root / "muse-empty")}):
            data = m.collect_unit(run, "US-1", sources=sources)
        entry = data["agents"][1]
        self.assertIsNone(entry["tokens"])
        self.assertIsNone(entry["source"])
        self.assertTrue(any("desconhecido" in w for w in data["warnings"]))
        self.assertIsNone(m.session_kind(session, str(unknown)))

    def test_multiple_claude_transcripts_are_ambiguous_null_with_warning(self):
        session = "66666666-6666-6666-6666-666666666666"
        for index, folder in enumerate(("-cwd-a", "-cwd-b")):
            path = self.projects / folder / f"{session}.jsonl"
            path.parent.mkdir(parents=True)
            path.write_text(
                "\n".join(jl(claude_line(f"m{index}", "2026-11-01T10:05:00Z", 1, 5, 0, 0))),
                encoding="utf-8",
            )
        self.assertIsNone(m.find_claude_transcript(session, self.projects))
        run = self.run_with_agent({"role": "reviewer", "session": session})
        sources = m.Sources(run, projects=self.projects, codex=self.codex,
                            opencode_export=None)
        with mock.patch.dict(os.environ, {"MUSE_HOME": str(self.root / "muse-empty")}):
            data = m.collect_unit(run, "US-1", sources=sources)
        entry = data["agents"][1]
        self.assertIsNone(entry["tokens"])
        self.assertIsNone(entry["source"])
        self.assertTrue(any("ambígua" in w for w in data["warnings"]))


class F6MetricsTests(unittest.TestCase):
    """F6: rodadas reais, DSH `session-<uuid>` e revisor Claude nativo."""

    DSH_SID = "session-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.projects = self.root / "projects"
        self.codex = self.root / "codex"
        self.projects.mkdir()
        self.codex.mkdir()

    def make_run(self, state, evidence=None, run_log="# run\n\n## Log\n"):
        run = self.root / "run"
        run.mkdir(exist_ok=True)
        (run / "evidence").mkdir(exist_ok=True)
        (run / "state.json").write_text(json.dumps(state), encoding="utf-8")
        (run / "RUN_LOG.md").write_text(run_log, encoding="utf-8")
        for name, content in (evidence or {}).items():
            path = run / "evidence" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return run

    def sources(self, run):
        return m.Sources(run, projects=self.projects, codex=self.codex, opencode_export=None)

    def copy_fixture(self):
        fixture = Path(__file__).resolve().parent / "fixtures" / "metrics" / "android_run"
        run = self.root / "fixture-run"
        replacements = {"__RUN__": str(run)}
        for path in sorted(fixture.rglob("*")):
            if not path.is_file():
                continue
            dest = run / path.relative_to(fixture)
            dest.parent.mkdir(parents=True, exist_ok=True)
            text = path.read_text(encoding="utf-8")
            for old, new in replacements.items():
                text = text.replace(old, new)
            dest.write_text(text, encoding="utf-8")
        return run

    def test_unit_rounds_from_state_and_legacy(self):
        state = {
            "reviews": {
                "US-1": {"cycles": [{"legacy_rounds": 1, "rounds": [
                    {"round": 2, "status": "completed", "result": "changes"},
                    {"round": 3, "status": "cancelled"},
                ]}]},
                "US-1#etapa": {"cycles": [{"legacy_rounds": 0, "rounds": [
                    {"round": 1, "status": "completed", "result": "approved"},
                    {"round": 2, "status": "reserved"},
                ]}]},
            }
        }
        item = {
            "id": "US-1",
            "rounds": {"review": 0, "fix": 0},
            "delivery": {"correction_round": 2, "reviews": [
                {"id": "r1", "status": "completed", "verdict": "MUDANÇAS NECESSÁRIAS"},
                {"id": "r2", "status": "completed", "verdict": "APROVAR", "correction_round": 2},
                {"id": "r3", "status": "cancelled"},
            ]},
        }
        self.assertEqual(m.unit_rounds(state, item), {"review": 5, "fix": 2})
        legacy = {"review": 2, "fix": 1}
        self.assertEqual(m.unit_rounds({}, {"id": "US-1", "rounds": legacy}),
                         {"review": 2, "fix": 1})
        plan_item = {
            "id": "BUG-1",
            "rounds": {"review": 0, "fix": 0},
            "execution_plan": {"steps": [
                {"rounds": {"review": 0, "fix": 1}},
                {"rounds": {"review": 0, "fix": 0}},
            ]},
        }
        self.assertEqual(m.unit_rounds({}, plan_item), {"review": 0, "fix": 1})

    def test_android_approved_first_try_has_zero_corrections(self):
        item = {
            "id": "US-1",
            "platform": "android",
            "rounds": {"review": 0, "fix": 0},
            "delivery": {"correction_round": 1, "reviews": [
                {"id": "r1", "status": "completed", "verdict": "APROVAR"},
            ]},
        }
        self.assertEqual(m.unit_rounds({}, item), {"review": 1, "fix": 0})

    def test_unit_rounds_invalid_old_data_is_none_and_unapproved_needs_correction(self):
        self.assertEqual(m.unit_rounds({}, {"id": "US-1"}), {"review": None, "fix": None})
        self.assertEqual(
            m.unit_rounds({}, {"id": "US-1", "rounds": {"review": "x", "fix": False}}),
            {"review": None, "fix": None},
        )
        lone_final = {
            "id": "US-1",
            "delivery": {"correction_round": 3, "reviews": [
                {"id": "r1", "status": "completed", "verdict": "MUDANÇAS NECESSÁRIAS",
                 "correction_round": 3},
            ]},
        }
        self.assertEqual(m.unit_rounds({}, lone_final), {"review": 1, "fix": 0})
        lone_regular = {
            "reviews": {"US-1": {"cycles": [{"rounds": [
                {"round": 1, "status": "completed", "result": "changes"},
            ]}]}}
        }
        self.assertEqual(m.unit_rounds(lone_regular, {"id": "US-1"}), {"review": 1, "fix": 0})

    def test_dsh_events_parse_step_end_and_dedupe(self):
        usage = {"inputTokens": 100, "outputTokens": 20, "cacheReadTokens": 300,
                 "cacheWriteTokens": 5, "totalTokens": 420}
        lines = jl(
            {"type": "session", "sessionId": self.DSH_SID, "cwd": "/demo"},
            {"type": "status", "phase": "step_end", "turn": 1, "step": 1, "usage": usage},
            {"type": "status", "phase": "step_end", "turn": 1, "step": 1, "usage": usage},
            {"type": "status", "phase": "step_end", "turn": 1, "step": 2,
             "usage": {"inputTokens": 7, "outputTokens": 3, "cacheReadTokens": 10}},
            {"type": "status", "phase": "step_start", "turn": 1, "step": 3},
        )
        samples = m.parse_dsh_events(lines)
        tokens = m.sum_samples(samples)
        self.assertEqual(len(samples), 2)
        self.assertEqual((tokens["input"], tokens["output"], tokens["cache_read"],
                          tokens["cache_write"], tokens["reasoning"]),
                         (107, 23, 310, 5, None))

    def test_dsh_session_kind_and_evidence_origin(self):
        self.assertEqual(m.session_kind(self.DSH_SID), "dsh")
        path = self.root / "dsh-impl.jsonl"
        path.write_text("\n".join(jl(
            {"type": "session", "sessionId": self.DSH_SID, "cwd": "/demo"},
            {"type": "status", "phase": "step_end", "usage": {"inputTokens": 1, "outputTokens": 1}},
        )), encoding="utf-8")
        self.assertEqual(m.origin_kind(path), "dsh")
        self.assertEqual(m.session_kind("lixo", str(path)), "dsh")

    def test_dsh_session_sums_all_executions_from_evidence(self):
        run = self.make_run(self._state_with_coder(self.DSH_SID), evidence={
            "dsh-impl.jsonl": "\n".join(jl(
                {"type": "session", "sessionId": self.DSH_SID, "cwd": "/demo"},
                {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
                 "usage": {"inputTokens": 100, "outputTokens": 20, "cacheReadTokens": 1000}},
                {"type": "status", "phase": "step_end", "turn": 1, "step": 2,
                 "usage": {"inputTokens": 50, "outputTokens": 10, "cacheReadTokens": 500}},
            )),
            "dsh-fix-1.jsonl": "\n".join(jl(
                {"type": "session", "sessionId": self.DSH_SID, "cwd": "/demo"},
                {"type": "status", "phase": "step_end", "turn": 2, "step": 1,
                 "usage": {"inputTokens": 30, "outputTokens": 5, "cacheReadTokens": 300}},
            )),
            "dsh-other.jsonl": "\n".join(jl(
                {"type": "session", "sessionId": "session-00000000-0000-0000-0000-000000000000",
                 "cwd": "/demo"},
                {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
                 "usage": {"inputTokens": 999, "outputTokens": 999, "cacheReadTokens": 999}},
            )),
        })
        data = m.collect_unit(run, "US-1", sources=self.sources(run))
        coder = data["agents"][1]
        # a janela do agente é só a última correção; a sessão soma implementação + correções
        self.assertEqual((coder["tokens"]["input"], coder["tokens"]["output"],
                          coder["tokens"]["cache_read"]), (180, 35, 1800))
        self.assertEqual(coder["turns"], 3)
        self.assertTrue(coder["source"].startswith("evidence/dsh-"))
        self.assertTrue(coder["source"].endswith("+1"))

    def test_dsh_session_falls_back_to_dsh_home_and_warns_when_missing(self):
        run = self.make_run(self._state_with_coder(self.DSH_SID))
        home = self.root / "dsh-home"
        log = (home / "sessions" / "--demo--" / self.DSH_SID / "session.v4.jsonl.zstd")
        log.parent.mkdir(parents=True)
        log.write_bytes(b"x")
        lines = jl(
            {"type": "session", "id": self.DSH_SID, "cwd": "/demo"},
            {"type": "assistant/message", "seq": 1, "time": 1797694041425,
             "data": {"turn": 1, "step": 1,
                      "usage": {"inputTokens": 40, "outputTokens": 7, "cacheReadTokens": 80}}},
        )
        with mock.patch.dict(os.environ, {"DSH_HOME": str(home)}), \
                mock.patch.object(m, "read_compressed_lines", return_value=lines):
            data = m.collect_unit(run, "US-1", sources=self.sources(run))
        coder = data["agents"][1]
        self.assertEqual(coder["tokens"]["input"], 40)
        self.assertEqual(coder["source"], "dsh session log")

        log.unlink()
        with mock.patch.dict(os.environ, {"DSH_HOME": str(home)}):
            missing = m.collect_unit(run, "US-1", sources=m.Sources(
                run, projects=self.projects, codex=self.codex, opencode_export=None))
        self.assertIsNone(missing["agents"][1]["tokens"])
        self.assertTrue(any("DSH" in w for w in missing["warnings"]))

    def test_dsh_duplicate_session_entries_do_not_double_count(self):
        state = self._state_with_coder(self.DSH_SID)
        state["queue"][0]["agents"].append({
            "role": "coder", "runner": "dsh", "session": self.DSH_SID,
            "started_at": "2026-12-19T16:00:00-03:00",
            "ended_at": "2026-12-19T16:10:00-03:00",
        })
        evidence = {"dsh-impl.jsonl": "\n".join(jl(
            {"type": "session", "sessionId": self.DSH_SID, "cwd": "/demo"},
            {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
             "usage": {"inputTokens": 10, "outputTokens": 2, "cacheReadTokens": 30}},
        ))}
        run = self.make_run(state, evidence=evidence)
        data = m.collect_unit(run, "US-1", sources=self.sources(run))
        first, second = data["agents"][1], data["agents"][2]
        self.assertEqual(first["tokens"]["input"], 10)
        self.assertIsNone(second["tokens"])
        self.assertTrue(any("sessão compartilhada" in w for w in data["warnings"]))
        self.assertEqual(data["by_role"]["implementador"]["tokens"]["input"], 10)

    def test_dsh_evidence_counts_restarted_turns_across_files_and_dedupes_within_file(self):
        usage = {"inputTokens": 10, "outputTokens": 2, "cacheReadTokens": 30}
        run = self.make_run(self._state_with_coder(self.DSH_SID), evidence={
            "dsh-impl.jsonl": "\n".join(jl(
                {"type": "session", "sessionId": self.DSH_SID, "cwd": "/demo"},
                {"type": "status", "phase": "step_end", "turn": 1, "step": 1, "usage": usage},
                {"type": "status", "phase": "step_end", "turn": 1, "step": 1, "usage": usage},
            )),
            "dsh-fix-1.jsonl": "\n".join(jl(
                {"type": "session", "sessionId": self.DSH_SID, "cwd": "/demo"},
                {"type": "status", "phase": "step_end", "turn": 1, "step": 1, "usage": usage},
            )),
        })
        data = m.collect_unit(run, "US-1", sources=self.sources(run))
        coder = data["agents"][1]
        self.assertEqual((coder["tokens"]["input"], coder["tokens"]["output"],
                          coder["tokens"]["cache_read"], coder["turns"]),
                         (20, 4, 60, 2))

    def test_find_dsh_evidence_files_accepts_id_and_late_session_event(self):
        run = self.root / "late-run"
        evidence = run / "evidence"
        evidence.mkdir(parents=True)
        late = evidence / "late.jsonl"
        padding = [{"type": "status", "phase": "step_start", "turn": 1, "step": i}
                   for i in range(12)]
        late.write_text("\n".join(jl(
            *padding,
            {"type": "session", "id": self.DSH_SID, "cwd": "/demo"},
            {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
             "usage": {"inputTokens": 1, "outputTokens": 1}},
        )), encoding="utf-8")
        early = evidence / "early.jsonl"
        early.write_text("\n".join(jl(
            {"type": "session", "sessionId": self.DSH_SID, "cwd": "/demo"},
            {"type": "status", "phase": "step_end", "turn": 1, "step": 1,
             "usage": {"inputTokens": 1, "outputTokens": 1}},
        )), encoding="utf-8")
        other = evidence / "other.jsonl"
        other.write_text(json.dumps({"type": "session", "sessionId": "session-00000000-0000-0000-0000-000000000000"}) + "\n",
                         encoding="utf-8")
        self.assertEqual(m.find_dsh_evidence_files(self.DSH_SID, run), [early, late])
        self.assertEqual(m.origin_kind(late), "dsh")

    def test_derived_review_agents_synthesizes_only_missing_rounds(self):
        state = {
            "reviews": {"US-1": {"cycles": [{"rounds": [
                {"round": 1, "status": "completed", "reviewer_id": "rev-r1", "result": "changes"},
                {"round": 2, "status": "completed", "reviewer_id": "rev-r2", "result": "approved"},
            ]}]}},
            "queue": [{
                "id": "US-1",
                "agents": [
                    {"role": "coder", "runner": "codex"},
                    {"role": "reviewer", "call": "rev-r1"},
                    {"role": "reviewer", "call": "final-2"},
                ],
                "delivery": {"reviews": [
                    {"id": "final-1", "status": "completed", "verdict": "APROVAR"},
                    {"id": "final-2", "status": "completed", "verdict": "APROVAR"},
                ]},
            }],
        }
        item = state["queue"][0]
        derived = m.derived_review_agents(state, item, self.root)
        self.assertEqual([agent["call"] for agent in derived], ["rev-r2", "final-1"])
        self.assertEqual(len(item["agents"]), 3)
        # correspondência por review_round também evita duplicar a rodada registrada
        item2 = {
            "id": "US-1",
            "agents": [{"role": "reviewer", "review_round": 1}],
            "delivery": {"reviews": [
                {"id": "final-1", "status": "completed", "verdict": "APROVAR"},
            ]},
        }
        derived2 = m.derived_review_agents(state, item2, self.root)
        self.assertEqual([agent["call"] for agent in derived2], ["rev-r2", "final-1"])

    def test_fixture_android_run_counts_rounds_dsh_and_native_reviewer(self):
        run = self.copy_fixture()
        data = m.collect_unit(run, "US-900", sources=self.sources(run))
        self.assertEqual(data["rounds"], {"review": 5, "fix": 3})
        by_role = data["by_role"]
        self.assertEqual((by_role["implementador"]["tokens"]["input"],
                          by_role["implementador"]["tokens"]["output"],
                          by_role["implementador"]["tokens"]["cache_read"],
                          by_role["implementador"]["tokens"]["cache_write"],
                          by_role["implementador"]["turns"]),
                         (200, 39, 2000, 7, 4))
        reviewer = by_role["revisor"]
        self.assertFalse(reviewer["complete"])  # três rodadas sem transcrição: n/d com aviso
        self.assertEqual((reviewer["tokens"]["input"], reviewer["tokens"]["output"],
                          reviewer["tokens"]["cache_read"], reviewer["tokens"]["cache_write"],
                          reviewer["turns"]),
                         (17, 34, 170, 8, 3))
        missing = [w for w in data["warnings"]
                   if "transcrição do revisor indisponível" in w]
        self.assertEqual(len(missing), 3)
        self.assertTrue(any("revnative1" in w for w in missing))
        # métricas antigas (schema 1) não seguram o report: recalcula sem gravar no run
        metrics_file = run / "metrics" / "US-900.json"
        metrics_file.parent.mkdir()
        metrics_file.write_text(json.dumps({
            "schema": 1, "unit": "US-900", "rounds": {"review": 0, "fix": 0},
            "by_role": {"implementador": {"tokens": None, "turns": None, "agents": 1,
                                           "complete": False}},
        }), encoding="utf-8")
        report = m.build_report(run, self.sources(run))
        self.assertEqual(report["computed_on_the_fly"], ["US-900"])
        self.assertEqual(report["units"][0]["rounds"], {"review": 5, "fix": 3})
        md = m.render_markdown(report)
        self.assertIn("| US-900 | merged | 5/3 |", md)
        self.assertIn("Revisor", md)
        summary = m.summarize_root(self.root)
        self.assertEqual(summary["avg_review_rounds"], 5)
        self.assertEqual(summary["avg_fix_rounds"], 3)

    def test_claude_reviewer_runner_variants_and_transcript_only(self):
        transcript = self.root / "agent-reviewer.jsonl"
        transcript.write_text("\n".join(jl(
            claude_line("rm1", "2026-11-01T10:05:00Z", 9, 12, 90, 3),
        )), encoding="utf-8")
        state = {
            "run_id": "r",
            "created_at": "2026-11-01T09:00:00+00:00",
            "status": "completed",
            "orchestrator": {"harness": "claude", "session_id": "local_x", "model": "x"},
            "queue": [{"id": "US-1", "status": "merged", "agents": [
                {"role": "reviewer", "runner": "claude-native",
                 "started_at": "2026-11-01T10:00:00Z", "ended_at": "2026-11-01T10:10:00Z",
                 "verification": {"transcript": str(transcript)}},
                {"role": "reviewer_risk", "runner": "claude-cli-restricted",
                 "session": "bbbbbbbb-0000-0000-0000-000000000001",
                 "started_at": "2026-11-01T10:00:00Z", "ended_at": "2026-11-01T10:10:00Z",
                 "verification": {"transcript": str(transcript)}},
            ]}],
        }
        run = self.make_run(state)
        data = m.collect_unit(run, "US-1", sources=self.sources(run))
        first, second = data["agents"][1], data["agents"][2]
        for entry in (first, second):
            self.assertEqual(entry["papel"], "revisor")
            self.assertEqual(entry["tokens"]["output"], 12)
            self.assertEqual(entry["tokens"]["cache_write"], 3)
            self.assertEqual(entry["source"], "claude subagent")
        self.assertEqual(data["by_role"]["revisor"]["tokens"]["output"], 24)

    def test_claude_reviewer_without_transcript_is_null_with_clear_warning(self):
        state = {
            "run_id": "r",
            "created_at": "2026-11-01T09:00:00+00:00",
            "status": "completed",
            "orchestrator": {"harness": "claude", "session_id": "local_x", "model": "x"},
            "queue": [{"id": "US-1", "status": "merged", "agents": [
                {"role": "reviewer", "runner": "claude-native",
                 "session": "abcdef1234567890",
                 "started_at": "2026-11-01T10:00:00Z", "ended_at": "2026-11-01T10:10:00Z"},
                {"role": "reviewer", "runner": "claude-native",
                 "started_at": "2026-11-01T10:11:00Z", "ended_at": "2026-11-01T10:20:00Z"},
            ]}],
        }
        run = self.make_run(state)
        data = m.collect_unit(run, "US-1", sources=self.sources(run))
        for entry in data["agents"][1:]:
            self.assertIsNone(entry["tokens"])
            self.assertIsNone(entry["source"])
        warnings = data["warnings"]
        self.assertTrue(any("transcrição do agente Claude indisponível" in w for w in warnings))
        self.assertTrue(any("transcrição do revisor indisponível" in w for w in warnings))

    def _state_with_coder(self, session):
        return {
            "run_id": "r",
            "created_at": "2026-12-19T11:00:00-03:00",
            "status": "completed",
            "orchestrator": {"harness": "claude", "session_id": "local_x", "model": "x"},
            "queue": [{
                "id": "US-1", "status": "merged", "platform": "android",
                "rounds": {"review": 0, "fix": 0},
                "agents": [{
                    "role": "coder", "runner": "dsh", "session": session,
                    "model": "deepseek-v4.1-flash", "effort": "max",
                    "started_at": "2026-12-19T15:00:00-03:00",
                    "ended_at": "2026-12-19T15:30:00-03:00",
                }],
            }],
        }


class SummaryEscapedTests(unittest.TestCase):
    def test_summary_tolerates_old_run_without_new_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = Path(tmp) / "20260101-old"
            old.mkdir()
            (old / "state.json").write_text(
                json.dumps({"status": "aborted", "queue": [{"id": "US-9", "status": "merged"}]}), encoding="utf-8"
            )
            (Path(tmp) / "sem-state").mkdir()
            summary = m.summarize_root(tmp)
            self.assertEqual(len(summary["runs"]), 1)
            self.assertEqual(summary["runs"][0]["harness"], "opencode")
            self.assertEqual(summary["aborted"], ["20260101-old"])
            self.assertIsNone(summary["avg_review_rounds"])
            self.assertIn("Resumo entre runs", m.render_summary_markdown(summary))

    def test_summary_acceptance_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "r"
            run.mkdir()
            queue = [
                {
                    "id": "US-1",
                    "status": "merged",
                    "rounds": {"review": 2, "fix": 1},
                    "findings": [
                        {"severity": "major", "verdict": "aceito"},
                        {"severity": "major", "verdict": "aceito"},
                        {"severity": "major", "verdict": "rejeitado"},
                    ],
                }
            ]
            (run / "state.json").write_text(json.dumps({"status": "completed", "queue": queue}))
            summary = m.summarize_root(tmp)
            self.assertAlmostEqual(summary["acceptance"]["major"]["taxa_aceitacao"], 0.667, places=3)
            self.assertEqual(summary["avg_review_rounds"], 2)

    def test_escaped(self):
        state = {
            "queue": [
                {"id": "US-12", "status": "merged", "pr": {"number": 55}},
                {"id": "US-13", "status": "failed", "pr": {"number": 56}},
                {"id": "BUG-3", "status": "merged"},
            ]
        }
        text = (
            "# BUG_REPORTS.md\n\n## BUG-10\n\n```yaml\nid: BUG-10\nsintoma: |\n  regressão da US-12 no menu\n```\n\n"
            "## BUG-11\n\n```yaml\nid: BUG-11\nresolucao: |\n  corrigido no PR #55\n  também US-123 e #556\n```\n\n"
            "## BUG-12\n\n```yaml\nid: BUG-12\nsintoma: ver US-13 e #56\n```\n\n"
            "## BUG-3\n\n```yaml\nid: BUG-3\nsintoma: autorreferência BUG-3\n```\n"
        )
        found = m.find_escaped(state, text)
        pairs = {(f["bug"], f["cited"]) for f in found}
        self.assertEqual(pairs, {("BUG-10", "US-12"), ("BUG-11", "PR #55")})
        self.assertTrue(all(f["line"] > 0 for f in found))


class S6aMetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.projects = self.root / "projects"
        self.codex = self.root / "codex"
        self.projects.mkdir()
        self.codex.mkdir()

    def make_run(self, state):
        run = self.root / "run"
        run.mkdir(exist_ok=True)
        (run / "state.json").write_text(json.dumps(state), encoding="utf-8")
        (run / "RUN_LOG.md").write_text("# run\n\n## Log\n", encoding="utf-8")
        return run

    def muse_frame(self, ts_iso, inp, out, cached, reasoning=0):
        return {
            "recorded_at": int(m.parse_ts(ts_iso) * 1_000_000),
            "payload": {"event": {"usage": {
                "input_tokens": inp, "output_tokens": out,
                "cached_tokens": cached, "reasoning_tokens": reasoning,
            }}},
        }

    def test_muse_orchestrator_reads_session_jsonl_and_missing_is_null(self):
        muse_home = self.root / "muse-home"
        session_dir = muse_home / "sessions" / "2026" / "11" / "01" / UUID
        session_dir.mkdir(parents=True)
        (session_dir / "session.jsonl").write_text(
            "\n".join(json.dumps(frame) for frame in (
                self.muse_frame("2026-11-01T10:05:00Z", 100, 10, 60, 4),
                self.muse_frame("2026-11-01T10:10:00Z", 50, 5, 20),
            )) + "\n",
            encoding="utf-8",
        )
        state = {
            "run_id": "muse-run",
            "created_at": "2026-11-01T09:00:00+00:00",
            "status": "completed",
            "orchestrator": {"harness": "muse", "session_id": UUID, "model": "muse-ember-1.1"},
            "queue": [{"id": "US-1", "title": "x", "status": "merged", "agents": []}],
        }
        run = self.make_run(state)
        sources = m.Sources(run, projects=self.projects, codex=self.codex, opencode_export=None)
        with mock.patch.dict(os.environ, {"MUSE_HOME": str(muse_home)}):
            data = m.collect_unit(
                run, "US-1", since="2026-11-01T10:00:00Z", until="2026-11-01T11:00:00Z",
                sources=sources,
            )
        orch = data["agents"][0]
        self.assertEqual(orch["papel"], "orquestrador")
        self.assertEqual(orch["source"], "muse session.jsonl")
        self.assertEqual(orch["turns"], 2)
        self.assertEqual(orch["tokens"]["input"], 40 + 30)
        self.assertEqual(orch["tokens"]["output"], 15)
        self.assertEqual(orch["tokens"]["cache_read"], 80)
        self.assertEqual(orch["tokens"]["reasoning"], 4)

        missing_state = {**state, "orchestrator": {**state["orchestrator"], "session_id": "11111111-1111-1111-1111-111111111111"}}
        run_missing = self.root / "run-missing"
        run_missing.mkdir()
        (run_missing / "state.json").write_text(json.dumps(missing_state), encoding="utf-8")
        empty_sources = m.Sources(run_missing, projects=self.projects, codex=self.codex, opencode_export=None)
        with mock.patch.dict(os.environ, {"MUSE_HOME": str(muse_home)}):
            missing = m.collect_unit(
                run_missing, "US-1", since="2026-11-01T10:00:00Z",
                until="2026-11-01T11:00:00Z", sources=empty_sources,
            )
        self.assertIsNone(missing["agents"][0]["tokens"])
        self.assertTrue(any("orquestrador (muse)" in w for w in missing["warnings"]))

    def test_uuid_session_is_classified_by_origin_not_always_codex(self):
        self.assertIsNone(m.session_kind(UUID))
        claude_uuid = "22222222-2222-2222-2222-222222222222"
        muse_uuid = "33333333-3333-3333-3333-333333333333"
        codex_uuid = "44444444-4444-4444-4444-444444444444"
        claude_path = self.projects / "-cwd-x" / f"{claude_uuid}.jsonl"
        claude_path.parent.mkdir(parents=True)
        claude_path.write_text(
            "\n".join(jl(claude_line("m1", "2026-11-01T10:05:00Z", 2, 10, 100, 5))),
            encoding="utf-8",
        )
        muse_home = self.root / "muse-home"
        muse_path = muse_home / "sessions" / "2026" / "11" / "01" / muse_uuid / "session.jsonl"
        muse_path.parent.mkdir(parents=True)
        muse_path.write_text(
            json.dumps(self.muse_frame("2026-11-01T10:05:00Z", 30, 7, 10)) + "\n",
            encoding="utf-8",
        )
        codex_dir = self.codex / "sessions" / "2026" / "11" / "01"
        codex_dir.mkdir(parents=True)
        (codex_dir / f"rollout-2026-11-01T10-00-00-{codex_uuid}.jsonl").write_text(
            "\n".join(jl(codex_count("2026-11-01T10:05:00Z", 100, 60, 9))),
            encoding="utf-8",
        )
        state = {
            "run_id": "uuid-run",
            "created_at": "2026-11-01T09:00:00+00:00",
            "status": "completed",
            "orchestrator": {"harness": "claude", "session_id": "local_hostid", "model": "x"},
            "queue": [{
                "id": "US-1", "title": "x", "status": "merged",
                "agents": [
                    {"role": "reviewer", "session": claude_uuid,
                     "started_at": "2026-11-01T10:00:00Z", "ended_at": "2026-11-01T10:20:00Z",
                     "verification": {"transcript": str(claude_path)}},
                    {"role": "coder", "session": muse_uuid,
                     "started_at": "2026-11-01T10:00:00Z", "ended_at": "2026-11-01T10:20:00Z"},
                    {"role": "arbiter", "session": codex_uuid,
                     "started_at": "2026-11-01T10:00:00Z", "ended_at": "2026-11-01T10:20:00Z"},
                ],
            }],
        }
        run = self.make_run(state)
        sources = m.Sources(run, projects=self.projects, codex=self.codex, opencode_export=None)
        with mock.patch.dict(os.environ, {"MUSE_HOME": str(muse_home)}):
            data = m.collect_unit(run, "US-1", sources=sources)
        by_session = {a["session"]: a for a in data["agents"][1:]}
        self.assertEqual(by_session[claude_uuid]["tokens"]["output"], 10)
        self.assertEqual(by_session[claude_uuid]["source"], "claude subagent")
        self.assertEqual(by_session[muse_uuid]["tokens"]["output"], 7)
        self.assertEqual(by_session[muse_uuid]["source"], "muse session.jsonl")
        self.assertEqual(by_session[codex_uuid]["tokens"]["output"], 9)
        self.assertEqual(by_session[codex_uuid]["source"], "codex rollout")

    def test_three_parsers_expose_id_patterns_and_escaped_uses_parser_pattern(self):
        import re
        from queue_parsers import backlog_dir, cc_plan, stories_md

        stories = stories_md.id_patterns()
        self.assertTrue(re.fullmatch(stories["story"], "US-012"))
        self.assertTrue(re.fullmatch(stories["bug"], "BUG-012"))

        backlog = backlog_dir.id_patterns({"kinds": ["US", "TASK"]})
        self.assertEqual(set(backlog), {"story", "task"})
        self.assertTrue(re.fullmatch(backlog["task"], "TASK-003"))
        self.assertNotIn("bug", backlog)
        full_backlog = backlog_dir.id_patterns()
        self.assertEqual({"story", "task", "bug", "epic"}, set(full_backlog))
        self.assertTrue(re.fullmatch(full_backlog["bug"], "BUG-007"))

        cc = cc_plan.id_patterns({"id_prefix": "ZZ"})
        self.assertTrue(re.fullmatch(cc["story"], "ZZ-US-003"))
        self.assertTrue(re.fullmatch(cc["spike"], "ZZ-SPIKE-001"))
        self.assertTrue(re.fullmatch(cc["bug"], "ZZ-BUG-042"))

        repo = self.root / "repo"
        repo.mkdir()
        (repo / ".skipper.toml").write_text(
            '[project]\nid = "demo"\nname = "Demo"\n\n'
            '[queue]\nparser = "cc_plan"\n\n'
            '[queue.options]\nexecution_dir = "docs/execution"\nid_prefix = "ZZ"\n',
            encoding="utf-8",
        )
        state = {
            "repo": {"canonical_dir": str(repo)},
            "queue": [
                {"id": "ZZ-US-003", "status": "merged", "pr": {"number": 77}},
            ],
        }
        text = (
            "# BUG_REPORTS.md\n\n"
            "## ZZ-BUG-042\n\n```yaml\n"
            "sintoma: |\n  regressão da ZZ-US-003 no fluxo\n"
            "```\n"
        )
        found = m.find_escaped(state, text)
        self.assertEqual([(item["bug"], item["unit"]) for item in found],
                         [("ZZ-BUG-042", "ZZ-US-003")])
        self.assertEqual(m.parser_id_patterns(state)["story"], cc["story"])


class AntigravityMetricsTest(unittest.TestCase):
    def test_collect_orchestrator_reads_transcript_without_opencode_export(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cid = "conv-agy-metrics-1"
            logs = root / "brain" / cid / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            tr = logs / "transcript.jsonl"
            tr.write_text(
                "\n".join([
                    json.dumps({
                        "step_index": 0, "created_at": "2026-12-21T10:00:00Z", "content": "oi",
                    }),
                    json.dumps({
                        "step_index": 1, "created_at": "2026-12-21T10:01:00Z",
                        "model": "gemini-helium-high",
                        "input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 50,
                    }),
                    json.dumps({
                        "step_index": 1, "created_at": "2026-12-21T10:01:00Z",
                        "model": "gemini-helium-high",
                        "input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 50,
                    }),
                    "linha invalida",
                    json.dumps({
                        "step_index": 2, "created_at": "2026-12-21T10:05:00Z",
                        "model": "gemini-helium-high",
                        "input_tokens": 200, "output_tokens": 30, "cache_read_tokens": 0,
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            state = {
                "orchestrator": {
                    "harness": "antigravity",
                    "session_id": cid,
                    "model": "gemini-helium",
                    "effort": "high",
                }
            }
            sources = m.Sources(run_dir=root, projects=None, codex=None)
            warnings = []
            old_env = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
            os.environ["ANTIGRAVITY_APP_DATA_DIR"] = str(root)
            try:
                with mock.patch.object(
                    sources, "opencode_orchestrator", side_effect=AssertionError("não chamar opencode")
                ):
                    entry = m.collect_orchestrator(
                        state, {},
                        m.parse_ts("2026-12-21T10:00:00Z"),
                        m.parse_ts("2026-12-21T10:03:00Z"),
                        sources, None, None, None, warnings,
                    )
            finally:
                if old_env is None:
                    os.environ.pop("ANTIGRAVITY_APP_DATA_DIR", None)
                else:
                    os.environ["ANTIGRAVITY_APP_DATA_DIR"] = old_env
            self.assertEqual(entry["source"], "antigravity transcript")
            self.assertEqual(entry["turns"], 1)
            self.assertEqual(
                entry["tokens"],
                {"input": 100, "output": 20, "cache_read": 50, "cache_write": 0, "reasoning": None},
            )
            self.assertEqual(warnings, [])
            self.assertEqual(m.runner_kind("agy"), "antigravity")
            self.assertEqual(m.runner_kind("antigravity"), "antigravity")

    def test_collect_orchestrator_missing_transcript_warns_without_opencode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = {
                "orchestrator": {
                    "harness": "antigravity",
                    "session_id": "missing-conv-id",
                    "model": "gemini-helium",
                    "effort": "high",
                }
            }
            sources = m.Sources(run_dir=root, projects=None, codex=None)
            warnings = []
            old_env = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
            os.environ["ANTIGRAVITY_APP_DATA_DIR"] = str(root)
            try:
                with mock.patch.object(
                    sources, "opencode_orchestrator", side_effect=AssertionError("não chamar opencode")
                ):
                    entry = m.collect_orchestrator(
                        state, {},
                        m.parse_ts("2026-12-21T10:00:00Z"),
                        m.parse_ts("2026-12-21T10:03:00Z"),
                        sources, None, None, None, warnings,
                    )
            finally:
                if old_env is None:
                    os.environ.pop("ANTIGRAVITY_APP_DATA_DIR", None)
                else:
                    os.environ["ANTIGRAVITY_APP_DATA_DIR"] = old_env
            self.assertIsNone(entry["tokens"])
            self.assertTrue(any("antigravity" in w for w in warnings))


if __name__ == "__main__":
    unittest.main()
