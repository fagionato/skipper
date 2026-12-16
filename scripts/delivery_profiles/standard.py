"""Perfil de entrega `standard`: PR → CI → merge (gh ou label) / QA do autor."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

import sk_done
import sk_config
import sk_state
import sk_tests
import sk_unit
import sk_unit_core
from .base import DeliveryProfile, capture_result, make_result, validate_brief_budget


PENDING_EXIT = 3


def _gh_view(cwd, number):
    fields = "state,mergedAt,mergeable,headRefOid,headRefName,baseRefName"
    return sk_unit.gh_json(cwd, "pr", "view", str(number), "--json", fields)


def _expected_head(ctx):
    if ctx.wt and Path(ctx.wt).is_dir() and sk_unit.branch_of(ctx.wt) == ctx.branch:
        return sk_unit.rev(ctx.wt, "HEAD")
    if sk_unit.branch_of(ctx.canonical) == ctx.branch:
        return sk_unit.rev(ctx.canonical, "HEAD")
    try:
        return sk_unit.remote_head(ctx.canonical, ctx.branch)
    except sk_unit_core.Usage:
        return None


def _parse_since(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.timestamp()


def _pending_timeout_min(ctx):
    delivery = ctx.config.get("delivery") or {}
    value = delivery.get("ci_timeout_min", 60)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 60


def _pending_for(unit, number):
    pending = (unit or {}).get("pending_ci")
    if isinstance(pending, dict) and pending.get("pr") == number:
        return pending
    return None


def _check_pending_timeout(ctx, pending, number):
    """Avalia o timeout do ciclo pendente antes de qualquer mismatch de head."""
    if not isinstance(pending, dict) or pending.get("pr") != number:
        return
    since = _parse_since(pending.get("since"))
    if since is None:
        return
    now = sk_state.now_epoch()
    timeout_min = _pending_timeout_min(ctx)
    age = now - since
    if age <= timeout_min * 60:
        return
    evidence = {
        "pr": number,
        "head": pending.get("head"),
        "since": pending.get("since"),
        "timeout_min": timeout_min,
        "age_seconds": int(age),
    }
    raise sk_unit_core.Fail(
        "ci_timeout",
        f"PR #{number} pendente há mais de {timeout_min} min aguardando CI/merge",
        step=ctx.step,
        pending_ci={
            "pr": number,
            "head": pending.get("head"),
            "since": pending.get("since"),
        },
        evidence=evidence,
    )


def _open_head(ctx, info, number, pending_for) -> str:
    """Head efetivo do PR aberto; divergência do `pending_ci` inicia novo ciclo."""
    actual = info.get("headRefOid")
    pending_head = pending_for.get("head") if isinstance(pending_for, dict) else None
    if pending_head and actual and pending_head != actual:
        return actual
    expected_branch = _expected_head(ctx)
    if expected_branch and actual and expected_branch != actual:
        raise sk_unit_core.Fail(
            "pr_head_mismatch",
            f"PR #{number} está no head {actual[:12]}, esperado {expected_branch[:12]}",
            pr=number,
        )
    head = actual or expected_branch
    if not head:
        raise sk_unit_core.Fail(
            "pr_head_unknown",
            f"PR #{number} sem SHA de head para conferir",
            pr=number,
        )
    return head


def _remember_pending(ctx, number, head):
    current = ctx.unit.get("pending_ci")
    if (
        isinstance(current, dict)
        and current.get("pr") == number
        and current.get("head") == head
        and current.get("since")
    ):
        pending = {
            "pr": current["pr"],
            "head": current["head"],
            "since": current["since"],
        }
    else:
        pending = {
            "pr": number,
            "head": head,
            "since": sk_state.now_local(),
        }
    ctx.mutate(lambda _s, unit: unit.__setitem__("pending_ci", pending))
    return pending


def _clear_pending(ctx):
    if (ctx.unit or {}).get("pending_ci") is not None:
        ctx.mutate(lambda _s, unit: unit.pop("pending_ci", None))


def _pending_result(done, number, head, pending):
    return make_result(
        done=done,
        data={
            "pending": True,
            "status": "pending",
            "pending_ci": pending,
            "pr": {"number": number, "state": "PENDING", "merged_at": None},
        },
    )


def _merged_result(done, number, merged_at):
    return make_result(
        done=done,
        data={"pr": {"number": number, "state": "MERGED", "merged_at": merged_at}},
    )


class StandardProfile(DeliveryProfile):
    name = "standard"

    # ---- abertura / trabalho ----
    def prepare_worktree(self, ctx, wt, reused, args) -> dict:
        if args.no_gen:
            return make_result()
        verify = ctx.config["verify"]
        bootstrap = verify["bootstrap"]
        if reused and sk_unit.has_ignored_generated(
            wt, ctx.config["hygiene"]["ignore_generated"]
        ):
            return make_result()
        if not bootstrap:
            return make_result(done=["sem_bootstrap"])
        for spec in bootstrap:
            try:
                argv = sk_unit.command_argv(spec, "verify.bootstrap")
            except sk_unit_core.Usage:
                raise
            gen = sk_unit.run(
                argv, wt, timeout=verify["bootstrap_timeout_s"]
            )
            if gen.returncode != 0:
                raise sk_unit_core.Fail("gen", f"{spec} falhou:\n{sk_unit.tail(gen)}")
        return make_result(done=["gen"])

    # ---- PR ----
    def pr_identity(self, ctx, wt, args) -> dict:
        if args.replace_closed:
            raise sk_unit_core.Fail(
                "pr_replacement",
                "o perfil standard não substitui PR fechado automaticamente: abra um PR "
                f"novo para a branch (ex.: gh pr create --base {ctx.main_branch} --head "
                f"{ctx.branch}) e rode `sk_unit.py pr` sem --replace-closed para adotá-lo; "
                "para substituição automática com arquivamento/invalidação use o perfil "
                "android_candidate",
            )
        repository = None
        prs = sk_unit.open_prs(wt, ctx.branch, repository, base=ctx.main_branch)
        return make_result(
            data={"repository": repository, "registered": None, "prs": prs}
        )

    # ---- evidência ----
    def evidence_collect(self, ctx) -> dict:
        runs = sorted(
            Path(ctx.wt).glob("build/validation/test-*/run.json"),
            key=lambda p: p.stat().st_mtime,
        )
        if not runs:
            raise sk_unit_core.Fail(
                "no_suite_evidence",
                f"nenhum build/validation/test-*/run.json em {ctx.wt}",
            )
        latest = runs[-1]
        suite = ctx.run_dir / f"evidence-{ctx.unit_l}-suite.json"
        shutil.copy2(latest, suite)
        out = {"suite": str(suite), "source": str(latest)}
        done = ["suite"]
        flakes = latest.parent / "flakes.txt"
        if flakes.is_file():
            dest = ctx.run_dir / f"evidence-{ctx.unit_l}-flakes.txt"
            shutil.copy2(flakes, dest)
            out["flakes"] = str(dest)
            done.append("flakes")
        return make_result(done=done, data={"evidence": out})

    # ---- gate do candidato ----
    def _candidate_gate_impl(self, ctx, args):
        ctx.need_worktree()
        if sk_unit.branch_of(ctx.wt) != ctx.branch:
            raise sk_unit_core.Fail(
                "branch",
                f"branch da worktree {sk_unit.branch_of(ctx.wt)!r} difere da registrada {ctx.branch!r}",
            )
        dirty = sk_unit.dirty_files(ctx.wt)
        if dirty:
            raise sk_unit_core.Fail("dirty", "worktree suja", files=dirty)
        head = sk_unit.rev(ctx.wt, "HEAD")
        if not head:
            raise sk_unit_core.Fail("head", "não foi possível ler HEAD da worktree")
        queue_ref = str(
            (ctx.config.get("queue") or {}).get("ref") or ctx.origin_main
        ).strip() or ctx.origin_main
        merge_base = sk_unit.git(ctx.wt, "merge-base", queue_ref, head)
        if merge_base.returncode != 0:
            raise sk_unit_core.Usage(
                f"não foi possível calcular merge-base com queue.ref ({queue_ref}) "
                f"em {ctx.wt}"
            )
        base = sk_unit.text(merge_base)
        selection = sk_tests.select(ctx.wt, base, head, config=ctx.config)
        ctx.out(selection=selection)
        verify = ctx.config["verify"]
        if selection["class"] == "docs":
            kind = "docs"
            key = "verify.docs_checks"
            specs = list(selection.get("docs_checks") or [])
            if not specs:
                raise sk_unit_core.Usage(
                    "verify.docs_checks vazio/ausente no .skipper.toml: "
                    "diff de documentação exige os checks documentais"
                )
        elif selection["needs_full"]:
            kind = "full"
            key = "verify.full"
            spec = str(verify.get("full") or "").strip()
            if not spec:
                raise sk_unit_core.Usage(
                    "verify.full vazio/ausente no .skipper.toml: "
                    "diff de código exige a suíte completa"
                )
            specs = [spec]
        else:
            kind = "focused"
            key = "verify.focused"
            spec = selection.get("focused_cmd")
            if not spec:
                raise sk_unit_core.Usage(
                    "verify.focused vazio/ausente no .skipper.toml (ou verify.map "
                    "sem alvo para o diff): diff de código exige o teste focado"
                )
            specs = [spec]
        ok, proof, _reason = sk_tests.check_proven(ctx.run_dir, head, kind)
        if ok:
            record = {**(proof or {}), "head_sha": head, "reused": True}
            ctx.done.append("prova_reutilizada")
            ctx.out(test_gate=record)
            return
        argvs = [sk_unit.command_argv(spec, key) for spec in specs]
        ctx.heartbeat()
        chunks = []
        exit_code = 0
        for spec, argv in zip(specs, argvs):
            proc = sk_unit.run(
                argv, ctx.wt, timeout=verify["long_cmd_timeout_s"]
            )
            chunks.append(
                f"$ {spec}\n{(proc.stdout or '') + (proc.stderr or '')}"
            )
            if proc.returncode:
                exit_code = proc.returncode
                break
        evidence_dir = sk_tests.evidence_tests_dir(ctx.run_dir)
        evidence_dir.mkdir(parents=True, exist_ok=True)
        log_path = evidence_dir / f"{sk_tests.normalize_sha(head)}-{kind}.log"
        log_path.write_text("".join(chunks), encoding="utf-8")
        current_branch = sk_unit.branch_of(ctx.wt)
        current_head = sk_unit.rev(ctx.wt, "HEAD")
        dirty_after = sk_unit.dirty_files(ctx.wt)
        if current_branch != ctx.branch or current_head != head or dirty_after:
            raise sk_unit_core.Fail(
                "candidate_stale",
                f"candidato mudou durante {key}; rode test-gate de novo no novo SHA",
                log=str(log_path),
            )
        stored = sk_tests.record_proof(
            ctx.run_dir, head, kind, log_path, exit_code
        )
        record = {**stored, "head_sha": head, "reused": False}
        ctx.log(
            f"test-gate standard {head[:12]} ({kind}): "
            f"{'verde' if stored['passed'] else 'vermelho'} ({log_path})"
        )
        ctx.out(test_gate=record)
        if exit_code != 0:
            raise sk_unit_core.Fail(
                "test_gate_failed",
                f"{key} falhou no SHA {head[:12]} ({kind})",
                log=str(log_path),
            )
        ctx.done.append("test_gate")

    def candidate_gate(self, ctx, args) -> dict:
        result, _ = capture_result(ctx, self._candidate_gate_impl, ctx, args)
        return result

    # ---- QA ----
    def _qa_prepare_impl(self, ctx, args):
        ctx.need_open()
        can, branch = ctx.canonical, ctx.branch
        cur = sk_unit.branch_of(can)
        wt_alive = Path(ctx.wt).is_dir() and sk_unit.worktree_listed(can, ctx.wt)
        if not wt_alive and cur == branch:
            head = sk_unit.need_published(ctx, can)
            if ctx.unit.get("status") == "awaiting_user_qa":
                ctx.out(already=True, queued=False, head=head)
                return
            head_wt = head
            ctx.done.append("worktree_ja_liberada")
        else:
            ctx.need_worktree()
            wt = ctx.wt
            if sk_unit.branch_of(wt) != branch:
                raise sk_unit_core.Fail(
                    "branch",
                    f"branch da worktree {sk_unit.branch_of(wt)!r} difere da registrada {branch!r}",
                )
            dirty = sk_unit.dirty_files(wt)
            if dirty:
                raise sk_unit_core.Fail("dirty", "worktree suja", files=dirty)
            ctx.done.append("clean")
            if sk_unit.git(wt, "fetch", "origin", ctx.main_branch).returncode != 0:
                raise sk_unit_core.Usage(
                    f"git fetch origin {ctx.main_branch} falhou"
                )
            head_wt = sk_unit.need_published(ctx, wt)
            if not sk_unit.is_ancestor(wt, ctx.origin_main, "HEAD"):
                raise sk_unit_core.Fail(
                    "main_not_synced",
                    f"{ctx.origin_main} não é ancestral de HEAD; rode sync-main e publish",
                )
            ctx.done.append("main_sincronizada")
            dirty_can = sk_unit.dirty_files(can)
            if cur != ctx.main_branch or dirty_can:
                other = next(
                    (
                        u
                        for u in ctx.state["queue"]
                        if u["id"] != ctx.unit_id
                        and u.get("status") == "awaiting_user_qa"
                        and u.get("branch") == cur
                    ),
                    None,
                )
                if other:
                    ctx.mutate(
                        lambda _s, unit: unit.__setitem__("status", "qa_queued")
                    )
                    ctx.done.append("enfileirada")
                    ctx.out(queued=True, behind=other["id"])
                    return
                raise sk_unit_core.Fail(
                    "canonical_busy",
                    f"checkout principal em {cur or 'HEAD solto'}"
                    f"{' com alterações' if dirty_can else ''}; libere-o (não forço nada)",
                    canonical_branch=cur,
                    files=dirty_can,
                )
            ctx.done.append("canonical_livre")
            if not ctx.worktree_owned():
                raise sk_unit_core.Fail(
                    "worktree_provenance",
                    f"worktree registrada {wt} não comprova criação deste run "
                    "(proveniência/base/branch); recuso remover",
                )
            rm = sk_unit.git(can, "worktree", "remove", wt)
            if rm.returncode != 0:
                raise sk_unit_core.Fail(
                    "worktree_remove",
                    f"git worktree remove recusou (sem --force):\n{sk_unit.tail(rm)}",
                )
            ctx.done.append("worktree_removida")
            sw = sk_unit.git(can, "switch", branch)
            if sw.returncode != 0:
                raise sk_unit_core.Fail(
                    "switch", f"git switch {branch} falhou:\n{sk_unit.tail(sw)}"
                )
            ctx.done.append("switch")
        head_can = sk_unit.text(sk_unit.git(can, "rev-parse", "HEAD"))
        if head_can != head_wt:
            raise sk_unit_core.Fail(
                "head_mismatch",
                f"HEAD do principal {head_can[:12]} difere do registrado {head_wt[:12]}",
            )
        dirty = sk_unit.dirty_files(can)
        if dirty:
            raise sk_unit_core.Fail(
                "dirty_canonical", "checkout principal sujo após o switch", files=dirty
            )
        ctx.done.append("head_conferido")
        if not args.no_build:
            verify = ctx.config["verify"]
            commands = [("verify.bootstrap", spec) for spec in verify["bootstrap"]]
            if verify["build"]:
                commands.append(("verify.build", verify["build"]))
            for key, spec in commands:
                argv = sk_unit.command_argv(spec, key)
                proc = sk_unit.run(
                    argv, can, timeout=verify["qa_build_timeout_s"]
                )
                if proc.returncode != 0:
                    raise sk_unit_core.Fail(
                        "build",
                        f"{spec} falhou no principal:\n{sk_unit.tail(proc)}",
                        target=spec,
                    )
                ctx.done.append(sk_unit.done_tag(argv))
        ctx.mutate(lambda _s, unit: unit.__setitem__("status", "awaiting_user_qa"))
        ctx.done.append("estado")
        ctx.out(queued=False, head=head_can)

    def qa_prepare(self, ctx, args) -> dict:
        result, _ = capture_result(ctx, self._qa_prepare_impl, ctx, args)
        return result

    def qa_green(self, ctx, args) -> dict:
        def run_qa_green():
            ctx.need_open()
            if bool(args.message) == bool(args.message_file):
                raise sk_unit_core.Usage("informe --message ou --message-file (um só)")
            message = args.message or Path(args.message_file).expanduser().read_text(
                encoding="utf-8"
            )
            can, branch = ctx.canonical, ctx.branch
            if sk_unit.branch_of(can) == branch:
                unstaged = sk_unit.lines(sk_unit.git(can, "diff", "--name-only"))
                untracked = sk_unit.lines(
                    sk_unit.git(can, "ls-files", "--others", "--exclude-standard")
                )
                if unstaged or untracked:
                    raise sk_unit_core.Fail(
                        "unexpected_changes",
                        "há mudanças não staged ou arquivos não rastreados no principal",
                        unstaged=unstaged,
                        untracked=untracked,
                    )
                ctx.done.append("so_staged")
                staged = sk_unit.lines(
                    sk_unit.git(can, "diff", "--cached", "--name-only")
                )
                head = sk_unit.text(sk_unit.git(can, "rev-parse", "HEAD"))
                if staged:
                    fd, tmp = tempfile.mkstemp(
                        prefix="qa-green-", suffix=".txt"
                    )
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as fh:
                            fh.write(message.rstrip("\n") + "\n")
                        commit = sk_unit.git(can, "commit", "-F", tmp)
                    finally:
                        os.unlink(tmp)
                    if commit.returncode != 0:
                        raise sk_unit_core.Fail(
                            "commit", f"git commit falhou:\n{sk_unit.tail(commit)}"
                        )
                    head = sk_unit.text(sk_unit.git(can, "rev-parse", "HEAD"))
                    ctx.done.append("commit")
                elif (
                    head != ctx.unit.get("qa_green_head")
                    and sk_unit.remote_head(can, branch) == head
                ):
                    raise sk_unit_core.Fail(
                        "nothing_staged",
                        "nada staged para commitar (nem commit pendente de push)",
                    )
                if sk_unit.remote_head(can, branch) != head:
                    push = sk_unit.git(
                        can, "push", "origin", f"HEAD:refs/heads/{branch}"
                    )
                    if push.returncode != 0:
                        raise sk_unit_core.Fail(
                            "push", f"git push falhou:\n{sk_unit.tail(push)}"
                        )
                    ctx.done.append("push")
                ctx.mutate(
                    lambda _s, unit: unit.__setitem__("qa_green_head", head)
                )
                ctx.out(head=head)
            else:
                pr_info = sk_state.pr_number(ctx.unit.get("pr"))
                if pr_info is None or ctx.unit.get("qa_green_head") is None:
                    raise sk_unit_core.Fail(
                        "not_on_branch",
                        f"checkout principal em {sk_unit.branch_of(can) or 'HEAD solto'}, "
                        f"não em {branch}",
                    )
                ctx.done.append("retomada_apos_push")
            ctx.author_green = True
            result = sk_unit.merge_pr(ctx)
            if isinstance(result, dict) and result.get("pending"):
                ctx.out(
                    pending=True,
                    status="pending",
                    pending_ci=result.get("pending_ci"),
                )
                return {"_pending": True}
            pr = result.get("pr") if isinstance(result, dict) else result
            cleanup_result = self.post_merge_cleanup(
                ctx, pr, switch_canonical=True
            )
            ctx.done.extend(cleanup_result.get("done") or [])
            ctx.warnings.extend(cleanup_result.get("warnings") or [])
            pending = bool(
                (cleanup_result.get("data") or {}).get("pending", False)
            )
            sk_unit.output_docs_sync(ctx, cleanup_result.get("data") or {})
            sk_unit.finish_merged(ctx, pr, pending)
            queued = next(
                (
                    u["id"]
                    for u in ctx.state["queue"]
                    if u.get("status") == "qa_queued"
                ),
                None,
            )
            ctx.out(next_queued=queued)
            return None

        result, value = capture_result(ctx, run_qa_green)
        return result

    # ---- merge ----
    def merge(self, ctx) -> dict:
        delivery = ctx.config.get("delivery") or {}
        merge_mode = delivery.get("merge", "gh")
        ci_mode = delivery.get("ci", "watch")
        auto_merge = delivery.get("auto_merge", True)
        number = sk_state.pr_number(ctx.unit.get("pr"))
        if number is None:
            raise sk_unit_core.Fail("no_pr", f"{ctx.unit_id} sem PR registrado no estado")
        cwd = ctx.canonical
        info = _gh_view(cwd, number)
        pending_for = _pending_for(ctx.unit, number)
        if info.get("state") == "CLOSED":
            _clear_pending(ctx)
            raise sk_unit_core.Fail("pr_closed", f"PR #{number} fechado sem merge")
        if info.get("state") == "MERGED":
            expected = _expected_head(ctx) or info.get("headRefOid")
            actual = info.get("headRefOid")
            if expected and actual and actual != expected:
                raise sk_unit_core.Fail(
                    "pr_head_mismatch",
                    f"PR #{number} está no head {actual[:12]}, esperado {expected[:12]}",
                    pr=number,
                )
            _clear_pending(ctx)
            return _merged_result(
                ["pr_ja_mesclado"], number, info.get("mergedAt")
            )
        _check_pending_timeout(ctx, pending_for, number)
        if info.get("headRefName") != ctx.branch:
            raise sk_unit_core.Fail(
                "pr_branch_mismatch",
                f"PR #{number} aponta para {info.get('headRefName')!r}, não {ctx.branch!r}",
                pr=number,
            )
        if info.get("baseRefName") != ctx.main_branch:
            raise sk_unit_core.Fail(
                "pr_base_mismatch",
                f"PR #{number} tem base {info.get('baseRefName')!r}, "
                f"esperado {ctx.main_branch!r}",
                pr=number,
            )
        if info.get("mergeable") == "CONFLICTING":
            raise sk_unit_core.Fail(
                "not_mergeable", f"PR #{number} com conflito com a main", pr=number
            )
        actual = info.get("headRefOid")
        matching = bool(
            pending_for and actual and pending_for.get("head") == actual
        )
        if not auto_merge and not getattr(ctx, "author_green", False) and not matching:
            raise sk_unit_core.Fail(
                "auto_merge_disabled",
                "delivery.auto_merge=false: aguarde a QA ou o verde do autor",
            )
        head = _open_head(ctx, info, number, pending_for)
        matching = bool(
            pending_for and pending_for.get("head") == head
        )
        if merge_mode == "label":
            label = delivery.get("merge_label") or "verde"
            done = []
            if not matching:
                edit = sk_unit.run(
                    ["gh", "pr", "edit", str(number), "--add-label", label],
                    cwd,
                )
                if edit.returncode != 0:
                    raise sk_unit_core.Fail(
                        "merge_label",
                        f"gh pr edit --add-label {label} falhou:\n{sk_unit.tail(edit)}",
                        pr=number,
                    )
                done.append("merge_label_aplicado")
            info_after = _gh_view(cwd, number)
            if info_after.get("state") == "CLOSED":
                _clear_pending(ctx)
                raise sk_unit_core.Fail("pr_closed", f"PR #{number} fechado sem merge")
            if info_after.get("state") == "MERGED":
                actual_after = info_after.get("headRefOid")
                if actual_after and actual_after != head:
                    raise sk_unit_core.Fail(
                        "pr_head_mismatch",
                        f"PR #{number} está no head {actual_after[:12]}, esperado {head[:12]}",
                        pr=number,
                    )
                _clear_pending(ctx)
                done.append("pr_merge")
                return _merged_result(done, number, info_after.get("mergedAt"))
            pending = _remember_pending(ctx, number, head)
            return _pending_result(done, number, head, pending)

        merge = sk_unit.run(
            [
                "gh",
                "pr",
                "merge",
                str(number),
                "--merge",
                "--match-head-commit",
                head,
            ],
            cwd,
        )
        if merge.returncode != 0:
            if ci_mode == "reconcile":
                pending = _remember_pending(ctx, number, head)
                return _pending_result([], number, head, pending)
            raise sk_unit_core.Fail(
                "not_mergeable",
                f"gh pr merge #{number} recusado (head aprovado {head[:12]}):\n"
                f"{sk_unit.tail(merge)}",
                pr=number,
            )
        info = sk_unit.gh_json(
            cwd, "pr", "view", str(number), "--json", "state,mergedAt"
        )
        if info.get("state") != "MERGED":
            if ci_mode == "reconcile":
                pending = _remember_pending(ctx, number, head)
                return _pending_result([], number, head, pending)
            raise sk_unit_core.Fail(
                "not_merged",
                f"PR #{number} continua {info.get('state')} após gh pr merge",
                pr=number,
            )
        _clear_pending(ctx)
        return _merged_result(["pr_merge"], number, info.get("mergedAt"))

    def reconcile(self, ctx) -> dict:
        delivery = ctx.config.get("delivery") or {}
        merge_mode = delivery.get("merge", "gh")
        ci_mode = delivery.get("ci", "reconcile")
        auto_merge = delivery.get("auto_merge", True)
        number = sk_state.pr_number(ctx.unit.get("pr"))
        if number is None:
            raise sk_unit_core.Fail("no_pr", f"{ctx.unit_id} sem PR registrado no estado")
        cwd = ctx.canonical
        info = _gh_view(cwd, number)
        pending = _pending_for(ctx.unit, number)
        if info.get("state") == "CLOSED":
            _clear_pending(ctx)
            raise sk_unit_core.Fail("pr_closed", f"PR #{number} fechado sem merge")
        if info.get("state") == "MERGED":
            expected = _expected_head(ctx) or info.get("headRefOid")
            actual = info.get("headRefOid")
            if expected and actual and actual != expected:
                raise sk_unit_core.Fail(
                    "pr_head_mismatch",
                    f"PR #{number} está no head {actual[:12]}, esperado {expected[:12]}",
                    pr=number,
                )
            _clear_pending(ctx)
            return _merged_result(
                ["pr_ja_mesclado"], number, info.get("mergedAt")
            )
        _check_pending_timeout(ctx, pending, number)
        if info.get("headRefName") != ctx.branch:
            raise sk_unit_core.Fail(
                "pr_branch_mismatch",
                f"PR #{number} aponta para {info.get('headRefName')!r}, não {ctx.branch!r}",
                pr=number,
            )
        if info.get("baseRefName") != ctx.main_branch:
            raise sk_unit_core.Fail(
                "pr_base_mismatch",
                f"PR #{number} tem base {info.get('baseRefName')!r}, "
                f"esperado {ctx.main_branch!r}",
                pr=number,
            )
        actual = info.get("headRefOid")
        matching = bool(
            pending and actual and pending.get("head") == actual
        )
        if not auto_merge and not getattr(ctx, "author_green", False) and not matching:
            raise sk_unit_core.Fail(
                "auto_merge_disabled",
                "delivery.auto_merge=false: aguarde a QA ou o verde do autor",
            )
        head = _open_head(ctx, info, number, pending)
        matching = bool(pending and pending.get("head") == head)
        if merge_mode == "gh":
            merge = sk_unit.run(
                [
                    "gh",
                    "pr",
                    "merge",
                    str(number),
                    "--merge",
                    "--match-head-commit",
                    head,
                ],
                cwd,
            )
            if merge.returncode != 0:
                if ci_mode == "reconcile" or matching:
                    pending = _remember_pending(ctx, number, head)
                    return _pending_result([], number, head, pending)
                raise sk_unit_core.Fail(
                    "not_mergeable",
                    f"gh pr merge #{number} recusado (head aprovado {head[:12]}):\n"
                    f"{sk_unit.tail(merge)}",
                    pr=number,
                )
            info = sk_unit.gh_json(
                cwd, "pr", "view", str(number), "--json", "state,mergedAt"
            )
            if info.get("state") != "MERGED":
                pending = _remember_pending(ctx, number, head)
                return _pending_result([], number, head, pending)
            _clear_pending(ctx)
            return _merged_result(["pr_merge"], number, info.get("mergedAt"))
        done = []
        if not matching:
            label = delivery.get("merge_label") or "verde"
            edit = sk_unit.run(
                ["gh", "pr", "edit", str(number), "--add-label", label],
                cwd,
            )
            if edit.returncode != 0:
                raise sk_unit_core.Fail(
                    "merge_label",
                    f"gh pr edit --add-label {label} falhou:\n{sk_unit.tail(edit)}",
                    pr=number,
                )
            done.append("merge_label_aplicado")
        pending = _remember_pending(ctx, number, head)
        return _pending_result(done, number, head, pending)

    # ---- higiene pós-merge ----
    def post_merge_cleanup(self, ctx, pr, switch_canonical=False) -> dict:
        result, pending = capture_result(
            ctx, sk_unit.cleanup, ctx, switch_canonical
        )
        result["data"]["pending"] = bool(pending)
        if sk_done.is_post_merge(ctx.config):
            try:
                synced = sk_done.sync_docs(
                    ctx.run_dir,
                    ctx.unit_id,
                    config=ctx.config,
                    pr=pr,
                    lock_delivery=False,
                )
            except sk_done.DoneError as exc:
                raise sk_unit_core.Fail(exc.check, exc.detail, **exc.extra)
            ctx.state = sk_state.load_state(ctx.run_dir)
            result["data"]["docs_sync"] = synced
            if synced.get("needs_review"):
                result["data"]["needs_review"] = True
                result["done"].append("docs_needs_review")
            elif synced.get("status") in {"synced", "already_synced"}:
                result["done"].append("docs_synced")
            elif synced.get("status") == "pending":
                result["data"]["needs_review"] = False
                result["done"].append("docs_pending")
        return result


def cleanup(ctx, switch_canonical=False) -> bool:
    """Higiene pós-merge do fluxo padrão. Devolve cleanup_pending."""
    can, branch = ctx.canonical, ctx.branch
    pending = False
    main = ctx.main_branch
    if sk_unit.git(can, "fetch", "origin", main).returncode != 0:
        ctx.warnings.append(f"git fetch origin {main} falhou no canonical")
        return True
    if switch_canonical and sk_unit.branch_of(can) == branch:
        dirty = sk_unit.dirty_files(can)
        if dirty:
            ctx.warnings.append(
                f"canonical sujo na branch da unidade: não voltei para a {main}"
            )
            return True
        sw = sk_unit.git(can, "switch", main)
        if sw.returncode != 0:
            ctx.warnings.append(f"git switch {main} falhou: {sk_unit.tail(sw, 3)}")
            return True
        ctx.done.append("canonical_na_main")
    cur, dirty = sk_unit.branch_of(can), sk_unit.dirty_files(can)
    can_pull = cur == main and not dirty
    if can_pull:
        pull = sk_unit.git(can, "pull", "--ff-only", "origin", main)
        if pull.returncode != 0:
            ctx.warnings.append(
                f"git pull --ff-only falhou: {sk_unit.tail(pull, 3)}"
            )
            pending = True
        else:
            ctx.done.append("pull_main")
    else:
        ctx.warnings.append(
            f"canonical em {cur or 'HEAD solto'}{' e sujo' if dirty else ''}: pull, remoção da worktree e da "
            "branch local pulados"
        )
        pending = True
    if sk_unit.remote_head(can, branch):
        delete = sk_unit.git(can, "push", "origin", "--delete", branch)
        if delete.returncode != 0:
            ctx.warnings.append(
                f"git push origin --delete falhou: {sk_unit.tail(delete, 3)}"
            )
            pending = True
        else:
            ctx.done.append("branch_remota_removida")
    if not can_pull:
        return pending
    if ctx.wt and Path(ctx.wt).exists() and sk_unit.worktree_listed(can, ctx.wt):
        if not ctx.worktree_owned():
            ctx.warnings.append(
                "worktree registrada não comprova criação deste run "
                "(proveniência/base/branch): remoção pulada"
            )
            pending = True
        else:
            rm = sk_unit.git(can, "worktree", "remove", ctx.wt)
            if rm.returncode != 0:
                ctx.warnings.append(
                    f"git worktree remove recusou (sem --force): {sk_unit.tail(rm, 3)}"
                )
                return True
            ctx.done.append("worktree_removida")
    local = sk_unit.rev(can, f"refs/heads/{branch}")
    if local:
        if not sk_unit.is_ancestor(can, local, ctx.origin_main):
            ctx.warnings.append(
                f"HEAD de {branch} não é ancestral de {ctx.origin_main}: branch local mantida"
            )
            return True
        if any(
            w["branch_name"] == branch for w in sk_unit.worktrees(can)
        ):
            ctx.warnings.append(
                f"{branch} ainda está em uso por uma worktree: branch local mantida"
            )
            return True
        bd = sk_unit.git(can, "branch", "-D", branch)
        if bd.returncode != 0:
            ctx.warnings.append(f"git branch -D falhou: {sk_unit.tail(bd, 3)}")
            return True
        ctx.done.append("branch_local_removida")
    return pending

