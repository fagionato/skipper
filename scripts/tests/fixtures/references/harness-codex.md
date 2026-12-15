# Codex — perfil, aplicação do pipeline, heartbeat e cota

Leia se o harness é Codex. As regras comuns estão em [`harness-e-modelos.md`](harness-e-modelos.md).
Para os papéis externos, leia [`runner-opencode.md`](runner-opencode.md) e, quando o perfil
confirmado usar `runner: muse`, [`runner-muse.md`](runner-muse.md).

## Codex — perfil escolhido pelo autor

A classificação de risco vem do pré-voo. A marca `[Opus]` e a **fundação Android** implicam risco
alto e selecionam `implementer_risk` + `reviewer_risk` (D-029). Só o Codex usa esta tabela.

| Papel | Normal, sem `[Opus]` | Alto, sem `[Opus]` | Com `[Opus]` |
|---|---|---|---|
| Orquestrador, nesta conversa | `gpt-6-luna` `high` | `gpt-6.2-sol` `medium` | `gpt-6.2-sol` `medium` |
| Implementador e corretor, OpenCode Go | `deepseek-v4.1-flash` `max` | `deepseek-v4.1-flash` `max` | `glm-5.3` `high` |
| Revisor | OpenCode Go `glm-5.3-flash` `max` | Codex `gpt-6.2-sol` `high` | Codex `gpt-6.2-sol` `high` |
| Árbitro, opcional e nativo | `gpt-6.2-sol` `medium` | `gpt-6.2-sol` `high` | `gpt-6.2-sol` `high` |

No Android, `[fundação]` usa a coluna **Com `[Opus]`** para implementador e revisor; o orquestrador e
o árbitro seguem a coluna de risco. No perfil moderno (com `orchestrator_risk`), o iOS só sobe o
implementador com `[Opus]`; risco alto sem ele usa o implementador comum. O perfil Codex **legado**
(sem `orchestrator_risk`) conserva o roteamento histórico: iOS de risco alto sem `[Opus]` usa
`implementer_risk`. Android `[fundação]`/`[Opus]` sobem os dois papéis nos dois perfis; Android de
risco alto sem marcador usa o implementador comum + `reviewer_risk`.

### Pré-voo e perfil efetivo

1. Gere a proposta com `sk_codex_profile.py defaults` e mostre os papéis de cada tipo presente na fila.
   Se o autor dispensar o árbitro, remova `arbiter` e `arbiter_risk` do perfil confirmado.
   Fila com unidades normais e de risco alto/[Opus]/fundação Android pede dois orquestradores. Proponha o
   [orquestrador único do run](harness-e-modelos.md#orquestrador-único-do-run) com
   `sk_codex_profile.py defaults --run-wide-orchestrator`: `gpt-6.2-sol` `medium` em todas as
   unidades. Ordem de capacidade do orquestrador no Codex: `gpt-6.2-sol` > `gpt-6-luna`; no mesmo
   modelo, vence o esforço maior.
2. Observe o UUID, modelo e esforço efetivos com `sk_codex_profile.py session`, a partir do
   `turn_context` local. Informe divergências na confirmação. O modelo/esforço do orquestrador
   vem da conversa e a skill não o altera. Antes do init, peça ao autor que ajuste a sessão ao
   orquestrador do run (com orquestrador único) ou ao da primeira unidade executável, ou que
   confirme explicitamente um perfil diferente.
3. Após a confirmação e antes do init, confira a disponibilidade dos agentes nativos e execute
   `sk_opencode_runner.py probe` com modelo, variante e papel de cada combinação externa usada
   pela fila (`implementer`, `implementer_risk` ou `reviewer`); para papel com `runner: muse`,
   `sk_muse_runner.py probe` com o papel correspondente. Se houver divergência de perfil
   ou indisponibilidade, preserve o escopo e siga a regra de falha do perfil.
4. Crie o estado com `--harness codex --orchestrator-session <UUID observado> --model <modelo real>`
   e o perfil confirmado. Antes de iniciar ou retomar a execução de cada unidade, use
   `sk_codex_profile.py session --run "$RUN_DIR" --unit <ID>` e exija `match: true`.
   Com `orchestrator_scope: "run"`, todas as unidades esperam o mesmo orquestrador e o run segue
   sozinho, sem pausa para troca de modelo. Só quando o autor recusou o orquestrador único no
   pré-voo a fila mista mantém a troca por unidade: preserve a ordem e o mesmo run; ao chegar a uma
   unidade que exige outro perfil de orquestrador, registre `waiting_user` (`other`) e peça ao autor
   que troque modelo e esforço nesta conversa. Volte ao checkpoint após a troca verificada. Runs
   legados usam o perfil já gravado e podem continuar usando `session --run "$RUN_DIR"`.

### Seleção e papéis externos

Use `sk_codex_profile.py roles --run "$RUN_DIR" --unit <ID>` para obter os papéis e parâmetros
confirmados da unidade. O helper aplica D-029: Android `[fundação]`/`[Opus]` devolve
`implementer_risk` e `reviewer_risk`; iOS só troca o implementador com `[Opus]`. Todos os
implementadores do perfil padrão usam `sk_opencode_runner.py`. Em unidade `android`, o `run` leva
`--allow-ro "$ANDROID_HOME" --allow-ro "$ANDROID_SDK_ROOT" --allow-ro "$JAVA_HOME"`,
`--allow-rw "$ANDROID_AVD_HOME"` e `--allow-rw "$GRADLE_USER_HOME"` (cache isolado irmão da
worktree, `$(dirname "$WT")/.gradle-$(basename "$WT")`) e `--env ANDROID_HOME --env
ANDROID_SDK_ROOT --env JAVA_HOME --env ANDROID_AVD_HOME --env GRADLE_USER_HOME --env GRADLE_OPTS` (bloco do
`runbook-execucao.md` §3); toolchain ausente → pare e reporte. Passe `--role implementer` para
DeepSeek e `--role implementer_risk` para GLM. Na correção, use o mesmo papel e retome a sessão do
implementador com `--session <ses_…>`.

O revisor normal usa o agente OpenCode `.opencode/agents/ac-revisor.md`, com papel `reviewer`:

```bash
python3 "$SKILL_DIR/scripts/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit US-377 --role reviewer --review-round 1 --prompt-file <prompt-review.md>
```

Use sessão nova a cada rodada, template Reviewer, sandbox somente leitura e
`--author-approved` na 3ª rodada (runbook §4). Confira `verification.match`, modelo, variante,
agente e worktree na exportação. Para verificar um papel externo, use o runner do papel
(`sk_opencode_runner.py verify` ou, com `runner: muse`, `sk_muse_runner.py verify`) com o mesmo
`--role`. Registre sessão, papel, rodada e evidência em
`queue[i].agents`. No perfil legado, o papel externo `reviewer_risk` mantém o mesmo procedimento.

Um papel externo pode usar o **runner Muse opcional** quando a spec confirmada traz
`{"model": "muse-ember-1.1", "effort": "high", "runner": "muse"}` — só nos papéis externos deste
harness (`implementer`, `reviewer_risk`; `implementer_risk`/`reviewer` no perfil por risco). Os
defaults do perfil não mudam: sem essa spec explícita, o papel segue OpenCode ou nativo. Implementador
e corretor rodam pelo `sk_muse_runner.py run` do mesmo papel, com a mesma regra de entrega do runner
OpenCode; o revisor roda somente leitura, com sessão nova por `--review-round`. Leia
[`runner-muse.md`](runner-muse.md).

### Agentes nativos e reconciliação

Lance o revisor de risco alto com `spawn_agent`, `fork_turns="none"`, modelo e esforço do
papel `reviewer_risk` e o handoff autossuficiente. Use um nome novo por rodada. Para papéis
nativos de perfis legados, use o modelo/esforço confirmado e retome o corretor com `followup_task`
quando ele for o implementador nativo.

Grave o `task_name` canônico devolvido e confira após a primeira resposta:

```bash
python3 "$SKILL_DIR/scripts/sk_codex_profile.py" agent --run "$RUN_DIR" --role reviewer_risk --agent /root/review_us_378_r1
```

O helper resolve o UUID pelo `session_meta.source.subagent.thread_spawn`, exige o orquestrador como pai
e compara todos os `turn_context` do subagente. `match: false` ou transcrição indisponível impede
usar o resultado. Registre UUID, task_name, modelo/esforço e evidência em `queue[i].agents`.
Todo handoff usa o caminho absoluto da worktree. Confira o diff e a branch onde o agente trabalhou.
O revisor nativo recebe mandato de somente leitura no prompt.

Na retomada, reconcilie com `list_agents` e o `status` do runner do papel externo da unidade
(`sk_opencode_runner.py status`, ou `sk_muse_runner.py status` com `runner: muse`) em
`--run "$RUN_DIR"`.
Aguarde agentes ativos. Se uma sessão sumir, reconcilie commits, branch e evidência antes de
relançar. Faça `sk_quota.py check` antes e depois de cada chamada.

### Árbitro (`arbiter` / `arbiter_risk`)

Ofereça o papel ligado na confirmação. Conte uma chamada por triagem contestada e uma por
unidade de risco alto para conferir critérios. Use o papel devolvido por `sk_codex_profile.py roles`
e lance novo subagente nativo de contexto frio a cada consulta (`fork_turns="none"`). O prompt
autossuficiente vem dos templates 4.1 e 4.2 de [`handoff-templates.md`](handoff-templates.md).
O orquestrador escreve o briefing de pré-voo no Codex.

Confira modelo e esforço com `sk_codex_profile.py agent --role <arbiter|arbiter_risk>`, como
no revisor nativo, e verifique `git status` na worktree. Registre a função do agente como
`arbiter` em `queue[i].agents`, com o papel de perfil efetivamente usado, motivo, UUID,
task_name, modelo/esforço e evidência. Registre a decisão em `queue[i].findings[].arbiter`.
O orquestrador decide e grava o estado conforme o [runbook](runbook-execucao.md#árbitro-papel-arbiter-quando-o-perfil-o-tiver).

Validação local: `python3 -B -m unittest discover -s .agents/skills/skipper/scripts/tests`.

## Codex — heartbeat na própria conversa

Entre etapas o orquestrador não espera o heartbeat: aguarda o término dos processos do run com
`sk_wait.py` em primeiro plano, no mesmo turno ([espera por evento](state-e-retomada.md#espera-por-evento-todos-os-harnesses)). O heartbeat abaixo é a rede de segurança
para queda da conversa.

Use a ferramenta `automation_update` do app com `kind: heartbeat`, associada à conversa atual.
A invocação explícita da skill autoriza essa retomada; a confirmação antes do init informa seu
funcionamento. Não crie conversa, cron de projeto, LaunchAgent ou processo que envie prompts por
fora do app. A disponibilidade de `automation_update` não prova que o agendamento já existe.

1. **Após init**, crie o heartbeat recorrente a cada 30 minutos pela ferramenta. O prompt salvo
   contém o caminho absoluto do run e o procedimento abaixo. Guarde nome, prompt, recorrência e
   ID retornados. Só depois do sucesso registre:

   ```bash
   python3 "$SKILL_DIR/scripts/sk_state.py" arm --run "$RUN_DIR" --automation-id <ID real> --session <UUID do orquestrador>
   ```

   O helper copia os scripts para `runtime/` e guarda `recovery.mode: heartbeat`, `automation_id`,
   `session`, limites e tentativas. Ele não agenda nada sozinho nem aceita cron Claude para Codex.
   Falha/ausência da ferramenta: preserve o estado, informe que não há proteção automática e
   pergunte ao autor se aceita retomada manual; não anuncie uma automação inexistente.

2. **Prompt do heartbeat** (substitua todos os caminhos e o ID pelo valor real antes de salvar):

   ```text
   Retome o run da skill skipper em <RUN_DIR absoluto>, nesta mesma conversa Codex.
   Primeiro execute python3 <RUN_DIR>/runtime/sk_state.py claim --run <RUN_DIR> --automation-id <ID> --quota-only.
   action=stop: pause esta automação e pare. Se o ID não corresponder, preserve a automação do run.
   action=skip com reason=quota: siga a seção Cota e pausa (Codex) da skill, entregando
   a espera ao hook Stop. Para outros skips, encerre o turno.
   action=continue: confira os avisos do guard e prossiga.
   Reconcilie com list_agents e o status do runner externo do papel (sk_opencode_runner.py ou, com runner: muse, sk_muse_runner.py) em --run <RUN_DIR>. Havendo agente ativo,
   aguarde seu retorno e evite duplicar agentes. Reconcilie a rodada de revisão externa sem retomar
   a sessão do revisor com --session.
   Execute o mesmo claim sem --quota-only. Para stop ou skip, aplique as regras acima.
   action=continue: releia a skill canônica, seu perfil Codex e CONTEXTO.md, confirme a sessão
   e o modelo/esforço com sk_codex_profile.py session --run <RUN_DIR> --unit <ID da unidade a retomar>.
   Se o modelo da unidade mudou (só sem orquestrador único), siga o procedimento de waiting_user deste perfil antes de retomar. Não escolha modelos nem responda perguntas do
   autor em nome dele. Preserve restrições e autorizações do run. Fique em silêncio enquanto
   o estado não mudar ou não houver ação útil; avise apenas conclusão, falha, mudança relevante
   ou necessidade de resposta do autor. waiting_user nunca retoma sem a resposta humana.
   ```

   O ID da automação só fica conhecido após a criação: atualize o prompt do mesmo ID para incluir
   o valor retornado antes do `arm` (preserve os demais campos). Nunca crie duplicata na retomada.

3. O `claim --automation-id` é serializado pelo mesmo lock do cron. Valida modo/ID/status **antes**
   de consultar cota. Se o hook já estiver encarregado da espera, devolve `skip/quota_hook`.
   Se o guard detectar um bloqueio, devolve `skip/quota`. `--quota-only` verifica cota sem reservar
   tentativa.
   Heartbeat recente ou cooldown devolvem `skip`; três retomadas sem progresso geram
   `waiting_user/watchdog_timeout`. Não toque no estado de outros runs.
4. Em `waiting_user`, `completed`, `aborted` ou pausa expressa, **pause a automação pelo ID**
   (`automation_update`, preservando seus campos). O estado também bloqueia claims caso um disparo
   já esteja em trânsito. Para pausa expressa, use `sk_state.py disarm --reason <pedido literal>`.
   Em conclusão/abandono registre o desarmamento; não use `disarm` para `waiting_user` transitório,
   pois a resposta humana posterior ainda retomará o mesmo run.
5. Ao continuar autorizado, reconcilie trabalho e agentes, confirme perfil, retorne a `running`,
   atualize o prompt da mesma automação se for de uma versão anterior, execute `arm` novamente
   para atualizar o runtime e aplique o guard de cota antes de reativar na cadência normal. Modelo diferente,
   sessão diferente ou resultado de agente sem evidência impede avançar e precisa de decisão do autor.

**Limites:** depende do app/host e do agendador; não acorda computador desligado, não contorna limite
do fornecedor nem garante execução exata a cada 30 minutos. Registros em disco permitem retomada
manual (`$skipper continuar`) se o app/heartbeat não estiver disponível. `status` continua
somente leitura. Um teste sintético de arm/claim não comprova que o agendador acordou a conversa;
o run só é anunciado protegido depois que a ferramenta confirmar o heartbeat ativo.

## Cota e pausa (Codex)

O adaptador usa `codex app-server --listen stdio://`, apenas `initialize`, `initialized` e
`account/rateLimits/read`; nunca `turn/start`. Prefere `rateLimitsByLimitId` e avalia `primary` e
`secondary` de todos os buckets reportados. Também é possível capturar a leitura nativa de
`get_usage_limits` com `capture --provider codex`. Reset vem em segundos.

### Preparação

O [.codex/hooks.json](../../../../.codex/hooks.json) registra o hook síncrono `Stop` do projeto. O
Codex só executa hooks de projeto habilitados e revisados. Confirme que o hook “Verificando pausa
por cota do projeto” aparece ativo e confiável em **Settings → Hooks** no app (ou `/hooks` no CLI).
Informe no pré-voo se a retomada automática por cota está disponível. Quem usa uma conversa já
aberta deve conferir se ela carregou o hook e atualizar o prompt de seu heartbeat ao migrar.

### Pausa sem turnos de modelo

Ao obter saída 10 de `check` ou `skip/quota` de `claim`:

1. Preserve o checkpoint e avise o autor sobre as janelas bloqueadas, percentuais e próximo horário
   de consulta (`heartbeat_schedule.wake_at` no resultado do guard). Termine o passo atômico em curso.
2. Pause o **mesmo** heartbeat com `automation_update` e confirme o estado `PAUSED`. Preserve ID,
   nome, destino, prompt e cadência de cinco minutos. Mantenha o run em `running`; a pausa é
   automática. Se a cota bloquear antes do primeiro `arm`, registre o heartbeat pausado e só
   depois arme a espera.
3. Com o hook confirmado, entregue a espera:

   ```bash
   python3 -B "$SKILL_DIR/scripts/sk_codex_quota.py" arm --run "$RUN_DIR"
   ```

   Se o comando tiver sucesso, encerre o turno com a frase impressa pelo comando na última linha
   da resposta, em texto simples. Ela é o sinal para o hook, que também confere o ID da conversa
   e o estado do run. Encerre a resposta imediatamente, sem sondar processos nem reagendar
   o heartbeat. Se o hook estiver indisponível, preserve o checkpoint e informe que a retomada
   será manual. Se a ferramenta falhar ao pausar o heartbeat, informe que podem ocorrer disparos
   da agenda anterior.

O hook lê o estado em fatias de até 60 segundos para observar cancelamentos. A primeira consulta
externa ocorre depois do reset mais tardio das janelas bloqueantes, com a margem do guard. Sem
reset confiável, ou se a cota seguir bloqueada, a próxima consulta segue o plano de reset/backoff
calculado pelo mesmo guard. O hook chama apenas os adaptadores de cota. A espera e as consultas
ocorrem antes de o Codex voltar a chamar o modelo.

### Retomada

Quando o guard liberar, o hook devolve uma continuação ao Codex **na mesma conversa**. Esse é
a primeira chamada de inferência desde a pausa. Confirme o vínculo e o checkpoint, comunique
eventuais avisos de cota e reative o heartbeat existente na cadência normal. Reconcilie agentes e
trabalho em andamento conforme o procedimento acima e retome. O hook não reserva uma tentativa de
recovery. O guard mantém a regra de liberação degradada com aviso se uma fonte ficar indisponível.

`waiting_user`, pausa expressa, conclusão, abandono e um novo `arm` prevalecem sobre o hook antigo.
Se precisar intervir enquanto o hook espera, interrompa o turno no app antes de enviar a orientação.
Se o app ou host encerrar o hook, ou a espera exceder quase oito dias, o checkpoint segue disponível
para `$skipper continuar`. Na retomada manual, reconcilie e registre `arm` para substituir
a espera anterior, cheque a cota com o heartbeat ainda pausado e reative-o depois de liberar.

[Hooks do Codex](https://learn.chatgpt.com/docs/hooks#stop).

## Revisão final e entrega Android

Após fechamento/sync/publicação/PR, use o protocolo de
[delivery-state.md](delivery-state.md) e o template `handoff-templates.md` §2.1. Nos runners oficiais,
`--final-review` identifica candidato/PR/SHA; no revisor nativo, use `review-final --start/--finish`.
Esse modo é separado das rodadas de correção limitadas acima. A referência canônica define triagem,
IDs de pedidos D-029/QA, invalidação, recuperação da main e compatibilidade com runs antigos.
