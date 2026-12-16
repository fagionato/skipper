# Probes do Muse Code como orquestrador (S7)

Execução real em 2026-12-16 nesta máquina (macOS, CLI Muse logado, Muse Code 1.5.0
`1.5.0-R11039.1`). Cada probe foi rodado com
`python3 scripts/sk_muse_probe.py <probe>` a partir do checkout, em diretório temporário
fora de repositório, modelo/esforço do orquestrador normal (`muse-ember-1.1` `high`);
ids de sessão/cron foram mascarados pelo próprio probe e não há ids de conta, e-mail ou
caminho de usuário nestas saídas.

## `catalog` — ok

```json
{
  "probe": "catalog",
  "ok": true,
  "evidence": {
    "profile_models": {
      "muse-ember-1.1": [
        "high",
        "max"
      ]
    },
    "models_available": [
      "muse-wonder-1.0",
      "muse-ember-1.1",
      "muse-ember-1.0",
      "muse-spark-1.3",
      "muse-spark-1.2"
    ],
    "accepted_efforts": {
      "muse-ember-1.1": [
        "none",
        "minimal",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
        "ultra"
      ]
    },
    "profile_efforts_ok": {
      "muse-ember-1.1": true
    },
    "version": "Muse Code 1.5.0 (1.5.0-R11039.1)",
    "profile_models_present": {
      "muse-ember-1.1": true
    }
  },
  "degraded_to": null
}
```

`muse-ember-1.1` existe no catálogo e o `model-profile` aceita os oito tiers de esforço
listados; os esforços usados pelo bloco `agents.muse` (`high` normal, `max` complexo)
estão entre eles.

## `usage` — ok

```json
{
  "probe": "usage",
  "ok": true,
  "evidence": {
    "rc": 0,
    "schema_version": 1,
    "allowance_keys": [
      "asOfMs",
      "source",
      "tier",
      "weekly",
      "window"
    ],
    "window": {
      "usedPercent": 20,
      "resetsAtMs": 1797438741000
    },
    "weekly": {
      "usedPercent": 38,
      "resetsAtMs": 1797811200000
    }
  },
  "degraded_to": null
}
```

`muse usage --json` é legível com `schemaVersion == 1` e janelas `window`/`weekly`
(`usedPercent`/`resetsAtMs`); o leitor `sk_quota` já usa essa fonte.

## `continue` — ok

```json
{
  "probe": "continue",
  "ok": true,
  "evidence": {
    "method": "exec --session-id",
    "model": "muse-ember-1.1",
    "effort": "high",
    "session_masked": "31d436c3…",
    "first_rc": 0,
    "second_rc": 0,
    "first_has_ack": true,
    "second_has_token": true,
    "same_session_id": true
  },
  "degraded_to": null
}
```

Dois `muse exec` com o **mesmo** `--session-id` mantiveram o contexto: o primeiro
memorizou o código de verificação e o segundo o devolveu. `muse resume` é a TUI
interativa; a continuação headless usa `--session-id`.

## `wake` — falhou (`sender_unverified`)

```json
{
  "probe": "wake",
  "ok": false,
  "evidence": {
    "target": "tui-live",
    "session_visible": true,
    "send_rc": 1,
    "send_status": "unavailable",
    "error_code": "sender_unverified",
    "delivered": false
  },
  "degraded_to": "session-message indisponível ou não entregou: retomada degradada para sentinela externa + aviso ao autor (sem injeção automática de mensagem)"
}
```

O alvo TUI vivo apareceu em `muse sessions --json`/`muse session-message list --json`,
mas `muse session-message send --target <sessão> --json` recusou a entrega com
`sender_unverified` (também observado com sessão `exec` viva como remetente e com o
binário direto). **Decisão de degradação:** a retomada não pode depender de
`session-message`; sem cron, a degradação é **sentinela externa + aviso ao autor**.

## `session_tools` — cron e background confirmados; hook ausente

```json
{
  "probe": "session_tools",
  "ok": false,
  "evidence": {
    "model": "muse-ember-1.1",
    "effort": "high",
    "capabilities": {
      "cron_create": true,
      "background_wake": true,
      "end_of_turn_hook": false
    },
    "cron_create": {
      "ok": true,
      "evidence": {
        "ok": true,
        "cron_created": true,
        "cron_listed": true,
        "cron_masked": "723a…",
        "cadence": "7,37 * * * *",
        "tools_reported": [
          "muse.workflow",
          "muse.read_file",
          "muse.search",
          "muse.write_file",
          "muse.edit_file",
          "muse.read_memory",
          "muse.add_memory",
          "muse.edit_memory",
          "muse.work_stop",
          "muse.work_list",
          "muse.web_fetch",
          "muse.web_search",
          "muse.bash",
          "muse.bash_input",
          "muse.monitor",
          "muse.nothing_to_do",
          "muse.cron_create",
          "muse.cron_delete",
          "muse.cron_list",
          "muse.get_goal",
          "muse.create_goal",
          "muse.update_goal",
          "muse.report_progress",
          "muse.image_generation",
          "muse.read_skill",
          "muse.work_status",
          "muse.snooze_reminder",
          "muse.write_todos"
        ]
      },
      "degraded_to": null
    },
    "background_wake": {
      "ok": true,
      "evidence": {
        "ok": true,
        "background_running": true,
        "marker_written": true,
        "woke_after_turn": true,
        "terminal_turns": 2
      },
      "degraded_to": null
    },
    "end_of_turn_hook": {
      "ok": false,
      "evidence": {
        "ok": false,
        "hook_tool_result": false,
        "marker_written": false,
        "plugins_installed": 0,
        "model_reported_missing": true
      },
      "degraded_to": "sem hook de fim de turno utilizável: não conte com hook para retomada; use o cron da sessão (se confirmado) ou sentinela externa + aviso ao autor"
    }
  },
  "degraded_to": "sem hook de fim de turno utilizável: não conte com hook para retomada; use o cron da sessão (se confirmado) ou sentinela externa + aviso ao autor"
}
```

Evidência por efeito (`tool.result`/arquivo), não pela palavra do modelo:

- **`cron_create`: ok.** O `tool.result` de `muse.cron_create` devolveu
  `Scheduled <id> (7,37 * * * *)` e o `tool.result` de `muse.cron_list` listou o mesmo
  job com a expressão `7,37 * * * *` (cadência de 30 min fora de `:00`/`:30`). O probe
  confirma a ferramenta e a expressão; o cron é da sessão viva (o `muse exec` encerra o
  processo ao fim do turno), como o cron do Claude Code.
- **`background_wake`: ok.** `muse.bash` em segundo plano devolveu
  `background_running`; o turno terminou com `AGUARDANDO`; depois do `sleep 2` o arquivo
  com `BG-WAKE-PROBE-OK` existia e a sessão acordou sozinha (dois `terminal.completed`,
  segundo com o token). Isso habilita `sk_wait.py` e `quota sleep` em segundo plano.
- **`end_of_turn_hook`: ausente.** Nenhum `tool.result` de hook, marcador não escrito,
  `muse plugins list --json` vazio (0 plugins instalados) e só há hooks internos de
  plugin (evento `Stop` etc.) fora do contrato da skill. Não usar hook como retomada.

## Decisões de degradação

| Capacidade | Resultado | Decisão |
|---|---|---|
| `catalog` | ok | perfil `agents.muse` com `muse-ember-1.1` `high`/`max` confirmado |
| `usage` | ok | `sk_quota` lê `muse usage --json` (schema 1) |
| `continue` | ok | continuação headless por `muse exec --session-id` |
| `wake` | falhou (`sender_unverified`) | sem `session-message`: degradar para sentinela externa + aviso ao autor |
| `cron_create` | ok | retomada por cron da sessão (`arm --cron-id` + `claim`, cadência `7,37 * * * *`, só ociosa) |
| `background_wake` | ok | `sk_wait.py` e `quota sleep` em segundo plano acordando a sessão |
| `end_of_turn_hook` | ausente | não usar hook; cair no cron da sessão ou na degradação |
