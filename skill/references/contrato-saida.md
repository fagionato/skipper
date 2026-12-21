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
  `error`, `questions`, `queue.*.findings` (modos `shadow`/`convergence`, use
  `review-triage`), `queue.*.rounds` e `queue.*.execution_plan.steps.*.rounds` (e subchaves).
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
- **Revisão por convergência (D10–D15, modos `shadow`/`convergence`):**
  - `sk_unit.py review-report --run RUN --unit ID --round N --text-file F` (ou `--stdin`;
    `--audit-mode full|narrow` opcional) valida `## Veredito` e, nos modos novos, a seção
    obrigatória `## Achados (estruturado)` contra o schema (ids `R<N>-<k>` únicos,
    severidade/linha/tipos, `parent` aceito da rodada anterior para `nao_fechado`, campos
    `structural_signal`/`why_patch_fails`/`alternative` quando `estrutural`, coerência com
    `APROVAR`). Relatório inválido sai `1` com `failed.check = "review_findings"` sem
    gravar arquivo (`review_immutable` continua protegendo rodada concluída/arquivo
    existente); a rejeição de `[estrutural]` da R1 incrementa
    `cycles[].structural_rejections`. O JSON de saída ganha `audit_mode`, `short_circuit`,
    `findings_structured`, `signals` e `review_mode`; o registro da rodada recebe os campos
    e os sinais B1/B3 (em `shadow` viram `shadow_breakers`/`convergence_warnings`; em
    `convergence` abrem `breakers`). O arquivo é gravado como
    `report-reviewer-<chave-segura>-c<ciclo>-r<rodada>.md` (fallback de leitura legado
    `report-reviewer-<N>.md`).
  - `sk_state.py review-triage --run RUN --unit ID --round N --findings-file JSON` exige
    todos e somente os ids estruturados da rodada (`{id, verdict: aceito|rejeitado, motivo,
    severity?, arbiter?, tags?}`; `severity` corrigida preserva `reported_severity`; só
    acrescenta `estrutural`). Persiste em `rounds[].triage` (protegido) e projeta em
    `queue[i].findings`; sai `2` em erro claro (id faltando/desconhecido, motivo vazio,
    rodada sem bloco estruturado). Pode abrir B1/B3.
  - `sk_state.py converge --run RUN --unit ID` (alias `review-converge`; mesma avaliação em
    `sk_review.py converge --run RUN --unit ID`, ambos com a trava do run) imprime JSON com
    `converge`, `round`, `next_round`, `head_sha`, `reasons`, `checks` (`C1`/`C2`/`C3`),
    `counts` (`blockers/majors/new/minors` brutos por `reported_severity`, sem
    `out_of_scope: true`), `reference` (inclusive `scope_transition`, `last_full`,
    `delta_counts`, `touched_files`), `naive_would_open_b4`, `informatives` (numstat
    docs×código, achados `novo` no mesmo arquivo em rodadas seguidas, minors) e
    `ticket_id`; grava ticket em `cycles[].convergence_tickets` amarrado ao `HEAD` atual.
    Dado ausente/inválido ou git falhando não é exceção: sai `0` com `converge: false` e o
    motivo em `reasons` (fail closed na liberação).
  - `sk_state.py review-structural-verdict --run RUN --unit ID --result-file JSON`
    (aliases `structural-verdict`/`arbiter-structural`; `--verdict`, `--breaker-id`,
    `--diagnosis-file`, `--evidence` opcionais) valida o JSON do árbitro (`LOCAL |
    ESTRUTURAL | AUTOR` + evidência; `ESTRUTURAL` exige `diagnosis.cause`,
    `corrective_action`, `evidence`, `approach` e aceita `return_point`) e imprime
    `verdict`, `closed`, `status` (`running`/`waiting_user`), `breaker_id`, `waiting?`,
    `r1_local_exempt?`, `grant_round?`. `LOCAL` fecha e concede +1 rodada completa (isenção
    única do primeiro `B1` da R1 com `short_circuit: true`; segundo disjuntor do ciclo vai a
    `waiting_user` `structural`); `ESTRUTURAL`/`AUTOR` gravam diagnóstico/análise e vão a
    `waiting_user` `structural` com as 4 opções; `HEAD` andando com disjuntor aberto grava
    `head_drifted: true` e exige autor; JSON malformado sai `2` mantendo o disjuntor aberto
    (segunda falha malformada → `waiting_user`).
  - `sk_state.py review-structural-block --run RUN --unit ID --round N --block-file JSON`
    (aliases `structural-block`/`review-b2`; `--finding-id`, `--why-patch-fails`,
    `--alternative` opcionais) registra B2 só com `git status --porcelain` vazio e
    `HEAD == head_sha` da rodada; árvore suja (`structural_block_dirty`) ou HEAD divergente
    (`structural_block_head`) falha fechado sem abrir disjuntor.
  - `sk_state.py resume --run RUN --answer-file F --diagnosis-file D?` em `waiting_user`
    `reason: structural` valida decisão explícita `LOCAL | ESTRUTURAL | ABORT`; `LOCAL`
    fecha pelo autor e concede +1 rodada completa; `ESTRUTURAL` exige diagnóstico e valida
    `return_point` (ancestral do `HEAD` e posterior à base) abrindo novo ciclo; `ABORT`
    encerra com `status: aborted`. Em `convergence`, a tabela §3.8 decide `budget+1…
    review_hard_cap` por ticket válido no `HEAD` (sem pergunta, com notificação
    informativa), por `review_extra` (D7) quando não há árbitro, ou por `review_limit` acima
    de `review_hard_cap`/`review_total_cap`; `review-begin` imprime também
    `released_by_convergence`, `convergence_ticket_id`, `released_by_local` e
    `forced_audit_mode`.
- O fluxo Android também segue `review_mode` (padrão `convergence`, D18): a revisão final
  espelha ciclos, achados estruturados, triagem deduplicada, tickets e disjuntores em
  `state.reviews["<ID>#final"]` (ou `<ID>#final@<integration_id>` na validação de
  integração), mantendo `correction_round`/`correction_extensions` em `queue[i].delivery` (ou
  `delivery.integration.validation`). Em `budget` (ou `convergence` sem árbitro), rodadas
  extras usam `ask-extra-round --unit <ID>#final --round <N>` (aceitando perguntas legadas
  em `<ID>`) e `--author-approved` (D7). `review-*` vale para a unidade Android regular
  (chave `<ID>`), para `#final`/`#final@...` e para etapas de bug (`<BUG>#<ETAPA>`), sem ler
  nem incrementar `queue.*.rounds.review` (semente legada do `import_budget` Android); exige
  run `running`.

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
