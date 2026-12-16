"""Suíte de testes do Skipper.

Fail-safe: por padrão os testes não podem enviar Telegram de verdade (o valor é
herdado por subprocessos). Testes que precisam exercitar o caminho real usam um
`curl` falso e removem explicitamente `SKIPPER_NOTIFY_DISABLED` do ambiente.
"""

from . import _failsafe  # noqa: F401
