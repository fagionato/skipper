# Muse Code como orquestrador — perfil, probes, subagentes, retomada e cota

Leia se o harness orquestrador é o Muse Code. Leia junto
[`harness-e-modelos.md`](harness-e-modelos.md) (níveis, D1/D2, família e falhas),
[`cotas-e-pausa.md`](cotas-e-pausa.md) (contrato comum de cota) e, para os papéis
externos que o perfil usar, [`runner-opencode.md`](runner-opencode.md),
[`runner-codex.md`](runner-codex.md) e [`runner-muse.md`](runner-muse.md).
Use `S="$SKIPPER_DIR/scripts"`. Os resultados reais dos probes desta máquina estão em
`docs/probes/muse.md`; este arquivo é o contrato de uso do harness.

## Perfil padrão e efetivo (D2)

O perfil resolved com `sk_profiles.py resolve --harness muse` traz:

| Papel | Normal | Complexo |
|---|---|---|
| Orquestrador recomendado | `muse-ember-1.1` `high` | `muse-ember-1.1` `max` |
| Implementador/corretor | `opencode-go/deepseek-v4.1-flash` `max` (`runner: opencode`) | `gpt-6.2-sol` `medium` (`runner: codex`) |
| Revisor | `opencode-go/glm-5.3-flash` `max` (`runner: opencode`) | `opencode-go/deepseek-v4.1-flash` `max` (`runner: opencode`) |
| Árbitro | `gpt-6.2-sol` `medium` (`runner: codex`) | `opencode-go/glm-5.3` `high` (`runner: opencode`) |
| Fallback do implementador | — | — |

O Muse é o harness orquestrador e o Muse CLI não ganha papel nativo novo aqui: os papéis
externos rodam pelos runners do perfil. O orquestrador é sempre a sessão em que o autor
iniciou o run, com o modelo/esforço que ele escolheu (D2). Identifique a sessão pelo
`MUSE_SESSION_ID` exposto no ambiente da sessão (e a TUI mostra modelo e esforço
efetivos); gere o perfil com `sk_profiles.py resolve --harness muse --repo "$CANONICAL"
> "$TMPD/profile.json"` e confira o recomendado com:

```bash
python3 "$S/sk_profiles.py" check-orchestrator --harness muse \
  --model "muse-ember-1.1" --effort high [--queue-has-complexo] --repo "$CANONICAL"
```

O comando **nunca recusa** (`status: ok` ou `warn`); divergência vira aviso e siga com a
escolha do autor (a tabela traz o orquestrador **recomendado**; o efetivo é a sessão, D6).
O `init` exige `--effort` e grava `state.orchestrator` com `harness = "muse"`, sessão,
modelo/esforço efetivos e o perfil confirmado:

```bash
python3 "$S/sk_state.py" init --root "$ROOT" --scope "<escopo>" --kind phase \
  --canonical "$CANONICAL" --orchestrator-session "$MUSE_SESSION_ID" \
  --author-confirmation "<resposta literal do autor ao pré-voo>" \
  --harness muse --model "muse-ember-1.1" --effort high \
  --profile-file "$TMPD/profile.json"
```

Em toda invocação manual existente (`continuar`), detecte o modelo/esforço efetivo da
sessão (TUI/ambiente) e chame `sk_state.py orchestrator --run "$RUN_DIR" --harness muse
--session "$MUSE_SESSION_ID" --model "<modelo efetivo>" --effort "<esforço efetivo>"`
antes de `confirm-resume` (D5/D6).

`validate_profile` aceita o perfil `agents.muse`; modelo/esforço da sessão divergente
do recomendado só alerta (D2). O perfil gravado no run manda nos roles externos e nos
runners; modelo indisponível nunca é trocado em silêncio (§ Falha de
`harness-e-modelos.md`).

## Probes obrigatórios (tudo atrás de probe)

Antes do `init` e de armar a retomada, rode os probes baratos em diretório temporário
com o modelo normal (cada um imprime `{probe, ok, evidence, degraded_to}` e sai `0` se
ok, `1` se a capacidade não foi confirmada):

```bash
python3 "$S/sk_muse_probe.py" catalog
python3 "$S/sk_muse_probe.py" usage
python3 "$S/sk_muse_probe.py" continue
python3 "$S/sk_muse_probe.py" wake
python3 "$S/sk_muse_probe.py" session-tools
```

Ou `python3 "$S/sk_muse_probe.py" all --timeout 90` para todos. O subcomando
`session_tools` também aceita o alias `session-tools`. `ok: false` **nunca** vira
suposição: mostre o `degraded_to` e siga a degradação documentada.

| Probe | O que confirma | Se falhar (`ok: false`) |
|---|---|---|
| `catalog` | `muse exec --list-models` + `muse model-profile show <modelo> --effort <tier>` para os modelos do bloco `agents.muse` | pare e peça ao autor confirmar modelo/esforço antes do `init`; não invente suporte |
| `usage` | `muse usage --json` no schema 1 (`allowance.window`/`weekly` com `usedPercent`/`resetsAtMs`) | `sk_quota` usa amostra recente com aviso (nunca 0%) e o run prossegue degradado |
| `continue` | `muse exec --session-id <UUID>` repetido na mesma sessão mantém contexto | não trate sessão nova como continuação silenciosa; reconcilie pelo estado e pare para avisar o autor |
| `wake` | `muse session-message send --target <sessão TUI viva>` entrega e acorda a sessão (o probe tenta a partir de processo sem sessão remetente Muse verificada) | sem confirmação de injeção de mensagem: `session-message` não é usado como retomada; sentinela externa + aviso ao autor |
| `session_tools` | por evidência (`tool.result`/arquivo): `cron_create`/`cron_list`/`cron_delete` (criação/listagem/remoção confirmadas; disparo não observado), bash em segundo plano acordando após o turno, e hook de fim de turno | veja cada capacidade abaixo; o `ok` geral é `false` se qualquer uma faltar |

Resultado real nesta máquina (detalhe e saídas em `docs/probes/muse.md`) e decisões:

- **`catalog` ok**: `muse-ember-1.1` existe e o `model-profile` aceita os tiers de
  esforço; `agents.muse` usa `high` (normal) e `max` (complexo).
- **`usage` ok**: schema 1 legível; `sk_quota` já lê `muse usage --json`.
- **`continue` ok**: a continuação headless é `muse exec --session-id` (o `muse resume` é
  a TUI interativa e não serve de continuação headless).
- **`wake` falhou no contexto do probe** (`sender_unverified`): o envio parte de um
  processo Python sem sessão remetente Muse verificada; a recusa pode ser artefato desse
  contexto. Decisão: **não** contar com `session-message` na retomada; a degradação é
  sentinela externa + aviso ao autor.
- **`session_tools`**: `cron_create` ok (criou com `7,37 * * * *`, `cron_list` listou o
  job e `cron_delete` apagou; segundo `cron_list` vazio — **criação/listagem/remoção
  confirmadas; disparo não observado**), `background_wake` ok com `sleep 2` (bash em
  segundo plano concluiu depois do fim do turno e a sessão acordou com o resultado;
  duração longa não observada) e `end_of_turn_hook` ausente (sem ferramenta de hook
  conhecida; `muse.work_stop` não conta; `plugins list` vazio). Decisão: retomada
  primária pelo **cron da sessão** com sentinela externa armada como rede de segurança;
  espera e pausa de cota por processo em segundo plano; **não** usar hook.

Se `cron_create`/`cron_delete` falhar em outro ambiente, a retomada degrada para
sentinela externa + `session-message` **somente se o probe `wake` tiver passado**; senão
sentinela externa + aviso ao autor (é o caso desta máquina). Se `background_wake`
falhar, use `sk_wait.py` e a pausa de cota em primeiro plano (ver § Cota).

## Subagentes externos e espera por evento

Os papéis do perfil têm `runner` (`opencode`/`codex`); não há subagente nativo Muse no
perfil. Monte o prompt pelo template e lance o runner em segundo plano usando o bash
gerenciado do Muse (`muse.bash` com execução em segundo plano; o `tool.result` traz
`background_running` e o processo não deve ser sondado). A conclusão de comando em
segundo plano é entregue automaticamente como contexto e **acorda a sessão mesmo depois
de encerrar o turno** (confirmado pelo probe `background_wake` com `sleep 2`; duração
longa — minutos/horas de `sk_wait.py`/`sk_quota.py sleep` — não foi observada, use a
mesma primitiva mantendo a sentinela externa):

- Espere o processo externo com `sk_wait.py` em segundo plano, encerrando o turno em
  seguida; a saída do processo acorda a sessão com o evento:

  ```bash
  python3 "$S/sk_wait.py" --run "$RUN_DIR" --pid <PID> --timeout 540 --interval 5
  ```

  Saída `0` = ao menos um alvo terminou; `3` = teto de 540 s sem término (chame de
  novo); `20` = o run deixou de estar `running`; `2` = uso/ambiente. O `muse.monitor`
  pode observar eventos dentro do turno, sem polling.
- Se o probe `background_wake` falhar, rode `sk_wait.py` em **primeiro plano** (chamada
  bloqueante; o `muse.monitor` não substitui a espera) e registre a degradação.
- Os runners gravam evidência e sessão em `$RUN_DIR/evidence/` e
  `external-agents/` conforme a referência do runner; confira o perfil com o `verify`
  do runner e nunca aceite `match: false`. O cron/watchdog não é a cadência normal entre
  passos: é rede de segurança contra queda.

## Retomada automática — cron da sessão

Com o probe `cron_create` ok (criação/listagem/remoção confirmadas; disparo não
observado), depois do `init` e do primeiro `beat`, crie um cron recorrente **na sessão
do orquestrador** com o tool `muse.cron_create`, a cada 30 minutos **fora de
`:00`/`:30`** (`7,37 * * * *`) e que só age com a sessão **ociosa** (entre turnos; se
houver agente ativo, encerre o turno sem outra ação). Confira com `muse.cron_list` o id
e a expressão aceitos e registre com:

```bash
python3 "$S/sk_state.py" arm --run "$RUN_DIR" --cron-id <id-do-cron> \
  --session "$MUSE_SESSION_ID"
```

`arm` aceita `--cron-id` para harness `muse` (como no Claude Code), exige run
`running`, grava `recovery` (`mode: cron`, `cron_id`, `session`, `armed_at`,
`armed_at_epoch`, `attempts: 0`, defaults comuns `poll_seconds=1800`,
`stall_seconds=120`, `cooldown_seconds=300`, `max_attempts=3`) e copia os scripts para
`$RUN_DIR/runtime/`. O prompt do cron contém caminhos/IDs concretos e:

```text
[skipper] Retomada automática do run em <RUN_DIR>, cron <id>. Se algum agente do run
ainda estiver ativo (`python3 <RUN_DIR>/runtime/sk_opencode_runner.py status --run
<RUN_DIR>` com `active`, ou notificação pendente), encerre o turno sem outra ação. Caso
contrário rode `python3 <RUN_DIR>/runtime/sk_state.py claim --run <RUN_DIR> --cron-id
<id>`. `skip` → encerre o turno (quota não consome tentativa; se quota, siga a pausa).
`stop` → apague este cron, relate o motivo/pendência do state.json e encerre.
`continue` → carregue a skill skipper (se necessário), comunique avisos de
quota.warnings, confira o perfil/estado real e continue do checkpoint.
```

O `claim` decide `stop`/`skip`/`continue` pelas regras comuns de `state-e-retomada.md`
(cooldown, heartbeat recente `< stall_seconds`, `watchdog_timeout` após `max_attempts`
tentativas sem heartbeat novo e cota); `--quota-only` consulta cota sem reservar
tentativa. Na primeira invocação válida do cron, o `claim` grava
`recovery.first_claim_at`/`first_claim_epoch` e registra no `RUN_LOG.md`
`primeira execução do cron <id> registrada`. O disparo não foi observado pelo probe; por
isso a **sentinela externa continua armada mesmo com o cron** como rede de segurança:

```bash
nohup python3 "$RUN_DIR/runtime/sk_sentinel.py" --run "$RUN_DIR" >> "$RUN_DIR/sentinel.log" 2>&1 &
disown
```

Além da estagnação e da cota, a sentinela avisa quando não houve claim em **2× a
cadência** (`2 * poll_seconds`, 60 min no padrão) desde o mais recente entre o `arm` e o
último sinal de vida, sem `first_claim_epoch` e sem agente externo ativo (`cron_missed`),
degradando para aviso ao autor (`/skipper continuar`). Com a sessão ocupada o cron não
dispara, por isso atividade recente não conta como cron perdido. Em toda retomada e antes de operações
longas, confira `muse.cron_list`; se o cron tiver sumido, crie outro com o mesmo prompt
(novo id), rode `arm` de novo e remova o antigo (nunca dois crons do mesmo run). Ao entrar
em `waiting_user`, concluir ou abandonar, remova o cron; pausa expressa do autor usa
`sk_state.py disarm --run "$RUN_DIR" --reason "<pedido literal>"`.

**Degradação sem cron** (probe `cron_create`/`cron_delete` falhou ou cron sumiu sem como
recriar): não invente retomada. Ligue a sentinela externa (comando acima), que só
observa e notifica. Ela avisa quando não há sinal de vida por mais de `--stall` (padrão
3600 s), quando não há primeiro claim em 2× a cadência sem atividade recente/agente ativo
(`cron_missed`) ou quando o despertar de cota passou de `wake_at` + 600 s sem sinal de
vida (`quota_wake_missed`), com repetição em 2 h/6 h e saída após 24 h; uma por run
(`sentinel.lock/`). Se o probe `wake` tiver passado e o autor abrir a sessão, combine
`muse session-message send` com o aviso; **nesta máquina `wake` falhou no contexto do
probe (`sender_unverified`, sem remetente verificado)**, então a degradação é sentinela
externa **+ aviso ao autor** (o autor retoma com `/skipper continuar`). Sem canal de
notificação configurado, a sentinela só grava em `sentinel.log`: diga isso ao autor.

## Cota e pausa (Muse)

A regra comum de [`cotas-e-pausa.md`](cotas-e-pausa.md) vale inteira: pausa acima de
90%, janela curta e semanal, leitura indisponível = continuar com aviso, amostra de
300 s, saídas `0/10/20`, pausa não consome tentativas. O leitor Muse é
`muse usage --json` (probe `usage` ok; o leitor (`sk_quota.py`) já infere `muse` por
`orchestrator.harness`, `runner`/`provider`/`runtime` ou modelo `muse-*`):

```bash
python3 "$S/sk_quota.py" check --run "$RUN_DIR"
python3 "$S/sk_quota.py" capture --run "$RUN_DIR" --provider muse < leitura.json
```

Rode `check` antes de cada passo que chama modelo e depois do retorno; `check` devolve
`0` continuar (com warnings se degradado), `10` aguardar cota, `20` run parado/desarmado.
Saída `10`: feche o passo atômico, registre o checkpoint com
`sk_state.py log --run "$RUN_DIR" --tag quota "<checkpoint>"`, avise o autor (janelas,
percentual e horário previsto) e **não** rode `disarm`.

Com o probe `background_wake` ok, `sk_quota.py sleep` em segundo plano é a pausa sem
turnos de modelo (análogo ao Claude Code):

1. Remova o cron da sessão (`muse.cron_delete`/o registro correspondente) durante a
   pausa, para não acordar a sessão a cada 30 min.
2. Lance `python3 "$S/sk_quota.py" sleep --run "$RUN_DIR"` em **segundo plano** pelo bash
   gerenciado e encerre o turno; a saída do processo (`0` = `wake`, `20` = `stop`) chega
   como notificação e inicia o próximo turno (o mesmo mecanismo do probe
   `background_wake`).
3. No despertar: saída `20` → run parado/desarmado, encerre; saída `0` → releia a cota
   com `check` (nunca reuse a captura antiga). Ainda bloqueada (ex.: semanal) → repita
   o passo 2; liberada → crie o cron de novo, rode `arm`, confira a sentinela e faça a
   reconciliação antes de continuar.

Se o probe `background_wake` falhar, não há despertar confiável pelo fim do processo:
degrade a pausa — mantenha o run `running` pausado, remova o cron, use a sentinela
externa (`sk_sentinel.py`) para avisar no `wake_at` + 600 s e peça ao autor
`/skipper continuar`; nunca deixe o cron gastando turnos durante a pausa. Cota bloqueada
nunca autoriza troca de modelo, gasto extra ou fallback.

Métricas: `sk_metrics.py collect --run "$RUN_DIR" --unit <ID> --write` usa o ramo de
orquestrador Muse já existente (`session.jsonl` do store Muse; ausência vira `null` com
aviso, nunca estimativa). Regressões focadas em `scripts/tests/` (sem suíte completa):
`python3 -B -m unittest tests.test_sk_muse_probe tests.test_sk_state
tests.test_sk_profiles` a partir de `scripts/`.
