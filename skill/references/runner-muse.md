# Runner Muse — papéis externos do Codex e do Claude Code

Leia se o perfil do run Codex traz `runner: muse` em algum papel externo. No **Claude Code**, leia
também [`harness-claude.md`](harness-claude.md); no Codex, [`harness-codex.md`](harness-codex.md).
A parte comum está em [`harness-e-modelos.md`](harness-e-modelos.md).
Use `S="$SKIPPER_DIR/scripts"`.

## Papéis aceitos e pré-requisitos

O runner Muse é **opcional e opt-in**: nenhum default da tabela muda. Só vale quando a spec do
papel no perfil confirmado tem `runner: muse`:

- no harness **Codex**, nos papéis externos que o OpenCode pode assumir nesse harness:
  - `implementer` e `reviewer_risk` sempre;
  - `implementer_risk` e `reviewer` quando o perfil tem `orchestrator_risk` (perfil por risco);
- no harness **Claude Code**, em qualquer papel externo: `implementer`, `implementer_risk`,
  `reviewer` e `reviewer_risk`. Para o revisor `muse-ember-1.1` `max` num run Claude Code, use o
  override do adaptador (o default da tabela não muda):

  ```toml
  [agents.claude.normal.reviewer]
  model = "muse-ember-1.1"
  effort = "max"
  runner = "muse"
  ```

O modelo é fixo no comando headless validado (`model = "muse-ember-1.1"`) e o esforço aceita
`effort = "high"` ou `"max"` — os dois tiers confirmados pelo catálogo/probe do Muse em
`docs/probes/muse.md`; `max` costuma ser o pedido do revisor, `high` o default sem `--effort`
explícito. A regra de família continua valendo (revisor e implementador não podem ser ambos da
família `muse`). O `init`/`validate_profile` recusa `runner: muse` em orquestrador, em árbitro, em
outro harness (OpenCode/DSH/Muse) ou com modelo/esforço fora desses valores, citando a chave; o
runner também recusa run cujo harness não seja Codex/Claude Code, papel sem `runner: muse` ou
modelo/esforço inválido. O default DSH usa o Muse headless fora deste runner (ver
`harness-dsh.md`).

Pré-requisitos: `muse` no `PATH` e o store de sessões gravável — `--session-id` exige gravar a
sessão em `$MUSE_HOME/sessions` (padrão `$HOME/.local/share/muse/sessions`); com o store
somente leitura o `muse exec` falha antes de responder. O runner repassa `MUSE_HOME` ao filho
quando definido, para que a conferência e as métricas leiam o mesmo store. O sandbox interno do
Muse fica sempre ativo.

## Probe antes do `init`

Com o papel/modelo confirmados, rode um probe por combinação externa Muse usada pela fila (o
`probe` sem `--run` exige `--model`; o esforço implícito é `high`, ou `--effort high`/`--effort
max` quando o papel usa `max`):

```bash
python3 "$S/sk_muse_runner.py" probe --worktree "$WT" --model muse-ember-1.1 \
  --role implementer
# revisor com esforço max antes do init:
python3 "$S/sk_muse_runner.py" probe --worktree "$WT" --model muse-ember-1.1 \
  --effort max --role reviewer
# ou com o perfil do run já criado (lê modelo/esforço do papel no state.profile):
python3 "$S/sk_muse_runner.py" probe --run "$RUN_DIR" --worktree "$WT" --role reviewer
```

`probe` confere `muse --version`, o sandbox interno ativo (o argv não leva flag de desligamento),
resposta mínima do modelo e `verification.match` da exportação real da sessão. `ok: false` ou saída
2 é erro de capacidade/perfil: mostre o check que falhou e pergunte ao autor se corrige, troca o
papel/modelo ou volta ao default OpenCode/nativo — não substitua sozinho. O `probe` pode usar
`--max-steps` para limitar a sonda; `--dry-run` do `run` mostra o argv/ambiente sem iniciar.

## Invocação do `run`

O runner executa `muse exec` em modo headless, com o argv validado e exatamente nesta ordem:

```text
muse exec --model muse-ember-1.1 --reasoning-effort <high|max> --approval-mode never \
  --workspace <worktree> --prompt-file <prompt.md> --json \
  --session-id <UUID> --max-model-steps <N>
```

`--reasoning-effort` recebe o `effort` do papel no perfil (`high` ou `max`). Para revisor (somente
leitura) acrescenta `--disable-write --disable-shell`. O runner nunca passa `--yolo`,
`--disable-sandbox`, `--disable-approval` nem `--trust-workspace`; o sandbox interno do Muse é o
default e é conferido no probe/resultado.

### Implementador e corretor (papéis externos do Codex e do Claude Code)

```bash
python3 "$S/sk_muse_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role implementer --prompt-file "$RUN_DIR/prompts/<ID>-coder.md"
# implementer_risk em perfil por risco:
python3 "$S/sk_muse_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role implementer_risk --prompt-file "$RUN_DIR/prompts/<ID>-coder.md"
```

O prompt vem do template Coder/Fixer (§1/§3) em arquivo; o runner injeta o preâmbulo comum
(`sk_preamble.build(config, role, "muse", model)`) antes do separador `---` e do prompt, como o
runner Codex, e falha fechado (saída 2) se faltar chave obrigatória do adaptador. O trailer
`Co-Authored-By:` obedece `[commit].trailer_template` com o modelo real (`muse-ember-1.1`).
`--unit` aceita `US-NNN`/`BUG-NNN`; worktree em branch de escopo e limpa é obrigatória para o
revisor; `--run` usa `state.profile` via `sk_profiles.state_role_spec` (Codex ou Claude Code) e
exige o papel compatível com a unidade (em perfil Codex, `sk_codex_profile.check_unit_role`
compara o papel pedido com o nível: X_risk só quando existe no perfil, senão X). Sem `--run` o `run` só atende com `--out-dir` e `--model`/`--effort`
explícitos (`muse-ember-1.1`, com `high`/`max`; default `high`).

**Entrega:** só vale `status: completed` com árvore limpa e `## Relatório final` como primeira linha
não vazia do texto final com corpo (mesma regra do runner OpenCode). Sem uma das duas o status é
`incomplete`; correção/retomada usa **sessão nova do mesmo papel** com o template Fixer e o estado
real da worktree — o runner Muse não tem `--session`, não retoma sessão. Nunca abra review nem
publique antes de `completed`; a publicação é do orquestrador. Registre em `queue[i].agents`
`session` (UUID fixado pelo runner), `role` (`implementer`/`implementer_risk`), `runner: muse`,
`model`, `effort`, `started_at`, `ended_at`, `result_file`; nas rodadas `review_round` também.

### Revisor

Sessão nova por rodada; `--review-round` é obrigatório no revisor e recusado no implementador;
`--session` não existe neste runner. Antes de lançar, reserve a rodada com
`sk_state.py review-begin --run "$RUN_DIR" --unit <ID>` (o runner confere a reserva, grava
`launched_at` e usa o orçamento do adaptador). Com o orçamento default (`delivery.review_budget=2`
e `review_extra_with_author=true`), as rodadas permitidas são 1, 2 e a extra 3: `--author-approved`
é **recusado** nas rodadas dentro do orçamento (1 e 2; `review_scope`, saída 2), é **obrigatório**
com a resposta literal registrada na pergunta dedicada `review_extra` (`ask-extra-round` +
`resume --answer-file`, D7; "continue"/resposta de `resume_confirm` nunca vale) na rodada extra
(`budget + 1`, default 3; sem ela `review_approval_required`) e não existe rodada 4 (rodada acima de
`budget + 1` → `review_limit`; com `review_extra_with_author=false` não há rodada extra):

```bash
python3 "$S/sk_muse_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role reviewer --review-round 1 --prompt-file "$RUN_DIR/prompts/<ID>-review-r1.md"
```

**Modo `convergence`:** rodada além do orçamento que o `review-begin` já liberou (`released_by_local`
ou `released_by_convergence` na reserva) roda **sem** `--author-approved`, que é recusado nela.
Sem essa liberação, vale a regra acima.

No Claude Code e no Codex, lance o revisor em **segundo plano** (`run_in_background: true` no Bash)
e guarde o PID; não faça polling. Aguarde o fim por evento com `sk_wait.py`, também em segundo
plano (saída `0` = terminou; `3` = teto de 540 s sem término, chame de novo; `20` = run deixou de
estar `running`; `2` = uso/ambiente):

```bash
python3 "$S/sk_wait.py" --run "$RUN_DIR" --pid <PID> --timeout 540 --interval 5
```

Conferido o término, leia o `result_file`/registro e só então reconcilie a rodada. O sandbox/acesso
é somente leitura (`--disable-write --disable-shell`), o prompt é o template Reviewer (§2) com o
preâmbulo de revisor; a worktree é conferida antes/depois e qualquer alteração durante a revisão
vira `failed` (`errors[].type: worktree`). Este runner só faz rodada de revisor; não expõe
`--final-review` (a revisão final Android usa outro caminho do perfil).

### Saída e verificação

A saída JSON traz `status` (`completed`/`incomplete`/`failed`/`timeout`/`stalled`/`interrupted`),
`errors`, `session` (UUID), `final_text`, `verification`, `git`, `delivery`, `result_file`,
`max_steps`, `read_only`, `limit` e `quota` quando houve check. Limites: `--timeout-minutes`
(padrão 180) → `timeout`; `--idle-minutes` (padrão 30) → `stalled`; `--max-steps` (padrão 100,
vira `--max-model-steps`); `--out-dir` guarda evidência fora do run (pré-voo/manual) e `--dry-run`
mostra argv/ambiente sem iniciar o Muse. Códigos: `0` = `completed` e
`verification.match`; `1` = falha/incompleto/divergência; `2` = uso/perfil inválido; `4` =
limite/cota detectado no resultado/eventos de erro (inclusive `run.terminal.completed` falho) ou
stderr (`status: failed` e `limit` preenchido com `provider: muse`; o probe também devolve
`limit` e sai `4`); `10` = cota bloqueada (`quota_paused`, sem iniciar modelo); `20` = run parado
(`run_stopped`).

A verificação exporta a sessão real com `muse export --session <UUID> --out <arquivo>`:
`check_export` exige que a sessão exportada (quando listada) seja a UUID da chamada, o modelo
observado seja só `muse-ember-1.1`, todos os workspaces observados iguais à worktree (NFC/realpath)
e o esforço observado, quando a exportação o expõe, igual ao `effort` efetivo do papel (`high` ou
`max`); a exportação não expõe sempre o esforço principal, então a prova do `--reasoning-effort` é
o argv gravado no resultado (ignore campos de goal-reminder). Repita com:

```bash
python3 "$S/sk_muse_runner.py" verify --run "$RUN_DIR" --role implementer \
  --worktree "$WT" --session <UUID>
```

`match: false` (saída 1) é divergência de perfil: pare por § Falha de
`harness-e-modelos.md`, sem aceitar o resultado nem trocar modelo.

## Registro, evidência, status e métricas

O registro compartilhado fica em `$RUN_DIR/external-agents/`: implementador
`external-agents/<ID>.json`, revisor `external-agents/<ID>-<role>-r<rodada>.json`, com `runner:
muse`, `unit`, `role`, `pid`, `status`, `started_at`, `ended_at`, `model`, `variant` (esforço),
`session`, `events`, `result`, `last_event_at`, `verified`, `dirty_files`, `delivery` e
`author_approval` quando houver. A evidência em `$RUN_DIR/evidence/` grava
`<role>-<ID>[-r<N>]-<timestamp UTC>.{prompt.md,events.jsonl,stderr.log,result.json}`. No pré-voo,
a evidência vai para `--out-dir` sem registro em `external-agents/`.

```bash
python3 "$S/sk_muse_runner.py" status --run "$RUN_DIR"
```

`status` filtra só registros `runner: muse` e agrupa em `active` (PID vivo), `finished` (status
diferente de running) e `lost` (running com PID morto; reconcilie commits/arquivos antes de
relançar; nunca duplique `active`). `sk_opencode_runner.py status --run "$RUN_DIR"` mostra os
quatro runners juntos. Um implementador ativo bloqueia qualquer outro modo na unidade; revisor
duplicado do mesmo modo é recusado; rodada já concluída não é relançada.

**Métricas:** `sk_metrics.py collect --run "$RUN_DIR" --unit <ID> --write` lê o bloco `usage` de
cada chamada no `session.jsonl` em `$MUSE_HOME/sessions/<ano>/<mês>/<dia>/<uuid>/` (o runner grava
a UUID no estado e resolve direto por
`$MUSE_HOME/sessions/*/*/*/<session>/session.jsonl`, sem depender do fim do agente). Grave em
`queue[i].agents` `session` (UUID), `runner: muse`, `role`, `model`, `effort`, `started_at`,
`ended_at`, `result_file` e `review_round`; sem UUID/log a métrica vira `null` com aviso, nunca
estimativa. Em sessões interativas do Muse sem UUID gravado, a atribuição usa o fim do agente
(`started_at`/`ended_at`/`result_file`) e pode ficar ambígua em `n/d`.

## Cota e falha

O runner chama `sk_quota.check --run "$RUN_DIR"` antes do `run` e `sk_quota.collect/evaluate` no
probe/pré-voo; saída `10` (`quota_paused`) ou `20` (`run_stopped`) não inicia o modelo nem aciona
fallback. A fonte `muse` é inferida dos modelos `muse-*`/`runner: muse` e o leitor é
`muse usage --json` (schema 1, `allowance.window`/`weekly`), com fallback para amostra recente e
aviso; regra comum em [`cotas-e-pausa.md`](cotas-e-pausa.md). Limite/cota no meio da chamada
(classificado do resultado/erros/stderr com `provider: muse`) sai `4` com `limit`: com reset
conhecido use `sk_state.py wait-limit` para retomar o mesmo passo/papel/modelo/sessão no reset;
sem reset, aplica-se a regra de capacidade. Falha de capacidade, modelo/esforço
divergente ou `verification.match: false` → `waiting_user` (`other`) com o diagnóstico; o Codex
não tem fallback default e o runner nunca troca o modelo em silêncio.
