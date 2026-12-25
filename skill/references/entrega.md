# Entrega: perfis, ganchos, `on_done`, QA e integração

Variáveis dos comandos: `S="$SKIPPER_DIR/scripts"` (ver `../SKILL.md` §0).

Leia esta referência antes de fechar uma unidade, ao interpretar `pending`/`integration_*`
e na retomada. O núcleo é `scripts/sk_unit.py`; os perfis são
`scripts/delivery_profiles/` (`standard` e `android_candidate`) e as estratégias de
marcação de entrega são `scripts/sk_done.py`. O contrato de saída (JSON e códigos 0/1/2/3)
está em `contrato-saida.md`; o schema do estado, em `state-e-retomada.md`.

## Escolha do perfil

`sk_unit.py open` grava `queue[i].delivery_profile` e o reutiliza nas operações
seguintes, mesmo que o adaptador mude. A escolha acontece na primeira abertura da unidade:

- com `[delivery].by_platform` configurado (`{ "ios" = "standard", "android" =
  "android_candidate", "" = "standard" }`, etc.), vale o mapeamento da plataforma
  normalizada; chave ausente (e sem `""`) ou perfil desconhecido falha fechado citando
  `delivery.by_platform.<plataforma>` (saída 2);
- sem `by_platform`, o padrão de compatibilidade é `android_candidate` para
  `platform == "android"` e `standard` para as demais;
- unidade aberta antes desta fase (sem perfil gravado) usa o mapa apenas para operações
  novas; o perfil gravado vence.

## Branch base, padrões de branch e raiz de worktrees

- `project.main_branch` (padrão `main`) é a base usada pelo motor e pelos perfis em
  `fetch`, `sync-main`, diff/`rev-list`, `--base` do PR, checagem de base no merge,
  `sk_merge_lock.py`, limpeza pós-merge e `sk_done.py` (`origin/<main_branch>`). Sem
  `queue.ref` explícito, o ref padrão da fila acompanha `origin/<main_branch>`; runs
  antigos já gravados continuam com o comportamento registrado.
- `[branches]` `story`/`bug`/`task`/`spike` definem a branch gerada pelo `sk_unit.py open`
  pelo tipo da unidade (ou `--kind`/prefixo do ID quando o tipo não está no estado),
  com placeholders `{id}` (ID da unidade, ex. `US-001`), `{num}` (parte numérica) e
  `{slug}` (`--slug`, título ou ID). Sem padrão, valem `feat/us-{num}-{slug}` e
  `fix/bug-{num}-{slug}`. Só os placeholders `{id}`, `{num}`, `{slug}` e `{harness}` (harness do orquestrador gravado no estado) são aceitos; qualquer
  outro placeholder, conversão ou atributo falha `branch` (código 1). O resultado é validado
  com `git check-ref-format --branch` e não pode ser a branch base. Retomada de unidade com
  `branch` já gravada reutiliza a gravada, sem regerar; estado parcial (só branch ou só
  worktree) falha reconciliação em vez de criar outra. `[branches].docs` segue usado pelo
  `sk_done.py`, na estratégia `post_merge_docs_branch`.
- `paths.worktree_root` (padrão `{repo_parent}/{repo}-worktrees/{run_id}`, com
  `{repo_parent}`, `{repo}` e `{run_id}`) define a raiz de worktrees no `sk_state.py
  init`: `--worktrees-base` explícito vence; depois vale `paths.worktree_root` (relativo
  ao checkout canônico ou absoluto, expandido e registrado em `state.repo.worktrees_base`);
  sem configuração, a fórmula padrão. Runs antigos com `worktrees_base` nulo mantêm a
  fórmula padrão. O `open` grava a proveniência da worktree (`worktree_provenance`); a
  limpeza (e o `qa-prepare`) só removem worktree comprovadamente criada pelo run, sob
  `state.repo.worktrees_base` e na branch registrada; worktree manual preservada vira aviso
  e `pending`. Sem adaptador, o motor usa o `state.project.main_branch` gravado.

## Ganchos por comando

| Comando de `sk_unit.py` | Gancho(s) do perfil | Efeito/comportamento |
|---|---|---|
| `open` | `pre_open`, `prepare_worktree` | pré-checagem (brief/each_sha no Android), worktree, bootstrap quando o perfil pede, grava perfil |
| `hygiene` | `hygiene_extra` (mais `gate_basic`) | temporários/gerados adicionados; somente leitura |
| `publish` | `publish_after` | push explícito; recusa `integration_pending`; observa entrega Android |
| `sync-main` | `on_base_advanced` | merge de `origin/<main_branch>`; Android invalida delivery `sync_required` |
| `pr` | `pr_extra_checks`, `pr_identity`, `pr_event` | portões de PR, identidade/PR aberto, evento `created/adopted/reused/updated`; Android marca `test_gate_required` e registra candidato |
| `artifacts` | `validate_artifact` | valida brief (teto) e copia brief/report/review para o run |
| `evidence` | `evidence_collect` | copia `run.json`/`flakes.txt` (standard); Android recusa `android_evidence` |
| `test-gate` | `candidate_gate`, `candidate_gate_required` | seleção docs/focused/full (standard) ou comandos `delivery.android.candidate` + prova do candidato |
| `review-final` | `final_review`, `review_worktree` | tentativa identificada Android (tentativa nativa ou runners `--final-review`); integração usa worktree própria |
| `design-review` | `design_review`, `design_review_required` | pedido/resposta do gate de desenho (só fundação Android) |
| `integration-*` | `integration_capability`, `integration_checks`, `integration_pending` | prepare/complete/supersede e checks da integração concorrente (Android) |
| `qa-prepare`, `qa-green` | `qa_prepare`, `qa_green` | QA no principal (standard) ou resposta por ID/checklist (Android) |
| `merge`, `reconcile` | `merge`, `reconcile`, `post_merge_cleanup`, `project_status` | merge/CI pendente, recibo, limpeza e docs pós-merge; projeção/`already` para notificação |

Os ganchos recebem `ctx`, devolvem `{done, warnings, data}` ou levantam `Fail`/`Usage`, e o
núcleo persiste pelo `ctx.mutate`; nenhum gancho abre trava própria. O perfil decide o
comportamento e o `.skipper.toml` fornece os dados (comandos, caminhos, limites). Perfis:
`base` tem stubs neutros/recusas; `standard` e `android_candidate` sobrescrevem o
necessário. O perfil é resolvido em `_refresh_context` a cada comando (por
`delivery_profile` gravado no `open` ou `delivery.by_platform`).

## Perfil `standard`

Fluxo: worktree → implementação → revisão → verificação/marcação → `sync-main` →
`publish` → PR → CI/merge ou QA do autor → limpeza.

### Abertura e higiene

- `prepare_worktree`: roda os comandos de `verify.bootstrap` em sequência (timeout
  `verify.bootstrap_timeout_s`, padrão 900 s) quando `--no-gen` não foi passado e quando a
  worktree é nova, ou reutilizada **sem** artefatos gerados cobertos por
  `[hygiene].ignore_generated`; falha de bootstrap vira `Fail("gen", ...)`. Sem
  `verify.bootstrap`, nada roda.
- `hygiene` (somente leitura): `gate_basic` exige branch registrada (não `main`/`master`),
  árvore limpa, ≥1 commit em `origin/<main_branch>..HEAD` e, com `--trailer`, `Co-Authored-By:` em
  todo commit não-merge (commit sem trailer falha `missing_coauthor`; trailer divergente
  gera aviso). `hygiene_extra` avisa sobre arquivo temporário (`.orig`/`.rej`,
  `.DS_Store`) ou gerado ignorado adicionado no diff.
- `publish`: exige `gate_basic`; faz `fetch`, compara `origin/<main_branch>` antes/depois, faz
  `git push --dry-run` e depois `git push -u origin HEAD:refs/heads/<branch>` (refspec
  explícito); se o remoto já está no HEAD registra `push_ja_feito`. `main_moved` = pare e
  reporte; falhas de push são `push_dry_run`/`push`.

### PR, checks e completude

- `pr`: exige worktree aberta, `--body-file` existente, branch igual à registrada,
  árvore limpa e HEAD publicado no remoto; plano de etapas pendente falha
  `steps_pending`. `pr_extra_checks` roda:
  - `[gate].pr_checks`: para cada caminho relativo, se o script existe na branch roda
    `python3 <script>` com cwd na worktree; exit 1 → falha `<label>`; outro exit ≠ 0 →
    `<label>_erro`; script ausente na branch mas presente em `origin/<main_branch>` →
    `<label>_ausente`;
  - `sk_done.check` quando `queue.on_done` é `markdown_before_pr` ou
    `frontmatter_before_pr` (falha `on_done` com `missing`).
- Identidade do PR (standard): usa `gh pr list --head <branch> --state open --json
  number,url,headRefName`; se já existe PR aberto da branch, reutiliza (`pr_existente`);
  com `--update-body`, exige PR aberto e substitui o corpo (`gh pr edit --body-file`);
  senão cria `gh pr create --base <main_branch> --head <branch> --title ... --body-file ...`
  e grava `{number, url, state: "OPEN"}` em `queue[i].pr`. A saída traz `commits` e
  `files` (`origin/<main_branch>..HEAD`) para conferência. `--replace-closed` é recusado
  no `standard` com `pr_replacement` e mensagem do que fazer: abra um PR novo para a
  branch (ex. `gh pr create --base <main_branch> --head <branch>`) e rode `sk_unit.py pr`
  sem a flag para adotá-lo; arquivamento/invalidação automática só no
  `android_candidate`.
- `evidence` (`evidence_collect`): copia o `run.json` mais recente de
  `build/validation/test-*/` para `$RUN_DIR/evidence-<unidade>-suite.json` e o
  `flakes.txt` irmão para `evidence-<unidade>-flakes.txt`; sem `run.json`, falha
  `no_suite_evidence`.
- `test-gate` (gancho `candidate_gate` do perfil `standard`): usa `sk_tests.select` sobre
  `merge-base(queue.ref, HEAD)..HEAD`:
  - classe `docs` → roda `verify.docs_checks` com prova `kind=docs`;
  - classe `code` com `needs_full` → roda `verify.full` com prova `kind=full`;
  - senão → roda o `focused_cmd` selecionado (`verify.focused` com os alvos de
    `verify.map`) com prova `kind=focused`.
  Sem comando obrigatório correspondente (ex.: `verify.full` vazio quando `needs_full`),
  sai 2 citando a chave. Se existir prova válida para `HEAD`/kind, reutiliza
  (`reused: true`); senão executa o comando (timeout `verify.long_cmd_timeout_s`, padrão
  600 s), salva `evidence/tests/<sha>-<kind>.log`, grava a prova JSON pelo exit real e
  confere head/branch/árvore inalterados (`candidate_stale` se mudou). Vermelho falha
  `test_gate_failed` com o log. O `standard` não exige essa prova no `merge`; é o gate de
  teste que o orquestrador usa para não rodar a suíte sem necessidade. `verify.docs_checks`,
  `verify.map`, `unmapped` (`full` padrão / `none_warn`) e `full_when` estão no
  `runbook-execucao.md` §5 e `docs/DESIGN.md` §5 (raiz do repo skipper).
- `merge`/`reconcile` (abaixo) usam `gh pr view` e o estado registrado; a base esperada
  do PR é `project.main_branch`.

### Merge, CI e QA do autor (`standard`)

- `merge` lê o PR pelo número em `queue[i].pr` no checkout canônico. Falhas:
  `no_pr`, `pr_closed` (limpa `pending_ci`), `pr_head_mismatch` (PR já `MERGED` em head
  diferente do esperado), `pr_branch_mismatch` (`headRefName` difere da branch),
  `pr_base_mismatch` (base difere de `main`), `not_mergeable` (conflito). Com
  `delivery.auto_merge = false`, só prossegue com verde do autor (`qa-green` marca
  `author_green`) ou `pending_ci` vigente para o mesmo PR/head; senão
  `auto_merge_disabled`.
- `delivery.merge`:
  - `gh` (padrão): `gh pr merge <n> --merge --match-head-commit <head>` (nunca squash/
    rebase). Se o comando falhar: com `delivery.ci = reconcile` registra `pending_ci` e
    sai 3; com `ci = watch` falha `not_mergeable`. Se `gh` retornar mas o PR não estiver
    `MERGED`: com `reconcile` registra pendência (3); com `watch` falha `not_merged`.
  - `label`: adiciona `delivery.merge_label` (padrão `verde`) com `gh pr edit --add-label`
    se ainda não aplicado no ciclo; relê o PR: se `MERGED`, conclui; senão registra
    `pending_ci {pr, head, since}` e sai **3** (pendente). O merge efetivo é feito pelo
    workflow do repositório ao aplicar o label.
- **`pending_ci`/saída 3:** `merge`/`reconcile` não bloqueiam esperando CI. A saída é JSON
  com `pending: true`, `status: "pending"`, `pending_ci: {pr, head, since}` e código 3.
  `reconcile` (ou repetir `merge`) reavalia:
  - `MERGED` no head esperado → conclui a entrega e limpa `pending_ci`;
  - `CLOSED` sem merge → falha `pr_closed` e limpa `pending_ci`;
  - aberto → continua pendente (3); se PR/head não mudaram preserva `since`; head
    divergente inicia novo ciclo (novo `since`, gates revalidados);
  - acima de `delivery.ci_timeout_min` (padrão 60 min) desde `since` → falha estruturada
    `ci_timeout` (código 1) com `step` e evidência;
  - com `auto_merge=false`, exige verde do autor ou `pending_ci` vigente do mesmo PR/head.
- **QA do autor (`qa-prepare` / `qa-green`), perfil `standard`:**
  - `sk_unit.py qa-prepare --run "$RUN_DIR" --unit <ID> [--no-build]`: exige branch/HEAD
    publicado; se a worktree já não existe e o checkout principal está na branch da
    unidade, valida o remoto e (se `status == awaiting_user_qa`) devolve `already: true`;
    senão exige worktree registrada, branch correta, árvore limpa, `fetch origin
    <main_branch>`, `origin/<main_branch>` ancestral de HEAD (`main_not_synced`),
    checkout principal na `<main_branch>` e limpo (se a main/checkout estiver ocupado
    pela QA de outra unidade deste run →
    grava `qa_queued`, saída `queued: true, behind: <ID>`; outro motivo → falha
    `canonical_busy`). remove a worktree **sem `--force`** (`worktree_remove`), faz `git
    switch <branch>` no principal, confere HEAD e árvore limpa; sem `--no-build` roda
    `verify.bootstrap` + `verify.build` com timeout `verify.qa_build_timeout_s` (padrão
    3600 s) e falha `build`; grava `status: awaiting_user_qa` e devolve `head`. O `queued`
    não é erro: siga com a próxima unidade independente.
  - `sk_unit.py qa-green --run "$RUN_DIR" --unit <ID> --message "<texto>" |
    --message-file <arquivo>`: exige exatamente um dos dois e o run aberto. Se o checkout
    principal está na branch da unidade: exige que não haja changes não staged nem
    arquivos não rastreados (`unexpected_changes`); se há staged, commita com a mensagem
    usando `-F` (`commit`), atualiza HEAD; se não há staged e não é uma retomada já
    registrada (`qa_green_head`) nem push pendente, falha `nothing_staged`; empurra
    `HEAD:refs/heads/<branch>` se o remoto difere (`push`); grava `qa_green_head`. Depois
    marca `author_green` e chama o merge do perfil; se o merge ficar pendente, devolve
    `pending: true, status: "pending", pending_ci` (código 3); se concluir, roda a higiene
    com troca para a `main` e devolve `next_queued` (primeira unidade `qa_queued`). Se o
    checkout principal não está na branch: exige PR registrado e `qa_green_head`
    (`not_on_branch`), trata como retomada após push e segue para o merge.
  - A promoção de `qa_queued` é manual: rode `qa-prepare` da próxima unidade depois de
    sincronizar a `main` com a branch dela.
- **Limpeza pós-merge (`post_merge_cleanup`):** `fetch origin <main_branch>`; se
  `switch_canonical` e o principal estiver na branch da unidade, exige árvore limpa e faz
  `git switch <main_branch>`; se principal está na `<main_branch>` limpa, `git pull
  --ff-only origin <main_branch>`; apaga a branch remota (`git push origin --delete`),
  remove a worktree (sem force, se listada e registrada no estado) e apaga a branch local
  somente se for ancestral de `origin/<main_branch>` e não estiver em uso. Qualquer
  impossibilidade vira aviso e `pending: true`/`cleanup_pending` (não falha o merge);
  rode `merge` de novo quando o principal voltar à `<main_branch>`, ou execute a varredura
  independente `sk_doctor.py sweep --repo "$CANONICAL" --apply --json` (sem `--apply`, só
  planeja; nunca usa `--force` nem `-D`, preserva `android_candidate` e só remove branches
  com prova de merge em `origin/<main_branch>` — detalhes em `scripts/sk_sweep.py` e
  `references/doctor.md`). Em `queue.on_done =
  post_merge_docs_branch`, a limpeza também executa `sk_done.sync-docs` (abaixo).

## Perfil `android_candidate`

Fluxo: brief → `open` → implementação → higiene → `sync-main`/`publish`/`pr` (corpo
provisório) → rodada 1 ‖ revisão final identificada ‖ `test-gate` no mesmo SHA → triagem
única → correção única e nova revisão final/test-gate → (fundação) `design-review` → QA
(`qa-prepare`/`qa-green`) → corpo final (`pr --update-body`) → `merge` → limpeza de
caches preservando worktree/branch; integração concorrente via `integration-*`.

### Abertura, brief e configuração Android

- `delivery.android.each_sha` é obrigatório (vazio → `sk_unit.py open` sai 2 citando a
  chave). `prepare_worktree` **não** roda bootstrap (o build/compile vem dos comandos do
  pacote).
- Antes do `open`, o brief precisa estar registrado com `sk_unit.py artifacts --brief`:
  `missing_brief`/`brief_missing`/`brief_grande` falham sem criar worktree. O teto é
  `delivery.android.brief_max_tokens` (padrão 25000; estimativa ≈4 caracteres/token); o
  brief acima do teto limpa `brief_path` e exige novo `artifacts --brief`.
- O `open` varre caches Gradle de unidades Android já mescladas, avisa sem bloquear se o
  espaço livre na base de worktrees ficar abaixo de 5 GiB e grava `delivery_profile:
  android_candidate`. Permissões/sandbox/toolchain ficam em `[sandbox]` e na referência do
  runner/harness (S6d); sem toolchain/lock do AVD, pare e reporte.
- Campos de `delivery.android` usados pelo motor: `each_sha` (comandos a cada SHA),
  `candidate` (comandos do SHA candidato, rodados por `test-gate`), `integration`
  (integração concorrente; deve conter todos os comandos de `each_sha` e `candidate`),
  `candidate_timeout_s` (padrão 10800), `build` (opcional), `device` e
  `device_lock_script` (teste instrumentado serializado; sem o script, pare e reporte),
  `brief_max_tokens`, `gradlew_path` (`android/gradlew`), `gradle_stop_timeout_s` (120),
  `integration_branch_prefix` (`codex/integration`), `integration_worktree_pattern`
  (`{unit}-integration-{sha12}`, exige `{unit}` e `{sha12}`) e `qa_checklist` (lista de
  `{item, how}`; aceita `{gate}`/`{device}`).
- `sk_unit.py artifacts` também registra `report`/`review` (último relatório/revisão).
  `sk_unit.py evidence` recusa `android_evidence`: a prova do gate é o log/resultado dos
  comandos de `delivery.android` no `RUN_LOG.md` e as provas em `evidence/`.

### PR e candidato

- `pr` Android resolve a identidade pelo `origin` (`git remote get-url origin`, `gh repo
  view ... --json id,nameWithOwner,url`, PR pela API do host) e exige PR aberto/reuso sem
  ambiguidade (`ambiguous_pr` se houver mais de um PR da branch/base). A criação/reuso
  registra `delivery` e marca `test_gate_required = true` nos eventos `created`/`adopted`
  do PR. `pr --update-body` exige PR já aberto e substitui o corpo (corpo final antes do
  merge; sem commit). `pr --replace-closed --reason "<motivo>"` só vale para PR **fechado
  e não mesclado** registrado: arquiva identidade/motivo em `pr_replacements`, invalida
  evidências, zera o PR registrado e cria/adota o novo PR aberto; PR aberto/mesclado é
  recusado (`pr_replacement`); retomar a criação sem a flag completa o registro.
- `delivery` guarda `candidate {id, identity: {host, repo/base/head, pr, pr_id, branch,
  head_sha, base_ref: <main_branch>, base_sha}, created_at}` e histórico; mudar identidade
  invalida o candidato (novo id). `publish_after`/`pr`/`merge` observam a realidade
  (`observe_delivery`): branch/HEAD/árvore/publicação/PR-HEAD/base precisam bater; main
  avançou ou HEAD local/remoto diverge → invalida (`sync_required`/`editing`). Não use
  `set`/`push` para editar `delivery`, `design_review`, `qa_green_head`, projeções de
  status/PR de candidato ou respostas de `user_test`.
- Commits de fechamento/critérios/docs obedecem à estratégia `queue.on_done`
  (`runbook-execucao.md` §6.3) e entram **antes** da rodada 1/revisão final; depois de
  qualquer commit novo é obrigatório `sync-main` + `publish` + nova revisão final +
  `test-gate` no novo SHA (as evidências do candidato anterior não o aprovam).

### Revisão final identificada (`review-final`)

Tentativa avulsa e identificada, vinculada ao candidato/PR/SHA; não usa `--review-round` e
não herda aprovação de tentativa anterior. Cada tentativa tem id próprio e resultado
imutável com digest SHA-256. As métricas contam em `rounds.review` as revisões finais
concluídas (`status: completed`); as rodadas de correção são as revisões concluídas não
aprovadas seguidas de correção posterior (`correction_round` maior/`correction_of` ou rodada
posterior em `state.reviews`), não o valor cru de `delivery.correction_round` (orçamento que
começa em 1). Rodadas concluídas sem revisor em `queue[i].agents` ganham entrada derivada de
`state.reviews`/`delivery.reviews` + `result_file` — sem transcript, `n/d` com aviso.

- **Revisor nativo:** monte o prompt com `sk_handoff.py render --config
  "$CANONICAL/.skipper.toml" --role final_review --run "$RUN_DIR" --unit <ID>
  --repo "$CANONICAL"` e use o texto completo devolvido pelo subagente:

  ```bash
  python3 "$S/sk_unit.py" review-final --run "$RUN_DIR" --unit <ID> --start
  # guarde review_id e candidate exatamente como devolvidos; lance o revisor somente leitura
  python3 "$S/sk_unit.py" review-final --run "$RUN_DIR" --unit <ID> \
    --native-result --review-id <review_id> --text-file "$RUN_DIR/final-text.md" \
    [--started-at "<ISO>"]
  # a saída traz result_file=$RUN_DIR/evidence/native-final-<review_id>.json
  python3 "$S/sk_unit.py" review-final --run "$RUN_DIR" --unit <ID> \
    --finish <review_id> --result "$RUN_DIR/evidence/native-final-<review_id>.json"
  # ou, numa chamada só, --finish <review_id> --text-file "$RUN_DIR/final-text.md"
  ```

  O `--start` grava o snapshot da worktree (`git_before`) na tentativa. `--native-result`
  valida `## Veredito`/`APROVAR`|`MUDANÇAS NECESSÁRIAS`, lê o estado real da worktree
  (`git` com head/branch/dirty_files), monta `delivery` (`review_id` + `candidate`) e
  registra `verification: {match, method: "native-subagent", model, effort}` com o
  modelo/esforço do papel revisor do perfil; recusa tentativa/candidato inexistente
  (`review_stale`), snapshot ausente (`review_snapshot_missing`) e tentativa já encerrada.
  Worktree alterada/suja gera resultado `failed` e o `--finish` não o aprova.
  `--start` exige run `running`, candidato válido, nenhuma tentativa anterior em
  andamento, e importa uma única vez o contador legado `queue.rounds.review` para
  `delivery.correction_round`. Se há correção pendente da revisão final anterior
  (`needs_correction`), exige triagem registrada e SHA novo, e `--correction-round 2|3`
  conforme o contador (`3` é rodada extra e exige a pergunta dedicada `review_extra`
  respondida via `resume` — `sk_state.py ask-extra-round --run "$RUN_DIR" --unit <ID>
  --round 3` — mais `--author-approved "<resposta literal gravada>"`, D7; sem a pergunta
  ou com texto diferente, inclusive "continue"/resposta de `resume_confirm`, recusa
  `review_approval_required`/`review_limit`/`review_scope`). `--finish` exige o JSON de
  resultado identificando o
  ticket/candidato exatos: `delivery.review_id`/`candidate`, `status: completed`,
  `verification.match: true`, `git_before` e `git` com `head` igual ao `head_sha` do
  candidato, `branch` igual, `dirty_files: 0`, e `final_text` contendo `## Veredito`
  seguido de `APROVAR` ou `MUDANÇAS NECESSÁRIAS`. Grava cópia imutável em
  `evidence/final-<review_id>.json` com prova `{status, verified, verdict, result_file,
  proof_digest}`; tentativa inválida fica `failed` e não habilita gates; repetir `--finish`
  com bytes diferentes é recusado `review_finished`. `--cancel <review_id> --reason
  "<evidência>"` encerra tentativa presa/incompleta (só `running`); nunca apague registros
  históricos. `--triage <review_id> --findings-file <JSON>` abaixo.
- **Runners oficiais (S6d):** os runners externos aceitam `--final-review` (e
  `--correction-round 2|3 [--author-approved ...]` quando há correção pendente; rodada ≥3
  ou de extensão exige a pergunta dedicada `review_extra` daquela unidade/rodada
  respondida via `resume` e `--author-approved` igual à resposta gravada, D7) e registram
  a tentativa antes de chamar o modelo, conferem SHA/branch/árvore antes/depois, verificam
  o perfil real e importam a prova pelo mesmo contrato de `sk_unit.py`. O registro externo
  usa arquivo próprio `<ID>-<papel>-final-<review_id>.json` em `external-agents/`; a
  tentativa vale para `delivery` só após a prova importada (`sk_unit.py`/runner).
- **Triagem da revisão final:**

  ```bash
  python3 "$S/sk_unit.py" review-final --run "$RUN_DIR" --unit <ID> --triage <review_id> \
    --findings-file "$RUN_DIR/triagem-<review_id>.json" [--paired-round1] \
    [--author-approved "<resposta literal do autor>"]
  ```

  O JSON é lista de objetos `{severity: blocker|major|minor|nit, ref, verdict:
  "aceito"|"rejeitado", motivo}` (todos os achados, não só os aceitos). Rejeitar blocker
  exige `--author-approved` com o texto literal do autor; o árbitro quando exigido pelo
  perfil deve ser citado no motivo. `--paired-round1` é a triagem dos achados da rodada 1
  no mesmo SHA quando a revisão final aprovou (`APROVAR`): com algum aceito, a aprovação
  deixa de habilitar gates (`needs_correction`, fase `changes_required`) e a próxima
  revisão exige SHA novo e correção no orçamento. Sem `--paired-round1`, a triagem exige
  `needs_correction == review_id` (revisão com `MUDANÇAS NECESSÁRIAS`): se houver aceito,
  `needs_correction` permanece e a próxima tentativa exige SHA novo; se **todos**
  rejeitados, a tentativa negativa deixa de bloquear e outra tentativa final pode ser
  feita no mesmo SHA para concluir — a revisão negativa nunca vira `APROVAR` por decreto.
  Triagem já registrada é imutável (`triage_finished`).
- **`test-gate` Android:** `sk_unit.py test-gate --run "$RUN_DIR" --unit <ID>` exige
  `delivery.android.candidate` não vazio, candidato válido e `HEAD` da worktree igual ao
  `head_sha` do candidato (`candidate_stale`); recusa `integration_pending` (use
  `integration-checks`). Executa os comandos de `delivery.android.candidate` com
  `candidate_timeout_s`, grava `evidence/test-gate-<candidate_id>-<attempt>.log`, confere
  que candidato/HEAD não mudaram e grava `{candidate_id, head_sha, passed, exit_code, log,
  digest, verified_at}` em `delivery.test_gate` + histórico `test_gate_attempts`; vermelho
  falha `test_gate_failed` (mas a tentativa fica registrada). O log/digest é conferido de
  novo no merge: log ausente/adulterado → `test_gate_pending`. PR criado pelo fluxo atual
  (`test_gate_required`) só mescla com prova verde no candidato e no mesmo `head_sha`.
- **Orçamento e convergência Android (D18):** no modo padrão `convergence`, a revisão final
  usa `state.reviews["<ID>#final"]` (e `<ID>#final@<integration_id>` quando em
  `merged_pending_validation`, com worktree e histórico isolados). Cada tentativa no ciclo tem
  `cycle_round` próprio (separado do `correction_round` global da entrega); disjuntores
  abertos e tetos (`review_hard_cap`/`review_total_cap`) valem em **qualquer** início,
  inclusive reavaliação no mesmo SHA. O relatório final exige `## Achados (estruturado)` e a
  triagem mapeia para os ids estruturados por `id` ou `ref` normalizado (prefixos
  `rodada 1:`/`final:` aceitos, `test-gate:` e `paired_r1` ganham ids determinísticos,
  idempotente). Com árbitro no perfil, `sk_state.py converge --run "$RUN_DIR" --unit
  "<ID>#final"` libera rodadas `budget+1..hard_cap` sem pergunta por ticket válido no `HEAD`;
  sem ticket/abertura de B1–B4, chame `arbiter_structural` (`--unit "<ID>#final"`) e registre
  com `sk_state.py review-structural-verdict --run "$RUN_DIR" --unit "<ID>#final"`
  (`LOCAL|ESTRUTURAL|AUTOR`). Drift de `HEAD` com disjuntor aberto vai sempre para
  `waiting_user` (`reason: structural`), com ou sem árbitro. Ao atingir `review_hard_cap` ou
  `review_total_cap`, `review-final --start` grava `status = error` (`error.step =
  "review_limit"`, `error.unit = "<ID>#final"` ou `"<ID>#final@<integration_id>"`). Tanto
  `ESTRUTURAL` quanto `review_limit` no `resume --diagnosis-file` abrem novo ciclo na chave
  `#final`/`#final@...` (rodada volta a 1, reiniciando o orçamento do ciclo em `convergence`)
  e registram `correction_extensions` via `grant_extension(..., force=True)` no delivery alvo
  (externo ou `integration.validation`) para auditoria e compatibilidade.
  Sem árbitro em `convergence`, rodadas extras seguem D7:
  `sk_state.py ask-extra-round --run "$RUN_DIR" --unit "<ID>#final" --round <N>` (perguntas
  legadas sob `<ID>` continuam aceitas para `#final`/`#final@...`) e `--author-approved` igual
  à resposta gravada. Em `review_mode = "budget"` a pergunta usa `--unit <ID>`, sem `#final`.
  **Troca `budget` → `convergence` no meio da unidade:** se `#final`/`#final@...` ainda não
  existe, as rodadas já consumidas em `delivery.reviews` entram como `legacy_rounds` do ciclo 1;
  o orçamento e os tetos não reiniciam. Sem achados estruturados anteriores, `converge` responde
  `insufficient_rounds` e a rodada além do orçamento passa por `arbiter_structural` (ou D7 sem
  árbitro). Tentativa iniciada em `budget` é concluída pelo contrato de `budget`
  (`reviews[].review_mode`). Rodadas feitas em `budget` depois de a chave existir (ida e volta
  de modo) não são importadas: não alterne o modo numa unidade em andamento. O contador de correção da entrega continua sendo
  `delivery.correction_round`; `rounds.review` é apresentação/legado importado uma vez. A
  rodada 1 regular em unidade Android usa `sk_state.py review-begin/bind/complete` com chave
  `<ID>`. A revisão final e a rodada 1 no mesmo SHA vão a uma **triagem única** por SHA
  (achado repetido conta uma vez; test-gate vermelho entra como blocker aceito
  `ref: test-gate:<log>`; use `--paired-round1` quando a final aprovou e a rodada 1/gate tem
  achados).

### Gate de desenho Android (perfil com fundação)

Só para unidade Android `foundation` no perfil `android_candidate` (`not_foundation` nos
demais). Exige revisão final `APROVAR` verificada do candidato vigente.

```bash
python3 "$S/sk_unit.py" design-review --run "$RUN_DIR" --unit <ID> --request \
  [--question "<pergunta objetiva ao autor>"]
python3 "$S/sk_unit.py" design-review --run "$RUN_DIR" --unit <ID> \
  --request-id "<ID do pedido apresentado>" --approve "<resposta literal do autor>"
```

O pedido grava `{id, candidate_id, review_id, question, ...}` em `delivery.design_requests`;
apresente ao autor PR/SHA/base, revisão/relatório e a pergunta. A aprovação refere-se ao ID
exato do pedido que ele viu e à revisão do estado (CAS); pedidos iguais são idempotentes,
mudança de candidato/revisão/SHA/PR/branch exige novo pedido/resposta. Aprovação de desenho
nunca substitui QA. O gate é requisito separado do QA e do `test-gate`.

### QA Android (`qa-prepare` / `qa-green`)

- `sk_unit.py qa-prepare --run "$RUN_DIR" --unit <ID> [--checklist-file <json>]` exige PR
  registrado e revisão final vigente; pega `delivery.android.qa_checklist` (resolvendo
  `{gate}`/`{device}`) ou o JSON `[{"item":"...","how":"..."}]`; valida lista não vazia
  com `item`; cria/reutiliza pedido de QA no mesmo candidato/revisão/checklist
  (idempotente) e devolve `request_id`, `android: true`, `queued: false`, `worktree`,
  `branch`, `pr`, `head`, `checklist`. **Não** toca no checkout principal, não roda
  build, não remove worktree e não troca branch. Checklist diferente gera outro pedido.
- A QA usa a PR e a worktree; a worktree é preservada. Resposta do autor:

  ```bash
  python3 "$S/sk_unit.py" qa-green --run "$RUN_DIR" --unit <ID> \
    --request-id "<pedido QA apresentado>" --approve "<verde literal do autor>"
  python3 "$S/sk_unit.py" merge --run "$RUN_DIR" --unit <ID>
  ```

  `qa-green` Android exige `--request-id`/`--approve` não vazios (e, em fundação, o gate de
  desenho aprovado, senão `design_pending`), registra só a aprovação CAS no pedido exato e
  devolve `delivery_phase`, `next_step` (`merge` ou `integration-complete`) — sem commit,
  push, build, switch nem merge. `merge` revalida todas as provas. Nunca altere
  `user_test.awaiting` por `set`; `qa_required` é gravado no primeiro `qa-prepare` e é
  um requisito de merge (mesmo que `user_test.needed` tenha sido configurado antes).

### `merge`, `reconcile` e integração concorrente Android

- `sk_unit.py merge`/`reconcile` em Android: trava compartilhada do repositório
  (`sk_merge_lock`), lê PR/identidade pelo origin e recibo do merge; se o PR já está
  `MERGED`, reconcilia o recibo (exige intenção registrada compatível; sem intenção →
  `merge_untracked`, salvo merge feito fora do motor por ordem do autor:
  `reconcile --author-approved "<literal>"` registra a intenção externa auditável
  `{external, author_approved}` e segue a reconciliação normal do recibo; base/head divergentes → erro; base concorrente →
  `merged_pending_validation`). Antes do merge: `observe_delivery` (candidato atual,
  branch/HEAD/árvore/publicação), `checked_final_review` (revisão final `APROVAR`
  verificada com resultado/prova intactos), `delivery.qa_required` exige QA aprovada
  (`qa_pending`), gate de desenho se fundação (`design_pending`), `test_gate` se exigido
  (`test_gate_pending`), candidato reread sob a trava (`candidate_stale`). Grava intenção
  `delivery.merge` (`begin_merge`), executa `gh pr merge <n> --repo <host>/<repo> --merge
  --match-head-commit <head>`, e relê o recibo (merge commit com exatamente 2 pais, segundo
  pai = head aprovado, na main; base compatível). Falha do `gh` → `not_mergeable`. Base
  concorrente → `integration_pending` (em falha do `merge`, `failed.check:
  "integration_pending"` é emitido por `sk_unit.py`, com `next_step:
  "integration-prepare"`, mantendo `queue.status: merged_pending_validation`). Merge normal: `finish_merged` marca
  `merged`, notifica `unit_done` (regra de notificação) e, em `post_merge_cleanup`,
  executa limpeza Android: preserva worktree e branch local, remove caches Gradle isolados
  e builds das unidades já mescladas (exceto unidade com QA do autor ainda pendente),
  tenta `pull --ff-only` da main se o principal estiver na main limpo (senão aviso/
  `pending`), nunca toca `~/.gradle`/AVD global. `reconcile` segue o mesmo caminho para PR
  pendente/merge perdido; `pending_ci` também existe no standard, não no Android (o
  Android não observa CI por `pending_ci`).
- **Integração concorrente** (`delivery.phase == "merged_pending_validation"`; unidade não
  entregue, bloqueia dependentes e fim do run; `merge` devolve `integration_pending`):
  1. `sk_unit.py integration-prepare --run "$RUN_DIR" --unit <ID>`: cria/registra worktree
     e branch de integração a partir do SHA do merge efetivo (padrão
     `<worktrees_base>/<ID>-integration-<sha12>`, branch
     `<prefix>/<ID>-<sha12>`); idempotente; não adota diretório/branch preexistente
     desconhecido; guarda o candidato de origem e a validação própria
     (`delivery.integration.validation`).
  2. `sk_unit.py integration-checks`: executa `delivery.android.integration` (precisa
     conter `each_sha` + `candidate` ou falha `usage`), grava
     `evidence/integration-<candidate>-<attempt>-<sufixo>.log` e digests; falha mantém
     integração pendente (`integration_checks_failed`); reexecutar depois de uma review
     invalida a review/anterior. Saída devolve `candidate`, `verification`,
     `next_step: review-final`.
  3. Revisão final no worktree/candidato de integração (nativo ou `--final-review`),
     depois novos pedidos/respostas de desenho/QA aplicáveis ao novo candidato pelos
     comandos usuais (`design-review`, `qa-prepare`, `qa-green`).
  4. `sk_unit.py integration-complete`: exige checks/review/gate de desenho/QA válidos no
     candidato de integração; marca `delivery.phase = merged`, `merge.status = confirmed`
     com recibo original, limpa caches/builds e finaliza a unidade (`finish_merged`).
     Reexecutar é seguro; se o phase já é `merged`, delega ao `merge`.
  - **Falha real no commit integrado:** pause com diagnóstico (não altere o commit já
    mesclado, não fabrique prova). Depois de um PR corretivo do mesmo repositório já
    mesclado na main (merge commit de dois pais, head exato, SHA igual ao merge real,
    estritamente descendente do alvo vigente):

    ```bash
    python3 "$S/sk_unit.py" integration-supersede --run "$RUN_DIR" --unit <ID> \
      --integration-id "<id vigente>" --pr <PR corretivo> --sha "<merge commit>" \
      --reason "<diagnóstico e correção>"
    ```

    Arquiva o alvo anterior em `integration_history` (preservando worktree revisões,
    triagens, checks), cria novo alvo e retoma do `integration-prepare`; orçamento de
    correção e triagem pendente são preservados, então achados que exigem correção
    continuam sujeitos às rodadas 2/3; não há 4ª correção.

## Estratégias `queue.on_done` (`sk_done.py`)

`sk_done.py` — verifica/marca a entrega **pela definição do parser** do adaptador (não
inventa escrita): `sk_done.py check --unit <ID> --worktree <WT> [--ref HEAD] [--base
<ref>] [--config <toml>]` e `sk_done.py sync-docs --run "$RUN_DIR" --unit <ID> [--config
<toml>]`.

- **`markdown_before_pr`** — o orquestrador/implementador edita o arquivo-fonte da
  unidade antes do PR (marcadores de critério/estado que o parser entende como
  entregue/done). O motor só **verifica** em `pr_extra_checks` (e você pode rodar
  `sk_done.py check` à mão): a unidade precisa aparecer como entregue no ref (`status`
  `delivered`/`done`/`dropped`/`resolved`/`wont_fix`, `done`/`dropped` booleano ou
  `extra.declared_status == "delivered"` conforme o parser) e o diff entre base e ref
  precisa tocar `source_path` da unidade. Falha `on_done` com `missing` listando tudo.
- **`frontmatter_before_pr`** — idem, e o arquivo da unidade precisa conter as seções
  obrigatórias por `kind` em `[queue.on_done_sections]` (`story`, `task`, `bug`, `spike`,
  `epic` → lista de títulos). Seção é um heading `## <título>` (ou `###`) com corpo não
  vazio; ausência/seção vazia entra em `missing`; mapa vazio para o tipo é `on_done`/
  configuração inválida (`queue.on_done_sections.<tipo>`). Ao editar o frontmatter da
  unidade não duplique campos; a marcação do estado de entrega segue o parser.
- **`post_merge_docs_branch`** — nada é marcado antes do PR. Depois do merge confirmado
  (`queue.on_done = post_merge_docs_branch`), o gancho `post_merge_cleanup` chama
  `sync-docs` automaticamente (ou manualmente com `sk_done.py sync-docs --run ... --unit
  ...`). O `sync-docs`:
  1. exige merge confirmado no estado/PR (`merge_not_confirmed`); marca a unidade
     `implemented`, `documentation_synced = false`;
  2. faz `fetch origin <main>` e usa a main atual (`origin/<main>`; a base do diff
     documental é o `merge-base` entre main e o commit documental);
  3. usa `[branches].docs` como padrão da branch documental (ausente/vazia → `sync_branch`;
     variáveis `{num}`, `{slug}`,
     `{harness}`, `{id}`; branch vazia/`main`/`master` → `sync_branch`); cria worktree
     `<worktrees_base>/<ID>-docs` a partir da main (ou reusa a worktree documental
     registrada em `documentation_sync` se idêntica e limpa; branch/worktree existente
     não registrado → `sync_branch_exists`/`sync_worktree`);
  4. edita o arquivo da unidade na worktree documental: usa
     `[queue.on_done_edit].command` se configurado (tokens shlex com placeholders
     `{unit}`, `{path}`, `{abs_path}`, `{worktree}`, `{status}`; `status` = `delivered`),
     senão chama o `mark_delivered` do parser (`cc_plan` marca `status: "delivered"` no
     frontmatter JSON; `stories_md`/`backlog_dir` podem implementar; ausente → erro);
     valida em seguida `check` no commit documental (`sync_not_delivered` se a unidade não
     ficar entregue);
  5. exige diff documental não vazio e que **todo** caminho tocado caia em
     `[delivery.post_merge].allowed_paths` (prefixos de diretório ou globs; caminho
     fora → `sync_gate` listando `missing`); grava `delivery_evidence {main_sha, pr,
     merged_at, evidence}` e `documentation_sync`;
  6. `[delivery.post_merge].gate`:
     - `review_required` (padrão): para em `status: needs_review` no retorno do
       `sync-docs`, mantendo a unidade `implemented`, `documentation_synced = false` e a
       branch/worktree documentais para revisão/aprovação; o `merge`/`reconcile` devolve
       `needs_review: true`, `documentation_synced: false`;
     - `light_ok`: publica a branch documental (`git push -u origin
       HEAD:refs/heads/<branch>`), cria/reusa PR da branch (`gh pr create --base <main>`;
       título `docs: marca <ID> como entregue`) e mescla pelo modo `delivery.merge`
       (`gh` com `--merge --match-head-commit`; `label` adiciona `merge_label` e devolve
       `status: pending` sem marcar sincronizado). Com `MERGED` no commit documental
       esperado, marca `status: merged`, `documentation_synced = true`, grava
       `documentation_sync` com PR/merge_commit/merged_at, limpa a worktree/branch
       documental e devolve `synced`; `merge_label` aplicado mas ainda não mesclado deixa
       `status: pending`, `documentation_synced: false` e precisa de nova chamada/retomada
       de `sync-docs` quando o PR documental fechar (a reconciliação reconhece a unidade
       já entregue na main com `delivery_evidence` e finaliza `synced`).
  7. Retomada: se o estado tem `delivery_evidence` e a unidade já está entregue na main
     atual, `sync-docs` reconcilia e finaliza (`documentation_synced = true`) limpando a
     worktree/branch documental; falhas gravam `documentation_sync.status = failed` com
     `check`/`detail`/`missing`. Em `post_merge_docs_branch`, `unit_done`/notificação e
     entrega real só valem quando `documentation_synced = true`; dependentes ainda sem
     `documentation_synced` bloqueiam. Não edite `documentation_synced`/`delivery_evidence`
     por `set`/`push`.

## Retomada e reconciliação Android após revisão

A fonte dos gates Android é `delivery`; `queue.status`, `design_review` e `user_test` são
projeções após existir candidato. Não marque entrega nem limpe PR com `set`/`push`: use
`sk_unit.py`. PR fechado sem merge só é substituído com `pr --replace-closed --reason`
(perfil Android); falha real na integração após outro PR corretivo
usa `integration-supersede` com ID/PR/SHA exatos; evidências históricas nunca são
promovidas implicitamente. Na retomada, leia `sk_state.py status` e reconcilie branch,
worktree, PR, candidato, provas e intenção sob lock antes de repetir qualquer comando.
