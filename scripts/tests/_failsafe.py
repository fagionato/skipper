"""Fail-safe compartilhado: testes nunca enviam notificações reais nem consultam CLIs de modelos."""

import os

os.environ.setdefault("SKIPPER_NOTIFY_DISABLED", "1")
os.environ.setdefault("SKIPPER_MODEL_UPDATES", "off")
