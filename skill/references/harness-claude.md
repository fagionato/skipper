# Claude Code — perfil, subagentes, retomada e cota

Leia se o harness é Claude Code. Com `runner: opencode` no perfil leia também
[`runner-opencode.md`](runner-opencode.md); com `runner: codex`, [`runner-codex.md`](runner-codex.md);
com `runner: muse`, [`runner-muse.md`](runner-muse.md); com `runner: dsh`, leia
[`runner-dsh.md`](runner-dsh.md) (papéis externos no DSH headless — não lance
`dsh --profile headless` à mão).
A parte comum está em [`harness-e-modelos.md`](harness-e-modelos.md); o contrato de cota nos três
harnesses e no Muse está em [`cotas-e-pausa.md`](cotas-e-pausa.md). Comandos usam
`S="$SKIPPER_DIR/scripts"` (ver `../SKILL.md` §0).

## Perfil padrão e efetivo

O perfil resolved com `sk_profiles.py resolve --harness claude` traz:

| Papel | Normal | Complexo |
|---|---|---|
| Orquestrador recomendado | `claude-opus-5-5` `medium` | `claude-opus-5-5` `medium` |
| Implementador/corretor | `opencode-go/deepseek-v4.1-flash` `max` (`runner: opencode`) | `claude-opus-5-5` `xhigh` (nativo) |
| Revisor | `claude-sonnet-5-5` `high` (nativo) | `gpt-6.2-sol` `xhigh` (`runner: codex`) |
| Árbitro | `claude-opus-5-5` `high` (nativo) | `claude-opus-5-5` `high` (nativo) |
| Fallback do implementador | `claude-sonnet-5-5` `high` (nativo) | — |

As versões são o mínimo; vale a do perfil resolvido (D32, `harness-e-modelos.md` § Versão mais
recente). Na ferramenta `Agent`, passe em `model` o atalho da linha (`opus`, `sonnet`), que é o que
ela aceita, e confira a versão exata com `sk_claude_profile.py agent --run ...`. Se a linha ganhou
versão nova no meio do run, a conferência dá `match: false`: pare e mostre ao autor.

A tabela e os overrides `[agents.claude.<nível>.<papel>]` são descritos em
[`harness-e-modelos.md`](harness-e-modelos.md); não edite `.claude/agents/` nem o adaptador para
mudar um run.

O runner Muse também atende o Claude Code, por override do adaptador sem mudar a tabela default:
`runner = "muse"` com `model = "muse-ember-1.1"` e `effort = "high"` ou `"max"` nos papéis
externos `implementer`, `implementer_risk`, `reviewer` e `reviewer_risk`. Exemplo para o revisor
`max` (valida em `sk_config`/`sk_profiles.py resolve --harness claude` e gera perfil válido):

```toml
[agents.claude.normal.reviewer]
model = "muse-ember-1.1"
effort = "max"
runner = "muse"
```

Famílias distintas são recomendadas, mas não obrigatórias; detalhes de papéis, probe, argv e verificação em [`runner-muse.md`](runner-muse.md).
Além do nativo, `arbiter` e `arbiter_risk` aceitam `runner: opencode` (papel externo somente
leitura; `--role arbiter`/`--role arbiter_risk` no runner) e `runner: codex` (GPT sem provider).

As definições nativas do repo estão em `agents/claude/`:

- `skipper-implementador.md` — implementador/corretor nativo; o frontmatter traz o fallback normal
  (`sonnet` `high`). Para `implementer_risk` (unidade complexa, `[Opus]` ou fundação
  Android), lance a mesma definição passando `model` e `effort` do perfil por chamada (a ferramenta
  `Agent` aceita os dois e eles têm precedência sobre o frontmatter). Não presuma que a definição
  fixa o nível.
- `skipper-revisor.md` — revisor adversarial somente leitura (`disallowedTools` tira edição,
  escrita, notebook e Agent). O normal usa o frontmatter; um `reviewer`/`reviewer_risk` nativo por
  override recebe `model`/`effort` por chamada. O default de `reviewer_risk` é o runner Codex.
- `skipper-arbitro.md` — árbitro somente leitura, instância nova por chamada. O `arbiter_risk`
  nativo usa a mesma definição (`agent_type` `skipper-arbitro`); a verificação distingue os dois
  papéis pelo `--role arbiter`/`--role arbiter_risk` (o `arbiter_risk` pode ter spec própria em
  override; ver a recomendação de famílias no arquivo comum).

Confira a sessão e cada subagente nativo antes de confiar no perfil:

```bash
python3 "$S/sk_claude_profile.py" session --run "$RUN_DIR"
python3 "$S/sk_claude_profile.py" agent --run "$RUN_DIR" --id <agentId> --role implementer_risk
python3 "$S/sk_claude_profile.py" agent --run "$RUN_DIR" --id <agentId> --role reviewer
python3 "$S/sk_claude_profile.py" agent --run "$RUN_DIR" --id <agentId> --role arbiter_risk
```

`session` exige `CLAUDE_CODE_SESSION_ID` em UUID e compara a resposta mais recente da sessão com
`state.profile`; sem `--run`, compara com o perfil default documentado. `agent` lê o JSONL do
subagente (`$CLAUDE_CONFIG_DIR/projects/*/*/subagents/agent-<id>.jsonl`) e compara modelo, esforço,
tipo de agente e transcrição. Saída 1 (`match: false`) ou saída 2 (transcrição ausente/ambígua ou
papel externo) é divergência de perfil: pare por § Falha de `harness-e-modelos.md`, nunca troque o
modelo. Para papel com `runner`, `agent` recusa; a prova é a `verification` do runner. No pré-voo,
rode `sk_profiles.py check-orchestrator --harness claude --model "<modelo efetivo>" --effort
"<esforço efetivo>" [--queue-has-complexo] --repo "$CANONICAL"` e siga a decisão D2 (a tabela é
o orquestrador **recomendado**; o efetivo é a sessão, D6). No run novo, passe o modelo/esforço
efetivos a `init --model ... --effort ...`; em toda invocação manual existente (`continuar`),
detecte de novo e chame `sk_state.py orchestrator --run "$RUN_DIR" --harness claude --session
"$SESSAO" --model "<modelo efetivo>" --effort "<esforço efetivo>"` antes de `confirm-resume`
(D5). Em fila mista que peça orquestradores diferentes, o pré-voo propõe o orquestrador único do
run (`harness-e-modelos.md` § Orquestrador único do run).

Se `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` estiver no ambiente, ele sobrescreve as definições nativas;
resolva o perfil efetivo antes de lançar o papel dependente. Em unidade complexa o implementador é
nativo (`implementer_risk`), não o runner OpenCode; em unidade normal o implementador default vai
pelo `runner-opencode.md`. O fallback normal é o `skipper-implementador` nativo com
`model: sonnet`, `effort: high`.

### Lançamento e espera por evento

- **Subagente nativo:** use a ferramenta `Agent` com `subagent_type` igual ao nome do arquivo
  (`skipper-implementador`, `skipper-revisor`, `skipper-arbitro`), worktree absoluta informada no
  prompt e, em papel alterado/complexo, `model` e `effort` do perfil confirmado. Rode em segundo
  plano quando o harness oferecer: o término do subagente notifica a sessão sozinho, sem consulta
  periódica. A correção continua a sessão do implementador nativo com `SendMessage` para o ID
  devolvido pela ferramenta `Agent`; se não for possível retomá-la, abra outro
  `skipper-implementador` com os achados aceitos e o estado real da worktree. Revisor e árbitro são
  sempre instância nova por rodada/chamada.
- **Revisor nativo:** monte o prompt com `sk_handoff.py render --config
  "$CANONICAL/.skipper.toml" --role reviewer|reviewer_round --run "$RUN_DIR" --unit <ID>
  [--round <N>] --repo "$CANONICAL"` (ou `--role final_review` para a revisão final Android,
  após `sk_unit.py review-final --start`). O subagente devolve o relatório completo no
  formato exato do template (§2: `## Veredito`, `## Achados`, cobertura e guardrails). Grave
  a resposta sem transcrever à mão: `sk_unit.py review-report --run "$RUN_DIR" --unit <ID>
  --round <N> --text-file <F>` (ou `--stdin`) grava o relatório versionado
  `$RUN_DIR/report-reviewer-<chave-segura>-c<ciclo>-r<rodada>.md` (devolvido no JSON; fallback
  legado `report-reviewer-<N>.md`) para o `review-complete`; na revisão final,
  `sk_unit.py review-final --run "$RUN_DIR" --unit <ID>
  --native-result --review-id <RID> --text-file <F> [--started-at ISO]` monta o JSON
  aceito por `--finish` (ou `--finish <RID> --text-file <F>` faz os dois). Nunca fabrique o
  JSON de `--finish` copiando resultado antigo.
- **Runner externo:** grave o prompt do template em arquivo e lance o runner correspondente
  (`runner-opencode.md`, `runner-codex.md`, `runner-claude.md`, `runner-muse.md`,
  `runner-antigravity.md` ou `runner-dsh.md`) em segundo plano
  (`run_in_background: true` no Bash), sem polling. Para aguardar um PID externo por evento, use
  `sk_wait.py`, também em segundo plano, ou aguarde a notificação de término do processo:

  ```bash
  python3 "$S/sk_wait.py" --run "$RUN_DIR" --pid <PID> [--timeout 540] [--interval 5]
  ```

  Exemplo para o revisor Muse (`runner: muse`): lance o `run` em segundo plano com o PID à mão e
  espere com `sk_wait.py` em segundo plano:

  ```bash
  python3 "$S/sk_muse_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
    --role reviewer --review-round 1 --prompt-file "$RUN_DIR/prompts/<ID>-review-r1.md"
  python3 "$S/sk_wait.py" --run "$RUN_DIR" --pid <PID> --timeout 540 --interval 5
  ```

  Saída `0` = ao menos um alvo terminou; `3` = teto de 540 s sem término (chame de novo); `20` = o
  run deixou de estar `running`; `2` = uso/ambiente. Cron, watchdog e heartbeat **não** são a
  cadência normal entre passos; são rede de segurança contra queda.
- **Worktree:** os subagentes recebem o caminho absoluto da worktree e usam `git -C <WT>`/`cd <WT>`
  em todo comando. Não use isolamento por worktree do harness (a skill já criou a worktree da
  unidade). Se a sessão do app estiver presa à worktree em que está, entre na worktree da unidade
  com a ferramenta de worktree do app (`EnterWorktree`/`ExitWorktree` com `keep` ao sair), ou rode
  comandos longos a partir de um script em arquivo; nunca remova a worktree-base.

## Fallback do implementador

O fallback `implementer_fallback` (Sonnet `high` nativo) existe só no nível normal e só vale quando
o autor **pré-autorizou** o fallback na confirmação do run. Se o autor recusar, remova
`implementer_fallback` do `$TMPD/profile.json` antes do `init`.

1. Só dispare quando o runner primário falhar **por capacidade**: crédito/saldo esgotado,
   `provider.quota`, provider/modelo indisponível ou `opencode` sem resposta. `verification.match:
   false`, sandbox/agente ausente ou política do agente fora do esperado **não** são capacidade:
   pare em `waiting_user` (`other`) com o diagnóstico, sem fallback.
2. Unidade complexa (`[Opus]`, fundação Android ou risco alto) já usa `implementer_risk` nativo e
   não passa pelo runner; falha dela não tem fallback. Unidade normal usa o fallback nativo
   `skipper-implementador` com o modelo/esforço de `implementer_fallback`.
3. O fallback começa sessão nova com o prompt do coder/estado real da worktree (commits e arquivos
   já feitos pelo runner) e os achados aceitos pendentes. Confira o perfil na primeira resposta:

   ```bash
   python3 "$S/sk_claude_profile.py" agent --run "$RUN_DIR" --id <agentId> --role implementer_fallback
   ```

4. Registre no `RUN_LOG.md` e em `queue[i].agents` (`role: coder`, `fallback: <erro do runner>`,
   `runner`, `model`, `effort`, `session`/`result_file` quando houver), notifique o autor com tag
   `fallback` e cite no corpo do PR. Nas unidades seguintes, rode primeiro o probe do runner
   (`sk_opencode_runner.py probe`); `ok: true` volta ao papel primário; nova falha de capacidade vai
   direto ao fallback, sem gastar tentativa no runner primário.

## Retomada automática — cron na própria sessão

O Claude Code não expõe API para processo externo injetar prompt na sessão; o watchdog externo não
serve. Duas peças complementares, nenhuma cria outra sessão.

**Limite de uso (nativo).** Com assinatura claude.ai, o Claude Code espera na sessão aberta e
retoma o turno interrompido logo depois do reset do limite de sessão. No app desktop isso depende da
opção **Auto-continue when limits reset** do card de limite; no CLI, de **Continue automatically at
usage limit** em `/config`. É preferência do autor: o agente não a altera. Não cobre o limite
semanal no desktop nem reset a mais de 24 h, rearma no máximo duas vezes seguidas e ainda para em
pedido de permissão. Ela continua o turno sem saber se o run segue `running`; por isso o cron abaixo
é obrigatório.

**Cron.** Logo após o `init` (e o primeiro `beat`), crie com `CronCreate` um cron recorrente na
sessão do orquestrador, a cada 30 minutos **fora de `:00`/`:30`** — por exemplo `7,37 * * * *` —
para não concentrar disparos na virada e só rodar com a sessão **ociosa** (entre turnos). Confira o
ID com `CronList` e registre:

```bash
python3 "$S/sk_state.py" arm --run "$RUN_DIR" --cron-id <id-do-cron> --session "<sessão>"
```

`arm` só aceita run `running` e `--cron-id` no harness Claude; grava a sessão, copia os scripts
para `$RUN_DIR/runtime/` e grava `recovery` (formato e limites em `state-e-retomada.md` § `arm`,
`claim` e retomada automática). O prompt do cron deve conter caminhos/IDs concretos e:

```text
[skipper] Retomada automática do run em <RUN_DIR>, cron <id>. Se algum agente do run ainda
estiver ativo (`ListAgents`, notificação pendente ou `python3 <RUN_DIR>/runtime/sk_opencode_runner.py
status --run <RUN_DIR>` com `active`), encerre o turno sem outra ação. Caso contrário rode
`python3 <RUN_DIR>/runtime/sk_state.py claim --run <RUN_DIR> --cron-id <id>`.
`skip` → encerre o turno (motivo quota não consome tentativa; se quota, siga a pausa abaixo).
`stop` → apague este cron (CronDelete <id>), relate o motivo/pendência de state.json e encerre.
`continue` → carregue a skill skipper (se necessário), comunique avisos de `quota.warnings`,
confira o perfil com `python3 <RUN_DIR>/runtime/sk_claude_profile.py session --run <RUN_DIR>`
e o estado real, e continue do checkpoint, sem pedir confirmação.
```

O `claim` decide `stop`/`skip`/`continue` pelas regras comuns de
[`state-e-retomada.md`](state-e-retomada.md) § `arm`, `claim` e retomada automática (inclusive
cooldown, heartbeat recente, `watchdog_timeout` e cota); o prompt acima só acrescenta os caminhos e
IDs da sessão.

- O cron vive só na memória da sessão: some ao fechar o app/sessão e expira após 7 dias. Em toda
  retomada e antes de operações longas, confira com `CronList` se o ID registrado existe; se faltar
  ou estiver perto de expirar, crie outro com o mesmo prompt (novo ID), rode `arm` de novo e apague
  o anterior — nunca dois crons do mesmo run. Depois de reiniciar o app não há cron; o autor pede
  `/skipper continuar`, que reconcilia e rearma.
- Ao entrar em `waiting_user`, concluir ou abandonar, apague o cron com `CronDelete` antes de
  encerrar o turno. **Pausa expressa do autor** (`"pausa o run"`): `CronDelete` e
  `sk_state.py disarm --run "$RUN_DIR" --reason "<pedido literal>"`; não use `disarm` para
  `waiting_user` transitório.
- Não use como substituto: tarefas agendadas da nuvem/app desktop, `claude --resume <id>` sobre a
  sessão aberta (cria segundo processo na mesma conversa) nem hook de falha (só observa).

**Sentinela fora da sessão.** Se o cron morrer com a sessão, ninguém avisa; logo depois do `arm`
ligue a sentinela externa, que só observa e notifica (nunca chama modelo, não injeta prompt e nunca
grava `state.json`; detalhe em `state-e-retomada.md` § `arm`/`claim`):

```bash
nohup python3 "$RUN_DIR/runtime/sk_sentinel.py" --run "$RUN_DIR" >> "$RUN_DIR/sentinel.log" 2>&1 &
disown
```

Uma por run (lock `sentinel.lock/`); sai quando o status deixa de ser `running`. Avisa quando não há
sinal de vida do run por mais de `--stall` (padrão 3600 s), quando um run com cron armado passa de
2× a cadência desde o mais recente entre o `arm` e o último sinal de vida, sem primeiro claim e
sem agente ativo (`cron_missed`; com a sessão ocupada o cron não roda), ou quando o despertar
de cota passou de `wake_at` + 600 s (`QUOTA_WAKE_GRACE_SECONDS`) sem sinal de vida
(`quota_wake_missed`); repete com 2 h e 6 h e desiste em 24 h. Sem canal de
notificação configurado, ela só registra em `sentinel.log`: diga isso ao autor em vez de declarar o
run vigiado. Religue-a em toda retomada de `waiting_user`.

## Cota e pausa (Claude Code)

A regra comum — pausa **acima de 90%**, janela curta e semanal, leitura indisponível continua com
aviso, saídas `0/10/20`, amostra de 300 s — está em [`cotas-e-pausa.md`](cotas-e-pausa.md). Aqui
ficam só a leitura e a espera sem turnos deste harness.

### Leitura

No app desktop, a fonte é a ferramenta `mcp__ccd_session_mgmt__get_usage`: carregue-a uma vez com
`ToolSearch` (`select:mcp__ccd_session_mgmt__get_usage`) e entregue o JSON ao guard, nunca uma
leitura antiga:

```bash
python3 "$S/sk_quota.py" check --run "$RUN_DIR" --capture claude < leitura.json
# exit 0 = continuar (ver warnings) · 10 = pausar · 20 = run parado/desarmado
```

O JSON pode ser o objeto completo de `get_usage` ou só o `plan` (janelas `5-hour…` como janela
curta e `weekly…` como semanal; a janela semanal por modelo só conta se o modelo for usado por
algum papel Claude do run). `capture --run "$RUN_DIR" --provider claude < leitura.json` grava só a
amostra e `check` avalia depois. No CLI sem essa ferramenta, a leitura nativa é
`rate_limits.five_hour`/`rate_limits.seven_day` da status line, encaminhada por um callback do
autor para `capture --provider claude`; preserve a status line existente e não sobrescreva a
configuração global. Sem fonte disponível, `check` sai `0` com `warnings`: informe a proteção
degradada e prossiga, nunca trate ausência como 0% nem declarar a trava ativa.

Rode `check --capture claude` antes de cada passo que chama modelo (inclusive revisão, correção e
fallback) e depois do retorno. Um subagente nativo em segundo plano consome a mesma cota: confira
também ao receber a notificação antes de lançar o próximo.

### Pausa sem turnos de modelo (saída 10)

1. Feche o passo atômico em curso (commit/push do que estiver pronto), registre o checkpoint no
   `RUN_LOG.md` (`sk_state.py log --run "$RUN_DIR" --tag quota "<checkpoint>"`) e avise o autor:
   janelas bloqueadas, percentual e horário previsto da retomada.
2. Apague o cron (`CronDelete <recovery.cron_id>`). **Não** rode `disarm`: a pausa é automática.
3. Lance a espera em **segundo plano** (`run_in_background: true` no Bash) e encerre o turno:

   ```bash
   python3 "$S/sk_quota.py" sleep --run "$RUN_DIR"
   ```

   `sleep` grava `quota.wait`, dorme relendo só o `state.json` local em fatias de 60 s e sai sem
   consultar cota, rede ou modelo. A saída `0` (`wake`) ou `20` (`stop`) do processo é a notificação
   que inicia o próximo turno da sessão.
4. No turno do despertar: saída `20` → o run foi parado/desarmado, encerre. Saída `0` → leia a cota
   de novo com `get_usage` e rode
   `python3 "$S/sk_quota.py" check --run "$RUN_DIR" --capture claude < leitura.json` (nunca reuse a
   captura antiga). Ainda bloqueada (por exemplo a de 5 h liberou e a semanal não) → repita o passo
   3. Liberada → crie cron novo, rode `arm`, confira a sentinela, faça a reconciliação e continue do
   checkpoint.

Se o processo de `sleep` morrer porque o app fechou, a sentinela avisa depois do horário do
despertar. Com a sessão aberta e o limite já em 100% (a trava não chegou a tempo ou outra sessão
consumiu a cota), a retomada nativa de limite de uso do app pode continuar o turno, mas o cron
abaixo continua obrigatório; nunca inicie outro `claude --resume` concorrente sobre a conversa
aberta. Se o `claim` do cron encontrar cota bloqueada, siga os mesmos passos em vez de deixar o cron
acordando a cada 30 min.

### Limites de subagentes

Cada subagente nativo consome a mesma janela de 5 horas do orquestrador. **Com a janela de 5 horas
acima de 60%, lance os subagentes um por vez** (não em paralelo); confira a folga antes de lançar
mais de um ao mesmo tempo. Não mate um agente em edição, build, teste ou commit para perseguir o
percentual; a pausa ocorre entre passos. Cota bloqueada nunca autoriza troca de modelo, gasto extra
ou fallback.

Se um subagente nativo terminar com assinatura de limite (ex.: `Agent terminated early due to an
API error: You've hit your 5-hour limit · resets 4:40pm (America/Sao_Paulo) (error type
rate_limit, HTTP 429, ...)`), salve a mensagem/evidência em arquivo e classifique com
`sk_quota.py classify --file <arquivo> [--provider claude]` (ou `sk_quota.classify_limit`); não
trate como falha genérica nem troque o modelo. Com `reset_at` dentro do teto automático
(`--max-wait-hours`, padrão 24 h), registre o checkpoint e chame `sk_state.py wait-limit --run
"$RUN_DIR" --unit <ID> --role <papel> --provider claude --reset-at <ISO> --kind rate_limit
--evidence <arquivo> [--session <sessão>]`; o run fica `running` com `waiting`
`rate_limit`/`quota_wait`, sem pergunta ao autor. O `claim` do cron devolve `skip` (`reason:
limit`) antes do reset e, no reset, `continue` com `limit` para relançar o mesmo passo/papel/modelo
retomando a sessão do implementador; se o reset passar do teto, o próprio `wait-limit` vira
pergunta ao autor (`waiting_user`, D5/D7 preservados). `cotas-e-pausa.md` § Limite/cota no meio
do passo detalha o contrato.

Regressão da documentação e dos helpers: `scripts/tests/` (rode os módulos focados a partir de
`$SKIPPER_DIR/scripts`, sem a suíte completa).
