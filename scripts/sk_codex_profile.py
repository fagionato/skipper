#!/usr/bin/env python3
"""Confere modelo/esforço do Codex pelos turn_context locais; nunca imprime mensagens.

session [--run D]: identifica a sessão atual; sem run, só observa (não presume defaults).
defaults [--run-wide-orchestrator]: perfil padrão; com a opção, o orquestrador de risco alto vale
para o run inteiro (fila com unidades normais e de risco alto/[Opus], confirmado pelo autor).
agent --run D --role R (--id UUID | --agent /root/nome): confere subagente direto do run.
A configuração global não prova o perfil de uma sessão já aberta.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
NATIVE_ROLES = ("implementer", "implementer_risk", "implementer_fallback", "reviewer", "reviewer_risk",
                "arbiter", "arbiter_risk")

DEFAULT_ROLES = {
    "orchestrator": {"model": "gpt-6-luna", "effort": "high"},
    "orchestrator_risk": {"model": "gpt-6.2-sol", "effort": "medium"},
    "implementer": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max", "runner": "opencode"},
    "implementer_risk": {"model": "opencode-go/glm-5.3", "effort": "high", "runner": "opencode"},
    "reviewer": {"model": "opencode-go/glm-5.3-flash", "effort": "max", "runner": "opencode"},
    "reviewer_risk": {"model": "gpt-6.2-sol", "effort": "high"},
    "arbiter": {"model": "gpt-6.2-sol", "effort": "medium"},
    "arbiter_risk": {"model": "gpt-6.2-sol", "effort": "high"},
}


def default_profile(run_wide_orchestrator=False):
    profile = {"harness": "codex", "roles": json.loads(json.dumps(DEFAULT_ROLES))}
    if run_wide_orchestrator:
        # O mais forte dos orquestradores pedidos pela fila vale para todas as unidades.
        profile["roles"]["orchestrator"] = dict(profile["roles"]["orchestrator_risk"])
        profile["orchestrator_scope"] = "run"
    return profile


ROLE_FAMILIES = {
    "orchestrator": "orchestrator",
    "implementer": "implementer",
    "implementer_fallback": "implementer",
    "reviewer": "reviewer",
    "arbiter": "arbiter",
}


def _unit_item(state, unit):
    found = [q for q in state.get("queue", []) if q.get("id") == unit]
    if len(found) != 1:
        raise LookupError("unidade ausente ou ambígua na fila")
    return found[0]


def _unit_high_risk(item):
    platform = item.get("platform") or "ios"  # run anterior à US-411: sem o campo, é iOS
    opus = bool(item.get("opus", False))
    foundation = bool(item.get("foundation", False))
    opus_marker = bool(item.get("opus_marker", False))
    android_risk = platform == "android" and (foundation or opus or opus_marker)
    return item.get("risk") == "alto" or opus or android_risk


def _level_role(base, high_risk, roles):
    risk = f"{base}_risk"
    return risk if high_risk and risk in roles else base


def expected_unit_role(state, unit, role):
    """Papel esperado no nível da unidade para a família de `role` (None se desconhecido).

    X_risk só é esperado quando existe no perfil; sem ele o perfil continua usando X.
    `implementer_fallback` só existe no nível normal: aceito no normal, recusado no complexo.
    """
    text = str(role or "")
    base = ROLE_FAMILIES.get(text.removesuffix("_risk"))
    if base is None:
        return None
    high_risk = _unit_high_risk(_unit_item(state, unit))
    roles = (state.get("profile") or {}).get("roles") or {}
    if text == "implementer_fallback" and not high_risk:
        return text
    return _level_role(base, high_risk, roles)


def check_unit_role(run, unit, role):
    """Recusa (LookupError) papel que não é o esperado para o nível da unidade."""
    state = json.loads((Path(run) / "state.json").read_text(encoding="utf-8"))
    expected = expected_unit_role(state, unit, role)
    if expected is not None and role != expected:
        raise LookupError(f"{unit}: papel esperado é {expected}, recebido {role}")
    return expected


def selected_roles(run, unit):
    """Papéis da unidade: complexo sobe implementer_risk, reviewer_risk e arbiter_risk (D1).

    Complexo = risco alto, [Opus] ou fundação Android (D-029/§6.1), em qualquer plataforma.
    O fallback do implementador só existe no normal. Item de estado legado sem
    `platform`/`foundation` é tratado como iOS. Fail closed: complexo exige
    `implementer_risk`/`reviewer_risk` no perfil (ausente = LookupError); o fallback para o
    papel base fica só em `check_unit_role`/`expected_unit_role`.
    """
    state = json.loads((Path(run) / "state.json").read_text(encoding="utf-8"))
    item = _unit_item(state, unit)
    high_risk = _unit_high_risk(item)
    roles = (state.get("profile") or {}).get("roles") or {}
    per_risk = "orchestrator_risk" in roles
    # D1: unidade complexa sobe implementador E revisor (e árbitro, se houver) em qualquer
    # plataforma; não existe mais "alto sem [Opus] sobe só o revisor".
    implementation = "implementer_risk" if high_risk else "implementer"
    review = "reviewer_risk" if high_risk else "reviewer"
    orchestration = "orchestrator_risk" if per_risk and high_risk else "orchestrator"
    selected = {"unit": unit, "implementation_role": implementation, "review_role": review,
                "orchestrator_role": orchestration,
                "orchestrator": role_spec(orchestration, state),
                "implementation": role_spec(implementation, state), "review": role_spec(review, state)}
    if "arbiter" in roles or (high_risk and "arbiter_risk" in roles):
        arbiter = "arbiter_risk" if high_risk and "arbiter_risk" in roles else "arbiter"
        selected.update(arbiter_role=arbiter, arbiter=role_spec(arbiter, state))
    return selected


def expected_for(role, run):
    state = json.loads((Path(run) / "state.json").read_text(encoding="utf-8"))
    return role_spec(role, state)


def role_spec(role, state):
    profile = state.get("profile") or {}
    profile_harness = profile.get("harness")
    orchestrator = state.get("orchestrator") if isinstance(state.get("orchestrator"), dict) else {}
    orchestrator_harness = orchestrator.get("harness")
    if profile_harness not in ("codex", "dsh", "muse", "antigravity") or orchestrator_harness != profile_harness:
        raise LookupError("estado e perfil do run devem ser do Codex/DSH/Muse/Antigravity")
    if role in ("orchestrator", "orchestrator_risk"):
        # D6: o orquestrador efetivo é a sessão detectada/gravada em state.orchestrator;
        # o papel do perfil é apenas o recomendado da tabela.
        model = str(orchestrator.get("model") or "").strip()
        effort = str(orchestrator.get("effort") or "").strip()
        if model and effort:
            return {"model": model, "effort": effort}
    roles = profile.get("roles") or {}
    requested = role
    if role in ("orchestrator_risk", "arbiter_risk") and role not in roles:
        fallback = role[: -len("_risk")]
        if fallback in roles:
            role = fallback
    spec = roles.get(role)
    if not isinstance(spec, dict) or not all(spec.get(k) for k in ("model", "effort")):
        raise LookupError(f"perfil confirmado sem modelo/esforço do papel {requested}")
    return spec


def sessions_root():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"


def read_metadata(path):
    # session_meta é o primeiro registro do rollout. Não carregar prompts ou respostas.
    with path.open(encoding="utf-8") as stream:
        entry = json.loads(stream.readline())
    if not isinstance(entry, dict) or entry.get("type") != "session_meta":
        raise LookupError("transcrição sem session_meta inicial")
    meta = entry.get("payload")
    if not isinstance(meta, dict):
        raise LookupError("session_meta sem payload válido")
    return meta


def spawn_source(meta):
    source = meta.get("source")
    if not isinstance(source, dict):
        return {}
    subagent = source.get("subagent")
    spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
    return spawn if isinstance(spawn, dict) else {}


def find_transcript(root, session=None, agent=None, parent=None):
    if session is not None and not UUID.fullmatch(session):
        raise LookupError("ID de sessão Codex inválido")
    if agent is not None and not re.fullmatch(r"/root(?:/[a-z0-9_]+)+", agent):
        raise LookupError("use o task_name canônico devolvido por spawn_agent")
    candidates = root.rglob(f"*{session}.jsonl" if session else "*.jsonl")
    found = []
    for path in candidates:
        try:
            meta = read_metadata(path)
        except (OSError, ValueError, LookupError):
            if session:
                raise
            # Sessão alheia incompleta não invalida um agente identificável pelo pai/task_name.
            # Se o próprio alvo estiver incompleto, found fica vazio e a conferência falha.
            continue
        source = spawn_source(meta)
        if session and meta.get("id") != session:
            continue
        if agent and source.get("agent_path") != agent:
            continue
        if parent and source.get("parent_thread_id") != parent:
            continue
        found.append((path, meta))
    if len(found) != 1:
        raise LookupError("transcrição ausente ou ambígua para sessão/agente e pai informados")
    return found[0]


def observe(path, last_only=False):
    turns = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            entry = json.loads(line)
            if entry.get("type") == "turn_context":
                p = entry.get("payload") or {}
                turns.append({"model": p.get("model"), "effort": p.get("effort")})
    if not turns:
        raise LookupError("turn_context ainda não disponível; aguarde a primeira resposta")
    turns = turns[-1:] if last_only else turns
    if any(not t["model"] or not t["effort"] for t in turns):
        raise LookupError("transcrição sem modelo/esforço em algum turn_context")
    return {"models": sorted({t["model"] for t in turns}),
            "efforts": sorted({t["effort"] for t in turns})}


def inspect(role, run=None, session=None, agent=None, root=None, unit=None):
    if unit is not None and not run:
        raise LookupError("--unit exige --run")
    expected = (selected_roles(run, unit)["orchestrator"] if unit is not None
                else expected_for(role, run) if run else None)
    if role != "orchestrator" and (expected or {}).get("runner"):
        external_runner = expected["runner"]
        raise LookupError(
            f"papel externo: use sk_{external_runner}_runner.py verify"
        )
    state = json.loads((Path(run) / "state.json").read_text()) if run else {}
    parent = (state.get("orchestrator") or {}).get("session_id")
    if role == "orchestrator":
        session = session or os.environ.get("CODEX_THREAD_ID", "")
        if run and session != parent:
            raise LookupError("sessão atual não é a sessão do orquestrador do run")
    elif not parent:
        raise LookupError("run sem sessão do orquestrador")
    path, meta = find_transcript(root or sessions_root(), session=session, agent=agent,
                                 parent=parent if role != "orchestrator" else None)
    values = observe(path, last_only=role == "orchestrator")
    return {"role": role, "session": meta["id"], "agent": spawn_source(meta).get("agent_path"),
            "parent_session": spawn_source(meta).get("parent_thread_id"),
            **values, "expected": expected,
            "match": (values["models"] == [expected["model"]]
                      and values["efforts"] == [expected["effort"]]) if expected else None,
            "transcript": str(path)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    session = sub.add_parser("session")
    session.add_argument("--run")
    session.add_argument("--unit")
    defaults = sub.add_parser("defaults")
    defaults.add_argument("--run-wide-orchestrator", action="store_true")
    defaults.add_argument("--pinned", action="store_true",
                          help="versões escritas no código, sem consultar os CLIs (D34)")
    roles = sub.add_parser("roles")
    roles.add_argument("--run", required=True)
    roles.add_argument("--unit", required=True)
    agent = sub.add_parser("agent")
    agent.add_argument("--run", required=True)
    agent.add_argument("--role", choices=NATIVE_ROLES, required=True)
    identity = agent.add_mutually_exclusive_group(required=True)
    identity.add_argument("--id")
    identity.add_argument("--agent")
    args = parser.parse_args(argv)
    try:
        if args.command == "defaults":
            profile = default_profile(args.run_wide_orchestrator)
            if not args.pinned:
                import sk_profiles

                try:
                    profile = sk_profiles.upgrade_profile(profile)
                except sk_profiles.ProfileError as exc:
                    raise LookupError(str(exc)) from exc
            print(json.dumps(profile, indent=2))
            return 0
        if args.command == "roles":
            print(json.dumps(selected_roles(args.run, args.unit), ensure_ascii=False))
            return 0
        result = inspect("orchestrator" if args.command == "session" else args.role,
                         args.run, session=getattr(args, "id", None),
                         agent=getattr(args, "agent", None), unit=getattr(args, "unit", None))
    except (KeyError, LookupError, OSError, ValueError, TypeError) as exc:
        # Erros locais, sem incluir linha JSON/payload que possa conter mensagens.
        result = {"match": False, "error": str(exc) if isinstance(exc, LookupError) else type(exc).__name__}
        print(json.dumps(result, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result["match"] is False else 0


if __name__ == "__main__":
    sys.exit(main())
