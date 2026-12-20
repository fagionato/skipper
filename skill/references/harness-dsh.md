# DSH — perfil, agentes Paseo, heartbeat e cota

Leia se o harness é DSH (DeepSeek Harness via Paseo). A parte comum está em
[`harness-e-modelos.md`](harness-e-modelos.md); o contrato de cota e o plano de pausa DSH estão em
[`cotas-e-pausa.md`](cotas-e-pausa.md). Use `S="$SKIPPER_DIR/scripts"` e `$DSH_SESSION_ID` da
sessão atual.

## Perfil e identificação

O perfil resolved com `sk_profiles.py resolve --harness dsh` vem da tabela global
(`profiles/agents.toml`); não há JSON de perfil específico do DSH consumido pelo motor:

| Papel | Normal | Complexo |
|---|---|---|
| Orquestrador recomendado | `opencode-go/deepseek-v4.1-flash` `max` | `opencode-go/deepseek-v4.1-flash` `max` |
| Implementador/corretor | `muse-ember-1.1` `max` (harness Muse headless) | `gpt-6.2-sol` `medium` (`runner: codex`) |
| Revisor | `opencode-go/deepseek-v4.1-flash` `max` (DSH/Paseo) | `opencode-go/glm-5.3` `high` (DSH/Paseo) |
| Árbitro | `gpt-6.2-sol` `high` (`runner: codex`) | `opencode-go/glm-5.3` `high` (DSH/Paseo) |
| Fallback do implementador | — (não há fallback no DSH) | — |

Regras:

- O perfil DSH é o default de todo run DSH; o autor **confirma ou altera no pré-voo, como nos
  demais harnesses** (`harness-e-modelos.md` § Confirmação do autor no início do run). A
  política de aprovação da sessão DSH/Paseo (inclusive "never ask") vale para ferramentas, não
  para essa pergunta: ela nunca dispensa a confirmação.
- `init --harness dsh` grava `dsh` real (não é mais shim do Codex); a sessão é
  `--orchestrator-session "$DSH_SESSION_ID"`, o perfil vem de `--profile-file` e
  `--model`/`--effort` são os valores efetivos da sessão (`--effort` obrigatório). Não há
  helper de transcrição do orquestrador DSH: confira modelo/esforço efetivo no
  runtime/Paseo da sessão e rode `sk_profiles.py check-orchestrator --harness dsh --model
  "<modelo efetivo>" --effort "<esforço efetivo>" [--queue-has-complexo] --repo
  "$CANONICAL"` (D2: tabela é o recomendado, aviso nunca recusa). Em toda invocação manual
  existente (`continuar`), detecte o modelo/esforço efetivo e chame `sk_state.py
  orchestrator --run "$RUN_DIR" --harness dsh --session "$DSH_SESSION_ID" --model
  "<modelo efetivo>" --effort "<esforço efetivo>"` antes de `confirm-resume` (D5/D6).
- **Seleção por unidade (D1):** use `sk_codex_profile.py roles --run "$RUN_DIR" --unit <ID>`; o
  helper aceita perfil DSH e devolve `implementation_role`, `review_role`, `arbiter_role` e as
  specs selecionadas. Unidade complexa (`risco alto`, `[Opus]` ou fundação Android) usa
  `implementer_risk` (Sol `medium` pelo runner Codex), `reviewer_risk` (GLM `high`) e
  `arbiter_risk` (GLM `high`); normal usa `implementer` (Muse `max`), `reviewer` (DeepSeek `max`) e
  `arbiter` (Sol `high` pelo runner Codex). A tabela **não** tem fallback no DSH: falha de capacidade,
  modelo/esforço divergente ou ferramenta indisponível → `waiting_user` (`other`) com o
  diagnóstico e a evidência, sem troca silenciosa. Fila mista que peça orquestradores diferentes:
  ver `harness-e-modelos.md` § Orquestrador único do run.
- Overrides `[agents.dsh.<normal|complexo>.<papel>]` valem como nos demais harnesses (ver
  `harness-e-modelos.md`); o validador aceita `runner: codex`, `runner: opencode` e `runner: dsh`
  (este último com modelo `provider/model` do DSH e esforço válido; ver
  [`runner-dsh.md`](runner-dsh.md)) em papéis que não sejam orquestrador, mas **não** aceita
  `runner: muse` no DSH (o runner Muse é só dos harnesses Codex e Claude Code). O implementador
  Muse normal é lançado direto no harness headless, não pelo
  `sk_muse_runner.py` (que exige `runner: muse` no Codex ou no Claude Code e esforço `high`/`max`).

### Probes antes do `init`

Rode um probe por combinação externa realmente usada pela fila, sem criar run:

```bash
# Codex implementador de risco: Sol medium (probe do runner codex, com contexto de escrita)
python3 "$S/sk_codex_runner.py" probe --worktree "$CANONICAL" \
  --role implementer_risk --model gpt-6.2-sol --effort medium
# Codex árbitro: Sol high (somente leitura)
python3 "$S/sk_codex_runner.py" probe --worktree "$CANONICAL" \
  --role arbiter --model gpt-6.2-sol --effort high
# Muse implementador normal: Ember max em execução headless mínima no workspace
muse exec --model muse-ember-1.1 --reasoning-effort max --approval-mode never \
  --workspace "$CANONICAL" --prompt-file <probe.md> --json \
  --session-id "$(uuidgen | tr '[:upper:]' '[:lower:]')" --max-model-steps 8 \
  > /tmp/skipper-muse-probe.jsonl
```

Para os papéis nativos DSH/Paseo (revisor, revisor de risco, árbitro de risco), crie um agente
Paseo de contexto frio no workspace da worktree com o modelo/esforço do papel em modo plano e
acesso somente leitura e peça uma resposta curta de probe; guarde o `agentId` e confira
`paseo inspect <agent-id> --json` (modelo, esforço/thinking, modo e diretório). `ok: false`,
modelo/esforço indisponível ou perfil divergente → pergunte ao autor antes do `init`; nunca
substitua em silêncio.

## Lançamento dos agentes

### Implementador normal: Muse headless (escrita)

O Muse é executado pelo harness headless, fora do plugin Paseo de chat (o plugin cancela turnos que
usam ferramentas). Monte o prompt do template Coder/Fixer (com o preâmbulo de
`sk_preamble.py show --config "$CANONICAL/.skipper.toml" --role implementer --harness dsh --model
"$modelo"` já que o harness não tem definição própria de agente) num arquivo fora do repositório:

```bash
WT="<worktree da unidade>"
UNIT="<ID>"
SESSION="$(uuidgen | tr '[:upper:]' '[:lower:]')"
muse exec --model muse-ember-1.1 --reasoning-effort max --approval-mode never \
  --workspace "$WT" --prompt-file "$RUN_DIR/prompts/$UNIT-coder.md" --json \
  --session-id "$SESSION" --max-model-steps 100 \
  > "$RUN_DIR/evidence/muse-$UNIT-events.jsonl" \
  2> "$RUN_DIR/evidence/muse-$UNIT-stderr.log"
```

- Rode em primeiro plano (ou em segundo plano supervisionado) e aguarde o processo terminar por
  evento (`sk_wait.py --run "$RUN_DIR" --pid <PID>` — primeiro plano no DSH; ver abaixo); não
  inicie outro implementador na mesma worktree.
- **Sandbox:** o default do Muse é o sandbox interno ativo com `--approval-mode never`; não passe
  `--yolo`, `--trust-workspace` nem `--disable-sandbox` por conta própria. Desligar o sandbox só
  com autorização explícita do autor registrada no `RUN_LOG.md` (por exemplo quando o toolchain
  Android negar loopback/socket com `approval-mode never`); mesmo autorizado, o prompt proíbe
  tocar no checkout principal, em outras worktrees e branches alheias, e o orquestrador confere
  branch/`git status`/commits/diff antes de publicar. Nunca aponte o Muse para a `main` ou para
  worktree de outro escopo.
- Capture o texto final do evento de conclusão (`run.terminal.completed`), confira árvore limpa,
  commits e o cabeçalho `## Relatório final` com corpo; caso contrário trate como entrega
  incompleta e abra sessão nova do mesmo papel com o estado real da worktree (o Muse headless não
  retoma por `--session`). Correções usam nova execução do mesmo papel com o template Fixer e os
  achados aceitos.
- Verifique a sessão com `muse export --session "$SESSION" --out <arquivo>`: modelo observado
  `muse-ember-1.1`, sessão esperada e todos os workspaces iguais à worktree; o esforço principal é
  provado pelo argv validado (`--reasoning-effort max`) — o `high` de campos de goal-reminder não
  é prova do implementador. Registre `queue[i].agents` com `role: coder`, `runner: muse`,
  `session: "$SESSION"`, `model`, `effort`, `started_at`, `ended_at`, `result_file`; com o UUID
  gravado as métricas resolvem direto o `session.jsonl` do Muse; sem UUID elas usam o fim do agente
  para atribuir a sessão.
- O Muse não faz push: o orquestrador publica a branch com `sk_unit.py publish`.

### Implementador de risco (complexo): runner Codex (escrita)

Use o runner oficial, que impõe o `sandbox-exec` da skill e confere a transcrição:

```bash
python3 "$S/sk_codex_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role implementer_risk --prompt-file "$RUN_DIR/prompts/$UNIT-coder.md"
# correção: mesma sessão UUID devolvida pelo runner
python3 "$S/sk_codex_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role implementer_risk --session <UUID> --prompt-file "$RUN_DIR/prompts/$UNIT-fixer.md"
```

O runner injeta o preâmbulo comum automaticamente. Em `android`, acrescente ao `run` do
implementador o bloco de toolchain de `handoff-templates.md` §0.2 /
`runbook-execucao.md` §3; sem toolchain, pare e reporte.
Detalhes de sandbox, flags e entrega em [`runner-codex.md`](runner-codex.md).

### Revisores e árbitros

- **Papel com `runner: codex` (default: `arbiter` normal) ou `runner: opencode` por override:**
  lance pelo runner do papel conforme [`runner-codex.md`](runner-codex.md)/[`runner-opencode.md`](runner-opencode.md).
  O árbitro Sol normal usa:

  ```bash
  python3 "$S/sk_codex_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
    --role arbiter --call criterios --prompt-file "$RUN_DIR/prompts/$UNIT-arbiter.md"
  ```

  Use rótulo novo por consulta (`triagem-r1`, `criterios`, `criterios-2`, `prevoo`), nova sessão a
  cada chamada; rótulo já concluído não relança. O revisor externo tem rodada reservada
  (`sk_state.py review-begin`) e `--review-round`; a 3ª/extra exige pergunta dedicada
  `review_extra` respondida via `resume` e `--author-approved` igual à resposta gravada (D7).
- **Papéis DSH/Paseo sem runner (default: `reviewer`, `reviewer_risk`, `arbiter_risk`):** crie um
  workspace Paseo local apontando para a worktree e um agente novo por rodada/chamada via Paseo
  (`create_workspace`/`create_agent` no MCP ou equivalente), sem herdar sessão de outro papel:
  provider `deepseek-harness-native`, `model` do perfil, `thinkingOptionId` igual ao esforço do
  perfil, `mode: "plan"` e `features: {permission: "read-only", preset: "minimal"}`. O prompt é o
  template do papel (`handoff-templates.md` §2/§4) com o caminho absoluto da worktree e o preâmbulo
  de `sk_preamble.py show --config "$CANONICAL/.skipper.toml" --role "<reviewer|arbiter>" --harness
  dsh --model "<modelo>"`. Grave a última resposta e audite com:

  ```bash
  paseo logs "$AGENT_ID" --json --filter text --tail 1 | jq -r '.items[-1].text' \
    > "$RUN_DIR/evidence/$UNIT-$ROLE-r$ROUND.md"
  paseo inspect "$AGENT_ID" --json
  ```

  Confira `Model`, `Thinking`, `Mode` e `Cwd` iguais ao papel/worktree; confira que a worktree
  ficou inalterada (`git -C "$WT" status --short` e `HEAD` iguais antes/depois). Qualquer alteração
  na worktree ou perfil divergente invalida o resultado: pare por § Falha de
  `harness-e-modelos.md` (`waiting_user`), nunca aceite o parecer. O revisor GLM de risco também é
  o árbitro de risco nas unidades implementadas pelo Sol; a separação de família é intencional e
  vale mesmo com sessões independentes. Correções voltam ao implementador, nunca ao revisor.
- **Espera por evento:** agente Paseo termina via notificação (`notifyOnFinish`) ou é aguardado em
  primeiro plano por `sk_wait.py`; processos locais usam `--pid`:

  ```bash
  python3 "$S/sk_wait.py" --run "$RUN_DIR" --paseo-agent <agent-id> [--timeout 540] [--interval 5]
  python3 "$S/sk_wait.py" --run "$RUN_DIR" --pid <PID> [--timeout 540] [--interval 5]
  ```

  Saída `0` = algum alvo terminou (veja `finished`/`running`); `3` = teto da chamada, chame de
  novo; `20` = run deixou de estar `running`; `2` = uso/ambiente (inclui `paseo` indisponível após
  tolerância). O heartbeat de 30 min abaixo é só rede de segurança contra queda da conversa.

## Heartbeat Paseo, retomada e pausa

### Heartbeat e retomada

Entre etapas não espere o heartbeat: use a espera por evento acima. Após o `init`, crie o heartbeat
do Paseo para a mesma conversa/sessão, com cron e timezone explícitos, e registre no estado:

```bash
paseo heartbeat create --cron '7,37 * * * *' --timezone "<IANA>" \
  --name "skipper <run-id>" "<prompt de retomada>"
python3 "$S/sk_state.py" arm --run "$RUN_DIR" --automation-id <heartbeat-id> \
  --session "$DSH_SESSION_ID" --heartbeat-cron '7,37 * * * *' --timezone "<IANA>"
```

A cadência normal é `7,37 * * * *` (a cada 30 min, fora de `:00`/`:30`, para não concentrar
disparos pagos na virada). `arm` valida o cron de 5 campos e a timezone IANA, copia os scripts para
`$RUN_DIR/runtime/` e grava `recovery` com `mode: heartbeat`, `automation_id`, `session`,
`heartbeat_cron` e `timezone` (use sempre a mesma timezone em `arm`, `sk_quota.py check --timezone`
e `paseo heartbeat update`; o plano DSH tem fallback `America/Sao_Paulo`). O prompt do heartbeat
deve ler o ID em `state.recovery.automation_id`, rodar primeiro
`"$RUN_DIR/runtime/sk_state.py" claim --run "$RUN_DIR" --automation-id <id> --quota-only`, tratar
`stop`/`skip` (`skip` com motivo `quota` → seção de pausa abaixo), reconciliar agentes Paseo
ativos (`paseo inspect`/logs) sem duplicar trabalho, rodar o `claim` completo sem `--quota-only` e,
em `continue`, recarregar a skill, conferir a seleção de papéis e o `CONTEXTO.md`, fazer a
reconciliação e retomar do checkpoint. Se a resposta trouxer `dsh_restore`, aplique o comando de
restauração antes de reativar a cadência normal. Nunca responda perguntas do autor em nome dele.

O contrato de `claim` em DSH (status/modo/ID, heartbeat recente, cooldown, limite de tentativas e
`watchdog_timeout`) é o comum de [`state-e-retomada.md`](state-e-retomada.md) § `arm`, `claim` e
retomada automática; o delta DSH — skip barato antes de `wake_at` sem leitura nova, `dsh_restore`
ao liberar depois de `wake_at`, limpeza de `quota_pause`/`restore_pending`/`quota.dsh_pause` e
`--quota-only` sem reservar tentativa — está em [`cotas-e-pausa.md`](cotas-e-pausa.md) § DSH.
Pausa expressa do autor (`"pausa o run"`): `paseo heartbeat delete <id>` e `sk_state.py disarm
--run "$RUN_DIR" --reason "<pedido literal>"`; waiting_user/conclusão/abandono: apague o
heartbeat (`paseo heartbeat delete <id>`) e registre no log; ao retomar de `waiting_user`, crie um
heartbeat novo (o antigo já não existe), rearme com `arm` e continue. Nunca edite outros heartbeats
nem crie duplicata do mesmo run.

### Pausa por cota (sem turnos de modelo)

A regra comum (`> 90%`, leitura indisponível segue com aviso, amostra 300 s) está em
[`cotas-e-pausa.md`](cotas-e-pausa.md). No DSH as fontes vêm do perfil: `opencode` (janela
curta/semanal via `opencode api get`, inferida de modelos `opencode-go/...` ou `runner: opencode`),
`muse` (via `muse usage --json`, inferida de modelo `muse-*`/`provider`/`runtime`) e `codex` (papéis
com `runner: codex`). Com `orchestrator.harness == "dsh"` e cota pausada, `sk_quota.py check --run
"$RUN_DIR" [--timezone "<IANA>"]` computa e persiste `quota.dsh_pause` e
`recovery.quota_pause` (schema completo em `cotas-e-pausa.md` § DSH): o plano usa **um disparo
único** no minuto de `wake_at` (cron de 5 campos DST-safe em timezone IANA; `update_command` é
`paseo heartbeat update <id> --cron '<cron_once>' --timezone '<tz>'`) e guarda `restore_cron` e
`restore_command` para voltar à cadência normal (`recovery.heartbeat_cron`, default
`7,37 * * * *`). O helper de cota (`sk_quota.py`) não chama `paseo`; o orquestrador aplica os comandos.
Quando a leitura do provider não estiver disponível, use `paseo usage` como leitura auxiliar e
continue com aviso explícito, nunca como se a cota fosse 0%.

Passos ao receber saída `10` de `check` (ou `skip/quota` de `claim`):

1. Feche o passo atômico (commit/push do que estiver pronto), registre o checkpoint no
   `RUN_LOG.md` (`sk_state.py log --run "$RUN_DIR" --tag quota "<checkpoint>"`) e avise o autor:
   janelas bloqueadas, percentual e `wake_at`/horário local do despertar. Não inicie inferência
   nem outro agente.
2. **Pause o heartbeat na cadência de um disparo único:** execute o `update_command` devolvido em
   `dsh_pause` (equivale a `paseo heartbeat update <heartbeat_id> --cron '<cron_once>' --timezone
   '<timezone>'`). Assim o heartbeat não desperta a cada 30 min durante a pausa (cada despertar
   seria um turno pago). Não apague o heartbeat: o `arm`/`claim` precisam do ID para restaurar.
3. Ligue a espera local em segundo plano na própria sessão e encerre o turno:

   ```bash
   python3 "$S/sk_quota.py" sleep --run "$RUN_DIR"
   ```

   `sleep` dorme lendo só o `state.json` local, sem rede, sem consultar cota e sem modelo; grava
   `quota.wait` e sai `0` (`wake`) ou `20` (`stop`). A saída do processo em segundo plano deve
   acordar a conversa quando liberar; o heartbeat de disparo único em `wake_at` é a rede de
   segurança externa.
4. No próximo turno (sleep acordou ou o heartbeat de `wake_at` disparou): se `sleep` saiu `20`,
   pare e preserve o motivo. Se saiu `0`, rode `sk_quota.py check --run "$RUN_DIR"` de novo (nunca
   reuse captura antiga). Se ainda bloqueado, o plano pode ter mudado (`wake_at` recalculado pelo
   backoff 15/30/60 min ou reset novo): aplique de novo o `update_command` atualizado e repita o
   passo 3. Se liberado, o `check` traz `dsh_restore`; o `claim` (inclusive `--quota-only`) também
   devolve `dsh_restore` ao liberar e limpa as pendências. Aplique o comando de restauração
   (`paseo heartbeat update <heartbeat_id> --cron '<restore_cron>' --timezone '<tz>'`), confira
   heartbeat ativo, faça a reconciliação e continue do checkpoint. A pausa por cota não consome
   tentativa de retomada; conclusão/abandono/`waiting_user`/pausa expressa prevalecem e encerram o
   fluxo de restauração.

Não use `--timezone` divergente entre `arm`, `check` e `paseo heartbeat update`; o despertar e o
`restore_cron` precisam nascer na mesma timezone IANA registrada no estado (`recovery.timezone`).
Se a leitura de cota estiver indisponível, o guard sai `0` com aviso: informe a degradação, não
declare 0% e não pule a pausa quando outra fonte conhecida estiver bloqueada.

### Métricas no DSH

As métricas dos papéis lançados pelo runner Codex vêm do rollout do Codex (`token_count` em
`$CODEX_HOME/sessions`). O DSH identifica a sessão como `session-<uuid>` no `sessionId` dos eventos
`dsh --json` e em `queue[i].agents[].session`; o helper `sk_metrics.py collect` reconhece esse
formato e soma o consumo de **todas as execuções da mesma sessão** (implementação e correções,
todos os arquivos de `<RUN_DIR>/evidence/*.jsonl` com aquele `sessionId`/`id` no evento
`session`, lendo `status`/`step_end` + `usage`; cada arquivo é uma execução independente, com
dedupe só dentro do arquivo — turnos reiniciando em 1 não se perdem e o cabeçalho é procurado no
arquivo inteiro). Sem
evidência no run, cai no log da sessão em
`$DSH_HOME/sessions/--<cwd>--/session-<uuid>/session.v4.jsonl.zstd` (`assistant/message usage`,
`zstd -dc`; sem o binário, `n/d`). Agentes antigos sem `session` continuam atribuídos pelo fim
(`started_at`/`ended_at`/`result_file`) à sessão `.zstd` mais próxima da worktree, sem repetir
arquivo; duas sessões equidistantes ou log ausente viram `tokens: null` com aviso (nunca
estimativa). Registre `runner: "dsh"` (ou `runner: "dsh headless"`/`runner: "codex"` conforme o
lançamento), `session`, `model`, `effort`, `started_at`, `ended_at` e `result_file` em
`queue[i].agents`. O Muse headless normal resolvido por UUID no estado usa `session.jsonl` do
Muse; sem UUID cai na atribuição por fim da worktree.
