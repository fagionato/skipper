#!/usr/bin/env python3
"""S6e: chaves do adaptador ligadas ao motor, resolução de perfil nos runners e transcript automático."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sk_codex_runner
import sk_metrics
import sk_opencode_runner
import sk_profiles
import sk_state
import sk_unit
from test_sk_unit import Base, sh

SCRIPTS = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ios-android.skipper.toml"


class AdapterLigadoTests(Base):
    def configure_repo(self, *, main="main", extra=""):
        for path in (self.root / "origin.git", self.can, self.root / "wts", self.root / "other"):
            if path.exists():
                shutil.rmtree(path)
        db = self.root / "gh.json"
        if db.exists():
            db.unlink()
        os.environ["FAKE_GH_MAIN"] = main
        sh(self.root, "git", "init", "-q", "--bare", "-b", main, "origin.git")
        sh(self.root, "git", "clone", "-q", "origin.git", "demo")
        self.can = self.root / "demo"
        config = FIXTURE.read_text(encoding="utf-8").replace(
            'main_branch = "main"', f'main_branch = "{main}"'
        )
        (self.can / ".skipper.toml").write_text(config + extra, encoding="utf-8")
        (self.can / ".gitignore").write_text(
            "*.xcodeproj/\nbuild/\n/android/gradlew\nwts/\n"
        )
        (self.can / "README.md").write_text("demo\n")
        sh(self.can, "git", "add", "-A")
        sh(self.can, "git", "commit", "-q", "-m", "init")
        sh(self.can, "git", "push", "-q", "origin", f"HEAD:{main}")
        sh(self.can, "git", "fetch", "-q", "origin", main)
        sh(self.can, "git", "branch", "-q", "--set-upstream-to", f"origin/{main}", main)

    def advance_branch(self, branch, name="base.txt", body="m\n"):
        other = self.root / "other"
        if not other.exists():
            sh(self.root, "git", "clone", "-q", "origin.git", "other")
        sh(other, "git", "fetch", "-q", "origin", branch)
        sh(other, "git", "checkout", "-q", "-B", branch, f"origin/{branch}")
        Path(other, name).write_text(body)
        sh(other, "git", "add", "-A")
        sh(other, "git", "commit", "-q", "-m", "base avança")
        sh(other, "git", "push", "-q", "origin", f"HEAD:{branch}")

    def init_run(self, *extra, run_id="run-adapter"):
        queue_file = self.root / "queue-adapter.json"
        queue_file.write_text(
            json.dumps({"us": [{"id": "US-001", "title": "Título Legal",
                                "platform": "ios", "open": 1, "total": 1}]}),
            encoding="utf-8",
        )
        proc = subprocess.run(
            [
                sys.executable, "-B", str(SCRIPTS / "sk_state.py"), "init",
                "--root", str(self.root / "runs"), "--run-id", run_id,
                "--scope", "teste", "--kind", "single",
                "--queue-file", str(queue_file),
                "--canonical", str(self.can),
                "--orchestrator-session", "ses_local",
                *extra,
            ],
            capture_output=True, text=True,
            env=dict(os.environ),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.run_dir = Path(proc.stdout.strip())
        return self.run_dir

    def full_flow(self, main_branch="main", expected_branch="feat/us-001-titulo-legal",
                  expected_wt_parent=None):
        out = self.ok("open")
        self.assertEqual(out["branch"], expected_branch)
        wt = Path(out["worktree"])
        if expected_wt_parent is not None:
            self.assertEqual(wt, Path(expected_wt_parent) / "US-001")
        self.commit(wt, "entrega.txt", "ok\n")
        self.ok("publish")
        body = self.root / "body-adapter.md"
        body.write_text("corpo", encoding="utf-8")
        pr_out = self.ok("pr", "US-001", "--title", "feat: entrega", "--body-file", str(body))
        self.assertEqual(pr_out["pr"]["state"], "OPEN")
        merged = self.ok("merge")
        self.assertEqual(merged["pr"]["state"], "MERGED")
        self.assertEqual(self.state()["status"], "merged")
        self.assertEqual(sh(self.can, "git", "branch", "--show-current"), main_branch)
        self.assertFalse(wt.exists())
        self.assertTrue((self.can / "entrega.txt").exists())
        return out

    def test_defaults_unchanged(self):
        self.configure_repo()
        self.init_run()
        state = sk_state.load_state(self.run_dir)
        base = self.can.parent / f"{self.can.name}-worktrees" / "run-adapter"
        self.assertEqual(state["repo"]["worktrees_base"], str(base))
        self.assertIn(f"Base de worktrees: {base} (padrão)",
                      (self.run_dir / "RUN_LOG.md").read_text(encoding="utf-8"))
        out = self.ok("open")
        self.assertEqual(out["branch"], "feat/us-001-titulo-legal")
        self.assertEqual(Path(out["worktree"]), base / "US-001")

    def test_main_branch_trunk_open_pr_merge_and_post_merge(self):
        self.configure_repo(main="trunk")
        self.init_run()
        out = self.ok("open")
        self.assertEqual(out["branch"], "feat/us-001-titulo-legal")
        self.assertEqual(self.state()["base_main"],
                         sh(self.can, "git", "rev-parse", "origin/trunk"))
        wt = Path(out["worktree"])
        self.advance_branch("trunk")
        synced = self.ok("sync-main")
        self.assertTrue(synced["merged"])
        self.assertEqual(synced["main"], sh(wt, "git", "rev-parse", "origin/trunk"))
        self.assertTrue((wt / "base.txt").exists())
        self.commit(wt, "entrega.txt", "ok\n")
        self.ok("publish")
        body = self.root / "body-trunk.md"
        body.write_text("corpo", encoding="utf-8")
        self.ok("pr", "US-001", "--title", "feat: entrega", "--body-file", str(body))
        db = json.loads((self.root / "gh.json").read_text(encoding="utf-8"))
        self.assertEqual(db[0]["baseRefName"], "trunk")
        merged = self.ok("merge")
        self.assertEqual(merged["pr"]["state"], "MERGED")
        self.assertEqual(self.state()["status"], "merged")
        self.assertEqual(sh(self.can, "git", "branch", "--show-current"), "trunk")
        self.assertFalse(wt.exists())
        self.assertTrue((self.can / "entrega.txt").exists())
        self.assertEqual(sh(self.root, "git", "-C", "origin.git", "rev-parse", "trunk"),
                         sh(self.can, "git", "rev-parse", "HEAD"))

    def test_custom_branch_patterns_generate_validate_and_keep_registered(self):
        self.configure_repo(
            extra='\n[branches]\nstory = "feature/{num}-{slug}"\n'
                  'bug = "hotfix/bug-{num}-{slug}"\n'
        )
        out = self.ok("open")
        self.assertEqual(out["branch"], "feature/001-titulo-legal")
        # Retomada usa a branch gravada mesmo depois de o adaptador mudar o padrão.
        self.write_config(
            FIXTURE.read_text(encoding="utf-8")
            + '\n[branches]\nstory = "outro/{slug}"\n'
              'bug = "hotfix/bug-{num}-{slug}"\n'
        )
        sh(self.can, "git", "add", ".skipper.toml")
        sh(self.can, "git", "commit", "-q", "-m", "muda padrão de branch")
        sh(self.can, "git", "push", "-q", "origin", "HEAD:main")
        again = self.ok("open")
        self.assertTrue(again["reused"])
        self.assertEqual(again["branch"], out["branch"])
        wt = Path(out["worktree"])
        self.commit(wt, "entrega.txt", "ok\n")
        self.ok("publish")
        body = self.root / "body-branch.md"
        body.write_text("corpo", encoding="utf-8")
        self.ok("pr", "US-001", "--title", "feat: entrega", "--body-file", str(body))
        merged = self.ok("merge")
        self.assertEqual(merged["pr"]["state"], "MERGED")
        self.assertEqual(self.state()["status"], "merged")
        self.assertFalse(wt.exists())
        bug = self.ok("open", "BUG-010", "--slug", "Meu Slug!")
        self.assertEqual(bug["branch"], "hotfix/bug-010-meu-slug")

    def test_invalid_branch_pattern_or_placeholder_fails_branch(self):
        self.configure_repo(extra='\n[branches]\nstory = "bad branch/{slug}"\n')
        self.fails("open", "branch")
        self.assertIsNone(self.state()["branch"])
        for pattern in ("main", "x/{desconhecido}", ""):
            with self.subTest(pattern=pattern):
                self.configure_repo(
                    extra=f'\n[branches]\nstory = "{pattern}"\n' if pattern else ""
                )
                if pattern:
                    self.fails("open", "branch")
                else:
                    out = self.ok("open")
                    self.assertEqual(out["branch"], "feat/us-001-titulo-legal")
                self.configure_repo()

    def test_custom_branch_pattern_never_adopts_preexisting_branch(self):
        self.configure_repo(
            extra='\n[branches]\nstory = "feature/{num}-{slug}"\n'
        )
        sh(self.can, "git", "switch", "-q", "-c", "feature/001-velha")
        self.commit(self.can, "velha.txt")
        sh(self.can, "git", "push", "-q", "origin", "feature/001-velha")
        sh(self.can, "git", "switch", "-q", "main")
        sh(self.can, "git", "branch", "-q", "-D", "feature/001-velha")
        out = self.fails("open", "preexisting")
        found = out["preexisting"][0]
        self.assertEqual(found["branch"], "feature/001-velha")
        self.assertEqual(found["ahead_of_main"], 1)
        self.assertIsNone(self.state()["worktree"])

    def test_worktree_root_relative_flows_through_merge_cleanup(self):
        self.configure_repo(extra='\n[paths]\nworktree_root = "wts/{run_id}"\n')
        self.init_run()
        state = sk_state.load_state(self.run_dir)
        base = (self.can / "wts" / "run-adapter").resolve()
        self.assertEqual(state["repo"]["worktrees_base"], str(base))
        self.assertIn("(adaptador)", (self.run_dir / "RUN_LOG.md").read_text(encoding="utf-8"))
        self.full_flow(expected_wt_parent=base)

    def test_worktree_root_absolute_flows_through_merge_cleanup(self):
        abs_base = self.root / "fora" / "wts"
        self.configure_repo(
            extra=f'\n[paths]\nworktree_root = "{abs_base}/{{run_id}}"\n'
        )
        self.init_run()
        state = sk_state.load_state(self.run_dir)
        base = abs_base / "run-adapter"
        self.assertEqual(state["repo"]["worktrees_base"], str(base))
        self.full_flow(expected_wt_parent=base)

    def test_worktrees_base_override_wins_over_adapter(self):
        self.configure_repo(extra='\n[paths]\nworktree_root = "wts/{run_id}"\n')
        explicit = self.root / "explicita"
        self.init_run("--worktrees-base", str(explicit))
        state = sk_state.load_state(self.run_dir)
        self.assertEqual(state["repo"]["worktrees_base"], str(explicit / "run-adapter"))
        self.assertIn("(informada)", (self.run_dir / "RUN_LOG.md").read_text(encoding="utf-8"))


class ProfileRunnerResolutionTests(unittest.TestCase):
    def run_with_profile(self, profile):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        run = root / "run"
        run.mkdir()
        (run / "state.json").write_text(
            json.dumps({
                "profile": profile,
                "orchestrator": {"harness": profile["harness"]},
            }),
            encoding="utf-8",
        )
        return run

    def test_resolved_profiles_work_for_each_harness_and_external_runner(self):
        seen = []
        for harness in sk_profiles.HARNESSES:
            profile = sk_profiles.resolve(harness, {})
            run = self.run_with_profile(profile)
            for role, spec in profile["roles"].items():
                runner = spec.get("runner")
                if runner == "codex":
                    model, effort = sk_codex_runner.resolve_profile(
                        SimpleNamespace(run=str(run), model=None, role=role)
                    )
                    self.assertEqual((model, effort), (spec["model"], spec["effort"]))
                    seen.append((harness, "codex", role))
                elif runner == "opencode":
                    model, variant = sk_opencode_runner.resolve_profile(
                        SimpleNamespace(run=str(run), model=None, role=role, variant=None, unit=None)
                    )
                    self.assertEqual((model, variant), (spec["model"], spec["effort"]))
                    seen.append((harness, "opencode", role))
        for expected in (
            ("dsh", "codex", "implementer_risk"),
            ("dsh", "codex", "arbiter"),
            ("muse", "codex", "implementer_risk"),
            ("muse", "codex", "arbiter"),
            ("muse", "opencode", "implementer"),
            ("muse", "opencode", "reviewer_risk"),
            ("claude", "codex", "reviewer_risk"),
            ("claude", "opencode", "implementer"),
            ("codex", "opencode", "implementer"),
        ):
            self.assertIn(expected, seen)

    def test_harness_dsh_and_muse_accept_override_runner_opencode(self):
        for harness in ("dsh", "muse"):
            with self.subTest(harness=harness):
                config = {"agents": {harness: {"normal": {
                    "reviewer": {"runner": "opencode"},
                }}}}
                profile = sk_profiles.resolve(harness, config)
                spec = profile["roles"]["reviewer"]
                self.assertEqual(spec["runner"], "opencode")
                run = self.run_with_profile(profile)
                model, variant = sk_opencode_runner.resolve_profile(
                    SimpleNamespace(run=str(run), model=None, role="reviewer", variant=None, unit=None)
                )
                self.assertEqual((model, variant), (spec["model"], spec["effort"]))

    def test_muse_profile_uses_selected_role_for_unit(self):
        profile = sk_profiles.resolve("muse", {})
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        run = root / "run"
        run.mkdir()
        (run / "state.json").write_text(
            json.dumps({
                "profile": profile,
                "orchestrator": {"harness": "muse"},
                "queue": [{"id": "US-001", "platform": "ios", "risk": "normal"}],
            }),
            encoding="utf-8",
        )
        spec = profile["roles"]["implementer"]
        model, variant = sk_opencode_runner.resolve_profile(
            SimpleNamespace(run=str(run), model=None, role="implementer",
                            variant=None, unit="US-001")
        )
        self.assertEqual((model, variant), (spec["model"], spec["effort"]))
        with self.assertRaises(sk_opencode_runner.Usage):
            sk_opencode_runner.resolve_profile(
                SimpleNamespace(run=str(run), model=None, role="implementer_risk",
                                variant=None, unit="US-001")
            )

    def test_wrong_runner_is_refused_and_family_policy_stays_enforced(self):
        profile = sk_profiles.resolve("dsh", {})
        run = self.run_with_profile(profile)
        with self.assertRaises(sk_opencode_runner.Usage):
            sk_opencode_runner.resolve_profile(
                SimpleNamespace(run=str(run), model=None, role="arbiter", variant=None, unit=None)
            )
        with self.assertRaises(sk_codex_runner.Usage):
            sk_codex_runner.resolve_profile(
                SimpleNamespace(run=str(run), model=None, role="implementer")
            )
        tampered = json.loads(json.dumps(sk_profiles.resolve("claude", {})))
        tampered["roles"]["reviewer"] = {
            "model": "opencode-go/deepseek-v4.1-flash",
            "effort": "high",
            "runner": "opencode",
        }
        tampered_run = self.run_with_profile(tampered)
        with self.assertRaises(sk_opencode_runner.Usage) as caught:
            sk_opencode_runner.resolve_profile(
                SimpleNamespace(run=str(tampered_run), model=None, role="reviewer", variant=None, unit=None)
            )
        self.assertIn("família", str(caught.exception))


class AgentTranscriptMetricsTests(unittest.TestCase):
    def test_push_agent_copies_transcript_from_result_file_and_metrics_read_tokens(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run = root / "run"
            run.mkdir()
            session = "77777777-7777-7777-7777-777777777777"
            projects = root / "projects"
            transcript = projects / "-cwd" / f"{session}.jsonl"
            transcript.parent.mkdir(parents=True)
            transcript.write_text(
                json.dumps({
                    "type": "assistant",
                    "timestamp": "2026-11-01T10:05:00Z",
                    "message": {
                        "id": "m1",
                        "model": "claude-sonnet-5-5",
                        "usage": {
                            "input_tokens": 2,
                            "output_tokens": 10,
                            "cache_read_input_tokens": 100,
                            "cache_creation_input_tokens": 5,
                        },
                    },
                }) + "\n",
                encoding="utf-8",
            )
            result_file = root / "result.json"
            result_file.write_text(
                json.dumps({"verification": {"match": True, "transcript": str(transcript)}}),
                encoding="utf-8",
            )
            state = {
                "schema": 1,
                "run_id": "metrics-transcript",
                "created_at": "2026-11-01T09:00:00+00:00",
                "status": "running",
                "orchestrator": {"harness": "claude", "session_id": "local_hostid", "model": "x"},
                "queue": [{
                    "id": "US-001", "title": "x", "status": "merged", "agents": [],
                }],
            }
            (run / "state.json").write_text(json.dumps(state), encoding="utf-8")
            (run / "RUN_LOG.md").write_text("# run\n\n## Log\n", encoding="utf-8")
            agent = {
                "role": "arbiter",
                "runner": "claude",
                "call": "triagem-r1",
                "profile_role": "arbiter",
                "model": "claude-sonnet-5-5",
                "effort": "high",
                "session": session,
                "started_at": "2026-11-01T10:00:00Z",
                "ended_at": "2026-11-01T10:20:00Z",
                "result_file": str(result_file),
            }
            proc = subprocess.run(
                [
                    sys.executable, "-B", str(SCRIPTS / "sk_state.py"), "push",
                    "--run", str(run), "queue.0.agents", json.dumps(agent),
                ],
                capture_output=True, text=True,
                env=dict(os.environ),
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            saved = sk_state.load_state(run)["queue"][0]["agents"][0]
            self.assertEqual(saved["verification"]["transcript"], str(transcript))
            sources = sk_metrics.Sources(
                run, projects=projects, codex=root / "codex-empty", opencode_export=None
            )
            data = sk_metrics.collect_unit(run, "US-001", sources=sources)
            agent_entry = data["agents"][1]
            self.assertIsNotNone(agent_entry["tokens"])
            self.assertEqual(agent_entry["tokens"]["output"], 10)
            self.assertEqual(agent_entry["tokens"]["input"], 2)


if __name__ == "__main__":
    unittest.main()
