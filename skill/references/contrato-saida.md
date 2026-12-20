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
  param como em `waiting_user` (não relançam). Esgotar as tentativas de recuperação
  (`claim`/heartbeat, `watchdog.sh`/24 h) grava `error` com `step = watchdog_timeout`, não
  `waiting_user`.
- `set`/`push` não tiram o run de `waiting_user`/`error` (só `resume`), não gravam
  `status = error` (só `fail`/review-limit) e protegem `reviews`, `resume_history`,
  `error`, `queue.*.rounds` e `queue.*.execution_plan.steps.*.rounds` (e subchaves).
  `emit_transition(state, old, new)` é chamado depois de persistir cada troca de status,
  inclusive `None → running` no `init`.
- `fail --step S --message M [--unit U] [--evidence E]` registra erro operacional/gate
  que não é pergunta ao autor. `resume --answer-file F [--diagnosis-file D]` só retoma
  `waiting_user`/`error` com resposta não vazia (gravada em `resume_history`); resposta
  vazia mantém a espera.
- `review-begin` reserva a rodada antes do revisor; `review-bind` exige `reviewer-id`
  novo para a chave; `review-complete` guarda SHA-256 do relatório e resultado imutável
  (`approved`/`changes`); `review-cancel` devolve o orçamento se a rodada ainda não tinha
  revisor vinculado e consome a rodada se já estava vinculada. Orçamento por repo em
  `delivery.review_budget` + `delivery.review_extra_with_author`: a rodada extra
  (`budget + 1`) só existe quando `review_extra_with_author = true` e exige pergunta
  dedicada `review_extra` da unidade/rodada respondida via `resume --answer-file`
  (`sk_state.py ask-extra-round`), com `--author-approved` igual à resposta gravada (D7);
  "continue"/resposta de `resume_confirm` nunca vale. Faltar essa aprovação recusa sem
  `error` (`review_approval_required`; pergunta ao autor); `error` com
  `step = review_limit` só nasce quando o orçamento todo (inclusive a extra habilitada)
  esgotou ou quando não há extra.
- Novo ciclo só com `resume` + diagnóstico `{unit, cause, corrective_action, evidence}`;
  `evidence` aceita texto não vazio, lista não vazia ou objeto não vazio (booleano,
  número, nulo e contêiner vazio são recusados), o objeto inteiro (inclusive chaves
  extras) entra no fingerprint e fingerprint repetido é recusado.
- `step` (bug em etapas) usa `sk_review` com a chave `UNIDADE#ETAPA`: cada etapa tem o
  próprio ciclo/orçamento lido do adaptador; `--action review` exige `--reviewer-id`,
  `--report`, `--review-result` e `--action fix` respeita o mesmo orçamento (a 3ª rodada
  só com pergunta dedicada `review_extra` daquela etapa/rodada respondida via `resume` e
  `--author-approved` igual à resposta gravada, D7; estouro vira
  `error/review_limit` com diagnóstico para `UNIDADE#ETAPA`).
- Runners externos de revisor (`opencode`/`codex`/`muse`) conferem que a rodada está
  reservada e vinculável em `state["reviews"]` (`review-begin`) antes de lançar e derivam
  `--review-round`/aprovação do orçamento do adaptador; o lançamento grava `launched_at`
  (e pid/runner) na rodada reservada, e um segundo lançamento da mesma rodada antes do
  bind é recusado (`review_relaunch`): para relançar use `review-cancel` na reserva sem
  vínculo e novo `review-begin`. `--final-review` Android continua no `sk_delivery`.
- O fluxo Android mantém o `review_limit` próprio em `sk_delivery.py` (correção 2 + 3ª
  com pergunta dedicada `review_extra` respondida via `resume` + `--author-approved`
  igual à resposta gravada, D7; extensões idem). `review-*` vale também para a unidade Android regular (rodada
  1 em paralelo à revisão final) sem ler nem incrementar `queue.*.rounds.review` — esse
  campo é semente legada do `import_budget` Android; o orçamento regular Android vive só
  em `state["reviews"]`. O orçamento de correção/final Android vive em
  `queue[i].delivery`; `review-*` exige run `running` e não altera o bloco Android.

## `sk_done.py`: `queue.on_done`

- `check --unit ID --worktree WT [--ref R] [--base B]`: verifica pelo parser do adaptador
  se a unidade está entregue (`delivered`/`dropped`/declarado `delivered`) no ref e se o
  diff contra a base toca o arquivo da unidade; em `frontmatter_before_pr` exige também
  as seções de `[queue.on_done_sections]` por tipo. Falha com `missing` listando tudo.
  O perfil de entrega chama esse check em `pr_extra_checks` quando a estratégia é
  `*_before_pr`.
- `sync-docs --run RUN --unit ID`: só depois de merge confirmado; grava
  `delivery_evidence {main_sha, pr, merged_at, evidence}`, cria branch/worktree
  documental a partir da main atual (`queue.ref`), marca `delivered` (parser `cc_plan`
  ou `[queue.on_done_edit].command`), commita e valida o `sync-gate` de
  `delivery.post_merge.allowed_paths` usando `merge-base(main, head)..head`. Com
  `gate = "light_ok"` publica e mescla pelo modo de merge configurado e marca
  `documentation_synced = true`; com `review_required` para em `needs_review` mantendo a
  unidade `implemented` (não entregue) e o trabalho no branch documental. O retry
  reconcilia quando a unidade já está `delivered` na main atual com
  `delivery_evidence` registrada (pending label ou crash entre merge e finish), limpa a
  worktree/branches local e `origin/<branch-docs>` e finaliza o estado.

## Estados de saída que não são JSON de falha

`sk_state.die` (estado ilegível ou recusado) também sai com `2`; erros de argumento do
`argparse` saem com `2` sem JSON. Qualquer outra exceção não tratada é bug do script.
