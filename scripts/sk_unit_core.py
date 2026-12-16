"""Núcleo mínimo compartilhado entre `sk_unit.py` e os perfis de entrega.

Vive em módulo próprio para que exceções (`Fail`/`Usage`) e o executor `run` sejam a mesma
classe/função mesmo quando `sk_unit.py` é executado como script (`__main__`). O ponto único
de patch dos perfis continua sendo o módulo `sk_unit` (documentado no docstring de lá).
"""

from __future__ import annotations

import os
import subprocess


class Fail(Exception):
    """Checagem do procedimento falhou (exit 1)."""

    def __init__(self, check: str, detail: str, **extra):
        super().__init__(detail)
        self.check, self.detail, self.extra = check, detail, extra


class Usage(Exception):
    """Erro de uso ou de ambiente (exit 2)."""


def run(cmd, cwd=None, timeout=300, env=None):
    """Único ponto de execução de processos externos (git/gh/make). Sem shell."""
    full_env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_EDITOR="true", GH_PROMPT_DISABLED="1")
    if env:
        full_env.update(env)
    try:
        return subprocess.run(
            list(cmd), cwd=str(cwd) if cwd else None, capture_output=True, text=True,
            timeout=timeout, env=full_env,
        )
    except FileNotFoundError as exc:
        raise Usage(f"comando não encontrado: {cmd[0]} ({exc})")
    except subprocess.TimeoutExpired:
        raise Usage(f"tempo esgotado: {' '.join(map(str, cmd))}")
