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
| Implementador/corretor | `opencode-go/deepseek-v4.1-flash` `max` (`runner: dsh`) | `gemini-helium` `xhigh` (`runner: antigravity`) |
| Revisor | `gemini-helium` `high` (`runner: antigravity`) | `opencode-go/deepseek-v4.1-flash` `max` (`runner: dsh`) |
| Árbitro | `claude-opus-5-5` `medium` (`runner: antigravity`) | `claude-opus-5-5` `medium` (`runner: antigravity`) |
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
  `implementer_risk` (`gemini-helium` `xhigh` pelo runner Antigravity), `reviewer_risk`
  (`opencode-go/deepseek-v4.1-flash` `max` pelo runner DSH) e `arbiter_risk`
  (`claude-opus-5-5` `medium` pelo runner Antigravity); normal usa `implementer` (DeepSeek
  V4.1 Flash `max` pelo runner DSH), `reviewer` (`gemini-helium` `high` pelo runner
  Antigravity) e `arbiter` (`claude-opus-5-5` `medium` pelo runner Antigravity). A tabela
  **não** tem fallback no DSH: falha de capacidade, modelo/esforço divergente ou ferramenta
  indisponível → `waiting_user` (`other`) com o diagnóstico e a evidência, sem troca silenciosa.
  Fila mista que peça orquestradores diferentes: ver `harness-e-modelos.md` § Orquestrador único
  do run.
- Overrides `[agents.dsh.<normal|complexo>.<papel>]` valem como nos demais harnesses (ver
  `harness-e-modelos.md`); o validador aceita os runners externos (`dsh`, `antigravity`, `codex`,
  `opencode` e os demais permitidos por [`runner-*.md`](harness-e-modelos.md)) em papéis que não
  sejam orquestrador. O runner `muse` continua restrito aos harnesses Codex e Claude Code.

### Probes antes do `init`

Rode um probe por combinação externa realmente usada pela fila, sem criar run:

```bash
# Antigravity: Helium/Opus (somente leitura no probe)
python3 "$S/sk_antigravity_runner.py" probe --model gemini-helium --effort high
python3 "$S/sk_antigravity_runner.py" probe --model gemini-helium --effort xhigh
python3 "$S/sk_antigravity_runner.py" probe --model claude-opus-5-5 --effort medium

# DSH headless: DeepSeek V4.1 Flash max (requer overlay --patch do modelo/provider)
python3 "$S/sk_dsh_runner.py" probe --model opencode-go/deepseek-v4.1-flash --effort max \
  --patch "$PATCH"
```

O `PATCH` é um YAML de overlay do `dsh` com `provider/model/reasoningEffort` e a rota do provider.
Exemplo para o default DSH (`opencode-go/deepseek-v4.1-flash` `max`; guarde o arquivo no run, nunca
como caminho fixo no repositório do Skipper):

```yaml
# patches/dsh-deepseek-max.patch.yml
- id: credentials
  disabled: false
- id: authorization
  disabled: false
- id: deepseek-account
  disabled: false
- id: llm-pi-ai
  name: "@deepseek-ai/dsh-llm-pi-ai"
  config:
    providers:
      opencode-go:
        apiKeyEnv: OPENCODE_GO_API_KEY
- id: agent-default-model
  name: "@deepseek-ai/dsh-agent-default-model"
  config:
    provider: opencode-go
    model: deepseek-v4.1-flash
    reasoningEffort: max
```

O overlay reabilita o store de credenciais do DSH no headless; onde a credencial não estiver no
store, exporte `OPENCODE_GO_API_KEY`. `ok: false`, modelo/esforço indisponível ou perfil divergente
→ pergunte ao autor antes do `init`; nunca substitua em silêncio.

## Lançamento dos agentes

Com o perfil default DSH, todos os papéis de unidade usam runner externo — não há papéis nativos
Paseo nem Muse/Codex como default. Os runners não injetam preâmbulo: monte o prompt do template do
papel (`handoff-templates.md` §1/§2/§4) e prependa o preâmbulo indicado por
`sk_preamble.py show --config "$CANONICAL/.skipper.toml" --role <papel> --harness dsh --model
"<modelo>" --runner "<runner do papel>"`, além do caminho absoluto da worktree, do briefing (campos 1–8), das restrições do run
e do trecho pertinente do `CONTEXTO.md`. Em Android, cole o brief da unidade (§0.3/§2.1).

### Runner DSH (implementador normal e revisor complexo)

```bash
# implementador (escrita); correção continua a mesma sessão
python3 "$S/sk_dsh_runner.py" run --run "$RUN_DIR" --role implementer --unit <ID> \
  --worktree "$WT" --prompt-file "$RUN_DIR/prompts/<ID>-coder.md" \
  --patch "$PATCH" --out-dir "$RUN_DIR/evidence"
python3 "$S/sk_dsh_runner.py" run --run "$RUN_DIR" --role implementer --unit <ID> \
  --worktree "$WT" --session-id <sessionId> \
  --prompt-file "$RUN_DIR/prompts/<ID>-fixer.md" --patch "$PATCH" \
  --out-dir "$RUN_DIR/evidence"

# revisor complexo (somente leitura, sessão nova)
python3 "$S/sk_dsh_runner.py" run --run "$RUN_DIR" --role reviewer_risk --unit <ID> \
  --worktree "$WT" --prompt-file "$RUN_DIR/prompts/<ID>-review-r1.md" \
  --patch "$PATCH" --out-dir "$RUN_DIR/evidence"
```

- `--role` deve bater com o papel selecionado no perfil do run (`implementer` normal,
  `reviewer_risk` complexo etc.); o runner recusa sessão em papel somente leitura.
- O `--patch` é obrigatório em todas as chamadas e deve corresponder ao modelo/esforço do
  papel (o runner valida o pedido contra o perfil; o stream não informa o modelo efetivo).
- Em papel de escrita, o runner adiciona o `git-common-dir` automaticamente; em Android,
  acrescente `--add-dir`/`--env` do toolchain conforme `runner-dsh.md` e o bloco §0.2.

### Runner Antigravity (implementador complexo, revisor normal e árbitros)

```bash
# implementador complexo (escrita); correção continua com --conversation
python3 "$S/sk_antigravity_runner.py" run --run "$RUN_DIR" --role implementer_risk --unit <ID> \
  --worktree "$WT" --prompt-file "$RUN_DIR/prompts/<ID>-coder.md" \
  --out-dir "$RUN_DIR/evidence"
python3 "$S/sk_antigravity_runner.py" run --run "$RUN_DIR" --role implementer_risk --unit <ID> \
  --worktree "$WT" --conversation <conversation_id> \
  --prompt-file "$RUN_DIR/prompts/<ID>-fixer.md" --out-dir "$RUN_DIR/evidence"

# revisor normal e árbitro (somente leitura, --mode plan, sessão nova)
python3 "$S/sk_antigravity_runner.py" run --run "$RUN_DIR" --role reviewer --unit <ID> \
  --worktree "$WT" --prompt-file "$RUN_DIR/prompts/<ID>-review-r1.md" \
  --out-dir "$RUN_DIR/evidence"
python3 "$S/sk_antigravity_runner.py" run --run "$RUN_DIR" --role arbiter --unit <ID> \
  --worktree "$WT" --prompt-file "$RUN_DIR/prompts/<ID>-arbiter.md" \
  --out-dir "$RUN_DIR/evidence"
```

- Para o árbitro, use `--role arbiter` (normal) ou `arbiter_risk` (complexo), `--mode plan`
  automático e worktree inalterada como prova de leitura.
- Revisão final Android: `--delivery-file` com `{review_id, candidate}` da tentativa aberta.
- `agy` não informa o modelo efetivo; a evidência registra o modelo/esforço pedidos e o
  `status: SUCCESS`. O árbitro Opus do DSH é este caminho (`claude-opus-5-5` `medium` pelo
  `agy`), não o runner `claude` do OpenCode.

### Espera, registro e papéis nativos de override

- Todo processo local pode rodar em segundo plano supervisionado e ser aguardado por
  `python3 "$S/sk_wait.py" --run "$RUN_DIR" --pid <PID>"` (ou em primeiro plano no DSH); não
  inicie dois implementadores na mesma worktree. Saída `0` = terminou; `3` = teto, chame de
  novo; `20` = run parou; `2` = uso/ambiente.
- Registre cada agente em `queue[i].agents` com `role`, `runner` (`dsh` ou `antigravity`),
  `model`, `effort`, `session`/`conversation_id`, `started_at`, `ended_at`, `result_file` e
  `call` quando houver; métricas leem a evidência do runner.
- Overrides que escolham `runner: codex`, `runner: opencode`, `runner: claude`, `runner: muse` ou
  papel nativo Paseo seguem as referências próprias (`runner-codex.md`, `runner-opencode.md`,
  `runner-claude.md`, `runner-muse.md`) e a regra de perfil de `harness-e-modelos.md`.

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
