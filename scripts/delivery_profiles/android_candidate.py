"""Perfil de entrega `android_candidate`: candidato/PR/SHA, revisão final, D-029/D-065,
`merged_pending_validation`, integração concorrente, worktree preservada e limpeza de cache."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import time
from pathlib import Path
from urllib.parse import urlparse

import sk_config
import sk_delivery
import sk_opencode_runner
import sk_merge_lock
import sk_review
import sk_state
import sk_unit
import sk_unit_core
from .base import (
    DeliveryProfile,
    capture_result,
    make_result,
    validate_brief_budget,
)




def _android_config(source):
    config = source if isinstance(source, dict) else getattr(source, "config", None)
    defaults = sk_config.default_sections()["delivery"]["android"]
    if isinstance(config, dict):
        delivery = config.get("delivery")
        if isinstance(delivery, dict) and isinstance(delivery.get("android"), dict):
            return {**defaults, **delivery["android"]}
    return defaults


def android_qa_checklist(config):
    android = _android_config(config)
    gate = list(android["integration"]) or [*android["each_sha"], *android["candidate"]]
    gate_how = " + ".join(gate) if gate else (
        "configure delivery.android.integration/each_sha/candidate no .skipper.toml"
    )
    device = android.get("device") or ""
    lock_script = android.get("device_lock_script") or ""
    if device and lock_script:
        device_how = f"{device} via {lock_script}"
    elif device:
        device_how = device
    elif lock_script:
        device_how = lock_script
    else:
        device_how = "configure delivery.android.device no .skipper.toml"
    checklist = android.get("qa_checklist") or sk_config.DEFAULT_ANDROID_QA_CHECKLIST
    result = []
    for item in checklist:
        how = str(item.get("how", ""))
        how = how.replace("{gate}", gate_how).replace("{device}", device_how)
        result.append({"item": item["item"], "how": how})
    return result


def warn_android_disk_space(ctx):
    """Aviso não bloqueante de pouco espaço livre na base de worktrees (BUG-287)."""
    min_free = sk_unit.ANDROID_MIN_FREE_BYTES
    android_dir = Path(_android_config(ctx)["gradlew_path"]).parent
    probe = Path(ctx.base).expanduser()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free = shutil.disk_usage(probe).free
    except OSError:
        return
    if free >= min_free:
        return
    ctx.warnings.append(
        f"espaço livre baixo na base de worktrees ({free / 1024**3:.1f} GiB livres, "
        f"mínimo {min_free / 1024**3:.0f} GiB): uma unidade Android pode "
        "encher o disco (cache Gradle isolado + builds); libere espaço antes de continuar — "
        f"a limpeza automática só remove .gradle-<unidade>, build/ e {android_dir}/build/ das "
        "unidades mescladas, nunca ~/.gradle nem o AVD"
    )


def require_android_each_sha(ctx):
    if not ctx.config["delivery"]["android"]["each_sha"]:
        raise sk_unit_core.Usage(
            "delivery.android.each_sha ausente/vazio no .skipper.toml: unidade Android "
            "exige os checks de cada SHA"
        )


def _pre_open_android(ctx, args):
    sk_unit.require_android_each_sha(ctx)
    # Pré-voo: caches de unidades Android já mescladas que ficaram para trás saem antes de abrir
    # a próxima (a limpeza pós-merge pode ter falhado); depois o aviso de espaço usa o valor real.
    sk_unit.sweep_merged_android_caches(ctx)
    sk_unit.warn_android_disk_space(ctx)
    # O passo de brief precede a worktree (runbook §2.1): sem ele o pacote Android não começa.
    brief_max_tokens = ctx.config["delivery"]["android"]["brief_max_tokens"]
    brief = ctx.unit.get("brief_path")
    if not brief:
        raise sk_unit_core.Fail(
            "missing_brief",
            f"{ctx.unit_id} é android e não tem brief; compile e registre com "
            "`sk_unit.py artifacts --brief` (runbook §2.1)",
        )
    if not Path(brief).is_file():
        raise sk_unit_core.Fail("brief_missing", f"brief registrado não existe mais: {brief}")
    validate_brief_budget(ctx, brief, brief_max_tokens, open_mode=True)


# ---------------------------------------------------------------- delivery state


def android_foundation(unit) -> bool:
    profile = unit.get("delivery_profile")
    if profile is not None:
        return profile == "android_candidate" and bool(unit.get("foundation"))
    return unit.get("platform") == "android" and bool(unit.get("foundation"))


def integration_pending(unit):
    return (unit.get("delivery") or {}).get("phase") == "merged_pending_validation"


def delivery_update(ctx, operation, outer=False):
    def record(_state, unit):
        state = copy.deepcopy(unit.get("delivery") or sk_delivery.initial())
        if not outer and state.get("phase") == "merged_pending_validation":
            validation = (state.get("integration") or {}).get("validation")
            if not validation:
                raise sk_unit_core.Fail(
                    "integration_prepare_required",
                    "rode integration-prepare antes das evidências da integração",
                )
            operation(validation)
            sk_delivery.refresh_phase(validation, ctx.profile.design_review_required(unit))
            sk_delivery.touch(state)
        else:
            operation(state)
            sk_delivery.refresh_phase(state, ctx.profile.design_review_required(unit))
        unit["delivery"] = state
        sk_unit.project_delivery(unit)

    ctx.mutate(record)


def project_delivery(unit):
    """Projeções para status/watchdogs antigos; os gates só consultam delivery."""
    outer = unit["delivery"]
    pending = sk_unit.integration_pending(unit)
    state = ((outer.get("integration") or {}).get("validation") or sk_delivery.initial()) if pending else outer
    if pending and not (outer.get("integration") or {}).get("validation"):
        previous = (outer.get("integration") or {}).get("previous_validation") or {}
        state["qa_required"] = outer["qa_required"] or bool(previous.get("qa_required"))
    candidate = state.get("candidate") or {}
    identity = candidate.get("identity") or {}
    current_review = state.get("active_review_id")
    valid = not state.get("invalidated_reason")
    for kind, field in (("design", "design_review"), ("qa", "user_test")):
        records = state[f"{kind}_requests"]
        item = copy.deepcopy(records[-1]) if records else {}
        matching = valid and item.get("candidate_id") == candidate.get("id") and item.get("review_id") == current_review
        approved = matching and bool(item.get("approved"))
        if kind == "design":
            if AndroidCandidateProfile().design_review_required(unit):
                unit[field] = {**item, "needed": True, "approved": approved,
                               "sha": identity.get("head_sha"), "pr": identity.get("pr"),
                               "branch": identity.get("branch")}
        elif state["qa_required"]:
            item = item or {"checklist": (unit.get(field) or {}).get("checklist", [])}
            unit[field] = {**item, "needed": True, "awaiting": not approved,
                           "prepared_head": identity.get("head_sha") if matching else None}
    phase = state["phase"]
    if pending:
        pr = unit["pr"]
        unit["pr"] = {**(pr if isinstance(pr, dict) else {}), "number": sk_state.pr_number(pr),
                      "state": "MERGED", "merged_at": outer["merge"]["receipt"]["merged_at"]}
        unit["status"] = "merged_pending_validation"
        return
    unit["status"] = ("awaiting_user_qa" if phase in ("design_pending", "qa_pending")
                      else "review" if phase in ("review_required", "review_running")
                      else "fixing" if phase == "changes_required"
                      else "merged" if phase == "merged" else "verifying")


def invalidate_delivery(ctx, reason, phase="editing"):
    sk_unit.delivery_update(ctx, lambda state: sk_delivery.invalidate(state, reason, phase))


def evidence_state(unit):
    outer = unit.get("delivery") or sk_delivery.initial()
    if sk_unit.integration_pending(unit):
        validation = (outer.get("integration") or {}).get("validation")
        if not validation:
            raise sk_unit_core.Fail(
                "integration_prepare_required",
                "merge já ocorreu; rode integration-prepare para validar o commit efetivo",
            )
        return validation
    return outer


def evidence_worktree(ctx):
    if sk_unit.integration_pending(ctx.unit):
        path = (ctx.unit["delivery"].get("integration") or {}).get("worktree")
        if not path:
            raise sk_unit_core.Fail(
                "integration_prepare_required",
                "rode integration-prepare antes de lançar o revisor da integração",
            )
        return path
    return ctx.wt


# ---------------------------------------------------------------- PR Android


def android_pr(ctx, number=None, expected_branch=True):
    number = number if number is not None else sk_state.pr_number(ctx.unit.get("pr"))
    if number is None:
        raise sk_unit_core.Fail(
            "no_pr", f"{ctx.unit_id}: abra e registre o PR antes da entrega Android"
        )
    origin = sk_unit.text(sk_unit.git(ctx.canonical, "remote", "get-url", "origin"))
    if not origin:
        raise sk_unit_core.Fail("repository_unknown", "origin ausente")
    repository = sk_unit.gh_json(
        ctx.canonical, "repo", "view", origin, "--json", "id,nameWithOwner,url"
    )
    name = repository.get("nameWithOwner")
    if not repository.get("id") or not name or not re.fullmatch(r"[\w.-]+/[\w.-]+", name):
        raise sk_unit_core.Fail(
            "repository_unknown", "não foi possível identificar o repositório do origin"
        )
    host = urlparse(repository.get("url") or "").hostname
    if not host or not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        raise sk_unit_core.Fail("repository_unknown", "host do origin ausente/inválido")
    info = sk_unit.gh_json(
        ctx.canonical, "api", f"repos/{name}/pulls/{number}", "--hostname", host
    )
    base, head = info.get("base") or {}, info.get("head") or {}
    base_repo, head_repo = base.get("repo") or {}, head.get("repo") or {}
    if base_repo.get("node_id") != repository["id"] or base_repo.get("full_name", "").lower() != name.lower():
        raise sk_unit_core.Fail(
            "pr_repository_mismatch", "repositório base do PR diverge do origin registrado"
        )
    if head_repo.get("node_id") != repository["id"]:
        raise sk_unit_core.Fail("pr_repository_mismatch", "head do PR pertence a outro repositório")
    if info.get("number") != number or not info.get("node_id"):
        raise sk_unit_core.Fail("pr_identity", "identidade estável do PR ausente/divergente")
    if base.get("ref") != ctx.main_branch:
        raise sk_unit_core.Fail(
            "pr_base_mismatch", f"a base do PR deve ser {ctx.main_branch}"
        )
    if expected_branch and head.get("ref") != ctx.branch:
        raise sk_unit_core.Fail(
            "pr_branch_mismatch", "a branch head do PR difere da branch registrada"
        )
    identity = {"host": host, "repo": name, "repo_id": repository["id"], "head_repo_id": head_repo["node_id"],
                "pr": number, "pr_id": info["node_id"], "branch": head["ref"],
                "head_sha": head.get("sha"), "base_ref": ctx.main_branch, "base_sha": base.get("sha")}
    if not all(identity.values()):
        raise sk_unit_core.Fail("pr_identity", "PR sem SHA de head/base ou identidade completa")
    return info, identity


def _pr_identity_android(ctx, wt, args):
    repository = sk_unit.text(sk_unit.git(wt, "remote", "get-url", "origin"))
    prs = sk_unit.open_prs(wt, ctx.branch, repository, base=ctx.main_branch)
    if len(prs) > 1:
        raise sk_unit_core.Fail(
            "ambiguous_pr",
            "mais de um PR corresponde à branch/base; registre a identidade correta explicitamente",
        )
    registered = sk_state.pr_number(ctx.unit.get("pr"))
    if args.replace_closed:
        if not registered or not (args.reason or "").strip():
            raise sk_unit_core.Fail("pr_replacement", "substituição exige PR Android registrado e --reason")
        old_info, old_identity = sk_unit.android_pr(ctx)
        if old_info.get("state") != "closed" or old_info.get("merged"):
            raise sk_unit_core.Fail("pr_replacement", "só PR fechado sem merge pode ser substituído")

        def replace(_run, unit):
            state = copy.deepcopy(unit.get("delivery") or sk_delivery.initial())
            state.setdefault("pr_replacements", []).append({"identity": old_identity,
                "reason": args.reason.strip(), "recorded_at": sk_state.now_local()})
            sk_delivery.invalidate(state, "PR fechado substituído explicitamente", "review_required")
            unit["delivery"], unit["pr"] = state, None
            sk_unit.project_delivery(unit)

        # Registro atômico antes da criação; retry sem --replace-closed completa a operação.
        ctx.mutate(replace)
        registered = None
    return repository, registered, prs


def _pr_event_android(ctx, pr, event, repository=None, registered=None):
    if event in ("created", "adopted"):
        sk_unit.delivery_update(ctx, lambda state: state.__setitem__("test_gate_required", True))


def _publish_after_android(ctx, head, pushed):
    if not ctx.unit.get("pr"):
        return
    sk_unit.observe_delivery(ctx)


def _observe_delivery(ctx):
    if sk_unit.integration_pending(ctx.unit):
        return sk_unit.observe_integration(ctx)
    ctx.need_worktree()
    try:
        if sk_unit.branch_of(ctx.wt) != ctx.branch:
            raise sk_unit_core.Fail("branch", "branch atual da worktree difere da registrada")
        dirty = sk_unit.dirty_files(ctx.wt)
        if dirty:
            raise sk_unit_core.Fail(
                "dirty",
                "worktree suja; evidências do candidato não podem ser usadas",
                files=dirty,
            )
        if sk_unit.git(ctx.wt, "fetch", "origin", ctx.main_branch).returncode != 0:
            raise sk_unit_core.Usage(f"git fetch origin {ctx.main_branch} falhou")
        local = sk_unit.rev(ctx.wt, "HEAD")
        remote = sk_unit.remote_head(ctx.wt, ctx.branch)
        if not remote:
            raise sk_unit_core.Fail(
                "branch_missing", "branch remota ausente com entrega Android pendente"
            )
        if remote != local:
            raise sk_unit_core.Fail(
                "branch_remote_mismatch",
                "HEAD local e branch remota divergem; publique antes de revisar",
            )
        info, identity = sk_unit.android_pr(ctx)
        if info.get("state") != "open" or info.get("merged"):
            raise sk_unit_core.Fail("pr_not_open", "PR não está aberto")
        if identity["head_sha"] != local:
            raise sk_unit_core.Fail(
                "pr_head_mismatch", "SHA do PR difere do HEAD local/remoto"
            )
        main = sk_unit.rev(ctx.wt, ctx.origin_main)
        if identity["base_sha"] != main or not sk_unit.is_ancestor(ctx.wt, main, local):
            raise sk_unit_core.Fail(
                "main_not_synced",
                f"{ctx.main_branch} avançou; rode sync-main, valide, publique e revise o novo candidato",
            )
    except sk_unit_core.Fail as exc:
        sk_unit.invalidate_delivery(
            ctx,
            str(exc),
            "sync_required" if getattr(exc, "check", "") == "main_not_synced" else "editing",
        )
        raise
    needed = bool((ctx.unit.get("user_test") or {}).get("needed"))

    def synchronize(state):
        sk_delivery.synchronize(state, identity, sk_state.now_local(), needed)

    sk_unit.delivery_update(ctx, synchronize)
    return info, identity


def android_merge_receipt(ctx):
    info, identity = sk_unit.android_pr(ctx)
    if not info.get("merged"):
        raise sk_unit_core.Fail("pr_not_merged", "o PR ainda não foi mesclado")
    outer = ctx.unit.get("delivery") or sk_delivery.initial()
    expected = (outer.get("candidate") or {}).get("identity") or {}
    compared = {**identity, "base_sha": expected.get("base_sha")}
    if compared != expected:
        raise sk_unit_core.Fail(
            "merge_identity", "PR/head do recibo difere do candidato aprovado"
        )
    commit = info.get("merge_commit_sha")
    if not commit:
        raise sk_unit_core.Fail("merge_receipt", "PR mesclado sem SHA do merge")
    sk_unit.must(
        sk_unit.git(ctx.canonical, "fetch", "origin", ctx.main_branch),
        "fetch do recibo de merge",
    )
    parents = sk_unit.text(
        sk_unit.git(ctx.canonical, "show", "-s", "--format=%P", commit)
    ).split()
    if len(parents) != 2 or parents[1] != expected.get("head_sha"):
        raise sk_unit_core.Fail(
            "merge_receipt", "merge não tem exatamente o head aprovado como segundo pai"
        )
    if not sk_unit.is_ancestor(ctx.canonical, commit, ctx.origin_main) or not sk_unit.is_ancestor(
        ctx.canonical, expected["base_sha"], parents[0]
    ):
        raise sk_unit_core.Fail(
            "merge_receipt",
            "merge não está na main ou sua base reescreveu o histórico validado",
        )
    receipt = {"merge_commit": commit, "base_sha": parents[0], "head_sha": parents[1],
               "merged_at": info.get("merged_at")}
    return compared, receipt


def observe_integration(ctx):
    compared, receipt = sk_unit.android_merge_receipt(ctx)
    outer = ctx.unit["delivery"]
    if receipt != outer["merge"].get("receipt"):
        raise sk_unit_core.Fail("merge_receipt", "recibo da integração divergiu")
    integration = outer["integration"]
    wt, branch = integration.get("worktree"), integration.get("branch")
    if not wt or not Path(wt).is_dir() or not integration.get("validation"):
        raise sk_unit_core.Fail(
            "integration_prepare_required",
            "rode integration-prepare antes de validar a integração",
        )
    if integration.get("corrective"):
        checked = sk_unit.corrective_receipt(
            ctx,
            integration["corrective"]["identity"]["pr"],
            integration["merge_commit"],
        )
        if checked != integration["corrective"]:
            raise sk_unit_core.Fail(
                "integration_receipt", "identidade/recibo do PR corretivo divergiu"
            )
    if not sk_unit.is_ancestor(
        ctx.canonical, receipt["merge_commit"], integration["merge_commit"]
    ) or not sk_unit.is_ancestor(
        ctx.canonical, integration["merge_commit"], ctx.origin_main
    ):
        raise sk_unit_core.Fail(
            "integration_receipt",
            "alvo integrado não descende do merge original na main",
        )
    if (
        sk_unit.branch_of(wt) != branch
        or sk_unit.rev(wt, "HEAD") != integration["merge_commit"]
        or sk_unit.dirty_files(wt)
    ):
        sk_unit.invalidate_delivery(ctx, "worktree de integração divergiu do commit mesclado")
        raise sk_unit_core.Fail(
            "integration_worktree",
            "restaure branch/HEAD/árvore da worktree de integração registrada",
        )
    identity = {**compared, "kind": "integration", "branch": branch,
                "pr_head_branch": compared["branch"], "pr_head_sha": compared["head_sha"],
                "head_sha": integration["merge_commit"], "base_sha": integration["base_sha"],
                "integration_id": integration["id"], "corrective": integration.get("corrective")}
    sk_unit.delivery_update(
        ctx,
        lambda state: sk_delivery.synchronize(
            state, identity, sk_state.now_local(), outer["qa_required"]
        ),
    )
    return identity


def corrective_receipt(ctx, number, target):
    info, identity = sk_unit.android_pr(ctx, number, expected_branch=False)
    if not info.get("merged") or info.get("merge_commit_sha") != target:
        raise sk_unit_core.Fail(
            "integration_correction",
            "PR corretivo deve estar mesclado na main exatamente em --sha",
        )
    sk_unit.must(
        sk_unit.git(ctx.canonical, "fetch", "origin", ctx.main_branch),
        "fetch da correção integrada",
    )
    parents = sk_unit.text(
        sk_unit.git(ctx.canonical, "show", "-s", "--format=%P", target)
    ).split()
    if (
        len(parents) != 2
        or parents[1] != identity["head_sha"]
        or not sk_unit.is_ancestor(ctx.canonical, target, ctx.origin_main)
    ):
        raise sk_unit_core.Fail(
            "integration_correction",
            "merge corretivo não está na main ou não contém o head exato do PR",
        )
    # A base da API acompanha main; a identidade arquivada usa a base efetiva imutável.
    identity["base_sha"] = parents[0]
    return {"identity": identity, "receipt": {"merge_commit": target, "base_sha": parents[0],
            "head_sha": parents[1], "merged_at": info.get("merged_at")}}


def _cmd_integration_supersede(ctx, args):
    if not sk_unit.integration_pending(ctx.unit):
        raise sk_unit_core.Fail(
            "integration_not_pending",
            "não há integração Android pendente para reconciliar",
        )
    if not args.reason.strip():
        raise sk_unit_core.Fail(
            "integration_reason", "registre o diagnóstico e o motivo da substituição"
        )
    _, receipt = sk_unit.android_merge_receipt(ctx)
    outer = ctx.unit["delivery"]
    current = outer["integration"]
    if receipt != outer["merge"]["receipt"]:
        raise sk_unit_core.Fail("merge_receipt", "recibo original divergiu")
    if current["id"] != args.integration_id:
        if (
            current.get("supersedes") == args.integration_id
            and current.get("corrective", {}).get("identity", {}).get("pr") == args.pr
            and current["merge_commit"] == args.sha
            and current.get("reason") == args.reason.strip()
        ):
            if sk_unit.corrective_receipt(ctx, args.pr, args.sha) != current["corrective"]:
                raise sk_unit_core.Fail("integration_receipt", "recibo corretivo divergiu")
            ctx.out(integration_id=current["id"], next_step="integration-prepare")
            return
        raise sk_unit_core.Fail(
            "integration_stale", "ID não corresponde à integração pendente vigente"
        )
    validation = current.get("validation") or {}
    if any(r.get("status") == "running" for r in validation.get("reviews", [])):
        raise sk_unit_core.Fail(
            "review_running", "conclua/cancele o revisor antes de substituir o alvo"
        )
    correction = sk_unit.corrective_receipt(ctx, args.pr, args.sha)
    if (
        args.pr == sk_state.pr_number(ctx.unit["pr"])
        or args.sha == current["merge_commit"]
        or not sk_unit.is_ancestor(ctx.canonical, current["merge_commit"], args.sha)
    ):
        raise sk_unit_core.Fail(
            "integration_correction",
            "correção exige outro PR e merge descendente do alvo vigente",
        )

    def replace(state):
        previous = state["integration"]
        state.setdefault("integration_history", []).append(copy.deepcopy(previous))
        state["integration"] = {"id": sk_delivery.identifier(), "merge_commit": args.sha,
            "base_sha": correction["receipt"]["base_sha"], "corrective": correction,
            "supersedes": previous["id"], "reason": args.reason.strip(), "created_at": sk_state.now_local(),
            "worktree": None, "branch": None, "validation": None,
            "previous_validation": copy.deepcopy(previous.get("validation"))}
        sk_delivery.touch(state)

    sk_unit.delivery_update(ctx, replace, outer=True)
    ctx.out(
        integration_id=ctx.unit["delivery"]["integration"]["id"],
        next_step="integration-prepare",
    )


def _integration_worktree_pattern(ctx):
    return _android_config(ctx)["integration_worktree_pattern"]


def _integration_worktree_name(ctx, sha12):
    pattern = _integration_worktree_pattern(ctx)
    return pattern.format(unit=ctx.unit_id, sha12=sha12)


def _integration_branch_name(ctx, sha12):
    prefix = _android_config(ctx)["integration_branch_prefix"]
    return f"{prefix}-{ctx.unit_l}-{sha12}"


def _cmd_integration_prepare(ctx, args):
    if not sk_unit.integration_pending(ctx.unit):
        raise sk_unit_core.Fail(
            "integration_not_pending", "não há integração Android concorrente pendente"
        )
    _, receipt = sk_unit.android_merge_receipt(ctx)
    current = ctx.unit["delivery"]["integration"]
    if receipt != ctx.unit["delivery"]["merge"].get("receipt"):
        raise sk_unit_core.Fail("merge_receipt", "recibo divergiu")
    target_sha = current["merge_commit"]
    if current.get("corrective"):
        if (
            sk_unit.corrective_receipt(
                ctx, current["corrective"]["identity"]["pr"], target_sha
            )
            != current["corrective"]
        ):
            raise sk_unit_core.Fail("integration_receipt", "recibo corretivo divergiu")
    if not current.get("worktree"):
        target = Path(ctx.base) / _integration_worktree_name(ctx, target_sha[:12])
        branch = _integration_branch_name(ctx, target_sha[:12])
        if target.exists() or sk_unit.rev(
            ctx.canonical, f"refs/heads/{branch}"
        ):
            raise sk_unit_core.Fail(
                "integration_preexisting",
                "worktree/branch de integração preexistente não registrada",
            )

        def register(state):
            state["integration"].update(worktree=str(target), branch=branch)
            sk_delivery.touch(state)

        sk_unit.delivery_update(ctx, register, outer=True)
    current = ctx.unit["delivery"]["integration"]
    wt, branch = current["worktree"], current["branch"]
    if not Path(wt).exists():
        if sk_unit.rev(ctx.canonical, f"refs/heads/{branch}"):
            if sk_unit.rev(ctx.canonical, branch) != target_sha:
                raise sk_unit_core.Fail(
                    "integration_worktree", "branch de integração registrada divergiu"
                )
            command = ["worktree", "add", wt, branch]
        else:
            command = ["worktree", "add", "--no-track", "-b", branch, wt, target_sha]
        sk_unit.must(
            sk_unit.git(ctx.canonical, *command),
            "criação da worktree de integração",
        )
    if (
        not sk_unit.worktree_listed(ctx.canonical, wt)
        or sk_unit.branch_of(wt) != branch
        or sk_unit.rev(wt, "HEAD") != target_sha
        or sk_unit.dirty_files(wt)
    ):
        raise sk_unit_core.Fail(
            "integration_worktree",
            "worktree registrada não corresponde ao merge efetivo/árvore limpa",
        )
    if not current.get("validation"):
        def initialize(state):
            validation = copy.deepcopy(state["integration"].pop("previous_validation", None)) or sk_delivery.initial()
            validation.setdefault("correction_round", state.get("correction_round", 1))
            validation.setdefault("budget_import", copy.deepcopy(state.get("budget_import", {"legacy_review_round": 0})))
            validation["verification"] = None
            sk_delivery.invalidate(validation, "novo alvo de integração", "review_required")
            state["integration"]["validation"] = validation
            sk_delivery.touch(state)

        sk_unit.delivery_update(ctx, initialize, outer=True)
    identity = sk_unit.observe_integration(ctx)
    ctx.out(worktree=wt, branch=branch, merge_commit=target_sha,
            candidate=sk_unit.evidence_state(ctx.unit)["candidate"], next_step="integration-checks")


def checked_integration_checks(ctx):
    if not sk_unit.integration_pending(ctx.unit):
        return
    state = sk_unit.evidence_state(ctx.unit)
    proof = state.get("verification") or {}
    candidate = state["candidate"]
    if proof.get("candidate_id") != candidate["id"] or proof.get("passed") is not True:
        raise sk_unit_core.Fail(
            "integration_checks_pending",
            "rode integration-checks no commit efetivamente mesclado",
        )
    for command in proof.get("commands") or []:
        path = Path(command["log"])
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != command["digest"]:
            raise sk_unit_core.Fail(
                "integration_checks_pending",
                "log da validação de integração ausente/alterado",
            )


def _cmd_integration_checks(ctx, args):
    if not sk_unit.integration_pending(ctx.unit):
        raise sk_unit_core.Fail(
            "integration_not_pending",
            "não há integração Android concorrente pendente",
        )
    sk_unit.observe_integration(ctx)

    # Reexecutar checks após review exige outra revisão das evidências vigentes.
    def reset(state):
        state["verification"] = None
        if state.get("active_review_id"):
            sk_delivery.invalidate(state, "nova execução de checks de integração", "verifying")
        sk_delivery.touch(state)

    sk_unit.delivery_update(ctx, reset)
    sk_unit.observe_integration(ctx)
    candidate = copy.deepcopy(sk_unit.evidence_state(ctx.unit)["candidate"])
    wt = sk_unit.evidence_worktree(ctx)
    sk_unit.require_android_each_sha(ctx)
    android = ctx.config["delivery"]["android"]
    specs = android["integration"]
    if not specs:
        raise sk_unit_core.Usage(
            "delivery.android.integration vazio/ausente no .skipper.toml: declare os "
            "comandos de validação da integração"
        )
    spec_argvs = [
        sk_unit.command_argv(spec, "delivery.android.integration") for spec in specs
    ]
    required = []
    for key in ("each_sha", "candidate"):
        for spec in android[key]:
            required.append(
                (spec, sk_unit.command_argv(spec, f"delivery.android.{key}"))
            )
    missing = [spec for spec, argv in required if argv not in spec_argvs]
    if missing:
        raise sk_unit_core.Usage(
            "delivery.android.integration deve conter todos os comandos de "
            "delivery.android.each_sha e delivery.android.candidate; faltam: "
            + ", ".join(missing)
        )
    records = []
    attempt = sk_delivery.identifier()
    ctx.heartbeat()
    seen_suffixes = set()
    for index, (spec, command) in enumerate(zip(specs, spec_argvs)):
        result = sk_unit.run(command, wt, timeout=android["candidate_timeout_s"])
        suffix = re.sub(r"[^A-Za-z0-9_.-]+", "_", command[-1]).strip("_") or f"check-{index}"
        if suffix in seen_suffixes:
            suffix = f"{index}-{suffix}"
        seen_suffixes.add(suffix)
        path = ctx.run_dir / "evidence" / f"integration-{candidate['id']}-{attempt}-{suffix}.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        content = (result.stdout or "") + (result.stderr or "")
        path.write_text(content, encoding="utf-8")
        records.append({"argv": command, "exit_code": result.returncode, "log": str(path),
                        "digest": hashlib.sha256(path.read_bytes()).hexdigest()})
        if result.returncode:
            def failed(state):
                state["verification"] = {"candidate_id": candidate["id"], "passed": False,
                    "commands": records, "verified_at": sk_state.now_local()}
                state.setdefault("verification_attempts", []).append(copy.deepcopy(state["verification"]))
                sk_delivery.touch(state)

            sk_unit.delivery_update(ctx, failed)
            raise sk_unit_core.Fail(
                "integration_checks_failed",
                f"{spec} falhou; integração permanece pendente",
                log=str(path),
            )
    sk_unit.observe_integration(ctx)
    if sk_unit.evidence_state(ctx.unit)["candidate"] != candidate:
        raise sk_unit_core.Fail("candidate_stale", "candidato mudou durante os checks")

    def record(state):
        state["verification"] = {"candidate_id": candidate["id"], "passed": True,
                                 "commands": records, "verified_at": sk_state.now_local()}
        state.setdefault("verification_attempts", []).append(copy.deepcopy(state["verification"]))
        sk_delivery.touch(state)

    sk_unit.delivery_update(ctx, record)
    ctx.out(candidate=candidate, verification=sk_unit.evidence_state(ctx.unit)["verification"], next_step="review-final")


def checked_test_gate(ctx):
    """Log da prova do test-gate intacto (como as provas da revisão final e da integração)."""
    if not ctx.profile.candidate_gate_required(ctx.unit):
        return
    state = sk_unit.evidence_state(ctx.unit)
    gate = state.get("test_gate") or {}
    path = Path(gate.get("log") or "")
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != gate.get("digest"):
        raise sk_unit_core.Fail(
            "test_gate_pending",
            "log da prova do test-gate ausente/alterado; rode test-gate de novo",
        )


def _cmd_test_gate(ctx, args):
    """D-065: gate do candidato no SHA atual, com prova vinculada ao candidato (runbook §5.3)."""
    if sk_unit.integration_pending(ctx.unit):
        raise sk_unit_core.Fail("integration_pending", "PR já mesclado; use integration-checks")
    sk_unit.require_android_each_sha(ctx)
    android = ctx.config["delivery"]["android"]
    specs = android["candidate"]
    if not specs:
        raise sk_unit_core.Usage(
            "delivery.android.candidate vazio/ausente no .skipper.toml: declare o comando "
            "do candidato Android"
        )
    sk_unit.observe_delivery(ctx)
    candidate = copy.deepcopy(sk_delivery.require_candidate(sk_unit.evidence_state(ctx.unit)))
    wt = ctx.wt
    head = sk_unit.rev(wt, "HEAD")
    if head != candidate["identity"]["head_sha"]:
        raise sk_unit_core.Fail(
            "candidate_stale", "HEAD da worktree difere do candidato; publique/registre antes"
        )
    attempt = sk_delivery.identifier()
    path = ctx.run_dir / "evidence" / f"test-gate-{candidate['id']}-{attempt}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    ctx.heartbeat()
    chunks, exit_code = [], 0
    # O comando é longo (≈15 min): solta a trava de entrega do run para revisões/outras unidades
    # gravarem em paralelo e serializa só o recurso compartilhado (simulador) por repositório.
    with sk_state.delivery_released(ctx.run_dir), sk_merge_lock.test_lock(wt):
        for spec in specs:
            result = sk_unit.run(
                sk_unit.command_argv(spec, "delivery.android.candidate"),
                wt,
                timeout=android["candidate_timeout_s"],
            )
            chunks.append((result.stdout or "") + (result.stderr or ""))
            if result.returncode:
                exit_code = result.returncode
                break
    ctx.reload()
    path.write_text("".join(chunks), encoding="utf-8")
    candidate_text = " + ".join(specs)
    sk_unit.observe_delivery(ctx)
    if sk_unit.rev(wt, "HEAD") != head or sk_unit.evidence_state(ctx.unit)["candidate"] != candidate:
        raise sk_unit_core.Fail(
            "candidate_stale",
            f"candidato mudou durante {candidate_text}; rode de novo no novo SHA",
            log=str(path),
        )
    record = {"candidate_id": candidate["id"], "head_sha": head, "passed": exit_code == 0,
              "exit_code": exit_code, "log": str(path),
              "digest": hashlib.sha256(path.read_bytes()).hexdigest(), "verified_at": sk_state.now_local()}
    sk_unit.delivery_update(ctx, lambda state: sk_delivery.record_test_gate(state, record))
    ctx.log(f"test-gate {head[:12]}: {'verde' if record['passed'] else 'vermelho'} ({path})")
    ctx.out(test_gate=record)
    if not record["passed"]:
        raise sk_unit_core.Fail(
            "test_gate_failed",
            f"{candidate_text} falhou no SHA do candidato",
            log=str(path),
        )


def _cmd_integration_complete(ctx, args):
    if not sk_unit.integration_pending(ctx.unit):
        if (ctx.unit.get("delivery") or {}).get("phase") == "merged":
            sk_unit.cmd_merge(ctx, args)
            return
        raise sk_unit_core.Fail(
            "integration_not_pending",
            "não há integração Android concorrente pendente",
        )
    sk_unit.observe_integration(ctx)
    sk_unit.checked_integration_checks(ctx)
    sk_unit.checked_final_review(ctx)
    sk_unit.delivery_update(
        ctx,
        lambda state: sk_delivery.complete_integration(
            state, ctx.profile.design_review_required(ctx.unit), sk_state.now_local()
        ),
        outer=True,
    )
    receipt = ctx.unit["delivery"]["merge"]["receipt"]
    record = {"number": sk_state.pr_number(ctx.unit["pr"]), "state": "MERGED", "merged_at": receipt["merged_at"]}
    sk_unit.cleanup_merged_android(ctx)
    sk_unit.sweep_merged_android_caches(ctx)
    pending = sk_unit.cleanup_android(ctx)
    sk_unit.finish_merged(ctx, record, pending)


def checked_final_review(ctx):
    state = sk_unit.evidence_state(ctx.unit)
    sk_unit.checked_integration_checks(ctx)
    review = sk_delivery.active_review(state)
    path = Path(review.get("result_file") or "")
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != review.get("proof_digest"):
        raise sk_unit_core.Fail(
            "review_evidence_changed",
            "resultado da revisão final ausente/alterado; registre nova tentativa",
        )
    return review


def _build_native_final_result(ctx, review_id, text_value, started_at=None):
    """Monta o JSON de resultado da revisão final a partir do texto do revisor nativo.

    Usa o snapshot gravado no `--start` como `git_before`, o estado real da worktree como
    `git` e o perfil do papel revisor do run para preencher `verification`.
    """
    review_id = str(review_id or "").strip()
    if not review_id:
        raise sk_unit_core.Usage("--native-result exige --review-id <RID>")
    state = sk_unit.evidence_state(ctx.unit)
    candidate = state.get("candidate") if isinstance(state, dict) else None
    if not isinstance(candidate, dict):
        raise sk_unit_core.Fail(
            "candidate_stale", "candidato ausente/invalidado; não há tentativa para concluir"
        )
    reviews = state.get("reviews") or []
    review = next(
        (r for r in reviews if isinstance(r, dict) and r.get("id") == review_id), None
    )
    if (
        review is None
        or review.get("candidate_id") != candidate.get("id")
        or state.get("active_review_id") != review_id
    ):
        raise sk_unit_core.Fail(
            "review_stale", "resultado não identifica a tentativa e o candidato exatos"
        )
    if review.get("status") != "running":
        raise sk_unit_core.Fail(
            "review_stale", "tentativa não está em andamento; não regrave o resultado"
        )
    before = review.get("git_before")
    if not isinstance(before, dict) or not all(
        key in before for key in ("head", "branch", "dirty_files")
    ):
        raise sk_unit_core.Fail(
            "review_snapshot_missing",
            "tentativa sem snapshot do --start; cancele e inicie outra",
        )
    role, model, effort = sk_unit.reviewer_profile_spec(ctx.state, ctx.unit)
    verdict = sk_unit.review_verdict(text_value)
    if started_at is not None:
        started = sk_unit.validate_started_at(started_at)
    else:
        started = str(review.get("started_at") or sk_state.now_local())
    wt = ctx.profile.review_worktree(ctx)
    after = sk_unit.snapshot_worktree(wt)
    identity = candidate.get("identity") if isinstance(candidate.get("identity"), dict) else {}
    expected_head = identity.get("head_sha")
    expected_branch = identity.get("branch")
    problems = []
    for label, snapshot in (("git_before", before), ("git", after)):
        if snapshot.get("head") != expected_head:
            problems.append(f"{label}.head difere do candidato")
        if snapshot.get("branch") != expected_branch:
            problems.append(f"{label}.branch difere do candidato")
        if snapshot.get("dirty_files") != 0:
            problems.append(
                f"{label}.dirty_files={snapshot.get('dirty_files')} (esperado 0)"
            )
    if before.get("head") != after.get("head") or before.get("branch") != after.get("branch"):
        problems.append("worktree mudou durante a revisão")
    now = sk_state.now_local()
    result = {
        "schema": 1,
        "role": "reviewer",
        "runner": "native-subagent",
        "profile_role": role,
        "model": model,
        "effort": effort,
        "started_at": started,
        "finished_at": now,
        "ended_at": now,
        "status": "completed" if not problems else "failed",
        "delivery": {"review_id": review_id, "candidate": candidate},
        "git_before": dict(before),
        "git": after,
        "verification": {
            "match": not problems,
            "method": "native-subagent",
            "model": model,
            "effort": effort,
        },
        "final_text": text_value,
    }
    if problems:
        result["problems"] = problems
    raw = (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    dest = ctx.run_dir / "evidence" / f"native-final-{review_id}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        try:
            existing = json.loads(dest.read_bytes())
        except (OSError, ValueError):
            existing = None
        same = isinstance(existing, dict) and all(
            existing.get(key) == result.get(key)
            for key in (
                "delivery", "status", "verification", "started_at",
                "git_before", "git", "final_text",
            )
        )
        if not same:
            raise sk_unit_core.Fail(
                "review_finished",
                "resultado nativo imutável já existe para essa tentativa",
            )
        return existing, dest, verdict
    dest.write_bytes(raw)
    return result, dest, verdict


def _cmd_review_final(ctx, args):
    if getattr(args, "result", None) and getattr(args, "text_file", None):
        raise sk_unit_core.Usage(
            "--finish aceita --result <arquivo> OU --text-file <F>, não os dois"
        )
    text_file = getattr(args, "text_file", None)
    started_at = getattr(args, "started_at", None)
    other_mode = bool(
        getattr(args, "start", False)
        or getattr(args, "cancel", None)
        or getattr(args, "triage", None)
    )
    if (text_file or started_at) and other_mode:
        raise sk_unit_core.Usage(
            "--text-file/--started-at só valem com --native-result ou --finish <REVIEW_ID>"
        )
    if started_at and not (
        getattr(args, "native_result", False)
        or (getattr(args, "finish", None) and text_file)
    ):
        raise sk_unit_core.Usage(
            "--started-at exige --native-result ou --finish <REVIEW_ID> --text-file <F>"
        )
    if getattr(args, "native_result", False):
        if not getattr(args, "text_file", None):
            raise sk_unit_core.Usage("--native-result exige --text-file <F>")
        review_id = getattr(args, "review_id", None)
        if not review_id:
            raise sk_unit_core.Usage("--native-result exige --review-id <RID>")
        value, _raw = sk_unit.read_review_text(args.text_file, False)
        result, dest, verdict = _build_native_final_result(
            ctx, review_id, value, getattr(args, "started_at", None)
        )
        ctx.log(
            f"resultado nativo da revisão final {review_id}: veredito {verdict}, "
            f"status {result['status']} ({dest})"
        )
        ctx.out(
            review_id=review_id,
            candidate=result["delivery"]["candidate"],
            delivery=result["delivery"],
            result=result,
            result_file=str(dest),
            verdict=verdict,
            started_at=result["started_at"],
            final_text=value,
            git_before=result["git_before"],
            git=result["git"],
            verification=result["verification"],
            status=result["status"],
        )
        ctx.done.append("native_result")
        return
    def _final_review_key(unit_id, is_inner, dstate):
        if is_inner:
            ident = (dstate.get("candidate") or {}).get("identity") or {}
            iid = ident.get("integration_id") or (dstate.get("candidate") or {}).get("id") or "int"
            return f"{unit_id}#final@{iid}"
        return f"{unit_id}#final"

    if args.triage:
        if not args.findings_file:
            raise sk_unit_core.Usage("--triage exige --findings-file")
        try:
            findings = json.loads(Path(args.findings_file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise sk_unit_core.Usage(f"triagem ilegível: {exc}")
        review = next(
            (r for r in sk_unit.evidence_state(ctx.unit).get("reviews", []) if r["id"] == args.triage),
            {},
        )
        proof = Path(review.get("result_file") or "")
        if not proof.is_file() or hashlib.sha256(proof.read_bytes()).hexdigest() != review.get("proof_digest"):
            raise sk_unit_core.Fail(
                "review_evidence_changed",
                "triagem exige a prova original da revisão final",
            )
        effective_mode = sk_review.review_mode(
            sk_review.apply_state_mode(ctx.config, ctx.state)
        )
        triage_now = sk_state.now_local()

        def _delivery_target(unit):
            outer = unit.get("delivery") or sk_delivery.initial()
            if outer.get("phase") == "merged_pending_validation":
                validation = (outer.get("integration") or {}).get("validation")
                if not validation:
                    raise sk_unit_core.Fail(
                        "integration_prepare_required",
                        "rode integration-prepare antes das evidências da integração",
                    )
                return outer, validation, True
            return outer, outer, False

        def do_triage(full_state, unit):
            outer, dstate, is_inner = _delivery_target(unit)
            before_json = copy.deepcopy(dstate)
            try:
                sk_delivery.triage_review(
                    dstate,
                    args.triage,
                    findings,
                    args.author_approved,
                    triage_now,
                    paired=args.paired_round1,
                )
            except sk_delivery.DeliveryError as exc:
                raise sk_unit_core.Fail(exc.check, exc.detail) from exc
            if effective_mode in ("shadow", "convergence"):
                rev_obj = next(
                    (r for r in dstate.get("reviews") or [] if r.get("id") == args.triage),
                    {},
                )
                rno = int(
                    rev_obj.get("cycle_round")
                    or rev_obj.get("correction_round")
                    or dstate.get("correction_round")
                    or 1
                )
                rkey = _final_review_key(ctx.unit_id, is_inner, dstate)
                try:
                    sk_review.record_final_triage(
                        full_state,
                        ctx.unit_id,
                        ctx.config,
                        rno,
                        findings,
                        rev_obj.get("head_sha") or (dstate.get("candidate") or {}).get("identity", {}).get("head_sha"),
                        triage_now,
                        key=rkey,
                        paired=bool(args.paired_round1),
                        review_id=args.triage,
                    )
                except sk_review.ReviewError as exc:
                    raise sk_unit_core.Fail(exc.check, exc.detail) from exc
            if dstate != before_json:
                sk_delivery.refresh_phase(dstate, ctx.profile.design_review_required(unit))
                if is_inner:
                    sk_delivery.touch(outer)
                unit["delivery"] = outer
                sk_unit.project_delivery(unit)

        ctx.mutate(do_triage)
        ctx.log(f"triagem final {args.triage}: {json.dumps(findings, ensure_ascii=False)}")
        ctx.out(delivery_phase=ctx.unit["delivery"]["phase"])
        return
    if args.cancel:
        if not args.reason:
            raise sk_unit_core.Usage("--cancel exige --reason")
        sk_unit.delivery_update(
            ctx,
            lambda state: sk_delivery.cancel_review(
                state, args.cancel, args.reason, sk_state.now_local()
            ),
        )
        ctx.out(delivery=ctx.unit["delivery"])
        return
    if args.start and ctx.state.get("status") != "running":
        raise sk_unit_core.Fail(
            "run_stopped",
            "run pausado; revisão final nativa exige retomada explicitamente autorizada",
        )
    sk_unit.observe_delivery(ctx)
    sk_unit.checked_integration_checks(ctx)
    if args.start:
        before = sk_unit.snapshot_worktree(ctx.profile.review_worktree(ctx))
        started_at = sk_state.now_local()
        effective_mode = sk_review.review_mode(
            sk_review.apply_state_mode(ctx.config, ctx.state)
        )
        has_arbiter = sk_review.profile_has_arbiter(ctx.state)
        ticket = {}
        err_holder = {}

        def begin(full_state, unit):
            outer = unit.get("delivery") or sk_delivery.initial()
            is_inner = outer.get("phase") == "merged_pending_validation"
            if is_inner:
                dstate = (outer.get("integration") or {}).get("validation")
                if not dstate:
                    raise sk_unit_core.Fail(
                        "integration_prepare_required",
                        "rode integration-prepare antes das evidências da integração",
                    )
            else:
                dstate = outer
            sk_delivery.import_budget(dstate, (unit.get("rounds") or {}).get("review", 0))
            rkey = (
                _final_review_key(ctx.unit_id, is_inner, dstate)
                if effective_mode in ("shadow", "convergence")
                else ctx.unit_id
            )
            try:
                ticket.update(
                    sk_delivery.begin_review(
                        dstate,
                        started_at,
                        args.correction_round,
                        args.author_approved,
                        approval_state=full_state,
                        approval_unit=ctx.unit_id,
                        approval_key=rkey,
                        review_mode=effective_mode,
                        config=ctx.config,
                        has_arbiter=has_arbiter,
                        head_sha=before.get("head"),
                    )
                )
            except sk_delivery.DeliveryError as exc:
                extra = getattr(exc, "extra", None) or {}
                if extra.get("waiting_structural"):
                    full_state["waiting"] = extra.get("waiting")
                    full_state["error"] = None
                    err_holder["old_status"] = sk_state.change_status(full_state, "waiting_user")
                elif effective_mode == "convergence" and exc.check == "review_limit":
                    full_state["error"] = {
                        "step": "review_limit",
                        "message": exc.detail,
                        "unit": rkey,
                        "evidence": extra.get("evidence"),
                        "at": started_at,
                    }
                    full_state["waiting"] = None
                    err_holder["old_status"] = sk_state.change_status(full_state, "error")
                err_holder["exc"] = exc
                return
            if is_inner and effective_mode in ("shadow", "convergence"):
                _, entry = sk_review._entry(full_state, ctx.unit_id, started_at, key=rkey)
                entry["worktree"] = str(ctx.profile.review_worktree(ctx))
            record = next(
                (r for r in dstate.get("reviews") or [] if r.get("id") == ticket["id"]),
                None,
            )
            if record is not None:
                record["git_before"] = dict(before)
            sk_delivery.refresh_phase(dstate, ctx.profile.design_review_required(unit))
            if is_inner:
                sk_delivery.touch(outer)
            unit["delivery"] = outer
            sk_unit.project_delivery(unit)

        ctx.mutate(begin)
        if "exc" in err_holder:
            exc = err_holder["exc"]
            if "old_status" in err_holder:
                tok = sk_state._RUN_DIR_CTX.set(ctx.run_dir)
                try:
                    sk_state.emit_transition(ctx.state, err_holder["old_status"], ctx.state.get("status"))
                finally:
                    sk_state._RUN_DIR_CTX.reset(tok)
            raise sk_unit_core.Fail(exc.check, exc.detail)
        ctx.out(
            review_id=ticket["id"],
            candidate=sk_unit.evidence_state(ctx.unit)["candidate"],
            git_before=before,
            started_at=started_at,
        )
        return
    text_file = getattr(args, "text_file", None)
    if text_file:
        if not args.finish:
            raise sk_unit_core.Usage("--text-file no review-final exige --finish <REVIEW_ID>")
        value, _raw = sk_unit.read_review_text(text_file, False)
        _result, path, _verdict = _build_native_final_result(
            ctx, args.finish, value, getattr(args, "started_at", None)
        )
        try:
            raw = path.read_bytes()
            result = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise sk_unit_core.Usage(f"resultado nativo ilegível: {exc}")
    else:
        if not args.result:
            raise sk_unit_core.Usage(
                "--finish exige --result <arquivo> ou --text-file <F> com o resultado "
                "identificado da tentativa"
            )
        path = Path(args.result).expanduser()
        try:
            raw = path.read_bytes()
            result = json.loads(raw)
        except (OSError, ValueError) as exc:
            raise sk_unit_core.Usage(f"resultado ilegível: {exc}")
    state = sk_unit.evidence_state(ctx.unit)
    ticket = result.get("delivery") or {}
    if ticket.get("review_id") != args.finish or ticket.get("candidate") != state["candidate"]:
        raise sk_unit_core.Fail(
            "review_stale",
            "resultado não identifica a tentativa e o candidato exatos",
        )
    expected = state["candidate"]["identity"]
    verdict = sk_unit.REVIEW_VERDICT_RE.search(result.get("final_text") or "")
    before, after = result.get("git_before") or {}, result.get("git") or {}
    unchanged = all(
        snapshot.get("head") == expected["head_sha"]
        and snapshot.get("branch") == expected["branch"]
        and snapshot.get("dirty_files") == 0
        for snapshot in (before, after)
    )
    valid = (
        result.get("status") == "completed"
        and (result.get("verification") or {}).get("match") is True
        and unchanged
        and verdict is not None
    )
    effective_mode = sk_review.review_mode(
        sk_review.apply_state_mode(ctx.config, ctx.state)
    )
    started_review = next(
        (r for r in state.get("reviews") or [] if r.get("id") == args.finish), {}
    )
    if (started_review.get("review_mode") or "budget") == "budget" and not started_review.get(
        "cycle_round"
    ):
        # Tentativa aberta em `budget` (ou por versão sem o campo): o revisor recebeu o prompt
        # sem bloco estruturado; o relatório é julgado pelo contrato com que foi pedido.
        effective_mode = "budget"
    outer_finish = ctx.unit.get("delivery") or sk_delivery.initial()
    is_inner_finish = outer_finish.get("phase") == "merged_pending_validation"
    rkey_finish = _final_review_key(ctx.unit_id, is_inner_finish, state)
    structured_findings = None
    short_circuit = False
    if valid and effective_mode in ("shadow", "convergence"):
        rev_obj = next(
            (r for r in state.get("reviews") or [] if r.get("id") == args.finish),
            {},
        )
        rno = int(
            rev_obj.get("cycle_round")
            or rev_obj.get("correction_round")
            or state.get("correction_round")
            or 1
        )
        final_entry = (ctx.state.get("reviews") or {}).get(rkey_finish)
        final_cycle = (
            final_entry["cycles"][-1]
            if isinstance(final_entry, dict) and final_entry.get("cycles")
            else {}
        )
        prev_record = sk_review._previous_round_record(final_cycle, rno) if final_cycle else None
        try:
            structured_findings = sk_review.validate_findings_block(
                result.get("final_text") or "",
                rno,
                verdict=verdict.group(1).upper(),
                previous_findings=sk_review._findings_from_record(prev_record),
                accepted_ids=sk_review._accepted_ids_from_triage(prev_record),
            )
        except sk_review.ReviewError as exc:
            if rno == 1 and exc.extra.get("structural_rejection"):
                now_rej = sk_state.now_local()
                ctx.mutate(
                    lambda s, _u: sk_review.record_structural_rejection(
                        s, ctx.unit_id, rno, now_rej,
                        key=rkey_finish,
                        detail=exc.detail,
                        finding_id=exc.extra.get("finding_id"),
                    )
                )
            raise sk_unit_core.Fail("review_findings", exc.detail) from exc
        short_circuit = bool(
            rno == 1
            and structured_findings
            and all("estrutural" in item.get("tags", []) for item in structured_findings)
            and any(item.get("severity") in ("blocker", "major") for item in structured_findings)
        )
    dest = ctx.run_dir / "evidence" / f"final-{args.finish}.json"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.read_bytes() != raw:
        raise sk_unit_core.Fail(
            "review_finished",
            "resultado imutável já existe para essa tentativa",
        )
    if not sk_unit.same_file(path, dest):
        dest.write_bytes(raw)
    proof = {
        "status": "completed" if valid else "failed",
        "verified": valid,
        "verdict": verdict.group(1).upper() if valid else None,
        "result_file": str(dest),
        "proof_digest": hashlib.sha256(raw).hexdigest(),
    }
    finish_now = sk_state.now_local()

    def do_finish(full_state, unit):
        outer = unit.get("delivery") or sk_delivery.initial()
        is_inner = outer.get("phase") == "merged_pending_validation"
        if is_inner:
            dstate = (outer.get("integration") or {}).get("validation")
            if not dstate:
                raise sk_unit_core.Fail(
                    "integration_prepare_required",
                    "rode integration-prepare antes das evidências da integração",
                )
        else:
            dstate = outer
        try:
            sk_delivery.finish_review(dstate, args.finish, proof, finish_now)
        except sk_delivery.DeliveryError as exc:
            raise sk_unit_core.Fail(exc.check, exc.detail) from exc
        sk_delivery.refresh_phase(dstate, ctx.profile.design_review_required(unit))
        if is_inner:
            sk_delivery.touch(outer)
        unit["delivery"] = outer
        sk_unit.project_delivery(unit)
        if valid and structured_findings is not None:
            rev_obj = next(
                (r for r in dstate.get("reviews") or [] if r.get("id") == args.finish),
                {},
            )
            rno = int(
                rev_obj.get("cycle_round")
                or rev_obj.get("correction_round")
                or dstate.get("correction_round")
                or 1
            )
            rkey = _final_review_key(ctx.unit_id, is_inner, dstate)
            try:
                sk_review.record_final_review(
                    full_state,
                    ctx.unit_id,
                    ctx.config,
                    rno,
                    verdict.group(1).upper(),
                    structured_findings,
                    expected["head_sha"],
                    finish_now,
                    key=rkey,
                    review_id=args.finish,
                    short_circuit=short_circuit,
                )
            except sk_review.ReviewError as exc:
                raise sk_unit_core.Fail(exc.check, exc.detail) from exc

    ctx.mutate(do_finish)
    ctx.out(
        review=next(r for r in sk_unit.evidence_state(ctx.unit)["reviews"] if r["id"] == args.finish),
        delivery_phase=ctx.unit["delivery"]["phase"],
    )


def require_design_approval(ctx):
    if not ctx.profile.design_review_required(ctx.unit):
        return
    sk_unit.observe_delivery(ctx)
    sk_unit.checked_final_review(ctx)
    item = sk_delivery.current_request(sk_unit.evidence_state(ctx.unit), "design")
    if not item.get("approved"):
        raise sk_unit_core.Fail(
            "design_pending",
            "peça design-review --request e registre a resposta ao pedido exato",
        )


def _cmd_design_review(ctx, args):
    if not ctx.profile.design_review_required(ctx.unit):
        raise sk_unit_core.Fail(
            "not_foundation", "D-029 só se aplica a fundação Android"
        )
    revision = sk_unit.evidence_state(ctx.unit).get("revision")
    sk_unit.observe_delivery(ctx)
    sk_unit.checked_final_review(ctx)
    if args.request:
        item, already = {}, []

        def make_request(state):
            request, repeated = sk_delivery.request(
                state,
                "design",
                sk_state.now_local(),
                question=args.question or "Aprova o desenho deste candidato/revisão?",
            )
            item.update(request)
            already.append(repeated)

        sk_unit.delivery_update(ctx, make_request)
        ctx.log(
            f"D-029 pedido {item['id']}, candidato {item['candidate_id']}, review {item['review_id']}"
        )
        ctx.out(design_review=ctx.unit["design_review"], already=already[0])
    else:
        sk_unit.delivery_update(
            ctx,
            lambda state: sk_delivery.approve(
                state,
                "design",
                args.request_id,
                args.approve,
                revision,
                sk_state.now_local(),
            ),
        )
        ctx.log(f"D-029 resposta ao pedido {args.request_id}: {args.approve}")
        ctx.out(design_review=ctx.unit["design_review"])


def merge_android(ctx, confirm_only=False):
    try:
        info, identity = sk_unit.android_pr(ctx)
    except sk_unit_core.Fail as exc:
        if not sk_unit.integration_pending(ctx.unit):
            sk_unit.invalidate_delivery(ctx, str(exc))
        raise
    if info.get("merged"):
        compared, receipt = sk_unit.android_merge_receipt(ctx)
        approval = getattr(ctx, "external_merge_approval", None)

        def reconcile(state):
            if approval:
                sk_delivery.record_external_merge(state, approval, sk_state.now_local())
            sk_delivery.reconcile_receipt(state, compared, receipt, sk_state.now_local())

        sk_unit.delivery_update(ctx, reconcile, outer=True)
        ctx.done.append("pr_ja_mesclado")
        if sk_unit.integration_pending(ctx.unit):
            raise sk_unit_core.Fail(
                "integration_pending",
                "merge realizado com base concorrente; valide a integração antes de concluir",
                merge_commit=receipt["merge_commit"],
                next_step="integration-prepare",
            )
        return {"number": identity["pr"], "state": "MERGED", "merged_at": info.get("merged_at")}
    if confirm_only:
        raise sk_unit_core.Fail(
            "not_merged", "GitHub ainda não confirmou o merge; reconcilie antes de repetir"
        )
    sk_unit.observe_delivery(ctx)
    sk_unit.checked_final_review(ctx)
    state = ctx.unit["delivery"]
    if (ctx.unit.get("user_test") or {}).get("needed") and not state["qa_required"]:
        raise sk_unit_core.Fail("qa_pending", "QA obrigatório ainda não foi registrado")
    sk_delivery.eligibility(state, ctx.profile.design_review_required(ctx.unit))
    identity = state["candidate"]["identity"]
    # Releitura imediatamente antes do merge sob a trava compartilhada do repositório; derivações/flags anteriores não autorizam outro candidato.
    expected_candidate = state["candidate"]["id"]
    sk_unit.observe_delivery(ctx)
    if ctx.unit["delivery"]["candidate"]["id"] != expected_candidate:
        raise sk_unit_core.Fail(
            "candidate_stale", "candidato mudou antes do merge; nova revisão é obrigatória"
        )
    sk_unit.checked_final_review(ctx)
    sk_unit.checked_test_gate(ctx)
    sk_unit.delivery_update(
        ctx,
        lambda state: sk_delivery.begin_merge(
            state, ctx.profile.design_review_required(ctx.unit), sk_state.now_local()
        ),
    )
    merge = sk_unit.run(
        [
            "gh",
            "pr",
            "merge",
            str(identity["pr"]),
            "--repo",
            f"{identity['host']}/{identity['repo']}",
            "--merge",
            "--match-head-commit",
            identity["head_sha"],
        ],
        ctx.canonical,
    )
    if merge.returncode != 0:
        raise sk_unit_core.Fail(
            "not_mergeable",
            f"GitHub recusou o merge do candidato: {sk_unit.tail(merge)}",
        )
    # Reconcilia também o caso em que a resposta se perdeu após o merge remoto.
    return sk_unit.merge_android(ctx, confirm_only=True)


def cleanup_android(ctx) -> bool:
    """Higiene Android: atualiza a main quando possível, mas preserva a worktree e a branch local."""
    can = ctx.canonical
    main = ctx.main_branch
    if sk_unit.git(can, "fetch", "origin", main).returncode != 0:
        ctx.warnings.append(f"git fetch origin {main} falhou no canonical")
        return True
    cur, dirty = sk_unit.branch_of(can), sk_unit.dirty_files(can)
    if cur != main or dirty:
        ctx.warnings.append(
            f"canonical em {cur or 'HEAD solto'}{' e sujo' if dirty else ''}: pull da {main} pulado; "
            "worktree Android preservada"
        )
        return True
    pull = sk_unit.git(can, "pull", "--ff-only", "origin", main)
    if pull.returncode != 0:
        ctx.warnings.append(
            f"git pull --ff-only falhou: {sk_unit.tail(pull, 3)}"
        )
        return True
    ctx.done.extend(["pull_main", "worktree_android_preservada"])
    return False


def _path_token_present(info: str, target: str) -> bool:
    """O caminho aparece como token próprio, com limites dos dois lados.

    `/outro/base/.gradle-US-001/x.jar` não casa com o alvo `/base/.gradle-US-001`, e
    `.gradle-US-0010` não casa com `.gradle-US-001`.
    """
    prefix = ("", " ", "\t", "=", ":", "/", '"', "'")
    suffix = ("", " ", "\t", "/", ":", "=")
    start = 0
    while True:
        index = info.find(target, start)
        if index < 0:
            return False
        before = info[index - 1:index] if index else ""
        after = info[index + len(target):index + len(target) + 1]
        if before in prefix and after in suffix:
            return True
        start = index + 1


def gradle_cache_processes(cache: Path, deadline: float | None = None) -> list[int]:
    """PIDs de processos Java que ainda referenciam o cache Gradle da unidade (BUG-290)."""
    target = str(cache)
    commands = (["ps", "-A", "-E", "-ww", "-o", "pid=,ucomm=,command="],
                ["ps", "-A", "-ww", "-o", "pid=,ucomm=,command="])
    proc = None
    for command in commands:
        if deadline is None:
            timeout = 60
        else:
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise OSError("prazo da espera esgotado ao consultar processos com o cache")
            timeout = min(timeout, 60)
        proc = sk_unit.run(command, timeout=timeout)
        if proc.returncode == 0:
            break
    if proc.returncode != 0:
        raise OSError(
            f"ps falhou (exit {proc.returncode}): {sk_unit.tail(proc, 3)}"
        )
    pids = []
    for line in (proc.stdout or "").splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) < 3 or not fields[0].isdigit():
            continue
        if fields[1].lower() in ("java", "java.exe") and sk_unit._path_token_present(fields[2], target):
            pids.append(int(fields[0]))
    return pids


def _wait_gradle_cache_idle(ctx, cache: Path) -> bool:
    """Espera, com prazo, o cache Gradle ficar sem processo Java que o use (BUG-290)."""
    wait_seconds = sk_unit.GRADLE_STOP_WAIT_SECONDS
    poll_seconds = sk_unit.GRADLE_STOP_POLL_SECONDS
    deadline = time.monotonic() + wait_seconds
    while True:
        if deadline - time.monotonic() <= 0:
            ctx.warnings.append(
                f"prazo de {wait_seconds}s esgotado na espera do cache Gradle {cache}; "
                "remoção tentada mesmo assim"
            )
            return False
        try:
            pids = sk_unit.gradle_cache_processes(cache, deadline=deadline)
        except (sk_unit_core.Usage, OSError) as exc:
            ctx.warnings.append(
                f"não conferiu processos Java com o cache Gradle {cache} ({exc}); "
                "remoção segue sem espera"
            )
            return False
        if not pids:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            ctx.warnings.append(
                f"processos Java ainda usam o cache Gradle {cache} após "
                f"{wait_seconds}s (pids {', '.join(map(str, pids))}); "
                "remoção tentada mesmo assim"
            )
            return False
        time.sleep(min(poll_seconds, remaining))


def _tree_size(path: Path) -> int:
    """Tamanho em bytes do que restou na árvore (só para o aviso de resíduo do BUG-290)."""
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda _exc: None):
        for name in files:
            try:
                total += (Path(root) / name).lstat().st_size
            except OSError:
                continue
    return total


def _human_size(size: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"  # inalcançável: o GiB fecha o laço


def _remove_tree(ctx, target: Path, what: str) -> bool:
    """rmtree com 2–3 tentativas curtas; o daemon pode recriar arquivos entre a espera e a remoção."""
    attempts = sk_unit.CACHE_REMOVE_ATTEMPTS
    pause = sk_unit.CACHE_REMOVE_PAUSE_SECONDS
    error = None
    for attempt in range(attempts):
        try:
            sk_unit.shutil.rmtree(target)
            return True
        except OSError as exc:
            error = exc
            if isinstance(exc, FileNotFoundError) and not target.exists() and not target.is_symlink():
                return True
            if attempt + 1 < attempts:
                time.sleep(pause)
    residual = sk_unit._tree_size(target) if target.exists() else 0
    ctx.warnings.append(
        f"não removeu {what} {target} após {attempts} tentativas ({error}); "
        f"resíduo de {sk_unit._human_size(residual)} mantido"
    )
    return False


def _stop_gradle(ctx, wt: Path, cache: Path) -> bool:
    """Para o daemon Gradle da unidade antes de remover o cache; sem gradlew, nada a parar."""
    android = _android_config(ctx)
    gradlew = wt / android["gradlew_path"]
    if not gradlew.is_file():
        return True
    try:
        proc = sk_unit.run(
            [str(gradlew), "--stop"],
            cwd=str(gradlew.parent),
            timeout=android["gradle_stop_timeout_s"],
            env={"GRADLE_USER_HOME": str(cache)},
        )
    except (sk_unit_core.Usage, OSError) as exc:
        ctx.warnings.append(f"./gradlew --stop falhou ({exc}); cache Gradle mantido: {cache}")
        return False
    if proc.returncode != 0:
        ctx.warnings.append(
            f"./gradlew --stop falhou (exit {proc.returncode}); cache Gradle mantido: {cache}"
        )
        return False
    sk_unit._wait_gradle_cache_idle(ctx, cache)
    return True


def android_build_targets(wt: Path, android_dir: Path) -> tuple[list[Path], str | None]:
    """Alvos `build` da unidade: raiz, `<android_dir>/build` e `<android_dir>/<módulo>/build`."""
    targets = [wt / "build", android_dir / "build"]
    try:
        for candidate in sorted(android_dir.glob("*/build")):
            if candidate not in targets:
                targets.append(candidate)
    except OSError as exc:
        return [], f"não listou os builds por módulo em {android_dir}: {exc}"
    for target in targets:
        if target.is_symlink():
            return [], f"build é symlink: {target}"
        if target.exists() and not target.is_dir():
            return [], f"build não é diretório: {target}"
        if not target.resolve().is_relative_to(wt):
            return [], f"build resolve fora da worktree: {target}"
    return targets, None


def android_cleanup_plan(
    wt_raw: Path,
    base: Path,
    unit_id: str | None,
    global_cache=None,
    builds: bool = True,
    gradlew_path: str | None = None,
):
    """Pré-validação completa da limpeza de uma unidade Android (BUG-287/BUG-290)."""
    if wt_raw.is_symlink():
        return None, f"worktree é symlink: {wt_raw}"
    wt = wt_raw.resolve()
    cache = sk_opencode_runner.expected_android_cache(wt_raw)
    if not wt.is_relative_to(base) or not cache.is_relative_to(base):
        return None, f"worktree/cache fora da base do run ({base}): {wt}"
    if unit_id is not None and wt.name != unit_id:
        return None, f"worktree {wt.name} diverge da unidade {unit_id}; nada removido: {wt}"
    global_cache = (Path(global_cache).resolve() if global_cache is not None
                    else sk_opencode_runner.global_gradle_cache())
    for path in (wt, cache):
        reason = sk_opencode_runner.android_cache_refusal(path, global_cache)
        if reason:
            return None, reason
    rel = Path(gradlew_path or sk_config.DEFAULT_ANDROID_GRADLEW_PATH)
    android_dir = wt / rel.parent
    gradlew = wt / rel
    android_label = str(rel.parent) + "/"
    if android_dir.is_symlink():
        return None, f"{android_label} é symlink: {android_dir}"
    if android_dir.exists() and not android_dir.is_dir():
        return None, f"{android_label} não é diretório: {android_dir}"
    if gradlew.is_symlink():
        return None, f"{rel.name} é symlink: {gradlew}"
    if gradlew.exists() and not gradlew.is_file():
        return None, f"{rel.name} não é arquivo regular: {gradlew}"
    if builds:
        build_targets, reason = sk_unit.android_build_targets(wt, android_dir)
        if reason:
            return None, reason
    else:
        build_targets = []
    return (wt, cache, build_targets), None


def cleanup_merged_android(ctx):
    """Remove cache Gradle isolado e builds da unidade Android já mesclada (BUG-287/BUG-290)."""
    if not ctx.wt:
        return
    try:
        wt_raw = Path(ctx.wt).expanduser()
        android = _android_config(ctx)

        def refuse(reason: str):
            ctx.warnings.append(f"limpeza pós-merge Android recusada: {reason}")

        base = Path(ctx.base).expanduser().resolve()
        plan, reason = sk_unit.android_cleanup_plan(
            wt_raw,
            base,
            getattr(ctx, "unit_id", None),
            sk_opencode_runner.global_gradle_cache(),
            gradlew_path=android["gradlew_path"],
        )
        if reason:
            refuse(reason)
            return
        wt, cache, build_targets = plan
        if cache.is_dir() and sk_unit._stop_gradle(ctx, wt, cache):
            if sk_unit._remove_tree(ctx, cache, "cache Gradle"):
                ctx.done.append("cache_gradle_removido")
        removed_builds = False
        for target in build_targets:
            if not target.is_dir():
                continue
            if sk_unit._remove_tree(ctx, target, "build"):
                removed_builds = True
        if removed_builds:
            ctx.done.append("builds_removidos")
    except (OSError, RuntimeError) as exc:
        ctx.warnings.append(
            f"limpeza pós-merge Android falhou ({exc}); merge confirmado não é afetado"
        )


def qa_awaiting(unit) -> bool:
    test = unit.get("user_test") or {}
    return bool(test.get("needed")) and bool(test.get("awaiting"))


def _integration_worktree_regex(pattern: str, unit_id):
    token = re.escape(pattern)
    token = token.replace(re.escape("{unit}"), re.escape(str(unit_id)))
    token = token.replace(re.escape("{sha12}"), r"[0-9a-f]{12}")
    return re.compile(token)


def sweep_integration_android_cache(ctx, unit: dict, base: Path, global_cache) -> bool:
    """Remove o cache Gradle da worktree de integração de unidade já mesclada (BUG-293)."""
    unit_id = unit.get("id")
    delivery = unit.get("delivery") or {}
    if delivery.get("phase") != "merged":
        return False
    if sk_unit.qa_awaiting(unit):
        ctx.warnings.append(
            f"varredura de cache de integração pulou {unit_id}: QA do autor ainda pendente")
        return False
    targets = [(delivery.get("integration") or {}).get("worktree")]
    targets += [(h or {}).get("worktree") for h in delivery.get("integration_history") or []]
    android = _android_config(ctx)
    pattern = android["integration_worktree_pattern"]
    removed_any = False
    for raw in targets:
        if not raw:
            continue
        wt_raw = Path(str(raw)).expanduser()
        if not _integration_worktree_regex(pattern, unit_id).fullmatch(wt_raw.name):
            ctx.warnings.append(
                f"varredura de cache de integração recusada para {unit_id}: worktree {wt_raw.name} "
                f"fora do padrão {pattern}")
            continue
        try:
            cache = sk_opencode_runner.expected_android_cache(wt_raw)
            if not cache.is_dir():
                continue
            plan, reason = sk_unit.android_cleanup_plan(
                wt_raw,
                base,
                None,
                global_cache,
                builds=False,
                gradlew_path=android["gradlew_path"],
            )
        except (OSError, RuntimeError) as exc:
            ctx.warnings.append(f"varredura de cache de integração pulou {unit_id}: {exc}")
            continue
        if reason:
            ctx.warnings.append(f"varredura de cache de integração recusada para {unit_id}: {reason}")
            continue
        wt, cache, _builds = plan
        if not sk_unit._stop_gradle(ctx, wt, cache):
            continue
        if sk_unit._remove_tree(ctx, cache, f"cache Gradle de integração de {unit_id}"):
            removed_any = True
    return removed_any


def sweep_merged_android_caches(ctx):
    """Remove cache Gradle de unidade Android já mesclada que ficou para trás (BUG-290)."""
    removed = []
    try:
        base = Path(ctx.base).expanduser().resolve()
        global_cache = sk_opencode_runner.global_gradle_cache()
        android = _android_config(ctx)
        for unit in ctx.state.get("queue", []):
            unit_id, worktree = unit.get("id"), unit.get("worktree")
            if not unit_id or unit.get("platform") != "android":
                continue
            delivery = unit.get("delivery") or {}
            if unit.get("status") != "merged" and delivery.get("phase") != "merged":
                continue
            if unit_id != ctx.unit_id and worktree:
                wt_raw = Path(str(worktree)).expanduser()
                plan = reason = None
                try:
                    has_cache = sk_opencode_runner.expected_android_cache(wt_raw).is_dir()
                except (OSError, RuntimeError) as exc:
                    ctx.warnings.append(f"varredura de cache Android pulou {unit_id}: {exc}")
                    has_cache = False
                if has_cache:
                    try:
                        plan, reason = sk_unit.android_cleanup_plan(
                            wt_raw,
                            base,
                            unit_id,
                            global_cache,
                            gradlew_path=android["gradlew_path"],
                        )
                    except (OSError, RuntimeError) as exc:
                        ctx.warnings.append(f"varredura de cache Android pulou {unit_id}: {exc}")
                    if reason:
                        ctx.warnings.append(
                            f"varredura de cache Android recusada para {unit_id}: {reason}")
                    elif plan is not None:
                        wt, cache, _builds = plan
                        if sk_unit.qa_awaiting(unit):
                            ctx.warnings.append(
                                f"varredura de cache Android pulou {unit_id}: QA do autor ainda pendente")
                        elif sk_unit._stop_gradle(ctx, wt, cache) and sk_unit._remove_tree(
                                ctx, cache, f"cache Gradle remanescente de {unit_id}"):
                            removed.append(unit_id)
            if sk_unit.sweep_integration_android_cache(ctx, unit, base, global_cache):
                if unit_id not in removed:
                    removed.append(unit_id)
    except (OSError, RuntimeError, sk_unit_core.Usage) as exc:
        ctx.warnings.append(f"varredura de caches Android falhou ({exc}); unidades seguem")
        return
    if removed:
        ctx.done.append("caches_gradle_remanescentes_removidos")


def cmd_qa_prepare_android(ctx, args):
    sk_unit.observe_delivery(ctx)
    sk_unit.checked_final_review(ctx)
    checklist = (ctx.unit.get("user_test") or {}).get("checklist") or sk_unit.android_qa_checklist(ctx.config)
    if args.checklist_file:
        try:
            checklist = json.loads(Path(args.checklist_file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise sk_unit_core.Usage(f"checklist ilegível: {exc}")
    if not isinstance(checklist, list) or not checklist or any(not isinstance(i, dict) or not i.get("item") for i in checklist):
        raise sk_unit_core.Usage("checklist deve ser uma lista não vazia de objetos com item/how")
    output = {}

    def prepare(state):
        item, already = sk_delivery.request(state, "qa", sk_state.now_local(), checklist=checklist)
        output.update(request_id=item["id"], already=already, checklist=item["checklist"])

    sk_unit.delivery_update(ctx, prepare)
    ctx.out(android=True, queued=False, worktree=sk_unit.evidence_worktree(ctx), branch=sk_unit.evidence_state(ctx.unit)["candidate"]["identity"]["branch"],
            pr=sk_state.pr_number(ctx.unit.get("pr")), head=sk_unit.rev(sk_unit.evidence_worktree(ctx), "HEAD"), **output)


def cmd_qa_green_android(ctx, args):
    revision = sk_unit.evidence_state(ctx.unit).get("revision")
    sk_unit.observe_delivery(ctx)
    sk_unit.checked_final_review(ctx)
    if ctx.profile.design_review_required(ctx.unit):
        item = sk_delivery.current_request(sk_unit.evidence_state(ctx.unit), "design")
        if not item.get("approved"):
            raise sk_unit_core.Fail(
                "design_pending",
                "D-029 pendente; verde de QA não substitui aprovação de desenho",
            )
    sk_unit.delivery_update(ctx, lambda state: sk_delivery.approve(state, "qa", args.request_id,
                    args.approve or "", revision, sk_state.now_local()))
    ctx.log(f"QA resposta ao pedido {args.request_id}: {args.approve}")
    ctx.out(android=True, worktree=sk_unit.evidence_worktree(ctx), head=sk_unit.rev(sk_unit.evidence_worktree(ctx), "HEAD"),
            delivery_phase=ctx.unit["delivery"]["phase"], next_step="integration-complete" if sk_unit.integration_pending(ctx.unit) else "merge")


class AndroidCandidateProfile(DeliveryProfile):
    name = "android_candidate"

    def pre_open(self, ctx, args) -> dict:
        result, _ = capture_result(ctx, _pre_open_android, ctx, args)
        return result

    def prepare_worktree(self, ctx, wt, reused, args) -> dict:
        return make_result(done=["sem_gen_android"])

    def pr_identity(self, ctx, wt, args) -> dict:
        result, value = capture_result(ctx, _pr_identity_android, ctx, wt, args)
        repository, registered, prs = value
        result["data"].update(
            repository=repository, registered=registered, prs=prs
        )
        return result

    def pr_event(self, ctx, pr, event, repository=None, registered=None) -> dict:
        result, _ = capture_result(
            ctx,
            _pr_event_android,
            ctx,
            pr,
            event,
            repository=repository,
            registered=registered,
        )
        return result

    def publish_after(self, ctx, head, pushed) -> dict:
        result, _ = capture_result(ctx, _publish_after_android, ctx, head, pushed)
        return result

    def on_base_advanced(self, ctx, reason, phase="sync_required") -> dict:
        result, _ = capture_result(
            ctx, sk_unit.invalidate_delivery, ctx, reason, phase
        )
        return result

    def evidence_collect(self, ctx) -> dict:
        android = ctx.config["delivery"]["android"]
        gate_commands = android["integration"] or [*android["each_sha"], *android["candidate"]]
        gate_text = "`, `".join(gate_commands) if gate_commands else (
            "comandos de delivery.android no .skipper.toml"
        )
        raise sk_unit_core.Fail(
            "android_evidence",
            f"unidade android: a evidência do gate é a saída de `{gate_text}` no RUN_LOG.md; "
            "`evidence` copia só o run.json da suíte iOS",
        )

    def observe(self, ctx) -> dict:
        result, _ = capture_result(ctx, _observe_delivery, ctx)
        return result

    def design_review_required(self, unit) -> bool:
        return sk_unit.android_foundation(unit)

    def design_review(self, ctx, args) -> dict:
        result, _ = capture_result(ctx, _cmd_design_review, ctx, args)
        return result

    def final_review(self, ctx, args) -> dict:
        result, _ = capture_result(ctx, _cmd_review_final, ctx, args)
        return result

    def candidate_gate(self, ctx, args) -> dict:
        result, _ = capture_result(ctx, _cmd_test_gate, ctx, args)
        return result

    def candidate_gate_required(self, unit) -> bool:
        return bool(sk_unit.evidence_state(unit).get("test_gate_required"))

    def review_worktree(self, ctx):
        return sk_unit.evidence_worktree(ctx)

    def integration_checks(self, ctx, args) -> dict:
        result, _ = capture_result(ctx, _cmd_integration_checks, ctx, args)
        return result

    def integration_capability(self, ctx, action, args) -> dict:
        handlers = {
            "supersede": _cmd_integration_supersede,
            "prepare": _cmd_integration_prepare,
            "complete": _cmd_integration_complete,
        }
        handler = handlers.get(action)
        if handler is None:
            raise sk_unit_core.Fail(
                "integration_action", f"ação de integração desconhecida: {action}"
            )
        result, _ = capture_result(ctx, handler, ctx, args)
        return result

    def integration_pending(self, unit) -> bool:
        return sk_unit.integration_pending(unit)

    def qa_prepare(self, ctx, args) -> dict:
        result, _ = capture_result(ctx, sk_unit.cmd_qa_prepare_android, ctx, args)
        return result

    def qa_green(self, ctx, args) -> dict:
        result, _ = capture_result(ctx, sk_unit.cmd_qa_green_android, ctx, args)
        return result

    def merge(self, ctx) -> dict:
        result, value = capture_result(ctx, sk_unit.merge_android, ctx)
        if value is not None:
            result["data"].setdefault("pr", value)
        return result

    def reconcile(self, ctx) -> dict:
        result, value = capture_result(ctx, sk_unit.merge_android, ctx)
        if value is not None:
            result["data"].setdefault("pr", value)
        return result

    def post_merge_cleanup(self, ctx, pr, switch_canonical=False) -> dict:
        def cleanup_all():
            sk_unit.cleanup_merged_android(ctx)
            sk_unit.sweep_merged_android_caches(ctx)
            return sk_unit.cleanup_android(ctx)

        result, pending = capture_result(ctx, cleanup_all)
        result["data"]["pending"] = bool(pending)
        return result

    def project_status(self, ctx, unit, event="project", pr=None) -> dict:
        if event == "project":
            sk_unit.project_delivery(unit)
            return make_result()
        if event == "already":
            return make_result(
                data={
                    "already": bool(unit.get("completion_notified")),
                    "completion_notified": True,
                }
            )
        return make_result()
