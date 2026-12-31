#!/usr/bin/env python3
"""Perfis de agentes do Skipper a partir da tabela global `profiles/agents.toml`.

Uso:
  sk_profiles.py resolve --harness <claude|codex|opencode|dsh|muse|antigravity> [--config TOML | --repo DIR] \
      [--override role=...,model=...,effort=...[,runner=...]]... \
      [--override-file JSON] [--override-reason TEXTO]
  sk_profiles.py show [--harness <h>] [--config TOML | --repo DIR] [--override ...]...
  sk_profiles.py check-orchestrator --harness H --model M --effort E \
      [--queue-has-complexo] [--config TOML | --repo DIR]

`resolve` devolve o perfil no formato de `sk_state.py init --profile-file`: os papéis do nível
normal ficam com o nome do papel e os do nível complexo ganham o sufixo `_risk`. O perfil gravado
traz `table_version`/`table_digest` para os runs antigos continuarem lendo o que gravaram.
Os modelos da tabela e do adaptador são a versão mínima (D34): `resolve` sobe cada papel para a
versão mais recente da mesma linha no catálogo do CLI que o executa e lista as mudanças em
`model_updates`; `--pinned` usa as versões escritas. `show` e `check-orchestrator` não consultam CLI.
`--override` (repetível) e `--override-file` aplicam override pontual por papel só neste run,
sobre o perfil resolvido; o papel ganha `override: true`, `override_reason` (texto do autor,
obrigatório) e o override é revalidado por `sk_state.validate_profile` (regras do runner, metadados de família
e validação de modelo/esforço do próprio runner). `orchestrator`/`orchestrator_risk` não aceitam
override (D2/D6). Família desconhecida só é aceita em override validado pelo runner (com runner
declarado; ou nativo do harness OpenCode pelo `check_model` do OpenCode); ela é registrada como
`unknown:<prefixo>`. Nunca altera a tabela nem o adaptador. `check-orchestrator` (D2) nunca
recusa: divergência vira `status: warn` com
saída 0. O orquestrador da tabela é o **recomendado**; o efetivo é a sessão detectada em toda
invocação manual e gravada em `state.orchestrator` (D6).
Falha fechado (saída 2 citando a chave) para harness/papel desconhecido, override inválido ou metadados de família inválidos.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib
import json
import os
import re
import sys
import tomllib
from pathlib import Path

import sk_models

HARNESSES = ("claude", "codex", "opencode", "dsh", "muse", "antigravity")
LEVELS = ("normal", "complexo")
ROLES = ("orchestrator", "implementer", "reviewer", "arbiter", "implementer_fallback")
OVERRIDE_FIELDS = ("model", "effort", "runner")
RUN_OVERRIDE_FIELDS = ("role", "model", "effort", "runner", "reason")
RUNNERS = ("opencode", "codex", "claude", "muse", "antigravity", "dsh")
EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
_ANTIGRAVITY_EFFORT_SUFFIX_RE = re.compile(
    r"-(none|low|medium|high|xhigh|max)$", re.IGNORECASE
)
_OVERRIDE_PAIR_RE = re.compile(r"(?:^|,)\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")
TABLE_PATH = Path(__file__).resolve().parents[1] / "profiles" / "agents.toml"


class ProfileError(ValueError):
    """Tabela ou override inválido (falha fechado, saída 2 na CLI)."""


def _table_path(path=None) -> Path:
    if path is not None:
        return Path(path)
    env = os.environ.get("SKIPPER_AGENTS_TABLE")
    return Path(env) if env else TABLE_PATH


def load_table(path=None) -> dict:
    """Carrega `profiles/agents.toml`, valida a forma e devolve a tabela com o digest do arquivo."""
    table_file = _table_path(path)
    try:
        raw_bytes = table_file.read_bytes()
        data = tomllib.loads(raw_bytes.decode("utf-8"))
    except OSError as exc:
        raise ProfileError(f"não foi possível ler a tabela {table_file}: {exc}") from exc
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ProfileError(f"tabela de agentes inválida em {table_file}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise ProfileError(f"tabela de agentes exige schema = 1 em {table_file}")
    version = data.get("table_version")
    if isinstance(version, bool) or not isinstance(version, (int, str)) or version == "":
        raise ProfileError(f"tabela de agentes sem table_version em {table_file}")
    rank = data.get("rank")
    if not isinstance(rank, dict) or not rank:
        raise ProfileError(f"tabela de agentes sem [rank] em {table_file}")
    for model, value in rank.items():
        if (
            not isinstance(model, str)
            or not model.strip()
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
        ):
            raise ProfileError(f"[rank] inválido para {model!r} em {table_file}")
    agents = data.get("agents")
    if not isinstance(agents, dict) or set(agents) != set(HARNESSES):
        raise ProfileError(
            f"[agents] deve declarar exatamente os harnesses {', '.join(HARNESSES)} em {table_file}"
        )
    for harness, levels in agents.items():
        if not isinstance(levels, dict) or not set(levels) <= set(LEVELS):
            raise ProfileError(f"níveis inválidos em agents.{harness} na tabela {table_file}")
        for level, roles in levels.items():
            if not isinstance(roles, dict) or not roles:
                raise ProfileError(f"agents.{harness}.{level} deve ser tabela não vazia")
            for role, spec in roles.items():
                key = f"agents.{harness}.{level}.{role}"
                if role not in ROLES:
                    raise ProfileError(f"papel desconhecido na chave {key} da tabela {table_file}")
                if not isinstance(spec, dict):
                    raise ProfileError(f"{key} deve ser uma tabela em {table_file}")
                if not all(
                    isinstance(spec.get(field), str) and spec[field].strip()
                    for field in ("model", "effort")
                ):
                    raise ProfileError(f"{key} exige model e effort não vazios em {table_file}")
                extra = set(spec) - {"model", "effort", "runner"}
                if extra:
                    raise ProfileError(
                        f"{key} tem campo(s) desconhecido(s): {', '.join(sorted(extra))}"
                    )
                if "runner" in spec and spec["runner"] not in RUNNERS:
                    raise ProfileError(f"{key}.runner inválido: {spec['runner']!r}")
            try:
                _check_family_pairs(harness, level, roles)
            except ProfileError as exc:
                raise ProfileError(f"{exc} em {table_file}") from exc
    digest = hashlib.sha256(raw_bytes).hexdigest()
    return {
        "schema": 1,
        "table_version": version,
        "digest": digest,
        "table_digest": digest,
        "rank": copy.deepcopy(rank),
        "agents": copy.deepcopy(agents),
    }


def normalize_overrides(raw_agents, table=None) -> dict:
    """Valida `[agents]` (harness × nível × papel × {model, effort, runner}) e devolve cópia limpa."""
    if raw_agents is None:
        return {}
    if not isinstance(raw_agents, dict):
        raise ProfileError("agents deve ser uma tabela")
    if not raw_agents:
        return {}
    table = table if table is not None else load_table()
    normalized = {}
    for harness, levels in raw_agents.items():
        harness_key = f"agents.{harness}"
        if not isinstance(harness, str) or harness not in HARNESSES:
            raise ProfileError(
                f"harness desconhecido na chave {harness_key}: {harness!r} "
                f"(esperado {', '.join(HARNESSES)})"
            )
        if not isinstance(levels, dict) or not levels:
            raise ProfileError(f"{harness_key} deve ser uma tabela não vazia")
        normalized[harness] = {}
        for level, roles in levels.items():
            level_key = f"{harness_key}.{level}"
            if not isinstance(level, str) or level not in LEVELS:
                raise ProfileError(
                    f"nível desconhecido na chave {level_key}: {level!r} "
                    f"(esperado {', '.join(LEVELS)})"
                )
            if not isinstance(roles, dict) or not roles:
                raise ProfileError(f"{level_key} deve ser uma tabela não vazia")
            normalized[harness][level] = {}
            known_roles = table["agents"][harness].get(level, {})
            for role, fields in roles.items():
                role_key = f"{level_key}.{role}"
                if not isinstance(role, str) or role not in ROLES:
                    raise ProfileError(
                        f"papel desconhecido na chave {role_key}: {role!r} "
                        f"(esperado {', '.join(ROLES)})"
                    )
                if role not in known_roles:
                    raise ProfileError(
                        f"papel inexistente no nível {level} do harness {harness}: {role_key}"
                    )
                if not isinstance(fields, dict) or not fields:
                    raise ProfileError(f"{role_key} deve ser uma tabela não vazia")
                clean = {}
                for field, value in fields.items():
                    field_key = f"{role_key}.{field}"
                    if field not in OVERRIDE_FIELDS:
                        raise ProfileError(
                            f"campo desconhecido na chave {field_key}: {field!r} "
                            f"(esperado {', '.join(OVERRIDE_FIELDS)})"
                        )
                    if not isinstance(value, str):
                        raise ProfileError(f"{field_key} deve ser texto")
                    text = value.strip()
                    if field == "runner":
                        if text and text not in RUNNERS:
                            raise ProfileError(
                                f"{field_key} inválido: {value!r} "
                                f"(esperado {', '.join(RUNNERS)} ou vazio para nativo)"
                            )
                    elif not text:
                        raise ProfileError(f"{field_key} não pode ser vazio")
                    clean[field] = text
                normalized[harness][level][role] = clean
    return normalized


def model_family(model: str) -> str:
    """Família = provedor/linha; modelo fora das famílias conhecidas vira `unknown:<prefixo>`.

    O prefixo é o primeiro segmento alfanumérico do nome do modelo (sem provider), em minúsculas:
    `foo-1.0` → `unknown:foo`; `acme/foo-2` → `unknown:foo`. Quem chama decide se família
    desconhecida é aceitável (`_role_family`: override validado por runner declarado ou OpenCode nativo).
    """
    if not isinstance(model, str) or not model.strip():
        raise ProfileError(f"modelo inválido para família: {model!r}")
    name = model.strip().rsplit("/", 1)[-1].lower()
    if name.startswith("deepseek"):
        return "deepseek"
    if name.startswith("glm"):
        return "glm"
    if name.startswith("gpt-"):
        return "gpt"
    if name.startswith("claude-"):
        return "claude"
    if name.startswith("muse-"):
        return "muse"
    if name.startswith("gemini-"):
        return "gemini"
    prefix = re.match(r"[a-z0-9]+", name)
    if not prefix:
        raise ProfileError(f"família desconhecida do modelo {model!r}")
    return f"unknown:{prefix.group(0)}"


def validate_runner_model(runner: str, model: str, effort: str, *, role: str | None = None) -> None:
    """Chama a validação de modelo/esforço exposta pelo runner (`check_model`)."""
    if runner not in RUNNERS:
        raise ProfileError(
            f"runner inválido: {runner!r} (esperado {', '.join(RUNNERS)})"
        )
    try:
        module = importlib.import_module(f"sk_{runner}_runner")
    except Exception as exc:  # pragma: no cover - proteção fail closed de import
        raise ProfileError(f"runner {runner}: validação indisponível: {exc}") from exc
    check = getattr(module, "check_model", None)
    if not callable(check):
        raise ProfileError(f"runner {runner} não expõe validação check_model")
    try:
        check(model, effort)
    except Exception as exc:
        prefix = f"{role}: " if role else ""
        raise ProfileError(
            f"{prefix}runner {runner} recusou modelo/esforço {model!r} ({effort!r}): {exc}"
        ) from exc


def _merged_levels(harness: str, config, table: dict):
    raw_agents = {}
    if config:
        if not isinstance(config, dict):
            raise ProfileError("config deve ser um dicionário")
        raw_agents = config.get("agents") or {}
    overrides = normalize_overrides(raw_agents, table)
    base_levels = table["agents"][harness]
    levels = {level: copy.deepcopy(roles) for level, roles in base_levels.items()}
    for level, roles in overrides.get(harness, {}).items():
        for role, fields in roles.items():
            spec = levels[level][role]
            for field, value in fields.items():
                if field == "runner" and value == "":
                    spec.pop("runner", None)
                else:
                    spec[field] = value
    return levels, overrides


def _role_family(harness: str, spec: dict, key: str) -> str:
    """Família do papel; família desconhecida exige override validado pelo runner.

    Fora do harness OpenCode o override precisa declarar `runner` que valide o modelo; no
    harness OpenCode o papel nativo (sem `runner`) é validado pelo `check_model` do próprio
    OpenCode (o `runner: opencode` continua recusado nesse harness pela regra de papéis).
    """
    if not isinstance(spec, dict):
        raise ProfileError(f"{key} sem especificação de papel")
    model = spec.get("model")
    try:
        family = model_family(model)
    except ProfileError as exc:
        raise ProfileError(f"família inválida em {key}: {exc}") from exc
    if family.startswith("unknown:"):
        if spec.get("override") is not True:
            raise ProfileError(
                f"família desconhecida do modelo {model!r} em {key}: "
                "só override de papel aceita família desconhecida"
            )
        runner = spec.get("runner")
        if isinstance(runner, str) and runner:
            try:
                validate_runner_model(runner, model, spec.get("effort"), role=key)
            except ProfileError as exc:
                raise ProfileError(str(exc)) from exc
        elif harness == "opencode":
            try:
                validate_runner_model("opencode", model, spec.get("effort"), role=key)
            except ProfileError as exc:
                raise ProfileError(str(exc)) from exc
        else:
            raise ProfileError(
                f"família desconhecida do modelo {model!r} em {key}: "
                "exige runner declarado que valide o modelo (no harness opencode o papel "
                "nativo é validado pelo check_model do OpenCode)"
            )
        recorded = spec.get("family")
        if recorded is not None and recorded != family:
            raise ProfileError(
                f"{key}: família registrada {recorded!r} diverge de {family!r}"
            )
    elif "family" in spec and spec.get("family") != family:
        raise ProfileError(
            f"{key}: família registrada {spec.get('family')!r} diverge de {family!r}"
        )
    return family


def _check_family_pairs(harness: str, level: str, roles: dict) -> None:
    """Valida os metadados de família sem exigir famílias distintas entre papéis."""
    prefix = f"agents.{harness}.{level}"
    for role, spec in roles.items():
        if isinstance(spec, dict):
            _role_family(harness, spec, f"{prefix}.{role}")


def validate_profile_families(profile: dict) -> None:
    """Revalida os metadados de família de um perfil novo (com `table_version`)."""
    harness = profile.get("harness")
    roles = profile.get("roles") or {}
    levels = {"normal": {}, "complexo": {}}
    for role, spec in roles.items():
        if not isinstance(spec, dict):
            continue
        if role.endswith("_risk"):
            level, base_role = "complexo", role[: -len("_risk")]
        else:
            level, base_role = "normal", role
        levels[level][base_role] = spec
    for level, grouped in levels.items():
        if grouped:
            _check_family_pairs(harness, level, grouped)


def _parse_override_text(text: str) -> dict:
    """`role=...,model=...,effort=...[,runner=...][,reason=...]` → dict cru."""
    if not isinstance(text, str) or not text.strip():
        raise ProfileError("--override exige ao menos role, model e effort")
    matches = list(_OVERRIDE_PAIR_RE.finditer(text))
    if not matches or matches[0].start() != 0:
        raise ProfileError(f"--override inválido: {text!r} (use role=...,model=...,effort=...)")
    parsed = {}
    for index, match in enumerate(matches):
        key = match.group(1)
        if key in parsed:
            raise ProfileError(f"campo repetido em --override: {key}")
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        value = text[start:end].strip()
        if value.endswith(",") and index + 1 == len(matches):
            value = value[:-1].strip()
        parsed[key] = value
    return parsed


def _normalize_override_entry(raw, *, default_role=None, default_reason=None) -> dict:
    if isinstance(raw, str):
        raw = _parse_override_text(raw)
    if not isinstance(raw, dict) or not raw:
        raise ProfileError("override deve ser um objeto com role, model, effort e opcionalmente runner/reason")
    clean = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            raise ProfileError(f"campo inválido em override: {key!r}")
        alias = "reason" if key == "override_reason" else key
        if alias not in RUN_OVERRIDE_FIELDS:
            raise ProfileError(
                f"campo desconhecido em override: {key!r} (esperado {', '.join(RUN_OVERRIDE_FIELDS)})"
            )
        if alias in clean:
            raise ProfileError(f"campo repetido em override: {key}")
        if not isinstance(value, str):
            raise ProfileError(f"campo {key} do override deve ser texto")
        clean[alias] = value.strip()
    if default_role is not None:
        if clean.get("role") and clean["role"] != default_role:
            raise ProfileError(
                f"override da chave {default_role} informa role divergente: {clean['role']!r}"
            )
        clean["role"] = default_role
    for field in ("role", "model", "effort"):
        if not clean.get(field):
            raise ProfileError(f"override exige {field} não vazio")
    if "runner" in clean and clean["runner"] not in ("", *RUNNERS):
        raise ProfileError(
            f"runner inválido no override: {clean['runner']!r} "
            f"(esperado {', '.join(RUNNERS)} ou vazio para nativo)"
        )
    if "reason" in clean:
        if not clean["reason"]:
            raise ProfileError(
                f"motivo do override do papel {clean['role']!r} não pode ser vazio"
            )
        reason = clean["reason"]
    else:
        reason = str(default_reason or "").strip()
        if not reason:
            raise ProfileError(
                f"override do papel {clean['role']!r} exige motivo explícito do autor "
                "(--override-reason ou reason/override_reason no JSON)"
            )
    clean["reason"] = reason
    return clean


def _load_override_file(path) -> tuple[list, str]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise ProfileError(f"não foi possível ler --override-file {path}: {exc}") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ProfileError(f"--override-file inválido em {path}: {exc}") from exc
    file_reason = ""
    if isinstance(data, list):
        raw_entries = data
    elif isinstance(data, dict) and "overrides" in data:
        unknown = set(data) - {"overrides", "reason", "override_reason"}
        if unknown:
            raise ProfileError(
                f"--override-file tem campo(s) desconhecido(s): {', '.join(sorted(unknown))}"
            )
        if not isinstance(data["overrides"], list):
            raise ProfileError("--override-file: overrides deve ser lista")
        file_reason = str(data.get("reason") or data.get("override_reason") or "").strip()
        raw_entries = data["overrides"]
    elif isinstance(data, dict):
        if any(key in data for key in ("role", "model", "effort", "runner")):
            raw_entries = [data]
        else:
            raw_entries = []
            for role, spec in data.items():
                if not isinstance(spec, dict):
                    raise ProfileError(
                        f"--override-file: papel {role!r} deve ser um objeto com model/effort"
                    )
                entry = dict(spec)
                if "role" in entry and entry["role"] != role:
                    raise ProfileError(
                        f"--override-file: papel {role!r} informa role divergente: {entry['role']!r}"
                    )
                entry["role"] = role
                raw_entries.append(entry)
    else:
        raise ProfileError("--override-file deve conter lista ou objeto de overrides")
    if not raw_entries:
        raise ProfileError("--override-file sem overrides")
    return raw_entries, file_reason


def collect_run_overrides(
    overrides=None, override_file=None, reason=None, *, override_reason=None
) -> list[dict]:
    """Normaliza overrides pontuais (CLI/JSON) sem ainda aplicar sobre o perfil."""
    if reason is None and override_reason is not None:
        reason = override_reason
    raw_entries = []
    file_reason = ""
    if override_file:
        loaded, file_reason = _load_override_file(override_file)
        raw_entries.extend(loaded)
    if overrides is not None:
        if isinstance(overrides, dict):
            if "overrides" in overrides:
                unknown = set(overrides) - {"overrides", "reason", "override_reason"}
                if unknown:
                    raise ProfileError(
                        "overrides tem campo(s) desconhecido(s): "
                        f"{', '.join(sorted(unknown))}"
                    )
                if not isinstance(overrides["overrides"], list):
                    raise ProfileError("overrides.overrides deve ser lista")
                if not file_reason:
                    file_reason = str(
                        overrides.get("reason") or overrides.get("override_reason") or ""
                    ).strip()
                overrides = overrides["overrides"]
            elif any(key in overrides for key in ("role", "model", "effort", "runner")):
                overrides = [overrides]
            else:
                mapped = []
                for role, spec in overrides.items():
                    if not isinstance(spec, dict):
                        raise ProfileError(
                            f"override do papel {role!r} deve ser um objeto com model/effort"
                        )
                    entry = dict(spec)
                    if "role" in entry and entry["role"] != role:
                        raise ProfileError(
                            f"override do papel {role!r} informa role divergente: {entry['role']!r}"
                        )
                    entry["role"] = role
                    mapped.append(entry)
                overrides = mapped
        elif isinstance(overrides, str):
            overrides = [overrides]
        if not isinstance(overrides, (list, tuple)):
            raise ProfileError("overrides deve ser lista de overrides")
        raw_entries.extend(overrides)
    default_reason = (
        str(reason).strip() if isinstance(reason, str) and reason.strip() else file_reason
    )
    if not raw_entries:
        if default_reason:
            raise ProfileError("--override-reason exige --override ou --override-file")
        return []
    return [
        _normalize_override_entry(entry, default_reason=default_reason)
        for entry in raw_entries
    ]


def _run_override_key(harness: str, role: str) -> str:
    level = "complexo" if role.endswith("_risk") else "normal"
    return f"agents.{harness}.{level}.{role}"


def apply_overrides_to_profile(
    profile: dict,
    overrides=None,
    *,
    override_file=None,
    reason=None,
    override_reason=None,
) -> dict:
    """Aplica overrides pontuais sobre um perfil já resolvido e revalida tudo."""
    if not isinstance(profile, dict) or not isinstance(profile.get("roles"), dict):
        raise ProfileError("perfil inválido: sem roles")
    if not isinstance(profile.get("harness"), str) or profile["harness"] not in HARNESSES:
        raise ProfileError(f"harness inválido no perfil: {profile.get('harness')!r}")
    entries = collect_run_overrides(
        overrides,
        override_file=override_file,
        reason=reason,
        override_reason=override_reason,
    )
    if not entries:
        return copy.deepcopy(profile)
    result = copy.deepcopy(profile)
    roles = result["roles"]
    harness = result["harness"]
    seen = set()
    for entry in entries:
        role = entry["role"]
        key = _run_override_key(harness, role)
        if role in seen:
            raise ProfileError(f"override repetido para o papel {role!r} em {key}")
        seen.add(role)
        if role in ("orchestrator", "orchestrator_risk"):
            raise ProfileError(
                f"override de {role!r} recusado em {key} (D2/D6): o orquestrador é sempre a "
                "sessão que invocou a skill, detectado em state.orchestrator; a tabela só "
                "recomenda"
            )
        if role not in roles or not isinstance(roles[role], dict):
            raise ProfileError(
                f"override de papel desconhecido {role!r} em {key} "
                f"(papéis do perfil: {', '.join(sorted(roles))})"
            )
        spec = dict(roles[role])
        spec.pop("override", None)
        spec.pop("override_reason", None)
        spec.pop("family", None)
        spec["model"] = entry["model"]
        spec["effort"] = entry["effort"]
        if "runner" in entry:
            if entry["runner"]:
                spec["runner"] = entry["runner"]
            else:
                spec.pop("runner", None)
        spec["override"] = True
        spec["override_reason"] = entry["reason"]
        try:
            family = model_family(entry["model"])
        except ProfileError as exc:
            raise ProfileError(f"override inválido em {key}: {exc}") from exc
        if family.startswith("unknown:"):
            spec["family"] = family
        roles[role] = spec
    keys = [_run_override_key(harness, entry["role"]) for entry in entries]
    key = keys[0] if len(keys) == 1 else f"agents.{harness}"
    import sk_state

    try:
        sk_state.validate_profile(result)
    except ValueError as exc:
        raise ProfileError(f"override inválido em {key}: {exc}") from exc
    return result


def _profile_from_levels(harness: str, table: dict, levels: dict) -> dict:
    roles = {}
    for role, spec in levels.get("normal", {}).items():
        roles[role] = copy.deepcopy(spec)
    for role, spec in levels.get("complexo", {}).items():
        roles[f"{role}_risk"] = copy.deepcopy(spec)
    profile = {
        "harness": harness,
        "source": "profiles/agents.toml",
        "table_version": table["table_version"],
        "table_digest": table["digest"],
        "roles": roles,
    }
    try:
        import sk_state
        sk_state.validate_profile(profile)
    except ValueError as exc:
        raise ProfileError(f"perfil resolvido inválido para {harness}: {exc}") from exc
    return profile


def resolve(
    harness: str,
    config=None,
    overrides=None,
    *,
    reason=None,
    override_file=None,
    override_reason=None,
    upgrade=False,
) -> dict:
    """Perfil completo do harness (normal + complexo) com overrides do `.skipper.toml` e do run.

    `upgrade=True` consulta os CLIs e sobe os papéis sem override do run (D34).
    """
    if not isinstance(harness, str) or harness not in HARNESSES:
        raise ProfileError(
            f"harness desconhecido na chave agents.{harness}: {harness!r} "
            f"(esperado {', '.join(HARNESSES)})"
        )
    table = load_table()
    levels, overrides_config = _merged_levels(harness, config, table)
    for level, roles in levels.items():
        _check_family_pairs(harness, level, roles)
    try:
        profile = _profile_from_levels(harness, table, levels)
    except ProfileError as exc:
        override_keys = [
            f"agents.{harness}.{level}.{role}"
            for level, roles in overrides_config.get(harness, {}).items()
            for role in roles
        ]
        key = override_keys[0] if len(override_keys) == 1 else f"agents.{harness}"
        if overrides_config.get(harness):
            raise ProfileError(f"override inválido em {key}: {exc}") from exc
        raise
    if overrides is not None or override_file is not None:
        profile = apply_overrides_to_profile(
            profile,
            overrides,
            override_file=override_file,
            reason=reason,
            override_reason=override_reason,
        )
    return upgrade_profile(profile) if upgrade else profile


def upgrade_profile(profile: dict) -> dict:
    """Perfil com a versão mais recente de cada linha e as mudanças em `model_updates` (D34)."""
    if not sk_models.enabled():
        return profile
    result = copy.deepcopy(profile)
    try:
        result["model_updates"] = sk_models.upgrade_roles(result["harness"], result["roles"])
    except sk_models.ModelsError as exc:
        raise ProfileError(f"{exc} (use --pinned para as versões escritas na tabela)") from exc
    import sk_state

    try:
        sk_state.validate_profile(result)
    except ValueError as exc:
        raise ProfileError(f"perfil com modelos atualizados inválido: {exc}") from exc
    return result


RISK_ROLE_FALLBACKS = {"orchestrator_risk": "orchestrator", "arbiter_risk": "arbiter"}


def state_role_spec(state: dict, role: str) -> dict:
    """Papel do perfil gravado no estado (`state.profile.roles`), com validação estrita.

    Aceita qualquer harness declarado em `state.profile.harness`, exige que o harness do
    orquestrador exista no estado e seja igual ao do perfil, revalida as regras de
    papel/runner com `sk_state.validate_profile` e valida os metadados de família sempre
    (mesmo em perfis antigos sem `table_version`). Papéis `_risk` de orquestrador/árbitro
    caem no papel base em perfis antigos, como em `sk_claude_profile.expected_for`.
    """
    if not isinstance(state, dict):
        raise ProfileError("estado do run inválido")
    profile = state.get("profile")
    if profile is None:
        raise KeyError("run sem perfil confirmado")
    if not isinstance(profile, dict):
        raise ProfileError("perfil do run inválido")
    harness = profile.get("harness")
    if harness not in HARNESSES:
        raise ProfileError(f"harness inválido no perfil do run: {harness!r}")
    orchestrator = state.get("orchestrator")
    if not isinstance(orchestrator, dict) or not orchestrator.get("harness"):
        raise ProfileError("estado sem harness do orquestrador")
    orchestrator_harness = orchestrator.get("harness")
    if orchestrator_harness != harness:
        raise ProfileError(
            f"harness do estado ({orchestrator_harness}) diverge do perfil ({harness})"
        )
    import sk_state

    try:
        sk_state.validate_profile(
            profile, require_codex_roles=False, strict_family=True
        )
    except ValueError as exc:
        raise ProfileError(f"perfil do run inválido: {exc}") from exc
    roles = profile.get("roles")
    if not isinstance(roles, dict):
        raise ProfileError("perfil sem roles")
    if role in ("orchestrator", "orchestrator_risk"):
        # D6: o orquestrador efetivo é a sessão gravada em state.orchestrator; o papel do
        # perfil é apenas a recomendação da tabela.
        model = str(orchestrator.get("model") or "").strip()
        effort = str(orchestrator.get("effort") or "").strip()
        if model and effort:
            return {"model": model, "effort": effort}
    requested = role
    if role not in roles and role in RISK_ROLE_FALLBACKS:
        role = RISK_ROLE_FALLBACKS[role]
    spec = roles.get(role)
    if not isinstance(spec, dict):
        raise KeyError(f"perfil do run sem o papel {requested}")
    if not all(
        isinstance(spec.get(key), str) and spec[key].strip()
        for key in ("model", "effort")
    ):
        raise ProfileError(f"perfil do run sem modelo/esforço em {role}")
    return spec


def validate_config_agents(raw_agents) -> dict:
    """Valida a seção `[agents]` do adaptador contra a tabela e devolve a forma normalizada."""
    if not raw_agents:
        return {}
    table = load_table()
    normalized = normalize_overrides(raw_agents, table)
    for harness in normalized:
        resolve(harness, {"agents": normalized})
    return normalized


def _rank_for(rank: dict, model: str):
    if model in rank:
        value = rank[model]
        if not isinstance(value, bool) and isinstance(value, (int, float)):
            return value
    if "/" in model:
        suffix = model.rsplit("/", 1)[1]
        if suffix in rank:
            value = rank[suffix]
            if not isinstance(value, bool) and isinstance(value, (int, float)):
                return value
    # Versão nova de uma linha conhecida herda a força da linha (D34); mais antiga, não.
    name = model.rsplit("/", 1)[-1]
    inherited = [
        value for known, value in rank.items()
        if sk_models.same_line_or_newer(name, known.rsplit("/", 1)[-1])
    ]
    return max(inherited, default=None)


def _effort_rank(effort: str) -> int:
    text = str(effort).strip().lower()
    return EFFORT_ORDER.index(text) if text in EFFORT_ORDER else -1


def normalize_antigravity_orchestrator_model(model: str, effort: str) -> tuple[str, str, str | None]:
    """Aceita modelo base (`gemini-helium`) ou com sufixo do transcript/hook (`gemini-helium-high`).

    Devolve `(modelo_base, effort_normalizado, reported_model_ou_none)`.
    Compara prefixo e sufixo sem diferenciar caixa e falha fechado (`ProfileError`) se o
    sufixo contradisser `--effort`.
    """
    text = model.strip()
    effort_norm = effort.strip().lower()
    if not text.lower().startswith(("gemini-", "claude-")):
        return text, effort_norm, None
    match = _ANTIGRAVITY_EFFORT_SUFFIX_RE.search(text)
    if not match:
        return text, effort_norm, None
    suffix_effort = match.group(1).lower()
    if suffix_effort != effort_norm:
        raise ProfileError(
            f"modelo Antigravity {text!r} traz sufixo de esforço {suffix_effort!r}, "
            f"que diverge de --effort {effort!r}"
        )
    return text[: match.start()].lower(), effort_norm, text


def check_orchestrator(
    harness: str,
    model: str,
    effort: str,
    queue_has_complexo: bool = False,
    config=None,
) -> dict:
    """D2: compara a sessão efetiva com o orquestrador recomendado; nunca recusa a escolha."""
    if not isinstance(harness, str) or harness not in HARNESSES:
        raise ProfileError(
            f"harness desconhecido na chave agents.{harness}: {harness!r} "
            f"(esperado {', '.join(HARNESSES)})"
        )
    if not isinstance(model, str) or not model.strip():
        raise ProfileError("modelo efetivo não pode ser vazio")
    if not isinstance(effort, str) or not effort.strip():
        raise ProfileError("esforço efetivo não pode ser vazio")
    model, effort = model.strip(), effort.strip()
    reported_model = None
    if harness == "antigravity":
        model, effort, reported_model = normalize_antigravity_orchestrator_model(
            model, effort
        )
    table = load_table()
    profile = resolve(harness, config)
    level_name = "complexo" if queue_has_complexo else "normal"
    suffix = "_risk" if queue_has_complexo else ""
    recommended_spec = profile["roles"][f"orchestrator{suffix}"]
    arbiter_spec = profile["roles"][f"arbiter{suffix}"]
    recommended = {
        "model": recommended_spec["model"],
        "effort": recommended_spec["effort"],
    }
    effective = {"model": model, "effort": effort}
    status = (
        "ok" if effort == recommended["effort"]
        and sk_models.same_line_or_newer(model, recommended["model"]) else "warn"
    )
    rank = table["rank"]
    effective_rank = _rank_for(rank, model)
    arbiter_rank = _rank_for(rank, arbiter_spec["model"])
    # Árbitro fora da ordem é teto (o efetivo é mais fraco); modelo efetivo fora da
    # ordem é tratado como mais fraco (conservador). No mesmo rank de modelo, o
    # esforço desempata (low < medium < high < xhigh < max).
    if arbiter_rank is None or effective_rank is None:
        arbiter_writes = True
    elif effective_rank != arbiter_rank:
        arbiter_writes = effective_rank < arbiter_rank
    else:
        arbiter_writes = _effort_rank(effort) < _effort_rank(arbiter_spec["effort"])
    if status == "ok":
        message = (
            f"orquestrador efetivo corresponde ao recomendado para o nível {level_name}"
        )
    else:
        message = (
            f"orquestrador efetivo {model} {effort} difere do recomendado "
            f"{recommended['model']} {recommended['effort']} para o nível {level_name}; "
            "seguindo com a escolha do autor"
        )
    result = {
        "status": status,
        "recommended": recommended,
        "effective": effective,
        "message": message,
        "arbiter_writes_briefings": arbiter_writes,
    }
    if reported_model is not None:
        result["reported_model"] = reported_model
    return result


def show_table(
    harness=None,
    config=None,
    overrides=None,
    *,
    reason=None,
    override_file=None,
    override_reason=None,
) -> dict:
    table = load_table()
    raw_agents = (config or {}).get("agents") if isinstance(config, dict) else None
    config_overrides = normalize_overrides(raw_agents, table)
    if config_overrides:
        for name in config_overrides:
            resolve(name, {"agents": config_overrides})
    merged = copy.deepcopy(table)
    for name, levels in config_overrides.items():
        for level, roles in levels.items():
            for role, fields in roles.items():
                spec = merged["agents"][name][level][role]
                for field, value in fields.items():
                    if field == "runner" and value == "":
                        spec.pop("runner", None)
                    else:
                        spec[field] = value
    if harness is not None:
        if not isinstance(harness, str) or harness not in HARNESSES:
            raise ProfileError(
                f"harness desconhecido na chave agents.{harness}: {harness!r} "
                f"(esperado {', '.join(HARNESSES)})"
            )
        merged["agents"] = {harness: merged["agents"][harness]}
    if overrides is not None or override_file is not None:
        if harness is None:
            raise ProfileError("override no show exige --harness")
        profile = apply_overrides_to_profile(
            resolve(harness, config),
            overrides,
            override_file=override_file,
            reason=reason,
            override_reason=override_reason,
        )
        for role, spec in profile["roles"].items():
            if role.endswith("_risk"):
                level, base_role = "complexo", role[: -len("_risk")]
            else:
                level, base_role = "normal", role
            if level in merged["agents"][harness] and base_role in merged["agents"][harness][level]:
                merged["agents"][harness][level][base_role] = copy.deepcopy(spec)
        override_notes = []
        for role, spec in sorted(profile["roles"].items()):
            if isinstance(spec, dict) and spec.get("override") is True:
                override_notes.append({
                    "role": role,
                    "marker": "(só neste run)",
                    "reason": spec.get("override_reason", ""),
                    "model": spec.get("model"),
                    "effort": spec.get("effort"),
                    "runner": spec.get("runner"),
                    "family": spec.get("family"),
                })
        merged["overrides"] = override_notes
    merged["orchestrator_note"] = (
        "o orquestrador da tabela é recomendado (D2/D6); o efetivo é a sessão "
        "detectada e gravada em state.orchestrator"
    )
    merged["versions_note"] = (
        "versões mínimas; o run usa as do perfil devolvido por `resolve` (D34)"
    )
    return merged


def _load_cli_config(args):
    if not getattr(args, "config", None) and not getattr(args, "repo", None):
        return {}
    import sk_config
    try:
        if getattr(args, "config", None):
            return sk_config.load_config(config=args.config)
        loaded = sk_config.try_load(repo=args.repo)
        return loaded or {}
    except sk_config.ConfigError as exc:
        raise ProfileError(str(exc)) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sk_profiles.py", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("resolve", "show", "check-orchestrator"):
        help_text = {
            "resolve": "resolve o perfil por papel do harness",
            "show": "mostra a tabela (orquestrador recomendado + papéis) com overrides",
            "check-orchestrator": "compara o orquestrador efetivo com o recomendado (D2)",
        }[name]
        command = sub.add_parser(name, help=help_text)
        config = command.add_mutually_exclusive_group()
        config.add_argument("--config", help="arquivo .skipper.toml com override [agents]")
        config.add_argument("--repo", help="checkout com .skipper.toml")
        if name in ("resolve", "check-orchestrator"):
            command.add_argument("--harness", required=True)
        else:
            command.add_argument("--harness")
        if name in ("resolve", "show"):
            command.add_argument(
                "--override",
                action="append",
                metavar="role=...,model=...,effort=...[,runner=...]",
                help="override pontual de papel só neste run (repetível)",
            )
            command.add_argument(
                "--override-file",
                help="JSON com overrides pontuais do run (lista ou {overrides, reason})",
            )
            command.add_argument(
                "--override-reason",
                help="motivo do autor para o override (só neste run)",
            )
        if name == "resolve":
            command.add_argument(
                "--pinned", action="store_true",
                help="usa as versões escritas na tabela/adaptador, sem consultar os CLIs",
            )
        if name == "check-orchestrator":
            command.add_argument("--model", required=True)
            command.add_argument("--effort", required=True)
            command.add_argument("--queue-has-complexo", action="store_true")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = _load_cli_config(args)
        if args.command == "resolve":
            result = resolve(
                args.harness,
                config,
                overrides=args.override,
                reason=args.override_reason,
                override_file=args.override_file,
                upgrade=not args.pinned,
            )
        elif args.command == "show":
            result = show_table(
                args.harness,
                config,
                args.override,
                reason=args.override_reason,
                override_file=args.override_file,
            )
        else:
            result = check_orchestrator(
                args.harness,
                args.model,
                args.effort,
                queue_has_complexo=args.queue_has_complexo,
                config=config,
            )
    except ProfileError as exc:
        print(f"sk_profiles: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
