#!/usr/bin/env python3
"""Linhas de modelo e versão mais recente por CLI (D33).

Linha = provider + nome sem os números de versão: `claude-opus-5-5` e `claude-opus-5-6` são a mesma
linha; `glm-5.3-flash` e `glm-5.3` não são. Os modelos de `profiles/agents.toml` e do adaptador são
a versão **mínima**: ao resolver o perfil de um run novo, cada papel sobe para a maior versão da
mesma linha no catálogo do CLI que vai executá-lo. Nunca troca de linha, provider, esforço ou
runner, e nunca desce de versão.

`SKIPPER_MODEL_UPDATES=off` desliga a consulta (a suíte de testes usa). Falha de catálogo é erro.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# CLI pode travar de vez em quando (visto no `opencode models`, 2026-12-29): tentativas curtas.
TIMEOUT_S = 25
ATTEMPTS = 3
OPENCODE_READS = 3
# Versão: `5`, `5.3`, `v4.1`, `k3.2`. Data de snapshot (6+ dígitos) não é versão.
_VERSION = re.compile(r"[a-z]?(\d{1,3}(?:\.\d{1,3})*)")
_DATE = re.compile(r"\d{6,}")
_AGY_EFFORT = re.compile(r"-(none|low|medium|high|xhigh|max)$")
# O DSH não lista modelos; ele usa os mesmos providers (`provider/model`) do OpenCode.
_CATALOG_OF = {"dsh": "opencode"}
_ENV_BIN = {"agy": "SKIPPER_AGY", "muse": "SKIPPER_MUSE"}


class ModelsError(ValueError):
    """Catálogo indisponível ou ilegível (falha fechado)."""


def enabled() -> bool:
    return os.environ.get("SKIPPER_MODEL_UPDATES", "").strip().lower() != "off"


def parse(model: str) -> tuple[tuple, tuple]:
    """`(linha, versão)`; a versão é tupla de inteiros, vazia quando o nome não tem número."""
    provider, _, name = str(model).strip().lower().rpartition("/")
    line, version = [], []
    for token in name.split("-"):
        match = _VERSION.fullmatch(token)
        if match:
            version.extend(int(part) for part in match.group(1).split("."))
        elif not _DATE.fullmatch(token):
            line.append(token)
    while version and version[-1] == 0:
        version.pop()  # 6 e 6.0 são a mesma versão
    return (provider, *line), tuple(version)


def same_line_or_newer(model: str, minimum: str) -> bool:
    line, version = parse(model)
    minimum_line, minimum_version = parse(minimum)
    return line == minimum_line and version >= minimum_version


def _execute(argv, timeout=TIMEOUT_S) -> str:
    """Único ponto de subprocess (substituído nos testes)."""
    name = argv[0]
    binary = os.environ.get(_ENV_BIN.get(name, ""), "").strip() or shutil.which(name)
    if not binary and name == "agy":
        local = Path.home() / ".local" / "bin" / "agy"
        binary = str(local) if local.is_file() else None
    if not binary:
        raise ModelsError(f"{name} não encontrado no PATH")
    proc = None
    with tempfile.TemporaryDirectory(prefix="sk-models-") as tmp:
        for _ in range(ATTEMPTS):
            try:
                proc = subprocess.run(
                    [binary, *argv[1:]], capture_output=True, text=True, timeout=timeout,
                    stdin=subprocess.DEVNULL, cwd=tmp,
                )
                break
            except subprocess.TimeoutExpired:
                continue
            except OSError as exc:
                raise ModelsError(f"{name}: {type(exc).__name__}") from exc
    if proc is None:
        raise ModelsError(f"{name} não respondeu em {ATTEMPTS} tentativas de {timeout}s")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise ModelsError(f"{name} saiu com {proc.returncode}: {(detail or ['sem mensagem'])[-1][:200]}")
    return proc.stdout


def _claude(model: str) -> dict:
    # O CLI não lista modelos: o atalho da linha (`opus`, `sonnet`...) abre a versão mais recente.
    line, _ = parse(model)
    alias = line[-1]
    data = json.loads(_execute([
        "claude", "-p", "Responda apenas OK", "--model", alias, "--output-format", "json",
        "--no-session-persistence", "--strict-mcp-config", "--tools", "",
    ]))
    if isinstance(data, list):
        data = data[-1]
    if data.get("is_error"):
        raise ModelsError(f"claude --model {alias}: {str(data.get('result'))[:200]}")
    used = [re.sub(r"\[.*\]$", "", name) for name in data.get("modelUsage") or {}]
    found = {name: None for name in used if parse(name)[0] == line}
    if not found:
        raise ModelsError(f"claude --model {alias} não informou modelo da linha de {model}")
    return found


def _codex() -> dict:
    data = json.loads(_execute(["codex", "debug", "models"]))
    return {
        item["slug"]: {level["effort"] for level in item.get("supported_reasoning_levels") or []} or None
        for item in data["models"] if item.get("visibility") == "list"
    }


def _opencode() -> dict:
    # `--standalone`: sem ele o CLI liga ou reaproveita um serviço persistente. Às vezes a lista sai
    # antes do filtro da conta, com modelos que o `run` recusa ("Model unavailable"); a filtrada é
    # subconjunto dela, então vale só o que aparece em todas as leituras.
    argv = ["opencode", "models", "--standalone"]
    with ThreadPoolExecutor(max_workers=OPENCODE_READS) as pool:
        outputs = list(pool.map(_execute, [argv] * OPENCODE_READS))
    listed = [
        {line.strip() for line in output.splitlines() if re.fullmatch(r"[\w.-]+/\S+", line.strip())}
        for output in outputs
    ]
    return dict.fromkeys(set.intersection(*listed))


def _muse() -> dict:
    lines = (line.strip() for line in _execute(["muse", "exec", "--list-models"]).splitlines())
    return {line: None for line in lines if re.fullmatch(r"[a-z][\w.-]+", line)}


def _antigravity() -> dict:
    found: dict = {}
    for line in _execute(["agy", "models"]).splitlines():
        name = line.split("\t", 1)[0].strip()
        if not re.fullmatch(r"[a-z][\w.-]+", name):
            continue
        match = _AGY_EFFORT.search(name)
        if match:
            efforts = found.setdefault(name[: match.start()], set())
            if efforts is not None:
                efforts.add(match.group(1))
        else:
            found[name] = None
    return found


_LISTS = {"codex": _codex, "opencode": _opencode, "muse": _muse, "antigravity": _antigravity}


def catalog(executor: str, model: str) -> dict:
    """`{modelo: esforços aceitos | None (não informado)}` do CLI que executa o papel."""
    executor = _CATALOG_OF.get(executor, executor)
    try:
        found = _claude(model) if executor == "claude" else _LISTS[executor]()
    except ModelsError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise ModelsError(f"catálogo de {executor} ilegível: {type(exc).__name__}") from exc
    if not found:
        raise ModelsError(f"catálogo de {executor} vazio")
    return found


def pick(model: str, effort: str, available: dict) -> tuple[str, str]:
    """`(modelo, situação)`: `updated`, `current` ou `unavailable` (piso fora do catálogo)."""
    line, version = parse(model)
    candidates = [
        (parse(name)[1], -len(name), name) for name, efforts in available.items()
        if parse(name)[0] == line and (efforts is None or effort in efforts)
    ]
    newer = [item for item in candidates if item[0] > version]
    if newer:
        return max(newer)[2], "updated"
    return model, "current" if any(item[0] == version for item in candidates) else "unavailable"


def upgrade_roles(harness: str, roles: dict) -> list[dict]:
    """Sobe em `roles` os papéis sem override do run; devolve só o que mudou ou está fora do catálogo."""
    wanted = {}
    for role, spec in roles.items():
        if spec.get("override") is True:
            continue  # pedido literal do autor
        executor = _CATALOG_OF.get(spec.get("runner") or harness, spec.get("runner") or harness)
        key = (executor, parse(spec["model"])[0] if executor == "claude" else None)
        wanted[role] = (key, executor)
    samples = {key: (executor, roles[role]["model"]) for role, (key, executor) in wanted.items()}
    if not samples:
        return []
    with ThreadPoolExecutor(max_workers=len(samples)) as pool:
        futures = {key: pool.submit(catalog, *sample) for key, sample in samples.items()}
        errors = {key: str(future.exception()) for key, future in futures.items() if future.exception()}
        if errors:
            raise ModelsError(
                "não foi possível descobrir a versão mais recente dos modelos: "
                + "; ".join(sorted(set(errors.values())))
            )
        catalogs = {key: future.result() for key, future in futures.items()}
    changes = []
    for role, (key, _) in wanted.items():
        spec = roles[role]
        before = spec["model"]
        spec["model"], status = pick(before, spec["effort"], catalogs[key])
        if status != "current":
            changes.append({"role": role, "from": before, "to": spec["model"], "status": status})
    return changes


def latest_or_same(executor: str, model: str, effort: str) -> str:
    """Versão mais recente para probes; sem catálogo mantém o modelo (o probe acusa o problema)."""
    if not enabled():
        return model
    try:
        return pick(model, effort, catalog(executor, model))[0]
    except ModelsError:
        return model
