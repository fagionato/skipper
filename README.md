# Skipper

Skill global de execução de fases para agentes de código (Claude Code, Codex, OpenCode, Muse,
DeepSeek Harness e Antigravity/`agy`): resolve a fila de unidades de um repositório, orquestra implementação e revisão
por subagentes, verifica critérios de aceite e entrega por PR, com estado persistido e retomada
automática.

Cada repositório que usa o Skipper declara um adaptador `.skipper.toml`. O desenho está em
[`docs/DESIGN.md`](docs/DESIGN.md) (estado e backlog na §14); agentes que mantêm o Skipper começam por
[`AGENTS.md`](AGENTS.md). O `[commit].trailer_template` deve conter `{model}` e não embutir
um modelo concreto no template; o modelo real do papel vem do perfil do run.

Nos comandos abaixo use caminhos absolutos nas variáveis:

```bash
SKIPPER_DIR=/caminho/absoluto/do/checkout/skipper
CANONICAL=/caminho/absoluto/do/projeto
```

## Instalação

Requisitos: `bash`, `python3` 3.11+ (biblioteca padrão, `tomllib`) e `git`. Os CLIs dos harnesses e
runners (`claude`, `codex`, `opencode`, `muse`, `dsh`, `agy`, `paseo`, `gh`) entram conforme o uso;
`doctor env` confere presença e versão sem gastar chamadas de modelo.

Na raiz do checkout do Skipper:

```bash
bash "$SKIPPER_DIR/install.sh" --dry-run
bash "$SKIPPER_DIR/install.sh"
```

O `install.sh` cria symlinks idempotentes para este checkout (atualizar o checkout atualiza skill,
agentes e os scripts em `$SKIPPER_DIR/scripts`, usados direto; o `arm` copia os `RUNTIME_FILES`
para `$RUN_DIR/runtime/`):

- skill: `~/.agents/skills/skipper`, `~/.claude/skills/skipper`, `~/.codex/skills/skipper` e
  `${XDG_CONFIG_HOME:-~/.config}/opencode/skills/skipper` → `<repo>/skill`;
- agentes globais: `~/.claude/agents/skipper-*.md` e
  `${XDG_CONFIG_HOME:-~/.config}/opencode/agents/skipper-*.md` → `<repo>/agents/{claude,opencode}/`.

Antes de instalar, o script confere que o checkout contém `skill/SKILL.md`, o doctor, o motor
(`RUNTIME_FILES` de `sk_state.py`) e os runners externos (`RUNNER_CLIS` de `sk_doctor.py`:
`opencode`, `codex`, `claude`, `muse`, `antigravity` e `dsh`); checkout incompleto falha fechado e
nada é gravado. Nenhum segredo é lido nem gravado. Muse e DSH só são instalados quando o diretório
de skills é confirmado por probe/convenção (`SKIPPER_MUSE_SKILLS_DIR` / `SKIPPER_DSH_SKILLS_DIR`,
absoluto ou `~/...`; relativo é pulado); sem confirmação, o script imprime o que faltou e pula.
Caminhos alheios nunca são sobrescritos (o script avisa e pula). A posse de um symlink é o alvo
resolvido igual ao alvo esperado daquele destino; `--uninstall` remove só esses; `--dry-run` não
escreve nada. O exit é `0` com sucesso ou só caminhos pulados (aviso) e `1` se alguma escrita falhar
(ou o checkout estiver incompleto; o resumo traz `falhas=`). O `SKILL.md` resolve o diretório real
pelo `realpath`, então o symlink leva ao checkout clonado do Skipper. O detalhamento do doctor e do
instalador está em [`skill/references/doctor.md`](skill/references/doctor.md).

## Configurar um repositório com `/skipper doctor`

O jeito principal de configurar (ou revalidar) um repositório é o modo `/skipper doctor`
(`$skipper doctor` / `@skipper doctor`), invocado pelo autor na sessão do harness a partir do
checkout canônico do projeto. Ele é um modo próprio da skill: **nunca cria run** e conduz o
diagnóstico e as perguntas na conversa (os subcomandos do motor não são interativos):

1. **Ambiente:** `env` sem perguntas — symlinks da skill e agentes globais, CLIs dos runners,
   hook `Stop` global do Codex/retomada, Telegram (se configurado), disco, `origin/HEAD` e branch principal. Probes
   caros dos runners instalados só com `--probe`. Cada item faltante traz o comando de correção com
   caminho absoluto.
2. **Detecção:** `plan` detecta stack/plataformas, fila/parser, comandos de verificação, docs
   canônicos e regra de divergência, CI e fluxo de git, e valida o adaptador existente. Devolve
   `questions` só do que não é dedutível; repo já configurado só
   revalida o inválido/mudou (nunca o questionário inteiro). A tabela de agentes e o tipo de code
   review (com as opções) são mostrados, nunca perguntados: se quiser mudar, é só pedir. Trailer
   com e-mail ou nome de harness fixo também não vira pergunta: sai em `auto_fixes` e o `apply`
   migra para `{model} <{email}>` (modelo e e-mail resolvidos pelo runtime que commita, D26).
3. **Perguntas:** uma por vez, com a recomendação do plano e as opções; nada não dedutível é
   inventado sem confirmação. Os `auto_fixes` são aplicados sem pergunta.
4. **Aplicação:** `apply` monta o `.skipper.toml` final e o diff contra o existente, valida com
   `sk_config.py`, resolve a fila e faz o pré-voo em seco (sem criar run). Sem `--write` nada é
   gravado.
5. **Gravação:** só com OK do autor, em branch + worktree do próprio repositório: `apply --write`
   (adaptador novo com `O_CREAT|O_EXCL|O_NOFOLLOW`; existente só com `--replace` depois de exibir o
   diff, por temporário + rename), `check`, commit com o trailer do adaptador e PR — merge só com OK
   explícito do autor.

O setup de cada repositório é feito pelo autor com `/skipper doctor` (D8); os agentes não migram
nem configuram outros repositórios. O contrato completo de respostas, JSON e códigos de saída está
em [`skill/references/doctor.md`](skill/references/doctor.md).

### Referência do doctor (`sk_doctor.py`)

`sk_doctor.py` tem sete subcomandos (`init`, `check`, `env`, `plan`, `apply`, `self-check`, `sweep`); todos aceitam
`--json` e devolvem checklist humano com `✓`/`⚠`/`✗` (exit `0` sem `✗`, `1` com `✗`; avisos e
perguntas não falham; uso/entrada inválida sai `2`). Todo comando de correção sai com caminho
absoluto. O fluxo manual de scaffold/validação fica como referência:

```bash
# Só consulta o ambiente (probes caros dos runners instalados apenas com --probe)
python3 "$SKIPPER_DIR/scripts/sk_doctor.py" env --repo "$CANONICAL"
python3 "$SKIPPER_DIR/scripts/sk_doctor.py" env --repo "$CANONICAL" --probe

# Detecta o repo e lista só as perguntas não dedutíveis (usado pelo /skipper doctor)
python3 "$SKIPPER_DIR/scripts/sk_doctor.py" plan --repo "$CANONICAL" --json

# Scaffold e validação manuais (referência; o doctor usa plan/apply)
python3 "$SKIPPER_DIR/scripts/sk_doctor.py" init --repo "$CANONICAL"
python3 "$SKIPPER_DIR/scripts/sk_doctor.py" init --repo "$CANONICAL" --write
python3 "$SKIPPER_DIR/scripts/sk_doctor.py" check --repo "$CANONICAL"

# Aplica respostas, mostra TOML final + diff e valida (sem criar run)
python3 "$SKIPPER_DIR/scripts/sk_doctor.py" apply --repo "$CANONICAL" --answers /caminho/absoluto/answers.json --json
python3 "$SKIPPER_DIR/scripts/sk_doctor.py" apply --repo "$CANONICAL" --answers /caminho/absoluto/answers.json --write
```

`init` detecta stack, fila, docs, CI e `origin/HEAD` e imprime o TOML proposto; campos sem
certeza — e toda heurística de docs, `lang` e `stories` ausente no `cc_plan` — levam `# CONFIRMAR`
com o motivo; `--write` recusa sobrescrever um adaptador existente. `check` não faz rede nem roda
build/teste: confere schema via `sk_config`, resolve a fila em `queue.ref`, valida comandos no
`PATH`/Makefile, avisa diretórios de código descobertos em `verify.map` e renderiza o golden do
handoff. `env` usa `notify.sh --dry-run`, só consulta versão dos leitores de cota e aponta os probes
do Muse/CLIs; com `--probe` executa os probes caros dos runners instalados. `plan` é somente
leitura; `apply` alimenta o modo `/skipper doctor`.

## Runners externos e probes

Quando o perfil do run declara `runner:` num papel externo, o papel roda pelo runner indicado em
qualquer harness (nunca o orquestrador). Os seis runners disponíveis:

| Runner | Papéis aceitos | Referência |
|---|---|---|
| `opencode` | papéis externos do perfil (varia por harness; ex.: implementador/revisor no Claude Code e Codex) | [`runner-opencode.md`](skill/references/runner-opencode.md) |
| `codex` | papéis externos com modelo sem provider (ex.: revisor de risco no Claude Code) | [`runner-codex.md`](skill/references/runner-codex.md) |
| `claude` | `arbiter` em run OpenCode (`arbiter_risk` via `--risk high`) | [`runner-claude.md`](skill/references/runner-claude.md) |
| `muse` | papéis externos opcionais do Codex e do Claude Code (`muse-ember-1.1`, `high`/`max`) | [`runner-muse.md`](skill/references/runner-muse.md) |
| `antigravity` | Gemini via `agy`, qualquer papel externo (modelo base sem sufixo, `effort` `low`..`xhigh`) | [`runner-antigravity.md`](skill/references/runner-antigravity.md) |
| `dsh` | DSH headless, qualquer papel externo (modelo `provider/model`, `effort` `low`..`max`, overlay `--patch`) | [`runner-dsh.md`](skill/references/runner-dsh.md) |

Probe de cada runner (antes do `init`, sem criar run; ajuste modelo/esforço ao perfil confirmado):

```bash
# opencode
python3 "$SKIPPER_DIR/scripts/sk_opencode_runner.py" probe --worktree "$CANONICAL" \
  --model opencode-go/deepseek-v4.1-flash --variant max

# codex (revisor de risco, somente leitura; papéis de escrita usam --role implementer_risk e sandbox)
python3 "$SKIPPER_DIR/scripts/sk_codex_runner.py" probe --worktree "$CANONICAL" \
  --model gpt-6.1-sol --effort xhigh

# claude (árbitro do OpenCode)
python3 "$SKIPPER_DIR/scripts/sk_claude_runner.py" probe --worktree "$CANONICAL" \
  --model claude-sonnet-5-5 --effort high

# muse (external do Codex/Claude Code; use --effort max quando o papel usa max)
python3 "$SKIPPER_DIR/scripts/sk_muse_runner.py" probe --worktree "$CANONICAL" \
  --model muse-ember-1.1 --role implementer

# antigravity (Gemini via agy)
python3 "$SKIPPER_DIR/scripts/sk_antigravity_runner.py" probe \
  --model gemini-4-hydrogen --effort xhigh

# dsh (headless; o overlay --patch é obrigatório com modelo/esforço)
PATCH=/caminho/absoluto/do/overlay.yml
python3 "$SKIPPER_DIR/scripts/sk_dsh_runner.py" probe \
  --model opencode-go/deepseek-v4.1-flash --effort max --patch "$PATCH"
# sonda mínima, sem modelo/esforço (dispensa --patch):
python3 "$SKIPPER_DIR/scripts/sk_dsh_runner.py" probe --timeout-minutes 2
```

`doctor env --probe` roda os probes dos CLIs de runner instalados (combinações padrão da tabela;
para o DSH usa a sonda mínima). O harness Muse tem probes próprios em `sk_muse_probe.py all` (ver
[`harness-muse.md`](skill/references/harness-muse.md) e [`docs/probes/muse.md`](docs/probes/muse.md)).
Saída dos probes: `0` ok, `1` falha de execução/resposta, `2` uso/perfil inválido, `4` limite/cota
detectado (inclusive no probe) e `10` cota bloqueada sem iniciar modelo, quando o runner suporta.
Probe reprovado exige decisão do autor; nunca troque modelo/esforço sozinho. A matriz completa de
harness × runner está em
[`skill/references/harness-e-modelos.md`](skill/references/harness-e-modelos.md).

## Primeiro run, `continuar` e orquestrador

1. Configure o repositório com `/skipper doctor` (acima). O único arquivo novo no projeto é
   `.skipper.toml`, entregue pelo fluxo de git do repo.
2. Na máquina, rode `bash "$SKIPPER_DIR/install.sh"` e confira o ambiente com
   `python3 "$SKIPPER_DIR/scripts/sk_doctor.py" env --repo "$CANONICAL"` (ou `/skipper doctor`).
3. Abra a sessão no checkout canônico do projeto e invoque explicitamente a skill (`/skipper`,
   `$skipper` ou `@skipper`) com o escopo desejado. O orquestrador resolve a fila, apresenta o
   pré-voo e a tabela de perfis, pede a confirmação única e então cria o run; o estado fica em
   `paths.state_root` (`~/Library/Developer/skipper/runs/<project.id>/` por padrão) e os logs em
   `RUN_LOG.md`/`CONTEXTO.md` dentro do diretório do run.
4. **`continuar` confirma (D5):** toda invocação manual de retomada detecta o modelo/esforço
   efetivo da sessão, reconcilia o run e chama `sk_state.py orchestrator` (D6) e
   `sk_state.py confirm-resume`. A confirmação mostra fila restante com status de cada unidade,
   perfil por papel, orquestrador gravado, decisões, restrições e próximo passo; o run fica em
   `waiting` (`reason: resume_confirm`) + `status: waiting_user` e só age depois do OK do autor via
   `resume --answer-file`. A retomada automática (cron/heartbeat/watchdog) não pergunta e só usa o
   que já foi confirmado; qualquer mudança vira `waiting_user`.
5. **O orquestrador é a sessão que invocou a skill (D6):** o modelo/esforço efetivos são
   detectados e regravados em `state.orchestrator` em toda invocação manual (run novo e
   `continuar`); a tabela global (`profiles/agents.toml`) só **recomenda**. Divergência do
   recomendado gera alerta ao autor e o run segue com a escolha dele; restrições, prompts e
   relatório nunca trazem orquestrador fixo.
6. Use `doctor check`/`doctor env` de novo quando mudar o adaptador, atualizar o checkout do
   Skipper ou trocar de máquina.

## Limite, cota e espera

A guarda de cota acima de 90% pausa novos passos do run mantendo `status: running` (detalhes em
[`skill/references/cotas-e-pausa.md`](skill/references/cotas-e-pausa.md)). Se o limite/cota
estourar no meio de um passo — por exemplo, o limite de 5 h do Claude ou o `RESOURCE_EXHAUSTED` do
`agy`/Antigravity — o runner/subagente é classificado pelo `sk_quota.classify_limit`, grava
`limit`/`reset_at` na evidência e sai com código `4` em vez de falha genérica. O orquestrador grava
a **espera** com `sk_state.py wait-limit` (`waiting` com `reason: quota_wait|rate_limit`, horário de
reset e `status: running`, sem consumir tentativa); antes do reset o `claim` retoma como `skip`, e
no reset retoma o mesmo passo/papel/modelo/sessão. Se o reset passar do teto automático (padrão
24 h, `--max-wait-hours`), vira pergunta ao autor. A guarda preventiva de cota do Gemini ficou
adiada por decisão do autor (2026-12-19).

## Override por papel só no run

Quando o autor pedir, **só para este run**, um modelo/esforço/runner diferente para um papel — sem
editar `profiles/agents.toml` nem `.skipper.toml` —, acrescente o override ao comando que resolve o
perfil (repetível; ou `--override-file <json>`), sempre com o motivo explícito do autor:

```bash
python3 "$SKIPPER_DIR/scripts/sk_profiles.py" resolve --harness <harness> --repo "$CANONICAL" \
  --override "role=reviewer,model=gemini-4-hydrogen,effort=xhigh,runner=antigravity" \
  --override-reason "<pedido literal do autor>" > /caminho/absoluto/profile.json
```

O override é aplicado sobre o perfil resolvido e revalidado pelo `validate_profile` (regras de
papel/runner e metadados de família) e pelo `check_model` do runner declarado (no OpenCode o esforço é
`low|medium|high|xhigh|max`). Modelo de família desconhecida só é aceito com runner declarado que
valide modelo/esforço (ou no OpenCode nativo validado) e fica registrado como `unknown:<prefixo>`.
Famílias distintas são sugeridas para os papéis, mas não são obrigatórias. Override sem motivo explícito falha fechado; `orchestrator` e
`orchestrator_risk` nunca aceitam override (D2/D6). O papel fica no perfil com `override: true`,
`override_reason`, e a confirmação do pré-voo/`continuar` o exibe marcado **`(só neste run)`** com o
motivo. O `init` sempre grava o perfil efetivo quando há override (não existe run novo "sem
perfil"). Detalhes em
[`skill/references/harness-e-modelos.md`](skill/references/harness-e-modelos.md).

## Testes

Da raiz do checkout:

```bash
python3 -B -m unittest discover -s scripts/tests -t scripts
```
