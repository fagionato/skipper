#!/usr/bin/env python3
"""Perfil efetivo no Claude Code: lê modelo/esforço das transcrições locais, somente leitura."""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import sk_models

# Default confirmado pelo autor em 2026-10-07, revisto em 2026-10-27 (orquestrador Opus medium,
# revisor Sonnet high), em 2026-11-13 (reviewer_risk GPT-6.1 Sol xhigh no Codex) e em 2026-12-21
# (reviewer_risk atualizado para GPT-6.2 Sol xhigh); mudar exige editar também
# agents/claude/skipper-*.md.
PROFILE = {
    "orchestrator": {"model": "claude-opus-5-5", "effort": "medium"},
    # Default desde 2026-10-13, por escolha do autor: DeepSeek V4.1 Flash (variante max) pelo runner
    # OpenCode, conferido por sk_opencode_runner.py; o agente skipper-implementador do Claude vira alternativa.
    "implementer": {
        "model": "opencode-go/deepseek-v4.1-flash",
        "effort": "max",
        "runner": "opencode",
        "agent_type": "skipper-implementador",
    },
    "reviewer": {
        "model": "claude-sonnet-5-5",
        "effort": "high",
        "agent_type": "skipper-revisor",
    },
    # Implementador de risco alto: unidades [Opus] na §16 e fundação Android (D-029).
    "implementer_risk": {
        "model": "claude-opus-5-5",
        "effort": "xhigh",
        "agent_type": "skipper-implementador",
    },
    # Fallback pré-autorizado quando o runner OpenCode falha por capacidade, nas unidades sem [Opus]
    # e sem fundação Android:
    # agente nativo com model/effort por chamada. Só existe no run se o autor o confirmou.
    "implementer_fallback": {
        "model": "claude-sonnet-5-5",
        "effort": "high",
        "agent_type": "skipper-implementador",
    },
    # Revisor das unidades de risco alto: GPT-6.2 Sol xhigh no Codex (`codex exec`),
    # atualizado de GPT-6.1 Sol em 2026-12-21 por escolha do autor; lançado e conferido por
    # sk_codex_runner.py; família diferente do implementador Opus das unidades [Opus]. Sem
    # `runner`, volta a ser o skipper-revisor nativo.
    "reviewer_risk": {
        "model": "gpt-6.2-sol",
        "effort": "xhigh",
        "runner": "codex",
        "agent_type": "skipper-revisor",
    },
    # Árbitro de divergências de review (subagente nativo, somente leitura, sem runner).
    "arbiter": {
        "model": "claude-opus-5-5",
        "effort": "high",
        "agent_type": "skipper-arbitro",
    },
}
OPTIONAL_ROLES = ("reviewer_risk", "implementer_risk", "implementer_fallback", "arbiter")
# Runs sem perfil confirmado (anteriores à confirmação) e perfis sem `runner` usam o subagente nativo.
NATIVE_IMPLEMENTER = {
    "model": "claude-opus-5-5",
    "effort": "xhigh",
    "agent_type": "skipper-implementador",
}


def projects_dir():
    return (
        Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        / "projects"
    )


def observed(transcript, last_only=False):
    models, efforts = set(), set()
    for line in transcript.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        message = entry.get("message")
        if entry.get("type") != "assistant" or not isinstance(message, dict):
            continue
        # Mensagens sintéticas (erro de API, limite) não representam o modelo selecionado.
        if message.get("model") and message["model"] != "<synthetic>":
            if last_only:
                models.clear()
                efforts.clear()
            models.add(message["model"])
            if entry.get("effort"):
                efforts.add(entry["effort"])
    return sorted(models), sorted(efforts)


def single(pattern):
    found = sorted(projects_dir().glob(pattern))
    if len(found) != 1:
        raise LookupError("transcrição ausente ou ambígua")
    return found[0]


def expected_for(role, run):
    """Perfil confirmado no run (state.profile) quando informado; senão o documentado."""
    # Papéis opcionais do perfil do run: `reviewer_risk` (revisor de risco alto, runner Codex,
    # OpenCode ou nativo), `implementer_risk` (unidades [Opus] e fundação Android) e `implementer_fallback`
    # (capacidade do runner nas unidades sem [Opus] e sem fundação Android). `orchestrator_risk` e
    # `arbiter_risk` do perfil por níveis usam o mesmo agente nativo do papel normal.
    base = {"orchestrator_risk": "orchestrator", "arbiter_risk": "arbiter"}.get(role, role)
    if run is None:
        return PROFILE[role] if role in PROFILE else PROFILE[base]
    state = json.loads((Path(run) / "state.json").read_text(encoding="utf-8"))
    profile = state.get("profile")
    if profile is not None and profile.get("harness") != "claude":
        raise LookupError("perfil do run não é do Claude Code")
    if role in ("orchestrator", "orchestrator_risk"):
        # D6: o orquestrador efetivo é a sessão detectada/regravada em state.orchestrator;
        # o papel do perfil é só a recomendação da tabela.
        actual = state.get("orchestrator") if isinstance(state.get("orchestrator"), dict) else {}
        if (
            isinstance(actual.get("model"), str) and actual["model"].strip()
            and isinstance(actual.get("effort"), str) and actual["effort"].strip()
        ):
            expected = {"model": actual["model"].strip(), "effort": actual["effort"].strip()}
            if "agent_type" in PROFILE["orchestrator"]:
                expected["agent_type"] = PROFILE["orchestrator"]["agent_type"]
            return expected
    if profile is None:
        if role in (*OPTIONAL_ROLES, "orchestrator_risk", "arbiter_risk"):
            raise LookupError(f"run sem perfil confirmado não tem {role}")
        return NATIVE_IMPLEMENTER if role == "implementer" else PROFILE[role]
    roles = profile["roles"]
    if role in ("orchestrator_risk", "arbiter_risk") and role not in roles and base in roles:
        confirmed = roles[base]
    elif role in roles:
        confirmed = roles[role]
    else:
        raise LookupError(f"perfil do run sem o papel {role}")
    expected = {"model": confirmed["model"], "effort": confirmed["effort"]}
    profile_base = PROFILE.get(base)
    if profile_base and "agent_type" in profile_base:
        expected["agent_type"] = profile_base["agent_type"]
    if confirmed.get("runner") in ("opencode", "codex", "muse"):
        expected["runner"] = confirmed["runner"]
    return expected


def report(role, transcript, extra, run=None):
    # A sessão principal pode ter trocado de perfil; vale a resposta mais recente.
    models, efforts = observed(transcript, last_only=role == "orchestrator")
    expected = expected_for(role, run)
    # Sem perfil confirmado, o default é versão mínima (D33); com perfil, vale a versão exata.
    pinned = run is not None and json.loads(
        (Path(run) / "state.json").read_text(encoding="utf-8")).get("profile") is not None
    same_model = models == [expected["model"]] or (
        not pinned and len(models) == 1
        and sk_models.same_line_or_newer(models[0], expected["model"]))
    match = (
        same_model
        and efforts == [expected["effort"]]
        and extra.get("agent_type", expected.get("agent_type"))
        == expected.get("agent_type")
    )
    return {
        "role": role,
        **extra,
        "models": models,
        "efforts": efforts,
        "expected": expected,
        "match": match,
        "transcript": str(transcript),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    session = sub.add_parser(
        "session", help="Orquestrador: sessão atual pelas variáveis do Claude Code"
    )
    agent = sub.add_parser(
        "agent", help="Subagente pelo ID retornado pela ferramenta Agent"
    )
    for command in (session, agent):
        command.add_argument(
            "--run", help="Diretório do run: compara com o perfil confirmado nele"
        )
    agent.add_argument("--id", required=True)
    agent.add_argument(
        "--role",
        choices=[
            "implementer",
            "implementer_risk",
            "implementer_fallback",
            "reviewer",
            "reviewer_risk",
            "arbiter",
            "arbiter_risk",
        ],
        required=True,
    )
    args = parser.parse_args()
    try:
        if args.command == "session":
            sid = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
            if not re.fullmatch(r"[0-9a-f-]{36}", sid):
                raise LookupError("sessão Claude Code não identificada")
            result = report(
                "orchestrator",
                single(f"*/{sid}.jsonl"),
                {
                    "session": os.environ.get("CLAUDE_CODE_HOST_SESSION_ID") or sid,
                    "transcript_session": sid,
                },
                args.run,
            )
        else:
            runner = expected_for(args.role, args.run).get("runner")
            if runner == "opencode":
                raise LookupError(
                    "o implementador deste run roda no OpenCode: use sk_opencode_runner.py verify"
                )
            if runner == "codex":
                raise LookupError(
                    f"{args.role} deste run roda no Codex: use sk_codex_runner.py verify --role {args.role}"
                )
            if runner == "muse":
                raise LookupError(
                    f"{args.role} deste run roda no Muse: use sk_muse_runner.py verify --role {args.role}"
                )
            if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", args.id):
                raise LookupError("ID de agente inválido")
            transcript = single(f"*/*/subagents/agent-{args.id}.jsonl")
            meta_path = transcript.with_suffix(".meta.json")
            meta = (
                json.loads(meta_path.read_text(encoding="utf-8"))
                if meta_path.exists()
                else {}
            )
            result = report(
                args.role,
                transcript,
                {"agent_id": args.id, "agent_type": meta.get("agentType")},
                args.run,
            )
    except (KeyError, LookupError, OSError, ValueError) as exc:
        print(json.dumps({"match": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["match"] else 1


if __name__ == "__main__":
    sys.exit(main())
