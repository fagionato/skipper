#!/usr/bin/env python3
"""Preâmbulo comum do Skipper, montado do adaptador `.skipper.toml`.

Uso:
  sk_preamble.py show --config <toml> --role <papel> --harness <nome> [--model <modelo>] [--runner <runner>]

É a camada injetada pelos runners que não têm definição própria de agente (Codex e Muse).
Reusa a constante do heading do relatório e o formatador de trailer de `sk_handoff`; chave
obrigatória ausente/vazia é erro de montagem (falha fechado, saída 2 listando as chaves).
O papel `fixer` é suportado pela API/`show`; os runners não expõem `--role fixer`: a
correção roda como `implementer` + `--session` e recebe o preâmbulo de implementador.
"""

from __future__ import annotations

import argparse
import sys

import sk_config
import sk_handoff

REPORT_HEADING = sk_handoff.REPORT_HEADING

IMPLEMENTER_ROLES = (
    "implementer",
    "implementer_risk",
    "implementer_fallback",
    "implementer_bug",
    "fixer",
)
REVIEWER_ROLES = ("reviewer", "reviewer_risk", "final_review", "reviewer_round")
ARBITER_ROLES = (
    "arbiter",
    "arbiter_risk",
    "arbiter_triage",
    "arbiter_criteria",
    "arbiter_briefing",
    "arbiter_structural",
)
ROLES = ("implementer", "fixer", "reviewer", "arbiter")


def _role_family(role: str) -> str:
    if role in IMPLEMENTER_ROLES:
        return "fixer" if role == "fixer" else "implementer"
    if role in REVIEWER_ROLES:
        return "reviewer"
    if role in ARBITER_ROLES:
        return "arbiter"
    raise sk_handoff.HandoffError(
        f"papel inválido: {role!r} (esperado implementer, fixer, reviewer ou arbiter)"
    )


def _required_text(config: dict, dotted: str, missing: list[str]) -> str:
    node = config
    for part in dotted.split("."):
        if not isinstance(node, dict):
            node = None
            break
        node = node.get(part)
    if not isinstance(node, str) or not node.strip():
        missing.append(dotted)
        return ""
    return node.strip()


def _reviewer_may_run_tests(config: dict, harness: str) -> bool:
    name = harness.strip().casefold()
    harness_cfg = (config.get("harness") or {}).get(name) or {}
    if "reviewer_may_run_tests" in harness_cfg:
        return bool(harness_cfg["reviewer_may_run_tests"])
    return name == "claude"


def _missing_error(missing: list[str]) -> sk_handoff.HandoffError:
    unique = list(dict.fromkeys(missing))
    return sk_handoff.HandoffError(
        "chaves obrigatórias ausentes/vazias: " + ", ".join(unique)
    )


def build(
    config: dict, role: str, harness: str, model: str | None = None, runner: str | None = None
) -> str:
    """Monta o preâmbulo do papel a partir do adaptador; falha fechado se faltar chave."""
    role_text = str(role or "").strip()
    family = _role_family(role_text)
    harness_text = str(harness or "").strip()
    if not harness_text:
        raise _missing_error(["harness"])
    model_text = str(model or "").strip()

    if family in ("implementer", "fixer"):
        missing: list[str] = []
        stories = _required_text(config, "docs.stories", missing)
        bugs = _required_text(config, "docs.bugs", missing)
        spec = _required_text(config, "docs.spec", missing)
        build_cmd = _required_text(config, "verify.build", missing)
        focused_cmd = _required_text(config, "verify.focused", missing)
        lang = _required_text(config, "commit.lang", missing)
        template = _required_text(config, "commit.trailer_template", missing)
        if not model_text:
            missing.append("model")
        if missing:
            raise _missing_error(missing)
        trailer = sk_handoff.format_trailer(config, model_text, runner or harness_text)
        intro = (
            "Você é o corretor (continuação da sessão do implementador)"
            if family == "fixer"
            else "Você é o implementador (e, nas rodadas de correção, o corretor)"
        )
        focused_note = (
            f"`{focused_cmd}` (troque `{{tests}}` pelos alvos selecionados)"
            if "{tests}" in focused_cmd
            else f"`{focused_cmd}`"
        )
        if family == "fixer":
            intro += (
                " de uma unidade delegada pela skill `skipper`, sem interação humana. "
                "Siga o prompt do orquestrador montado por `sk_handoff` e corrija somente "
                "os achados aceitos que ele listar."
            )
        else:
            intro += (
                " de uma unidade delegada pela skill `skipper`, sem interação humana: o "
                "orquestrador lê somente a sua última mensagem e o que ficou no Git. Siga "
                "o prompt do orquestrador montado por `sk_handoff`."
            )
        lines = [
            intro,
            "",
            "Limites:",
            "- Trabalhe só nesta worktree e na branch atual. O sandbox nega o resto da pasta "
            "pessoal; não tente contorná-lo.",
            "- Não publique, não abra PR nem faça merge: nada de `git push`, `pull`, `fetch`, "
            "`rebase`, `switch`, `worktree`, `stash`, `clean`, `reset --hard`, `gh`, `curl` "
            "ou `wget`. Não reescreva histórico. Não marque critérios nem itens em "
            f"`{stories}`/`{bugs}` e não edite `{spec}`; não toque no checkout principal.",
            f"- Verificação: rode `{build_cmd}` e {focused_note} em primeiro plano; não rode "
            "a suíte completa (o orquestrador roda depois).",
            "- Não faça perguntas: se faltar algo indispensável, preserve o que já é seguro, "
            "pare e reporte a dúvida; não escolha sozinho.",
            f"- Commits em {lang}, curtos, com o trailer `{trailer}` (o modelo real do papel; "
            "não use outro trailer).",
            "",
            "Deixe a árvore limpa antes de encerrar. A última mensagem é o relatório lido pelo "
            f"orquestrador: comece pelo cabeçalho `{REPORT_HEADING}` e inclua arquivos e "
            "motivos, commits, comandos e resultados, a evidência de cada critério, "
            "aprendizados candidatos e dúvidas.",
        ]
        return "\n".join(lines)

    if family == "reviewer":
        may_run = _reviewer_may_run_tests(config, harness_text)
        if may_run:
            tests_line = (
                "Você pode rodar build e testes focados, conforme "
                f"`harness.{harness_text.casefold()}.reviewer_may_run_tests` do adaptador "
                "informado no prompt, desde que não alterem arquivos versionados; não rode a "
                "suíte completa."
            )
        else:
            tests_line = (
                "Não rode build nem testes "
                f"(`harness.{harness_text.casefold()}.reviewer_may_run_tests` é falso no "
                "adaptador): a evidência de execução vem no prompt do orquestrador."
            )
        lines = [
            "Você é o revisor adversarial de uma unidade delegada pela skill `skipper`, em "
            "uma instância nova a cada rodada, sem interação humana. Siga o prompt do "
            "orquestrador montado por `sk_handoff` e audite somente o que está no Git.",
            "",
            "Limites:",
            "- Atue somente em leitura na worktree e na branch atuais: inspecione com "
            "`git diff`, `git status`, `git log`, `git show` e leitura de arquivos. Não edite, "
            "não faça commit, não faça push/PR/merge, não marque critérios e não toque no "
            "checkout principal; o sandbox e as permissões do harness negam escrita, não "
            "tente contorná-los.",
            f"- {tests_line}",
            "- Leitura dirigida: leia só as seções e caminhos indicados no prompt; nunca leia "
            "documentos canônicos inteiros.",
            "- Não faça perguntas: se faltar evidência ou algo indispensável, pare e reporte "
            "a lacuna.",
            "",
            "A última mensagem segue exatamente o formato de saída pedido pelo prompt, "
            "começando pelo primeiro heading dele (ex.: `## Veredito` no revisor), sem "
            "cabeçalho adicional; traga o veredito e os achados com `arquivo:linha` em cada "
            "achado.",
        ]
        return "\n".join(lines)

    lines = [
        "Você é o árbitro de uma unidade delegada pela skill `skipper`, em uma instância "
        "nova a cada chamada, sem interação humana. Siga o prompt do orquestrador montado "
        "por `sk_handoff`; decida pelo que você mesmo conferir no código e na spec, não pelo "
        "que o prompt afirma que outro papel concluiu.",
        "",
        "Limites:",
        "- Atue somente em leitura na worktree e na branch atuais: inspecione com "
        "`git diff`, `git status`, `git log`, `git show` e leitura de arquivos. Não edite, "
        "não faça commit, não faça push/PR/merge, não marque critérios e não toque no "
        "checkout principal; o sandbox e as permissões do harness negam escrita, não tente "
        "contorná-los.",
        "- Não rode build nem testes em nenhuma hipótese, mesmo que o harness permita ao "
        "revisor: a evidência de execução vem no prompt.",
        "- Leitura dirigida: leia só as seções e caminhos indicados no prompt; nunca leia "
        "documentos canônicos inteiros.",
        "- Não faça perguntas: se faltar evidência ou algo indispensável, pare e reporte a "
        "lacuna; na dúvida entre aceitar e rejeitar um blocker ou major, aceite.",
        "",
        "A última mensagem segue exatamente o formato de saída pedido pelo prompt, "
        "começando pelo primeiro heading dele (ex.: `## Decisões` na triagem), sem "
        "cabeçalho adicional; traga cada decisão com `arquivo:linha` ou a seção que a "
        "sustenta.",
    ]
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sk_preamble.py", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    show = sub.add_parser("show", help="imprime o preâmbulo de um papel")
    show.add_argument("--config", required=True, help="caminho do .skipper.toml")
    show.add_argument("--role", required=True, help="implementer, fixer, reviewer ou arbiter")
    show.add_argument("--harness", required=True, help="harness do papel")
    show.add_argument("--model", help="modelo real do papel (para o trailer)")
    show.add_argument("--runner", help="runner externo do papel (e-mail de {email} no trailer)")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = sk_config.load_config(config=args.config)
        rendered = build(config, args.role, args.harness, args.model, args.runner)
    except (sk_config.ConfigError, sk_handoff.HandoffError) as exc:
        print(f"sk_preamble: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"sk_preamble: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(rendered + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
