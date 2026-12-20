#!/usr/bin/env python3
"""Perfis de agentes do Skipper a partir da tabela global `profiles/agents.toml`.

Uso:
  sk_profiles.py resolve --harness <claude|codex|opencode|dsh|muse> [--config TOML | --repo DIR]
  sk_profiles.py show [--harness <h>] [--config TOML | --repo DIR]
  sk_profiles.py check-orchestrator --harness H --model M --effort E \
      [--queue-has-complexo] [--config TOML | --repo DIR]

`resolve` devolve o perfil no formato de `sk_state.py init --profile-file`: os papéis do nível
normal ficam com o nome do papel e os do nível complexo ganham o sufixo `_risk`. O perfil gravado
traz `table_version`/`table_digest` para os runs antigos continuarem lendo o que gravaram.
`check-orchestrator` (D2) nunca recusa: divergência vira `status: warn` com saída 0. O
orquestrador da tabela é o **recomendado**; o efetivo é a sessão detectada em toda invocação
manual e gravada em `state.orchestrator` (D6).
Falha fechado (saída 2 citando a chave) para harness/papel desconhecido, override inválido e
família do revisor ou do árbitro igual à do implementador do mesmo nível.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
import tomllib
from pathlib import Path

HARNESSES = ("claude", "codex", "opencode", "dsh", "muse")
LEVELS = ("normal", "complexo")
ROLES = ("orchestrator", "implementer", "reviewer", "arbiter", "implementer_fallback")
OVERRIDE_FIELDS = ("model", "effort", "runner")
RUNNERS = ("opencode", "codex", "claude", "muse", "antigravity", "dsh")
EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")
# Única exceção de família da tabela §6.2, pinada nos modelos exatos:
# (harness, nível, papel, modelo do implementador, modelo do papel).
FAMILY_EXCEPTIONS = (
    ("claude", "complexo", "arbiter", "claude-opus-5-5", "claude-opus-5-5"),
)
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
    """Família = provedor/linha (deepseek, glm, gpt/sol/luna, claude, muse, gemini)."""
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
    raise ProfileError(f"família desconhecida do modelo {model!r}")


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


def _family_pair_allowed(harness, level, role, impl_model, other_model) -> bool:
    return (harness, level, role, impl_model, other_model) in FAMILY_EXCEPTIONS


def _check_family_pairs(harness: str, level: str, roles: dict) -> None:
    """Falha fechado se revisor/árbitro repetirem a família do implementador.

    A única exceção é a tupla pinada em `FAMILY_EXCEPTIONS`; qualquer outro par da
    mesma família (inclusive vindo da própria tabela base) é erro citando as chaves.
    """
    implementer = roles.get("implementer")
    if not implementer:
        return
    prefix = f"agents.{harness}.{level}"
    try:
        impl_family = model_family(implementer["model"])
    except ProfileError as exc:
        raise ProfileError(f"família inválida em {prefix}.implementer: {exc}") from exc
    for role in ("reviewer", "arbiter"):
        spec = roles.get(role)
        if not spec:
            continue
        try:
            family = model_family(spec["model"])
        except ProfileError as exc:
            raise ProfileError(f"família inválida em {prefix}.{role}: {exc}") from exc
        if family != impl_family:
            continue
        if _family_pair_allowed(
            harness, level, role, implementer["model"], spec["model"]
        ):
            continue
        raise ProfileError(
            f"família {family} repetida entre {prefix}.{role} e "
            f"{prefix}.implementer (revisor e árbitro nunca são da família do implementador)"
        )


def validate_profile_families(profile: dict) -> None:
    """Revalida a regra de família de um perfil novo (com `table_version`)."""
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
        if base_role in ("implementer", "reviewer", "arbiter"):
            levels[level][base_role] = spec
    for level, grouped in levels.items():
        if grouped:
            _check_family_pairs(harness, level, grouped)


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


def resolve(harness: str, config=None) -> dict:
    """Perfil completo do harness (normal + complexo) com overrides validados do `.skipper.toml`."""
    if not isinstance(harness, str) or harness not in HARNESSES:
        raise ProfileError(
            f"harness desconhecido na chave agents.{harness}: {harness!r} "
            f"(esperado {', '.join(HARNESSES)})"
        )
    table = load_table()
    levels, overrides = _merged_levels(harness, config, table)
    for level, roles in levels.items():
        _check_family_pairs(harness, level, roles)
    try:
        return _profile_from_levels(harness, table, levels)
    except ProfileError as exc:
        override_keys = [
            f"agents.{harness}.{level}.{role}"
            for level, roles in overrides.get(harness, {}).items()
            for role in roles
        ]
        key = override_keys[0] if len(override_keys) == 1 else f"agents.{harness}"
        if overrides.get(harness):
            raise ProfileError(f"override inválido em {key}: {exc}") from exc
        raise


RISK_ROLE_FALLBACKS = {"orchestrator_risk": "orchestrator", "arbiter_risk": "arbiter"}


def state_role_spec(state: dict, role: str) -> dict:
    """Papel do perfil gravado no estado (`state.profile.roles`), com validação estrita.

    Aceita qualquer harness declarado em `state.profile.harness`, exige que o harness do
    orquestrador exista no estado e seja igual ao do perfil, revalida as regras de
    papel/runner com `sk_state.validate_profile` e valida a política de família sempre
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
    return None


def _effort_rank(effort: str) -> int:
    text = str(effort).strip().lower()
    return EFFORT_ORDER.index(text) if text in EFFORT_ORDER else -1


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
    status = "ok" if effective == recommended else "warn"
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
    return {
        "status": status,
        "recommended": recommended,
        "effective": effective,
        "message": message,
        "arbiter_writes_briefings": arbiter_writes,
    }


def show_table(harness=None, config=None) -> dict:
    table = load_table()
    raw_agents = (config or {}).get("agents") if isinstance(config, dict) else None
    overrides = normalize_overrides(raw_agents, table)
    if overrides:
        for name in overrides:
            resolve(name, {"agents": overrides})
    merged = copy.deepcopy(table)
    for name, levels in overrides.items():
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
    merged["orchestrator_note"] = (
        "o orquestrador da tabela é recomendado (D2/D6); o efetivo é a sessão "
        "detectada e gravada em state.orchestrator"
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
            result = resolve(args.harness, config)
        elif args.command == "show":
            result = show_table(args.harness, config)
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
