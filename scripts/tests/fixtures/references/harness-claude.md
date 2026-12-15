# Claude Code — perfil, fallback, retomada e cota

Leia se o harness é Claude Code. Com `runner: opencode` no implementador leia também
[`runner-opencode.md`](runner-opencode.md); com `runner: codex` em qualquer papel,
[`runner-codex.md`](runner-codex.md). A parte comum está em [`harness-e-modelos.md`](harness-e-modelos.md).

## Claude Code — perfil default

Escolha do autor em 2026-10-07 (mesmo perfil da `cc-executar-fase` do ConciliaCartão). Em 2026-10-13 o
autor trocou o implementador default por DeepSeek V4.1 Flash (variante `max`) do OpenCode Go, executado
pelo [runner OpenCode](runner-opencode.md#implementador-externo-opencode), como na `cc-executar-fase`
([exemplo/projeto#30](https://github.com/exemplo/projeto/pull/30)). Em 2026-10-27,
depois do run dos bugs do enxame, o autor fixou o orquestrador em Opus `medium` (o julgamento do Opus
importa mais que o esforço: a maior parte do papel é procedimento) e dividiu o revisor por risco: Sonnet
`high` nas unidades normais e Opus `xhigh` nas de risco alto (§ Perfil por risco). Em 2026-11-13, antes
da Fase 13, o autor trocou o revisor de risco alto por GPT-6.1 Sol `xhigh` no Codex: nas unidades
[Opus], implementador e revisor passam a ser de famílias diferentes (erros menos correlacionados), sem
perder capacidade de revisão; o [runner Codex](runner-codex.md#revisor-de-risco-alto-externo-codex) o executa. Nos primeiros PRs de
um run com esse perfil, confira de perto a triagem e a verificação; critério marcado sem evidência ou
rejeição fraca → proponha ao autor subir o orquestrador para `high`.

| Papel | Modelo | Esforço | Onde fica fixado |
|---|---|---|---|
| Orquestrador (verificação, triagem, docs, PR/merge/QA) | `claude-opus-5-5` | `medium` | Sessão principal, pelo seletor de modelo/esforço do app ou CLI |
| Implementador e corretor | `opencode-go/deepseek-v4.1-flash` | variante `max` | Perfil do run (`runner: opencode`); `PROFILE` em [`sk_claude_profile.py`](../scripts/sk_claude_profile.py); [`.opencode/agents/ac-implementador.md`](../../../../.opencode/agents/ac-implementador.md) |
| Implementador das unidades **[Opus]** e **fundação Android** (`implementer_risk`) | `claude-opus-5-5` | `xhigh` | [`.claude/agents/ac-implementador.md`](../../../../.claude/agents/ac-implementador.md) (frontmatter) |
| Fallback do implementador (`implementer_fallback`, unidade sem [Opus] e sem fundação Android) | `claude-sonnet-5-5` | `high` | `PROFILE` em [`sk_claude_profile.py`](../scripts/sk_claude_profile.py); passado por chamada (`model: sonnet`, `effort: high`); só com pré-autorização do autor no run |
| Revisor adversarial (`reviewer`, risco normal) | `claude-sonnet-5-5` | `high` | [`.claude/agents/ac-revisor.md`](../../../../.claude/agents/ac-revisor.md) (frontmatter) |
| Revisor de risco alto (`reviewer_risk`) | `gpt-6.1-sol` (Codex) | `xhigh` | Perfil do run (`runner: codex`); `PROFILE` em [`sk_claude_profile.py`](../scripts/sk_claude_profile.py); lançado por [`sk_codex_runner.py`](../scripts/sk_codex_runner.py) |
| Árbitro (`arbiter`, opcional) | `claude-opus-5-5` | `high` | [`.claude/agents/ac-arbitro.md`](../../../../.claude/agents/ac-arbitro.md) (frontmatter); `PROFILE` em [`sk_claude_profile.py`](../scripts/sk_claude_profile.py) |

**Codex nos demais papéis** (2026-12-06): a tabela é o default. Qualquer papel menos o orquestrador
aceita `runner: codex` no perfil do run; onde esta referência manda usar `Agent` ou o runner OpenCode
para o papel, use então o [runner Codex](runner-codex.md#papéis-que-o-codex-pode-assumir). Isso vale
também para `implementer_fallback`.

**OpenCode nos revisores e no árbitro** (2026-12-06, antes da Fase 17): o autor pode pôr `reviewer`,
`reviewer_risk` e `arbiter` no runner OpenCode (`runner: opencode`, modelo `provider/model` e
variante), como no perfil da Fase 17 (revisor de risco DeepSeek V4.1 Flash `max`, árbitro GLM-5.3
`medium`). Onde esta referência manda usar `Agent(subagent_type="ac-revisor")`, `ac-arbitro` ou o
runner Codex para o papel, use então o [revisor externo](runner-opencode.md#revisor-externo-papel-reviewer)
ou o [árbitro externo](runner-opencode.md#árbitro-externo-claude-code), e confira o perfil pela
`verification` do resultado. Na confirmação, diga quando o mesmo modelo implementa e revisa a mesma
unidade (perde a diversidade de família). Orquestrador e `implementer_risk` não vão ao OpenCode.

**Árbitro** (2026-11-14): subagente nativo [`ac-arbitro`](../../../../.claude/agents/ac-arbitro.md),
somente leitura, instância nova por chamada, lançado **sem** `model` nem `effort` (frontmatter). Dá ao
run um julgamento de contexto frio nos pontos em que o orquestrador julgaria o próprio trabalho: a
triagem que rejeita blocker/major e a verificação de critérios das unidades de risco alto, último
portão antes do merge automático. Quando chamar e o que fazer com a resposta: runbook § Árbitro;
prompts em [`handoff-templates.md`](handoff-templates.md) §4. Confira o perfil na primeira resposta
(`sk_claude_profile.py agent --role arbiter`). Na confirmação do run, ofereça o papel ligado (default)
e diga o custo: uma chamada curta de Opus por unidade de risco alto e uma por triagem contestada. Sem
`arbiter` no perfil, o run segue como antes (o orquestrador decide sozinho; rejeitar blocker continua
exigindo o autor).

**Implementador nativo:** o subagente [`ac-implementador`](../../../../.claude/agents/ac-implementador.md)
(frontmatter `claude-opus-5-5`/`xhigh`) entra em três casos, nunca por troca silenciosa: (1) unidade
marcada **[Opus]** ou **fundação Android**, automaticamente, como `implementer_risk` (§ Perfil por
risco); (2) fallback de capacidade pré-autorizado, como `implementer_fallback` nas unidades sem essas
marcas (§ Fallback do implementador); (3) escolha do autor para o run inteiro (perfil sem `runner` no
`implementer`).

Sem alteração no perfil do run, modelo **e** esforço dos subagentes nativos (revisor e, se escolhido, o
implementador nativo) vêm do frontmatter dessas definições: lance com `subagent_type: ac-revisor` ou
`ac-implementador` **sem** `model` nem `effort`. O `reviewer_risk` sempre vai por chamada (`model` +
`effort` do perfil), porque o frontmatter do `ac-revisor` é o do revisor normal; com `runner: codex`
(default) ele não é subagente: vai pelo [runner Codex](runner-codex.md#revisor-de-risco-alto-externo-codex). `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` no ambiente
sobrescreve as definições; se estiver presente, resolva antes do papel dependente.

Alteração só para o run, confirmada no início: a ferramenta `Agent` aceita `model` (alias `opus`,
`sonnet`, `haiku`, `fable`, cujo ID resolvido está no perfil do run) **e** `effort` por chamada, e os dois
têm precedência sobre o frontmatter. Passe ambos em toda chamada do papel alterado (inclusive o
`reviewer_risk` nativo, se o autor tirar o `runner: codex`) e confira o perfil efetivo na primeira resposta (`sk_claude_profile.py agent`). Validado
no run dos bugs do enxame (2026-10-26/27): revisor `sonnet`/`medium` por chamada em 21 unidades. No
runner OpenCode, modelo e variante do implementador mudam por run, pelo perfil.

### Perfil por risco

**Implementador pelas marcas [Opus] e [fundação] Android** (decisão do autor em 2026-10-27 para
[Opus] e em 2026-12-02 para fundação, alinhada a D-029): unidade citada num item da §16 marcado
**[Opus]** ou, no Android, marcada **[fundação]** é implementada e corrigida pelo `implementer_risk`
(nativo, Opus `xhigh`), **automaticamente**; as demais usam o `implementer` do perfil (DeepSeek pelo
runner). As marcas vêm do script, não do julgamento do orquestrador: resolva a fila com
`sk_queue_stories.py resolve ... --spec <SPEC.md da origin/main>` e o `init` grava `queue[i].opus` (marca da
§16) e `queue[i].foundation`/`opus_marker` (texto da US). Na fila de bugs avulsa não há marca na §16:
o orquestrador propõe `opus` no pré-voo para bug em subsistema [Opus] do `CLAUDE.md` e o autor
confirma. Bug que entra pela fase traz a marca do item da §16 que o cita. No iOS só `[Opus]` sobe o
implementador; "risco alto" sem a marca sobe só o revisor. No Android, `[fundação]` e `[Opus]` sobem
os **dois** papéis de risco (`implementer_risk` + `reviewer_risk`); risco alto sem essas marcas sobe
só o revisor. Unidade [Opus]/fundação é sempre de risco alto (`reviewer_risk`).

O revisor tem dois papéis no mesmo agente `ac-revisor`: `reviewer` (risco normal) e `reviewer_risk`
(risco alto). O orquestrador classifica cada unidade no briefing do pré-voo e grava em
`queue[i].risk`; registre a classificação no log e mostre-a na confirmação do run. **Risco alto** =
toca subsistema marcado **[Opus]** na §16 (`DifficultyEngine`, `SpeechQueue`/roteamento de áudio,
`RoundManager`, `ItemPlacer`, ou item da fase com a marca), concorrência, persistência/sync
(SwiftData/CloudKit, migração), guardrail Kids/privacidade (gate, coleta, gravação em disco) ou o autor
pediu. O resto é **normal**. Classificação já registrada na §16 da fase (ex.: Fase 13) vale como
ponto de partida; divergência sua vira pergunta na confirmação.

**Perfil leve** (filas de bugs e US simples; validado na fila de 21 bugs do enxame, 2026-10-26/27,
quase todos aprovados na 1ª rodada):

| Papel | Modelo | Esforço |
|---|---|---|
| Orquestrador | `claude-sonnet-5-5` | `high` |
| Implementador e corretor | `opencode-go/deepseek-v4.1-flash` | variante `max` |
| Implementador de unidade [Opus] ou fundação Android (`implementer_risk`) | `claude-opus-5-5` | `xhigh` |
| Fallback do implementador (`implementer_fallback`) | `claude-sonnet-5-5` | `high` (por chamada) |
| Revisor (`reviewer`) | `claude-sonnet-5-5` | `medium` (por chamada) |
| Revisor de risco alto (`reviewer_risk`) | `gpt-6.1-sol` (Codex, `runner: codex`) | `xhigh` |
| Árbitro (`arbiter`) | `claude-opus-5-5` | `high` |

No perfil leve o orquestrador não é da classe Opus: o árbitro também escreve o briefing do pré-voo
(runbook § Árbitro) e é chamado em toda triagem que rejeite major ou blocker.

Na confirmação, ofereça o perfil default para fases/US e o leve para filas de bugs; outro arranjo só
por escolha do autor. Sem `reviewer_risk` no perfil do run, toda unidade usa `reviewer`.

**Orquestrador único do run** ([regra comum](harness-e-modelos.md#orquestrador-único-do-run)): fase
com bugs, ou fila em que algum artefato pede outro orquestrador, junta pedidos diferentes. O caso
comum é fase com bugs: as US pedem o default (Opus `medium`) e os bugs o leve (Sonnet `high`), e o run
inteiro fica no Opus `medium`. Ordem de capacidade do orquestrador no Claude Code: `claude-opus-*` >
`claude-sonnet-*` > `claude-haiku-*`; no mesmo modelo, vence o esforço maior. `claude-fable-*` não
tem posição nessa ordem: se ele estiver entre os candidatos, pergunte. Os demais papéis seguem o
perfil confirmado; o orquestrador único não muda implementador nem revisor. A sessão principal é o
orquestrador: se ela não estiver no modelo/esforço escolhido, peça a troca pelo seletor antes do
`init`.

- **Corretor:** no implementador nativo, continue pelo `SendMessage` com o ID devolvido pela ferramenta
  `Agent`; se ele não puder ser retomado, lance outro `ac-implementador` com os achados e o estado real
  da worktree. No runner, a correção volta à mesma sessão OpenCode (`--session`).
- **Revisor:** instância nova de `ac-revisor` por rodada, sem o contexto do implementador nem do
  orquestrador; a definição retira as ferramentas de edição. Outro fornecedor no implementador, ou o
  Opus 5.5 compartilhado no implementador nativo, não dispensa essa separação.
- **Segundo plano:** lance os subagentes (e o runner) em segundo plano; o término chega como notificação
  e inicia um turno. Não faça consulta periódica. Enquanto um agente do run estiver ativo, o cron de
  retomada não avança nada (ver § Retomada automática — cron na própria sessão, abaixo).
- **Worktree:** subagentes recebem o caminho absoluto da worktree e usam `git -C <WT>`/`cd <WT> && …`
  em todo comando; não use `isolation: "worktree"` (a skill já cria a worktree da US).

### Claude Code — sessão presa a uma worktree

No app Claude Code, a sessão do orquestrador pode ficar presa à worktree em que está, e comandos que
apontam para outra (`git -C <outra worktree>`, `cd` para fora, Python inline citando outro caminho do
git) podem ser recusados. Visto no run dos bugs do enxame (2026-10-26). Quando isso acontecer:

- para editar e commitar na worktree da unidade, entre nela com `EnterWorktree` (`path` = `$WT`); volte
  à worktree-base da sessão com `ExitWorktree` (`keep`), nunca com remoção;
- para remover worktree/branch já mesclada, saia antes (`ExitWorktree keep`) e rode `git worktree
  remove` + `git branch -D` a partir da worktree-base;
- comando longo que precise de outro caminho vai num script em arquivo (scratchpad ou `$RUN_DIR`), não
  inline;
- o runner OpenCode e os subagentes não são afetados: recebem o caminho absoluto da worktree.

Registre no `CONTEXTO.md` o modo que funcionou no run.

Confira o perfil efetivo pela transcrição, sem confiar só na definição:

```bash
python3 "$SKILL_DIR/scripts/sk_claude_profile.py" session --run "$RUN_DIR"
python3 "$SKILL_DIR/scripts/sk_claude_profile.py" agent --run "$RUN_DIR" --id <agentId> --role implementer
python3 "$SKILL_DIR/scripts/sk_claude_profile.py" agent --run "$RUN_DIR" --id <agentId> --role reviewer
python3 "$SKILL_DIR/scripts/sk_claude_profile.py" agent --run "$RUN_DIR" --id <agentId> --role reviewer_risk  # só reviewer_risk nativo
```

Com `--run`, o esperado é `state.profile`; sem ele (antes do `init`), o default de `PROFILE`. Run
anterior à confirmação de perfil tem o implementador nativo, não o do runner.
`session` devolve `session` (ID da sessão no app, usado em `--orchestrator-session` e no cron) e o
modelo real para `init --model`. `agent` lê todas as respostas do subagente e o tipo registrado; use-o
depois da primeira resposta e registre o resultado em `queue[i].agents`. `match: false` (saída 1) ou
transcrição ausente (saída 2) é divergência de perfil: trate conforme § Falha, sem trocar de modelo.
Para o implementador do runner OpenCode, `agent --role implementer` recusa (saída 2): a prova é a
`verification` do [runner](runner-opencode.md#implementador-externo-opencode). Em unidade `android`,
o `run` do runner leva `--allow-ro` de `$ANDROID_HOME`/`$ANDROID_SDK_ROOT`/`$JAVA_HOME`,
`--allow-rw` do AVD (`$ANDROID_AVD_HOME`) e do cache isolado irmão da worktree
(`$(dirname "$WT")/.gradle-$(basename "$WT")`, nunca `$HOME/.gradle`) e `--env ANDROID_HOME --env
ANDROID_SDK_ROOT --env JAVA_HOME --env ANDROID_AVD_HOME --env GRADLE_USER_HOME --env GRADLE_OPTS`, conforme o bloco do
`runbook-execucao.md` §3; sem toolchain, pare e reporte.

## Fallback do implementador

O fallback Sonnet abaixo é específico do **Claude Code**. No Codex não há fallback padrão; uma
alternativa precisa ser escolhida e confirmada pelo autor no perfil do run.

Quando o runner OpenCode falha **por capacidade** (crédito/saldo esgotado, `provider.quota`, provider ou
modelo indisponível, `opencode` sem resposta), o run só troca de implementador se o autor
**pré-autorizou** o fallback na confirmação do run: aí o perfil tem `implementer_fallback`. Sem ele, o
comportamento é o de § Falha (`waiting_user`).

- **Unidade sem [Opus] e sem fundação Android** → `implementer_fallback`:
  `Agent(subagent_type="ac-implementador", model="sonnet", effort="high")`. **Unidade [Opus] ou
  fundação Android** já usa o `implementer_risk` (Opus `xhigh`) e não passa pelo runner; nada muda.
- O fallback começa sessão nova com o prompt do coder, o estado real da worktree (commits e arquivos
  já feitos pelo DeepSeek) e, se houver, os achados aceitos pendentes. Confira o perfil na primeira
  resposta (`sk_claude_profile.py agent --role implementer_fallback`).
- Registre no log e em `queue[i].agents` (`role: coder`, `fallback: <erro do runner>`), notifique o
  autor (§11, tag `fallback`: "DeepSeek sem capacidade (<erro>); <unidade> segue com Sonnet high") e
  cite no corpo do PR. Não pergunte nem pare.
- Unidades seguintes: rode o `probe` antes do handoff; `ok: true` volta ao DeepSeek, nova falha de
  capacidade vai direto ao fallback (sem gastar uma tentativa no runner).
- **Não é capacidade** e continua parando: `verification.match: false` (perfil efetivo divergente),
  sandbox ou agente ausente, política do agente fora do esperado. Isso indica cadeia quebrada, não falta
  de crédito.

Na confirmação do run, pergunte explicitamente se o fallback fica pré-autorizado (default oferecido:
sim, Sonnet `high`); resposta "não" → retire `implementer_fallback` do perfil antes do `init`.

## Retomada automática — cron na própria sessão

Entre etapas o orquestrador não espera o cron: lança `sk_wait.py` com `run_in_background: true` para
os PIDs em curso e é reinvocado quando um deles termina ([espera por evento](state-e-retomada.md#espera-por-evento-todos-os-harnesses)). O cron abaixo é a rede de segurança
para queda da sessão.

O Claude Code não expõe API para um processo externo injetar prompt numa sessão existente, então o
watchdog não serve. Duas peças complementares, nenhuma cria outra sessão:

**Limite de uso (nativo).** Com assinatura claude.ai, o Claude Code espera na sessão aberta e retoma o
turno interrompido logo depois do reset do limite de sessão. No app desktop isso depende da opção
**Auto-continue when limits reset** do card de limite; no CLI, de **Continue automatically at usage
limit** em `/config`. É preferência do autor: o agente não a altera. Não cobre o limite semanal no
desktop nem reset a mais de 24 h, rearma no máximo duas vezes seguidas e ainda para em pedido de
permissão. Ela continua o turno sem saber se o run segue `running`; por isso o cron abaixo é obrigatório.

**Cron.** Logo após o `init` (e o primeiro `beat`), crie com `CronCreate` um cron **recorrente** na
sessão do orquestrador, a cada 30 minutos fora de :00/:30 (`7,37 * * * *`). Ele só dispara com a sessão
ociosa, entre turnos; disparos durante um limite de uso só reencontram o limite. Confira o ID com
`CronList` e registre:

```bash
python3 "$SKILL_DIR/scripts/sk_state.py" arm --run "$RUN_DIR" --cron-id <id-do-cron> --session <local_...>
```

`arm` copia `sk_state.py`, `sk_quota.py`, `sk_sentinel.py`, `sk_unit.py`, `sk_metrics.py`, `sk_wait.py`, `notify.sh`,
`sk_claude_profile.py`, `sk_codex_profile.py`, `sk_opencode_runner.py` e `sk_codex_runner.py` para
`$RUN_DIR/runtime/` (o cron segue
funcionando mesmo com o checkout principal em outra branch durante o QA) e grava `recovery` no estado.
Prompt do cron (legível, com caminhos/IDs concretos):

```text
[skipper] Retomada automática do run em <RUN_DIR>, cron <id>. Se algum agente do run
ainda estiver ativo (ListAgents, notificação pendente ou
`python3 <RUN_DIR>/runtime/sk_opencode_runner.py status --run <RUN_DIR>` com `active`), encerre o
turno sem outra ação. Caso
contrário rode `python3 <RUN_DIR>/runtime/sk_state.py claim --run <RUN_DIR> --cron-id <id>`.
`skip` → encerre o turno sem outra ação (motivo quota não consome tentativas). `stop` → apague este cron (CronDelete <id>), relate o
motivo/pendência registrado em state.json e encerre. `continue` → carregue a skill
skipper (<CANONICAL>/.agents/skills/skipper/SKILL.md), comunique eventuais
avisos em `quota.warnings` do claim, confira o perfil com
`python3 <RUN_DIR>/runtime/sk_claude_profile.py session --run <RUN_DIR>`, faça a reconciliação
obrigatória e continue o mesmo escopo de onde parou, sem pedir confirmação.
```

`claim` decide sob lock: `stop` se o status não for `running`, a retomada estiver desarmada ou o cron
não for o registrado; `skip` se houve heartbeat há menos de 2 min ou tentativa há menos de 5 min;
`continue` caso contrário (conta a tentativa e anota no log). Três tentativas sem heartbeat novo viram
`waiting_user`/`watchdog_timeout`, com notificação, e devolvem `stop`. O `claim` nunca faz `beat`.

O cron vive só na memória da sessão: some ao fechar o app/a sessão e expira 7 dias após a criação. Em
toda retomada e antes de operações longas, confira com `CronList` se o ID registrado existe; se faltar
ou tiver mais de 6 dias, crie outro com o mesmo prompt (trocando o ID), rode `arm` de novo e apague o
anterior — nunca dois crons do mesmo run. Depois de reiniciar o app, a sessão reaberta não tem cron: a
continuidade depende de o autor pedir `continuar`, que reconcilia e rearma. Não declare a retomada
ativa sem um cron listado e registrado.

Ao entrar em `waiting_user`, concluir ou abandonar, apague o cron com `CronDelete` antes de encerrar o
turno. Pausa expressa do autor: `CronDelete` e
`python3 "$SKILL_DIR/scripts/sk_state.py" disarm --run "$RUN_DIR" --reason "<pedido do autor>"`.

**Não use como substituto:** tarefas agendadas do app desktop e rotinas na nuvem abrem sessão nova (seria
outro chat); `claude --resume <id> -p` sobre a sessão aberta criaria um segundo processo na mesma
conversa; hook `StopFailure` só observa falhas.

### Sentinela fora da sessão

O cron morre com a sessão (visto na Fase 14, 2026-11-03: a sessão caiu, o cron sumiu e ninguém foi
avisado). Por isso, logo depois do `arm`, ligue também a sentinela, um processo fora da sessão que
**só observa e avisa**: não chama modelo, não injeta prompt e nunca grava `state.json`.

```bash
nohup python3 "$RUN_DIR/runtime/sk_sentinel.py" --run "$RUN_DIR" >>"$RUN_DIR/sentinel.log" 2>&1 &
disown
```

- Sinal de vida = heartbeat, `state.json`, `RUN_LOG.md`, `evidence/`, `external-agents/` e o gitdir da
  worktree da unidade atual. Sem sinal por 60 min (`--stall`) com o run `running`, ela notifica o autor
  pelo `notify.sh` (Telegram + Mac) pedindo para abrir a sessão e dizer `/skipper continuar`;
  repete com 2 h e 6 h e desiste em 24 h.
- Pausa por cota com despertar marcado não é estagnação. Despertar vencido há mais de 10 min sem sinal
  de vida vira aviso `quota_wake_missed` (o processo de espera morreu ou a sessão não acordou).
- Uma por run (lock em `sentinel.lock/`); sai sozinha quando o status deixa de ser `running`. Religue-a
  em toda retomada de `waiting_user`, junto do cron. Sem canal de notificação configurado ela só
  registra em `sentinel.log`: diga isso ao autor em vez de declarar o run vigiado.

## Cota e pausa (Claude Code)

Trava pedida pelo autor em 2026-11-14: com **menos de 10% do limite de sessão** restante (uso acima de
90% na janela de 5 horas, a regra comum de [`cotas-e-pausa.md`](cotas-e-pausa.md)), o run para de
iniciar passos de inferência, espera a janela recarregar **sem gastar turnos de modelo** e retoma
sozinho. A janela semanal segue a mesma regra.

### Leitura

No app desktop, a fonte é a ferramenta `mcp__ccd_session_mgmt__get_usage` (carregue-a uma vez com
`ToolSearch`, `select:mcp__ccd_session_mgmt__get_usage`). Ela devolve as janelas do plano (5 horas,
semanal, semanal por modelo) com percentual usado e horário do reset. Antes de cada passo que chama um
modelo e depois do retorno, chame a ferramenta e entregue o JSON ao guard numa só chamada:

```bash
python3 "$RUN_DIR/runtime/sk_quota.py" check --run "$RUN_DIR" --capture claude <<'JSON'
<objeto devolvido por get_usage, inteiro ou só o "plan">
JSON
# exit 0 = continuar (ver warnings) · 10 = pausar · 20 = run parado/desarmado
```

Cole a leitura que acabou de fazer, nunca uma antiga. Janela semanal por modelo só conta se o modelo
for usado por um papel Claude do run. A captura guarda só janelas, percentuais e reset, em arquivo 600
sob `quota-samples/`. Um subagente nativo em segundo plano consome a mesma cota: confira também ao
receber a notificação de término, antes de lançar o próximo.

No CLI, sem essa ferramenta, a entrada nativa é `rate_limits.five_hour`/`rate_limits.seven_day` da
status line, encaminhada por um callback do autor a `sk_quota.py capture --run "$RUN_DIR" --provider
claude` (preserve a status line existente; não sobrescreva a configuração global para instalá-lo).
Sem nenhuma das duas fontes, ou com `plan.status` diferente de `ok`: informe a indisponibilidade, siga
com aviso e não declare a trava ativa.

### Pausa sem turnos de modelo (saída 10)

O cron acorda o modelo a cada 30 minutos, e cada despertar é um turno pago. Numa pausa por cota ele é
substituído por um processo que só dorme:

1. Feche o passo atômico em curso (commit/push do que estiver pronto), registre o checkpoint no log e
   avise o autor: janela bloqueada, percentual e horário previsto da retomada.
2. Apague o cron (`CronDelete <recovery.cron_id>`). Não rode `disarm`: a pausa é automática, não manual.
3. Lance a espera **em segundo plano** (`run_in_background: true` no Bash) e encerre o turno:

   ```bash
   python3 "$RUN_DIR/runtime/sk_quota.py" sleep --run "$RUN_DIR"
   ```

   O comando grava `quota.wait` (despertar = último reset entre as janelas bloqueantes + 1 min; sem
   reset confiável, espera crescente de 15, 30 e 60 min), dorme relendo só o `state.json` local e sai.
   Não consulta cota, não usa rede e não chama modelo. A saída do processo é a notificação que inicia o
   próximo turno da sessão.
4. No turno do despertar: saída 20 (`stop`) → o run foi parado ou desarmado, encerre. Saída 0 (`wake`) →
   leia a cota de novo (`get_usage` + `check --capture claude`). Ainda bloqueada (ex.: a de 5 horas
   liberou e a semanal não) → repita o passo 3. Liberada → crie um cron novo, rode `arm`, confira a
   sentinela, faça a reconciliação e continue do checkpoint.

A sentinela cobre a falha desse caminho: se o app fechar e o processo de espera morrer, ela avisa o
autor depois do horário do despertar. Com a sessão aberta mas o limite já em 100% (a trava não
chegou a tempo, ou outra sessão consumiu a cota), vale a retomada nativa do limite de uso descrita em
§ Retomada automática. Não inicie outro `claude --resume` concorrente sobre uma conversa aberta.

O `sk_state.py claim` continua verificando cota antes de consumir uma tentativa do cron (`skip`/`quota`
enquanto bloqueada), para o caso de a pausa ser detectada por um disparo do cron: nesse turno, siga os
passos 1–3 acima em vez de deixar o cron acordando. Runs armados antes desta versão precisam de um
novo `arm` para atualizar a cópia dos scripts em `runtime/`.

### Subagentes em paralelo

Cada subagente nativo consome a mesma janela de 5 horas do orquestrador. Antes de lançar mais de um ao
mesmo tempo, confira a folga: com a janela acima de 60%, lance um por vez.

**Auto-fix de PR do app:** não ligue. O Projeto não tem CI no GitHub (o gate é `make test-shards` local) e
o CodeRabbit foi descontinuado; o merge segue o runbook §7.

Referência consultada em 2026-10-07: [subagentes Claude Code](https://code.claude.com/docs/en/sub-agents).

## Revisão final e entrega Android

Após fechamento/sync/publicação/PR, use o protocolo de
[delivery-state.md](delivery-state.md) e o template `handoff-templates.md` §2.1. Nos runners oficiais,
`--final-review` identifica candidato/PR/SHA; no revisor nativo, use `review-final --start/--finish`.
Esse modo é separado das rodadas de correção limitadas acima. A referência canônica define triagem,
IDs de pedidos D-029/QA, invalidação, recuperação da main e compatibilidade com runs antigos.
