# Runner OpenCode — papéis externos, sandbox e métricas

Leia se o perfil do run tem `runner: opencode` em algum papel. Leia junto a referência do harness
orquestrador ([`harness-claude.md`](harness-claude.md), [`harness-codex.md`](harness-codex.md),
[`harness-dsh.md`](harness-dsh.md), [`harness-antigravity.md`](harness-antigravity.md) ou
[`harness-opencode.md`](harness-opencode.md)) e a parte comum
[`harness-e-modelos.md`](harness-e-modelos.md). Use `S="$SKIPPER_DIR/scripts"`.

## Papéis aceitos e pré-requisitos

Este runner atende os papéis externos que o validador do perfil aceitar como `runner: opencode`:
no Claude Code, `implementer`, `reviewer`, `reviewer_risk`, `arbiter` e `arbiter_risk`
(implementador complexo é nativo); no Codex, `implementer` e `reviewer_risk` sempre, mais
`implementer_risk` e `reviewer` somente quando o perfil tem `orchestrator_risk` (perfil por risco;
`implementer_fallback` não é aceito); no DSH/Muse/Antigravity, qualquer papel externo que não seja
orquestrador (`implementer`, `implementer_risk`, `implementer_fallback`, `reviewer`,
`reviewer_risk`, `arbiter`, `arbiter_risk`; nos defaults do Muse e do Antigravity, `implementer`,
`reviewer`, `reviewer_risk` e `arbiter_risk`). `arbiter_risk` é tratado como árbitro em todo o
runner: mesmo agente `<prefixo>-arbitro`, sandbox somente leitura, sessão nova por chamada
(`--call`), título `<prefixo>-arbiter_risk-<unit>` e registro próprio em `external-agents/`. Com
`--run`, `resolve_profile` lê o papel do perfil gravado no estado para qualquer harness (Claude
Code, Codex, OpenCode, DSH, Muse, Antigravity),
revalidando o perfil e os metadados de família e exigindo `runner: opencode` no papel. Em
DSH/Muse/Antigravity e no harness Codex, com `--run` e `--unit`, confere ainda o papel esperado
pelo nível da unidade com `sk_codex_profile.check_unit_role` (independente de `orchestrator_risk`:
X_risk só é esperado quando existe no perfil, senão X continua valendo; `implementer_fallback` é
aceito no normal e recusado no complexo) e recusa (saída 2) o papel trocado (ex.: `--role arbiter`
em unidade complexa cujo árbitro é `arbiter_risk`). O
`sk_profiles.py resolve`/`sk_state.py init` recusa o runner
em papel/harness/modelo fora dessa lista, citando a chave; modelo da OpenAI nunca vai pelo runner
OpenCode (use `runner-codex.md`). O perfil confirmado manda no modelo/variante; o runner nunca
inventa modelo nem troca por fallback. Na validação de perfil/override (`check_model`,
`validate_profile`) o esforço/variante aceito é `low|medium|high|xhigh|max`; o
catálogo do OpenCode em execução continua sendo a fonte final do modelo escolhido. No harness
`opencode`, um override de papel nativo (sem `runner`) com família desconhecida é aceito quando
esse `check_model` valida modelo/esforço; `runner: opencode` continua recusado dentro do próprio
harness `opencode` (os papéis nativos de lá não usam esse runner).

Pré-requisitos: `opencode` no `PATH` com credencial do provider já guardada (`opencode auth list`;
o runner nunca lê nem imprime a chave); no macOS, `sandbox-exec` disponível (sem ele o contexto
falha, salvo `--no-sandbox` explícito); definição do agente presente na worktree ou instalada
globalmente (abaixo). O consumo da cota do provider (`opencode-go/...` ou prefixo `opencode-go/`)
entra no guard de [`cotas-e-pausa.md`](cotas-e-pausa.md) como fonte `opencode`.

## Definições dos agentes e precedência

As definições do repo estão em `agents/opencode/`:

- `skipper-implementador.md` (`mode: subagent`, `hidden: true`) — implementador/corretor;
- `skipper-revisor.md` — revisor somente leitura;
- `skipper-arbitro.md` — árbitro somente leitura.

O runner procura o arquivo primeiro em `<worktree>/.opencode/agents/<agente>.md` e depois no
diretório global do OpenCode (`~/.config/opencode/agents/<agente>.md`, ou
`$XDG_CONFIG_HOME/opencode/agents` quando `XDG_CONFIG_HOME` estiver definido). Uma definição na
worktree **sombreia** a global, a mesma precedência do próprio OpenCode; a política é validada
contra o arquivo encontrado (o corpo do arquivo do projeto é confiável). Arquivo ausente nos dois
lugares falha fechado com instrução para integrar `origin/<main_branch>` ou instalar os agentes globais do
Skipper. O prefixo dos agentes é `[harness.opencode].agent_prefix` do adaptador: `skipper` por
padrão, ou `ac` para convivência com a skill legada (o runner mapeia os nomes nesse prefixo).

A política esperada está nas definições: nega tudo por padrão e libera leitura, busca (`glob`,
`grep`), edição e shell do implementador; nega `.env`/`.env.*`, edição de `.opencode/agents/`,
`external_directory`, `git push|pull|fetch|rebase|switch|worktree|stash|clean|reset --hard`,
`git branch -D`, `git checkout -b`, `git checkout main`, `gh`, `curl`, `wget`, `ssh`, `scp`, MCP,
web, subagentes e perguntas. Para papéis somente leitura (revisor/árbitro) a política esperada
transforma as regras de edição em `deny`, nega os comandos de shell que o adaptador libera para o
implementador (bootstrap/build/testes focados) e mantém só a allowlist de inspeção (`git diff`,
`status`, `log`, `show`, `rev-parse`) além de leitura/glob/grep. O `probe` também valida a
**política resolvida** por `opencode debug agents`, que inclui a configuração global do usuário:
uma regra global que amplie o permitido reprova o probe.

## Probe antes do `init`

Junto dos demais probes, com o modelo/variante (ou papel, se o run já existe) confirmados:

```bash
python3 "$S/sk_opencode_runner.py" probe --worktree "$CANONICAL" \
  --model opencode-go/deepseek-v4.1-flash --variant max
# com o run já criado, o perfil do papel define modelo/variante:
python3 "$S/sk_opencode_runner.py" probe --run "$RUN_DIR" --worktree "$WT" --role implementer
```

`probe` confere em sequência: `opencode --version`; `sandbox-exec` ativo (ou explicitamente
desligado por `--no-sandbox`, que não é permitido aos papéis somente leitura); existência e
política do arquivo do agente encontrado; permissões resolvidas; cota do provider (se bloqueada,
devolve `status: quota_paused` e sai `10` sem chamar modelo); resposta mínima do modelo (`OK`); e
`verification.match` da sessão exportada (modelo provider/model, variante, agente e diretório da
worktree). Ao final apaga a sessão de probe. Saída `0` com `ok: true` libera a cadeia; `ok: false`
ou saída `2` é erro de capacidade/perfil: mostre o check que falhou e peça decisão ao autor
(corrigir, trocar modelo/variante ou escolher o papel nativo) — nunca substitua sozinho. Se o
primeiro probe falhar com "agente não encontrado", repita uma vez antes de tratar como erro de
capacidade (transitório conhecido). Em `--dry-run` o `run` só imprime o argv/ambiente/perfil de
sandbox.

## Invocação do `run`

### Implementador e corretor

```bash
python3 "$S/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role implementer --prompt-file "$RUN_DIR/prompts/<ID>-coder.md"
# complexo/risco:
python3 "$S/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role implementer_risk --prompt-file "$RUN_DIR/prompts/<ID>-coder.md"
# correção/retomada: mesma sessão devolvida pelo runner, template Fixer
python3 "$S/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role implementer --session <ses_…> --prompt-file "$RUN_DIR/prompts/<ID>-fixer.md"
```

O prompt vem do template em `handoff-templates.md` (§1/§3) em arquivo; o runner não injeta
preâmbulo (a camada de limites é a definição do agente em `.opencode/agents/`). Internamente ele
chama `opencode run --standalone --agent <agente> --model <provider/model>#<variante> --format
json --title <prefixo>-<role>-<unit> [--session <ses_…>] <prompt>`, com o agente escolhido pelo papel e
prefixo do adaptador (título segue o prefixo efetivo de `agent_for`: `skipper-` por padrão,
`ac-` quando `harness.opencode.agent_prefix = "ac"`). Unit ID aceita `US-NNN`/`BUG-NNN` (3+ dígitos); a worktree precisa estar em
branch de escopo (não `main`/`master`/HEAD destacado).

Em unidade `android`, acrescente ao `run` o bloco de toolchain de `handoff-templates.md` §0.2 /
`runbook-execucao.md` §3 (`--allow-ro`, `--allow-rw`, `--env` do adaptador). O delta deste runner: o
cache Gradle do implementador tem de ser o diretório isolado irmão da worktree (não
`$HOME/.gradle`), e o runner recusa cache global, symlink, cache fora do padrão ou
`GRADLE_USER_HOME` que não seja o próprio cache isolado. Sem toolchain, pare e reporte.

### Revisor

Sessão **nova** por rodada; `--session` é recusado. Reserve a rodada antes com
`sk_state.py review-begin --run "$RUN_DIR" --unit <ID>` (o runner confere a reserva, grava
`launched_at`/pid/runner e recusa relançar a mesma rodada antes do bind; use `review-cancel` e novo
`review-begin` se precisar relançar):

```bash
python3 "$S/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role reviewer --review-round <N> --prompt-file "$RUN_DIR/prompts/<ID>-review-r<N>.md"
# rodada extra/3: somente com a resposta literal da pergunta dedicada review_extra (D7)
python3 "$S/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role reviewer --review-round 3 --author-approved "<texto literal>" \
  --prompt-file "$RUN_DIR/prompts/<ID>-review-r3.md"
```

`--role reviewer` cobre o revisor normal/risco conforme o perfil (e `reviewer_risk` também é
aceito para compatibilidade com perfis legados); o orçamento vem de `delivery.review_budget` +
`review_extra_with_author` via `sk_review`/`sk_delivery`. Com o orçamento default (`review_budget=2`
e `review_extra_with_author=true`), as rodadas permitidas são 1, 2 e a extra 3: `--author-approved`
é **recusado** nas rodadas dentro do orçamento (1 e 2; `review_scope`, saída 2), é **obrigatório**
com a resposta literal registrada na pergunta dedicada `review_extra` (`ask-extra-round` +
`resume --answer-file`, D7; "continue"/resposta de `resume_confirm` nunca vale) na rodada extra
(`budget + 1`, default 3; sem ela `review_approval_required`) e não existe rodada 4 (rodada acima
de `budget + 1` é `review_limit`; com `review_extra_with_author=false` não há rodada extra). A
aprovação fica registrada no resultado e no registro da rodada. Em Android, a revisão final
(`--final-review`) é um modo separado: exige `--run`, papel de revisor, sessão nova e dispensa
`--review-round`; usa `--correction-round 2|3` (opcional) e `--author-approved` quando a correção
exigir autorização (rodada ≥3/extensão exige a pergunta dedicada `review_extra` respondida via
`resume`, D7), e importa a prova pelo mesmo contrato de `sk_unit.py` (`entrega.md`).

**Modo `convergence`:** rodada além do orçamento que o `review-begin` já liberou (`released_by_local`
ou `released_by_convergence` na reserva) roda **sem** `--author-approved`, que é recusado nela. Na
revisão final quem decide é o motor (`review-final --start`, chamado pelo runner antes do modelo).
Sem essa liberação, vale a regra acima.

### Árbitro

Sessão nova por chamada, somente leitura; `--session`, `--review-round`, `--final-review` e
`--author-approved` são recusados. `--call` é o rótulo curto (`triagem-r1`, `criterios`; padrão
`[a-z0-9][a-z0-9-]{0,40}`), obrigatório e exclusivo do árbitro; o mesmo rótulo já concluído não
roda de novo, use outro rótulo:

```bash
# risco normal: roles.arbiter
python3 "$S/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role arbiter --call triagem-r1 --prompt-file "$RUN_DIR/prompts/<ID>-arbiter.md"
# risco alto/[Opus]/fundação Android: roles.arbiter_risk
python3 "$S/sk_opencode_runner.py" run --run "$RUN_DIR" --worktree "$WT" --unit <ID> \
  --role arbiter_risk --call criterios --prompt-file "$RUN_DIR/prompts/<ID>-arbiter.md"
```

O prompt vem do template §4 de `handoff-templates.md`. O resultado traz `final_text` com a resposta
para o orquestrador decidir; a `verification` é a prova do perfil efetivo. Em DSH/Muse/Antigravity
e no harness Codex, `--role arbiter` e `--role arbiter_risk` precisam bater com o nível da unidade
(`sk_codex_profile.check_unit_role`): o papel trocado é recusado com saída 2; sem `arbiter_risk` no
perfil, `arbiter` continua valendo no complexo.

### Saída, entrega incompleta, verificação e limites

Limites de execução: `--timeout-minutes` (padrão 180) encerra como `timeout`; `--idle-minutes`
(padrão 30) sem atividade encerra como `stalled`. `--out-dir` grava a evidência fora do run (uso
pré-voo/manual), `--dry-run` imprime argv/ambiente/perfil de sandbox sem iniciar e `--session`
continua a sessão do implementador. A saída JSON traz `status` (`completed`, `incomplete`,
`failed`, `timeout`, `stalled`, `interrupted`), `errors`, `session` (`ses_…`), `final_text`,
`verification`, `git` (`head`, `branch`, `dirty_files`, `dirty_paths`), `delivery`, `result_file`,
`quota` (quando houve check) e `limit` (classificador de limite/cota; `null` fora de falha de
limite). Códigos de saída: `0` = `completed` **e** `verification.match`; `1`
= falha/incompleto/divergência de perfil; `2` = uso/perfil inválido/política do agente; `4` =
limite/cota detectado (`status: failed` e `limit` preenchido; o probe também devolve `limit` e sai
`4`); `10` = cota bloqueada (`quota_paused`, o modelo não foi iniciado); `20` = run parado
(`run_stopped`). O classificador reusa o formato dos erros do OpenCode já vistos no runner:
evento `{"type":"error","error":{"type":"provider.quota"|...,"message":...,"status":402|429,
"resets_at":...}}` (inclusive campos `resets_at`/`resetsAt` em segundos/milissegundos, como nos
leitores nativos de cota), com `provider: opencode`, `kind: quota|rate_limit` e `reset_at` ISO com
offset ou `null` (ex.: saldo insuficiente sem horário de reset). Cota bloqueada nunca aciona
fallback. No Claude Code, se o runner foi lançado em Bash em segundo plano,
o arquivo de saída traz o JSON seguido de `[exited with code N]`: leia com `Read` (ou corte a
última linha antes de `json.load`), não faça parse direto do arquivo inteiro.

Para implementador, `delivery.complete` exige árvore limpa e `## Relatório final` como primeira
linha não vazia de `final_text` (normalizada em NFC), com corpo; sem uma das duas o status vira
`incomplete` mesmo que o processo tenha saído. A reação é retomar a mesma sessão (`--session
<ses_…>`) com o template Fixer pedindo commit/relatório; não abra review nem publique a branch
antes de `completed`. Se a sessão foi perdida, crie sessão nova com os achados/estado real da
worktree. Registre em `queue[i].agents` `session`, `role`, `runner: opencode`, `model`, `effort`
(variante), `started_at`, `ended_at`, `mission` (≤50), `result_file` e `call` quando árbitro; só
feche `ended_at` com o retorno efetivo.

Conferência do perfil efetivo: `verification` exporta a sessão via `opencode session export
--standalone` e compara, em todas as mensagens do assistente, modelo provider/model, variante,
agente e diretório real da worktree (`match: true`); `verify` repete a conferência:

```bash
python3 "$S/sk_opencode_runner.py" verify --run "$RUN_DIR" --worktree "$WT" \
  --role implementer --session <ses_…>
```

`match: false` é divergência de perfil: pare por § Falha de `harness-e-modelos.md`, nunca aceite o
resultado nem troque modelo. O OpenCode pode não aplicar o `model` da definição do agente no
`run`; por isso o runner passa `--model provider/model#variante` e a verificação é obrigatória.

## Registro compartilhado e evidência

Os quatro runners compartilham `$RUN_DIR/external-agents/` (um JSON por agente/rodada/chamada) e
`$RUN_DIR/evidence/`:

- implementador: `external-agents/<ID>.json` (sem sufixo de papel; conflito de escrita impede
  outra sessão ativa na unidade);
- revisor: `external-agents/<ID>-<role>-r<rodada>.json` (ex.:
  `<ID>-reviewer-r1.json`/`<ID>-reviewer_risk-r1.json`); revisão final acrescenta
  `-final-<review_id>`;
- árbitro: `external-agents/<ID>-<arbiter|arbiter_risk>-<rótulo>.json`.

O registro guarda `unit`, `role`, `runner` (quando houver), `pid`, `status`
(`running`/`completed`/`failed`/`incomplete`/...), `started_at`, `ended_at`, `model`, `variant`,
`session`, `events`, `result`, `last_event_at`, `verified`, `dirty_files`, `delivery`,
`author_approval` quando houver. A evidência em `evidence/` usa o rótulo
`<role>-<ID>[-r<N>|-<call>][-final-<id>]-<timestamp UTC>` e grava
`.prompt.md`, `.events.jsonl`, `.stderr.log` e `.result.json`.

```bash
python3 "$S/sk_opencode_runner.py" status --run "$RUN_DIR"
```

`status` não altera o estado do run: agrupa os registros em `active` (processo do runner vivo),
`finished` (status diferente de running) e `lost` (registro running com PID morto; reconcilie
commits/arquivos antes de relançar; nunca duplique `active`). Um `active` de escrita bloqueia
qualquer outro agente na mesma unidade; modos somente leitura diferentes coexistem (rodada de
correção e revisão final no mesmo SHA, árbitro enquanto revisor roda), mas o mesmo modo ou uma
escrita duplicada é recusado.

**Métricas:** `sk_metrics.py collect --run "$RUN_DIR" --unit <ID> --write` lê
`step_finish.part.tokens` dos `.events.jsonl` em `evidence/` casando pelo `sessionID`/sessão
gravada (dedupe por `part.id`); se não houver eventos, faz uma tentativa única e somente leitura de
`opencode session export` (desative com `--no-opencode-export` se necessário). O registro em
`queue[i].agents` preciso (`session`, `runner: opencode`, `role`, `model`, `effort`, tempos e
`result_file`) é o que atribui os tokens ao papel; sem sessão/eventos a métrica vira `null` com
aviso, nunca zero.

## Sandbox e contenção (macOS)

O `Context` do runner roda `opencode` dentro de `sandbox-exec` (perfil gerado por chamada em
diretório temporário, modo 600) com ambiente limpo: só variáveis seguras (`PATH`, `HOME`, `USER`,
`LOGNAME`, `SHELL`, `TMPDIR`, `LANG`, `LC_ALL`, `LC_CTYPE`, `TERM`, `DEVELOPER_DIR`) mais
`[sandbox].env`/`--env` permitidos (nomes que pareçam segredo — TOKEN/SECRET/KEY/PASSWORD/
CREDENTIAL/AUTH — são recusados), `PWD` fixado na worktree e
`OPENCODE_DISABLE_AUTOUPDATE=1`/`OPENCODE_DISABLE_FILEWATCHER=1`.

- O perfil nega leitura/escrita do `$HOME` e reabre só o necessário: worktree, `.git` comum,
  diretórios do OpenCode, Xcode/Simulador e caches permitidos, mais `--allow-ro`/`--allow-rw`
  explícitos; `--allow-ro` tem precedência quando aninhado dentro de `--allow-rw` (e vice-versa,
  o `ro` fica só leitura). Para papéis somente leitura o perfil ainda nega escrita na worktree e
  no `.git` comum.
- **Estado do run negado por padrão.** `--allow-rw`/`--allow-ro` que caem no estado dos runs só
  valem numa **subpasta de um run** (ex.: `--allow-rw "$RUN_DIR/evidence/<algo>"`); a raiz do
  estado e a pasta do run inteiro são recusadas (saída 2). `state.json`, `RUN_LOG.md` e
  `CONTEXTO.md` continuam negados por literal mesmo dentro da subpasta liberada; a subpasta
  liberada fica inteira visível ao agente. Config/hooks do `.git` comum seguem negados.
- O `swiftc` roda plugins de macro sob outro `sandbox-exec` e o macOS recusa sandbox aninhado; o
  runner aponta `XCODE_XCCONFIG_FILE` para um xcconfig temporário com
  `OTHER_SWIFT_FLAGS = $(inherited) -disable-sandbox`, só no processo do filho. O build do
  orquestrador não muda.
- **Nunca autoinicia o serviço compartilhado do OpenCode confinado.** Toda chamada sob sandbox
  exige `--standalone` (servidor privado do processo) ou é uma das quatro flags globais que a CLI
  resolve antes de falar com qualquer servidor (`--version`/`-v`/`--help`/`-h`); qualquer outro
  argv é recusado (`Usage`, saída 2) antes de rodar `opencode`. Sem essa recusa, um comando sem
  `--standalone` deixaria a CLI descobrir/autoiniciar `opencode serve --service` via
  `~/.local/state/opencode/service.json` — nascido sob `sandbox-exec`, esse processo persiste fora
  do runner negando leitura para si e para os filhos (git, MCPs, inclusive a ponte do Paseo), até
  alguém reiniciá-lo manualmente fora do sandbox. Incidente e decisão em `docs/DESIGN.md` §13 (D24).
- **Limites que permanecem:** nomes de diretórios ancestrais da worktree são visíveis; o shell tem
  rede aberta e não filtra conteúdo; a negação de `.env` é política do agente, não fronteira de SO
  para `cat` via shell; o agente lê a configuração global do OpenCode dentro do allowlist (pode
  conter chaves MCP) e o que ele lê vai ao provider do modelo. `--no-sandbox` só com autorização
  explícita do responsável e é registrado no resultado; papéis somente leitura nunca o aceitam.

## Falha de capacidade e fallback

`status: failed`/`incomplete`/`timeout`/`stalled`/`interrupted`, política ou sandbox ausente,
`verification.match: false`, agente ausente ou `opencode` sem resposta:
- `verification.match: false`, política/sandbox/agente ausente não são capacidade → `waiting_user`
  (`other`) com diagnóstico, sem trocar modelo.
- Falta de crédito/saldo, `provider.quota`, provider/modelo indisponível podem acionar o
  `implementer_fallback` **somente** no nível normal, unidade sem `[Opus]`/fundação Android e se o
  autor tiver pré-autorizado; o harness decide o lançamento nativo do fallback (ver
  `harness-claude.md`/`harness-opencode.md`). Sem fallback, erro de capacidade → `waiting_user`.
  O guard de cota (saída 10) nunca aciona fallback. Quando o erro é limite/cota com reset
  conhecido, o runner sai `4` com `limit` (`kind`, `provider`, `reset_at`); registre a espera com
  `sk_state.py wait-limit` para retomar o mesmo passo/papel/modelo/sessão no reset (se o reset
  passar do teto vira pergunta ao autor; se `reset_at` for `null`, é a regra de capacidade acima).
  A parada por limite não troca o modelo.
