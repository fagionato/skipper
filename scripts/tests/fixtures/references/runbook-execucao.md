# Runbook de execução — pipeline por user story (e por bug)

Procedimento operacional do orquestrador da skill `skipper`. Siga na ordem; **cada passo**
atualiza `state.json` + `RUN_LOG.md` e faz `beat` (ver `state-e-retomada.md`). Comandos assumem as
variáveis:

```bash
CANONICAL="$HOME/Dev.local/Projeto"                    # checkout principal (descubra, não presuma)
RUN_DIR="$HOME/Library/Developer/skipper/runs/<run-id>"
SKILL_DIR="<diretório desta skill>"
WT_BASE="$HOME/Dev.local/projeto-worktrees"            # raiz; a base do run (<raiz>/<run-id>) fica no estado
HARNESS="opencode|claude|codex"                      # DSH usa o shim codex; § Identificar o harness
```

Descubra o `CANONICAL` sem tocar em nada:

```bash
GIT_COMMON="$(git -C "$(pwd)" rev-parse --path-format=absolute --git-common-dir)"
CANONICAL="$(dirname "$GIT_COMMON")"                 # <repo>/.git → raiz do checkout principal
```

## Codex e DSH — aplicação deste pipeline

No Codex, siga [`harness-codex.md`](harness-codex.md) § Codex — aplicação deste pipeline (papéis por risco e equivalência dos passos abaixo).

No DSH, siga [`harness-dsh.md`](harness-dsh.md): o estado usa o shim `--harness codex`, mas os
papéis e agentes reais são o default `dsh-profile-default.json`; implementação normal no Muse
headless, implementação de risco no runner Codex, revisores no DSH/Paseo e árbitro no Sol ou GLM
conforme o risco e a família do implementador. O pipeline, os gates e o delivery Android não mudam.

## 0. Preparação do run (uma vez)

O guard de [cota curta/semanal](cotas-e-pausa.md) vale após o `init`, antes de cada chamada de
modelo e após o retorno. Preserve o checkpoint ao receber saída 10; indisponibilidade segue com
aviso. O runner também verifica a cota no `probe` pré-init: saída 10 é espera, não fallback nem
pergunta de capacidade. Execute a retomada e a captura nativa descritas na referência do harness.

0. **Idempotência primeiro**: `python3 "$SKILL_DIR/scripts/sk_state.py" find --root "$HOME/Library/Developer/skipper/runs"`.
   - Run **ativo** (`running`/`waiting_user`) com o **mesmo escopo** → trate como `continuar`
     (`state-e-retomada.md` § reconciliação); não crie run novo.
   - Run ativo com **escopo diferente** → recuse, mostre o status do ativo e pare.
   - **Mais de um run ativo** (`all_active` com >1) → não toque em nenhum; reporte e pare.
   - Nenhum ativo → prossiga.
1. **Pré-condições**: identifique o harness (`harness-e-modelos.md`); `gh auth status` ok (sem isso
   não há PR/merge → `waiting_user`); git limpo na sua própria sessão;
   `git -C "$CANONICAL" fetch --prune origin main`.
2. **Fila**: snapshot e resolução (nunca leia a `STORIES.md` de uma worktree desatualizada). O run
   dir ainda não existe, então use um temp:

   ```bash
   TMPD="$(mktemp -d -t ac-exec-fase)"
   git -C "$CANONICAL" show origin/main:STORIES.md > "$TMPD/stories.md"
   git -C "$CANONICAL" show origin/main:SPEC.md > "$TMPD/spec.md"
   git -C "$CANONICAL" show origin/main:BUG_REPORTS.md > "$TMPD/bug-reports.md"
   python3 "$SKILL_DIR/scripts/sk_queue_stories.py" resolve --file "$TMPD/stories.md" --phase 12 --spec "$TMPD/spec.md" \
     --bug-reports "$TMPD/bug-reports.md" > "$TMPD/queue.json"   # fase: US + bugs da fase (padrão)
   # ou: --from US-100 --to US-105 | --us US-317 (sem --bug-reports)
   # fila de bugs (§ Fila de bugs):
   python3 "$SKILL_DIR/scripts/sk_queue_stories.py" resolve --file "$TMPD/bug-reports.md" --bugs BUG-170,BUG-164 > "$TMPD/queue.json"
   ```

   A saída é JSON: `us[]` com `id`, `title`, `phase`, `platform`, `foundation`, `opus_marker`,
   `done`, `open`, `total` (`platform` vem de `Plataformas`/`plataformas`, default `ios`;
   `foundation`/`opus_marker` marcam o **metadado** `**[fundação]**`/`**[Opus]**` no fim do título ou
   de uma linha de prosa da US — fora de critérios/continuações, código inline, citação ou menção
   narrativa/descritiva; `opus` é a marca da §16). Unidade `ambos` no escopo é recusada com a mensagem do P5.1:
   não crie run, informe o autor. Na fase, os bugs
   citados nos itens da §16 vêm depois das US, na ordem dos itens, e `scope.bugs` lista os IDs. Fase
   que cita bug sem `--bug-reports` é erro. `--without-phase-bugs` só entra por pedido explícito do
   autor, registrado no log. Fila vazia ou escopo
   inexistente → reporte e pare (não crie run) — antes de responder, procure o motivo:
   `gh pr list --search "<escopo> in:title" --state open --json number,title` (uma fase pode estar
   num PR de especificação aberto; informe o PR e que o run deve esperar o merge). `done:true` entra
   na fila como `merged` apontando para a própria `main` (será pulada).

3. **Pré-voo de decisões e briefing** (aprendizado do run dos bugs do enxame, 2026-10-26: as decisões
   recolhidas antes do run eliminaram as pausas no meio dele). Leia cada unidade da fila (bloco da US
   ou do bug, § da SPEC citadas, arquivos que ela aponta) e escreva em `$TMPD/briefing.md`, por
   unidade: objetivo em 1–2 linhas, arquivos/subsistemas prováveis, **risco** (`normal`/`alto`,
   `harness-claude.md` § Perfil por risco), dependências com outras unidades da fila, se precisa de
   QA do autor, pontos de parada e as **decisões de produto previsíveis** (valor, texto, limite,
   comportamento que a SPEC/US não fecha). **O briefing de cada unidade segue os nove campos de
   `handoff-templates.md` §0.1** (objetivo, onde mexer, reuso, armadilha, não-objetivos, prova por
   critério, leitura dirigida, decisões/paradas, foco da revisão): é ele que vira o prompt do
   implementador e do revisor, então confira com busca cada arquivo e símbolo citado e marque como
   "hipótese" o que não conferiu. Com `arbiter` no perfil e orquestrador de modelo mais fraco que o árbitro
   (perfil leve do Claude Code; OpenCode), quem escreve o briefing é o árbitro (§ Árbitro); você confere e apresenta. Nesse caso a
   confirmação do passo 4 acontece em duas mensagens, porque nenhum modelo roda antes de o autor
   aceitar o perfil: primeiro fila + perfil + restrições (e o `probe` do árbitro); depois do aceite, o
   árbitro escreve o briefing e você apresenta as decisões do pré-voo. Ordene a fila por dependência e por arquivos compartilhados
   (unidades que tocam o mesmo script/subsistema em sequência, a que cria um padrão antes da que o
   reaproveita); em US de fase/range, só reordene com motivo e diga isso ao autor. **Espaço em disco
   (unidades Android):** confira o espaço livre na base de worktrees do run antes de abrir a primeira
   unidade Android — cada unidade usa um cache Gradle isolado de ~1–2 GB mais os `build/` da
   worktree. O `sk_unit.py open` avisa (sem bloquear) quando o livre fica abaixo de
   `ANDROID_MIN_FREE_BYTES` em `scripts/sk_unit.py` (5 GiB); com o aviso, libere espaço antes de
   seguir. A limpeza automática pós-merge remove `.gradle-<unidade>`, `build/`, `android/build/` e
   todo `android/<módulo>/build/` das unidades já mescladas, esperando os daemons Gradle/Kotlin
   saírem do cache e repetindo a remoção (BUG-290); o `open` de cada unidade Android também varre
   `.gradle-<unidade>` que tenha sobrado de unidade já mesclada (unidade com QA do autor ainda
   pendente é preservada, pois a QA usa a worktree). O cache irmão da worktree de integração
   (`.gradle-<unidade>-integration-<sha12>`, alvo vigente e os arquivados por supersede) sai no
   `integration-complete` e na mesma varredura, em modo só-cache: os builds da worktree de
   integração não são validados nem removidos ali, e unidade com QA do autor ainda pendente é
   preservada também aqui (BUG-293). `~/.gradle` e o AVD nunca são
   tocados automaticamente — se ainda faltar espaço, é limpeza manual com o autor.
4. **Confirmação de fila + perfil + decisões + restrições** (`harness-e-modelos.md` § Confirmação do
   perfil): numa só mensagem, apresente a fila resolvida (em ordem, com fase/título e
   `done`/`partial`/`pending`; na fila de bugs, também o risco e se precisa de QA), a tabela de
   modelo/esforço por papel (com o perfil leve como opção, `harness-claude.md` § Perfil por risco; no
   OpenCode, a matriz de risco e [Opus] de `harness-opencode.md` § OpenCode — perfil default; se as
   unidades pedem orquestradores diferentes, quais pedem cada um e o
   [orquestrador único do run](harness-e-modelos.md#orquestrador-único-do-run) proposto; as unidades
   **[Opus]** e as **fundações Android**,
   com a seleção do harness; no Claude Code, pergunte se o **fallback do implementador** fica
   pré-autorizado em `harness-claude.md` § Fallback do implementador), **as decisões do
   pré-voo** (cada uma com alternativas e sua recomendação) e o pedido de **restrições do run** (ex.:
   "algo que não pode mudar sem você?"); faça **uma pergunta** e **encerre o turno**, sem criar run.
   Decisão que só aparecer durante a implementação segue o `waiting_user` normal.
   **Handoffs para OpenCode e Claude.** Aplique a autorização permanente de `AGENTS.md` § Handoffs
   para OpenCode e Claude. Inclua no pré-voo as unidades, os papéis, o modelo e o provedor, o
   material do handoff e o acesso à worktree. Registre no log o escopo coberto antes de lançar
   os agentes. Qualquer confirmação adicional previsível entra na mesma etapa de pré-voo.

   Na resposta: valide as alterações, `fetch` de novo e, se `origin/main` avançou, resolva a fila outra
   vez (mudança na fila → reapresente antes do `init`). Grave o perfil aceito em `$TMPD/profile.json`;
   as decisões e as restrições (literais, como o autor disse) vão ao estado logo depois do `init`.
   Papel com `runner: codex` (default: `reviewer_risk` no Claude Code): rode também o
   `sk_codex_runner.py probe` antes do `init`, com `--role`, `--model` e `--effort` de cada modelo
   distinto ([runner Codex](runner-codex.md)).
   Árbitro no OpenCode: rode o probe do runner do perfil antes do `init` — `sk_claude_runner.py probe`
   ([runner Claude](runner-claude.md#probe-antes-do-init)) ou `sk_codex_runner.py probe --role arbiter`
   ([runner Codex](runner-codex.md#árbitro-no-opencode-papel-arbiter)).
   Implementador com `runner: opencode` (default no Claude Code): rode antes o
   [`probe`](runner-opencode.md#implementador-externo-opencode); `ok: false` ou erro de pré-voo →
   pergunte ao autor, sem `init`.
   Papel externo do Codex com `runner: muse` (só `implementer`/`reviewer_risk` sempre;
   `implementer_risk`/`reviewer` no perfil por risco): rode antes do `init` o
   `sk_muse_runner.py probe` com o `--role` de cada combinação usada pela fila
   ([runner Muse](runner-muse.md)); `ok: false` ou erro de pré-voo → pergunte ao autor, sem
   `init` — nunca troque o runner por conta própria.
5. **Crie o run** (no Claude Code, `--orchestrator-session` e `--model` vêm de
   `sk_claude_profile.py session`; no OpenCode, de `$OPENCODE_SESSION_ID` e do perfil):

   ```bash
   ORIGIN_MAIN="$(git -C "$CANONICAL" rev-parse origin/main)"
   RUN_DIR="$(python3 "$SKILL_DIR/scripts/sk_state.py" init \
     --root "$HOME/Library/Developer/skipper/runs" \
     --scope "<input>" --kind phase|range|single|bugs \
     --queue-file "$TMPD/queue.json" \
     --canonical "$CANONICAL" --worktrees-base "$WT_BASE" \
     --harness "$HARNESS" --orchestrator-session "<sessão real>" --model "<modelo real>" \
     --profile-file "$TMPD/profile.json" \
     --origin-main "$ORIGIN_MAIN")"
   cp "$TMPD/stories.md" "$RUN_DIR/stories-origin-main.md"     # fila de bugs: bug-reports-origin-main.md
   cp "$TMPD/bug-reports.md" "$RUN_DIR/bug-reports-origin-main.md"   # fase com bugs ou fila de bugs
   cp "$TMPD/briefing.md" "$RUN_DIR/briefing.md"
   python3 "$SKILL_DIR/scripts/sk_state.py" set --run "$RUN_DIR" constraints '<json: lista literal>'
   python3 "$SKILL_DIR/scripts/sk_state.py" set --run "$RUN_DIR" decisions '<json: [{unit,question,answer,canonical}]>'
   ```

   O `init` já cria o `CONTEXTO.md` com as seções fixas (`state-e-retomada.md` § CONTEXTO.md);
   unidade Android `[fundação]`/`[Opus]` já nasce com `queue[i].risk: alto` e com os marcadores que
   selecionam os dois papéis de risco (`implementer_risk` + `reviewer_risk`, D-029); as demais nascem
   `normal` — eleve no pré-voo quando a §16 mandar. Decisão do pré-voo que fecha regra/comportamento
   vira documentação canônica no PR da unidade correspondente (SKILL.md §6), não antes.
6. **Registre no log**: autorização permanente (§0 do SKILL.md), escopo, fila resolvida, perfil aceito
   (com a origem), decisões, restrições e a data.
7. **Arme a retomada automática** do harness (`state-e-retomada.md` § Retomada automática): OpenCode →
   watchdog (comando no SKILL.md §3); Claude Code → cron na sessão + `sk_state.py arm`; Codex →
   heartbeat nesta conversa + `sk_state.py arm --automation-id`. Retomada não
   armada no Claude Code = não declare o run protegido; registre no log e avise o autor.
   No Claude Code, ligue também a sentinela fora da sessão (`harness-claude.md` § Sentinela fora da
   sessão) e faça a primeira leitura de cota (§ Cota e pausa do mesmo arquivo).
8. **Anuncie o início** ao autor: fila, quantidade, onde está o log (`$RUN_DIR/RUN_LOG.md`) e que ele
   será chamado apenas se algo precisar dele.
9. **Notificações**: se o harness expõe o MCP de Reminders (OpenCode), garanta a lista
   `Projeto — Execução` (`reminders_lists(action="create", name="Projeto — Execução")` se faltar); sem esse
   MCP (Claude Code), os lembretes são pulados e o Telegram/Mac seguem valendo. Se a config do
   `notify.sh` não existir, avise o autor **uma vez** que ele pode habilitar o canal com
   `setup-telegram`/`discover-chat`/`test` (§11). O run segue normalmente sem canal externo.

## Fila de bugs

Escopo `BUG-NNN …` (kind `bugs`) e bugs da fase (kind `phase`, SKILL.md § Bugs da fase): cada bug do
`BUG_REPORTS.md` é uma unidade do mesmo pipeline, com as regras do `RUNBOOK_NEW_BUG_REPORT.md` no lugar
das de US:

- Fila na ordem dada pelo autor (ou a do pré-voo, confirmada); `status: resolved|wont_fix` na
  `origin/main` = já entregue (pulado). `deferred`/`in_progress` entram como pendentes; `deferred` só
  com o autor confirmando no pré-voo.
- Branch `fix/bug-NNN-<slug>` (slug do objetivo do briefing). Branch/PR pré-existente segue o §1.
- **Primeiro commit da branch, do orquestrador:** `status: in_progress` no bloco do bug (uma única
  chave `status:` por bloco). Se a causa raiz do report estiver desatualizada, corrija o report
  aqui, antes do handoff.
- O "critério" é o bug inteiro: sintoma resolvido + **teste de regressão** que falha sem a correção
  (exceção de arte do runbook de bugs). O coder entrega; o orquestrador fecha `resolucao`,
  `spec_delta_final`, `regressao` e `status: resolved` (ou `wont_fix`/`deferred` + motivo) na branch,
  antes do PR (§6). Título do PR: `fix: <BUG-NNN> — <objetivo>`.
- Causa incerta (flake, falha intermitente, sintoma sem reprodução): coder no **modo diagnóstico
  primeiro** (`handoff-templates.md` §1).
- Bug novo descoberto no caminho não entra na fila: vai ao `CONTEXTO.md` (§ Fora do escopo) e ao
  relatório final como candidato. Se o autor mandar registrar, abra o report (status `deferred`) no PR
  da unidade relacionada.

### Opção por etapas

Se o pré-voo confirmou um plano, aplicar [bugs-em-etapas.md](bugs-em-etapas.md) dentro da unidade:
substitui o loop coder/review/fix/verificação por etapa, sem executar fechamento/PR/QA entre elas.
Na retomada, consultar seu checkpoint antes de relançar agentes. Sem plano, seguir os passos normais.

## 1. Seleção da próxima US

- Percorra a fila em ordem; escolha a primeira com status `pending` (ou `partial`, ver abaixo)
  cujas dependências estejam entregues. Dependência Android com delivery exige `phase: merged`
  e recibo confirmado; PR `MERGED` com `merged_pending_validation` ainda bloqueia. Qualquer
  dependência ainda em implementação, revisão, desenho, QA ou integração impede selecionar a US.
  Nenhuma disponível: reconcilie as unidades ativas. Na retomada de papel externo com
  `runner: muse`, o `status` é `sk_muse_runner.py status --run "$RUN_DIR"` (grupos
  `active`/`finished`/`lost`): nunca duplique agente `active`; em `lost`, reconcilie commits e
  arquivos da worktree antes de relançar sessão nova do mesmo papel
  ([runner Muse](runner-muse.md#registro-retomada-e-métricas)). QA/desenho exige `waiting_user` (`user_qa`,
  §7.5); integração pendente segue `delivery-state.md` (checks/review ou PR corretivo). Só vá ao
  passo **9 (fim)** quando todas estiverem entregues ou puladas por já entregues. Não encerre
  nem contorne a dependência pela ausência de unidades disponíveis.
- **`partial`**: a US tem alguns critérios `[x]` na `main` e outros `[ ]`. Não é bloqueio: crie a
  worktree normalmente e entregue ao coder **apenas os critérios abertos** (`sk_queue_stories.py show` para
  listar). Critérios já entregues não se refazem.
- **Branch/PR pré-existente** para a US (remota `feat/us-NNN-*` ou `fix/bug-NNN-*`, local, worktree ativa, ou PR aberto
  via `gh pr list --head`) → **`waiting_user`** (`preexisting_branch`) com os detalhes encontrados
  (branch, commits à frente, PR). **Nunca** adote/ignore por conta própria. Exceção: a própria US do
  run em retomada é tratada pelo passo 5 (QA) ou pela reconciliação.
- Registre `current_us` (`status: in_progress`) e o agente inicial no log.

## 2. Worktree da US

`WT_BASE` abaixo é o `repo.worktrees_base` gravado no estado (a base do run, não a raiz).
Sem `--worktrees-base` no `init`, a base vira `<canonical>-worktrees/<run-id>` (a convenção dos runs,
ex.: `~/Dev.local/projeto-worktrees/<run-id>`) e fica registrada no `RUN_LOG.md`; a opção explícita
continua vencendo. Runs antigos com `worktrees_base: null` usam a mesma base padrão ao serem lidos.

```bash
python3 "$SKILL_DIR/scripts/sk_unit.py" open --run "$RUN_DIR" --unit <US-NNN|BUG-NNN>   # [--slug <texto>]
```

Um comando faz o passo inteiro e a checagem de pré-existência do §1: `fetch`, procura branch
remota/local, worktree e PR aberto da unidade, cria branch + worktree a partir de `origin/main`
(`feat/<us-nnn>-<slug>` ou `fix/<bug-nnn>-<slug>`), confere a árvore limpa, roda `make gen` (worktree
nova não tem `.xcodeproj`) e grava `worktree`, `branch`, `base_main`, `status: in_progress` e
`current_us`. A saída é um JSON com `ok`, `done[]` e `failed: {check, detail}`. `failed.check:
"preexisting"` → `waiting_user` (`preexisting_branch`) com o detalhe devolvido; o script nunca adota
nem apaga. Reexecutar depois de uma queda é seguro (idempotente). Todos os subcomandos do
[`sk_unit.py`](../scripts/sk_unit.py) seguem esse contrato: saída 0 = feito, 1 = uma checagem do
procedimento falhou e a decisão é sua, 2 = erro de uso ou ambiente. Eles existem para a mecânica não
custar um turno por comando; se um deles falhar de forma que você não entende, rode os comandos do
procedimento à mão (`AGENTS.md` § Git Workflow) em vez de forçar.

No app Claude Code, a sessão pode ficar presa a uma worktree e recusar `git -C`/`cd` para outra: siga
`harness-claude.md` § Claude Code — sessão presa a uma worktree.

Registre: `current_us.worktree`, `.branch`, `base_main` (`git -C "$CANONICAL" rev-parse origin/main`).
Unidade `android` só abre com o brief já registrado (`artifacts --brief`, §2.1): sem ele o `open`
falha com `missing_brief` e nenhuma worktree é criada.

## 2.1 Brief da unidade (`platform: android`)

O pacote Android não lê a SPEC inteira: o orquestrador compila o brief **antes da worktree** (o
`artifacts` só precisa do run dir) e o implementador e o revisor recebem o brief
(`MULTI_AGENT.md` §7/§11; template em `handoff-templates.md` §0.3). Run iniciado antes da US-411
não tem `platform`/`foundation`/`opus_marker`: preencha os três com `sk_state.py set` a partir do
bloco da US antes do `open` (`state-e-retomada.md` § state.json).

1. Monte `$RUN_DIR/brief-<unidade>.md` (≤25k tokens) com: objetivo e não-objetivos, US literal,
   base (regra do núcleo = código iOS + testes por range; apresentação = SPEC + inventário, não
   tradução), seções da SPEC citadas e linhas do §0, endereço **iOS** do BI-xx tocado
   (`PARITY.md` §7.3), contrato, arquivos a criar/modificar, aceite com comandos e guardrails.
2. Registre (copia para o run dir, confere o teto e grava `brief_path`):

   ```bash
   python3 "$SKILL_DIR/scripts/sk_unit.py" artifacts --run "$RUN_DIR" --unit <ID> \
     --brief "$RUN_DIR/brief-<unidade>.md"
   ```

3. No handoff, **cole o brief no prompt**: o runner OpenCode tem sandbox só da worktree e não lê o
   run dir; quando o harness permitir leitura externa, o caminho basta. Nunca mande ler a SPEC
   inteira. O `open` relê o `brief_path` e recusa `brief_grande` se o arquivo registrado foi reescrito
   acima do teto (invalidando a referência); registre um brief novo com `artifacts --brief`.
4. Guarde o relatório e a revisão no run com `artifacts --report`/`--review` (o estado atualiza
   `report_path`/`review_path`). A revisão guardada é a da última rodada; as anteriores ficam em
   `external-agents/` e no log.

## 3. Handoff ao coder (subagente implementador)

- Monte o prompt com `references/handoff-templates.md` §1 (autossuficiente: caminhos, branch, US,
  § da SPEC, critérios abertos, regras, comandos, trailer, proibições, formato do relatório), com o
  briefing da unidade, as decisões do pré-voo que a tocam, as **restrições do run** e o trecho do
  `CONTEXTO.md` (`state-e-retomada.md` § CONTEXTO.md). Em unidade `android`, o prompt leva o brief do
  §2.1 (colado) no lugar da leitura da SPEC inteira e os comandos de verificação do §5.
- **Qual implementador:** `queue[i].opus` **ou** (`queue[i].platform == "android"` e
  `queue[i].foundation`/`queue[i].opus_marker`) → `implementer_risk`; senão o `implementer` do
  perfil. No iOS a regra anterior continua: só `opus` sobe o implementador; risco alto sem `[Opus]`
  sobe apenas o revisor. No Claude Code, `implementer_risk` é o agente nativo
  (`Agent(subagent_type="ac-implementador")`, sem `model`/`effort` enquanto o perfil mantiver o
  frontmatter Opus `xhigh`); no OpenCode é `subagent(agent="general", model=<perfil do papel>)`
  (`references/harness-opencode.md` § OpenCode — perfil default); no Codex,
  `sk_codex_profile.py roles --run "$RUN_DIR" --unit <ID>` devolve o papel. O corretor da unidade é
  o mesmo papel que a implementou.
- **No Codex**, resolva os papéis da unidade e use o runner descrito em [perfil Codex](harness-codex.md#seleção-e-papéis-externos);
  com `runner: muse` num papel externo, o runner é o Muse ([runner Muse](runner-muse.md)), não o OpenCode.
- **Sandbox e toolchain numa unidade `android`:** o runner não enxerga o SDK, o AVD nem o cache do
  Gradle fora da worktree. Resolva os defaults do `docs/android/TOOLCHAIN.md` §3/§4 e valide antes do
  lançamento:

  ```bash
  export ANDROID_HOME="${ANDROID_HOME:-$HOME/Library/Android/sdk}"
  export ANDROID_SDK_ROOT="${ANDROID_SDK_ROOT:-$ANDROID_HOME}"
  export JAVA_HOME="${JAVA_HOME:-/opt/homebrew/opt/openjdk@21/libexec/openjdk.jdk/Contents/Home}"
  export ANDROID_AVD_HOME="${ANDROID_AVD_HOME:-$HOME/.android/avd}"
  # cache isolado da unidade FORA da worktree (irmão), para não sujar o git; nunca ~/.gradle
  export GRADLE_USER_HOME="$(dirname "$WT")/.gradle-$(basename "$WT")"
  # Maven local dentro do cache liberado (o sandbox nega ~/.m2), em append ao GRADLE_OPTS do autor
  export GRADLE_OPTS="-Dmaven.repo.local=\"$GRADLE_USER_HOME/m2\" ${GRADLE_OPTS:-}"
  for p in "$ANDROID_HOME" "$JAVA_HOME"; do
    [ -e "$p" ] || { echo "toolchain Android ausente: $p" >&2; exit 1; }
  done
  # Recuse symlink no cache; o runner também valida antes de conceder escrita.
  test ! -L "$GRADLE_USER_HOME" || { echo "cache Gradle symlink: pare e reporte"; exit 1; }
  mkdir -p "$GRADLE_USER_HOME"
  # Semear o cache isolado com modules-2 e journal-1/file-access.* do cache padrão: sem
  # isso cada unidade baixa o mundo do Maven Central do zero e esbarra no HTTP 429.
  # O journal vem antes dos módulos e é obrigatório: sem ele o Gradle trata os arquivos
  # clonados como não usados e a limpeza apaga o jar semeado, voltando à rede (429).
  # Só modules-2 e os dois file-access.* entram (daemon/ e caches/transforms-* ficam de
  # fora); os *.lock que a cópia trouxer são removidos do destino logo após copiar, e só
  # quando o destino existe (falha de cópia vira aviso, não aborta o lançamento); nunca symlink.
  # Parcial de cópia (journal ou modules-2) é removido no ramo de falha: a 2ª tentativa
  # não pode herdar cache sem journal nem journal truncado.
  # O journal ausente no destino é restaurado mesmo com modules-2 já presente; sem journal no cache padrão, modules-2
  # não é semeado (aviso >&2 abaixo) e a unidade segue sem cache semeado. Idempotente:
  # o que já está presente no destino não é recopiado.
  # cp -c é clonefile APFS (mesmo volume); || { rm -rf …; cp -R …; } cobre volume diferente/FS sem suporte (EXDEV) e o rm -rf evita copiar para dentro do destino parcial.
  mkdir -p "$GRADLE_USER_HOME/caches/journal-1"
  _journal_ok=0
  if [ -f "$HOME/.gradle/caches/journal-1/file-access.bin" ] && [ -f "$HOME/.gradle/caches/journal-1/file-access.properties" ]; then
    _journal_ok=1
    if [ ! -e "$GRADLE_USER_HOME/caches/journal-1/file-access.bin" ]; then
      cp -c "$HOME/.gradle/caches/journal-1/file-access.bin" "$GRADLE_USER_HOME/caches/journal-1/file-access.bin" 2>/dev/null || cp "$HOME/.gradle/caches/journal-1/file-access.bin" "$GRADLE_USER_HOME/caches/journal-1/file-access.bin" || { rm -f "$GRADLE_USER_HOME/caches/journal-1/file-access.bin"; echo "aviso: falha ao copiar journal-1/file-access.bin para o cache isolado; modules-2 não será semeado" >&2; _journal_ok=0; }
    fi
    if [ ! -e "$GRADLE_USER_HOME/caches/journal-1/file-access.properties" ]; then
      cp -c "$HOME/.gradle/caches/journal-1/file-access.properties" "$GRADLE_USER_HOME/caches/journal-1/file-access.properties" 2>/dev/null || cp "$HOME/.gradle/caches/journal-1/file-access.properties" "$GRADLE_USER_HOME/caches/journal-1/file-access.properties" || { rm -f "$GRADLE_USER_HOME/caches/journal-1/file-access.properties"; echo "aviso: falha ao copiar journal-1/file-access.properties para o cache isolado; modules-2 não será semeado" >&2; _journal_ok=0; }
    fi
  else
    echo "aviso: journal-1/file-access.bin ou file-access.properties ausente no cache padrão; semear modules-2 sem journal faria o Gradle descartar o cache semeado e voltar ao HTTP 429 — semeadura de modules-2 pulada" >&2
  fi
  if [ "$_journal_ok" = 1 ] && [ -d "$HOME/.gradle/caches/modules-2" ] && [ ! -e "$GRADLE_USER_HOME/caches/modules-2" ]; then
    cp -c -R "$HOME/.gradle/caches/modules-2" "$GRADLE_USER_HOME/caches/modules-2" 2>/dev/null || { rm -rf "$GRADLE_USER_HOME/caches/modules-2"; cp -R "$HOME/.gradle/caches/modules-2" "$GRADLE_USER_HOME/caches/modules-2"; } || { rm -rf "$GRADLE_USER_HOME/caches/modules-2"; echo "aviso: falha ao copiar modules-2 para o cache isolado; unidade segue sem cache semeado" >&2; }
    if [ -d "$GRADLE_USER_HOME/caches/modules-2" ]; then
      find "$GRADLE_USER_HOME/caches/modules-2" -name '*.lock' -delete
    fi
  elif [ "$_journal_ok" = 1 ] && [ ! -d "$HOME/.gradle/caches/modules-2" ] && [ ! -e "$GRADLE_USER_HOME/caches/modules-2" ]; then
    echo "aviso: cache padrão modules-2 ausente; semeadura de modules-2 pulada" >&2
  fi
  ```

  Passe ao runner, **só nesta unidade Android** (nunca amplie o sandbox de todas as unidades), os
  paths e variáveis — sem segredos; SDK/JDK somente leitura, AVD e cache isolado graváveis:

  ```bash
  ... --allow-ro "$ANDROID_HOME" --allow-ro "$ANDROID_SDK_ROOT" --allow-ro "$JAVA_HOME" \
      --allow-rw "$ANDROID_AVD_HOME" --allow-rw "$GRADLE_USER_HOME" \
      --env ANDROID_HOME --env ANDROID_SDK_ROOT --env JAVA_HOME --env ANDROID_AVD_HOME \
      --env GRADLE_USER_HOME --env GRADLE_OPTS
  ```

  Toolchain ausente → pare e reporte (`waiting_user`, `other`) com o path que faltou; não rode a
  unidade. Não conceda `$HOME/.gradle` nem `$HOME/.android` inteiro: só o AVD e o cache da unidade.
  O runner canonicaliza `--allow-ro`/`--allow-rw` (alias symlink + destino), então
  `/opt/homebrew/opt/openjdk@21` e o Cellar real ficam ambos regidos pela mesma regra. O
  `sk_opencode_runner.py` continua recusando qualquer variável com nome de segredo.
- Implementador com `runner: codex` → `sk_codex_runner.py run --role <papel>` em segundo plano
  ([implementador no Codex](runner-codex.md#implementador-no-codex)); valem as regras de entrega,
  falha e retomada abaixo, com `--session <UUID>`.
- Implementador/corretor do Codex com `runner: muse` → `sk_muse_runner.py run --role <papel>` em
  segundo plano ([runner Muse](runner-muse.md#papéis)); sessão nova a cada chamada — o runner não
  retoma sessão (`--session` não existe), então a correção é uma sessão nova do mesmo papel com a
  permissão/achados e o estado real da worktree. Entrega só com `status: completed`, árvore limpa,
  `## Relatório final` e `verification.match: true`; confira com
  `sk_muse_runner.py verify --run "$RUN_DIR" --role <papel> --session <UUID> --worktree "$WT"`
  antes de usar o resultado (`match: false` → não use).
- Spawne com o perfil de implementador do run (arquivo do harness): Claude Code com `runner:
  opencode` (default) → `sk_opencode_runner.py run` em segundo plano
  ([implementador externo](runner-opencode.md#implementador-externo-opencode)); Claude Code com
  implementador nativo → `Agent(subagent_type="ac-implementador", prompt=..., run_in_background=true)`
  sem `model` (salvo alteração confirmada para o run); OpenCode → `subagent(agent="general",
  model="<perfil>", prompt=...)`. Registre `agents: [{role, runner, session, started_at, ended_at,
  result_file, mission ≤50 chars}]` no
  estado (Claude Code: `session` = ID do agente nativo ou `ses_…` do runner, com `runner` e
  `result_file`; runner Muse do Codex: `session` = UUID fixado pelo runner, com `runner: muse`,
  `model`, `effort` e `result_file`) e, no Claude Code, confira o perfil (`sk_claude_profile.py agent`
  no nativo; `verification` do resultado no runner).
- **Métricas de Muse e DSH:** o Muse interativo e o DSH não expõem id de sessão no `state`; o
  `sk_metrics.py` atribui a sessão pelo **fim** do agente — `ended_at`/`finished_at` ou, na falta, o
  mtime do `result_file` (o log que o orquestrador grava). Exceção: o runner Muse opcional grava o
  UUID em `session` e o log é resolvido direto por ele. Registre `started_at` e `ended_at` em toda
  entrada de `agents` e sempre grave o `result_file`; sem âncora, o papel fica `n/d` com motivo, e
  sessão ambígua nunca é escolhida no chute. `zstd` no PATH é requisito só para ler o log do DSH.
- **Falha/travamento do coder**: inspecione a worktree. Há commits + testes? Siga para o review.
  **Interrupção na camada de ferramenta não é sessão morta**: quando o `subagent`/runner volta
  `Tool execution interrupted`, tempo esgotado do harness ou o turno cai, a sessão antiga pode
  continuar escrevendo na mesma worktree. Antes de relançar, olhe `git status`/`git log` **duas
  vezes com um intervalo** e, se a árvore estiver avançando, espere o relatório dela em vez de
  abrir uma segunda sessão; duas sessões na mesma worktree colidem em silêncio (arquivo mudando
  entre dois `git status` é o sinal). Se o relançamento for inevitável, a sessão nova recebe a
  instrução de esperar a árvore estabilizar e não disputar arquivo.
  Nada na worktree e nenhuma sessão viva? reenvie uma continuação (OpenCode: mesmo `sessionID`;
  Claude Code: `SendMessage` ao ID do agente, ou `run --session <ses_…>` no runner; runner Muse:
  sessão nova do mesmo papel, nunca `--session`); após 2
  tentativas → `waiting_user`. No runner,
  `status: incomplete` (árvore suja ou `final_text` sem `## Relatório final`) **não é entrega**: retome
  a mesma sessão (`run --session`; no runner Muse, sessão nova do mesmo papel com o mesmo pedido)
  pedindo primeiro plano, commit e relatório, sem publicar nem abrir
  review. Erro de capacidade (crédito, `provider.quota`, provider indisponível) →
  `implementer_fallback` se o perfil o tiver e a unidade não for [Opus] nem fundação Android
  (`harness-claude.md` § Fallback do implementador), senão `waiting_user`;
  `verification.match: false` vai sempre direto a `waiting_user`.
- Ao terminar: `sk_unit.py hygiene --run "$RUN_DIR" --unit <ID> --trailer "<trailer>"` confere branch,
  árvore limpa, ≥1 commit, trailer em todo commit e arquivo temporário no diff (falhou → devolva ao
  coder com o `failed.detail`). Depois `sk_unit.py publish --run "$RUN_DIR" --unit <ID>` faz o portão
  de identidade e publicação (dry-run, push com refspec explícito, `origin/main` inalterada); no
  runner é sempre você quem publica (o agente não tem `git push`). `failed.check: "main_moved"` →
  pare e reporte.
- **Espera por evento:** todo papel lançado em segundo plano (runner, agente nativo em background,
  `make test-all`) tem o término aguardado pela [espera por evento](state-e-retomada.md#espera-por-evento-todos-os-harnesses)
  (`sk_wait.py` com o PID, ou a notificação nativa), nunca pelo próximo heartbeat/cron/watchdog.
- **Leia o relatório do coder antes do review:** o item "onde o briefing estava errado ou incompleto"
  corrige o `briefing.md` (o revisor recebe a versão corrigida) e vai ao `CONTEXTO.md` se servir às
  próximas unidades.
- O coder **não** marca critérios, **não** abre PR, **não** edita `SPEC.md`; aprendeu algo? propõe no
  relatório.

## 4. Code review adversarial (subagente revisor) e triagem

- **No Codex**, lance o revisor com o [perfil da unidade](harness-codex.md#seleção-e-papéis-externos).
  Com `runner: muse` no papel do revisor, lance `sk_muse_runner.py run --role <papel>
  --review-round <n>` ([runner Muse](runner-muse.md#papéis)): somente leitura, sessão nova por
  rodada e sem `--session` de rodadas anteriores; confira o resultado com
  `sk_muse_runner.py verify --run "$RUN_DIR" --role <papel> --session <UUID> --worktree "$WT"`
  (mesmo `--role`) antes da triagem.
- Spawne um revisor **novo** por rodada, com o perfil de revisor do run — `reviewer`, ou
  `reviewer_risk` se `queue[i].risk` for `alto`, `queue[i].opus` verdadeiro **ou** a unidade for
  fundação Android (`queue[i].foundation`), quando o perfil
  definir o papel. Com `runner: codex` em qualquer dos dois, lance `sk_codex_runner.py run --role
  <papel> --review-round <n>` ([runner Codex](runner-codex.md)); sem ele (Claude Code → `Agent(subagent_type="ac-revisor", ...)` com `model`/`effort` quando o
  perfil alterou o papel, nunca `SendMessage` a um revisor anterior; `reviewer_risk` com
  `runner: codex` (default) → `sk_codex_runner.py run --review-round <n>` em segundo plano,
  `runner-codex.md` § Revisor de risco alto externo (Codex); OpenCode → `subagent(agent="general",
  model="<perfil>")`, com a matriz de `harness-opencode.md` § OpenCode — perfil default), com
  `references/handoff-templates.md` §2. Ele recebe o caminho da worktree, a unidade, as § relevantes, os
  comandos de diff (`git -C "$WT" log --oneline origin/main..HEAD` e `git -C "$WT" diff
  origin/main...HEAD`), as restrições do run e a seção "Achados rejeitados" do `CONTEXTO.md`.
- **Triagem pelo orquestrador** (o revisor só reporta; quem decide é você). Para cada achado, grave em
  `queue[i].findings` e no log: **aceito** (vai ao corretor) ou **rejeitado + motivo** (fora do escopo,
  inalcançável, tautológico, contradiz SPEC/decisão do autor, custo maior que o ganho). A triagem é
  **por regra**; julgamento só onde a regra manda:
  - blocker/major → **aceito por padrão**. Para rejeitar você precisa de evidência no código ou na
    SPEC de que o achado não procede; com `arbiter` no perfil, a rejeição passa antes pelo árbitro
    (§ Árbitro, template 4.1) e só vale se ele confirmar. **Rejeitar blocker exige ainda perguntar ao
    autor** (`waiting_user`, `review_limit`, com o achado, seu motivo e a decisão do árbitro);
  - minor → aceito se é defeito real, está no escopo e o conserto cabe em poucas linhas; senão
    rejeitado (fora do escopo e real → `CONTEXTO.md` § Fora do escopo, para o relatório final);
  - nit → **rejeitado por padrão** (preferência não paga uma rodada de correção). Aceite só o nit de
    custo quase zero que acompanha outro achado aceito no mesmo arquivo. No run US-366/367
    (2026-10-27) 17 de 19 achados foram aceitos, nits incluídos: a triagem não filtrou nada;
  - severidade que o revisor inflou ou subestimou: regrave a severidade correta com o motivo; a regra
    acima vale para a severidade corrigida;
  - tipo de achado rejeitado que pode voltar → `CONTEXTO.md` § Achados rejeitados;
  - **major rejeitado** não interrompe o run, mas vai em destaque no corpo do PR (§ Review adversarial,
    "Majors rejeitados") e no relatório final, para o autor auditar depois.
- **Triagem barata** (o contexto do orquestrador dura a fila inteira): julgue cada achado lendo só o
  `arquivo:linha` citado e o trecho em volta, nunca o diff inteiro de novo; achado sem `arquivo:linha`
  volta ao revisor como impreciso, sem você procurar. Do runner, leia só `final_text`, `status`,
  `verification` e o resumo de `git`, não os eventos em `evidence/`.
- Nenhum aceito (veredito `APROVAR` ou só rejeitados) → passo 5. Há aceitos → leve **só os aceitos**
  ao implementador (continue a sessão dele — `references/handoff-templates.md` §3). Depois da correção:
  - **houve blocker ou major aceito** → **2ª rodada** com revisor novo e **escopo estreito**: conferir
    se os aceitos fecharam e se a correção não quebrou nada (template §2, modo rodada 2);
  - **só minor/nit aceitos** → **sem 2ª rodada**: você confere o fechamento no diff dos commits novos
    (`git -C "$WT" diff <sha da rodada 1>..HEAD`, que deve tocar só o que os achados pedem) e o
    resultado dos testes focados do corretor; registre "rodada 2 dispensada" no log e no PR. Diff da
    correção maior que o esperado, fora dos arquivos dos achados ou em unidade de risco alto com
    mudança de lógica → abra a 2ª rodada normalmente.
- `attempt.review_rounds` conta rodadas de review. **Limite padrão: 2**: aceito ainda aberto depois
  da 2ª rodada → trivial, o orquestrador corrige e re-verifica (§5.4); não trivial → `waiting_user`
  (`review_limit`) com os achados abertos no estado/log. Achado novo da 2ª rodada passa pela mesma
  triagem; fora do que a correção tocou, vai ao `CONTEXTO.md` e não justifica sozinho a rodada 3.
- **Exceção única: 3ª rodada com aprovação explícita do autor na conversa.** Registre-a com
  `--author-approved "<texto literal da aprovação>"` no runner da rodada — sem a flag a rodada 3 é
  recusada com erro de uso, e o texto vai ao registro em `external-agents/` e à evidência
  (`runner-codex.md`, `runner-opencode.md` § Revisor de risco alto ou `runner-muse.md`) — e, em bug com etapas, no
  `step` com `--action fix|review --author-approved` (grava `author_approval` na etapa,
  `bugs-em-etapas.md`). A 3ª rodada usa o mesmo modo de escopo estreito da rodada 2
  (`handoff-templates.md` §2) e o mesmo caminho oficial (perfil conferido, registro do agente,
  evidência e métricas). **Não há 4ª rodada**: depois da 3ª vale o parágrafo anterior.
- Após correções, o coder roda os testes focados e faz push (no runner, o push é seu, como no §3);
  registre no log cada rodada (achados, desfechos).
- **Entrega Android — rodada 1 em paralelo com a revisão final** (abaixo). Mecânica da revisão
  final em [delivery-state.md](delivery-state.md). Use `--final-review` nos runners
  oficiais ou `review-final --start/--finish` para revisor nativo. Toda tentativa carrega o candidato,
  PR e SHA de head/base. A tentativa vigente manda; históricos incompletos não são apagados nem
  bloqueiam uma conclusão posterior válida. As rodadas 1/2/3 continuam sendo de correção: a revisão
  final de fechamento/sync não as consome; achados que exigem correção passam pela triagem e pelo
  limite, inclusive `--correction-round 3 --author-approved`. Não use a revisão final para autorizar
  quarta correção nem para retomar um run pausado em review_limit sem resposta do autor.

### 4.1 Android — rodada 1 e revisão final no mesmo SHA

Na fase 18 a revisão final achou majors novos depois da rodada na branch já aprovada, gerando dois
ciclos completos em série. Em unidade `android`, os dois revisores olham o **mesmo SHA ao mesmo
tempo** e os achados vão a uma correção só. Nenhum revisor some e os limites não mudam: rodada 1 ‖
revisão final é a rodada 1; a revisão final seguinte é a rodada 2; a 3ª só com o autor; sem 4ª.
Os bullets gerais do §4 acima continuam valendo para a triagem; onde falam de rodada 2 estreita ou
de rodada 2 dispensada, vale o iOS — no Android, este §4.1 prevalece.

1. Coder entrega (gate dele: `make android-test` + `make parity`, §5.3) → `hygiene` → verificação
   critério a critério (§5, com o árbitro no risco alto) → aprendizados, critérios e `CONTEXTO.md`
   (§6). Os commits de fechamento entram **antes** da rodada 1.
2. `sync-main` → `publish` → `pr` (§7.1–7.3) com corpo provisório ("em revisão"; o corpo final entra
   antes do merge com `pr --update-body`). O PR criado assim passa a exigir o `test-gate` no merge.
3. No mesmo SHA e em paralelo: **rodada 1** (template §2, `--review-round 1`), **revisão final**
   (template §2.1, `--final-review` ou `review-final --start`) e **`sk_unit.py test-gate`** em
   segundo plano (roda `make test-all` no SHA do candidato e grava a prova, §5.3). Os runners aceitam
   os dois revisores juntos (só o mesmo modo duplicado ou um agente de escrita são recusados). Espere
   os três por evento; analise cada revisor assim que ele voltar e feche a revisão final com
   `--finish` antes de qualquer commit, mas só **grave** a triagem do passo 4 depois do `test-gate`
   daquele SHA terminar: ela é uma só por SHA.
4. **Triagem conjunta** (regras do §4): achado repetido pelos dois revisores conta uma vez. Toda
   decisão vai a `queue[i].findings` e ao log, e os achados entram no delivery assim:
   - `test-gate` vermelho vira achado aceito do SHA (`severity: blocker`, `ref: test-gate:<log>`) e
     entra na mesma triagem abaixo;
   - revisão final `MUDANÇAS NECESSÁRIAS` → uma só `review-final --triage <review_id>` com os achados
     **dos dois** revisores e do `test-gate` (prefixe a `ref` dos da rodada 1 com `rodada 1:`);
   - revisão final `APROVAR` e a rodada 1 ou o `test-gate` com achados → `review-final --triage
     <review_id> --paired-round1` com esses achados. Com algum aceito, a correção consome o orçamento
     como qualquer outra e os gates ficam bloqueados até a nova revisão;
   - tudo rejeitado nos dois → sem commit: revisão final `APROVAR` segue ao passo 5; revisão final
     que pediu mudanças com tudo rejeitado pede outra tentativa final no mesmo SHA
     (`delivery-state.md` § Revisão final versus rodadas de correção).
5. **Nenhum aceito**, revisão final `APROVAR` e `test-gate` verde no SHA → D-029/QA/merge (§7.3.1+).
6. **Com aceitos:** uma correção só, com a lista unificada (template §3). Refaça o que a correção
   tocou no §5/§6 (critério, doc), `sync-main` + `publish`, e abra **uma revisão final nova** no novo
   SHA com `--correction-round 2` (o delivery exige sempre que houve aceito na triagem do passo 4) e
   o `test-gate` em paralelo. Ela substitui a rodada 2 estreita: inclua no prompt o bloco
   "Fechamento dos achados aceitos" (template §2.1). `rounds.review` é só apresentação; o contador
   que vale é o `delivery.correction_round`.
7. Achado aceito nessa revisão segue o limite normal: a próxima exige `--correction-round 3
   --author-approved "<resposta literal do autor>"` (sem a resposta → `waiting_user`,
   `review_limit`); não há 4ª. Merge só com revisão final `APROVAR` **e** `test-gate` verde no mesmo
   SHA (o `merge` recusa com `test_gate_pending`).

O iOS não tem revisão final e segue o fluxo acima deste §4.1 sem mudança.

## 5. Verificação do orquestrador (critério a critério)

1. Releia a US no arquivo da **branch** e numere os critérios (os `[ ]` abertos + os que você
   pretende marcar).
2. Classifique cada critério:
   - **agente-verificável** — compilação, teste, log, comportamento observável no Simulador,
     inspeção de código. Exige evidência (nome do teste/comando + resultado, arquivo:linha).
   - **verificação do autor** — percepção visual/áudio/háptica em device ou algo não demonstrável
     pelo agente. Vira item do checklist `user_test`; **não** se marca agora.
   - **asset pendente** — depende de produção de asset/áudio real. Vira pendência
     (`waiting_reason: asset_pending`); **não** se marca.
   - Em dúvida → trate como verificação do autor (conservador).
3. Rode o gate **na worktree da US** conforme `queue[i].platform`:

   - `ios` (default, sem mudança):

     ```bash
     cd "$WT" && make gen && make test-shards
     ```

   - `android`: `make android-test` + `make parity` em cada SHA intermediário. **`make test-all`
     roda uma vez por SHA candidato** (o que vai à revisão final), pelo
     `python3 "$SKILL_DIR/scripts/sk_unit.py" test-gate --run "$RUN_DIR" --unit <ID>` em segundo
     plano e em paralelo com a revisão dele (§4.1): ele confere que o HEAD é o candidato, roda o
     `make test-all`, grava log e prova no delivery e falha com `test_gate_failed` se vermelho. O
     merge de PR aberto por este fluxo exige essa prova no SHA mesclado (D-065, emenda D-025). Diff
     que toca algo fora de `android/` e de documentação (`*.md`) antecipa o `make test-all` também para o coder/corretor.
     **Nunca** `make test-shards` (é a suíte iOS). Teste instrumentado só
     por `make android-device-test`, serializado por `Scripts/run_android.py` (US-413): sem o
     script na branch, **pare e reporte** (`waiting_user`, `other`) — nunca rode o instrumentado
     sem o lock do AVD.

   Flakes: siga `DEVELOPMENT.md` (retry seletivo; flakes registrados) e anote cada flake (teste,
   shard, unidade) no `CONTEXTO.md` § Fora do escopo e flakes: reincidência no run = candidato a bug
   no relatório final (a regra de reincidência do `DEVELOPMENT.md` vale). Falha **determinística
   preexistente** na `main` (fora do escopo da US) → **`waiting_user`** (`preexisting_failure`) com
   evidência; não corrija por conta própria. Falha introduzida pela US → rodada de correção (passo 4).
4. Divergência em critério → corrija: trivial, o próprio orquestrador edita a worktree e commita;
   não-trivial, handoff de correção (passo 4). **Re-verifique o critério corrigido** antes de
   marcá-lo (`attempt.fix_rounds` no log).
5. Preserve a evidência do gate **fora da worktree** (ela será removida no merge/QA):
   `sk_unit.py evidence --run "$RUN_DIR" --unit <ID>` copia o `run.json` e o `flakes.txt` mais recentes
   para `$RUN_DIR/evidence-<unidade>-suite.json`/`-flakes.txt`. Em unidade `android` não há
   `run.json` da suíte iOS: a evidência é o resultado de `make android-test`/`make parity`/
   `make test-all` registrado no `RUN_LOG.md` (o comando recusa `platform: android`).
6. **Unidade de risco alto com `arbiter` no perfil:** antes de marcar qualquer critério, chame o
   árbitro (§ Árbitro, template 4.2) com os critérios e a evidência que você pretende usar. `NÃO
   COMPROVADO` → trate como divergência do passo 4 (corrija ou devolva ao implementador) e chame de
   novo só para os critérios que mudaram. Você discorda do árbitro → `waiting_user` (`question`) com
   as duas posições; não marque por conta própria.

7. Registre a evidência por critério no `RUN_LOG.md` (e um resumo em `current_us.notes`).

## 6. Aprendizados, decisões e marcação

1. Avalie o **relatório de aprendizados do coder** e o diff: surgiu regra/decisão/restrição/gotcha/
   procedimento novo? Atualize **o único documento canônico** (ver SKILL.md §6) na branch.
2. Respostas de perguntas feitas ao autor que fecharam comportamento/regra/premissa → registre na
   `SPEC.md` (§0 no formato do preâmbulo + seção + bump de versão no topo) e/ou no doc aplicável, na branch.
3. Marque em `STORIES.md` (na branch) **somente** os critérios entregues e verificados: `- [ ]` →
   `- [x]`. Nunca marque critério de verificação do autor sem o "verde" nem critério com asset
   pendente. Bug: feche o bloco no `BUG_REPORTS.md` (§ Fila de bugs); QA do autor pendente não impede
   o `resolved` (regra do `RUNBOOK_NEW_BUG_REPORT.md`).
   **Android:** todos os commits deste §6 entram antes da rodada 1 e da revisão final (§4.1).
   Se o HEAD mudar depois, revalide conforme `delivery-state.md`; QA não cria commits tardios.
4. **Atualize o `CONTEXTO.md`** (fora da worktree, no run dir): linha da unidade, padrões e armadilhas
   novos, achados rejeitados/fora do escopo, flakes.
5. Commits em PT-BR (ex.: `docs: registra critérios entregues da US-NNN`, `docs: aprendizados da
   US-NNN`), com trailer `Co-Authored-By:` correto do harness/modelo que commita.
6. Atualize o estado (`criteria_done` e pendências). No Android, configure `user_test.needed`/
   `checklist` antes do candidato, ou use `qa-prepare --checklist-file` depois; respostas são por ID.
7. Meça a unidade: `python3 "$SKILL_DIR/scripts/sk_metrics.py" collect --run "$RUN_DIR" --unit <ID>
   --write` grava `metrics/<ID>.json` (tokens por papel, achados por severidade e veredito, rodadas).
   Fonte sem leitura aparece como indisponível; não estime. Não leia o JSON inteiro de volta: o
   relatório final usa `report`.

## 7. Fechamento da US — PR e merge/QA

Android: os passos 1–3 acontecem **antes** da rodada 1 (§4.1); depois das revisões, refaça 1–2 se
houve correção e atualize o corpo do PR no passo 3 com `--update-body`.

1. **Sincronizar a main** (a branch de trabalho recebe a `main` atualizada):

   ```bash
   python3 "$SKILL_DIR/scripts/sk_unit.py" sync-main --run "$RUN_DIR" --unit <ID>
   # fetch + `git merge --no-edit origin/main` só se a main avançou; nunca rebase
   ```

   `failed.check: "conflict"` devolve os arquivos em conflito com o merge em aberto. Conflito: resolva preservando o comportamento novo da main **e** a intenção da US; re-rode os
   testes afetados; commit do merge. Conflito complexo/ambíguo → `waiting_user`. Nunca rebase.
   Em fundação Android, este passo vem **antes da revisão final** (o merge da main é um commit).
   Se a main avançar depois da revisão/aprovação, o gate de desenho falha; refaça `sync-main` +
   `publish`, uma nova revisão final do novo SHA e novo `design-review`.

2. **Portão de identidade e publicação** (`AGENTS.md`), na worktree:

   ```bash
   python3 "$SKILL_DIR/scripts/sk_unit.py" publish --run "$RUN_DIR" --unit <ID>
   # branch certa, árvore limpa, SHA da origin/main guardado, push --dry-run, push com refspec
   # explícito (HEAD:refs/heads/<branch>) e conferência de que a origin/main não mudou
   ```

   `failed.check: "main_moved"` → **pare e reporte**.

3. **Portão de completude + PR**: monte o corpo com `references/handoff-templates.md` §5 e:

   ```bash
   python3 "$SKILL_DIR/scripts/sk_unit.py" pr --run "$RUN_DIR" --unit <ID> \
     --title "feat: <US-NNN> — <título>" --body-file "$RUN_DIR/pr-<us-nnn>.md"
   ```

   Android: o PR abre com corpo provisório antes da rodada 1; antes do merge, rode o mesmo comando
   com o corpo final e `--update-body` (substitui o corpo do PR já aberto; sem commit).

   O comando exige a branch publicada, reaproveita um PR já aberto e grava número/URL em
   `queue[i].pr`. A saída traz `commits` e `files` (`origin/main..HEAD`): confira ali que representam
   a entrega completa, sem nada alheio, antes de seguir; relacione no log.

3.1 **Entrega Android e D-029.** A revisão final do candidato/PR roda em paralelo com a rodada 1
   (§4.1; mecânica em [delivery-state.md](delivery-state.md)). Em fundação Android, apresente o pedido D-029 com seu
   ID, PR/SHA/base e review/relatório; pare dependentes até a resposta ao pedido exato:

   ```bash
   python3 "$SKILL_DIR/scripts/sk_unit.py" design-review --run "$RUN_DIR" --unit <ID> \
     --request --question "<pergunta objetiva sobre o desenho>"
   python3 "$SKILL_DIR/scripts/sk_unit.py" design-review --run "$RUN_DIR" --unit <ID> \
     --request-id <pedido-apresentado> --approve "<resposta literal do autor>"
   ```

   O pedido exige revisão final concluída/verificada/APROVAR do candidato. Nova tentativa final,
   SHA/base/PR/branch divergentes ou worktree suja tornam a aprovação anterior insuficiente.
   Não substitua o ID que o autor viu pelo ID mais recente. D-029 e QA são requisitos separados.

4. **Há critério de verificação do autor ou pendência de asset?** (antes de pausar, dispare as
   notificações do §11: `waiting_user` → Telegram/local + lembrete aberto com o checklist)
   - **Verificação do autor** → **QA automática** (§7.5): **não** mergeia. Checkout principal já
     ocupado pela QA de outra unidade do run → `qa_queued` (PR aberto, worktree fica) e siga para a
     próxima unidade independente (§1).
   - **Asset pendente** → `waiting_user` (`asset_pending`): PR fica aberto, branch **fica** na
     worktree (não prepara QA; não há o que testar ainda).
   - **Nenhum dos dois** → **merge automático** (§7.6).

### 7.5 QA automática (AGENTS.md § "Git Workflow — preparação para QA", automatizado)

Pré-requisitos: worktree limpo, tudo commitado e pushado; `origin/main` já mergeada na branch
(§7.1). O fluxo depende da plataforma:

- **iOS:** verifique o checkout principal (`status --short` vazio e branch `main`). Ocupado pela QA
  de outra unidade **deste run** → `qa_queued` (§7.4). **Ocupado/sujo por outro motivo** →
  `waiting_user` (`question`) descrevendo o que precisa ser liberado; não force nada.

  ```bash
  python3 "$SKILL_DIR/scripts/sk_unit.py" qa-prepare --run "$RUN_DIR" --unit <ID>
  # confere os pré-requisitos e o checkout principal; remove a worktree (sem --force; a branch local
  # fica), faz `git switch <branch>` no principal, confere HEAD e status, e roda `make gen && make build`
  ```

  Estado: `queue[i].status: awaiting_user_qa`, `user_test.awaiting`, checklist montado (o que testar,
  como e onde, e que o autor feche/reabra o projeto no Xcode).

- **Android:** a QA usa a **PR e a worktree**; o comando **não** toca no checkout principal, **não**
  roda `make gen`/`make build`, **não** remove a worktree e **não** troca a branch do principal. Exige
  o PR registrado e não pede para abrir Xcode:

  ```bash
  python3 "$SKILL_DIR/scripts/sk_unit.py" qa-prepare --run "$RUN_DIR" --unit <ID>
  # saída android: true; worktree/branch/PR ficam para o autor; nada de build/switch/remoção
  ```

  A reentrada revalida o candidato e sua revisão final. Use `--checklist-file` com JSON
  `[{"item":"...","how":"..."}]` para o checklist da unidade; sem ele, vale o checklist Android
  padrão. A saída traz `request_id`, PR/SHA e checklist. Mesmo candidato/review/checklist é
  idempotente; outra revisão, SHA/PR/base ou checklist exige novo pedido e resposta. Nunca altere
  `user_test.awaiting` por `sk_state set`: apenas uma resposta ao pedido exato prova o verde.

`queued: true` (iOS) = o principal está com a QA de outra unidade deste run (o comando já gravou
`qa_queued`). `failed.check: "canonical_busy"` = ocupado ou sujo por outro motivo (`waiting_user`).
`failed.check: "no_pr"` no Android = abra/registre o PR antes.

Notifique o autor com o checklist (§11) e:

- **há unidade independente pendente** → o run **continua `running`**: siga para o §1 e trate o
  "verde" (§8) quando ele chegar, entre uma unidade e outra (nunca no meio de um handoff ativo);
- **não há** → `waiting_user` (`user_qa`) com o checklist no estado e no log; comunique ao autor e
  **encerre o turno**. O watchdog sai sozinho (status não é `running`); no Claude Code, apague o cron do
  run (`CronDelete`) antes de encerrar.

### 7.6 Merge automático (sem verificação do autor)

```bash
python3 "$SKILL_DIR/scripts/sk_unit.py" merge --run "$RUN_DIR" --unit <ID>
# Android: revalida candidato/review/D-029/QA/test-gate (D-065) e main sob a trava compartilhada do repositório,
# registra intenção e usa --match-head-commit. Confirma recibo/pais; não exige proteção paga.
# PR já MERGED só retoma com identidade e intenção compatíveis, sem exigir branch remota.
# iOS: conserva o gate anterior.
# Depois, higiene do AGENTS.md: iOS remove worktree/branch; Android preserva worktree/branch local e
# limpa o cache Gradle e os builds da unidade (aviso de espaço no §3); falha vira aviso.
# grava `merged` e notifica a unidade concluída (§11)
```

`failed.check: "test_gate_pending"` (Android, D-065): falta `test-gate` verde no SHA do candidato;
rode-o (§5.3) e espere por evento antes de tentar de novo.
`failed.check: "not_mergeable"`: reconcilie primeiro o PR (a resposta pode ter se perdido após merge).
No Android, main/head novo exige `sync-main`, validação, publicação, revisão final e novos pedidos
aplicáveis antes de tentar novamente; não reutilize provas antigas. No iOS, rode `sync-main` +
`publish` e tente 1× mais; se persistir →
`waiting_user`. `failed.check: "design_pending"` em Android `[fundação]`: falta a aprovação da §7.3.1
(`design-review --approve`) ou ela foi invalidada por commit/push/inconsistência; não insista.
`failed.check: "integration_pending"` = o PR já foi mesclado com base concorrente: siga
`delivery-state.md` → “Merge já realizado, integração pendente” (`integration-prepare/checks`, review,
D-029/QA aplicáveis e `integration-complete`). Não repita merge nem libere dependentes. `queue.status`
fica `merged_pending_validation`, mesmo com PR `MERGED`. Conta/plano e coordenação comum também aos
merges iOS/fora do run: `DEVELOPMENT.md` → “GitHub — conta gratuita e coordenação de merges”.
`cleanup_pending: true` = o principal estava em outra branch (QA em curso) ou sujo e a limpeza local
ficou para depois: rode `merge` de novo quando ele voltar à `main` (o comando só faz o que faltar).
No **Android**, o merge atualiza a main quando possível e **preserva a worktree e a branch local**;
iOS segue removendo. Siga para a próxima unidade.

## 8. Retomada de QA ("verde" ou ajustes)

1. **"Verde"** do autor para a US em `awaiting_user_qa`:
   - **iOS:** a branch está no `CANONICAL`. Marque os critérios de verificação do autor em
     `STORIES.md` (caminho do canonical), commite e faça o portão de publicação:

     ```bash
     git -C "$CANONICAL" add STORIES.md            # só as edições esperadas, já conferidas
     python3 "$SKILL_DIR/scripts/sk_unit.py" qa-green --run "$RUN_DIR" --unit <ID> \
       --message-file "$RUN_DIR/msg-verde-<us-nnn>.txt"   # "docs: US-NNN verificada pelo autor" + trailer
     ```
   - **Android:** use o ID do checklist apresentado ao autor e a resposta literal:

     ```bash
     python3 "$SKILL_DIR/scripts/sk_unit.py" qa-green --run "$RUN_DIR" --unit <ID> \
       --request-id <pedido-QA-apresentado> --approve "<verde literal>"
     python3 "$SKILL_DIR/scripts/sk_unit.py" merge --run "$RUN_DIR" --unit <ID>
     ```

     `qa-green` não faz commit/push/merge nem muda o checkout principal. Critérios/docs já foram
     fechados antes da revisão final. Se houver ajustes, volte à correção e gere novo candidato.
     Merge revalida todas as provas e preserva a worktree/branch Android.
   - No iOS, `qa-green` conserva commit/publicação/merge e devolve `next_queued`.
   - Há unidade em `qa_queued` (`next_queued`)? Promova a primeira: §7.5 com a worktree dela (sincronize a `main`
     antes, §7.1) e envie o checklist ao autor.
2. **Ajustes pedidos**:
   - iOS: `git -C "$CANONICAL" switch main` (libera a branch), recrie a worktree anexada:
     `git -C "$CANONICAL" worktree add "$WT" "<branch>"`.
   - Android: a worktree não foi removida no `qa-prepare`; ajuste nela sem tocar no principal. Se ela
     não existir mais, recrie com `git -C "$CANONICAL" worktree add "$WT" "<branch>"`.
   - Depois: handoff de correção (§4/§3). No Android ainda não mesclado: fechar critérios/docs,
     `sync-main`, validar, `publish`, `pr`, nova revisão final do candidato/PR/SHA com `test-gate` em paralelo, D-029 aplicável
     e só então re-QA (§7.5). Se já mesclado com integração pendente, correção em outro PR e
     `integration-supersede` conforme `delivery-state.md`; a branch fonte fica congelada.
     No iOS: push e re-QA (§7.5). Se o autor mudar o critério, reclassifique.
3. Sempre: registre a resposta do autor no `RUN_LOG.md`; resposta que fecha regra → documentação
   canônica (SKILL.md §6) antes de continuar; status de volta para `running` e retomada rearmada
   (watchdog no OpenCode; novo cron + `arm` no Claude Code).

## Árbitro (papel `arbiter`, quando o perfil o tiver)

Subagente novo a cada chamada, somente leitura, sem o seu contexto: existe para os pontos em que você
julgaria o próprio trabalho. Prompts em `handoff-templates.md` §4; lançamento e perfil no arquivo do
harness. Ele opina; estado, critérios e conversa com o autor continuam seus.

| Quando | Template | O que fazer com a resposta |
|---|---|---|
| Você quer rejeitar um blocker ou major, ou não consegue decidir um achado | 4.1 | `ACEITAR` → o achado vai ao corretor. `REJEITAR` confirmado → grave a rejeição com "árbitro confirmou" (blocker ainda vai ao autor). |
| Verificação de critérios de unidade de **risco alto**, antes de marcar | 4.2 | Todos `COMPROVADO` → siga. `NÃO COMPROVADO` → correção (§5.4) e nova chamada só para o que mudou. |
| Pré-voo com orquestrador de modelo mais fraco que o árbitro (perfil leve do Claude Code; OpenCode) | 4.3 | Confira o briefing devolvido, apresente as decisões ao autor e grave `briefing.md`. |

No OpenCode, unidade de risco alto ou **[Opus]** usa `arbiter_risk`; as demais usam `arbiter`. Pelo
runner Claude, a chamada leva `--risk high` nas de risco alto (`--risk normal` é o default); o
lançamento e o perfil estão em [`harness-opencode.md`](harness-opencode.md#árbitro-arbiter) e
[`runner-claude.md`](runner-claude.md).

Não chame o árbitro para o que a regra já decide (aceitar blocker/major, rejeitar nit), para unidade
de risco normal na verificação, nem para desempatar com o autor: discordância sua com o árbitro é
`waiting_user`. Uma chamada reúne todos os achados em disputa da rodada. Registre cada chamada em
`queue[i].agents` (`role: arbiter`, `runner` e motivo) e a decisão em `queue[i].findings[].arbiter`.

## 8.1 Fila longa — troca de sessão do orquestrador

Acima de ~10 unidades na mesma sessão (ou antes, se o contexto já foi compactado mais de uma vez e o
orquestrador perde o fio), o orquestrador **fecha a unidade atual** (mesclada, em QA ou `qa_queued`;
nunca no meio de um handoff ou de uma rodada), confere que `state.json`, `CONTEXTO.md` e `RUN_LOG.md`
estão em dia e pede ao autor para retomar numa sessão nova com `/skipper continuar`
(`waiting_user`, `reason: other`, "troca de sessão do orquestrador"; no Claude Code, apague o cron
antes de encerrar). A sessão nova reconcilia o estado (`state-e-retomada.md` § Reconciliação), lê o
`CONTEXTO.md` e segue; o perfil do run não muda, então não há nova confirmação.

## 9. Fim do run

- Só encerre quando todas as US estiverem `merged` (ou puladas por já entregues). Android com
  delivery exige fase `merged` e recibo confirmado; integração pendente nunca conta como entregue.
  `sk_state` recusa `completed` com entrega Android pendente. Satisfeitas essas condições → **relatório final**
  (`references/handoff-templates.md` §6) no chat e no `RUN_LOG.md` (seção `## Relatório final`), com
  a seção **Candidatos a bug** tirada do `CONTEXTO.md` (flakes reincidentes, achados fora do escopo,
  divergências SPEC × código vistas no caminho): para cada um, ofereça registrar pelo
  `RUNBOOK_NEW_BUG_REPORT.md` — não registre sem o pedido do autor.
- **Métricas do run:** cole no relatório a saída de `python3 "$SKILL_DIR/scripts/sk_metrics.py"
  report --run "$RUN_DIR"` (tokens por papel e por unidade, achados por severidade e veredito,
  rodadas). É com esses números que o autor decide perfil e modelo dos próximos runs; papel sem
  leitura fica como indisponível.
- **Notifique o fim do run (§11)** com o resumo (x/y US, PRs, pendências).
- Estado `completed`; no Claude Code, apague o cron do run (`CronDelete`); mensagem explícita: **a
  skill está livre para novo run**.
- Limpeza final: `git -C "$CANONICAL" worktree prune` (higiene), sims ociosos desligados se você os
  tiver ligado (`xcrun simctl shutdown`), DerivedData das worktrees removidas já saiu com elas.
  Cache Gradle `.gradle-<unidade>` de unidade Android mesclada é removido no `merge` e varrido pelo
  `open` da unidade seguinte (BUG-290); se o último avisar `resíduo de … mantido`, faça a varredura
  final à mão, com o mesmo contrato do código:
  1. selecione no `state.json` as unidades `platform: android` com `status: merged`, `worktree` sob
     `repo.worktrees_base` e nome igual ao id; pule unidade com `user_test.awaiting` (a QA do autor
     usa a worktree) e a que não tiver `.gradle-<unidade>` como diretório. Para o cache de integração
     (BUG-293), selecione também as worktrees em `delivery.integration.worktree` e em
     `delivery.integration_history[*].worktree` (nome `<unidade>-integration-<sha12>` sob a base) e
     trate o cache irmão `.gradle-<unidade>-integration-<sha12>` como alvo, com a mesma regra de QA;
  2. recuse a unidade inteira — sem apagar nada nem executar wrapper — se qualquer caminho for
     `android_cleanup_plan` (`scripts/sk_unit.py`): worktree ou cache symlink; worktree/cache fora da
     base do run ou nome divergente do id; cache sob `~/.gradle`; `android/` ou `gradlew` symlink ou
     de tipo inválido; qualquer alvo entre `build/`, `android/build/` e todo `android/*/build`
     symlink, de tipo inválido ou (para módulo) resolvendo fora da worktree. Para o cache de
     integração o plano é modo só-cache (`android_cleanup_plan(builds=False)`): essas recusas de
     build não se aplicam, e os builds da worktree de integração ficam para trás de propósito;
  3. rode `./gradlew --stop` com `GRADLE_USER_HOME` = cache da unidade (`_stop_gradle`) e só então
     espere até ~30 s por nenhum processo Java com aquele `GRADLE_USER_HOME`; se o `--stop` falhar
     (exit nonzero, timeout ou wrapper não executável), registre o aviso, preserve o cache e pule a
     unidade — não remova; se só o prazo da espera estourar, tente a remoção mesmo assim (nunca mate
     processo de outro cache);
  4. remova `.gradle-<unidade>` (e o `.gradle-<unidade>-integration-<sha12>` selecionado no passo 1)
     com 2–3 tentativas e pausa curta; se ainda falhar, mantenha o cache,
     registre no log o tamanho do resíduo e siga — sem `ignore_errors`.
- Se alguma US terminou `waiting_user` (QA/asset/pergunta), o run **não** é concluído: reporte o
  estado e aguarde.

## 10. Regras transversais

- **Nunca** trabalhe na `main`; **nunca** merge local de branch de US na `main` (só PR no GitHub).
- **Nunca** toque em branch/worktree/processo de outro escopo/sessão (inclusive testes de outra
  sessão: a suíte é serializada por lock — espere a sua vez).
- **Nunca** assuma intenção do autor: dúvida = `waiting_user` com pergunta objetiva.
- **Sempre** mantenha a fila/estado/log atualizados; se o harness cair, a retomada depende disso.
- Subagentes nunca marcam critérios, nunca abrem PR e nunca editam documento canônico.
- **Restrições do run** (`state.constraints`) valem como guardrail em todo passo e vão literais em
  todo prompt de coder/revisor; mudança que as toque → `waiting_user` antes de aplicar.
- Trailer `Co-Authored-By:` sempre pelo harness/modelo que realmente commitou (`AGENTS.md`).

## 11. Notificações (Telegram + Mac + Reminders)

Canais e contrato no `SKILL.md` §3. Procedimento:

```bash
bash "$SKILL_DIR/scripts/notify.sh" --run "$RUN_DIR" --tag "<evento>" --message "<texto>"
```

Best-effort: nunca falha o run; cada envio (ok/falha) vai para `$RUN_DIR/notify.log`. Setup único do
autor: `notify.sh setup-telegram` → `notify.sh discover-chat` → `notify.sh test`. No init, garanta a
lista de Reminders `Projeto — Execução` (crie se faltar) quando o harness expõe o MCP de Reminders; no
Claude Code não há esse MCP: a coluna Reminders é pulada (registre no log) e o resto vale igual.

| Momento | Telegram + local | Reminders (MCP) |
|---|---|---|
| `waiting_user` (pergunta ou QA) | `--tag "aguardando você" --message "<US; pergunta/checklist; como responder>"` | criar lembrete **aberto**: título `[projeto-exec] <US-NNN> aguardando você`, nota com a pergunta/checklist + `run: $RUN_DIR`, `targetList: "Projeto — Execução"`, `priority: 1`; guarde o ID em `waiting.reminder_id` |
| Fallback do implementador | `--tag "fallback" --message "<DeepSeek sem capacidade (erro); US segue com Sonnet high>"` | — |
| US concluída (mergeada) | `--tag "US concluída" --message "<US-NNN — título (PR #n)>"` | — |
| Fim do run | `--tag "run concluído" --message "<x/y US; PRs; pendências>"` | — |
| Watchdog (OpenCode) ou `claim` do cron (Claude Code) desistiu | automático (tag `watchdog`) | — |

Ao retomar de um `waiting_user`: `reminders_tasks(action="update", id=<waiting.reminder_id>,
completed=true)` e limpe o campo no estado. Mensagens curtas e acionáveis: o que aconteceu, o que o
autor precisa fazer e onde — `/skipper status` dá o detalhe completo.
