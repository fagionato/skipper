#!/usr/bin/env python3
"""Perfis de entrega S5a: seleção por plataforma, gravação no open, merge por label e CI reconciliada."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import contextlib
import json
import os
import re
import subprocess
import sys
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import sk_config
import sk_state
import sk_unit
from test_sk_unit import Base, sh

SCRIPTS = Path(__file__).resolve().parents[1]
REPO = SCRIPTS.parent

# Nenhum ramo Android no núcleo; só os aliases explícitos de compatibilidade (cada um delega ao
# perfil, sem `platform == "android"` e sem união de namespaces).
ANDROID_BRANCH_ALLOWLIST = {
    "cmd_qa_green_android",
    "cmd_qa_prepare_android",
    "cleanup_android",
    "cleanup_merged_android",
    "merge_android",
    "require_android_each_sha",
    "sweep_integration_android_cache",
    "sweep_merged_android_caches",
    "warn_android_disk_space",
}


class DeliveryProfilesBase(Base):
    def write_delivery(self, block):
        fixture = Path(__file__).resolve().parent / "fixtures" / "ios-android.skipper.toml"
        text = fixture.read_text(encoding="utf-8")
        text = text.replace(
            "[delivery.android]", f"[delivery]\n{block.strip()}\n\n[delivery.android]"
        )
        self.write_config(text)

    def config(self):
        return sk_config.load_config(self.can)

    def run_script(self, *args):
        proc = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "sk_unit.py"), *map(str, args)],
            cwd=self.can,
            env=dict(os.environ),
            capture_output=True,
            text=True,
        )
        return proc.returncode, json.loads(proc.stdout), proc.stderr

    def label_gh(self):
        real = sk_unit.run
        calls = []

        def spy(cmd, cwd=None, timeout=300, env=None):
            argv = list(cmd)
            calls.append(argv)
            if argv[:3] == ["gh", "pr", "edit"] and "--add-label" in argv:
                return subprocess.CompletedProcess(argv, 0, "", "")
            return real(argv, cwd=cwd, timeout=timeout, env=env)

        return spy, calls

    def gh_db(self):
        return json.loads((self.root / "gh.json").read_text())

    def write_gh_db(self, db):
        (self.root / "gh.json").write_text(json.dumps(db))


class ProfileSelectionTests(DeliveryProfilesBase):
    def test_default_compatibility_selects_and_records_profile_at_open(self):
        # Compatibilidade sem by_platform: ios -> standard, android -> android_candidate.
        self.set_unit(platform="ios")
        ctx = sk_unit.Ctx(types.SimpleNamespace(cmd="hygiene", run=str(self.run_dir), unit="US-001"))
        self.assertEqual(ctx.profile.name, "standard")
        out = self.ok("open")
        self.assertEqual(out["profile"], "standard")
        self.assertEqual(self.state()["delivery_profile"], "standard")

        self.set_unit("US-002", platform="android")
        ctx = sk_unit.Ctx(types.SimpleNamespace(cmd="open", run=str(self.run_dir), unit="US-002"))
        self.assertEqual(ctx.profile.name, "android_candidate")

    def test_android_open_records_android_candidate(self):
        self.set_unit(platform="android", risk="alto")
        brief = self.root / "brief.md"
        brief.write_text("# Brief\n")
        self.ok("artifacts", "US-001", "--brief", str(brief))
        out = self.ok("open")
        self.assertEqual(out["profile"], "android_candidate")
        self.assertEqual(self.state()["delivery_profile"], "android_candidate")

    def test_by_platform_selects_profile_and_overrides_compatibility(self):
        self.write_delivery(
            'by_platform = { ios = "standard", android = "standard", web = "standard", "" = "standard" }'
        )
        self.set_unit(platform="android", risk="alto")
        out = self.ok("open")
        # android mapeado para standard: roda o bootstrap padrão e não pede brief.
        self.assertEqual(out["profile"], "standard")
        self.assertIn("gen", out["done"])
        self.assertTrue((Path(out["worktree"]) / "Demo.xcodeproj").is_dir())
        self.assertEqual(self.state()["delivery_profile"], "standard")

        self.set_unit("US-002", platform="web")
        ctx = sk_unit.Ctx(types.SimpleNamespace(cmd="open", run=str(self.run_dir), unit="US-002"))
        self.assertEqual(ctx.profile.name, "standard")
        self.assertEqual(ctx.platform, "web")

    def test_unknown_profile_fails_closed_citing_the_key(self):
        self.write_delivery('by_platform = { ios = "inexistente" }')
        code, out = self.call("open")
        self.assertEqual(code, 2, out)
        self.assertIn("delivery.by_platform.ios", out["failed"]["detail"])
        self.assertIn("inexistente", out["failed"]["detail"])

    def test_recorded_profile_is_reused_even_after_adapter_changes(self):
        self.ok("open")
        self.assertEqual(self.state()["delivery_profile"], "standard")
        # Troca o mapeamento do adaptador para outro perfil válido.
        self.write_delivery('by_platform = { ios = "android_candidate" }')
        ctx = sk_unit.Ctx(types.SimpleNamespace(cmd="hygiene", run=str(self.run_dir), unit="US-001"))
        self.assertEqual(ctx.profile.name, "standard")
        # Unidade nova sem perfil gravado segue o mapeamento novo.
        self.set_unit("US-002", platform="ios")
        ctx2 = sk_unit.Ctx(types.SimpleNamespace(cmd="open", run=str(self.run_dir), unit="US-002"))
        self.assertEqual(ctx2.profile.name, "android_candidate")

    def test_old_unit_without_recorded_profile_uses_compatibility_default(self):
        self.set_unit(platform="")
        ctx = sk_unit.Ctx(types.SimpleNamespace(cmd="open", run=str(self.run_dir), unit="US-001"))
        self.assertEqual(ctx.profile.name, "standard")
        self.assertEqual(ctx.platform, "ios")
        # Mesmo com mapeamento novo no adaptador, unidade já aberta sem perfil gravado
        # conserva o padrão de compatibilidade.
        self.write_delivery('by_platform = { ios = "android_candidate" }')
        self.set_unit(platform="ios", worktree=str(self.root / "wts" / "run" / "US-001"),
                      branch="feat/us-001-x")
        ctx = sk_unit.Ctx(types.SimpleNamespace(cmd="hygiene", run=str(self.run_dir), unit="US-001"))
        self.assertEqual(ctx.profile.name, "standard")

    def test_recorded_unknown_profile_fails_closed(self):
        self.ok("open")
        self.set_unit(delivery_profile="sumiu")
        code, out = self.call("hygiene")
        self.assertEqual(code, 2, out)
        self.assertIn("delivery_profile", out["failed"]["detail"])
        self.assertIn("sumiu", out["failed"]["detail"])

    def test_profile_resolution_normalizes_platform_and_rejects_non_string(self):
        self.set_unit(platform="Android", risk="alto")
        ctx = sk_unit.Ctx(types.SimpleNamespace(cmd="open", run=str(self.run_dir), unit="US-001"))
        self.assertEqual(ctx.platform, "android")
        self.assertEqual(ctx.profile.name, "android_candidate")
        for index, recorded in enumerate((123, True, ["standard"], {"x": 1})):
            with self.subTest(recorded=recorded):
                unit = "US-001" if index == 0 else "US-002"
                self.set_unit(unit, delivery_profile=recorded)
                code, out = self.call("hygiene", unit)
                self.assertEqual(code, 2, out)
                self.assertEqual(out["failed"]["check"], "uso_ou_ambiente")
                self.assertIn("delivery_profile", out["failed"]["detail"])

    def test_profile_is_re_resolved_after_lock_reload(self):
        self.ok("open")
        original = sk_state.delivery_lock

        @contextlib.contextmanager
        def racing(run_dir):
            with original(run_dir):
                state = sk_state.load_state(run_dir)
                state["queue"][0]["delivery_profile"] = "android_candidate"
                sk_state.save_state(run_dir, state)
                yield

        with mock.patch.object(sk_state, "delivery_lock", racing):
            code, out = self.call("evidence")
        self.assertEqual(code, 1, out)
        self.assertEqual(out["failed"]["check"], "android_evidence")


class LabelMergeTests(DeliveryProfilesBase):
    def test_label_applies_label_does_not_merge_and_observes_merged(self):
        self.write_delivery('merge = "label"\nmerge_label = "verde"')
        wt = self.prready()
        head = sh(wt, "git", "rev-parse", "HEAD")
        spy, calls = self.label_gh()
        with mock.patch.object(sk_unit, "run", spy):
            code, out = self.call("merge")
        self.assertEqual(code, 3, out)
        self.assertTrue(out["pending"], out)
        self.assertIsNone(out["failed"])
        self.assertEqual(out["pending_ci"]["pr"], 1)
        self.assertEqual(out["pending_ci"]["head"], head)
        self.assertIn("since", out["pending_ci"])
        self.assertEqual(self.state()["pending_ci"], out["pending_ci"])
        self.assertEqual(self.state()["status"], "in_progress")
        labels = [c for c in calls if c[:3] == ["gh", "pr", "edit"] and "--add-label" in c]
        self.assertEqual(labels, [["gh", "pr", "edit", "1", "--add-label", "verde"]])
        self.assertFalse([c for c in calls if c[:3] == ["gh", "pr", "merge"]])
        db = self.gh_db()
        self.assertEqual(db[0]["state"], "OPEN")

        # Workflow do repo mescla o PR depois; reconcile observa e conclui a entrega.
        db[0].update(state="MERGED", mergedAt="2026-01-02T00:00:00Z", headRefOid=head)
        self.write_gh_db(db)
        with mock.patch.object(sk_unit, "run", spy):
            code, out = self.call("reconcile")
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"], out)
        self.assertFalse(out.get("pending", False))
        self.assertEqual(self.state()["status"], "merged")
        self.assertNotIn("pending_ci", self.state())
        self.assertEqual(self.state()["pr"]["state"], "MERGED")
        self.assertFalse([c for c in calls if c[:3] == ["gh", "pr", "merge"]])
        labels = [c for c in calls if c[:3] == ["gh", "pr", "edit"] and "--add-label" in c]
        self.assertEqual(len(labels), 1)

    def test_label_closed_without_merge_fails(self):
        self.write_delivery('merge = "label"\nmerge_label = "verde"')
        self.prready()
        db = self.gh_db()
        db[0]["state"] = "CLOSED"
        self.write_gh_db(db)
        spy, calls = self.label_gh()
        with mock.patch.object(sk_unit, "run", spy):
            code, out = self.call("merge")
        self.assertEqual(code, 1, out)
        self.assertEqual(out["failed"]["check"], "pr_closed")
        self.assertFalse([c for c in calls if "--add-label" in c])
        self.assertEqual(self.state()["status"], "in_progress")

    def test_label_merged_with_wrong_head_is_not_delivered(self):
        self.write_delivery('merge = "label"\nmerge_label = "verde"')
        self.prready()
        db = self.gh_db()
        db[0].update(state="MERGED", mergedAt="2026-01-02T00:00:00Z", headRefOid="f" * 40)
        self.write_gh_db(db)
        spy, _calls = self.label_gh()
        with mock.patch.object(sk_unit, "run", spy):
            code, out = self.call("merge")
        self.assertEqual(code, 1, out)
        self.assertEqual(out["failed"]["check"], "pr_head_mismatch")
        self.assertNotEqual(self.state()["status"], "merged")


class ReconcileCiTests(DeliveryProfilesBase):
    def test_reconcile_pending_repeat_and_timeout(self):
        self.write_delivery(
            'merge = "label"\nmerge_label = "verde"\nci = "reconcile"\nci_timeout_min = 60'
        )
        self.prready()
        spy, _calls = self.label_gh()
        with mock.patch.object(sk_unit, "run", spy):
            code, first = self.call("merge")
            self.assertEqual(code, 3, first)
            since = self.state()["pending_ci"]["since"]
            # Repetir o merge ou chamar reconcile reavalia sem resetar o since.
            code, second = self.call("merge")
            self.assertEqual(code, 3, second)
            self.assertEqual(self.state()["pending_ci"]["since"], since)
            code, third = self.call("reconcile")
            self.assertEqual(code, 3, third)
            self.assertEqual(self.state()["pending_ci"]["since"], since)

            old = (datetime.now().astimezone() - timedelta(minutes=61)).isoformat(
                timespec="seconds"
            )
            self.set_unit(
                pending_ci={"pr": 1, "head": self.state()["pending_ci"]["head"], "since": old}
            )
            code, timeout = self.call("reconcile")
        self.assertEqual(code, 1, timeout)
        self.assertEqual(timeout["failed"]["check"], "ci_timeout")
        self.assertEqual(timeout["step"], "reconcile")
        self.assertIn("evidence", timeout)
        self.assertEqual(timeout["evidence"]["pr"], 1)
        self.assertEqual(timeout["evidence"]["timeout_min"], 60)
        self.assertEqual(timeout["pending_ci"]["since"], old)
        self.assertIn("60", timeout["failed"]["detail"])

    def test_reconcile_concludes_after_ci_passes(self):
        self.write_delivery(
            'merge = "label"\nmerge_label = "verde"\nci = "reconcile"\nci_timeout_min = 60'
        )
        wt = self.prready()
        head = sh(wt, "git", "rev-parse", "HEAD")
        spy, _calls = self.label_gh()
        with mock.patch.object(sk_unit, "run", spy):
            code, pending = self.call("merge")
            self.assertEqual(code, 3, pending)
            db = self.gh_db()
            db[0].update(state="MERGED", mergedAt="2026-01-02T00:00:00Z", headRefOid=head)
            self.write_gh_db(db)
            code, done = self.call("reconcile")
        self.assertEqual(code, 0, done)
        self.assertEqual(self.state()["status"], "merged")
        self.assertNotIn("pending_ci", self.state())

    def test_auto_merge_false_waits_for_author_green(self):
        self.write_delivery("auto_merge = false")
        sh(self.can, "git", "add", ".skipper.toml")
        sh(self.can, "git", "commit", "-q", "-m", "config auto_merge")
        sh(self.can, "git", "push", "-q", "origin", "HEAD:main")
        self.prready()
        code, out = self.call("merge")
        self.assertEqual(code, 1, out)
        self.assertEqual(out["failed"]["check"], "auto_merge_disabled")
        # O fluxo de QA do autor continua mesclando via qa-green.
        self.ok("qa-prepare")
        (self.can / "STORIES.md").write_text("- [x] ok\n")
        sh(self.can, "git", "add", "STORIES.md")
        out = self.ok(
            "qa-green", "US-001", "--message", "docs: US-001 verificada pelo autor"
        )
        self.assertEqual(self.state()["status"], "merged")

    def test_reconcile_respects_auto_merge_false_and_active_pending(self):
        self.write_delivery(
            'merge = "label"\nmerge_label = "verde"\nauto_merge = false'
        )
        wt = self.prready()
        head = sh(wt, "git", "rev-parse", "HEAD")
        # Sem pending correspondente a PR/head, reconcile não é um segundo merge livre.
        code, out = self.call("reconcile")
        self.assertEqual(code, 1, out)
        self.assertEqual(out["failed"]["check"], "auto_merge_disabled")
        # Com pending_ci vigente (ciclo já autorizado pelo verde), reconcile reavalia.
        self.set_unit(
            pending_ci={"pr": 1, "head": head, "since": sk_state.now_local()}
        )
        spy, _calls = self.label_gh()
        with mock.patch.object(sk_unit, "run", spy):
            code, out = self.call("reconcile")
        self.assertEqual(code, 3, out)
        self.assertTrue(out["pending"], out)
        self.assertEqual(out["pending_ci"]["head"], head)

    def test_head_divergente_do_pending_inicia_novo_ciclo(self):
        self.write_delivery(
            'merge = "label"\nmerge_label = "verde"\nci = "reconcile"\nci_timeout_min = 60'
        )
        wt = self.prready()
        head1 = sh(wt, "git", "rev-parse", "HEAD")
        spy, _calls = self.label_gh()
        with mock.patch.object(sk_unit, "run", spy):
            code, out = self.call("merge")
        self.assertEqual(code, 3, out)
        self.assertEqual(self.state()["pending_ci"]["head"], head1)
        self.commit(wt, "novo.txt")
        self.ok("publish")
        head2 = sh(wt, "git", "rev-parse", "HEAD")
        self.assertNotEqual(head1, head2)
        old_since = (
            datetime.now().astimezone() - timedelta(minutes=5)
        ).isoformat(timespec="seconds")
        self.set_unit(
            pending_ci={"pr": 1, "head": head1, "since": old_since}
        )
        spy2, calls2 = self.label_gh()
        with mock.patch.object(sk_unit, "run", spy2):
            code, out = self.call("reconcile")
        self.assertEqual(code, 3, out)
        pending = self.state()["pending_ci"]
        self.assertEqual(pending["head"], head2)
        self.assertNotEqual(pending["since"], old_since)
        self.assertTrue(
            [c for c in calls2 if c[:3] == ["gh", "pr", "edit"] and "--add-label" in c]
        )

    def test_timeout_avaliado_antes_do_mismatch_de_head(self):
        self.write_delivery(
            'merge = "label"\nmerge_label = "verde"\nci = "reconcile"\nci_timeout_min = 60'
        )
        wt = self.prready()
        head1 = sh(wt, "git", "rev-parse", "HEAD")
        self.commit(wt, "novo.txt")
        self.ok("publish")
        old_since = (
            datetime.now().astimezone() - timedelta(minutes=61)
        ).isoformat(timespec="seconds")
        self.set_unit(
            pending_ci={"pr": 1, "head": head1, "since": old_since}
        )
        code, out = self.call("reconcile")
        self.assertEqual(code, 1, out)
        self.assertEqual(out["failed"]["check"], "ci_timeout")
        self.assertEqual(out["pending_ci"]["head"], head1)

    def _merged_with_expired_pending_concludes(self, command):
        self.write_delivery(
            'merge = "label"\nmerge_label = "verde"\nci = "reconcile"\nci_timeout_min = 60'
        )
        wt = self.prready()
        head = sh(wt, "git", "rev-parse", "HEAD")
        db = self.gh_db()
        db[0].update(
            state="MERGED",
            mergedAt="2026-01-02T00:00:00Z",
            headRefOid=head,
        )
        self.write_gh_db(db)
        old_since = (
            datetime.now().astimezone() - timedelta(minutes=61)
        ).isoformat(timespec="seconds")
        self.set_unit(
            pending_ci={"pr": 1, "head": head, "since": old_since}
        )
        code, out = self.call(command)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.state()["status"], "merged")
        self.assertNotIn("pending_ci", self.state())

    def test_merge_merged_with_expired_pending_concludes_and_clears(self):
        self._merged_with_expired_pending_concludes("merge")

    def test_reconcile_merged_with_expired_pending_concludes_and_clears(self):
        self._merged_with_expired_pending_concludes("reconcile")

    def test_open_expired_pending_still_times_out(self):
        self.write_delivery(
            'merge = "label"\nmerge_label = "verde"\nci = "reconcile"\nci_timeout_min = 60'
        )
        wt = self.prready()
        head = sh(wt, "git", "rev-parse", "HEAD")
        old_since = (
            datetime.now().astimezone() - timedelta(minutes=61)
        ).isoformat(timespec="seconds")
        self.set_unit(
            pending_ci={"pr": 1, "head": head, "since": old_since}
        )
        for command in ("merge", "reconcile"):
            with self.subTest(command=command):
                code, out = self.call(command)
                self.assertEqual(code, 1, out)
                self.assertEqual(out["failed"]["check"], "ci_timeout")

    def test_pr_closed_limpa_pending_ci(self):
        self.write_delivery('merge = "label"\nmerge_label = "verde"')
        wt = self.prready()
        head = sh(wt, "git", "rev-parse", "HEAD")
        db = self.gh_db()
        db[0]["state"] = "CLOSED"
        self.write_gh_db(db)
        for command in ("merge", "reconcile"):
            with self.subTest(command=command):
                self.set_unit(
                    pending_ci={"pr": 1, "head": head, "since": sk_state.now_local()}
                )
                code, out = self.call(command)
                self.assertEqual(code, 1, out)
                self.assertEqual(out["failed"]["check"], "pr_closed")
                self.assertNotIn("pending_ci", self.state())


class SubprocessScriptTests(DeliveryProfilesBase):
    def test_script_captures_profile_fail_and_usage_as_json(self):
        # Android: Fail do perfil (brief ausente) -> exit 1 + JSON.
        self.set_unit(platform="android", risk="alto")
        code, out, stderr = self.run_script(
            "open", "--run", str(self.run_dir), "--unit", "US-001"
        )
        self.assertEqual(code, 1, out)
        self.assertFalse(out["ok"])
        self.assertEqual(out["failed"]["check"], "missing_brief")
        self.assertNotIn("Traceback", stderr)
        # Android: Usage do perfil (each_sha ausente) -> exit 2 + JSON.
        self.minimal_config()
        code, out, stderr = self.run_script(
            "open", "--run", str(self.run_dir), "--unit", "US-001"
        )
        self.assertEqual(code, 2, out)
        self.assertFalse(out["ok"])
        self.assertIn("delivery.android.each_sha", out["failed"]["detail"])
        self.assertNotIn("Traceback", stderr)

    def test_script_captures_standard_fail_and_usage_as_json(self):
        # Standard: Fail do perfil (merge sem PR) -> exit 1 + JSON.
        self.ok("open")
        code, out, stderr = self.run_script(
            "merge", "--run", str(self.run_dir), "--unit", "US-001"
        )
        self.assertEqual(code, 1, out)
        self.assertFalse(out["ok"])
        self.assertEqual(out["failed"]["check"], "no_pr")
        self.assertNotIn("Traceback", stderr)
        # Standard: Usage do perfil (bootstrap com aspas inválidas) -> exit 2 + JSON.
        fixture = (Path(__file__).resolve().parent / "fixtures" / "ios-android.skipper.toml").read_text(encoding="utf-8")
        self.write_config(
            fixture.replace('bootstrap = ["make gen"]', "bootstrap = ['\"sem-fim']")
        )
        code, out, stderr = self.run_script(
            "open", "--run", str(self.run_dir), "--unit", "US-002"
        )
        self.assertEqual(code, 2, out)
        self.assertFalse(out["ok"])
        self.assertIn("verify.bootstrap", out["failed"]["detail"])
        self.assertNotIn("Traceback", stderr)


class InterfaceCompatibilityTests(DeliveryProfilesBase):
    def test_explicit_aliases_and_absent_names_raise_attribute_error(self):
        for name in (
            "merge_android", "observe_integration", "checked_final_review",
            "cleanup", "android_merge_receipt", "corrective_receipt",
            "checked_test_gate", "require_design_approval", "android_pr",
            "cleanup_merged_android", "sweep_merged_android_caches",
            "gradle_cache_processes", "_wait_gradle_cache_idle",
        ):
            self.assertTrue(hasattr(sk_unit, name), name)
        for name in ("urlparse", "capture_result", "DeliveryProfile", "nao_existe"):
            with self.assertRaises(AttributeError):
                getattr(sk_unit, name)

    def test_observe_delivery_is_the_uniform_patch_point_for_pr(self):
        wt = self.opened()
        self.commit(wt)
        self.ok("publish")
        body = self.root / "body.md"
        body.write_text("corpo")
        seen = []

        def spy(ctx):
            seen.append(ctx.unit_id)

        with mock.patch.object(sk_unit, "observe_delivery", spy):
            self.ok("pr", "US-001", "--title", "t", "--body-file", str(body))
        self.assertEqual(seen, ["US-001"])

    def test_checklist_empty_falls_back_to_default(self):
        from delivery_profiles.android_candidate import android_qa_checklist

        items = android_qa_checklist({"delivery": {"android": {"qa_checklist": []}}})
        self.assertEqual(len(items), 3)
        self.assertEqual(items[0]["item"], "PR/worktree da branch Android")


class CoreHasNoAndroidBranchesTests(unittest.TestCase):
    def test_sk_unit_has_no_android_platform_branch_outside_allowlist(self):
        text = (SCRIPTS / "sk_unit.py").read_text(encoding="utf-8")
        platform_matches = re.findall(
            r'platform\s*==\s*["\']android["\']', text
        )
        android_names = set(re.findall(r"\b\w+_android\w*\b", text))
        android_defs = set(
            re.findall(r"^def\s+(\w*_android\w*)\s*\(", text, re.MULTILINE)
        )
        self.assertEqual(platform_matches, [])
        self.assertEqual(android_defs - ANDROID_BRANCH_ALLOWLIST, set())
        self.assertEqual(android_names - ANDROID_BRANCH_ALLOWLIST, set())
        self.assertEqual(android_names, ANDROID_BRANCH_ALLOWLIST)


if __name__ == "__main__":
    unittest.main()
