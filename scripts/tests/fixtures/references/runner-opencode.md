# Runner OpenCode — agentes externos e cota

Leia se o perfil do run tem `runner: opencode` (implementador, revisores ou árbitro no Claude Code e papéis externos no Codex). Leia junto o arquivo do seu harness: [`harness-claude.md`](harness-claude.md) ou
[`harness-codex.md`](harness-codex.md).

## Implementador externo (OpenCode)

Para delegar a implementação ao OpenCode, o orquestrador usa
[`sk_opencode_runner.py`](../scripts/sk_opencode_runner.py), que lança `opencode run` como processo
separado, na worktree da US, com o modelo e a variante do perfil do run e o agente
[`ac-implementador`](../../../../.opencode/agents/ac-implementador.md) do OpenCode.

**Pré-requisitos.** `opencode` no PATH com a credencial do provider já guardada (`opencode auth list`; o
runner nunca lê nem imprime a chave); macOS com `sandbox-exec`; o arquivo do agente na worktree (vem de
`origin/main`: worktree mais antiga integra a main primeiro).

**Perfil do run.** Acrescente `runner` ao papel `implementer`; `model` é `provider/model` do catálogo
(`opencode models`) e `effort` é a variante. `runner: opencode` no Claude Code existe no `implementer`, no `reviewer`, no `reviewer_risk` e no
`arbiter` (escolha do autor em 2026-12-06; § Revisor externo e § Árbitro externo abaixo); no Codex
também existe no `implementer_risk` ou `reviewer`, conforme [`harness-codex.md`](harness-codex.md)
(`sk_state.py init` valida os papéis). O default do `reviewer_risk` do Claude Code continua `runner:
codex` ([seção própria](runner-codex.md#revisor-de-risco-alto-externo-codex)). Modelo da OpenAI nunca
vai por este runner, em papel nenhum.

```json
"implementer": {"model": "opencode-go/deepseek-v4.1-flash", "effort": "max", "runner": "opencode"}
```

**Probe antes do `init`.** Depois da confirmação e antes de `sk_state.py init`, valide a cadeia numa
worktree que já tenha o arquivo do agente (a da própria sessão do orquestrador serve). Uma chamada
mínima ao modelo confere binário, sandbox, agente, permissões resolvidas (inclusive a config global do
usuário), saldo/variante e sessão:

```bash
python3 "$SKILL_DIR/scripts/sk_opencode_runner.py" probe --worktree <worktree> --model opencode-go/deepseek-v4.1-flash --variant max
```

`ok: false` (saída 1) ou erro de pré-voo (saída 2, nomeando o passo) é erro de capacidade: não
inicialize, mostre o check/erro que falhou (por exemplo `provider.quota`, saldo insuficiente,
`sandbox-exec` indisponível) e pergunte se o autor corrige, troca modelo/variante ou escolhe o
implementador nativo. Não substitua sozinho.

**Lançamento por US.** Grave o prompt do [template](handoff-templates.md#1-coder-implementador--subagente-novo)
num arquivo (ex.: `$RUN_DIR/prompts/<US>-coder.md`) e execute em segundo plano (`run_in_background: true`
no Bash); o término chega como notificação, sem consulta periódica:

```bash
python3 "$SKILL_DIR/scripts/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <US-NNN> --prompt-file <prompt.md> [--session <ses_…>]
```

Em unidade `android`, acrescente ao `run` o bloco de toolchain do `runbook-execucao.md` §3:
`--allow-ro "$ANDROID_HOME" --allow-ro "$ANDROID_SDK_ROOT" --allow-ro "$JAVA_HOME"`,
`--allow-rw "$ANDROID_AVD_HOME" --allow-rw "$GRADLE_USER_HOME"` (cache isolado irmão da worktree,
`$(dirname "$WT")/.gradle-$(basename "$WT")`, nunca `$HOME/.gradle`) e `--env ANDROID_HOME --env
ANDROID_SDK_ROOT --env JAVA_HOME --env ANDROID_AVD_HOME --env GRADLE_USER_HOME --env GRADLE_OPTS`. Valide os defaults do
`docs/android/TOOLCHAIN.md` antes; se faltar toolchain, pare e reporte em vez de rodar sem acesso ao
SDK/AVD/cache.

A saída JSON traz `status` (`completed`, `incomplete`, `failed`, `timeout`, `stalled`, `interrupted`),
`errors`, `session`, `final_text` (o relatório), `verification`, `git` (HEAD, branch, arquivos sujos e
`dirty_paths`) e os caminhos de evidência em `$RUN_DIR/evidence/`. A saída 0 exige `completed` **e**
`verification.match`. O runner recusa branch `main`/HEAD solto, perfil nativo, agente ausente, política
do agente fora do esperado e US com implementador ainda ativo. Limites: 30 min sem eventos
(`--idle-minutes`) e 180 min no total (`--timeout-minutes`). No Claude Code, o arquivo de saída do Bash
em segundo plano traz o JSON seguido de `[exited with code N]`: leia com `Read` (ou corte a última
linha) em vez de `json.load` direto.

**Implementador: entrega incompleta (`incomplete`).** Só é entrega o `completed` com árvore limpa
(`git.dirty_files == 0`) e o cabeçalho `## Relatório final` na primeira linha não vazia de
`final_text`, com corpo. Sem uma das duas, o `status` é `incomplete` (saída ≠ 0) mesmo que o processo
tenha terminado: o `result.json` e o registro em `external-agents/` guardam `delivery` (motivos),
`git`, `verification` e `session` para a retomada.
A reação é **retomar a mesma sessão** com `run --session <ses_…>` e o template Fixer — em geral pedindo
o comando longo em primeiro plano, o commit e o relatório. Não publique a branch, não abra review e
não trate como falha de capacidade. `probe` e o revisor não passam por essa checagem (o probe responde
"OK" e o revisor entrega `## Veredito`).

O runner também aceita unidades `BUG-NNN` (além de `US-NNN`): dentro de um run de fila de bugs
(`--run`, como nas US) ou fora de um run, no modo explícito sem `--run`, com o perfil em
`--model`/`--variant` e a evidência em `--out-dir`. O 1º `probe` pode falhar uma vez com "agente não
encontrado" e passar ao repetir (transitório, visto em 2026-10-26): repita uma vez antes de tratar como
erro de capacidade.

**Push pelo orquestrador.** O agente OpenCode não tem `git push` (nem `fetch`, `gh` ou `curl`). Depois
de cada retorno do runner (implementação ou correção), confira `status: completed`, worktree limpa e
commits novos; em `incomplete`, retome a mesma sessão antes de publicar. Só então publique você a
branch, com o portão de identidade do `AGENTS.md` (dry-run + refspec explícito), antes do review.

**Registro e retomada.** Em `queue[i].agents` guarde `session` (ID `ses_…`), `role: coder`, `runner:
opencode`, modelo, variante, missão e `result_file`; `ended_at` só com o retorno efetivo.
`sk_opencode_runner.py status --run "$RUN_DIR"` lista `active`, `finished` e `lost` (processo morto sem
resultado). Em `lost`, reconcilie commits e arquivos da worktree antes de relançar com `--session`; nunca
duplique um implementador `active`. Correção: mesma sessão (`--session`) com o template Fixer; sessão
perdida → sessão nova com os achados e o estado real da worktree.

**Perfil efetivo.** `verification` (ou `sk_opencode_runner.py verify --run "$RUN_DIR" --worktree "$WT"
--session <ses_…>`) exporta a sessão e confere modelo, variante, agente e diretório de todas as
respostas. `match: false` é divergência de perfil: trate conforme `harness-e-modelos.md` § Falha. Na v2.0.19 o OpenCode **não**
aplica o `model` do arquivo do agente no `run` (usa o modelo padrão da conta); por isso o runner passa
`--model provider/model#variante` e a conferência é obrigatória.

**Contenção (guarda-corpos, não isolamento total).**

- O agente nega tudo por padrão e libera só leitura, busca, edição e shell: sem MCP, web, subagentes ou
  perguntas; negados `git push|pull|fetch|rebase|switch|worktree|stash|clean|reset --hard|branch -D`,
  `checkout -b`/`checkout main`, `gh`, `curl`, `wget`, `ssh`, `scp`, leitura de `.env` e edição de
  `.opencode/`. O probe confere o resultado resolvido, que inclui a config global do usuário.
- O ambiente filho recebe só uma lista de variáveis seguras (inclui `DEVELOPER_DIR`) e `PWD` fixo (o
  OpenCode resolve o projeto por `$PWD`, não pelo diretório do processo).
- No macOS, o `sandbox-exec` nega leitura de conteúdo e escrita no `$HOME`, exceto a worktree, o `.git`
  comum, os diretórios do OpenCode e o que o Xcode e o Simulador usam (`~/Library/Developer/Xcode`,
  `CoreSimulator`, `XCTestDevices`, caches `com.apple.dt.*` e SwiftPM, logs do CoreSimulator e a trava
  `~/Library/Developer/Projeto-sim.lock` do `Scripts/run_xcode.py`); use `--allow-rw`/`--allow-ro` para
  extras. O estado dos runs (`~/Library/Developer/skipper/runs`) continua negado por padrão: a
  liberação explícita vale só numa **subpasta de um run** (ex.: `--allow-rw "$RUN_DIR/evidence/<algo>"`,
  `--allow-ro "$RUN_DIR/briefs"`), reaplicada depois da negação do estado; passar o estado inteiro ou a
  pasta do run é recusado (saída 2) e `state.json`, `RUN_LOG.md` e `CONTEXTO.md` seguem negados por
  literal mesmo dentro da subpasta liberada. A subpasta liberada fica **inteira visível** ao agente
  (todo o conteúdo dela é legível, não só o arquivo pretendido), e `--allow-ro` aninhado num
  `--allow-rw` é **só leitura**: a escrita no ro é negada de novo depois da liberação rw. Vale nos
  dois sentidos: um `--allow-rw` dentro de um `--allow-ro` também fica **só leitura** (o ro prevalece),
  como fora do estado. Continuam negados `config` e `hooks/` do `.git` comum (executariam fora do
  sandbox), `~/.config/secretaria` (Telegram), chaves e outras worktrees.
  `--no-sandbox` exige autorização do autor e fica registrado no resultado.
- **Xcode sob sandbox:** o `swiftc` roda os plugins de macro (`@State`, `@Observable`) num
  `sandbox-exec` próprio, e o macOS recusa sandbox aninhado (`sandbox_apply: Operation not permitted`;
  o build falha com "produced malformed response"). O runner aponta `XCODE_XCCONFIG_FILE` para um
  xcconfig temporário com `OTHER_SWIFT_FLAGS = $(inherited) -disable-sandbox`, só no processo do
  implementador; `project.yml` e os builds do orquestrador não mudam. Em 2026-10-13, `make gen`,
  `make build` e `make test TEST_ONLY=...` (inclusive com boot a frio do Simulador) passaram assim, e um
  run real do DeepSeek executou `make build` no sandbox. A suíte completa (`make test-shards`) continua
  com o orquestrador, fora do sandbox.
- Limites que permanecem: nomes de diretório do `$HOME` e dos ancestrais da worktree são visíveis; o
  shell tem rede aberta e não é filtrado por conteúdo (um `cat` de qualquer arquivo da worktree passa,
  então a negação de `.env` é guarda contra descuido, não fronteira de segurança); o processo lê a
  credencial e a config global do OpenCode (`~/.config/opencode`, que pode conter chaves de MCP em
  texto); o conteúdo que o modelo lê vai ao provider dele.

Regressão do runner, com um `opencode` falso (sem modelo, rede nem custo):
`python3 -B -m unittest discover -s .agents/skills/skipper/scripts/tests`.

## Revisor externo (papel `reviewer`)

O revisor externo no Codex usa `reviewer` no perfil atual e `reviewer_risk` nos runs legados, com perfil, prompt e restrições em
[`harness-codex.md`](harness-codex.md) § Seleção e papéis externos. No Claude Code, o `reviewer` e o
`reviewer_risk` com `runner: opencode` usam o mesmo comando, com o prompt do template Reviewer
(`handoff-templates.md` §2), no lugar do `Agent(subagent_type="ac-revisor")` ou do runner Codex; a
prova do perfil é a `verification` do resultado, não o `sk_claude_profile.py agent`. O comando é este runner, trocando
o papel e a rodada; o limite padrão é 2 rodadas e a 3ª é a exceção aprovada pelo autor na conversa
([runbook §4](runbook-execucao.md#4-code-review-adversarial-subagente-revisor-e-triagem)):

```bash
python3 "$SKILL_DIR/scripts/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit US-377 --role reviewer --review-round <1|2> --prompt-file <prompt-review.md>

# Rodada 3: só com a aprovação explícita do autor (texto literal, copiado da conversa)
python3 "$SKILL_DIR/scripts/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit US-377 --role reviewer --review-round 3 --author-approved "<aprovação do autor>" --prompt-file <prompt-review.md>
```

Sessão nova por rodada (nunca `--session`) e sandbox somente leitura (`--no-sandbox` é recusado).
A rodada 3 sem `--author-approved` é recusada (saída 2), e a flag é recusada nas rodadas 1/2. Com
ela, o texto fica no registro da rodada (`external-agents/<US>-reviewer-r3.json`) e no
`result.json` da evidência; a rodada usa o mesmo modo de escopo estreito da rodada 2 e o mesmo
caminho oficial (permissões conferidas, sessão exportada, métricas). Não há rodada 4.

## Árbitro externo (Claude Code)

Com `arbiter` em `runner: opencode` no perfil do Claude Code (escolha do autor em 2026-12-06), o
árbitro roda por este runner com o agente somente leitura
[`ac-arbitro`](../../../../.opencode/agents/ac-arbitro.md) do OpenCode, no lugar do subagente nativo.
Sessão nova por chamada, identificada por `--call <rótulo>` (minúsculas, dígitos e hífen, ex.:
`criterios`, `triagem-r1`); `--session`, `--review-round`, `--final-review` e `--author-approved` são
recusados, e o mesmo rótulo não roda duas vezes. Sandbox somente leitura, como o revisor.

```bash
python3 "$SKILL_DIR/scripts/sk_opencode_runner.py" probe --worktree <worktree> --role arbiter --model opencode-go/glm-5.3 --variant medium
python3 "$SKILL_DIR/scripts/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit US-421 --role arbiter --call criterios --prompt-file <prompt-arbitro.md>
```

O prompt vem dos templates §4 de [`handoff-templates.md`](handoff-templates.md). O registro fica em
`external-agents/<unidade>-arbiter-<rótulo>.json` e a resposta em `final_text`; a `verification` é a
prova do perfil. O árbitro do pré-voo (template 4.3) não tem unidade: no Claude Code ele só existe no
perfil leve, e com o árbitro no OpenCode o orquestrador escreve o briefing.

## Cota e pausa do implementador externo

Consulta `opencode api get /api/experimental/usage/limits`: `data.go.rolling` e `data.go.weekly`,
com percentual `percent` e `resetsAt` em **milissegundos**. Não confunda esse horário com os
segundos do Codex/Claude. A fonte é o workspace Console selecionado pelo OpenCode; confirme que
ele corresponde à credencial Go do implementador. Outra configuração/provider sem essa leitura
continua com aviso, sem estimar cota por tokens ou custo local.

Os runners (OpenCode e Codex) aplicam o mesmo guard em
`run --run` e no `probe` pré-init; saída 10 (`status: quota_paused`) não inicia o modelo nem aciona fallback.
O `probe` pré-init não arma recuperação: aguarde e repita a checagem sem criar um run prematuro.

Na instalação verificada em 2026-10-28, OpenCode `2.0.19`, essa rota respondeu **404** e não consta
do OpenAPI local: a execução seguirá com aviso nessa versão. Não atualize o CLI nem troque a
credencial em silêncio. A rota é experimental; a indisponibilidade futura também segue com aviso.

## Revisão final e entrega Android

Após fechamento/sync/publicação/PR, use o protocolo de
[delivery-state.md](delivery-state.md) e o template `handoff-templates.md` §2.1. Nos runners oficiais,
`--final-review` identifica candidato/PR/SHA; no revisor nativo, use `review-final --start/--finish`.
Esse modo é separado das rodadas de correção limitadas acima. A referência canônica define triagem,
IDs de pedidos D-029/QA, invalidação, recuperação da main e compatibilidade com runs antigos.
