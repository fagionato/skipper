#!/usr/bin/env python3
"""`notify.sh`: prefixo multi-projeto, config com fallback, token e tópico do Telegram."""

try:
    from . import _failsafe  # noqa: F401
except ImportError:
    import _failsafe  # noqa: F401

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
NOTIFY = SCRIPTS / "notify.sh"


def base_env(home, **extra):
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("SKIPPER_", "ACHEI_")) and key != "HOME"
    }
    env["HOME"] = str(home)
    env.update({key: str(value) for key, value in extra.items()})
    return env


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def fake_curl(directory):
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "curl"
    script.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$@" > "$FAKE_CURL_LOG"\n'
        'printf \'{"ok":true}\'\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


class NotifyTests(unittest.TestCase):
    def test_dry_run_shows_project_prefix_and_topic_from_state_and_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            run = Path(tmp) / "run"
            run.mkdir()
            write_json(run / "state.json", {"project": {"id": "demo", "name": "DemoApp"}})
            write_json(
                home / ".config/secretaria/skipper-notify.json",
                {"telegram": {"chat_id": "123", "projects": {"demo": {"message_thread_id": "77"}}}},
            )
            result = subprocess.run(
                [
                    "bash", str(NOTIFY), "--run", str(run), "--tag", "alerta",
                    "--message", "oi", "--dry-run",
                ],
                env=base_env(home),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("projeto=DemoApp", result.stdout)
            self.assertIn("prefixo=[DemoApp · skipper] alerta", result.stdout)
            self.assertIn("tópico=77", result.stdout)
            self.assertIn("[DemoApp · skipper] alerta · oi", result.stdout)

    def test_project_flag_overrides_state_and_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            run = Path(tmp) / "run"
            run.mkdir()
            write_json(run / "state.json", {"project": {"id": "demo", "name": "DemoApp"}})
            write_json(
                home / ".config/secretaria/skipper-notify.json",
                {"telegram": {"chat_id": "123", "projects": {"demo": {"message_thread_id": "77"}}}},
            )
            result = subprocess.run(
                [
                    "bash", str(NOTIFY), "--run", str(run), "--project", "Outro",
                    "--tag", "evento", "--message", "texto", "--dry-run",
                ],
                env=base_env(home),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("projeto=Outro", result.stdout)
            self.assertIn("prefixo=[Outro · skipper] evento", result.stdout)
            self.assertIn("tópico=nenhum", result.stdout)

    def test_discover_chat_keeps_the_effective_legacy_token_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            legacy = home / ".config/secretaria/telegram-achei.token"
            legacy.parent.mkdir(parents=True)
            legacy.write_text("123:legacy\n", encoding="utf-8")
            bin_dir = root / "bin"
            bin_dir.mkdir()
            curl = bin_dir / "curl"
            curl.write_text(
                "#!/bin/sh\n"
                'case "$*" in\n'
                '  *getUpdates*) printf \'%s\' \'{"ok":true,"result":[{"message":{"chat":{"id":987654}}}]}\' ;;\n'
                '  *) printf \'%s\' \'{"ok":true}\' ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            curl.chmod(0o755)
            env = base_env(home, PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
            result = subprocess.run(
                ["bash", str(NOTIFY), "discover-chat"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            config_path = home / ".config/secretaria/skipper-notify.json"
            config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(config["telegram"]["chat_id"], "987654")
            self.assertEqual(Path(config["telegram"]["token_file"]), legacy)
            self.assertTrue(Path(config["telegram"]["token_file"]).is_file())
            dry = subprocess.run(
                ["bash", str(NOTIFY), "--project", "Demo", "--tag", "t",
                 "--message", "m", "--dry-run"],
                env=base_env(home),
                capture_output=True,
                text=True,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)
            self.assertIn("token=presente", dry.stdout)

    def test_help_shows_the_full_header_including_fallback_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                ["bash", str(NOTIFY), "--help"],
                env=base_env(Path(tmp) / "home"),
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.returncode, 2)
        self.assertIn("(ACHEI_* continua aceito como fallback).", result.stdout)

    def test_legacy_config_file_is_used_when_new_one_does_not_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            write_json(
                home / ".config/secretaria/achei-execucao-notify.json",
                {"telegram": {"chat_id": "999"}, "local": {"enabled": False}},
            )
            result = subprocess.run(
                ["bash", str(NOTIFY), "--project", "Proj", "--tag", "t", "--message", "m", "--dry-run"],
                env=base_env(home),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Telegram=configurado", result.stdout)
            self.assertIn("prefixo=[Proj · skipper] t", result.stdout)

    def test_mac_notification_title_uses_the_same_project_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            run = root / "run"
            run.mkdir()
            write_json(run / "state.json", {"project": {"id": "demo", "name": "DemoApp"}})
            write_json(
                home / ".config/secretaria/skipper-notify.json",
                {"telegram": {}, "local": {"enabled": True}},
            )
            bin_dir = root / "bin"
            bin_dir.mkdir()
            script = bin_dir / "osascript"
            script.write_text(
                '#!/bin/sh\nprintf \'%s\\n\' "$@" > "$FAKE_OSASCRIPT_LOG"\n',
                encoding="utf-8",
            )
            script.chmod(0o755)
            log = root / "osascript.log"
            result = subprocess.run(
                [
                    "bash", str(NOTIFY), "--run", str(run), "--tag", "alerta",
                    "--message", "oi",
                ],
                env=base_env(
                    home,
                    PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                    FAKE_OSASCRIPT_LOG=str(log),
                ),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            call = log.read_text(encoding="utf-8")
            self.assertIn('[DemoApp · skipper] alerta', call)
            self.assertIn("display notification", call)

    def test_token_file_precedence_is_env_then_config_then_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            run = root / "run"
            run.mkdir()
            write_json(run / "state.json", {"project": {"id": "demo", "name": "DemoApp"}})
            bin_dir = root / "bin"
            fake_curl(bin_dir)
            log = root / "curl.log"
            conf_dir = home / ".config/secretaria"
            token_conf = root / "token-conf"
            token_env = root / "token-env"
            token_default = conf_dir / "telegram-skipper.token"
            token_conf.write_text("111:fromconfig\n", encoding="utf-8")
            token_env.write_text("222:fromenv\n", encoding="utf-8")
            token_default.parent.mkdir(parents=True, exist_ok=True)
            token_default.write_text("333:fromdefault\n", encoding="utf-8")
            config = {
                "telegram": {
                    "chat_id": "42",
                    "token_file": str(token_conf),
                    "projects": {"demo": {"message_thread_id": "77"}},
                },
                "local": {"enabled": False},
            }
            write_json(conf_dir / "skipper-notify.json", config)

            def send(extra_env=None):
                log.unlink(missing_ok=True)
                env = base_env(
                    home,
                    PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                    FAKE_CURL_LOG=str(log),
                    **(extra_env or {}),
                )
                result = subprocess.run(
                    [
                        "bash", str(NOTIFY), "--run", str(run), "--tag", "alerta",
                        "--message", "oi", "--no-local",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return log.read_text(encoding="utf-8")

            call = send({"SKIPPER_TELEGRAM_TOKEN_FILE": str(token_env)})
            self.assertIn("/bot222:fromenv/sendMessage", call)
            self.assertIn("message_thread_id=77", call)
            self.assertIn("chat_id=42", call)
            self.assertIn("[DemoApp · skipper] alerta\noi", call)

            call = send()
            self.assertIn("/bot111:fromconfig/sendMessage", call)

            del config["telegram"]["token_file"]
            write_json(conf_dir / "skipper-notify.json", config)
            call = send()
            self.assertIn("/bot333:fromdefault/sendMessage", call)

            (conf_dir / "skipper-notify.json").unlink()
            write_json(conf_dir / "achei-execucao-notify.json", config)
            call = send({"ACHEI_TELEGRAM_TOKEN_FILE": str(token_env)})
            self.assertIn("/bot222:fromenv/sendMessage", call)


    def test_state_without_project_thread_has_no_topic_and_keeps_project_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            run = Path(tmp) / "run"
            run.mkdir()
            write_json(run / "state.json", {"project": {"id": "demo", "name": "DemoApp"}})
            write_json(
                home / ".config/secretaria/skipper-notify.json",
                {"telegram": {"chat_id": "123"}, "local": {"enabled": False}},
            )
            result = subprocess.run(
                [
                    "bash", str(NOTIFY), "--run", str(run), "--tag", "alerta",
                    "--message", "oi", "--dry-run",
                ],
                env=base_env(home),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("projeto=DemoApp", result.stdout)
            self.assertIn("tópico=nenhum", result.stdout)


    def test_dry_run_project_flag_prints_exact_prefix_for_relatorio(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            result = subprocess.run(
                [
                    "bash", str(NOTIFY), "--dry-run", "--project", "Projeto Exemplo",
                    "--tag", "unidade concluída", "--message", "Tudo pronto",
                ],
                env=base_env(home),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(
                "projeto=Projeto Exemplo · prefixo=[Projeto Exemplo · skipper] unidade concluída",
                result.stdout,
            )
            self.assertIn("[Projeto Exemplo · skipper] unidade concluída · Tudo pronto", result.stdout)

    def test_run_resolves_project_label_and_topic_from_adapter_notify_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            repo = root / "repo"
            run = root / "run"
            repo.mkdir()
            run.mkdir()
            (repo / ".skipper.toml").write_text(
                '[project]\nid = "demo"\nname = "Demo"\n\n'
                '[notify]\nproject_label = "Rótulo do Repo"\ntelegram_thread_id = 55\n',
                encoding="utf-8",
            )
            write_json(run / "state.json", {
                "project": {"id": "demo", "name": "Demo"},
                "repo": {"canonical_dir": str(repo)},
            })
            write_json(
                home / ".config/secretaria/skipper-notify.json",
                {"telegram": {"chat_id": "123"}, "local": {"enabled": False}},
            )
            result = subprocess.run(
                [
                    "bash", str(NOTIFY), "--run", str(run), "--tag", "evento",
                    "--message", "oi", "--dry-run",
                ],
                env=base_env(home),
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("projeto=Rótulo do Repo", result.stdout)
            self.assertIn("prefixo=[Rótulo do Repo · skipper] evento", result.stdout)
            self.assertIn("tópico=55", result.stdout)

    def test_require_telegram_returns_nonzero_on_telegram_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            curl = bin_dir / "curl"
            curl.write_text(
                "#!/bin/sh\nprintf '%s' '{\"ok\":false,\"description\":\"falha\"}'\n",
                encoding="utf-8",
            )
            curl.chmod(0o755)
            token = root / "token"
            token.write_text("111:fromfile\n", encoding="utf-8")
            write_json(
                home / ".config/secretaria/skipper-notify.json",
                {
                    "telegram": {"chat_id": "42", "token_file": str(token)},
                    "local": {"enabled": False},
                },
            )
            env = base_env(
                home,
                PATH=f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            )
            ok = subprocess.run(
                ["bash", str(NOTIFY), "--project", "Demo", "--tag", "t",
                 "--message", "m", "--require-telegram", "--no-local"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(ok.returncode, 0)
            dry = subprocess.run(
                ["bash", str(NOTIFY), "--project", "Demo", "--tag", "t",
                 "--message", "m", "--require-telegram", "--dry-run", "--no-local"],
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(dry.returncode, 0, dry.stderr)


    def test_topic_lookup_uses_project_name_not_project_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            repo = root / "repo"
            run = root / "run"
            repo.mkdir()
            run.mkdir()
            (repo / ".skipper.toml").write_text(
                '[project]\nid = "demo"\nname = "Demo Real"\n\n'
                '[notify]\nproject_label = "Rótulo"\n',
                encoding="utf-8",
            )
            write_json(run / "state.json", {
                "project": {"id": "demo", "name": "Demo Real"},
                "repo": {"canonical_dir": str(repo)},
            })
            write_json(home / ".config/secretaria/skipper-notify.json", {
                "telegram": {"chat_id": "123", "projects": {
                    "Demo Real": {"message_thread_id": "88"},
                }},
                "local": {"enabled": False},
            })
            result = subprocess.run(
                ["bash", str(NOTIFY), "--run", str(run), "--tag", "evento",
                 "--message", "oi", "--dry-run"],
                env=base_env(home), capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("projeto=Rótulo", result.stdout)
            self.assertIn("tópico=88", result.stdout)

    def test_notify_log_failure_does_not_leak_token_file_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            run = root / "run"
            run.mkdir()
            token_path = root / "segredo.token"
            write_json(run / "state.json", {"project": {"id": "demo", "name": "Demo"}})
            write_json(home / ".config/secretaria/skipper-notify.json", {
                "telegram": {"chat_id": "42", "token_file": str(token_path)},
                "local": {"enabled": False},
            })
            result = subprocess.run(
                ["bash", str(NOTIFY), "--run", str(run), "--tag", "alerta",
                 "--message", "oi", "--no-local", "--require-telegram"],
                env=base_env(home), capture_output=True, text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            log = (run / "notify.log").read_text(encoding="utf-8")
            self.assertIn("token do bot ausente/vazio", log)
            self.assertNotIn(str(token_path), log)
            self.assertNotIn("segredo.token", log)

    def test_invalid_adapter_notify_config_logs_once_and_keeps_state_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            repo = root / "repo"
            run = root / "run"
            repo.mkdir()
            run.mkdir()
            (repo / ".skipper.toml").write_text(
                '[project]\nid = "demo"\nname = "Demo"\n\n'
                '[notify]\ndesconhecido = 1\n',
                encoding="utf-8",
            )
            write_json(run / "state.json", {
                "project": {"id": "demo", "name": "Demo"},
                "repo": {"canonical_dir": str(repo)},
            })
            write_json(home / ".config/secretaria/skipper-notify.json", {
                "telegram": {"chat_id": "123"}, "local": {"enabled": False},
            })
            env = base_env(home)
            for _ in range(2):
                result = subprocess.run(
                    ["bash", str(NOTIFY), "--run", str(run), "--tag", "evento",
                     "--message", "oi", "--dry-run"],
                    env=env, capture_output=True, text=True,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("projeto=Demo", result.stdout)
            log = (run / "notify.log").read_text(encoding="utf-8")
            self.assertEqual(log.count("config: [notify] inválida:"), 1)
            self.assertIn("notify.desconhecido", log)


if __name__ == "__main__":
    unittest.main()
