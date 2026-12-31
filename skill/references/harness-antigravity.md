# Antigravity (`agy`/Gemini) como orquestrador — perfil, sessão, subagentes e retomada

Leia se o harness orquestrador é o Antigravity CLI (`agy`). A parte comum (níveis, D1/D2/D6,
confirmação obrigatória D5, recomendação de diversidade de famílias e falhas) está em
[`harness-e-modelos.md`](harness-e-modelos.md). Os probes reais que embasam este contrato estão em
[`docs/probes/antigravity.md`](../../docs/probes/antigravity.md). Use `S="$SKIPPER_DIR/scripts"`.

## Perfil padrão e efetivo (D2/D6)

O perfil resolvido com `sk_profiles.py resolve --harness antigravity` vem de `profiles/agents.toml`:

| Papel | Normal | Complexo |
|---|---|---|
| Orquestrador recomendado | `gemini-helium` `high` | `gemini-helium` `xhigh` |
| Implementador/corretor | `opencode-go/deepseek-v4.1-flash` `max` (`runner: opencode`) | `gpt-6.2-sol` `medium` (`runner: codex`) |
| Revisor | `claude-sonnet-5-5` `high` (`runner: antigravity`) | `opencode-go/deepseek-v4.1-flash` `max` (`runner: opencode`) |
| Árbitro | `gpt-6.2-sol` `medium` (`runner: codex`) | `claude-opus-5-5` `medium` (`runner: antigravity`) |
| Fallback do implementador | — (não há fallback) | — |

Regras:

- Com `[rank]` em `profiles/agents.toml`:
  - `gemini-4-neon` (`94`) supera o árbitro do normal (`gpt-6.2-sol` `92`, `false`) e fica abaixo
    do árbitro do complexo (`claude-opus-5-5` `100`, `arbiter_writes_briefings: true`);
  - `gemini-pro-orchestrator-neon` (`91`) e `gemini-helium` (`89`) ficam abaixo dos dois
    árbitros (`true` nos dois níveis).
- Os papéis do perfil default usam apenas runners externos (`opencode`, `codex` e `antigravity`, este
  no revisor normal e no árbitro complexo); o `runner: antigravity` continua proibido em `orchestrator`/`orchestrator_risk` (vale só para papéis
  externos).
- Não há fallback automático: falha de capacidade, modelo/esforço divergente ou ferramenta
  indisponível → `waiting_user` (`other`), sem troca silenciosa.
- Toda invocação manual (run novo e `continuar`) exige a confirmação do autor (D5) com
  `--author-confirmation` literal no `init` ou `confirm-resume` no `continuar`.

## Identificar sessão, modelo e esforço

- **Sessão:** `$ANTIGRAVITY_CONVERSATION_ID` (diretório de dados em `$ANTIGRAVITY_APP_DATA_DIR`,
  padrão `~/.gemini/antigravity-cli`).
- **Não há helper dedicado de transcrição** (mesmo modelo do DSH). Leia o último campo `model` da
  transcrição local (ou `modelName` do hook `Stop` / `<USER_SETTINGS_CHANGE>`):

  ```bash
  python3 -c '
  import json, os
  from pathlib import Path
  base = Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or Path.home() / ".gemini/antigravity-cli")
  cid = os.environ["ANTIGRAVITY_CONVERSATION_ID"]
  p = base / "brain" / cid / ".system_generated/logs/transcript.jsonl"
  if not p.is_file():
      raise SystemExit(0)
  models = []
  for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
      if not line.strip():
          continue
      try:
          m = json.loads(line).get("model")
      except ValueError:
          continue
      if m:
          models.append(m)
  print(models[-1] if models else "")
  '
  ```

- O `agy` reporta o modelo **com sufixo de esforço** (ex.: `gemini-helium-high`,
  `gemini-4-hydrogen-low`), enquanto a tabela usa o nome base + `effort` separado.
  `sk_profiles.py check-orchestrator --harness antigravity` aceita ambas as formas e normaliza o
  sufixo; se o sufixo contradisser `--effort`, **falha fechado** (saída `2`):

  ```bash
  python3 "$S/sk_profiles.py" resolve --harness antigravity --repo "$CANONICAL" > "$TMPD/profile.json"
  python3 "$S/sk_profiles.py" check-orchestrator --harness antigravity \
    --model "<gemini-helium ou gemini-helium-high>" --effort "<high|xhigh|...>" \
    [--queue-has-complexo] --repo "$CANONICAL"
  ```

- No `init`, passe o modelo **base** e o esforço efetivos da sessão:

  ```bash
  python3 "$S/sk_state.py" init --root "$ROOT" --scope "<escopo>" --kind phase \
    --canonical "$CANONICAL" --orchestrator-session "$ANTIGRAVITY_CONVERSATION_ID" \
    --author-confirmation "<resposta literal do autor ao pré-voo>" \
    --harness antigravity --model "gemini-helium" --effort high \
    --profile-file "$TMPD/profile.json"
  ```

- No `continuar` manual, detecte de novo modelo/esforço e chame:

  ```bash
  python3 "$S/sk_state.py" orchestrator --run "$RUN_DIR" \
    --harness antigravity --session "$ANTIGRAVITY_CONVERSATION_ID" \
    --model "<modelo base efetivo>" --effort "<esforço efetivo>"
  ```

- **Seleção por unidade (D1):** `sk_codex_profile.py roles --run "$RUN_DIR" --unit <ID>` aceita
  `antigravity` e devolve `implementation_role`, `review_role`, `arbiter_role` e as specs.

## Lançamento dos agentes e espera por evento

- Os papéis do perfil default usam `runner: opencode` ([`runner-opencode.md`](runner-opencode.md)) e
  `runner: codex` ([`runner-codex.md`](runner-codex.md)). Monte o prompt com `sk_handoff` e o
  preâmbulo de `sk_preamble.py show --config "$CANONICAL/.skipper.toml" --role <papel> --harness
  antigravity --model "<modelo>" --runner "<runner do papel>"` (quando o runner não injetar preâmbulo;
  papel nativo vai sem `--runner`).
- Rode os runners com `run_command` (primeiro plano ou segundo plano com `WaitMsBeforeAsync` e
  `NotificationTimeoutSeconds`); ao usar segundo plano, encerre o turno e aguarde o despertar
  automático ou use `python3 "$S/sk_wait.py" --run "$RUN_DIR" --pid <PID>`.
- Nunca lance dois implementadores na mesma worktree. Registre cada agente em `queue[i].agents`
  com `role`, `runner`, `session`, `model`, `effort`, `started_at`, `ended_at` e `result_file`.

## Retomada automática

A Fase A (`docs/probes/antigravity.md`) confirmou `schedule` (timer de 2 s observado), hook
`Stop` e, sob Paseo (`PASEO_AGENT_ID`), heartbeat Paseo. Disparo recorrente de 30 min e
sobrevivência a reinício completo do CLI **não** foram observados; mantenha sempre a sentinela
externa (`sk_sentinel.py`) como rede de segurança.

- **Sem Paseo (ou preferindo cron da sessão):** use a ferramenta `schedule` da sessão com
  `CronExpression: "7,37 * * * *"` e arme com `--cron-id`:

  ```bash
  python3 "$S/sk_state.py" arm --run "$RUN_DIR" --cron-id <id-do-schedule> \
    --session "$ANTIGRAVITY_CONVERSATION_ID"
  ```

- **Sob Paseo (`PASEO_AGENT_ID` presente):** use o heartbeat Paseo como no DSH e arme com
  `--automation-id`:

  ```bash
  paseo heartbeat create --cron '7,37 * * * *' --timezone "<IANA>" \
    --name "skipper <run-id>" "<prompt de retomada>"
  python3 "$S/sk_state.py" arm --run "$RUN_DIR" --automation-id <heartbeat-id> \
    --session "$ANTIGRAVITY_CONVERSATION_ID" --heartbeat-cron '7,37 * * * *' --timezone "<IANA>"
  ```

- Em ambos os modos, o `arm` recusa passar `--cron-id` e `--automation-id` juntos ou nenhum dos
  dois. Em `waiting_user`, conclusão, abandono ou pausa expressa (`disarm`), remova o cron ou o
  heartbeat e mantenha o log atualizado.

## Cota

**Fora de escopo:** não há guarda preventiva de cota do Gemini no Skipper (decisão do autor,
2026-12-19, `docs/DESIGN.md` §14.2 item 2). Erros de cota estourada no meio de chamadas externas
seguem a classificação de limite + `wait-limit` (F4, [`cotas-e-pausa.md`](cotas-e-pausa.md)).
