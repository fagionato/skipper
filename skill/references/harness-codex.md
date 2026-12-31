# Codex — perfil, subagentes, heartbeat e cota

Leia se o harness é Codex. Para papel com `runner: opencode` leia
[`runner-opencode.md`](runner-opencode.md); com `runner: codex` não há papel default neste harness
(o Codex é o harness nativo; override só o admite onde o validador permite), e com `runner: muse`
leia [`runner-muse.md`](runner-muse.md). A parte comum está em
[`harness-e-modelos.md`](harness-e-modelos.md); o contrato de cota nos três harnesses e no Muse
está em [`cotas-e-pausa.md`](cotas-e-pausa.md). Use `S="$SKIPPER_DIR/scripts"`.

## Perfil Codex e seleção de papéis

O perfil resolvido com `sk_profiles.py resolve --harness codex` traz:

| Papel | Normal | Complexo |
|---|---|---|
| Orquestrador recomendado | `gpt-6-luna` `high` | `gpt-6.2-sol` `medium` |
| Implementador/corretor | `opencode-go/deepseek-v4.1-flash` `max` (`runner: opencode`) | `gemini-helium` `xhigh` (`runner: antigravity`) |
| Revisor | `gemini-helium` `high` (`runner: antigravity`) | `gpt-6.2-sol` `high` (nativo) |
| Árbitro | `gpt-6.2-sol` `medium` (nativo) | `gpt-6.2-sol` `high` (nativo) |
| Fallback do implementador | — (não há fallback no Codex) | — |

A tabela e os overrides `[agents.codex.<nível>.<papel>]` são descritos em
[`harness-e-modelos.md`](harness-e-modelos.md). O `init --harness codex` exige `--profile-file`
(perfil confirmado), mas `--model`/`--effort` são os efetivos da sessão — a tabela só recomenda
(D6), e divergência vira aviso no `check-orchestrator`; a sessão é o UUID em `CODEX_THREAD_ID`.
Fila mista que peça orquestradores diferentes: no Codex, o default pronto é
`sk_codex_profile.py defaults --run-wide-orchestrator` (regra em `harness-e-modelos.md`
§ Orquestrador único do run).

- **Seleção por unidade (D1):** use `sk_codex_profile.py roles --run "$RUN_DIR" --unit <ID>` antes
  de lançar os papéis da unidade. Unidade complexa (`queue[i].risk == "alto"`, `[Opus]` ou fundação
  Android) seleciona `implementer_risk`, `reviewer_risk` e `arbiter_risk` (quando presente);
  normal seleciona `implementer`, `reviewer` e `arbiter`. O mesmo helper serve ao DSH.
- **Perfil efetivo do orquestrador:** rode `sk_codex_profile.py session --run "$RUN_DIR"
  [--unit <ID>]`. Ele lê `session_meta`/`turn_context` em `$CODEX_HOME/sessions` (padrão
  `$HOME/.codex/sessions`), exige que a sessão atual (`CODEX_THREAD_ID`) seja a do orquestrador
  gravada no estado e compara o último `turn_context` com o papel selecionado (`orchestrator` ou
  `orchestrator_risk` com `--unit`). A configuração global não prova o perfil da conversa aberta.
  `match: false` (saída 1) ou erro/saída 2 é divergência de perfil: pare por § Falha de
  [`harness-e-modelos.md`](harness-e-modelos.md), sem trocar modelo. No pré-voo, rode
  `sk_profiles.py check-orchestrator --harness codex --model "<modelo efetivo>" --effort
  "<esforço efetivo>" [--queue-has-complexo] --repo "$CANONICAL"` e siga a decisão D2 (a
  tabela é o orquestrador **recomendado**; o efetivo é a sessão, D6). No run novo, passe o
  modelo/esforço efetivos ao `init` (`--model` e `--effort` obrigatório); em toda invocação
  manual existente (`continuar`), detecte de novo e chame `sk_state.py orchestrator --run
  "$RUN_DIR" --harness codex --session "$CODEX_THREAD_ID" --model "<modelo efetivo>"
  --effort "<esforço efetivo>"` antes de `confirm-resume` (D5).
- **Família:** o `reviewer` usa Gemini pelo runner Antigravity; o `arbiter` e o `reviewer_risk` usam GPT
  nativo; no complexo, o implementador é Gemini pelo Antigravity, o revisor é GPT nativo e o árbitro é
  GPT nativo. Famílias distintas são recomendadas, mas não obrigatórias.

### Subagentes nativos

Papéis sem `runner` no perfil (por default `arbiter`, `arbiter_risk` e `reviewer_risk`; qualquer
outro papel se um override remover o runner) rodam em subagente nativo do Codex:

1. Lance com `spawn_agent` com `fork_turns="none"` (contexto frio), novo por rodada/chamada de
   revisor e árbitro. Injete o prompt autossuficiente montado por `sk_handoff.py render` a partir
   do template do papel (`handoff-templates.md` §2/§4) e, por não haver definição própria de
   agente, anteceda o preâmbulo comum montado do adaptador:

   ```bash
   python3 "$S/sk_preamble.py" show --config "$CANONICAL/.skipper.toml" \
     --role "<implementer|fixer|reviewer|arbiter>" --harness codex --model "<modelo do papel>"
   ```

   Os runners (`sk_codex_runner.py`/`sk_muse_runner.py`) injetam esse mesmo preâmbulo automaticamente;
   no subagente nativo, cole-o antes do handoff com o separador `---`, como o runner faz. O
   preâmbulo lê `[harness.codex] reviewer_may_run_tests` (padrão `false`) e falha fechado se
   faltar chave obrigatória do adaptador.
2. Grave o `task_name` canônico devolvido (ex.: `/root/review_<unidade>_r1`) e, após a primeira
   resposta, confira o perfil real com:

   ```bash
   python3 "$S/sk_codex_profile.py" agent --run "$RUN_DIR" --role reviewer_risk \
     --agent /root/review_<unidade>_r1
   # ou --id <UUID> quando o subagente não for um thread_spawn identificado pelo caminho
   ```

   O helper resolve o UUID por `session_meta.source.subagent.thread_spawn`, exige o orquestrador
   como pai e compara **todos** os `turn_context` do subagente (modelo, esforço). `match: false`
   ou transcrição ausente impede usar o resultado: pare por § Falha. Papel com runner externo é
   recusado por `agent` (saída 2); use o `verify` do runner do papel. Registre em
   `queue[i].agents` `role`, `profile_role` quando houver, `runner` (nativo: omita ou `codex`),
   `session` (UUID), `task_name`, `model`, `effort`, `started_at`, `ended_at`, `result_file` e
   `call` no árbitro. No `spawn_agent` nativo, o trabalho só vale quando o subagente devolve o
   relatório no formato pedido e o `git status`/diff na worktree conferem; revisor e árbitro não
   alteram a worktree.
3. Revisor nativo de risco alto: confira a worktree limpa (`git -C "$WT" status --short` vazio)
   antes de lançar; o mandato de somente leitura vem no prompt. Árbitro nativo: mesma regra, nova
   instância por chamada/rótulo (`triagem-r1`, `criterios`, `prevoo`), sem herdar contexto do
   revisor nem do implementador.
4. Correção: se o implementador for nativo (perfil sem `runner: opencode`), continue a sessão dele
   com `followup_task` enviando os achados aceitos; se não for possível, abra novo `spawn_agent`
   com os achados e o estado real da worktree. Em perfil default o implementador é externo
   (runner OpenCode) e a correção continua a sessão `ses_…` dele no runner.

### Runners externos no Codex

Com `runner` no papel (default: `implementer`/`reviewer` no OpenCode; `implementer_risk` no
complexo também OpenCode), lance pelo runner correspondente conforme
[`runner-opencode.md`](runner-opencode.md) (ou [`runner-muse.md`](runner-muse.md) quando o perfil
confirmado trouxer `runner: muse` explicitamente). Exemplos do fluxo:

```bash
python3 "$S/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role implementer --prompt-file "$RUN_DIR/prompts/<ID>-coder.md"
# correção: mesma sessão e template Fixer
python3 "$S/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role implementer --session <ses_…> --prompt-file "$RUN_DIR/prompts/<ID>-fixer.md"
# revisor normal/risco: sessão nova, rodada reservada com review-begin
python3 "$S/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role reviewer --review-round 1 --prompt-file "$RUN_DIR/prompts/<ID>-review-r1.md"
```

Antes de chamar um revisor externo, reserve a rodada com `sk_state.py review-begin --run
"$RUN_DIR" --unit <ID> [--author-approved "<literal>"]`; o runner confere a reserva, grava
`launched_at` e exige `--review-round`. A rodada 3 (ou a extra habilitada por
`delivery.review_extra_with_author`) só aceita `--author-approved` igual à resposta literal
registrada na pergunta dedicada `review_extra` (`ask-extra-round` + `resume --answer-file`, D7;
"continue"/resposta de `resume_confirm` nunca vale); sem ela o runner recusa (saída 2) e a
questão volta ao autor. Em unidade `android`, acrescente ao
`run` do implementador o bloco de toolchain de `handoff-templates.md` §0.2 /
`runbook-execucao.md` §3; sem toolchain, pare e reporte.

**Espera por evento:** subagente nativo notifica o término sozinho; para processo externo, lance o
runner em segundo plano e aguarde o PID em primeiro plano com `sk_wait.py` (chamadas de até 540 s):

```bash
python3 "$S/sk_wait.py" --run "$RUN_DIR" --pid <PID> [--timeout 540] [--interval 5]
```

Saída `0` = terminou; `3` = teto da chamada, chame de novo; `20` = run deixou de estar `running`;
`2` = uso/ambiente. O heartbeat de uma hora abaixo é rede de segurança contra queda, nunca a
cadência entre passos. Na retomada/reconciliação, confira agentes ativos com
`sk_opencode_runner.py status --run "$RUN_DIR"` (registro compartilhado pelos runners) e
`list_agents` para nativos; não duplique sessão ativa e reconcilie branch/commits antes de
relançar após `lost`.

## Heartbeat na própria conversa

Entre etapas não espere pelo heartbeat: aguarde o término dos processos/agentes como acima. O
heartbeat é a rede de segurança para queda da conversa e depende do app/host/scheduler; não crie
conversa, cron de projeto, LaunchAgent nem processo que envie prompts por fora do app. A simples
existência da ferramenta de automação não prova que o agendamento existe.

1. Depois do `init`, crie o heartbeat recorrente **a cada uma hora** pela ferramenta de automação
   do app, ligado à conversa atual (RRULE `FREQ=HOURLY;INTERVAL=1`). Use essa cadência por padrão,
   sem pedir confirmação adicional. O prompt salvo contém o run absoluto e o procedimento abaixo.
   Guarde nome, prompt, recorrência e ID retornados. Só depois do sucesso registre:

   ```bash
   python3 "$S/sk_state.py" arm --run "$RUN_DIR" --automation-id <ID> --session "$CODEX_THREAD_ID"
   ```

   `arm` exige run `running`, `--automation-id` no Codex, sessão igual à do orquestrador, copia os
   scripts para `$RUN_DIR/runtime/` e grava `recovery.mode: heartbeat` e
   `recovery.poll_seconds: 3600`. A ferramenta do app é responsável pelo agendamento. Se a
   ferramenta falhar ou estiver indisponível, preserve o estado, informe que a proteção automática
   está indisponível e pergunte ao autor se aceita retomada manual.

2. **Prompt do heartbeat** (troque caminhos/IDs pelos valores reais):

   ```text
   [skipper] Retome o run em <RUN_DIR>, nesta mesma conversa Codex.
   Execute primeiro: python3 <RUN_DIR>/runtime/sk_state.py claim --run <RUN_DIR>
   --automation-id <ID> --quota-only.
   action=stop: pause esta automação e pare (se o ID não corresponder, preserve a do run).
   action=skip com reason=quota ou quota_hook: siga a seção Cota e pausa (Codex) da skill
   skipper; para os demais skips, encerre o turno.
   action=continue: confira os avisos do guard e prossiga.
   Reconcilie com list_agents e `python3 <RUN_DIR>/runtime/sk_opencode_runner.py status --run
   <RUN_DIR>` (ou o status do runner do papel, se o perfil usar Muse/Codex externo). Havendo agente
   ativo, aguarde o retorno e não duplique agentes. Não retome sessão de revisor externo.
   Execute o mesmo claim sem --quota-only. Para stop/skip, aplique as regras acima.
   action=continue: releia a skill canônica, o perfil e o CONTEXTO.md, confirme a sessão/modelo/
   esforço com `python3 <RUN_DIR>/runtime/sk_codex_profile.py session --run <RUN_DIR> --unit <ID>`.
   Se o modelo da unidade mudou (só sem orquestrador único), trate como divergência de perfil e
   pare; não escolha modelos nem responda perguntas do autor em nome dele. Preserve restrições e
   autorizações do run. Fique em silêncio enquanto o estado não mudar ou não houver ação útil;
   avise apenas conclusão, falha, mudança relevante ou necessidade de resposta do autor.
   waiting_user nunca retoma sem resposta humana.
   ```

   O ID da automação só existe depois de criado: atualize o prompt do mesmo ID para incluir o
   valor retornado antes do `arm`, preservando os demais campos; nunca crie duplicata na retomada.

3. O `claim` (com e sem `--quota-only`) segue o contrato comum de
   [`state-e-retomada.md`](state-e-retomada.md) § `arm`, `claim` e retomada automática (status,
   modo/ID, heartbeat recente, cooldown, limite de tentativas e `watchdog_timeout`); com o ticket
   do hook `Stop` pendente devolve `skip`/`quota_hook`, e bloqueio de cota devolve
   `skip`/`quota` (ver `cotas-e-pausa.md` § Codex). `--quota-only` não reserva tentativa e o
   `claim` nunca faz `beat`; o orquestrador que retoma registra progresso/beat.

4. Em `waiting_user`, `completed`, `aborted` ou pausa expressa do autor, **pause a automação pelo
   ID** na ferramenta do app, preservando os campos; pausa expressa usa também
   `sk_state.py disarm --run "$RUN_DIR" --reason "<pedido literal>"` (ver a semântica de `disarm`
   e de `waiting_user` em `state-e-retomada.md`; não use `disarm` para `waiting_user` transitório).
   Em conclusão/abandono registre o desarmamento/remoção da automação; `waiting_user` não consome
   mais nada até `resume`.

5. Ao continuar autorizado, reconcilie trabalho e agentes, confirme o perfil, retorne a `running`,
   atualize o prompt da mesma automação se for de versão anterior e ajuste a recorrência para
   uma hora se estiver diferente. Se o run ainda não tiver automação, siga o passo 1. Rode
   `arm` de novo para atualizar o runtime, aplique o guard de cota antes de reativar e retome
   do checkpoint. Modelo diferente, sessão diferente ou resultado de agente sem evidência
   exige decisão do autor antes de avançar.

**Limites:** o heartbeat depende do app/host; não acorda computador desligado, não contorna limite
do fornecedor nem garante execução exata a cada hora. Os registros em disco permitem retomada
manual (`$skipper continuar`) se o app não disparar. Um teste sintético de `arm`/`claim` não prova
que o agendador acordou a conversa; só anuncie o run protegido depois que a ferramenta confirmar o
heartbeat ativo.

## Cota e pausa (Codex)

A regra comum (`> 90%` pausa, janelas curta/semanal, saídas `0/10/20`, amostra 300 s) está em
[`cotas-e-pausa.md`](cotas-e-pausa.md). A leitura do Codex usa `codex app-server --listen stdio://`
(só `initialize`/`account/rateLimits/read`, nunca turno de modelo) e normalmente é chamada pelo
próprio `sk_quota.py check`; o `capture --run "$RUN_DIR" --provider codex < leitura.json` aceita a
leitura nativa `get_usage_limits` e `check --capture codex` captura e avalia na mesma chamada.
Nenhuma fonte no run (orquestrador ou papel de runner) fica sem guard: `sources_for` marca `codex`
quando o harness é Codex ou quando um papel usa `runner: codex`; os runners
(`sk_opencode_runner.py`/`sk_codex_runner.py`) chamados pelo código também checam a cota antes de
iniciar o modelo e saem 10
(`quota_paused`) sem acionar fallback.

### Preparação do hook Stop

O hook síncrono `Stop` é registrado **uma vez, no arquivo do usuário**
(`~/.codex/hooks.json`, ou `$CODEX_HOME/hooks.json`) e vale para todos os projetos; **não** crie
`.codex/hooks.json` em cada repositório. Fora de um projeto com `.skipper.toml` o script sai em
silêncio; adaptador inválido continua sendo erro. O Codex roda o hook no diretório da sessão. O
`/skipper doctor` confere o arquivo do usuário e oferece o comando que o grava preservando os outros
hooks. Um hook antigo do Skipper no repo pode ser removido (os dois rodam juntos e a trava por run
impede espera duplicada). Use o caminho **absoluto literal** do script na
instalação do Skipper (não copie variável não expandida para o `hooks.json`: o hook roda em shell
novo, sem as variáveis de ambiente da sessão, e falharia em silêncio). Obtenha o diretório real a
partir do `SKILL.md` instalado (o symlink leva ao repositório clonado):

```bash
SKILL_DIR="$(python3 -c 'import os,sys; print(os.path.dirname(os.path.realpath(sys.argv[1])))' "<caminho-instalado-do-SKILL.md>")"
SKIPPER_DIR="$(dirname "$SKILL_DIR")"
printf '%s\n' "$SKIPPER_DIR/scripts/sk_codex_quota.py"
```

Copie o caminho absoluto impresso para a entrada do hook no arquivo do usuário; exemplo (troque
`/caminho/absoluto/do/skipper` pelo caminho real impresso):

```json
{
  "hooks": {
    "Stop": [
      {
        "hooks": [
          {
            "type": "command",
            "command": "python3 -B \"/caminho/absoluto/do/skipper/scripts/sk_codex_quota.py\" hook --wait-seconds 690000",
            "timeout": 691200,
            "statusMessage": "Verificando pausa por cota do Skipper"
          }
        ]
      }
    ]
  }
}
```

`--wait-seconds` e `timeout` são em **segundos**: `690000` s de espera máxima (~8 dias) e
`timeout: 691200` s (8 dias) para o processo do hook não ser morto antes da espera. O Codex só
executa hooks habilitados e revisados (confiança pedida uma vez por hook): confirme que ele aparece ativo em Configurações →
Hooks no app (ou `/hooks` no CLI). Informe no pré-voo se a retomada automática por cota está
disponível; conversa já aberta precisa carregar o hook e o autor deve atualizar o prompt do
heartbeat ao migrar.

### Pausa sem turnos de modelo (saída 10 ou `claim` skip/quota)

1. Preserve o checkpoint e avise o autor sobre as janelas bloqueadas, percentuais e próximo
   horário de consulta (`quota.heartbeat_schedule.wake_at` do resultado do guard). Termine o passo
   atômico em curso.
2. Pause o **mesmo** heartbeat pela ferramenta do app e confirme o estado `PAUSED`, preservando ID,
   nome, destino, prompt e cadência. Mantenha o run `running`: a pausa é automática, não `disarm`.
   Se a cota bloquear antes do primeiro `arm`, registre o heartbeat pausado e só então arme a
   espera.
3. Com o hook confirmado, entregue a espera:

   ```bash
   python3 -B "$S/sk_codex_quota.py" arm --run "$RUN_DIR"
   ```

   `arm` exige run Codex desta sessão (`CODEX_THREAD_ID` igual ao orquestrador), já armado em
   heartbeat e pausado por cota; grava um ticket em `recovery.quota_hook` e imprime a frase exata
   da pausa (o helper detalha o formato em `cotas-e-pausa.md` § Codex). O run precisa estar na
   raiz de execuções que o hook enxerga (`state_root` do adaptador ou `SKIPPER_EXEC_ROOT`);
   `--root` fora dessa raiz faz o `arm` falhar fechado:

   ```text
   Aguardando a renovação da cota do Skipper (<projeto>).
   ```

   Se o comando tiver sucesso, **encerre o turno** com essa frase como última linha não vazia da
   resposta, em texto simples, com o nome do projeto normalizado que ele imprimiu. Ela é o sinal
   para o hook, que também confere o `session_id` da conversa e o estado do run. Não sonde
   processos nem reagende o heartbeat nesse turno. Se o hook estiver indisponível, preserve o
   checkpoint e informe que a retomada será manual; para interromper uma espera do hook, interrompa
   o turno no app antes de orientar o autor. Se a ferramenta falhar ao pausar o heartbeat, informe
   que podem ocorrer disparos da agenda anterior.

O hook lê o estado em fatias de até 60 s e espera sem chamar modelo; a primeira consulta externa
ocorre depois do reset mais tardio das janelas bloqueantes, com a margem do guard e o backoff
15/30/60 min quando o reset é desconhecido. Ao liberar, remove o ticket e devolve
`{"decision":"block","reason":...}` pedindo a retomada do checkpoint e a reativação do heartbeat;
no teto de espera devolve `{"continue":false,"stopReason":"Tempo máximo da espera por cota
atingido. Use $skipper continuar."}`. Em erro de protocolo o hook sai 1 para evitar loop. O hook não
reserva tentativa de recovery; `claim` com ticket pendente devolve `skip/quota_hook`.

### Retomada

Quando o guard liberar (pelo retorno do hook ou por nova consulta), a primeira inferência é a
continuação na mesma conversa. Confirme o vínculo, o perfil e o checkpoint, comunique eventuais
avisos de cota, reative o heartbeat na cadência normal e reconcilie agentes/trabalho antes de
retomar. `waiting_user`, pausa expressa, conclusão, abandono e um novo `arm` prevalecem sobre um
hook antigo; se precisar intervir enquanto o hook espera, interrompa o turno no app antes de enviar
a orientação. Se o app/host encerrar o hook ou a espera exceder quase oito dias, o checkpoint segue
disponível para `$skipper continuar`; na retomada manual, reconcilie, registre `arm` para substituir
a espera anterior, confirme a cota com o heartbeat ainda pausado e reative-o depois de liberar.
Cota bloqueada nunca troca modelo, não gera fallback e não consome tentativa de recovery.
