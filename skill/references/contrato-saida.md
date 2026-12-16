# Contrato de saída do `sk_unit.py`

Todo subcomando imprime **um JSON** em stdout (`{"ok", "step", "unit", "done", "failed", ...}`)
e termina com um código de saída estável. O orquestrador decide o próximo passo pelo código.

| Código | Significado | `ok` / `failed` | Ação do orquestrador |
|---|---|---|---|
| `0` | comando concluído | `true` / `null` | seguir o fluxo |
| `1` | checagem do procedimento falhou | `false` / `{"check","detail"}` | tratar o diagnóstico; não repetir às cegas |
| `2` | uso ou ambiente inválido | `false` / `{"check":"uso_ou_ambiente"\|"estado","detail"}` | corrigir adaptador/comando/estado antes de retomar |
| `3` | pendente de CI/merge (`merge` ou `reconcile` com `merge=label` ou `ci=reconcile`) | `true` / `null`; `pending: true`, `status: "pending"` | **não é falha nem sucesso**: encerrar o turno e reavaliar depois com `reconcile` ou repetindo o comando |

## Pendência de CI/merge

- O comando `merge` não bloqueia com `--watch`; ele registra `queue[i].pending_ci =
  {"pr": <número>, "head": <sha>, "since": <ISO local>}` e sai com `3`.
- `reconcile` (ou repetir `merge`) reavalia o PR:
  - `MERGED` com o head esperado: conclui a entrega e limpa `pending_ci`;
  - `CLOSED` sem merge: falha `pr_closed` e limpa `pending_ci`;
  - aberto: continua pendente (`3`), preservando `since` se PR/head não mudaram;
    head divergente inicia novo ciclo (novo `since`, gates revalidados).
- Acima de `delivery.ci_timeout_min` (padrão 60 min) o pendente vira falha estruturada
  `ci_timeout` (código `1`) com `step` e `evidence`.
- Com `delivery.auto_merge=false`, `merge`/`reconcile` só prosseguem com o verde do autor
  (`qa-green`) ou com `pending_ci` vigente correspondente a PR/head; senão falham
  `auto_merge_disabled`.

## `sk_state.py`: estado `error`, retomada e revisão

- `status = "error"` guarda `error = {step, message, unit, evidence, at}` e conta como
  ativo para unicidade (`ACTIVE_STATUSES`). Sentinela, watchdog e retomada automática
  param como em `waiting_user` (não relançam).
- `fail --step S --message M [--unit U] [--evidence E]` registra erro operacional/gate
  que não é pergunta ao autor. `resume --answer-file F [--diagnosis-file D]` só retoma
  `waiting_user`/`error` com resposta não vazia (gravada em `resume_history`); resposta
  vazia mantém a espera.
- `review-begin` reserva a rodada antes do revisor; `review-bind` exige `reviewer-id`
  novo para a unidade; `review-complete` guarda SHA-256 do relatório e resultado imutável
  (`approved`/`changes`). Orçamento por repo em `delivery.review_budget` +
  `delivery.review_extra_with_author`; estouro vira `error` com `step = review_limit`.
  Novo ciclo só com `resume` + diagnóstico `{unit, cause, corrective_action, evidence}`;
  fingerprint repetido é recusado.
- O fluxo Android mantém o `review_limit` próprio em `sk_delivery.py` (correção 2 + 3ª
  com aprovação do autor). O orçamento de `sk_review.py` vive em `state["reviews"]` e o
  Android em `queue[i].delivery`; os comandos `review-*` recusam run fora de `running` e
  não alteram o bloco `delivery` Android.

## `sk_done.py`: `queue.on_done`

- `check --unit ID --worktree WT [--ref R] [--base B]`: verifica pelo parser do adaptador
  se a unidade está entregue (`delivered`/`dropped`/declarado `delivered`) no ref e se o
  diff contra a base toca o arquivo da unidade; em `frontmatter_before_pr` exige também
  as seções de `[queue.on_done_sections]` por tipo. Falha com `missing` listando tudo.
  O perfil de entrega chama esse check em `pr_extra_checks` quando a estratégia é
  `*_before_pr`.
- `sync-docs --run RUN --unit ID`: só depois de merge confirmado; grava
  `delivery_evidence {main_sha, pr, merged_at, evidence}`, cria branch/worktree
  documental por `branches.docs`, marca `delivered` (parser `cc_plan` ou
  `[queue.on_done_edit].command`), commita e valida o `sync-gate` de
  `delivery.post_merge.allowed_paths`. Com `gate = "light_ok"` publica e mescla pelo modo
  de merge configurado e marca `documentation_synced = true`; com `review_required` para
  em `needs_review` mantendo a unidade `implemented` (não entregue) e o trabalho no
  branch documental.

## Estados de saída que não são JSON de falha

`sk_state.die` (estado ilegível ou recusado) também sai com `2`; erros de argumento do
`argparse` saem com `2` sem JSON. Qualquer outra exceção não tratada é bug do script.
