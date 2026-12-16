"""Interface dos perfis de entrega e helpers compartilhados dos ganchos.

Cada gancho recebe a fachada `ctx` (mutate/log/out/run), nunca abre trava própria e devolve
`{done, warnings, data}` ou levanta `Fail`/`Usage`. Os efeitos persistentes continuam via
`ctx.mutate`; `ctx.done`, `ctx.warnings` e `ctx.data` são aplicados pelo núcleo a partir do
resultado do gancho.
"""

from __future__ import annotations

import sk_done
import sk_unit
import sk_unit_core


def make_result(done=None, warnings=None, data=None) -> dict:
    return {
        "done": list(done or []),
        "warnings": list(warnings or []),
        "data": dict(data or {}),
    }


def capture_result(ctx, fn, *args, **kwargs):
    """Executa um helper legado que escreve em ctx e devolve `(resultado, valor)`.

    Em sucesso, as listas/dados anexados ao ctx são recolhidos no resultado e removidos do
    ctx para o núcleo aplicar exatamente uma vez no mesmo ponto do call site. Em exceção, o
    ctx parcial permanece intacto (como hoje, para o JSON de falha manter o progresso).
    """
    done_start, warnings_start = len(ctx.done), len(ctx.warnings)
    data_before = dict(ctx.data)
    value = fn(*args, **kwargs)
    done = list(ctx.done[done_start:])
    warnings = list(ctx.warnings[warnings_start:])
    data = {
        key: value_
        for key, value_ in ctx.data.items()
        if key not in data_before or value_ != data_before[key]
    }
    del ctx.done[done_start:]
    del ctx.warnings[warnings_start:]
    for key in list(ctx.data):
        if key not in data_before:
            del ctx.data[key]
        else:
            ctx.data[key] = data_before[key]
    return make_result(done, warnings, data), value


def validate_brief_budget(ctx, source, max_tokens: int, *, open_mode: bool = False):
    """Aplica o teto de tokens do brief e invalida a referência anterior na recusa."""
    try:
        tokens = sk_unit.brief_tokens(source)
    except (OSError, UnicodeDecodeError) as exc:
        if open_mode:
            ctx.mutate(lambda _s, unit: unit.__setitem__("brief_path", None))
            raise sk_unit_core.Fail("brief_ilegivel", f"brief registrado ilegível: {exc}")
        raise sk_unit_core.Usage(f"brief ilegível: {exc}")
    if tokens > max_tokens:
        ctx.mutate(lambda _s, unit: unit.__setitem__("brief_path", None))
        if open_mode:
            raise sk_unit_core.Fail(
                "brief_grande",
                f"brief registrado com ~{tokens} tokens (teto {max_tokens}); "
                "registre um brief novo com `artifacts --brief`",
            )
        raise sk_unit_core.Fail(
            "brief_grande",
            f"brief com ~{tokens} tokens (teto {max_tokens}); corte contexto "
            "acessório sem remover os campos 2–6 (handoff-templates.md §0.2)",
        )
    return tokens


class DeliveryProfile:
    """Ganchos com implementação padrão neutra (o perfil concreto sobrescreve)."""

    name = "base"

    # ---- abertura / higiene / publicação ----
    def pre_open(self, ctx, args) -> dict:
        return make_result()

    def prepare_worktree(self, ctx, wt, reused, args) -> dict:
        return make_result()

    def hygiene_extra(self, ctx, wt, changed, added) -> dict:
        generated = ctx.config["hygiene"]["ignore_generated"]
        warnings = []
        for path in added:
            base = path.rsplit("/", 1)[-1]
            if (
                sk_unit.TEMP_FILE_RE.search(base)
                or base == ".DS_Store"
                or sk_unit.matches_ignored_generated(path, generated)
            ):
                warnings.append(f"arquivo temporário/gerado adicionado no diff: {path}")
        return make_result(done=["temp_files"], warnings=warnings)

    def publish_after(self, ctx, head, pushed) -> dict:
        return make_result()

    def on_base_advanced(self, ctx, reason, phase="sync_required") -> dict:
        return make_result()

    # ---- PR ----
    def pr_extra_checks(self, ctx, wt, head) -> dict:
        result, _ = capture_result(ctx, sk_unit.check_pr_checks, ctx, wt)
        if sk_done.is_before_pr(ctx.config):
            base_ref = (
                ((ctx.config.get("queue") or {}).get("ref") or "").strip()
                or ctx.origin_main
            )
            try:
                outcome = sk_done.check_unit(
                    ctx.unit_id,
                    wt,
                    config=ctx.config,
                    ref="HEAD",
                    base=base_ref,
                )
            except sk_done.DoneError as exc:
                raise sk_unit_core.Fail(exc.check, exc.detail, **exc.extra)
            result["done"].append("on_done")
            result["data"]["on_done"] = outcome
        return result

    def pr_identity(self, ctx, wt, args) -> dict:
        repository = None
        prs = sk_unit.open_prs(wt, ctx.branch, repository, base=ctx.main_branch)
        return make_result(data={"repository": repository, "registered": None, "prs": prs})

    def pr_event(self, ctx, pr, event, repository=None, registered=None) -> dict:
        return make_result()

    # ---- evidências / artefatos ----
    def validate_artifact(self, ctx, field, source) -> dict:
        if field != "brief_path":
            return make_result()
        android = ctx.config["delivery"]["android"]
        validate_brief_budget(
            ctx, source, android["brief_max_tokens"], open_mode=False
        )
        return make_result()

    def evidence_collect(self, ctx) -> dict:
        raise sk_unit_core.Fail(
            "no_suite_evidence", "o perfil de entrega atual não coleta suíte local"
        )

    # ---- observação / entrega Android ----
    def observe(self, ctx) -> dict:
        return make_result()

    def design_review_required(self, unit) -> bool:
        return False

    def design_review(self, ctx, args) -> dict:
        raise sk_unit_core.Fail(
            "not_foundation", "revisão de desenho não se aplica ao perfil de entrega atual"
        )

    def final_review(self, ctx, args) -> dict:
        raise sk_unit_core.Fail(
            "not_android",
            "review-final é o gate de entrega Android; iOS conserva suas rodadas",
        )

    def candidate_gate(self, ctx, args) -> dict:
        raise sk_unit_core.Fail(
            "not_supported",
            "o perfil de entrega atual não implementa gate de candidato",
        )

    def candidate_gate_required(self, unit) -> bool:
        return False

    def review_worktree(self, ctx):
        return ctx.wt

    def integration_checks(self, ctx, args) -> dict:
        raise sk_unit_core.Fail(
            "integration_not_pending",
            "não há integração Android concorrente pendente",
        )

    def integration_capability(self, ctx, action, args) -> dict:
        raise sk_unit_core.Fail(
            "integration_not_pending",
            "não há integração Android pendente para reconciliar",
        )

    def integration_pending(self, unit) -> bool:
        return False

    # ---- QA / merge / pós-merge ----
    def qa_prepare(self, ctx, args) -> dict:
        raise sk_unit_core.Fail(
            "not_supported", "qa-prepare não é suportado pelo perfil de entrega atual"
        )

    def qa_green(self, ctx, args) -> dict:
        raise sk_unit_core.Fail(
            "not_supported", "qa-green não é suportado pelo perfil de entrega atual"
        )

    def merge(self, ctx) -> dict:
        raise sk_unit_core.Fail(
            "not_supported", "merge não é suportado pelo perfil de entrega atual"
        )

    def reconcile(self, ctx) -> dict:
        raise sk_unit_core.Fail(
            "not_supported", "reconcile não é suportado pelo perfil de entrega atual"
        )

    def post_merge_cleanup(self, ctx, pr, switch_canonical=False) -> dict:
        return make_result(data={"pending": False})

    def project_status(self, ctx, unit, event="project", pr=None) -> dict:
        if event == "already":
            already = (
                unit.get("status") == "merged"
                and (unit.get("pr") or {}).get("state") == "MERGED"
            )
            return make_result(data={"already": already, "completion_notified": False})
        return make_result()
