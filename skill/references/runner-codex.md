# Runner Codex — papéis externos, sandbox e métricas

Leia se algum papel do perfil tem `runner: codex`. Leia junto a referência do harness orquestrador
([`harness-claude.md`](harness-claude.md), [`harness-opencode.md`](harness-opencode.md),
[`harness-dsh.md`](harness-dsh.md), [`harness-antigravity.md`](harness-antigravity.md) ou
[`harness-codex.md`](harness-codex.md)) e a parte comum
[`harness-e-modelos.md`](harness-e-modelos.md). Use `S="$SKIPPER_DIR/scripts"`.

## Papéis aceitos e pré-requisitos

O validador do perfil aceita `runner: codex` em papéis externos cujo modelo não tenha provider:

- Claude Code: qualquer papel menos o orquestrador (`implementer`, `implementer_risk`,
  `implementer_fallback`, `reviewer`, `reviewer_risk`, `arbiter`, `arbiter_risk`); o default do `reviewer_risk` é
  este runner;
- OpenCode: `arbiter` e `arbiter_risk` (alternativa ao runner Claude);
- DSH, Muse e Antigravity: qualquer papel que não seja orquestrador (defaults do DSH:
  `implementer_risk` e `arbiter`; defaults do Antigravity: `implementer_risk` e `arbiter`);
- no próprio harness Codex o runner Codex não é usado (papéis sem runner são nativos).

O modelo vai sem `provider/`: por exemplo `gpt-6.1-sol`, `gpt-6.2-sol`; modelo Claude é recusado
neste runner. O orquestrador nunca roda por ele. Com `--run`, `resolve_profile` lê o papel do
perfil gravado no estado para qualquer harness (Claude Code, OpenCode, DSH, Muse, Antigravity),
revalidando o
perfil e os metadados de família e exigindo `runner: codex` no papel. Com `--run` e `--unit` em
DSH, Muse ou Antigravity, confere também o papel esperado pelo nível da unidade com
`sk_codex_profile.check_unit_role` (independente de `orchestrator_risk`: X_risk só é esperado
quando existe no perfil, senão X continua valendo; `implementer_fallback` é aceito no normal e
recusado no complexo) e recusa com saída 2 um `--role` diferente (ex.: `--role arbiter` em unidade
complexa cujo árbitro é `arbiter_risk`, ou `--role implementer_risk` em unidade normal). Em Claude
Code, Codex e OpenCode essa checagem de nível não é aplicada por este runner.
Pré-requisitos: `codex` no
`PATH` com login feito
(`codex login status`), transcrições em `$CODEX_HOME/sessions` (padrão `$HOME/.codex/sessions`) e,
para papéis de escrita, macOS com `sandbox-exec` (sem ele o implementador Codex não roda). O
consumo sai do plano Codex/ChatGPT do autor e entra no guard como fonte `codex`.

## Probe antes do `init`

Com modelo/esforço confirmados (no papel de escrita, inclua as flags de sandbox Android quando
for o caso):

```bash
# revisor de risco (default do probe é reviewer_risk, somente leitura)
python3 "$S/sk_codex_runner.py" probe --worktree "$WT" --model gpt-6.1-sol --effort xhigh
# árbitro (somente leitura)
python3 "$S/sk_codex_runner.py" probe --worktree "$WT" --role arbiter \
  --model gpt-6.2-sol --effort high
# implementador/de risco: contexto de escrita, dentro do sandbox-exec da skill
python3 "$S/sk_codex_runner.py" probe --worktree "$WT" --role implementer_risk \
  --model gpt-6.2-sol --effort medium
```

`probe` confere `codex --version`, `codex login status`, sandbox (o de escrita é confinado pelo
`sandbox-exec` da skill; sem ele, sai 2), cota (`quota_block` lê o app-server e avalia; bloqueado
devolve `status: quota_paused` e sai `10` sem iniciar modelo), resposta mínima do modelo e
`verification.match` da transcrição real (modelo/esforço em todos os `turn_context`, sandbox
`read-only` nos papéis de leitura ou `danger-full-access` com `approval_policy: never` e diretório
da worktree no implementador). `ok: false` (saída 1) ou uso/perfil inválido (saída 2) é erro de
capacidade/perfil: mostre o check e pergunte ao autor; nunca substitua sozinho. O `probe` pode ser
rodado sem `--run` (com `--model`/`--effort`) ou com `--run "$RUN_DIR" --role <papel>` para usar o
perfil confirmado (nesse caso sem `--model`); `--dry-run` do `run` imprime argv/ambiente/perfil de
sandbox sem iniciar.

## Invocação do `run`

### Implementador e corretor (escrita)

```bash
python3 "$S/sk_codex_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role implementer --prompt-file "$RUN_DIR/prompts/<ID>-coder.md"
# complexo/risco ou fallback:
python3 "$S/sk_codex_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role implementer_risk --prompt-file "$RUN_DIR/prompts/<ID>-coder.md"
# correção/retomada: mesma sessão UUID devolvida pelo runner
python3 "$S/sk_codex_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role implementer_risk --session <UUID> --prompt-file "$RUN_DIR/prompts/<ID>-fixer.md"
```

`--role` aceita `implementer`, `implementer_risk`, `implementer_fallback`, `reviewer`,
`reviewer_risk` (default), `arbiter` e `arbiter_risk`. O prompt vem de arquivo (template de `handoff-templates.md`);
o runner injeta automaticamente o preâmbulo comum
(`sk_preamble.build(config, role, "codex", model)`), seguido de `---` e do prompt. O trailer
`Co-Authored-By:` vem do preâmbulo/adaptador com o modelo real do papel. Unit ID `US-NNN`/`BUG-NNN`;
`--run` usa o perfil confirmado e exige `--unit`; sem `--run`, só o árbitro de pré-voo dispensa
`--unit` e usa `--model`/`--effort`/`--out-dir` explícitos. Em `android`, acrescente ao `run` do
implementador o bloco de toolchain de `handoff-templates.md` §0.2 / `runbook-execucao.md` §3 (o
runner aceita `--allow-ro`, `--allow-rw` e `--env` só em papéis de escrita, inclusive o cache
Gradle isolado irmão da worktree; o cache global `$HOME/.gradle` é recusado); sem toolchain, pare
e reporte.

### Revisor

Sessão nova a cada rodada; `--session` é recusado (`--session` é só do implementador). Antes de
lançar, reserve a rodada com `sk_state.py review-begin --run "$RUN_DIR" --unit <ID>`; o runner
confere a reserva, grava `launched_at` e exige `--review-round`. Com o orçamento default
(`delivery.review_budget=2` e `review_extra_with_author=true`), as rodadas permitidas são 1, 2 e a
extra 3: `--author-approved` é **recusado** nas rodadas dentro do orçamento (1 e 2; `review_scope`,
saída 2), é **obrigatório** com a resposta literal registrada na pergunta dedicada
`review_extra` (`ask-extra-round` + `resume --answer-file`, D7; "continue"/resposta de
`resume_confirm` nunca vale) na rodada extra (`budget + 1`, default 3; sem ela
`review_approval_required`) e não existe rodada 4 (rodada acima de `budget + 1` →
`review_limit`; com `review_extra_with_author=false` não há rodada extra):

```bash
python3 "$S/sk_codex_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role reviewer_risk --review-round 1 --prompt-file "$RUN_DIR/prompts/<ID>-review-r1.md"
python3 "$S/sk_codex_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role reviewer_risk --review-round 3 --author-approved "<texto literal>" \
  --prompt-file "$RUN_DIR/prompts/<ID>-review-r3.md"
```

**Modo `convergence`:** rodada além do orçamento que o `review-begin` já liberou (`released_by_local`
ou `released_by_convergence` na reserva) roda **sem** `--author-approved`, que é recusado nela. Na
revisão final quem decide é o motor (`review-final --start`, chamado pelo runner antes do modelo).
Sem essa liberação, vale a regra acima.

O prompt é o template Reviewer (§2); o runner é somente leitura, recusa worktree suja antes de
iniciar e compara `HEAD`/`git status -uall` antes e depois (mudança → `errors[].type: worktree`).
A revisão final Android (`--final-review`, com `--correction-round 2|3` e `--author-approved`
quando aplicável — rodada ≥3/extensão exige a pergunta dedicada `review_extra` respondida via
`resume`, D7) é um modo separado que dispensa `--review-round`/sessão e importa a prova pelo
mesmo contrato de `sk_unit.py` (`entrega.md`).

### Árbitro

Sessão nova por chamada, somente leitura; `--call` é o rótulo (`[a-z0-9-]{1,32}`; ex.:
`triagem-r1`, `criterios`, `prevoo`), obrigatório no árbitro e exclusivo dele; mesmo rótulo
concluído não roda de novo. Em unidade complexa use `--role arbiter_risk`, que lê o modelo/esforço
desse papel no perfil. `--session`, `--review-round` e `--author-approved` são recusados:

```bash
python3 "$S/sk_codex_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role arbiter --call criterios --prompt-file "$RUN_DIR/prompts/<ID>-arbiter.md"
```

Pré-voo (template §4.3), antes do `init`, sem run e sem unidade, em checkout de leitura (a
`main` é aceita):

```bash
python3 "$S/sk_codex_runner.py" run --worktree "$CANONICAL" --role arbiter --call prevoo \
  --model gpt-6.2-sol --effort high --out-dir <dir> \
  --prompt-file "$RUN_DIR/prompts/prevoo-arbiter.md"
```

Sem `--run` não há registro em `external-agents/` nem estado; a evidência vai para `--out-dir`
(`arbiter-prevoo-<timestamp>.*`). A cota do Codex é checada também nesse modo (`quota_block`), então
bloqueio devolve `status: quota_paused` e sai `10` sem iniciar o modelo; a conferência de perfil e a
recusa de worktree alterada valem igual.

### Saída, entrega, verificação e limites

Limites de execução: `--timeout-minutes` (padrão 180) encerra como `timeout`; `--idle-minutes`
(padrão 30) sem atividade encerra como `stalled`. `--out-dir` grava a evidência fora do run (uso
pré-voo/manual); `--dry-run` imprime argv/ambiente/perfil de sandbox sem iniciar. O `run` aceita
`--role` do perfil com `--run` (e `--unit` obrigatório); sem `--run`, `--model`/`--effort` são
explícitos e só o árbitro de pré-voo dispensa `--unit`. A saída JSON tem a mesma forma da do
runner OpenCode: `status`, `errors`, `session` (UUID do
Codex), `final_text` (texto final do evento `agent_message`), `verification`, `git`, `delivery`,
`result_file`, `quota`, `limit`. Códigos: `0` = `completed` e `verification.match`; `1` =
falha/incompleto/divergência; `2` = uso/perfil inválido; `4` = limite/cota detectado (`status:
failed` e `limit` preenchido no resultado/evidência, inclusive no probe); `10` = cota bloqueada
(`quota_paused`, sem iniciar modelo); `20` = run parado (`run_stopped`). `limit` vem do
classificador comum sobre erros `turn.failed`/`error` e stderr do Codex (mensagem de usage/rate
limit, HTTP 429, `try again at ...` ou campo `resetsAt`), com `provider: codex`, `kind:
quota|rate_limit` e `reset_at` ISO com offset (ou `null` quando o erro não informa horário). Para
implementador, `delivery.complete` exige árvore limpa e
`## Relatório final` como primeira linha não vazia do `final_text` com corpo; senão o status vira
`incomplete`. Também falha a rodada que muda de branch ou reescreve o commit inicial, que sai sem
`turn.completed`/resposta final (`incomplete`) ou cuja transcrição divirja. Corrija/retome com
`--session <UUID>` (mesma sessão); se a sessão morreu, abra nova com o estado real da worktree.

A verificação lê a transcrição do rollout em `$CODEX_HOME/sessions` (`rollout-*-<session>.jsonl`)
e exige origem `codex_exec`, modelo/esforço do perfil em todos os `turn_context`, sandbox
`read-only` (revisor/árbitro) ou `danger-full-access` (implementador), `approval_policy: never` e
`cwd` igual à worktree. Repita com:

```bash
python3 "$S/sk_codex_runner.py" verify --run "$RUN_DIR" --role reviewer_risk \
  --worktree "$WT" --session <UUID>
```

`match: false` é divergência de perfil: pare por § Falha de `harness-e-modelos.md`, sem trocar
modelo nem aceitar o resultado. Para o árbitro use `--role arbiter` ou `--role arbiter_risk`; para implementador, o verify
espera sandbox `danger-full-access`.

## Confinamento e limites

- **Somente leitura (`reviewer`/`reviewer_risk`/`arbiter`/`arbiter_risk`):** `codex exec --json --strict-config
  --ignore-user-config --ignore-rules -m <modelo> -c model_reasoning_effort="<esforço>" -c
  approval_policy="never" -c web_search="disabled" -s read-only -C <WT> -o <last.md> -`, prompt no
  stdin, sem `sandbox-exec` por fora (macOS recusa sandbox aninhado). Sem MCPs, plugins, hooks,
  regras ou credenciais do usuário no argv; ambiente filho só com variáveis seguras + `CODEX_HOME`
  (+ `PWD` na worktree). O sandbox `read-only` do Codex deixa o modelo **ler** qualquer arquivo do
  disco, não só a worktree, e o que ele lê vai à OpenAI; o `git` sob esse sandbox imprime avisos
  de `xcrun` em `/tmp`, sem efeito na leitura. Worktree limpa é obrigatória antes do início; a
  comparação antes/depois falha em qualquer alteração de HEAD/status (`worktree`).
- **Escrita (implementador/corretor):** roda com `--dangerously-bypass-approvals-and-sandbox`
  (sandbox próprio do Codex desligado, pois ele negaria `CoreSimulatorService` e o teste iOS)
  **dentro** do `sandbox-exec` da skill, com o mesmo cercado de arquivos do implementador OpenCode:
  nega `$HOME` e reabre worktree, `.git` comum, Xcode/Simulador/caches e `$CODEX_HOME`; dentro de
  `$CODEX_HOME` a escrita em `config.toml`, `hooks.json`, `AGENTS.md`, `AGENTS.override.md`,
  `keybindings.json`, `rules/`, `skills/`, `plugins/`, `hooks/`, `prompts/`, `automations/`,
  `packages/` e `vendor_imports/` é negada; `XCODE_XCCONFIG_FILE` desliga o sandbox aninhado dos
  macros Swift. Sem `sandbox-exec` não há execução. O push é barrado pelo ambiente do Git
  (`credential.helper` vazio, `pushInsteadOf` para `file:///dev/null/...`, `GIT_SSH_COMMAND=/usr/bin/false`,
  `GIT_TERMINAL_PROMPT=0`), além da checagem de branch/histórico; não há lista de comandos negados
  e a rede fica liberada — um comando deliberado pode contornar a trava de push, então o
  orquestrador confere branch/`git status`/commits antes de publicar. `--allow-rw`, `--allow-ro` e
  `--env` só valem para papéis de escrita; env com nome de segredo é recusada; o cache Android
  isolado da worktree é obrigatório (como no runner OpenCode).
- **Preamble:** os papéis Codex não têm definição de agente em `agents/`; o runner injeta
  `sk_preamble.build(config, role, "codex", model)` no início do prompt (antes do template). Ele lê
  as chaves obrigatórias do adaptador e falha fechado (saída 2) se faltar `docs.stories`,
  `docs.bugs`, `docs.spec`, `verify.build`, `verify.focused`, `commit.lang`,
  `commit.trailer_template` para implementador, ou se o trailer não tiver `{model}`; para revisor,
  avisa a capacidade
  `[harness.codex] reviewer_may_run_tests` (padrão `false`). O preâmbulo também é usado pelo
  `runner-muse.md`; subagente nativo do Codex deve ser montado com `sk_preamble.py show`.

## Registro, evidência e status

Registro compartilhado em `$RUN_DIR/external-agents/`:

- implementador: `external-agents/<ID>.json`, com `runner: codex` (e `session` UUID);
- revisor: `external-agents/<ID>-<role>-r<rodada>.json` (ex.: `-reviewer_risk-r1.json`);
- árbitro: `external-agents/<ID>-<arbiter|arbiter_risk>-<rótulo>.json`; revisão final
  `-<role>-final-<review_id>`.

O registro leva `unit`, `role`, `runner: codex`, `pid`, `status`, `started_at`, `ended_at`, `model`,
`variant` (esforço), `session`, `events`, `result`, `last_event_at`, `verified` e (quando houver)
`dirty_files`/`delivery`/`author_approval`. A evidência em `$RUN_DIR/evidence/` grava o par
`<rótulo>-<timestamp UTC>.{prompt.md,events.jsonl,stderr.log,last.md,result.json}`; no pré-voo
sem run, o mesmo padrão vai para `--out-dir`. `sk_opencode_runner.py status --run "$RUN_DIR"`
lista todos os registros dos runners (inclusive Codex) em `active`/`finished`/`lost`; o mesmo
runner não inicia outro agente do mesmo modo na unidade e não relança call/rótulo concluído.
Implementador bloqueia qualquer outro modo na unidade; modos somente leitura diferentes coexistem.

**Métricas:** `sk_metrics.py collect --run "$RUN_DIR" --unit <ID> --write` lê a transcrição do
Codex (`token_count` deltas acumulados no `rollout-*-<session>.jsonl` em `$CODEX_HOME/sessions`) e,
na falta dela, os eventos do runner com `usage` (`turn.completed`). Grave em `queue[i].agents`
`session` (UUID), `runner: codex`, `role`, `profile_role` quando o papel externo diferir (ex.:
`reviewer_risk`), `model`, `effort`, `started_at`, `ended_at`, `result_file` e `call` no árbitro.
O `verification.transcript` (caminho do rollout) também pode ser guardado na entrada para
desambiguação; sem sessão/rollout o token vira `null` com aviso, nunca zero.

## Cota e falha

O runner chama `sk_quota.check --run "$RUN_DIR"` antes de lançar `run` (com `--run`), e
`quota_block` no `probe`/pré-voo; saída `10` (`quota_paused`) ou `20` (`run_stopped`) não inicia
modelo nem aciona fallback. Saída `4` com `limit`: use o classificador de
[`cotas-e-pausa.md`](cotas-e-pausa.md) § Limite/cota no meio do passo; com `reset_at` dentro do
teto, `sk_state.py wait-limit` grava a espera e o `claim` relança o mesmo passo/papel/modelo/sessão
no reset; sem reset conhecido, segue a regra de capacidade. A pausa do run Codex (heartbeat
pausado + hook `Stop` + `sk_codex_quota.py arm`) e a retomada estão em
[`harness-codex.md`](harness-codex.md) § Cota e pausa; a regra comum de 90% está em
[`cotas-e-pausa.md`](cotas-e-pausa.md). Para o harness Codex, o `--run` do
implementador/revisor usa o perfil do run; para DSH/Muse os mesmos runners externos respeitam a
seleção de papel por unidade e os metadados de família. Falha de capacidade, modelo/esforço
divergente, sandbox ausente ou `verification.match: false` → `waiting_user` (`other`) se não houver
fallback pré-autorizado aplicável (só nível normal, unidade sem `[Opus]`/fundação Android; ver
referência do harness); nunca troca silenciosa.
