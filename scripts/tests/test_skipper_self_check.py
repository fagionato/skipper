#!/usr/bin/env python3
"""Aviso de Skipper desatualizado no pré-voo e na confirmação do `continuar`."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import sk_state  # noqa: E402

DOCTOR = SCRIPTS / "sk_doctor.py"
STATE = SCRIPTS / "sk_state.py"


def clean_env(home, **extra):
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ("HOME", "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL")
        and not key.startswith(("SKIPPER_", "ACHEI_", "MUSE_", "DSH_"))
    }
    env["HOME"] = str(home)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["SKIPPER_NOTIFY_DISABLED"] = "1"
    env.update({key: str(value) for key, value in extra.items()})
    return env


def git(repo, *args, env):
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} falhou: {proc.stdout}\n{proc.stderr}"
        )
    return proc.stdout.strip()


def commit_file(repo, name, content, env):
    (repo / name).write_text(content, encoding="utf-8")
    git(repo, "add", name, env=env)
    git(
        repo,
        "-c",
        "user.name=Teste",
        "-c",
        "user.email=teste@example.test",
        "commit",
        "-qm",
        name,
        env=env,
    )


def make_clone_case(root):
    root = Path(root)
    home = root / "home"
    home.mkdir()
    env = clean_env(home)
    bare = root / "origin.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(bare)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    seed = root / "seed"
    seed.mkdir()
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(seed)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    commit_file(seed, "base.txt", "base\n", env)
    git(seed, "remote", "add", "origin", str(bare), env=env)
    git(seed, "push", "-q", "-u", "origin", "main", env=env)
    clone = root / "skipper"
    subprocess.run(
        ["git", "clone", "-q", str(bare), str(clone)],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    for index in range(1, 3):
        commit_file(seed, f"commit-{index}.txt", f"{index}\n", env)
    git(seed, "push", "-q", "origin", "main", env=env)
    return env, bare, seed, clone


def split_confirmation(stdout):
    marker = stdout.rindex("\n{\n")
    return stdout[:marker], json.loads(stdout[marker + 1:])


def run_script(name, *args, env):
    return subprocess.run(
        [sys.executable, "-B", str(name), *[str(arg) for arg in args]],
        capture_output=True,
        text=True,
        env=env,
    )


def make_run(root, name="run-selfcheck"):
    run_dir = Path(root) / name
    run_dir.mkdir()
    sk_state.save_state(
        run_dir,
        {
            "schema": 1,
            "run_id": name,
            "status": "running",
            "scope": {"input": "teste self-check", "kind": "single"},
            "repo": {"canonical_dir": str(Path(root) / "projeto")},
            "queue": [{
                "id": "US-1",
                "title": "Unidade",
                "status": "pending",
            }],
            "profile": {
                "harness": "claude",
                "roles": {
                    "orchestrator": {
                        "model": "claude-opus-5-5",
                        "effort": "medium",
                    },
                },
            },
            "orchestrator": {
                "harness": "claude",
                "session_id": "ses-selfcheck",
                "model": "claude-opus-5-5",
                "effort": "medium",
            },
            "decisions": [],
            "constraints": [],
        },
    )
    return run_dir


class SelfCheckCliTests(unittest.TestCase):
    def test_behind_up_to_date_and_unverified_are_warnings_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, _bare, _seed, clone = make_clone_case(tmp)
            head_before = git(clone, "rev-parse", "HEAD", env=env)

            behind = run_script(
                DOCTOR, "self-check", "--repo", clone, "--json", env=env
            )
            self.assertEqual(behind.returncode, 0, behind.stderr)
            payload = json.loads(behind.stdout)
            self.assertEqual(payload["status"], "behind")
            self.assertEqual(payload["behind"], 2)
            self.assertTrue(payload["warning"])
            self.assertIn("Skipper 2 commits atrás", payload["message"])
            self.assertIn(str(clone), payload["message"])
            self.assertIn("pull --ff-only origin main", payload["message"])
            self.assertEqual(
                payload["pull_command"],
                f"git -C {clone} pull --ff-only origin main",
            )
            # Só aviso: o helper nunca faz pull nem mexe no clone.
            self.assertEqual(git(clone, "rev-parse", "HEAD", env=env), head_before)

            via_env = run_script(
                DOCTOR,
                "self-check",
                "--json",
                env=dict(env, SKIPPER_SELF_CHECK_ROOT=str(clone)),
            )
            self.assertEqual(via_env.returncode, 0, via_env.stderr)
            via_env_payload = json.loads(via_env.stdout)
            self.assertEqual(via_env_payload["status"], "behind")
            self.assertEqual(via_env_payload["root"], str(clone))

            human = run_script(DOCTOR, "self-check", "--repo", clone, env=env)
            self.assertEqual(human.returncode, 0, human.stderr)
            self.assertIn("Skipper 2 commits atrás", human.stdout)
            self.assertIn(f"git -C {clone} pull --ff-only origin main", human.stdout)

            git(clone, "pull", "-q", "--ff-only", "origin", "main", env=env)
            updated = run_script(
                DOCTOR, "self-check", "--root", clone, "--json", env=env
            )
            self.assertEqual(updated.returncode, 0, updated.stderr)
            updated_payload = json.loads(updated.stdout)
            self.assertEqual(updated_payload["status"], "up_to_date")
            self.assertEqual(updated_payload["behind"], 0)
            self.assertFalse(updated_payload["warning"])
            self.assertIn("atualizado", updated_payload["message"])
            self.assertIsNone(updated_payload["pull_command"])

            # Sem rede (remote inalcançável): aviso de "não verificado", exit 0.
            git(
                clone,
                "remote",
                "set-url",
                "origin",
                str(Path(tmp) / "remote-inexistente.git"),
                env=env,
            )
            offline = run_script(DOCTOR, "self-check", "--repo", clone, env=env)
            self.assertEqual(offline.returncode, 0, offline.stderr)
            self.assertIn("não verificado", offline.stdout)
            offline_json = run_script(
                DOCTOR, "self-check", "--repo", clone, "--json", env=env
            )
            self.assertEqual(offline_json.returncode, 0, offline_json.stderr)
            offline_payload = json.loads(offline_json.stdout)
            self.assertEqual(offline_payload["status"], "unverified")
            self.assertTrue(offline_payload["warning"])
            self.assertIn("não verificado", offline_payload["message"])
            self.assertIsNone(offline_payload["behind"])


class SelfCheckEdgeCasesTests(unittest.TestCase):
    def test_ahead_is_not_behind_and_diverged_mentions_extra_commits(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, _bare, _seed, clone = make_clone_case(tmp)
            # Clone atrasado 2 e com 1 commit local: branch divergente.
            commit_file(clone, "local.txt", "local\n", env)
            diverged = run_script(
                DOCTOR, "self-check", "--repo", clone, "--json", env=env
            )
            self.assertEqual(diverged.returncode, 0, diverged.stderr)
            payload = json.loads(diverged.stdout)
            self.assertEqual(payload["status"], "behind")
            self.assertEqual((payload["behind"], payload["ahead"]), (2, 1))
            self.assertIn("Skipper 2 commits atrás", payload["message"])
            self.assertIn("divergente", payload["message"])
            self.assertEqual(payload["pull_command"], f"git -C {clone} pull --ff-only origin main")

            # Atualizado (origin/main ancestral) com commit local à frente: sem aviso.
            git(
                clone,
                "reset",
                "-q",
                "--hard",
                "origin/main",
                env=env,
            )
            commit_file(clone, "local-only.txt", "local\n", env)
            ahead = run_script(
                DOCTOR, "self-check", "--repo", clone, "--json", env=env
            )
            self.assertEqual(ahead.returncode, 0, ahead.stderr)
            ahead_payload = json.loads(ahead.stdout)
            self.assertEqual(ahead_payload["status"], "up_to_date")
            self.assertEqual((ahead_payload["behind"], ahead_payload["ahead"]), (0, 1))
            self.assertFalse(ahead_payload["warning"])
            self.assertNotIn("atrás", ahead_payload["message"])
            self.assertIsNone(ahead_payload["pull_command"])


class ConfirmResumeSelfCheckTests(unittest.TestCase):
    def test_confirmation_shows_behind_warning_with_absolute_pull(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, _bare, _seed, clone = make_clone_case(tmp)
            head_before = git(clone, "rev-parse", "HEAD", env=env)
            run_dir = make_run(tmp)
            proc = run_script(
                STATE,
                "confirm-resume",
                "--run",
                run_dir,
                "--skipper-root",
                clone,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            text, payload = split_confirmation(proc.stdout)
            self.assertIn("Skipper 2 commits atrás", text)
            self.assertIn(
                f"git -C {clone} pull --ff-only origin main",
                text,
            )
            check = payload["skipper_self_check"]
            self.assertEqual(check["status"], "behind")
            self.assertEqual(check["behind"], 2)
            self.assertEqual(check["root"], str(clone))
            # Confirmação segue normalmente: aviso não bloqueia nem faz pull.
            state = sk_state.load_state(run_dir)
            self.assertEqual(state["status"], "waiting_user")
            self.assertEqual(state["waiting"]["reason"], "resume_confirm")
            self.assertEqual(git(clone, "rev-parse", "HEAD", env=env), head_before)

    def test_confirmation_is_clean_when_up_to_date_and_warns_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            env, _bare, _seed, clone = make_clone_case(tmp)
            git(clone, "pull", "-q", "--ff-only", "origin", "main", env=env)
            run_dir = make_run(tmp, "run-updated")
            proc = run_script(
                STATE,
                "confirm-resume",
                "--run",
                run_dir,
                "--skipper-root",
                clone,
                env=env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            text, payload = split_confirmation(proc.stdout)
            self.assertNotIn("atrás", text)
            self.assertNotIn("não verificado", text)
            self.assertEqual(
                payload["skipper_self_check"]["status"], "up_to_date"
            )
            self.assertEqual(sk_state.load_state(run_dir)["status"], "waiting_user")

            git(
                clone,
                "remote",
                "set-url",
                "origin",
                str(Path(tmp) / "sem-rede.git"),
                env=env,
            )
            offline_run = make_run(tmp, "run-offline")
            offline = run_script(
                STATE,
                "confirm-resume",
                "--run",
                offline_run,
                "--skipper-root",
                clone,
                env=env,
            )
            self.assertEqual(offline.returncode, 0, offline.stderr)
            offline_text, offline_payload = split_confirmation(offline.stdout)
            self.assertIn("não verificado", offline_text)
            self.assertEqual(
                offline_payload["skipper_self_check"]["status"], "unverified"
            )
            # "não verificado" também é só aviso: não bloqueia a confirmação.
            self.assertEqual(
                sk_state.load_state(offline_run)["status"], "waiting_user"
            )


if __name__ == "__main__":
    unittest.main()
