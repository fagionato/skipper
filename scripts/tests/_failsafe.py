"""Fail-safe compartilhado: testes nunca enviam notificações reais por padrão."""

import os

os.environ.setdefault("SKIPPER_NOTIFY_DISABLED", "1")
