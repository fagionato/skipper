#!/usr/bin/env python3
"""Sonda única de sandbox-exec aninhado para as suítes de teste dos runners.

Dentro do sandbox do implementador (runner OpenCode), lançar `sandbox-exec` de novo é negado
com Operation not permitted. Os testes que lançam sandbox de verdade (runner Codex de
implementação; perfis gerados nos testes do runner OpenCode) sondam aqui uma única vez por
processo e viram skip nomeado quando o aninhamento é indisponível — fora do sandbox a sonda
passa e os testes rodam normalmente (BUG-294).
"""

import shutil
import subprocess
import sys

_cache = None


def nested_sandbox_available() -> bool:
    """True se `sandbox-exec` pode ser lançado neste ambiente (cacheado por processo)."""
    global _cache
    if _cache is None:
        ok = False
        if sys.platform == "darwin" and shutil.which("sandbox-exec"):
            try:
                proc = subprocess.run(
                    ["sandbox-exec", "-p", "(version 1)(allow default)",
                     sys.executable, "-c", "pass"],
                    capture_output=True, timeout=30)
                ok = proc.returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                ok = False
        _cache = ok
    return _cache


def skip_if_nested_sandbox_unavailable(test):
    """Pula `test` (unittest.TestCase) quando o sandbox aninhado é indisponível."""
    if not nested_sandbox_available():
        test.skipTest("sandbox-exec aninhado indisponível neste ambiente "
                      "(dentro do sandbox do implementador ele é negado; BUG-294)")
