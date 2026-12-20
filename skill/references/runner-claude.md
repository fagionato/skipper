# Runner Claude — árbitro externo do OpenCode

Leia se o perfil do run OpenCode tem `runner: claude` em `arbiter`/`arbiter_risk` (é o default da
tabela). Leia junto [`harness-opencode.md`](harness-opencode.md) e a parte comum
[`harness-e-modelos.md`](harness-e-modelos.md). Use `S="$SKIPPER_DIR/scripts"`.

## Papel e pré-requisitos

O runner Claude atende **somente** o papel `arbiter` (risco normal) e `arbiter_risk` (risco
alto/[Opus]/fundação Android) em run do harness **OpenCode** com `runner: claude`. Modelo Claude
no OpenCode roda sempre por este runner, nunca pelo provider do OpenCode: o `init`/`validate_profile`
recusa `opencode/claude-*`, `opencode-go/claude-*` ou `claude-*` sem `runner: claude`, e o runner
recusa qualquer outro harness/papel (saída 2). O modelo vai sem provider, no ID canônico do CLI
(`claude-sonnet-5-5`, `claude-opus-5-5`); esforço em `low|medium|high|xhigh|max`.

Pré-requisitos: `claude` no `PATH` e logado no plano Claude (`claude --version`); o consumo sai do
plano Claude do autor, não dos créditos do OpenCode, e entra no guard de
[`cotas-e-pausa.md`](cotas-e-pausa.md) como fonte `claude`. O `--run` usa
`state.profile.roles.arbiter|arbiter_risk`; sem `--run`, o modo pré-voo aceita `--model`/`--effort`
explícitos e dispensa `--unit`.

## Probe antes do `init`

Junto dos demais probes, com o modelo/esforço (ou risco) confirmados:

```bash
python3 "$S/sk_claude_runner.py" probe --worktree "$CANONICAL" \
  --model claude-sonnet-5-5 --effort high
# com o run criado, o perfil do papel define modelo/esforço:
python3 "$S/sk_claude_runner.py" probe --run "$RUN_DIR" --worktree "$WT" --risk high
```

`probe` confere `claude --version`, resposta mínima do modelo, ferramentas expostas exatamente
`Glob`/`Grep`/`Read` sem nenhum MCP, e `verification.match` da transcrição real. Saída `0` com
`ok: true` libera; `ok: false` ou saída `2` é erro de capacidade/perfil: mostre o check que falhou
e peça decisão ao autor (outro modelo/esforço ou árbitro pelo `runner-codex.md`); nunca substitua
sozinho.

## Chamada

Rótulo curto por chamada, sessão nova, somente leitura; o registro fica em
`$RUN_DIR/external-agents/<ID>-arbiter-<rótulo>.json` (ou no `--out-dir` do pré-voo, sem registro)
e a evidência em `$RUN_DIR/evidence/`:

```bash
# risco normal: roles.arbiter (claude-sonnet-5-5 high)
python3 "$S/sk_claude_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --call triagem-r1 --prompt-file "$RUN_DIR/prompts/<ID>-arbiter.md"
# risco alto/[Opus]/fundação Android: roles.arbiter_risk (claude-opus-5-5 high)
python3 "$S/sk_claude_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --call criterios --risk high --prompt-file "$RUN_DIR/prompts/<ID>-arbiter.md"
```

- O prompt é o do template §4 de `handoff-templates.md` num arquivo; o runner não injeta preâmbulo
  (o prompt do árbitro já traz os limites) e prepara um pacote de material de leitura (abaixo).
- `--call` é obrigatório, rótulo `[a-z0-9-]{1,32}` (ex.: `triagem-r1`, `criterios`, `prevoo`);
  `--review-round` e `--author-approved` são opções de outro papel e são recusadas aqui. `--unit`
  é obrigatório com `--run`; sem `--run` (pré-voo) é dispensado. Worktree precisa estar em branch de
  escopo (não `main`/`master`/HEAD destacado) e limpa; `HEAD` e `git status -uall` são comparados
  antes/depois — mudança na worktree falha a chamada (`errors[].type: worktree`). Rótulo já
  concluído é reconciliado, não relançado; use outro rótulo para nova chamada. Não lance um
  árbitro enquanto outro do mesmo run/unidade estiver ativo (`active_conflict`).
- **Pré-voo (template §4.3), antes do `init`:** sem `--run` e sem `--unit`, em checkout de leitura
  (a `main` é aceita):

  ```bash
  python3 "$S/sk_claude_runner.py" run --worktree "$CANONICAL" --call prevoo \
    --model claude-sonnet-5-5 --effort high --out-dir <dir> \
    --prompt-file "$RUN_DIR/prompts/prevoo-arbiter.md"
  ```

  Sem run não há registro em `external-agents/` nem guard de cota persistente; a evidência vai
  para `--out-dir` (`arbiter-prevoo-<timestamp>.*`). A conferência de perfil efetivo e a recusa de
  worktree alterada valem igual.

A saída JSON traz `role: arbiter`, `profile_role` (`arbiter`/`arbiter_risk`), `risk`, `call`,
`session` (UUID gerado pelo runner via `--session-id`), `final_text` com a resposta para o
orquestrador decidir, `verification`, `git`, `result_file` e `quota` (quando houve check). Limites
de execução: `--timeout-minutes` (padrão 180) encerra como `timeout`; `--idle-minutes` (padrão 30)
sem atividade encerra como `stalled`; `--out-dir` grava a evidência fora do run (pré-voo/manual) e
`--dry-run` mostra argv/ambiente sem iniciar. Códigos:
`0` = `completed` **e** `verification.match`; `1` = falha/divergência; `2` = uso/perfil inválido;
`4` = limite/cota detectado (`status: failed` e campo `limit` no resultado/evidência, inclusive
no probe); `10` = cota bloqueada (`quota_paused`, sem iniciar modelo); `20` = run parado
(`run_stopped`). O classificador cobre o erro nativo `Agent terminated early due to an API
error: You've hit your 5-hour limit · resets 4:40pm (America/Sao_Paulo) ... (error type
rate_limit, HTTP 429, ...)` (resultado de erro de API/provedor, eventos de erro ou stderr):
`limit.kind: rate_limit`, `provider: claude` e `reset_at` ISO com offset (dia seguinte quando o
horário já passou); texto final/relatório do agente em `max_turns` e problemas locais não
classificam. Use `wait-limit`/runbook §3 para transformar em espera pelo reset.

## Isolamento, limites e verificação

O runner executa `claude -p` (sem shell, por isso o material de leitura) e não injeta preâmbulo
comum: o prompt do template §4 é autossuficiente e os limites vêm do template. A chamada é:

```text
claude -p --output-format stream-json --verbose --model <modelo> --effort <esforço> \
  --session-id <UUID> --setting-sources "" --strict-mcp-config --restricted \
  --allowedTools Glob,Grep,Read --disallowedTools <lista> --add-dir <material>
```

`--restricted` remove o shell e confina as ferramentas de arquivo à worktree, mas mantém
`Write`/`Edit`/`NotebookEdit` registrados; a lista `--disallowedTools` explícita (escrita, execução,
web, tarefas, cron, notificação, subagente/worktree etc.) é o que garante o somente leitura. O
ambiente do filho só tem `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `TMPDIR`, `LANG`, `LC_ALL`,
`LC_CTYPE`, `TERM`, `DEVELOPER_DIR`, `CLAUDE_CONFIG_DIR` e `PWD` na worktree. Sem settings do
usuário, hooks, plugins ou MCP.

Como não há `Bash`, o runner monta antes da chamada um pacote somente leitura em
`<evidência>.material/`: `diff.txt` (`git diff origin/<main_branch>...HEAD`, com fallback `git diff HEAD`),
`log.txt` (`git log --oneline origin/<main_branch>..HEAD`, fallback `-20`), `stat.txt` e `status.txt`
(`git status --short`), truncados em 400 mil caracteres; o prompt salvo em `.prompt.md` ganha uma
seção com os caminhos absolutos liberados por `--add-dir`.

A verificação lê a transcrição em `$CLAUDE_CONFIG_DIR/projects/*/<session>.jsonl` (padrão
`$HOME/.claude/projects`): ignora mensagens `synthetic`, exige modelo e esforço iguais aos
esperados em toda mensagem `assistant` e `cwd` igual à worktree em toda entrada com `cwd`. Repita
com:

```bash
python3 "$S/sk_claude_runner.py" verify --run "$RUN_DIR" --worktree "$WT" \
  --session <UUID> [--risk high]
```

`match: false` (saída 1) é divergência de perfil: pare por § Falha de
`harness-e-modelos.md`, sem trocar modelo nem aceitar o resultado. Não use
`sk_claude_profile.py agent` para este papel (ele lê subagentes do Claude Code, não sessões
headless do CLI).

**Limites reais:** não há sandbox de SO como o `read-only` do Codex. O confinamento é o
`--restricted`, a allowlist/deny e a conferência de worktree; `Read` ainda pode ler a worktree e o
diretório de material, e o que ele lê vai à Anthropic. Uma ferramenta negada durante a chamada
(`permission_denials`) falha o resultado (`errors[].type: tools`), e saída sem `result` ou sem
resposta final falha (`incomplete`).

## Registro e métricas

Registro em `external-agents/<ID>-arbiter-<rótulo>.json` com `role: arbiter`, `runner: claude`,
`call`, `risk`, `profile_role`, `pid`, `status`, `started_at`, `ended_at`, `model`, `variant`
(esforço), `session`, `events`, `result`, `last_event_at`, `verified`. A evidência em
`$RUN_DIR/evidence/` grava `<rótulo>-<timestamp UTC>.{prompt.md,events.jsonl,stderr.log,last.md,result.json}`
e o diretório `.material/` (no pré-voo, em `--out-dir`). `sk_opencode_runner.py status --run
"$RUN_DIR"` apresenta os registros dos quatro runners em `active`/`finished`/`lost`.

**Métricas:** `sk_metrics.py collect --run "$RUN_DIR" --unit <ID> --write` lê tokens
(`message.usage`) da transcrição Claude. Grave em `queue[i].agents` (via `sk_state.py push`/`set`)
`role: arbiter`, `runner: claude`, `call`, `profile_role` (para distinguir `arbiter_risk`),
`model`, `effort`, `session`, `started_at`, `ended_at` e `result_file` (caminho dentro do
`$RUN_DIR`): ao registrar a entrada em `queue[i].agents`, o motor copia automaticamente
`transcript` de `verification` do `result.json` para `verification.transcript`, sem o
orquestrador precisar transcrever o caminho; saves genéricos não releem `result_file` e
caminhos fora do `$RUN_DIR` são ignorados. No Claude Code nativo, o revisor (rodada ou final)
não usa este runner: o orquestrador lança `skipper-revisor`, grava o relatório devolvido com
`sk_unit.py review-report` (rodadas) ou monta o JSON da revisão final com `sk_unit.py
review-final --native-result --review-id <RID> --text-file <F>` (`verification.method:
native-subagent`, modelo/esforço do perfil) e fecha com `--finish` — sem transcrição manual
nem JSON fabricado. O transcript headless fica em
`projects/*/<session>.jsonl`, não no caminho de subagente nativo
(`projects/*/*/subagents/agent-<id>.jsonl`). `runner: claude-native`/`claude-cli-*` são
reconhecidos como Claude; a coleta aceita `verification.transcript` mesmo sem `session`
(transcrição de revisor nativo) e, na falta de transcript/localização, devolve `tokens: null`
com aviso claro, nunca erro nem estimativa.

Cota bloqueada (saída `10`) não inicia a chamada nem aciona fallback; siga a pausa do harness
([`harness-opencode.md`](harness-opencode.md) § Cota e pausa no OpenCode e
[`cotas-e-pausa.md`](cotas-e-pausa.md)). Falha de capacidade, perfil divergente ou worktree
alterada → `waiting_user` (`other`), sem troca silenciosa.
