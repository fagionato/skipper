# OpenCode — perfil, subagentes, watchdog e cota

Leia se o harness é OpenCode. Implementador e revisores são subagentes nativos do OpenCode; o
árbitro roda pelo [`runner-claude.md`](runner-claude.md) (default) ou, se o autor escolher o
sandbox do Codex, por [`runner-codex.md`](runner-codex.md). Modelo Claude no OpenCode nunca roda
pelo provider do OpenCode; modelo da OpenAI nunca roda pelo provider do OpenCode. A parte comum
está em [`harness-e-modelos.md`](harness-e-modelos.md); o contrato de cota em
[`cotas-e-pausa.md`](cotas-e-pausa.md). Use `S="$SKIPPER_DIR/scripts"`.

## Perfil OpenCode

Cada papel tem modelo para risco normal e para risco alto; o perfil resolved com
`sk_profiles.py resolve --harness opencode` traz:

| Papel (chave do perfil) | Normal | Complexo |
|---|---|---|
| Orquestrador recomendado (`orchestrator`) | `opencode-go/deepseek-v4.1-flash` `high` | `opencode-go/deepseek-v4.1-flash` `max` |
| Implementador/corretor (`implementer`/`implementer_risk`) | `opencode-go/deepseek-v4.1-flash` `max` (nativo) | `gemini-helium` `xhigh` (`runner: antigravity`) |
| Revisor (`reviewer`/`reviewer_risk`) | `gemini-helium` `high` (`runner: antigravity`) | `opencode-go/deepseek-v4.1-flash` `high` (nativo) |
| Árbitro (`arbiter`/`arbiter_risk`) | `claude-sonnet-5-5` `high` (`runner: claude`) | `claude-opus-5-5` `high` (`runner: claude`) |
| Fallback do implementador | `gemini-helium` `high` (`runner: antigravity`) | — (`waiting_user`) |

Regras do perfil e da seleção:

- **Orquestrador:** é a sessão atual com o modelo/esforço dela (D6); a tabela é o
  **recomendado**. Rode o pré-voo com `sk_profiles.py check-orchestrator --harness opencode
  --model "<modelo efetivo>" --effort "<esforço efetivo>" [--queue-has-complexo] --repo
  "$CANONICAL"` e siga a decisão D2 (aviso, nunca recusa). No complexo a recomendação é
  `max`; se o autor mantiver `high`, registre o aviso e siga. No run novo, grave
  `--model`/`--effort` efetivos no `init`; em toda invocação manual existente (`continuar`),
  detecte de novo e chame `sk_state.py orchestrator --run "$RUN_DIR" --harness opencode
  --session "<sessão>" --model "<modelo efetivo>" --effort "<esforço efetivo>"` antes de
  `confirm-resume` (D5).
  Fila mista que peça orquestradores diferentes: ver `harness-e-modelos.md` § Orquestrador único do
  run.
- **D1:** unidade complexa (`queue[i].risk == "alto"`, `[Opus]` ou fundação Android) usa
  `implementer_risk` e `reviewer_risk` (e `arbiter_risk`, se houver); normal usa `implementer` e
  `reviewer`. O iOS `[Opus]` da spec sobe os dois papéis de risco; no Android os marcadores
  `fundação`/`[Opus]` do texto também sobem os dois (regra do parser descrita em
  `harness-e-modelos.md`). `fundação` Android não muda o orquestrador.
- **Famílias cruzadas:** `implementer` DeepSeek tem `reviewer` Gemini; `implementer_risk` Gemini tem
  `reviewer_risk` DeepSeek; o árbitro é Claude pelo runner Claude (ou Codex, se override). Famílias distintas são recomendadas, mas não obrigatórias (`harness-e-modelos.md`).
- **Árbitro:** o papel é opcional e não tem default nativo com Claude; o `init` recusa modelo
  Claude no OpenCode sem `runner: claude` (e recusa `opencode/claude-*` ou `opencode-go/claude-*`).
  O perfil default já usa `runner: claude` no `arbiter`/`arbiter_risk`; a alternativa de override
  com sandbox do Codex é `runner: codex` com modelo GPT sem provider, aceita em `arbiter` e
  `arbiter_risk` (no OpenCode `runner: opencode` continua recusado no próprio harness). Para
  `arbiter_risk` também vale `runner: claude`, com modelo Claude sem provider e esforço em
  `low|medium|high|xhigh|max`. Se `check-orchestrator` devolver
  `arbiter_writes_briefings: true` (típico quando o árbitro Claude é mais forte que o orquestrador),
  o árbitro escreve os briefings do pré-voo pelo template `§4.3`; você confere antes de apresentar.
  Sem `arbiter` no perfil, o orquestrador escreve os briefings e rejeitar blocker continua exigindo
  o autor.
- **Fallback:** só existe no nível normal e só em unidade sem `[Opus]` e sem fundação Android. Usa
  `gemini-helium` `high` pelo runner Antigravity (provider diferente do primário `opencode-go`); a
  família repete a do revisor normal, custo aceito na D35. Unidade complexa nunca passa pelo fallback: falha de capacidade vai a
  `waiting_user` (`other`) com evidência, sem rebaixar risco nem trocar modelo em silêncio.
- **Overrides:** `[agents.opencode.<normal|complexo>.<papel>]` em `$CANONICAL/.skipper.toml`,
  validados por `sk_config.py --repo "$CANONICAL"`; o runner OpenCode só é aceito para papéis
  externos permitidos pelo validador (no harness OpenCode os papéis nativos não usam
  `runner: opencode`). Override pontual do run (`sk_profiles.py resolve --override ...` com
  motivo explícito) também não altera tabela/adaptador. Para tornar nativo um papel que por default
  usa runner (revisor normal, implementador complexo, fallback), inclua `runner=` vazio; no harness OpenCode um papel nativo
  (sem `runner`) pode ter família desconhecida (`unknown:<prefixo>`) se o `check_model` do
  OpenCode validar modelo e esforço em `low|medium|high|xhigh|max`. Confirme o perfil na
  tabela apresentada ao autor antes do `init`.

Confira o perfil efetivo sempre que o harness expuser o modelo/variante da sessão ou do subagente
(o OpenCode não tem helper de transcrição do orquestrador nem dos subagentes nativos); divergência
→ `waiting_user` (`other`), conforme § Falha de `harness-e-modelos.md`. Para o árbitro externo, a
prova é a `verification` do runner (`runner-claude.md`/`runner-codex.md`).

## Subagentes e lançamento

- **Nativos (por default `implementer` e `reviewer_risk`; os papéis com `runner: antigravity` seguem
  [`runner-antigravity.md`](runner-antigravity.md)):** use a
  ferramenta nativa `subagent` no formato
  `subagent(agent="general", model="<provider/model>", prompt=...)`, passando **sempre** o modelo
  explicitamente (o subagente pode herdar o do pai) e a variante do perfil; quando o harness expuser
  as definições do Skipper, use a definição do papel em `.opencode/agents/` ou no diretório global
  de agentes (`~/.config/opencode/agents`; `$XDG_CONFIG_HOME/opencode/agents`) no campo `agent`:
  `agents/opencode/` traz `skipper-implementador.md`, `skipper-revisor.md` e `skipper-arbitro.md` (o
  último é usado quando o runner OpenCode externaliza esse papel). As definições não fixam o
  modelo: resolva IDs `provider/model` e variantes no catálogo do OpenCode em execução (por exemplo
  `opencode models`); não presuma que `max`/`high` existam para qualquer modelo. O prefixo dos
  agentes vem de `[harness.opencode] agent_prefix` (`skipper` padrão, `ac` para convivência legada).
  O revisor e o árbitro nativos são sessão nova por rodada/chamada; o corretor continua a sessão do
  implementador. Registre `session`, `role`, `runner` (omitido ou `opencode`), `model`,
  `variante`/`effort`, `started_at`, `ended_at`, `mission` (≤50 caracteres), `result_file` e `call`
  quando houver em `queue[i].agents`.
- **Interrupção ambígua no OpenCode:** `Tool execution interrupted` (ou a queda do turno do
  orquestrador) pode devolver o controle com a sessão filha **ainda viva e escrevendo**; o
  subagente da chamada interrompida não tem cancelamento observável. Trate o relançamento como
  risco de duas sessões na mesma worktree: confira `git status`/`git log` duas vezes com intervalo;
  se a árvore estiver avançando, espere o relatório; só lance de novo quando a worktree estiver
  parada. Nunca mantenha dois implementadores ativos na mesma worktree.
- **Árbitro externo (default `runner: claude`):** prompt do template §4 (`triagem-r1`, `criterios`,
  `prevoo`) num arquivo, uma chamada por rótulo, sessão nova; lance o runner em segundo plano
  (`run_in_background: true` quando o harness/cliente oferecer; o processo é iniciado em background)
  e aguarde por evento — a espera em primeiro plano com `sk_wait.py` na seção abaixo pressupõe o
  processo já lançado em segundo plano. Leia [`runner-claude.md`](runner-claude.md) para probe,
  flags e verificação. Com override `runner: codex`, leia [`runner-codex.md`](runner-codex.md). O
  registro compartilhado aparece em `sk_opencode_runner.py status --run "$RUN_DIR"` (ver
  `runner-opencode.md`). Rótulo já concluído é reconciliado, nunca relançado.
- **Espera por evento:** subagente nativo devolve/notifica o término pelo próprio harness. Para
  processo externo (árbitro runner, comando longo), aguarde o PID por evento em primeiro plano com
  `sk_wait.py`:

  ```bash
  python3 "$S/sk_wait.py" --run "$RUN_DIR" --pid <PID> [--timeout 540] [--interval 5]
  ```

  Saída `0` terminou; `3` teto da chamada (chame de novo); `20` run deixou de estar `running`; `2`
  uso/ambiente. O watchdog de 30 min abaixo é rede de segurança para queda da sessão, não a
  cadência normal entre passos.
- **Pré-voo/papéis externos:** antes do `init`, rode o `probe` do runner de cada papel externo
  usado pela fila (modelo/variante/risco do perfil confirmado) e mostre o resultado; `ok: false`,
  saída 2 ou quota bloqueada (`10`) pedem decisão do autor antes de criar run. Nunca troque o
  modelo do papel em silêncio.

## Watchdog externo de retomada

O OpenCode não tem cron/heartbeat de sessão; a retomada automática é feita por um processo externo
sem modelo, com lock próprio (`watchdog.lock/`) e log em `$RUN_DIR/watchdog.log`. Inicie logo
após o `init` e **religue depois de cada retomada** que você fizer:

```bash
nohup bash "$S/watchdog.sh" "$RUN_DIR" >> "$RUN_DIR/watchdog.log" 2>&1 &
disown
```

Uso e flags: `watchdog.sh <run-dir> [--poll 1800] [--stall 600] [--cooldown 600] [--max-hours 24]
[--dry-run] [--once]`.

- Enquanto `status == running`, a cada `--poll` (padrão 1800 s) ele chama primeiro
  `sk_quota.py check --run "$RUN_DIR"`. Se a cota está bloqueada (saída `10`), ele não injeta
  retomada, registra e volta a dormir; a espera de cota não conta como estagnação do run, e quando
  a cota libera ele zera a ociosidade e o cooldown. Saída `20` (run parado/desarmado) encerra o
  watchdog. Se houver `waiting` de limite/cota (`quota_wait`/`rate_limit`) com
  `reset_at_epoch` no futuro, ele também não injeta retomada antes do reset; ao retomar depois
  do reset, limpa a espera expirada e injeta o prompt para continuar do checkpoint (ver
  [`cotas-e-pausa.md`](cotas-e-pausa.md) § Limite/cota no meio do passo).
- Depois consulta `/api/session/active` da API local do OpenCode: se a sessão
  `orchestrator.session_id` estiver ativa (ocupada), nada é feito e a ociosidade é zerada. Quando a
  sessão fica **ociosa** além de `--stall` (padrão 600 s) com o heartbeat também parado além de
  `--stall`, respeitando `--cooldown` (padrão 600 s) desde a última tentativa, injeta um prompt de
  retomada na própria sessão via `POST /api/session/<id>/prompt`, com anexo da skill `skipper` e
  fallback sem anexo se a sessão não registrar a skill; o texto manda ler `state.json` e
  `RUN_LOG.md`, reconciliar git/PR e continuar sem pedir confirmação, carregando a skill se
  necessário. Registra `watchdog.last_resume_at`/`watchdog.resumes` e o log.
- Lock por `mkdir` atômico impede dois watchdogs no mesmo run; se o PID do lock morrer, assume o
  lock. `--once` faz uma passagem e sai; `--dry-run` registra o que faria sem injetar, sem alterar
  `quota` (não use como proteção real).
- Sai sozinho quando o status deixa de ser `running` (`waiting_user`, `error`, `completed`,
  `aborted`); depois de `--max-hours` (padrão 24 h) de estagnação contínua sem heartbeat novo,
  desiste gravando `error` `step: watchdog_timeout`, notifica e sai com 20. Se a sessão não existe
  mais (`not found`/`404`) em 3 tentativas seguidas, grava o mesmo `error` com aviso para abrir nova
  sessão e usar `/skipper continuar`. Se a API local estiver indisponível, apenas registra e tenta
  no próximo ciclo.
- **Pausa expressa do autor** (`"pausa o run"`): `sk_state.py disarm --run "$RUN_DIR" --reason
  "<pedido literal>"`; `check` passa a sair `20` (`recovery_disarmed`) e o watchdog encerra. Não use
  `disarm` para `waiting_user` transitório: apenas pare o turno e, ao retomar, reinicie o watchdog
  (o processo que saiu em `waiting_user` não volta sozinho). Em conclusão/abandono, o watchdog sai
  pelo status.

### Cota e pausa no OpenCode

A pausa usa o mesmo guard comum (`cotas-e-pausa.md`): `> 90%` em qualquer janela pausa; a fonte
`opencode` é inferida do harness/modelos `opencode-go/...` ou `runner: opencode`. `sk_quota.py
check` consulta `/api/experimental/usage/limits` via `opencode api get`; se o endpoint falhar/404
ou a leitura vier inválida, cai para a amostra recente com aviso — nunca 0% e nunca neutraliza fonte
conhecida bloqueada. O guard não precisa de `quota sleep` neste harness: o próprio watchdog é a
espera sem turnos (ele não chama modelo) e, quando a cota libera, injeta a retomada. Ao detectar
saída `10` no seu passo, feche o passo atômico, registre checkpoint no log e avise o autor; não
deixe o turno em espera ocupada nem chame modelo durante a pausa. O `sk_opencode_runner.py`, também
consulta a cota antes de lançar e sai `10` (`quota_paused`) sem iniciar modelo, inclusive no
`probe` pré-init; cota bloqueada nunca aciona fallback. Em conclusão/abandono/`waiting_user`,
o watchdog para; a pausa manual (`disarm`) prevalece sobre a automática.

## Limites e fallback

- **Fallback do implementador normal:** se o implementador primário falhar **por capacidade**
  (crédito/saldo, `provider.quota`, provider/modelo indisponível ou `opencode` sem resposta) e a
  unidade não for complexa nem `[Opus]`/fundação Android, e o autor tiver pré-autorizado o fallback
  na confirmação, lance `sk_antigravity_runner.py run --role implementer_fallback`
  (`gemini-helium` `high`; [`runner-antigravity.md`](runner-antigravity.md)),
  passando o estado real da worktree (commits/arquivos feitos) e os achados aceitos pendentes.
  Registre no log e em `queue[i].agents` (`role: coder`, `runner` do primário, `session`, modelo do
  fallback, `fallback: <erro>`), notifique o autor e cite no corpo do PR. Antes da unidade seguinte,
  confira a disponibilidade do primário; nova falha de capacidade vai direto ao fallback, sem
  novo teste caro. Em unidade complexa (`implementer_risk`), falha de capacidade → `waiting_user`.
- `verification.match: false`, sandbox ausente, agente ausente ou política fora do esperado **não**
  é falha de capacidade: pare com `waiting_user` (`other`) e não troque modelo. O `sk_opencode_runner.py`
  recusa `--no-sandbox` em papéis somente leitura e valida a política do agente; no perfil OpenCode
  os papéis nativos seguem a política das definições em `.opencode/agents/` (primeiro a worktree,
  depois o diretório global — detalhes em `runner-opencode.md` § Definições dos agentes).
- Em revisão, só a rodada estrita do orçamento (`review-begin`/`review-complete`) é permitida: a
  rodada 2 só após aceito blocker/major (ou correção fora do escopo), rodada extra/3 só com
  aprovação literal do autor registrada; nunca reutilize a sessão do revisor. O orçamento e a
  triagem ficam em `handoff-templates.md` e `runbook-execucao.md` §4.
- Não mate agente em edição/build/teste/commit para seguir percentual de cota; a pausa acontece
  entre passos. Nunca troque de modelo ou provider por causa de pausa de 90%.
