# Cotas, pausa e retomada

Variáveis dos comandos: `S="$SKIPPER_DIR/scripts"` (ver `../SKILL.md` §0).

Regra do autor: verificar **janela curta e semanal** de todos os provedores usados pelo
run — orquestrador e papéis externos/revisores/árbitro. São cotas da conta/plano,
compartilhadas com outras sessões; não são percentuais calculados pelos tokens deste
chat. O helper (`scripts/sk_quota.py`) usa somente biblioteca padrão, CLIs já autenticados
e dados nativos; não lê/copia tokens de autenticação, não chama modelos e não compra
créditos.

## Contrato comum

- Uso **acima de 90%** (`> 90`, estrito) em qualquer janela conhecida pausa novos passos
  de inferência do run. Exatamente 90% não inicia pausa; uma pausa já ativa só libera
  abaixo de 90% (o `evaluate` testa `<`; 90% mantém a pausa existente).
- A pausa mantém `status: running` e registra `quota.paused = true`, `blocked` (janelas
  bloqueantes com provedor/bucket/window/percentual/reset), `warnings` e `sources`. Não é
  `waiting_user`, não altera a unidade/fase atual e **não consome** tentativas de
  retomada.
- Se a janela curta liberar e a semanal continuar bloqueada, o run continua pausado.
- **Leitura indisponível, antiga, inválida ou expirada → continuar com aviso** (escolha
  explícita do autor), inclusive na retomada. Uma fonte desconhecida **nunca** neutraliza
  outra janela conhecida bloqueada; ausência não é 0%. Avisos devem ser mostrados no chat
  e ficam no log quando mudam.
- Pausa manual/`waiting_user`/`completed`/`aborted` vencem a retomada por cota. Não troque
  de modelo, não gaste crédito extra nem dispare fallback por causa da pausa de 90%.
- A verificação ocorre entre passos, antes de lançar/retomar um agente e após seu retorno.
  Não mate um agente em edição, build/teste ou commit para perseguir o percentual exato;
  chamadas em andamento e outras sessões podem mudar o consumo entre duas consultas.

## Liberação pontual do autor (`override`)

Só com pedido explícito do autor na conversa, para um provedor e com prazo:

```bash
python3 "$S/sk_quota.py" override --run "$RUN_DIR" --provider <codex|claude|opencode|muse> \
  --expires-at <epoch> --reason "<pedido literal do autor>"
```

Grava `state.quota_override = {provider, granted_at, expires_at, reason}` e o log. Até o
prazo, janelas desse provedor acima de 90% viram aviso; **100% continua pausando**; os
demais provedores seguem a regra. Nunca conceda por iniciativa própria nem estenda o
prazo sem novo pedido; `--expires-at` no passado ou `--reason` vazio são recusados.
Depois do `override`, rode `arm` de novo se a cópia em `runtime/` for anterior.

## Helper, estado e comandos

```bash
python3 "$S/sk_quota.py" check --run "$RUN_DIR"
python3 "$S/sk_quota.py" check --run "$RUN_DIR" --capture <codex|claude|opencode|muse> < leitura.json
python3 "$S/sk_quota.py" capture --run "$RUN_DIR" --provider <p> < leitura.json
python3 "$S/sk_quota.py" wait --run "$RUN_DIR" [--poll 180]
python3 "$S/sk_quota.py" sleep --run "$RUN_DIR" [--max-hours 26]
```

- `check`: devolve JSON (ação, motivo, janelas bloqueadas, avisos, fontes, agenda) e
  códigos **0 = continuar** (com avisos se degradado), **10 = aguardar cota**, **20 = run
  parado/desarmado** (não está `running` ou `recovery.mode == manual`). `--capture` (só com
  `check`, para `claude`/`codex`/`opencode`/`muse`) lê a leitura nativa do stdin, grava a
  amostra e avalia na mesma chamada. `capture` sozinho só grava a amostra. `--timezone
  <IANA>` é aceito por `check`/`wait`/`capture`/`sleep` e alimenta o plano de pausa do DSH.
- `wait`: consulta periodicamente até liberar ou o run deixar de estar `running`; retorna
  `0` (liberou) ou `20` (run parou) — `10` é exclusivo do `check` de disparo único. Serve
  às fontes que o helper consulta sozinho
  (Codex/OpenCode/Muse). Onde a leitura depende de uma ferramenta da sessão (ex.: Claude
  Code), use `sleep`/captura nativa pela referência do harness (S6d).
- `sleep`: espera local até o reset ou backoff da pausa, sem rede, sem consultar cota e
  sem modelo; dorme em fatias de 60 s relendo o `state.json`; grava `quota.wait`
  (`basis: reset|backoff`, `wake_at`, `retry_minutes`, `pid`, `started_at`). Saída JSON
  `{"action":"wake",...}` (exit 0) ou `{"action":"stop",...}` (exit 20 — run parou,
  espera substituída por outro sleep/liberação ou `max_hours`).
- Estado (`quota` no `state.json`): `paused`, `blocked[]`, `warnings[]`, `sources[]`,
  `checked_at` (epoch da consulta/observação), `resumed_at` (preservado quando a pausa
  libera, mesmo se outro processo consultar antes da retomada), `action`, `reason`,
  `wait` (só durante pausa; removido ao liberar), `heartbeat_schedule` (quando há
  heartbeat Codex/DSH pausado) e `dsh_pause` (quando aplicável). O helper não altera
  `last_heartbeat_epoch`; consulta e gravação são serializadas por `.quota.lock` e usam o
  lock/replace atômico de `sk_state.py`; status/pausa do run são revalidados depois de
  qualquer leitura externa. `sk_state.py status` exibe pausa/avisos sem consultar nada.
- Amostras capturadas valem no máximo 300 s (`quota-samples/<provider>.json`); guardam só
  percentuais, janelas, resets e horário — nunca credenciais. Uma janela com reset já
  passado ou amostra expirada é desconhecida (não 0%). `capture` aceita `muse` além de
  `codex|claude|opencode`.

`check` roda logo após o `init`, antes de cada passo que chama um modelo (inclusive
revisão, correção e fallback) e de novo após o retorno. Saída **10**: registre o
checkpoint, informe a pausa e use a retomada do seu harness (§ Fontes e retomada); nunca
trate como falha de capacidade do implementador. Saída **20**: pare e preserve o motivo.
Saída **0 com `warnings`**: comunique a proteção degradada e prossiga. Falha de execução do
próprio helper/estado corrompido é erro operacional (preserve o run e reporte), não leitura
indisponível.

## Fontes inferidas (S6b)

`sk_quota.sources_for(state)` monta as fontes a partir do estado, sem configuração extra:

- o `orchestrator.harness` entra como fonte quando é um dos provedores
  (`codex|claude|opencode|muse`);
- para cada papel de `state.profile.roles` (inclusive papéis `_risk` e
  `implementer_fallback`), são considerados os campos `runner`, `provider` e `runtime`
  quando texto: `opencode` → fonte `opencode`; `codex` → `codex`; `claude` → `claude`;
  `muse` → `muse`; modelos com prefixo `opencode-go/` inferem `opencode`; modelos com
  prefixo `muse-` inferem `muse`;
- campos não texto são ignorados; o resultado é ordenado e hashável.

Leitores por provedor:
- **Claude**: sem endpoint externo validado; a fonte usa a amostra capturada da ferramenta
  `get_usage` (objeto completo ou `plan` com `windows`: rótulos `5-hour…` → janela
  curta/bucket `claude`, `weekly…` → semanal; `weekly · all models` → bucket `claude`;
  janelas semanais por modelo que não apareçam nos modelos do run são ignoradas) ou o
  `rate_limits` da status line (`five_hour`/`seven_day`, `used_percentage`, `resets_at`).
  Captura no harness/CLI pela referência S6d e por `check --capture claude`.
- **Codex**: consulta o app-server local (`codex app-server --listen stdio://`):
  `initialize` + `account/rateLimits/read`; usa `rateLimitsByLimitId` (por bucket) ou
  `rateLimits` legado, janelas `primary` (curta) e `secondary` (semanal), resets em
  segundos epoch. O app-server é encerrado ao fim da consulta; não usa mensagens de
  modelo. Se a consulta falhar, cai para a amostra recente com aviso.
- **OpenCode Go**: CLI `opencode api get /api/experimental/usage/limits`; janelas `go.
  rolling` (curta) e `go.weekly` (semanal), resets em milissegundos; em caso de erro
  (inclusive endpoint indisponível), amostra recente + aviso.
- **Muse (novo na S6b)**: leitura direta `muse usage --json` —
  `schemaVersion == 1`, `allowance.window` (curta) e `allowance.weekly` com
  `usedPercent` e `resetsAtMs` (milissegundos). A saída do CLI não é propagada por stderr;
  schema/valores inválidos, CLI ausente ou falha viram fallback para a amostra recente
  com o aviso `muse: consulta direta indisponível` (ou `muse: leitura indisponível` se
  também não houver amostra válida) — nunca 0%.

## Fontes e retomada por harness (ponteiro S6d)

O mecanismo de retomada/pausa de cada harness está na referência correspondente
(Claude Code, Codex, OpenCode, DSH, Muse — ver `harness-muse.md` para o Muse; e
`harness-antigravity.md` para o Antigravity, cuja guarda preventiva de cota do Gemini está fora de
escopo). O que o
estado guarda e o que os helpers oferecem:

### Codex

- Quando o run Codex tem `recovery.mode == "heartbeat"` e a cota pausa, `quota` guarda
  `heartbeat_schedule` com `{basis: reset|backoff, wake_at, retry_minutes, rrule}`. **Reset
  conhecido** (todas as janelas bloqueadas têm `resets_at` futuro válido): `wake_at =
  max(resets_at) + 60 s` (arredondado para cima no minuto). **Reset desconhecido**: backoff
  de **15 → 30 → 60 minutos**, saturando em 60 (`HEARTBEAT_RETRY_MINUTES = 15`,
  `HEARTBEAT_MAX_RETRY_MINUTES = 60`); depois que o reset pendente expira, o backoff
  continua a partir do plano anterior. O `rrule` é
  `DTSTART:<UTC>\nRRULE:FREQ=MINUTELY;INTERVAL=<retry_minutes>;BYSECOND=0` (o app/harness
  usa a agenda do plano; o `sk_quota.py`, que nunca altera o app).
- `sk_codex_quota.py arm --run "$RUN_DIR"` exige run Codex desta sessão (`CODEX_THREAD_ID`
  igual ao orquestrador), já armado em heartbeat e pausado por cota; grava um ticket
  `recovery.quota_hook` e imprime a frase exata de pausa:
  **`Aguardando a renovação da cota do Skipper (<projeto>).`** — `<projeto>` é o
  `project.name` normalizado (ou `project.id`/default) do `state.json`, em NFC e com
  whitespace colapsado.
- `sk_codex_quota.py hook --wait-seconds <segundos> [--root <dir>]` é chamado pelo hook
  `Stop` do Codex com o evento JSON no stdin. Só casa `hook_event_name == "Stop"`, um
  `session_id` com run armado/pausado desta sessão e cuja **última linha** de
  `last_assistant_message` seja exatamente a frase de pausa daquele projeto (uma única
  correspondência; nada ambíguo é ignorado). Enquanto o hook espera, consulta a cota /
  relê a agenda até liberar; ao liberar, remove o ticket e devolve `{"decision":"block",
  "reason": ...}` pedindo retomada do checkpoint e reativação do heartbeat; no teto de
  espera devolve `{"continue":false,"stopReason":"Tempo máximo da espera por cota
  atingido. Use $skipper continuar."}`. Em erro de protocolo sai 1 (evita loop). A
  cadência de pausa é a do guard (15/30/60 min), **não** 5 min.

### DSH

- Com `orchestrator.harness == "dsh"` e cota pausada, `check` computa `dsh_pause` e o
  persiste em `recovery.quota_pause = {wake_at, restore_cron, timezone}`; a resposta e o
  estado ganham `quota.dsh_pause`:
  `{heartbeat_id, wake_at, timezone, cron_once, restore_cron, update_command?,
  restore_command?}` (comandos presentes quando há `recovery.automation_id`).
- O plano usa **um disparo único** no minuto de `wake_at`: `cron_once` é um cron de 5
  campos (minuto hora dia mês *) calculado em timezone IANA válida (opção `--timezone` >
  estado/orquestrador/recovery/quota_pause > padrão `America/Sao_Paulo`), com
  arredondamento para cima e desvio de horários ambíguos/inexistentes de DST para o
  primeiro minuto inequívoco seguinte. O `update_command` é
  `paseo heartbeat update <heartbeat_id> --cron '<cron_once>' --timezone '<tz>'`.
- O `restore_cron` é a cadência normal do heartbeat — obtida de `recovery.heartbeat_cron`
  (ou `cron`), com default `7,37 * * * *` — e `restore_command` é
  `paseo heartbeat update <heartbeat_id> --cron '<restore_cron>' --timezone '<tz>'`.
  `sk_quota.py` **não** chama `paseo`; o orquestrador/claim aplicam os comandos do plano.
- Na transição de liberação (`check` já vê cota liberada), o estado marca
  `recovery.restore_pending` com o plano de restauração e a resposta traz
  `dsh_restore` (`{heartbeat_id, restore_cron, timezone, command}`). `sk_state.py claim
  --automation-id <id>` em DSH: antes de `wake_at` sem leitura mais nova de liberação
  retorna `skip` (`reason: quota`) sem consultar cota; depois de `wake_at`, liberado,
  devolve `dsh_restore` e limpa `quota_pause`/`restore_pending`/`quota.dsh_pause` ao
  reservar a retomada; ainda bloqueado recalcula pausa sem consumir tentativa. O marcador
  `restore_pending` é durável: só um `claim` que devolve `dsh_restore` o consome.
  `claim --quota-only` limpa pendências de cota sem reservar tentativa. Pausa expressa
  manual continua vencendo (`stop`).

## Limite/cota no meio do passo (F4)

A pausa preventiva acima é por amostragem (>90%). Quando o provedor **estoura o limite durante
uma chamada**, o classificador comum transforma a assinatura em espera pelo reset, em vez de
falha genérica:

```bash
python3 "$S/sk_quota.py" classify --file <texto-ou-evento.json> [--provider <dica>] [--timezone <IANA>]
```

- `sk_quota.classify_limit(valor, now=..., timezone=..., provider=...)` aceita texto livre, JSON
  de evento/evidência ou lista de fragmentos (stdout/stderr/erros) e devolve
  `{"kind": "quota"|"rate_limit", "provider": "...", "reset_at": "<ISO com offset>"|null, "raw": "..."}`
  ou `null` (fail closed para entrada inválida ou erro que não é limite). `raw` é o trecho da
  assinatura (máx. 500 caracteres); `reset_at` é ISO-8601 com timezone resolvida (offset), nunca
  horário ingênuo.
- Assinaturas cobertas: erro nativo do subagente Claude (`You've hit your 5-hour limit · resets
  4:40pm (America/Sao_Paulo)`, inclusive `error type rate_limit, HTTP 429`; horário absoluto sem
  data vira o dia seguinte quando já passou no fuso indicado, e fusos IANA são validados); saída
  JSON do `agy` (`status: ERROR`, `Individual quota reached... Resets in 163h43m41s.` e
  `RESOURCE_EXHAUSTED`) e stderr `AGY_ERROR`/`RESOURCE_EXHAUSTED`/429 (`kind: quota`); eventos do
  OpenCode (`type: error`, `error.type: provider.quota`/rate limit, `status` 402/429 e campos de
  reset `resets_at`/`resetsAt` — o mesmo formato de reset em segundos/milissegundos dos leitores
  nativos); eventos do Codex (`turn.failed`/`error` com mensagem de usage/rate limit, 429 ou
  `resetsAt`, inclusive `try again at`); eventos/erros do DSH (stream `--json` e stderr, com o
  provider do runner como dica) e erros do Muse. Não há casamento por palavra solta: exige-se
  assinatura de exaustão/limite (`quota reached`/`exceeded`/`exhausted`, `individual quota`,
  `insufficient_quota`, `provider.quota`, `rate_limit` com exaustão/HTTP 429/hit your ... limit,
  `RESOURCE_EXHAUSTED`) ou status/HTTP 429 estruturado; `AGY_ERROR`/`antigravity` sozinhos não
  classificam (ex.: 404 ou falha de config). Reset relativo soma todas as partes, inclusive com
  conjunções (`2 hours and 30 minutes`, `163h43m41s`), e ISO inline em texto livre (`resets at
  2026-12-20T16:40:00-03:00`) é parseado com o fuso do próprio valor.
- Os runners (`sk_antigravity_runner`, `sk_dsh_runner`, `sk_claude_runner`, `sk_codex_runner`,
  `sk_opencode_runner`, `sk_muse_runner`) classificam **só a fonte de erro do provedor** (erro
  estruturado, stderr do CLI ou evento de erro do provedor) — nunca o texto final/relatório do
  agente nem problemas locais (somente leitura violada, ação negada, `max_turns`/`max_steps`,
  worktree alterada) — e **saem com código próprio `4`**, gravando `limit` (o objeto acima, ou
  `null` quando não é limite) na evidência `*.json`/resultado e no JSON de saída; `status`
  continua `failed`. Os probes também devolvem `limit` e saem `4` quando a falha é limite. Código
  `1` segue genérico, `2` uso/perfil, `10` cota preventiva bloqueada, `20` run parado.
- **Espera e retomada automática** (`sk_state.py`):

  ```bash
  python3 "$S/sk_state.py" wait-limit --run "$RUN_DIR" --unit <ID> --role <papel> \
    --provider <provedor> --reset-at <ISO com timezone> [--kind quota|rate_limit] \
    [--evidence <arquivo|texto>] [--session <sessão>] [--max-wait-hours 24]
  ```

  Grava `waiting` com `reason: quota_wait` (kind `quota`) ou `rate_limit` (kind `rate_limit`),
  `kind`, `provider`, `unit`, `role`, `reset_at`/`reset_at_epoch`, `since`, `max_wait_hours`,
  `exceeded_cap`, `questions`/`checklist`, `session` (se informada ou inferida do campo
  `session`/`sessionId`/`session_id`/`conversation_id` da evidência) e a evidência lida (JSON
  parseado ou texto, mais `evidence_file` quando veio de arquivo). `--kind` é opcional: infere da
  evidência (`limit.kind` ou classificador) e, sem inferência, usa `quota` para `antigravity` e
  `rate_limit` nos demais. `reset-at` exige ISO com offset/`Z`; entrada inválida e run fora de
  `running` são recusados sem alterar o estado. A espera normal mantém `status: running`, **não
  muda papel/modelo/perfil**, não pergunta ao autor e não consome tentativa de retomada.
- `sk_state.py claim` com espera de limite ativa: antes do reset devolve
  `{"action":"skip","reason":"limit","reset_at":...,"waiting":...}` sem consultar cota nem gastar
  tentativa; no horário do reset (ou depois), após o guard de cota liberar, limpa `waiting` e
  devolve `{"action":"continue","attempt":n,"limit":{...},"quota":...}` para relançar **o mesmo
  passo**, com o mesmo papel/modelo e a sessão do implementador indicada em `limit.session`
  (relance na mesma sessão conforme o runner; não abra sessão nova nem troque de modelo).
  `--quota-only` devolve `continue` com `limit` sem consumir a espera; o claim completo seguinte
  consome. `reason: invalid_limit` em `claim` é estado inválido (fail closed).
- **Teto configurável:** se `reset_at - agora` passar de `--max-wait-hours` (padrão 24 h,
  `LIMIT_MAX_WAIT_HOURS`), não há espera automática: `wait-limit` grava `waiting`
  (`quota_wait`/`rate_limit`, `exceeded_cap: true`) com uma pergunta objetiva e coloca o run em
  `status: waiting_user` (dispara `needs_user`). O autor responde por `resume --answer-file`
  normal; a resposta não vira aprovação de rodada extra (D7) e a retomada manual continua sujeita
  a D5; o modelo/perfil confirmados não são alterados.
- O watchdog do OpenCode não injeta retomada antes de `waiting.reset_at_epoch` e só limpa uma
  espera de limite expirada depois do POST de retomada ter sucesso (falha de POST preserva
  `waiting`); `reset_at_epoch` ausente, inválido ou zero faz fail closed (`invalid_limit`, sem
  tratar o run como ocioso), coerente com o `claim`. A sentinela não acusa estagnação durante a
  espera e alerta `limit_wake_missed` se o reset vencer sem sinal de vida. A guarda preventiva de
  cota do Gemini (pausar antes de estourar) continua **fora** (decisão do autor, 2026-12-19).

## Validação

Regressões offline sem modelo/conta real ficam em `scripts/tests/` (rode os módulos
focados a partir de `$SKIPPER_DIR/scripts`; ex.: `python3 -B -m unittest tests.test_sk_quota
tests.test_sk_codex_quota tests.test_f4_cota_espera`). Fontes consultadas externamente:
documentação do Codex App Server, status line do Claude Code e API de uso do OpenCode/Muse.
