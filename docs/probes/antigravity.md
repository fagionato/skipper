# Probes do Antigravity CLI (`agy`) como orquestrador (Fase A)

Execução real em **2026-12-21** nesta máquina (macOS, `agy` `1.6.1`, CLI autenticado). Todos os
probes de linha de comando rodaram em diretório temporário fora de repositório, com modelo barato
(`gemini-4-hydrogen` `low`) e fixtures sintéticas. Os probes interativos (skill listada em
`<skills>`, `run_command`, `transcript.jsonl` e timer `schedule`) foram observados numa sessão
`agy` interativa real. Ids de conversa foram mascarados; não há e-mail, token, caminho de usuário,
percentual de cota real nem dados privados nestas saídas.

## Resumo

| Capacidade | Resultado | Evidência principal |
|---|---|---|
| Carregar skill/instrução global (`/skipper`) | **ok** | `skipper` descoberta em `~/.agents/skills/skipper` fora de repositório; raiz global oficial `~/.gemini/config/skills/`; expansão `/probe-echo` retornou `SKILL_TOKEN_9481` |
| Rodar shell e lançar subagentes externos | **ok** | `run_command` interativo (1º e 2º plano com despertar automático) + `agy -p --mode auto --dangerously-skip-permissions` retornou `SHELL_OK_7312` e `Python 3.15.2` (`denied_actions: null`) + `invoke_subagent` nativo |
| Informar o próprio modelo e esforço | **ok** | `transcript.jsonl` (campo `model`) e hook `Stop` (`modelName`) reportam modelo **com sufixo de esforço** (`gemini-helium-high`, `gemini-4-hydrogen-low`); `<USER_SETTINGS_CHANGE>` na sessão interativa; `conversation_summaries.db` não tem coluna de modelo |
| Mecanismo de retomada (cron, hook ou heartbeat) | **ok** | `schedule` nativo acordou a sessão com timer de 2 s (`SCHEDULE_TIMER_OK_5529`); hook `Stop` em `.agents/hooks.json` disparou com `NO_TOOL_CALL`; quando sob Paseo (`PASEO_AGENT_ID`), heartbeat Paseo também está disponível. Cron longo de 30 min e sobrevivência a reinício do CLI **não observados** |

**Conclusão sobre a decisão do autor ("sem retomada" vs abandonar):** a Fase A **confirmou** que
existe retomada nativa (`schedule`, hook `Stop` e, sob Paseo, heartbeat). Portanto o harness **não**
cai no cenário "sem retomada" e está viável para a Fase B. Como o disparo de cron de 30 min e a
sobrevivência a reinício do CLI não foram observados, a sentinela externa (`sk_sentinel.py`)
continua recomendada como rede de segurança (mesma postura do Muse em `docs/probes/muse.md`).

## 1. Skill e instrução global (`/skipper`) — ok

- **Descoberta fora de repositório (`agy -p` em `tempfile.TemporaryDirectory()`):**
  - `rc: 0`, `status: SUCCESS`
  - resposta: `paseo`, `paseo-advisor`, `paseo-committee`, `paseo-handoff`, `paseo-help`,
    `paseo-plugin`, `skipper`.
  - Na máquina testada, `skipper` estava instalado apenas em `~/.agents/skills/skipper` (não em
    `~/.gemini/config/skills/`), o que prova descoberta global a partir de `~/.agents/skills/`.
  - A documentação nativa do `agy` (`agy-customizations`) aponta `~/.gemini/config/skills/` como
    raiz global oficial (onde ficam as skills `paseo*`). Na Fase B, `install.sh` e `sk_doctor.py`
    instalam/conferem também `~/.gemini/config/skills/skipper`.
- **Expansão de slash command (`/probe-echo`):**
  - Skill sintética criada em `.agents/skills/probe-echo/SKILL.md` instruindo responder
    `SKILL_TOKEN_9481`.
  - `agy -p=/probe-echo --model gemini-4-hydrogen --effort low --mode plan --output-format json`:
    `rc: 0`, `status: SUCCESS`, `response: "SKILL_TOKEN_9481\n"`.
  - O CLI também expõe `--disable-slash-commands`, confirmando suporte nativo à expansão de
    skills/slash commands.

## 2. Shell e subagentes externos — ok

- **Sessão interativa:** expõe `run_command` (com `WaitMsBeforeAsync` e
  `NotificationTimeoutSeconds`, acordando a sessão ao término em segundo plano), `manage_task` e
  ferramentas nativas de subagente (`invoke_subagent`, `send_message`, `define_subagent`).
- **Probe headless (`agy -p --mode auto --dangerously-skip-permissions`):**
  - Prompt pediu executar `echo SHELL_OK_7312 && python3 --version`.
  - Saída: `rc: 0`, `status: SUCCESS`, `response: "SHELL_OK_7312\nPython 3.15.2\n"`,
    `denied_actions: null`.
- **Subagentes externos:** runners do Skipper (`sk_opencode_runner.py`, `sk_codex_runner.py`,
  `sk_dsh_runner.py`, `sk_claude_runner.py`, `sk_muse_runner.py`, `sk_antigravity_runner.py`)
  são comandos locais acionados normalmente via `run_command`.

## 3. Modelo e esforço efetivos da sessão — ok (com adaptação de sufixo)

- **Identidade de sessão no ambiente** (valores omitidos): `ANTIGRAVITY_AGENT`,
  `ANTIGRAVITY_APP_DATA_DIR`, `ANTIGRAVITY_CONVERSATION_ID`, `ANTIGRAVITY_LS_ADDRESS`,
  `ANTIGRAVITY_LS_VERSION`, `ANTIGRAVITY_PROJECT_ID`, `ANTIGRAVITY_ROOT_CONVERSATION_ID`,
  `ANTIGRAVITY_TRAJECTORY_ID`. Sob Paseo também aparecem `PASEO_AGENT_ID`, `PASEO_CLI`,
  `PASEO_HOME`, `PASEO_WORKSPACE_ID`.
- **`conversation_summaries.db`:** schema inspecionado em modo somente leitura; não possui
  coluna de modelo ou esforço.
- **Transcrição local (`transcript.jsonl`):**
  - Caminho:
    `$ANTIGRAVITY_APP_DATA_DIR/brain/$ANTIGRAVITY_CONVERSATION_ID/.system_generated/logs/transcript.jsonl`.
  - Cada passo gerado pelo modelo grava `model` **com sufixo de esforço** e tokens:
    - sessão interativa observada: `model: "gemini-helium-high"`, além de `input_tokens`,
      `cache_read_tokens`, `output_tokens`;
    - probe `agy -p`: `model: "gemini-4-hydrogen-low"`.
- **Payload do hook `Stop`:** inclui `"modelName": "gemini-4-hydrogen-low"` (mesmo formato com
  sufixo).
- **Troca na sessão interativa:** entrega `<USER_SETTINGS_CHANGE>` com o rótulo humano (ex.:
  `Gemini Helium (High)`).
- **Impacto na Fase B:** `profiles/agents.toml` e `sk_antigravity_runner.py` usam o nome **base**
  (`gemini-helium`) + `effort` separado (`high`). Por isso `sk_profiles.py check-orchestrator`
  foi adaptado para aceitar tanto a forma base quanto a forma com sufixo no harness `antigravity`,
  recusando (saída `2`) se o sufixo contradisser `--effort`.

## 4. Retomada (cron, hook ou heartbeat) — ok

- **Timer/cron nativo (`schedule`):**
  - A sessão interativa `agy` expõe `schedule` com `DurationSeconds` (one-shot) e
    `CronExpression` (5 campos padrão, `MaxIterations`, `IsDaemon`, `ExactTiming`).
  - **Probe real (one-shot de 2 s):** `schedule(DurationSeconds=2, Prompt="[phase-a-probe]
    SCHEDULE_TIMER_OK_5529", TimerCondition="never")`. A sessão encerrou o turno e acordou
    automaticamente com `SCHEDULE_TIMER_OK_5529`.
  - **Não observado:** disparo recorrente de `CronExpression` de 30 min (`7,37 * * * *`) e
    sobrevivência após reinício completo do processo `agy`.
- **Hook `Stop` (`.agents/hooks.json`):**
  - Probe real gravou o stdin do hook e respondeu `{"decision": "stop"}`.
  - Payload observado:
    ```json
    {
      "hookEventName": "Stop",
      "modelName": "gemini-4-hydrogen-low",
      "terminationReason": "NO_TOOL_CALL",
      "fullyIdle": true,
      "continuationActive": false
    }
    ```
  - A documentação nativa (`agy-customizations/docs/hooks.md`) também cobre `SessionStart`,
    `PreToolUse`, `PostToolUse`, `PreInvocation` e `PostInvocation`; no `Stop`, devolver
    `{"decision": "continue", "reason": "..."}` impede a parada prematura.
- **Heartbeat Paseo:** quando a sessão roda sob Paseo (`PASEO_AGENT_ID`), `paseo heartbeat
  create/update/delete` oferece rede externa persistida fora da conversa (mesmo modelo do DSH).

## 5. Fora de escopo e notas

- **Guarda preventiva de cota do Gemini:** fora de escopo por decisão do autor (2026-12-19,
  `docs/DESIGN.md` §14.2 item 2). `agy usage` foi apenas inspecionado durante o probe para
  confirmar existência do subcomando (saída em texto tabulado, sem valores publicados aqui).
- **Conversas criadas no probe:** dois ids temporários (omitidos por higiene).
- **Decisões de degradação:**

| Capacidade | Resultado | Decisão |
|---|---|---|
| Skill global (`/skipper`) | ok | Instalar em `~/.agents/skills/skipper` **e** `~/.gemini/config/skills/skipper` |
| Shell e runners externos | ok | Usar `run_command` (foreground ou background com despertar automático) |
| Modelo/esforço efetivos | ok (sufixo) | Ler `model` do `transcript.jsonl` (ou `modelName` do hook `Stop`); `check-orchestrator` normaliza sufixo e falha fechado em contradição |
| Retomada (`schedule` / Paseo) | ok (timer 2 s e hook `Stop` observados; cron 30 min e restart não observados) | `sk_state.py arm` aceita `--cron-id` (`schedule`) ou `--automation-id` (heartbeat Paseo); manter `sk_sentinel.py` como rede de segurança |
