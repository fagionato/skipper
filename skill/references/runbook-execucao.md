# Runbook de execução — pipeline por unidade

Procedimento operacional do orquestrador da skill `skipper`. Siga na ordem; **cada passo**
atualiza `state.json` + `RUN_LOG.md` e faz beat (`sk_state.py beat --run "$RUN_DIR"`) antes
de operação longa. O contrato do orquestrador está em `../SKILL.md`; o desenho do motor em
`docs/DESIGN.md` (raiz do repo skipper).

Variáveis usadas nos comandos (descubra os valores; nunca presuma um caminho pessoal):

```bash
CANONICAL="<checkout principal>"       # dirname do git-common-dir (SKILL.md §0)
RUN_DIR="<diretório do run>"           # path impresso por sk_state.py init
SKIPPER_DIR="<raiz do repo skipper>"   # scripts em "$SKIPPER_DIR/scripts"
SKILL_DIR="$SKIPPER_DIR/skill"         # referências em "$SKILL_DIR/references"
WT="<worktree da unidade>"             # unit.worktree no state.json
S="$SKIPPER_DIR/scripts"
```

O mecanismo específico de cada harness (identificação da sessão, modelo/esforço efetivo,
lançamento dos subagentes, retomada automática e pausa de cota) está nas referências
S6d (`references/harness-claude.md`, `references/harness-codex.md`,
`references/harness-opencode.md`, `references/harness-dsh.md`,
`references/harness-e-modelos.md`, `references/runner-opencode.md`,
`references/runner-codex.md`, `references/runner-claude.md`,
`references/runner-muse.md`). O pipeline abaixo e os gates são os mesmos em todos.

## 0. Preparação do run (uma vez)

A guarda de cota (`references/cotas-e-pausa.md`) vale após o `init`, antes de cada
chamada de modelo e após o retorno; não mate agente em andamento para perseguir percentual.

0. **Idempotência primeiro**:

   ```bash
   python3 "$S/sk_state.py" find --repo "$CANONICAL"
   # JSON {active, all_active, latest}; ativos = status running|waiting_user|error
   ```

   - run ativo com o **mesmo escopo** → trate como `continuar` e faça a reconciliação
     (`references/state-e-retomada.md`); não crie run novo;
   - run ativo com **escopo diferente** → recuse, mostre o `status` do ativo e pare;
   - `all_active` com mais de um → não toque em nenhum; reporte e pare;
   - nenhum ativo → prossiga.

1. **Pré-condições:** adaptador válido
   (`python3 "$S/sk_config.py" --repo "$CANONICAL"`); `gh auth status` ok (sem isso não há
   PR/merge → `waiting_user`); checkout principal limpo; `git -C "$CANONICAL" fetch --prune
   origin main`. **Clone do Skipper (só aviso, não bloqueia):** rode
   `python3 "$S/sk_doctor.py" self-check --json`: faz `git fetch` no clone e compara `HEAD`
   com `origin/main`; se `warning`, inclua `message` na confirmação do item 5
   (`Skipper N commits atrás` com o `pull` de caminho absoluto, ou `Skipper não verificado`
   sem rede). Nunca faça `pull` automático no clone.

2. **Fila resolvida pelo parser do adaptador** (nunca leia uma worktree desatualizada):

   ```bash
   TMPD="$(mktemp -d -t skipper-run)"
   python3 "$S/sk_queue.py" resolve --repo "$CANONICAL" [--config "$CANONICAL/.skipper.toml"] \
     [--ref "origin/<main_branch>"] <seletor> > "$TMPD/queue.json"
   python3 "$S/sk_queue.py" show --repo "$CANONICAL" --unit <ID>
   ```

   Seletores reais (`sk_queue.py resolve --help`): `--phase <f>` (aceita prefixo de fase), `--milestone <m>`, `--epic <e>`, `--workstream <w>`, `--us <id>`, `--unit <id>`,
   `--units <lista>`, `--bugs <lista>`, `--from <id> --to <id>`, `--include-deps`/
   `--no-include-deps`, `--without-phase-bugs` (só por pedido explícito do autor). Sem
   `--ref`, as CLIs dos parsers derivam o ref de `[queue].ref` do adaptador; sem adaptador
   exigem `--ref` explícito. O
   parser (`queue.parser` e `queue.options` do adaptador) decide quais seletores existem e
   qual é o formato do arquivo-fonte (`stories_md`, `backlog_dir`, `cc_plan` ou `plan_table`); chave
   desconhecida em `queue.options` é erro citando a chave. A saída é o envelope `schema: 1`
   com `units`, `scope`, `ordering`; cada unidade traz `id`, `kind`, `title`,
   `source_path`, `source_status`, `status` (`todo|ready|in_progress|implemented|delivered|
   dropped|retired`), `runnable`, `checks{total,open}`, `depends_on`, `decision_gates`,
   `external_dependencies`, `risk{level,source,reasons}`, `facets{platform,epic,milestone,
   workstream,priority,severity,foundation,...}`, `definition_digest` e `extra`
   (`docs/DESIGN.md` §4.1, na raiz do repo skipper). `--include-deps` só é verdadeiro nos parsers com DAG (`cc_plan` e `plan_table`);
   nos outros o parser grava `false` com aviso em stderr.
   - Fila vazia / escopo inexistente / unidade não pronta / `ambos` no escopo → erro claro,
     **sem criar run**. Antes de responder, procure motivo em PRs abertos:
     `gh pr list --search "<escopo> in:title" --state open --json number,title`. Unidade
     já entregue na `origin/<main_branch>` entra como `merged` (ou `skipped` se descartada/retirada)
     e será pulada; `runnable: false` (item de backlog não pronto) vira pergunta no pré-voo.
   - O parser lê o ref Git congelado no SHA; `--ref ""` lê o diretório (testes). No
     `cc_plan`, o plano versionado tem frontmatter JSON estrito e DAG validada; a
     ordenação é a do plano (`plan-order-v1`); dependências externas ao escopo precisam de
     prova de entrega no Git.
   - No `plan_table`, a unidade é a linha da tabela do plano (`queue.options.plan_file`):
     `--unit`, `--units`, `--from`/`--to`, `--milestone` e `--include-deps`. Ao entregar, mude
     só a célula de estado para um dos `done_states` (`on_done = markdown_before_pr`). O estado
     casa inteiro; depois dele só vale anotação separada por pontuação (`Concluído (#12)`), e
     "Concluído parcialmente" é erro. Aceite vazio deixa a unidade `runnable: false`
     (`extra.not_ready_reason`). ID de unidade em linha solta, ou só em tabela sem as colunas de
     unidade, é erro: nada some da fila em silêncio. Tabela só com IDs de outro
     prefixo (riscos, decisões) fica fora, com aviso em stderr. `extra.undeclared` lista o que o adaptador
     declarou não existir na tabela (`depends_column`/`acceptance_column` = `""`), a resolver no
     pré-voo (item 3).

3. **Pré-voo de decisões e briefing.** Leia cada unidade da fila (bloco via
   `sk_queue.py show`, trechos citados de `docs.spec` e demais docs do adaptador, arquivos
   que ela aponta) e escreva `$TMPD/briefing.md` com os **nove campos** de
   `references/handoff-templates.md` §0.1 por unidade (objetivo, onde mexer, reuso,
   armadilha, não-objetivos, prova por critério, leitura dirigida, decisões/paradas,
   risco/foco da revisão), mais: dependências entre unidades, ordem sugerida
   (reordene só com motivo; arquivos compartilhados em sequência), se precisa de QA do
   autor e as **decisões previsíveis de produto/processo** (pergunta + alternativas + sua
   recomendação). Confira com busca cada arquivo/símbolo citado e marque "hipótese" o que
   não conferiu. Se `sk_profiles.py check-orchestrator` devolver
   `arbiter_writes_briefings: true` (item 4), o árbitro escreve os briefings pelo template
   §4.3; você confere e apresenta.
   - **Lacuna declarada (`extra.undeclared`, `plan_table`):** com `depends_on`, a fila segue a
     ordem das linhas; aponte no briefing as dependências que encontrar e confirme a ordem com o
     autor. Com `acceptance`, tire os critérios da linha e dos documentos que ela cita e apresente-os
     ao autor como decisão do pré-voo; sem critério verificável confirmado, não inicie a unidade.
   - **Unidade Android:** compile também o brief da unidade antes da worktree
     (`§2.1`), com teto `delivery.android.brief_max_tokens` (padrão 25000; ~4
     caracteres/token). Ele substitui a leitura do documento de especificação inteiro no
     prompt e vai para revisor/relatório (`brief_path`).

4. **Perfil, orquestrador efetivo (D6) e aviso D2.** Gere o perfil do harness (normal +
   complexo com sufixo `_risk`):

   ```bash
   python3 "$S/sk_profiles.py" resolve --harness "<claude|codex|opencode|dsh|muse|antigravity>" \
     --repo "$CANONICAL" > "$TMPD/profile.json"
   python3 "$S/sk_profiles.py" show --harness "<harness>" --repo "$CANONICAL"
   ```

   `resolve` já devolve a versão mais recente de cada linha (D34); `show` mostra as mínimas. A
   confirmação usa os modelos de `profile.json` e lista `model_updates`
   (`harness-e-modelos.md` § Versão mais recente).

   **Override por papel só neste run** (pedido do autor fora da tabela/adaptador, inclusive
   modelo de família que o motor ainda não conhece): acrescente a `resolve` um ou mais
   `--override "role=<papel>,model=<m>,effort=<e>[,runner=<r>]"` (repetível) e/ou
   `--override-file <json>`, com `--override-reason "<pedido literal do autor>"` (motivo
   explícito obrigatório; sem motivo o override falha fechado); use as mesmas opções em
   `show` para montar a tabela da confirmação. `orchestrator`/`orchestrator_risk` não
   aceitam override (D2/D6: orquestrador é a sessão que invocou a skill). O override vale só
   para este run, nunca altera `profiles/agents.toml` nem `.skipper.toml`, é revalidado por
   a validação de perfil (`validate_profile`) e pela validação de modelo/esforço do
   runner declarado (`check_model`; no OpenCode o esforço é `low|medium|high|xhigh|max`), e
   grava no papel `override: true`, `override_reason` e (quando o modelo é de família
   desconhecida e o runner validou) `family: "unknown:<prefixo>"`. No harness `opencode`,
   o override nativo (sem `runner`) de família desconhecida é validado pelo `check_model`
   do OpenCode; `runner: opencode` continua recusado nesse harness. Fora desse caso,
   família desconhecida sem runner declarado é recusada. Sugira famílias distintas para os
   papéis, sem impedir a escolha de famílias iguais. Detalhes e formato do JSON em
   `harness-e-modelos.md` § Override por papel só no run.

   A tabela (`sk_profiles.py show`/`check-orchestrator`) traz o orquestrador
   **recomendado**; o efetivo é sempre a sessão que invocou a skill, detectado pela
   referência do harness (S6d) em toda invocação manual (run novo e `continuar`). Confira
   o modelo/esforço **efetivo** da sessão e rode:

   ```bash
   python3 "$S/sk_profiles.py" check-orchestrator --harness "<harness>" \
     --model "<modelo efetivo>" --effort "<esforço efetivo>" \
     [--queue-has-complexo] --repo "$CANONICAL"
   ```

   `check-orchestrator` **nunca recusa** para harness/modelo/esforço válidos (exit 0): `status: ok` segue; `status: warn` alerta
   o autor com a recomendação e **continua com a escolha dele**. `arbiter_writes_briefings`
   diz se o árbitro do nível escreve os briefings. No run novo, detecte o modelo/esforço
   efetivos e passe `--model`/`--effort` ao `init` (que grava `state.orchestrator`); em
   toda invocação manual existente (`continuar`), detecte de novo e chame
   `sk_state.py orchestrator --run "$RUN_DIR" --harness "<H>" --session "<S>" --model
   "<M>" --effort "<E>"`, que regrava `state.orchestrator` e loga a troca (de → para).
   Nada no motor, relatório ou métricas lê o orquestrador de outro lugar.
   Override `[agents.<harness>.<nível>.
   <papel>]` no adaptador é validado fail-closed (`model`/`effort`/`runner`); fallback do
   implementador só existe no normal; modelo indisponível nunca é trocado em silêncio.
   A seleção dos papéis por unidade: unidade complexa (`queue[i].risk == "alto"`, ou
   `[Opus]`/fundação no Android) usa os papéis `_risk` (implementador, revisor e árbitro);
   normal usa os papéis sem sufixo; no Codex/DSH/Antigravity a seleção pronta é
   `sk_codex_profile.py roles --run "$RUN_DIR" --unit <ID>`. Demais harnesses: arquivo do
   harness (S6d).

5. **Confirmação única com o autor** (uma mensagem, sem criar run): fila resolvida em
   ordem (fase/título, dependências, estado, risco, QA necessária), tabela de modelo/
   esforço por papel normal e complexo, fallback (se houver), o tipo de code review em uso e
   sua origem (D21, linha informativa: `review_mode.value`/`source` de
   `python3 "$S/sk_doctor.py" plan --repo "$CANONICAL" --json`; troca é pelo `/skipper doctor`),
   decisões do pré-voo, o aviso
   do clone do Skipper do item 1 quando houver e restrições do run; **faça uma pergunta e
   encerre o turno** (nada iniciado: sem estado,
   notificação, retomada, worktree ou subagente). **Esta confirmação nunca é dispensada:** nenhuma política de aprovação da sessão ("never ask", modo automático, bypass), heartbeat, retomada nem a autorização permanente de entrega substitui a resposta do autor. A autorização permanente cobre só push/PR/merge/QA/limpeza **depois** que o run existe. Sem resposta literal do autor nesta conversa, não há `init` (o motor recusa sem `--author-confirmation`). Cada papel com
   `override: true` no perfil resolvido aparece marcado `(só neste run)` com o
   `override_reason` (o `overrides` de `sk_profiles.py show` já traz marcador e motivo);
   não omita o motivo. As restrições do run nunca
   citam o orquestrador (o orquestrador efetivo é a sessão detectada e fica em
   `state.orchestrator`, não em `constraints`). Decisão que só surgir na
   implementação vai ao `waiting_user` normal. Na resposta, valide as escolhas, faça
   `fetch` de novo; se `origin/<main_branch>` avançou, re-resolva a fila e reapresente se mudou.
   Grave o perfil aceito em `$TMPD/profile.json` (formato `resolve`, já com os overrides
   pontuais) e as decisões/restrições literais para gravar logo após o `init`.

6. **Crie o run:**

   ```bash
   ORIGIN_MAIN="$(git -C "$CANONICAL" rev-parse "origin/<main_branch>")"
   RUN_DIR="$(python3 "$S/sk_state.py" init \
     --scope "<input>" --kind phase|range|single|bugs \
     --queue-file "$TMPD/queue.json" \
     --canonical "$CANONICAL" \
     --worktrees-base "<raiz>" \
     --harness "<claude|codex|opencode|dsh|muse|antigravity>" \
     --orchestrator-session "<sessão real>" --model "<modelo real>" \
     --author-confirmation "<resposta literal do autor ao item 5>" \
     --effort "<esforço efetivo>" \
     --profile-file "$TMPD/profile.json" --origin-main "$ORIGIN_MAIN")"
   cp "$TMPD/queue.json" "$RUN_DIR/queue-origin-main.json"
   cp "$TMPD/briefing.md" "$RUN_DIR/briefing.md"
   python3 "$S/sk_state.py" set --run "$RUN_DIR" constraints '<json: lista literal>'
   python3 "$S/sk_state.py" set --run "$RUN_DIR" decisions '<json: [{unit,question,answer,canonical}]>'
   ```

   - `--root` é opcional (padrão `paths.state_root` do adaptador; default
     `$HOME/Library/Developer/skipper/runs/<project.id>`).
   - `--worktrees-base <raiz>`: o `init` acrescenta `/<run-id>`; sem ele vale
     `paths.worktree_root` do adaptador (relativo ao canônico ou absoluto, com
     `{repo_parent}`/`{repo}`/`{run_id}`) e, sem configuração, a fórmula
     `<pai-do-canonical>/<repo>-worktrees/<run-id>`; a base fica registrada no
     `RUN_LOG.md` e em `state.repo.worktrees_base`. Runs antigos com `worktrees_base`
     nulo mantêm a fórmula padrão ao serem lidos.
   - `init` imprime **somente** o caminho do `RUN_DIR`; cria `RUN_LOG.md` e `CONTEXTO.md`
     (seções fixas) e emite `None → running`. Exige `--effort` (além de `--model` e
     `--orchestrator-session`) e grava o orquestrador efetivo da sessão em
     `state.orchestrator`; a tabela só recomenda. Se `--harness codex`, exige
     `--profile-file` (perfil confirmado), e `--model`/`--effort` gravados são os efetivos
     da sessão (divergência do recomendado vira aviso no `check-orchestrator`). **Override
     nunca deixa o run sem perfil:** com `--profile-file` (já resolvido com override) ou
     com `--override`/`--override-file`/`--override-reason` (e também quando o adaptador
     tem override do harness), o `init` grava sempre o perfil efetivo em `state.profile`
     (`override: true`/`override_reason` incluídos; `codex` exige perfil confirmado). Run
     legado sem perfil continua legível, inclusive no `confirm-resume`; override inválido
     falha antes de criar o run. `--harness dsh` grava `dsh` real (não é mais shim do
     Codex).
   - `constraints` e `decisions` são listas JSON; use os valores literais do autor.

7. **Registre no log** com `sk_state.py log --run "$RUN_DIR" --tag init "<texto>"` (ou
   `--tag scope`): autorização permanente do run (push das branches do escopo, PR, merge
   por PR quando nenhum critério exige o autor, QA automática e limpeza), escopo, perfil
   aceito e origem, decisões, restrições e data. A autorização da invocação vale durante o
   run para essas ações de entrega e **só existe depois da confirmação do item 5**; ela nunca
   dispensa essa confirmação. Fora do fluxo, as regras do repositório continuam valendo.

8. **Arme a retomada e proteja a cota.** Rode `python3 "$S/sk_quota.py" check --run
   "$RUN_DIR"` e siga `references/cotas-e-pausa.md`. Depois:
   - Claude Code: crie o cron da sessão e registre `sk_state.py arm --run "$RUN_DIR"
     --cron-id <id> --session <sessão>` (mecanismo em S6d); a sentinela externa é
     `python3 "$S/sk_sentinel.py" --run "$RUN_DIR"`.
   - Codex/DSH: crie o heartbeat da conversa (uma hora no Codex, 30 minutos no DSH) e registre
     `sk_state.py arm --run "$RUN_DIR" --automation-id <id> --session <sessão> [--heartbeat-cron "<5 campos>"] [--timezone
     <IANA>]` (mecanismo em S6d). `arm` copia os scripts para `$RUN_DIR/runtime/`.
   - Antigravity (`agy`): crie o cron da sessão (`schedule`, `--cron-id`) ou, sob Paseo
     (`PASEO_AGENT_ID`), o heartbeat Paseo (`--automation-id`), sempre com a sentinela externa
     `sk_sentinel.py` (detalhes em [`harness-antigravity.md`](harness-antigravity.md)); `arm`
     recusa passar os dois IDs juntos ou nenhum.
   - OpenCode: watchdog `bash "$S/watchdog.sh" "$RUN_DIR" [--poll 1800] [--stall 600]
     [--cooldown 600] [--max-hours 24] [--once] [--dry-run]` (S6d).
   O disparo do cron/heartbeat chama `sk_state.py claim --run "$RUN_DIR" --cron-id <id>`
   (Claude Code, Muse ou Antigravity com `schedule`) ou `sk_state.py claim --run "$RUN_DIR"
   --automation-id <id>` (Codex, DSH ou Antigravity com heartbeat Paseo; opcional `--quota-only`); a saída JSON `action` é `continue`/`skip`/`stop`
   com motivo (regras em `references/state-e-retomada.md`).
   Pausa expressa do autor("pausa o run") prevalece: `sk_state.py disarm --run "$RUN_DIR"
   --reason "<pedido explícito>"` antes de encerrar o turno. O watchdog também sai sozinho
   quando o status deixa de ser `running`.

9. **Notificações:** as transições disparam notificações automáticas pelo ledger
   (`sk_notify_events.py`); nada manual é necessário. Config opcional fora do repo:
   `notify.sh setup-telegram` → `notify.sh discover-chat` → `notify.sh test` (detalhes no
   § Notificações). Sem canal configurado, avise o autor uma vez e siga.

10. **Anuncie o início:** fila, quantidade de unidades, caminho do `$RUN_DIR/RUN_LOG.md` e
    que o autor só será chamado quando algo precisar dele.

### Fila de bugs

Escopo de bugs (`--kind bugs` ou `--bugs <lista>`) e bugs que o parser anexa a uma fase
seguem o mesmo pipeline por unidade. Use o padrão de ID do parser (`BUG-NNN` no `stories_md`
e `backlog_dir`; no `cc_plan` o prefixo do plano) e o arquivo-fonte declarado em `docs.bugs`
ou no parser. Bug já fechado (`resolved`/`wont_fix`/`done` conforme o parser) entra como
`merged`/`skipped` e é pulado; `deferred`/`in_progress` entram como pendentes e só seguem
com confirmação do autor no pré-voo.

- Worktree: `sk_unit.py open --run "$RUN_DIR" --unit <BUG-NNN> --kind bug` cria
  `fix/bug-NNN-<slug>` (o `--kind bug` é o default para IDs `BUG-*`; confira a branch
  devolvida). Branch/PR pré-existente → `waiting_user` (`preexisting_branch`).
- O "critério" é o bug inteiro: sintoma resolvido + **teste de regressão que falha sem a
  correção**. O coder entrega; o orquestrador verifica, fecha a documentação conforme a
  estratégia `queue.on_done` (`references/entrega.md`) e registra a resolução/regressão no
  documento de bugs do adaptador quando a estratégia permitir (nunca o subagente).
- Causa incerta, intermitente ou sem reprodução: handoff com
  `--var run.diagnostic=1` ativa o bloco de diagnóstico do template §1 (reproduzir,
  registrar evidência, só corrigir causa confirmada; sem causa confirmada entregar
  diagnóstico e dizer que não resolveu).
- Bug novo descoberto no caminho não entra na fila: vai ao `CONTEXTO.md` § Fora do escopo
  e ao relatório final como candidato; só registre com pedido do autor, conforme o fluxo
  de documentação do adaptador.

#### Opção por etapas

Se o autor pedir ou confirmar etapas no pré-voo, leia `references/bugs-em-etapas.md`. Sem
essa opção, nada muda: uma leva por bug, sem `execution_plan`.

## 1. Seleção da próxima unidade

- Percorra `queue` na ordem do envelope/estado; escolha a primeira unidade `pending` (ou
  `partial`, quando há critérios abertos e alguns já entregues) **runnable** cujas
  dependências (`depends_on`) já estejam entregues e cujos `decision_gates` estejam
  resolvidos; dependências externas precisam de prova de entrega no Git. `partial`: abra a
  worktree normalmente e entregue ao coder apenas os critérios abertos (não refaça os já
  entregues).
- Unidade desabilitada/`runnable: false` ou `decision_gates` abertos: não inicie; pergunte
  ao autor no pré-voo ou `waiting_user` (`question`). Nenhuma unidade disponível: reconcilie
  as ativas/`qa_queued` e, se só restarem unidades bloqueadas por pendência do autor,
  pare com `waiting_user`; não contorne dependências.
- **Branch/PR pré-existente** para a unidade (remota `feat/us-NNN-*`/`fix/bug-NNN-*`,
  local, worktree ou PR aberto) → **`waiting_user` (`preexisting_branch`)** com o que
  encontrou (branch, commits à frente, PR); nunca adote nem apague. `sk_unit.py open`
  recusa com `failed.check == "preexisting"` e lista os candidatos; a exceção é a
  reconciliação da própria unidade do run em retomada.
- `queue[i].risk: "alto"` e `queue[i].opus`/`foundation` no Android selecionam os papéis
  `_risk`; risco normal usa os papéis normais. Registre a decisão e o agente inicial no
  `RUN_LOG.md` e atualize `current_us` (o `open` faz por você).
- **Unidades em paralelo (quando faz sentido):** duas ou mais unidades prontas podem andar
  juntas — cada uma na própria worktree (`sk_unit.py open` por unidade), implementadores
  lançados lado a lado — quando **todas** valem: (1) nenhuma está em `depends_on` de outra
  (com `depends_column = ""` isso é desconhecido: só com confirmação do autor);
  (2) os arquivos previstos no briefing (campo 2) não se sobrepõem; (3) nenhuma é
  `foundation`/`[Opus]` nem mexe em contrato compartilhado (fixtures de paridade, schema,
  SPEC); (4) a guarda de cota permite (`harness-*.md`). Registre a decisão e o motivo no
  `RUN_LOG.md`. Merge segue a ordem da fila e cada unidade posterior faz `sync-main` antes
  da revisão final; conflito no `sync-main` → volta à implementação dela, nunca resolve à
  força. O `test-gate` serializa sozinho o comando de candidato por repositório (trava
  `skipper-test-gate.lock` no git-common-dir) e solta a trava de entrega do run enquanto
  roda, então revisões e outras unidades registram em paralelo; não rode o comando de
  candidato à mão fora dele. Na dúvida sobre sobreposição, rode em sequência.

## 2. Worktree e brief

```bash
python3 "$S/sk_unit.py" open --run "$RUN_DIR" --unit <ID> [--slug "<texto>"] [--kind us|bug] [--no-gen]
```

O comando faz o passo inteiro e a checagem de pré-existência: `fetch` da branch base
(`project.main_branch`, padrão `main`); procura branch remota/local/worktree/PR/diretório
existente da unidade; gera a branch pelo tipo da unidade com `[branches]`
`story`/`bug`/`task`/`spike` (placeholders `{id}`, `{num}`, `{slug}`, `{harness}`; padrão
`feat/us-{num}-{slug}` / `fix/bug-{num}-{slug}`), valida com `git check-ref-format
--branch` e reutiliza `branch` gravada na retomada; cria branch + worktree a partir de
`origin/<main_branch>` em `<worktrees_base>/<ID>`; grava `worktree`, `branch`, `base_main`,
`delivery_profile`, `status: in_progress` e `current_us`; confere árvore limpa; executa o
gancho `prepare_worktree` do perfil (em `standard`, os comandos de `verify.bootstrap`
quando não é `--no-gen` e a worktree nova/reutilizada precisa). Ele nunca adota nem apaga
nada e é idempotente em reexecução de queda. Leia a saída JSON (`ok`, `done`, `failed`,
`worktree`, `branch`, `base_main`, `profile`) e o contrato de códigos em
`references/contrato-saida.md` (`0` ok, `1` checagem falhou, `2` uso/ambiente, `3`
pendente de CI/merge). `failed.check: "preexisting"` → `waiting_user`
(`preexisting_branch`) com o detalhe. Padrão de branch customizado que renda branch
inválida ou igual à branch base falha `branch` (código 1); os padrões de `[branches]`
também entram nos templates de handoff (`{{branches.*}}`) e `[branches].docs` é usado
pela estratégia `post_merge_docs_branch` (`entrega.md`).

### 2.1 Brief da unidade (`platform: android`)

No perfil `android_candidate`, o brief é obrigatório **antes** do `open`:

1. Monte `$RUN_DIR/brief-<unidade>.md` (teto `delivery.android.brief_max_tokens`, padrão
   25000 tokens; ~4 caracteres/token) com o modelo de `handoff-templates.md` §0.3:
   objetivo/não-objetivos, bloco da unidade colado literal de `docs.stories`/`docs.bugs`,
   base, contexto exato com ranges, contrato, arquivos a criar/modificar, aceite com os
   comandos de `[verify]`/`delivery.android`, guardrails e formato do relatório.
2. Registre (copia para o run, aplica o teto e grava `brief_path`):

   ```bash
   python3 "$S/sk_unit.py" artifacts --run "$RUN_DIR" --unit <ID> --brief "$RUN_DIR/brief-<unidade>.md"
   ```

   Brief acima do teto falha `brief_grande`; arquivo ilegível falha em `artifacts` ou o
   `open` limpa a referência inválida. Registre um brief novo se reescrever.
3. No handoff, **cole o brief no prompt** quando o runner não lê o run dir (sandbox só da
   worktree); quando o harness permitir leitura externa, o caminho basta. Nunca mande ler o
   documento de especificação inteiro.
4. Guarde relatório e última revisão no run com `sk_unit.py artifacts --report` e
   `sk_unit.py artifacts --review` (atualizam `report_path`/`review_path`; cópias
   `report-<unidade>.md`/`review-<unidade>.md`). O `open` relê `brief_path` e recusa
   `brief_missing`/`brief_grande` se o arquivo registrado sumiu ou cresceu.
5. O perfil Android também exige `delivery.android.each_sha` não vazio no adaptador,
   avisa (sem bloquear) quando o espaço livre na base de worktrees fica abaixo de 5 GiB e
   varre caches Gradle/branches de unidades já mescladas antes de abrir a próxima unidade.
   Toolchain/SDK/AVD: permissões e receita de lançamento ficam em `[sandbox]` do adaptador
   e na referência do runner/harness (S6d); ausência de toolchain → pare e reporte, não
   rode sem o sandbox/lock do AVD.

## 3. Handoff ao implementador

- Monte o prompt com `references/handoff-templates.md` §0 e §1 (ou `implementer_bug` para
  bug) e, quando existir, renderize a moldura com:

  ```bash
  python3 "$S/sk_handoff.py" render --config "$CANONICAL/.skipper.toml" \
    --role implementer|implementer_bug [--harness "<harness>"] \
    [--unit-json "$RUN_DIR/queue-origin-main.json"] \
    --var unit.id=<ID> --var run.worktree="$WT" --var model="<modelo do papel>" \
    [--var runner="<runner do papel>"] ... --repo "$CANONICAL"
  ```

  `--unit-json` aceita o envelope `schema: 1` (escolha a unidade com `--var unit.id=<ID>`
  quando houver mais de uma); `--var chave=valor` preenche runtime/placeholders; `--repo`
  confere a existência de caminhos de docs do adaptador. O render falha fechado (saída 2)
  listando placeholder obrigatório ausente ou desconhecido — nunca inventa texto.
  `sk_preamble.py show --config <toml> --role implementer|fixer|reviewer|arbiter --harness
  <nome> [--model <modelo>] [--runner <runner>]` é a camada de preâmbulo dos runners que não têm definição
  própria de agente (S6d).
- O prompt precisa ser autossuficiente: caminho absoluto da worktree/branch, bloco da
  unidade, briefing dos campos 1–8, riscos/restrições literais do run, trecho pertinente do
  `CONTEXTO.md` (`run.context`), decisões do pré-voo, comandos de verificação do adaptador,
  trailer de `[commit].trailer_template` com o modelo real, proibições e o formato do
  relatório com `## Relatório final`. Em `android`, cole o brief (§2.1). Aplique os tetos de
  `handoff-templates.md` §0.2 (briefing ~40 linhas; implementador ~8 KB; revisor/árbitro
  ~6 KB; nunca corte os campos 2–6 do briefing).
- Papel: implementador normal (`implementer`) ou complexo (`implementer_risk` /
  `implementer` no Codex conforme perfil), fallback `implementer_fallback` só no normal se
  o perfil o tiver e o autor o tiver pré-autorizado; no Android a seleção de risco usa
  implementador e revisor de risco. Lançamento e verificação do perfil real do subagente:
  referência do harness/runner (S6d). Registre o agente em `queue[i].agents` (via
  `sk_state.py push --run "$RUN_DIR" queue.<i>.agents '<json>'`) com `role`, `runner`,
  `session`, `model`, `effort`, `started_at`, `ended_at`, `mission` (≤50 caracteres),
  `result_file` e `call` quando houver, para métricas e retomada.
- **Retorno e falhas:** leia o `## Relatório final` (arquivo/cópia em
  `sk_unit.py artifacts --report`) **antes do review**: o item "onde o briefing estava errado
  ou incompleto" corrige o `briefing.md` (o revisor recebe a versão corrigida) e o resíduo
  útil vai ao `CONTEXTO.md` para as próximas unidades. Confira o diff e o relatório antes de
  revisar. Se `status: incomplete` (árvore suja ou relatório final ausente), retome a mesma
  sessão (`--session`) pedindo commit + relatório, sem abrir review; no runner Muse (sem
  `--session`) abra sessão nova do mesmo papel com o estado real da worktree; 2 falhas →
  `waiting_user`. **Limite/cota no meio do passo:** os runners saem com código `4` e gravam
  `limit` (`kind`, `provider`, `reset_at`, `raw`) na evidência/resultado (o mesmo vale para o
  probe); um subagente nativo do Claude com assinatura de limite (ex.: `You've hit your 5-hour
  limit · resets 4:40pm (America/Sao_Paulo)`) deve ter a mensagem/evidência salva em arquivo e
  classificada com `sk_quota.py classify --file <arquivo> [--provider <dica>]` antes de decidir.
  Com `reset_at` futuro dentro do teto automático (`--max-wait-hours`, padrão 24 h), registre o
  checkpoint, **não** pergunte ao autor e chame `sk_state.py wait-limit --run "$RUN_DIR" --unit
  <ID> --role <papel> --provider <P> --reset-at <ISO> [--kind quota|rate_limit] [--evidence
  <arquivo>] [--session <sessão>]`; a espera mantém `status: running`, não consome tentativa e
  não troca papel/modelo. `claim` devolve `skip` (`reason: limit`) antes do reset e `continue`
  com o registro `limit` no horário (relance o **mesmo passo**, mesmo papel/modelo, retomando a
  sessão do implementador indicada em `limit.session`/evidência); no OpenCode o watchdog
  respeita o reset. Se o reset passar do teto, `wait-limit` vira pergunta ao autor
  (`waiting_user`, D5/D7 preservados); se o reset for desconhecido (ex.: saldo/crédito esgotado
  sem horário), aplique a regra de capacidade: fallback pré-autorizado se o perfil o tiver e a
  unidade não for de risco, senão `waiting_user`; `verification.match: false` nunca é aceito.
  Interrupção de ferramenta não é sessão morta: confira `git status`
  duas vezes com intervalo antes de relançar; nunca duas sessões na mesma worktree.
- **Portões mecânicos:** antes de abrir revisão, na worktree:

  ```bash
  python3 "$S/sk_unit.py" hygiene --run "$RUN_DIR" --unit <ID> --trailer "<Co-Authored-By: ...>"
  python3 "$S/sk_unit.py" publish --run "$RUN_DIR" --unit <ID>
  ```

  `hygiene` confere (somente leitura) branch registrada, árvore limpa, ≥1 commit, trailer
  `Co-Authored-By:` em todo commit e arquivos temporários/gerados adicionados (avisos pelo
  gancho `hygiene_extra`). `publish` exige os portões básicos, faz `fetch`, push com
  refspec explícito `HEAD:refs/heads/<branch>` (dry-run antes; se o remoto já está no HEAD,
  registra `push_ja_feito`) e confere que `origin/<main_branch>` não mudou durante o comando;
  `failed.check: "main_moved"` → pare e reporte. O orquestrador é quem publica; se o
  implementador externo não tem `git push`, remova o passo 4 do prompt e confie no
  `publish` (S6d).
- **Espera por evento:** todo agente/processo em segundo plano é aguardado pelo término
  (mecanismo do harness em S6d; `sk_wait.py --run "$RUN_DIR" --pid <PID> | --paseo-agent
  <ID> [--timeout 540] [--interval S] [--paseo-bin <bin>]` espera processo local ou agente
  do Paseo; código `0` terminou, `3` teto da chamada — chame de novo, `20` run deixou de
  estar `running`, `2` uso/ambiente). A retomada periódica é uma rede de segurança para quedas
  (uma hora no Codex e 30 minutos nos demais harnesses por padrão).

## 4. Revisão adversarial, triagem e correção

- **Revisor novo a cada rodada.** Reserve a rodada **antes** de lançar o revisor e vincule
  depois o ID da sessão; registre o relatório e o resultado:

  ```bash
  python3 "$S/sk_state.py" review-begin --run "$RUN_DIR" --unit <ID> [--author-approved "<texto literal>"]
  # saída: {round, budget, extra_with_author, used, extra_author_round, ...}
  python3 "$S/sk_state.py" review-bind --run "$RUN_DIR" --unit <ID> --round <N> --reviewer-id "<id-da-sessão>"
  python3 "$S/sk_unit.py" review-report --run "$RUN_DIR" --unit <ID> --round <N> --text-file "<arquivo>"
  python3 "$S/sk_state.py" review-complete --run "$RUN_DIR" --unit <ID> --round <N> \
    --report "$RUN_DIR/report-reviewer-<ID>-c<ciclo>-r<N>.md" --result approved|changes
  ```

  No revisor nativo (subagente do harness), o relatório chega como mensagem: grave-o sem
  transcrição manual com `sk_unit.py review-report --run "$RUN_DIR" --unit <ID> --round <N>
  --text-file <F>` (ou `--stdin`), que valida `## Veredito` (APROVAR|MUDANÇAS NECESSÁRIAS) e
  grava o nome versionado `$RUN_DIR/report-reviewer-<chave-segura>-c<ciclo>-r<rodada>.md`
  (ex.: `BUG-001#E1` ciclo 2 rodada 1 → `report-reviewer-BUG-001_u23_E1-c2-r1.md`); repasse o
  caminho devolvido no JSON ao `review-complete`. Runs antigos com o nome legado
  `report-reviewer-<N>.md` continuam legíveis (fallback quando o versionado não existe). O
  comando não sobrescreve rodada concluída com outro texto (`review_immutable`) e, nos modos
  `shadow`/`convergence`, valida o bloco estruturado **antes** de gravar o relatório.

  O orçamento vem de `[delivery] review_budget` (padrão 2) + `review_extra_with_author`
  (padrão `true`). Com `review_extra_with_author = true` existe a rodada extra
  (`review_budget + 1`) **somente** com aprovação do autor por pergunta dedicada (D7):
  abra-a com `sk_state.py ask-extra-round --run "$RUN_DIR" --unit <ID> --round <N> [--step
  <ETAPA>] [--question "<texto>"]` (grava `waiting`/`review_extra` + `status:
  waiting_user`), aguarde a resposta do autor e responda via `resume --answer-file`
  normal (guarda `question_id` e a resposta em `state.questions`); depois reserve com
  `review-begin ... --author-approved "<resposta literal dessa pergunta>"`. Sem pergunta
  respondida — ou com texto diferente da resposta gravada, inclusive "continue"/"pode
  seguir" ou resposta de `resume_confirm` — a reserva é recusada
  (`review_approval_required`, sem gravar `error`). O `question_id` aprovado fica no
  registro da rodada. Orçamento todo esgotado (incluindo a extra habilitada) grava
  `error` com `step: review_limit` e exige retomada com diagnóstico
  (`references/state-e-retomada.md` § error). `review-bind` exige `reviewer_id` nunca
  usado antes na mesma unidade/chave.
  `review-cancel --run ... --unit ... --round N [--reason]` devolve o orçamento se a
  rodada ainda não tinha revisor vinculado e consome a rodada se já estava vinculada;
  relançar uma rodada reservada já lançada é `review_relaunch` — cancele e reserve outra.
  O resultado do relatório guarda SHA-256 e é imutável; repetir com o mesmo relatório/
  resultado é idempotente, mudar é `review_immutable`.
- **Modos de revisão (`[delivery] review_mode`):** `"convergence"` ("review inteligente",
  **padrão em todos os fluxos** — unidade regular, Android `android_candidate` em `<ID>#final`
  ou `<ID>#final@<integration_id>`, e etapas de bug em `<BUG>#<ETAPA>`, D10/D18), `"budget"` (fixo anterior, D7 — 2 rodadas +
  aprovação manual das extras) e `"shadow"` (opcional: observa/registra sem bloquear, mantendo
  D7). Chaves: `review_budget` (padrão 2), `review_extra_with_author` (padrão `true`),
  `review_mode` (padrão `"convergence"`), `review_hard_cap` (padrão 5 por ciclo) e
  `review_total_cap` (padrão 8 por chave somando ciclos); `review_hard_cap >= review_budget` e
  `review_total_cap >= review_hard_cap` são validados quando o modo não é `budget` ou a chave é
  declarada. Em Android, `review-final --finish`/`--triage` usam a chave `<ID>#final` (ou
  `<ID>#final@<integration_id>` em `merged_pending_validation`), com `cycle_round` próprio por
  ciclo, triagem deduplicada por `id`/`ref` (aceitando prefixo `rodada 1:` e `test-gate:`), e
  `ESTRUTURAL`/`review_limit` abrindo novo ciclo na chave alvo e registrando extensão no
  delivery correspondente. Em etapas de bug, reserve com `review-begin --unit <BUG>#<ETAPA>`
  antes de lançar o revisor, grave o relatório versionado com `sk_unit.py review-report --unit
  <BUG> --step <ETAPA>` e conclua com `sk_state.py step --action review` (que atualiza
  `steps[j].rounds.review`, valida `## Veredito`/bloco estruturado e registra B1/B3).
- **Achados estruturados e triagem protegida (D13, modos `shadow`/`convergence`):** o
  relatório do revisor traz a seção obrigatória `## Achados (estruturado)` com um bloco JSON
  (fenced `json` ou JSON puro): lista de `{id, severity, file, line, tags, parent,
  out_of_scope}`; `id` = `R<rodada>-<k>` único; `severity` em `blocker|major|minor|nit`;
  `line` inteiro positivo; rodada 1 é implicitamente `novo` e exige `parent: null`; rodada
  ≥2 exige exatamente uma tag `nao_fechado` (com `parent` = id de achado **aceito** da rodada
  anterior) ou `novo` (com `parent: null`); `estrutural` pode ser somada em qualquer rodada e
  exige `structural_signal` (enum fechado: `estado_duplicado`, `fallback_silencioso`,
  `caso_especial_em_vez_de_invariante`, `wrapper_sobre_contrato_quebrado`,
  `vazamento_entre_subsistemas`, `contradiz_contrato_ou_decisao`), `why_patch_fails` e
  `alternative` não vazios; `APROVAR` não pode ter blocker/major com `out_of_scope: false`.
  Relatório inválido é recusado (`review_findings`) sem gravar arquivo (a rodada reservada
  continua relançável); a rejeição de `[estrutural]` sem evidência na R1 fica registrada em
  `cycles[].structural_rejections` para a métrica do `shadow`. `review-report` grava no
  registro da rodada `findings_structured`, `audit_mode` (`full` na rodada 1/≥3, `narrow` na
  rodada 2, ou `full` forçado por `LOCAL`), `short_circuit` (R1 só com achado(s)
  `[estrutural]`) e os sinais B1/B3. A triagem é feita **só** por `sk_state.py review-triage
  --run "$RUN_DIR" --unit <ID> --round <N> --findings-file <json>`: o JSON lista todos e
  somente os ids estruturados da rodada com `{id, verdict: "aceito"|"rejeitado", motivo,
  severity?, arbiter?, tags?}`; o comando persiste em
  `state.reviews[...].cycles[].rounds[].triage`, preserva a severidade original em
  `reported_severity`, só permite **acrescentar** `estrutural` (nunca remover tag do
  revisor) e projeta em `queue[i].findings`. Nos modos novos, `push`/`set` direto em
  `queue.*.findings` é recusado (`protected_evidence`). Sinais: **B1** blocker/major com
  `estrutural` (revisor ou triagem); **B3** `nao_fechado` cujo `parent` já era `nao_fechado`
  na rodada anterior; em `shadow` viram aviso/evento em `cycles[].shadow_breakers` e
  `convergence_warnings`, em `convergence` abrem `cycles[].breakers`.
- **Convergência (D10/D11, `convergence`):** depois da rodada e antes de reservar a
  seguinte, rode `sk_state.py converge --run "$RUN_DIR" --unit <ID|ID#ETAPA|ID#final>` (mesma
  avaliação via `sk_review.py converge --run "$RUN_DIR" --unit <ID|ID#ETAPA|ID#final>` ou
  `--key <chave>`, com a trava do run). Contagens
  brutas por `reported_severity` (exclui só `out_of_scope: true`; não desconta rejeição nem
  árbitro): `B_n/M_n/N_n` (`N_n` = `novo` de qualquer severidade). Regra: mesmo escopo ou
  estreitando compara com `n-1` (`C1`: `B_n ≤ B_ref` e `B_n+M_n < B_ref+M_ref`; `C2`:
  `N_n ≤ N_ref`; `C3`: nenhum disjuntor aberto no ciclo); transição estreita→completa (`R3`
  completa após `R2` estreita) exige **ambas** completa×última completa (ignorando R1
  `short_circuit: true`) e delta×estreita por `git diff --name-only
  <head_da_ultima_completa>..HEAD` (só `nao_fechado` ou arquivos tocados; `B_n_delta`,
  `M_n_delta` e `N_n_delta`). O comando grava ticket protegido em
  `cycles[].convergence_tickets` amarrado ao `HEAD` atual (`head_sha`, `next_round`,
  `converge`, `reasons`, `checks`, `counts`, `reference`, `naive_would_open_b4`,
  `informatives` com numstat docs×código via `sk_scope.py`, achados `novo` no mesmo arquivo
  em rodadas seguidas e minors) e devolve `converge: false` fail closed quando falta bloco
  estruturado/`audit_mode`/`head_sha` ou o git falha. Com ticket válido para o mesmo `HEAD`,
  `review-begin` libera `budget+1…review_hard_cap` sem pergunta (com notificação
  informativa) quando há árbitro; sem ticket válido abre `B4` e aciona o árbitro
  estrutural (`review_breaker_open`). Acima de `review_hard_cap` (ciclo) ou
  `review_total_cap` (chave) vira `review_limit` + diagnóstico, como hoje. `LOCAL` libera +1
  rodada de auditoria completa (fora da checagem de convergência, dentro dos tetos).
- **Disjuntor estrutural e árbitro (`D11/D12`, `convergence`):** B1–B4 ficam em
  `cycles[].breakers` (`{id, round, signals, head_sha, opened_at, verdict, closed_by,
  closed_at, r1_local_exempt?, head_drifted?}`). Com disjuntor aberto `review-begin` é
  recusado (`review_breaker_open`): com árbitro no perfil, rode o template §4.4
  (`sk_handoff.py render --config "$CANONICAL/.skipper.toml" --role arbiter_structural
  --run "$RUN_DIR" --unit <ID|ID#ETAPA|ID#final> --repo "$CANONICAL"`, sessão nova/contexto frio, somente
  leitura, preferencialmente de família distinta do implementador) e registre o veredito estruturado com
  `sk_state.py review-structural-verdict --run "$RUN_DIR" --unit <ID|ID#ETAPA|ID#final> --result-file <json>`
  (`LOCAL|ESTRUTURAL|AUTOR` + `evidence`/`diagnosis`); sem árbitro (ou com `HEAD` andando
  desde o disjuntor) vai a `waiting_user` (`reason: structural`). `LOCAL` fecha o disjuntor
  e libera +1 rodada completa; em geral um segundo disjuntor no ciclo vai ao autor (exceção
  única na R1: o primeiro `B1` da R1 com `short_circuit: true` revertido para `LOCAL` não
  consome a cota e fica `r1_local_exempt: true`, máximo 1 por ciclo; segundo `B1` na R1 ou
  segundo disjuntor seguem ao autor). `ESTRUTURAL` grava diagnóstico pronto (`cause`,
  `corrective_action`, `evidence`, `approach`, `return_point`) e leva a `waiting_user`
  (`reason: structural`, 4 opções fechadas); `AUTOR` também. Falha/cota mantém o disjuntor
  aberto; saída malformada tenta de novo (segunda malformada → `waiting_user`). O corretor
  tem saída de emergência `BLOQUEIO ESTRUTURAL` (B2): registre com `sk_state.py
  review-structural-block --run "$RUN_DIR" --unit <ID> --round <N> --block-file <json>`,
  que exige árvore limpa e `HEAD == head_sha` da rodada (edição parcial/árvore suja →
  erro claro, sem abrir disjuntor). A resposta do autor ao `waiting_user` `structural`
  entra por `resume --answer-file` com decisão explícita `LOCAL | ESTRUTURAL | ABORT`
  (`ESTRUTURAL` exige `--diagnosis-file` e valida `return_point` ancestral do `HEAD` e
  posterior à base; `ABORT` encerra o run). Nada de `reset --hard`, force-push ou
  escalonamento automático de modelo.
- **Prompt do revisor:** `handoff-templates.md` §2, renderizado a partir do estado/git:
  `sk_handoff.py render --config "$CANONICAL/.skipper.toml" --role reviewer|reviewer_round
  --run "$RUN_DIR" --unit <ID> [--step <ETAPA> | --key <chave>] [--round <N>] --repo "$CANONICAL"` (rodada N≥2 estreita:
  achados aceitos/rejeitados da rodada anterior, commits de correção e delta
  `git -C "$WT" diff <sha-da-rodada-anterior>..HEAD`; a rodada anterior precisa ter
  `head_sha` — o `review-begin` atual grava; runs antigos podem passar
  `--var run.previous_sha=<sha>`). Para revisão final Android:
  `--role final_review --run "$RUN_DIR" --unit <ID> --repo "$CANONICAL"` preenche PR
  (`repo#n`, id estável), candidato, head, base e brief e mantém o formato de veredito que o
  motor reconhece (`## Veredito` + `APROVAR`|`MUDANÇAS NECESSÁRIAS`, `REVIEW_VERDICT_RE`).
  O prompt traz worktree, branch, diff (`git -C "$WT" log --oneline
  origin/<main_branch>..HEAD` e `git -C "$WT" diff origin/<main_branch>...HEAD`), bloco da
  unidade, decisões/não-objetivos/restrições, achados rejeitados do `CONTEXTO.md`, campo 9 do
  briefing (preenchido do `briefing.md` quando presente) e evidência do orquestrador. Em
  Android, o brief §0.3 é o contexto (cole-o) e o revisor não exige ler a especificação
  inteira. Revisor não edita nada; correções voltam ao implementador. A capacidade
  `reviewer_may_run_tests` vem de `[harness.<nome>]` (padrão `claude=true`, demais
  `false`); o preâmbulo/template avisa quando pode rodar build/teste focado.
- **Triagem pelo orquestrador (por regra; registre em `queue[i].findings` e no log):**
  no modo `budget`, para cada achado grave `severity`, `ref` (`arquivo:linha`), `verdict`
  `aceito|rejeitado` e `motivo` via `sk_state.py push --run "$RUN_DIR"
  queue.<i>.findings '<json>'` (o campo é criado no primeiro push) e log; nos modos
  `shadow`/`convergence` use `review-triage` (acima), que projeta o mesmo campo:
  - **blocker/major → aceitos por padrão**; rejeitar exige evidência no código/documento e,
    com `arbiter` no perfil, passa antes pelo árbitro (§ Árbitro, template §4.1 — só vale
    se ele confirmar); **rejeitar blocker ainda exige perguntar ao autor**
    (`waiting_user`, `question`, com achado, motivo e decisão do árbitro);
  - **minor → aceito** se é defeito real, está no escopo e o conserto cabe em poucas
    linhas; senão rejeitado (se real e fora do escopo, vai ao `CONTEXTO.md` § Fora do
    escopo);
  - **nit → rejeitado por padrão**; aceite só o de custo quase zero que acompanha outro
    aceito no mesmo arquivo;
  - severidade inflada/subestimada: registre a severidade corrigida e aplique a regra
    acima; achado sem `arquivo:linha` volta como impreciso;
  - **major rejeitado** vai em destaque no corpo do PR ("Majors rejeitados") e no
    relatório final, para o autor auditar; tipo de achado rejeitado que pode voltar vai ao
    `CONTEXTO.md` § Achados rejeitados;
  - motivos de rejeição: fora do escopo, inalcançável, tautológico, contradiz decisão ou
    documento do autor, custo maior que o ganho — registre o motivo concreto.
  Triagem barata: leia só o `arquivo:linha` citado e o entorno, nunca o diff inteiro de
  novo. Do runner, leia só `final_text`, `status`, `verification` e o resumo de git, não os
  eventos em `evidence/`. Registre tipo/severidade para as métricas.
- **Correção:** nenhum aceito → passo 5 (ou fechamento). Há aceitos → leve **só os
  aceitos** ao mesmo implementador (continue a sessão dele; template §3 `fixer`, ou
  `reviewer_round` se o resultado for `changes` e houver nova rodada). Depois da correção:
  - houve blocker/major aceito (ou o diff da correção saiu do escopo/arquivos/risco):
    **2ª rodada** com revisor novo e escopo estreito (template §2/`reviewer_round`,
    conferir apenas se os aceitos fecharam e se a correção não quebrou nada);
  - só minor/nit aceitos: **2ª rodada dispensada**; o orquestrador confere o fechamento no
    diff dos commits novos (`git -C "$WT" diff <sha-da-rodada-1>..HEAD`), o resultado dos
    testes focados e registra "rodada 2 dispensada" no log e no PR;
  - novo achado numa 2ª rodada passa pela mesma triagem; fora do que a correção tocou vai
    ao `CONTEXTO.md` e não justifica sozinho uma 3ª rodada;
  - sem 4ª rodada automática no modo `budget`: 3ª rodada só com pergunta dedicada
    `review_extra` (`ask-extra-round` + resposta via `resume --answer-file` + `review-begin
    --author-approved "<resposta literal>"`), escopo estreito; depois do limite, achado
    ainda aberto não trivial → `waiting_user`/`error review_limit` conforme o caso (ver
    `contrato-saida.md`). Nos modos `shadow`/`convergence`, a rodada 2 continua estreita e
    a rodada ≥3 volta a ser **auditoria completa** (template `reviewer` com item 0 e lista
    dos ids anteriores); além do orçamento segue a tabela §3.8 (ticket `converge` com
    árbitro, D7 sem árbitro, tetos).
  Registre cada rodada no log (achados, desfechos); após correções, refaça `hygiene`,
  `publish` e os testes focados antes da próxima rodada.

### Android — rodada 1 em paralelo com a revisão final e `test-gate`

`sk_unit.py pr` abre o PR com corpo provisório e marca `test_gate_required`; no mesmo SHA
  rode a rodada 1 regular (`review-begin/bind/complete` — em unidade Android regular o
  orçamento vive em `state.reviews`, não em `queue.*.rounds.review`), a **revisão final
  identificada** (`sk_unit.py review-final --start` → revisor somente leitura →
  `--native-result --review-id <RID> --text-file <F> [--started-at ISO]` → `--finish
  <RID> --result <arquivo>`, ou `--finish <RID> --text-file <F>` num passo; runners
  oficiais com `--final-review`, S6d) e o **`sk_unit.py test-gate --run "$RUN_DIR" --unit
  <ID>`** em segundo plano. Espere os três
  por evento; a triagem do passo 4 é **uma só por SHA**:
  - `test-gate` vermelho vira achado aceito do SHA (`severity: blocker`, ref
    `test-gate:<log>`);
  - revisão final `MUDANÇAS NECESSÁRIAS` → `sk_unit.py review-final --run ... --unit ...
    --triage <review_id> --findings-file <json>` com os achados dos dois revisores e do
    gate (prefixe `rodada 1:` nos da rodada 1);
  - revisão final `APROVAR` e rodada 1/gate com achados → `--triage <review_id>
    --paired-round1` com esses achados; todo achado passa pela triagem normal; achado
    aceito consome orçamento e bloqueia gates (`review_changes`/`changes_required`);
  - tudo rejeitado nos dois → sem commit; se a revisão final aprovou, siga; se pediu
    mudanças e tudo foi rejeitado, outra tentativa final no mesmo SHA pode concluir (a
    revisão negativa nunca é convertida em APROVAR);
  - feche cada revisão final (`--finish`/resultado importado) assim que o revisor devolver o
    veredito, **antes** de qualquer commit de correção; com `MUDANÇAS NECESSÁRIAS` a ordem é
    `--finish` → triagem → commit → nova revisão. Só grave a triagem conjunta depois que o
    `test-gate` daquele SHA terminar (uma triagem por SHA);
  - com aceitos: **uma correção só** com a lista unificada, refaça o que ela tocou,
    `sync-main` + `publish`, e abra nova revisão final no novo SHA com
    `--correction-round <N>` (em `convergence`, `cycle_round` avança por ciclo e rodadas
    `budget+1..review_hard_cap` usam ticket de `converge` com árbitro — ou D7 sem árbitro; em
    `budget`, 3ª exige pergunta dedicada `review_extra` e `--author-approved`). A revisão final
    nova faz auditoria completa; o test-gate roda de novo no novo SHA candidato (nova prova;
    SHA invalida a anterior).
  - `merge` exige revisão final `APROVAR` verificada e, para PR criado pelo fluxo atual
    (`test_gate_required`), prova `test-gate` verde no mesmo SHA do candidato com log
    intacto (`test_gate_pending` caso contrário); em fundação Android exige também o
    `design-review` aprovado (abaixo).
- **Regras do orçamento Android (delivery):** em `review_mode = "convergence"` (padrão, D18),
  a revisão final espelha ciclos/rodadas em `state.reviews["<ID>#final"]` (ou
  `<ID>#final@<integration_id>` em `merged_pending_validation`), com `cycle_round` próprio por
  ciclo (separado do `correction_round` global): com árbitro no perfil, `converge` libera
  `budget+1..review_hard_cap` por ticket válido no `HEAD` e disjuntores seguem
  `arbiter_structural` (`LOCAL|ESTRUTURAL|AUTOR`); atingir `review_hard_cap`/`review_total_cap`
  em `review-final --start` grava `status = error` (`error.step = "review_limit"`, `error.unit =
  "<ID>#final"` ou `#final@...`) para `resume --diagnosis-file` abrir novo ciclo. Sem árbitro
  em `convergence`, rodadas extras seguem D7 (em `review_mode = "budget"`, use `--unit <ID>`):
  `ask-extra-round --unit <ID>#final --round <N>` (perguntas legadas em `<ID>` aceitas só no
  sentido legado → `#final`) e `--author-approved` igual à resposta gravada. O contador legado
  `queue[i].rounds.review` é importado uma única vez para `delivery.correction_round` antes da
  primeira revisão final; depois só o início de uma correção final consome esse contador.
  Tentativas finais de fechamento/sincronização da main não consomem correção, mas em
  `convergence` respeitam disjuntores abertos e tetos do ciclo; achados exigem triagem antes de
  corrigir.
  `sk_unit.py review-final --cancel <review_id> --reason "<evidência de que o processo
  terminou/perdeu>"` cancela tentativa incompleta; `--finish` confere `status:
  completed`, `verification.match: true`, `git_before`/`git` com mesmo head/branch e
  `dirty_files: 0`, e `final_text` com `## Veredito` + `APROVAR`/`MUDANÇAS NECESSÁRIAS`.
  O `--start` grava o snapshot da worktree (`git_before`) na tentativa; `--native-result`
  lê o texto do revisor nativo (`--text-file`), monta o JSON com o estado real da worktree
  (`git`), o ticket da tentativa e `verification.method: native-subagent` (modelo/esforço
  do papel revisor do perfil), grava `$RUN_DIR/evidence/native-final-<RID>.json` (saída
  `result_file`) e o orquestrador chama `--finish` normalmente. `--finish <RID> --text-file
  <F>` faz `--native-result` + `--finish` na mesma chamada.
  O resultado vai para `evidence/final-<review_id>.json` com digest; nunca apague nem
  sobrescreva tentativa anterior. A revisão final nativa só inicia com run `running` e sem
  outra tentativa em andamento. Detalhes em `references/entrega.md`.

### 4.1 Árbitro (papel `arbiter`, quando o perfil o tiver)

Subagente novo por chamada, somente leitura, contexto frio. Ele **opina**; estado,
critérios, triagem gravada e conversa com o autor continuam seus. Prompts em
`handoff-templates.md` §4 (`sk_handoff.py render --role arbiter_triage|arbiter_criteria|
arbiter_briefing`). Papel por risco: unidade complexa usa `arbiter_risk` quando o perfil
o tem; senão `arbiter`.

| Quando | Template | Como usar |
|---|---|---|
| Quer rejeitar blocker/major ou não decide um achado | §4.1 `arbiter_triage` | `ACEITAR` → achado vai ao corretor; `REJEITAR` confirmado → grave a rejeição com "árbitro confirmou" (blocker ainda vai ao autor) |
| Antes de marcar critérios de unidade de risco alto | §4.2 `arbiter_criteria` | `COMPROVADO` em todos → siga; `NÃO COMPROVADO` → corrija/devolva e chame de novo só para o que mudou; discordância sua ↔ árbitro → `waiting_user` (`question`) |
| Pré-voo com orquestrador mais fraco que o árbitro | §4.3 `arbiter_briefing` | Confira o briefing devolvido, apresente as decisões e grave `briefing.md` |

Uma chamada reúne todos os achados em disputa da rodada. Discordância sua com o árbitro é
`waiting_user` (`question`): não decida por conta própria. Não chame o árbitro para o que a
regra já decide nem para desempatar com o autor. Registre cada chamada em
`queue[i].agents` (`role: arbiter`, `runner`, motivo) e a decisão no achado
(`queue[i].findings[].arbiter`: `confirmou`/`reverteu` + evidência) via
`sk_state.py set/push`. Lançamento/perfil do árbitro por harness: S6d.

## 5. Verificação de critérios e testes do orquestrador

1. Releia a unidade no arquivo da branch e numere critérios abertos + os que pretende
   marcar. Classifique cada critério:
   - **agente-verificável** (compilação, teste, log, comportamento observável, inspeção de
     código): exige evidência (teste/comando + resultado + `arquivo:linha`);
   - **verificação do autor** (percepção visual/áudio/háptica ou algo não demonstrável
     pelo agente): vira item de checklist/QA; **não** marque agora;
   - **asset pendente**: `waiting_user` (`asset_pending`), não marca;
   - em dúvida: trate como verificação do autor.
2. **Seleção inteligente de testes** (`sk_tests.py select` combina `sk_scope.py classify`
   com `[verify]` do adaptador):

   ```bash
   python3 "$S/sk_tests.py" select --base "<base>" --head "<HEAD>" --repo "$WT" [--config <toml>]
   python3 "$S/sk_tests.py" run --run "$RUN_DIR" --sha "<HEAD>" --kind full|focused|docs \
     --cmd "<comando>" --repo "$WT" [--timeout S] [--flaky-file <arquivo>]
   python3 "$S/sk_tests.py" proven --run "$RUN_DIR" --sha "<HEAD>" [--kind full|focused|docs]
   ```

   `sk_tests.py prove --run "$RUN_DIR" --sha "<HEAD>" --kind full|focused|docs --log "<arquivo>"
   --exit <N> [--flaky-file <arquivo>]` registra uma execução já feita. `run` termina com o
   exit real do comando testado e imprime a prova; `select` devolve `{class: docs|code,
   focused_cmd, targets, unmapped_files, docs_checks, needs_full}`: diff classificado `docs` → só `verify.docs_checks` (nenhum teste de
   código); código casa `verify.map` (globs na ordem declarada) e os alvos únicos
   substituem `{tests}` em `verify.focused` com `verify.focused_join`; arquivo sem mapa
   cai em `verify.unmapped` (`full` padrão conservador; `none_warn` só se declarado e
   emite aviso), nunca em "nenhum teste"; `needs_full` é verdadeiro se algum arquivo casar
   `verify.full_when` (sem `full_when`, todo diff de código pede a suíte). `run` executa o
   comando, salva o log em `$RUN_DIR/evidence/tests/<sha>-<kind>.log` e grava a prova JSON
   vinculada ao SHA + SHA-256 do log (`passed` pelo exit real); `proven` sai 0 só com prova `schema: 1`,
   `passed: true`, SHA/kind corretos, log existente e digest intacto (sai 1 caso contrário).
   `sk_scope.py classify --base <ref> --head <ref> [--repo DIR] [--config TOML]` mostra a
   classificação bruta `docs`×`code` (saída JSON, exit 2 em uso/ambiente; diff vazio é
   `docs` com aviso).
3. **Gate pelo perfil** (`sk_unit.py test-gate --run "$RUN_DIR" --unit <ID>`):
   - no perfil `standard`, seleciona `docs`/`focused`/`full` pelo diff e roda
     `verify.docs_checks`/`verify.focused`/`verify.full` com prova em
     `evidence/tests/<sha>-<kind>.json`; se a prova válida do SHA/kind já existe, reutiliza
     (`reused: true`); confere que o candidato não mudou durante o comando
     (`candidate_stale`); vermelho falha `test_gate_failed` com o log;
   - no perfil `android_candidate`, roda os comandos de `delivery.android.candidate` no
     SHA do candidato, grava `evidence/test-gate-<candidate_id>-<attempt>.log` com digest e
     registra `{candidate_id, head_sha, passed, exit_code, log, digest, verified_at}` em
     `delivery.test_gate` (tentativas em `test_gate_attempts`); falha
     `test_gate_failed`; recusa `integration_pending` quando o merge já ocorreu. O merge
     exige a prova verde e o log intacto (`test_gate_pending`).
   - Evidência local da suíte (`sk_unit.py evidence --run "$RUN_DIR" --unit <ID>`): em
     `standard` copia o `run.json` e `flakes.txt` mais recentes de
     `build/validation/test-*/` para `$RUN_DIR/evidence-<unidade>-suite.json`/`-flakes.txt`
     (sem eles, `no_suite_evidence`); em Android o comando recusa com `android_evidence` —
     a evidência é o resultado dos comandos de `delivery.android`/`test-gate` registrado
     no `RUN_LOG.md`.
4. **Gate de testes do candidato / execução:** o implementador e o corretor rodam
   `verify.build` + testes focados selecionados (nunca a suíte completa por conta própria);
   o orquestrador roda a suíte/checks que o perfil exigir (`test-gate`; no iOS o `full` do
   adaptador via `test-gate` quando o diff pedir; em Android `test-all` equivalente é o
   `candidate` rodado uma vez por SHA candidato). Flakes: registre cada um (teste/shard/
   unidade) no `CONTEXTO.md` § Fora do escopo e flakes; reincidência no run é candidato a
   bug no relatório. Falha determinística preexistente na main (fora do escopo) →
   `waiting_user` (`preexisting_failure`) com evidência; não corrija por conta própria.
   Falha introduzida pela unidade → correção.
5. **Unidade de risco alto com `arbiter` no perfil:** antes de marcar qualquer critério,
   chame o árbitro §4.2 com critérios e evidência que pretende usar; `NÃO COMPROVADO` →
   corrija/devolva e rechame só para o que mudou; discordância sua com o árbitro →
   `waiting_user` (`question`), não marque por conta própria.
6. Divergência de critério: trivial → o orquestrador corrige na worktree, commita e
   re-verifica; não trivial → handoff de correção (§4). Registre a evidência por critério
   no `RUN_LOG.md` e um resumo em `queue[i].notes`; `sk_state.py beat` antes/depois.
7. **Android — ordem antes da revisão final:** o fechamento documental/critérios que o
   perfil exigir entra antes da rodada 1/revisão final; todo commit novo muda o SHA e
   invalida revisão/prova final (refaça `sync-main`, `publish`, nova revisão final,
   `test-gate` no novo SHA). Em fundação Android, o `design-review` vem depois da revisão
   final `APROVAR` do candidato e é outro gate (ver `entrega.md`).

## 6. Aprendizados, decisões e marcação da unidade

1. Avalie o relatório de aprendizados do coder e o diff: surgiu regra, decisão, restrição,
   gotcha ou procedimento novo? Atualize **o documento canônico** declarado no adaptador
   (`[docs].canonical`, `architecture`, `development`, `quality`, `run_context`, conforme
   o caso) na branch, no mesmo PR do código, seguindo o formato do próprio documento.
   Subagente só propõe; nunca edite documento canônico a partir do prompt de coder/revisor.
2. Respostas do autor que fecharam comportamento/regra/premissa viram documentação
   canônica pela mesma regra; resposta puramente operacional fica só no `RUN_LOG.md`.
3. **Marcação da unidade conforme `queue.on_done`** (`references/entrega.md` § Estratégias):
   - `markdown_before_pr` (ex.: checklist Markdown): o orquestrador marca na branch os
     critérios entregues/verificados e o estado que o parser entende como entregue;
     `sk_unit.py pr` chama `sk_done.py check` (parser + diff toca o arquivo da unidade) e
     falha `on_done` se faltar algo;
   - `frontmatter_before_pr`: idem, e o arquivo da unidade precisa das seções obrigatórias
     de `[queue.on_done_sections]` pelo tipo da unidade (ex.: `story`, `task`, `bug`,
     `spike`, `epic`);
   - `post_merge_docs_branch`: NÃO edite a unidade antes do PR; após o merge confirmado o
     gancho `post_merge_cleanup` chama `sk_done.py sync-docs` (via perfil), que grava
     `delivery_evidence`, cria branch/worktree documental a partir da main atual, marca a
     unidade como entregue (parser `mark_delivered` ou `[queue.on_done_edit].command`),
     commita e valida `delivery.post_merge.allowed_paths`/`gate`; `light_ok` publica e
     mescla pelo modo de merge configurado; `review_required` para em `needs_review`
     mantendo a unidade `implemented` sem `documentation_synced = true`.
   Critérios de verificação do autor nunca são marcados antes do "verde" dele; unit com
   asset pendente não é marcada. Em Android, fechamento/critérios/docs obedecem à ordem do
   §5.7 e à estratégia configurada.
4. Atualize o `CONTEXTO.md` (fora da worktree, no run dir): seções fixas — toolchain e
   orquestração, padrões reaproveitáveis (arquivo/símbolo), achados rejeitados (o próximo
   revisor não reporta), fora do escopo e flakes (vão ao relatório final), e a linha da
   unidade (ID, PR, estado, o que mudou/desvio do briefing/revisão).
5. Commits em `commit.lang` (padrão PT-BR), com o trailer `Co-Authored-By:` de
   `[commit].trailer_template` com o modelo real de quem commita (`format_trailer`).
6. Configure `user_test.needed`/checklist do Android antes do candidato (ou com
   `qa-prepare --checklist-file` depois) e mantenha `queue[i].status` coerente pelo próprio
   perfil (não edite projeções do delivery com `set`/`push`). Feche o estado da unidade
   pelos comandos, não à mão.
7. **Métricas da unidade:**

   ```bash
   python3 "$S/sk_metrics.py" collect --run "$RUN_DIR" --unit <ID> --write
   python3 "$S/sk_metrics.py" report --run "$RUN_DIR"
   ```

   `collect --write` grava `<RUN_DIR>/metrics/<ID>.json` (tokens por papel — input/output/
   cache_read/cache_write/reasoning —, turnos, janela, rodadas, achados por severidade e
   veredito, PR, avisos; ausência é `null`, nunca zero nem estimativa; fontes: Claude,
   OpenCode, Codex, Muse e DSH; não imprime prompt/resposta/credencial). `report` monta a
   tabela do run e recalcula na hora, sem regravar o run, unidades sem `metrics/<ID>.json`
   no schema atual (arquivo antigo não segura valores vencidos); `summary` agrega entre
   runs (`--root`/`--repo`/`--compute-missing`); `escaped --run "$RUN_DIR" --bug-reports
   <arquivo>` é a heurística de bugs que citam unidades/PRs entregues. Não leia o JSON
   inteiro de volta: use `report` no relatório.

   **Rodadas rev/fix (regra do estado real):** rodada de revisão é a concluída —
   `state.reviews` (`cycles[].rounds` com `status: completed` nas chaves `<ID>`/`<ID>#etapa`,
   mais `legacy_rounds` importados) e `delivery.reviews` (`status: completed`; `<ID>#final` é o
   espelho dela e não soma de novo). Tentativa
   reservada/em andamento, cancelada ou falha não conta. Rodada de correção é a revisão
   concluída que pediu mudanças e teve correção posterior: em `state.reviews`, rodada regular
   não aprovada (`result != approved`) com rodada posterior; em `delivery.reviews`, revisão
   final concluída não `APROVAR` seguida de tentativa com `correction_round` maior (`>= 2`) ou
   com `correction_of` apontando para ela. Revisão não aprovada sem correção posterior não
   conta; `delivery.correction_round` é o contador do orçamento (começa em 1) e nunca vira
   `fix` cru — Android aprovado de primeira fica `rev 1 / fix 0`. Sem `delivery`, soma-se
   `rounds.fix` das etapas do plano de bug e/ou do contador legado; unidade antiga sem dados
   válidos devolve `review` e `fix` ambos `n/d` (`null`), simétricos.

   **Revisor Claude (nativo/headless):** `runner: claude-native`, `claude-cli-*` e
   `claude` contam como Claude; lê-se `verification.transcript` (inclusive sem `session`)
   ou o transcript do subagente pelo `session`/agentId (`projects/*/*/subagents/agent-<id>.jsonl`)
   ou da sessão headless pelo UUID (`projects/*/<uuid>.jsonl`). Sem transcript disponível,
   `tokens: null` com aviso claro — nunca erro nem estimativa. Para as rodadas concluídas de
   `state.reviews`/`delivery.reviews` que não têm entrada registrada em `queue[i].agents`,
   `collect`/`report` sintetizam só as que faltam a partir de `result_file` (usa
   `runner`/`session`/`transcript`); revisores já registrados são reconhecidos por
   `call`/`review_id`/`reviewer_id`, `review_round`, `mission`, `session`, `transcript` ou
   `result_file` (horário como último critério) e não são duplicados. Rodada sem transcript
   fica `n/d` com aviso e o papel fica marcado parcial.

## 7. Fechamento da unidade — PR, merge, QA

O detalhe de cada perfil, gancho, `merge=gh|label`, `ci=watch|reconcile`, `pending_ci` e
`on_done` está em `references/entrega.md`. O fluxo geral:

1. **Sincronizar a main** (a branch recebe a main atualizada; nunca rebase):

   ```bash
   python3 "$S/sk_unit.py" sync-main --run "$RUN_DIR" --unit <ID>
   ```

   `failed.check: "conflict"` devolve os arquivos em conflito com o merge aberto; resolva
   preservando o comportamento novo da main e a intenção da unidade, teste o que mudou e
   commite o merge. Conflito complexo/ambíguo → `waiting_user`. `sk_unit.py sync-main`
   recusa `merge_in_progress` (merge aberto sem conflito pendente) e `integration_pending`;
   `merge-base origin/<main_branch>..HEAD` já atualizado devolve `merged: false` (no-op).
2. **Portão de identidade e publicação**: `sk_unit.py publish` (já exigido após o coder;
   refaça após cada commit de correção/fechamento).
3. **Portão de completude + PR**:

   ```bash
   python3 "$S/sk_unit.py" pr --run "$RUN_DIR" --unit <ID> \
     --title "<título>" --body-file "$RUN_DIR/pr-<unidade>.md"
   ```

   Título segue o padrão de commits do projeto (`feat: ...`, `fix: ...`). O corpo segue
   `handoff-templates.md` §5. O comando exige branch publicada, árvore limpa, `pr_extra_checks`
   (inclui `[gate].pr_checks` e, em `*_before_pr`, `on_done`), reaproveita PR aberto da
   mesma branch (e registra `pr` no estado); com `--update-body` atualiza o corpo do PR já
   aberto (obrigatório antes do merge no Android). `failed.check: "pr_replacement"` em
   `standard`/`--replace-closed`: o fluxo padrão recusa com a mensagem de abrir um PR novo
   e rodar `pr` sem a flag para adotá-lo; no Android, `--replace-closed --reason
   "<motivo>"` só aceita PR fechado sem merge registrado e invalida evidências (ver
   `entrega.md`). A base do PR e do merge é `project.main_branch`. A saída traz `commits` e `files`: confira que
   representam a entrega completa antes de seguir.
4. **Android — candidato, revisão final, gate de desenho e `test-gate`:** siga `§4` e
   `references/entrega.md`. `pr` registra o candidato (identidade host/repo/branch/PR/head/
   base) em `delivery`; a revisão final identificada e o `sk_unit.py test-gate` rodam no
   mesmo SHA da rodada 1; com correção, nova revisão final (`--correction-round <N>`, usando
   `cycle_round` por ciclo em `<ID>#final` ou `<ID>#final@<integration_id>`),
   `sync-main`/`publish`/`test-gate` no SHA novo. Em fundação Android, `sk_unit.py
   design-review --run "$RUN_DIR" --unit <ID> --request [--question "<pergunta>"]`
   devolve o ID do pedido; apresente ao autor e registre a resposta exata com
   `design-review --run ... --unit ... --request-id <id-apresentado> --approve "<literal>"`
   (nova revisão/SHA/PR invalida a aprovação; não substitua o ID que o autor viu). O
   pedido exige revisão final `APROVAR` verificada. `design-review` só existe para
   fundação Android (`not_foundation` caso contrário).
5. **Há critério de verificação do autor ou asset pendente?**
   - **Verificação do autor → QA automática** (`§7.5`): não faça merge ainda. Prepare a
     QA pelo perfil:
     - `standard`: `sk_unit.py qa-prepare --run "$RUN_DIR" --unit <ID> [--no-build]`
       confere pré-requisitos, remove a worktree (sem `--force`; branch local fica), faz
       `git switch <branch>` no checkout principal, confere HEAD e árvore limpa e roda
       bootstrap + `verify.build` (timeout `verify.qa_build_timeout_s`, pulado com
       `--no-build`), saída `awaiting_user_qa`/checklist. Se o checkout principal estiver
       ocupado pela QA de outra unidade deste run → grava `qa_queued` (`queued: true`,
       `behind`) e siga para a próxima unidade independente; ocupado/sujo por outro motivo
       → `failed.check: "canonical_busy"` → `waiting_user` (`question`).
     - `android_candidate`: `sk_unit.py qa-prepare --run ... --unit ... [--checklist-file
       "$RUN_DIR/checklist-<ID>.json"]` exige PR e revisão final; usa
       `delivery.android.qa_checklist` (ou o arquivo JSON `[{"item":"...","how":"..."}]`);
       devolve `request_id`, `checklist`, worktree/branch/PR/head **sem** tocar no checkout
       principal, sem build e sem remover worktree. Mesmo candidato/revisão/checklist é
       idempotente; mudança de checklist/revisão/SHA cria outro pedido.
     - Notifique/apresente o checklist ao autor; o run continua `running` se houver
       unidade independente pendente (siga o loop) ou entra em `waiting_user` (`user_qa`)
       com o checklist no estado/log e encerra o turno se não houver.
   - **Asset pendente** → `waiting_user` (`asset_pending`): PR fica aberto, branch/worktree
     ficam; não prepare QA.
   - **Nenhum dos dois** → siga para o merge (§8).
6. **Reconciliação de estado** (`sk_state.py status`, `sk_state.py beat`, `RUN_LOG.md`,
   `CONTEXTO.md`) e métricas (§6.7) antes de encerrar a unidade.

## 8. Merge, reconcile e retomada de QA

1. **Merge automático** (sem verificação do autor):

   ```bash
   python3 "$S/sk_unit.py" merge --run "$RUN_DIR" --unit <ID>
   python3 "$S/sk_unit.py" reconcile --run "$RUN_DIR" --unit <ID>
   ```

   `merge` confere branch/árvore/PR pelo perfil, trava compartilhada de merge
   (`sk_merge_lock.py --repo "$CANONICAL" -- <comando>`, travas `[locks].merge` e legadas),
   `--match-head-commit`, intenção/recibo e gates do perfil; em `android_candidate` revalida
   candidato, revisão final, gate de desenho/QA/test-gate e preserva worktree/branch local,
   limpando caches/builds da unidade. Saída `pending: true` + `status: "pending"` com
   código **3** é pendência de CI/merge (`pending_ci {pr, head, since}`), não falha: encerre
   o turno e reavalie com `reconcile` (ou repetindo `merge`) mais tarde; com
   `delivery.auto_merge=false` só prossegue com `qa-green`/verde do autor ou `pending_ci`
   vigente. `failed.check` relevantes: `test_gate_pending`, `design_pending`,
   `qa_pending`, `not_mergeable` (reconcilie o PR antes de repetir; em iOS
   `sync-main`+`publish` e tente mais uma vez; persistindo → `waiting_user`),
   `pr_closed`, `pr_head_mismatch`, `pr_branch_mismatch`, `pr_base_mismatch`,
   `auto_merge_disabled`, `ci_timeout` (acima de `delivery.ci_timeout_min`, padrão 60, vira
   falha estruturada). `reconcile` reavalia o PR pendente sem bloquear o turno: `MERGED`
   com head esperado conclui e limpa `pending_ci`; `CLOSED` sem merge falha `pr_closed` e
   limpa `pending_ci`; aberto continua pendente (`3`), preservando `since` se PR/head não
   mudaram; head divergente inicia novo ciclo (`since` novo, gates revalidados). `merge` em
   PR já `MERGED` só conclui com identidade/recibo compatíveis.
2. **Integração concorrente Android** (`delivery.phase == "merged_pending_validation"`):
   o merge efetivo aconteceu com base diferente da validada; a unidade **não** está
   entregue, bloqueia dependentes e não notifica. `merge` devolve `integration_pending` +
   `next_step: integration-prepare`. Fluxo:
   `sk_unit.py integration-prepare` (cria/registra worktree e branch próprios no SHA do
   merge efetivo) → `sk_unit.py integration-checks` (executa `delivery.android.integration`,
   que deve conter as `each_sha` + `candidate`; grava logs com digest) → revisão final no
   novo alvo (`review-final`/runner `--final-review`) → pedidos de desenho/QA aplicáveis sobre
   o novo candidato (`design-review`, `qa-prepare`, `qa-green`) → `sk_unit.py
   integration-complete`. Falha real no commit já mesclado: não altere o commit nem force
   evidência; após um PR corretivo mesclado na main, `sk_unit.py integration-supersede
   --run "$RUN_DIR" --unit <ID> --integration-id <id-vigente> --pr <PR-corretivo> --sha
   <SHA-do-merge-corretivo> --reason "<diagnóstico>"` e recomece prepare/checks/revisão/
   gates/complete. Detalhes e recusas em `references/entrega.md`.
3. **Retomada do QA ("verde" ou ajustes):**
   - `standard`: o autor responde "verde" (e marca o que testou). Na branch/checkout
     principal, prepare a alteração de critérios/documentos (stage apenas o esperado) e:

     ```bash
     python3 "$S/sk_unit.py" qa-green --run "$RUN_DIR" --unit <ID> \
       --message-file "$RUN_DIR/msg-verde-<unidade>.txt"
     # ou --message "<texto>"; exatamente um dos dois
     ```

     Em `qa-green`, o checkout principal precisa estar na branch da unidade; alterações
     não staged ou arquivos não rastreados falham `unexpected_changes`; se há staged, o
     comando commita com a mensagem, empurra com refspec explícito e confere HEAD; sem
     staged e sem commit pendente, falha `nothing_staged` (salvo retomada já registrada em
     `qa_green_head` em outro estado). Depois chama `merge` (pode dar `pending` código 3);
     em sucesso roda a higiene com troca para a main, extrai `next_queued` (primeira
     unidade `qa_queued`) e finaliza. Se o merge foi `pending`, rode `reconcile` até
     concluir; a retomada com o checkout em outro estado exige `pr` registrado e
     `qa_green_head` (`not_on_branch` senão).
   - `android_candidate`: a QA usa PR/worktree. Registre a resposta exata do autor ao ID
     do pedido apresentado:

     ```bash
     python3 "$S/sk_unit.py" qa-green --run "$RUN_DIR" --unit <ID> \
       --request-id <pedido-QA-apresentado> --approve "<verde literal do autor>"
     python3 "$S/sk_unit.py" merge --run "$RUN_DIR" --unit <ID>
     ```

     `qa-green` Android **não** faz commit, push, build, switch nem merge: só registra a
     resposta ao pedido exato (CAS contra revisão do estado); exige `--request-id` e
     `--approve` não vazios (e o gate de desenho aprovado, se fundação). Depois `merge`
     revalida tudo. Resposta de pedido antigo/errado → `request_changed`/`delivery_changed`;
     nunca edite `user_test.awaiting` por `set`.
   - **Ajustes pedidos pelo autor:** iOS → libere a branch no principal (se o QA switch
     estiver ativo) e recrie/retome a worktree (`git -C "$CANONICAL" worktree add "$WT"
     "<branch>"` quando preciso); Android → a worktree foi preservada (se não existir,
     recrie pelo mesmo caminho). Volte ao handoff de correção (§4/§3), refaça os gates,
     `sync-main`/`publish`/`pr`/`test-gate`/nova revisão final quando aplicável e re-QA;
     se o merge já ocorreu com integração pendente, siga `integration-*`/supersede.
   - Há unidade `qa_queued` (`next_queued`)? Promova a primeira: sincronize a main na
     worktree, prepare a QA dela e envie o checklist ao autor.
   - Registre a resposta do autor no `RUN_LOG.md`; resposta que fechou regra vira
     documentação canônica antes de continuar; o status volta a `running` (se estava
     `waiting_user`) e a retomada é rearmada (S6d).

## 9. Parada, waiting_user, retomada e fim do run

- **Protocolo `waiting_user`:** interrompa os dependentes; registre no `RUN_LOG.md` e no
  `state.json` (`waiting` com `reason`, `questions[]`, `checklist[]`, `since` e
  `status: waiting_user`); a transição dispara a notificação `needs_user`; desligue o
  agendador do harness (S6d; `sk_state.py disarm --run "$RUN_DIR" --reason ...` só para
  pausa expressa do autor); responda ao autor com perguntas objetivas e/ou checklist
  (item + como + onde) e **encerre o turno**. Razões de `waiting`: `question`, `user_qa`,
  `asset_pending`, `preexisting_branch`, `preexisting_failure`, `resume_confirm`
  (confirmação do `continuar` manual, D5), `review_extra` (pergunta dedicada de rodada
  extra, D7), `structural` (disjuntor aberto/`ESTRUTURAL`/`AUTOR`/segundo disjuntor/`HEAD`
  andado; responda `LOCAL | ESTRUTURAL | ABORT` em `resume --answer-file`, com
  `--diagnosis-file` em `ESTRUTURAL`), `quota_wait`/`rate_limit` (reset de limite acima do
  teto automático, gravado por `wait-limit`), `other` (texto livre; o script não restringe). Logo após, o autor responde; grave a resposta em arquivo e chame
  `sk_state.py resume --run "$RUN_DIR" --answer-file <arquivo>` (não vazio) — `set`/`push`
  não saem de `waiting_user`/`error`. `resume` registra `resume_history`, volta a
  `running`, limpa `waiting`/`error` e zera tentativas da retomada; depois rearmar (S6d).
  Respostas que fecham regra viram documentação canônica; as operacionais só no log.
- **`error`:** `sk_state.py fail --run "$RUN_DIR" --step <etapa> --message "<texto>"
  [--unit <ID>] [--evidence '<texto|json>']` para erro operacional/gate que não é pergunta.
  Estado `error` é ativo para unicidade e para sentinela/watchdog/claim; não é retomado
  automaticamente. `resume --answer-file` sai de `error`; se `error.step == "review_limit"`,
  exige também `--diagnosis-file <JSON>` válido:
  `{ "unit": "<ID | ID#ETAPA | ID#final | ID#final@integration_id>", "cause": "...",
  "corrective_action": "...", "evidence": "<texto|lista|objeto não vazio>" }` — abre novo
  ciclo de revisão com orçamento renovado; fingerprint repetido (objeto inteiro, inclusive
  chaves extras) é recusado. `watchdog_timeout` (3 tentativas de claim sem heartbeat novo) também grava
  `error` e exige retomada explícita. Detalhes em `references/state-e-retomada.md`.
- **Retomada por queda/limite:** `claim`/watchdog/cron só retomam `status: running`;
  reconcile o estado real antes de agir (§ Reconciliação), sem perguntar e sem alterar
  nada confirmado (D5). Uma espera por limite (`waiting` `quota_wait`/`rate_limit`) antes do
  reset retorna `skip`/`limit`; no reset o `claim` devolve `continue` com `limit` para relançar
  o mesmo passo/papel/modelo/sessão (o watchdog do OpenCode consome a espera expirada). A
  invocação manual `continuar` reconcilia, regrava o orquestrador
  detectado (`sk_state.py orchestrator`, D6), chama `sk_state.py confirm-resume` e só age
  depois do OK do autor via `resume --answer-file` (D5; supera a regra da base "retomadas
  não perguntam de novo"). O `confirm-resume` mostra o mesmo aviso do clone do Skipper
  (`Skipper N commits atrás` com o `pull` de caminho absoluto ou `Skipper não verificado`),
  só aviso, sem bloquear nem fazer `pull`. A espera por evento de processos em curso (`sk_wait.py` ou
  notificação nativa) é a cadência normal; a retomada periódica é uma rede de segurança para quedas.
- **Fila longa (~10+ unidades ou contexto já compactado mais de uma vez):** feche a
  unidade atual (mesclada, em QA ou `qa_queued`; nunca no meio de handoff/rodada),
  confira `state.json`, `CONTEXTO.md` e `RUN_LOG.md`, e peça ao autor para retomar numa
  sessão nova com `/skipper continuar` (`waiting_user`, `reason: other`, "troca de sessão
  do orquestrador"); a sessão nova reconcilia, lê o `CONTEXTO.md`, regrava o orquestrador
  detectado (D6) e confirma a retomada com o autor via `confirm-resume` (D5).
- **Fim do run:** só encerre com todas as unidades entregues (`status: merged`; `delivered` é status da fonte/envelope, mapeado para `merged`; Android:
  `delivery.phase == "merged"` e recibo confirmado, nunca `merged_pending_validation`) ou
  puladas por já entregues. Gere o **relatório final** (`handoff-templates.md` §6) no chat
  e no `RUN_LOG.md` (seção `## Relatório final`), com:
  - resumo/resumo por unidade e PRs;
  - pendências e majors rejeitados;
  - **candidatos a bug** do `CONTEXTO.md` (flakes reincidentes, achados fora do escopo,
    divergências documento × código) — ofereça registrar na fila pelo fluxo do adaptador,
    sem registrar sem pedido do autor;
  - `python3 "$S/sk_metrics.py" report --run "$RUN_DIR"` (métricas do run; fontes sem
    leitura aparecem indisponíveis, não zero);
  - `status: completed` (emitido só depois de tudo entregue; notificação `run_done` é
    automática pela transição) e a mensagem explícita de que a skill está livre para um
    novo run;
  - limpeza final: `git -C "$CANONICAL" worktree prune`, remover caches/builds Android já
    mesclados quando o último aviso deixar resíduo (seguindo o contrato do perfil), nunca
    tocar `$HOME/.gradle` nem o AVD global. Se alguma unidade ficou em `waiting_user`
    (QA/asset/pergunta), o run **não** é concluído: reporte o estado e aguarde.

## 10. Regras transversais

- Nunca trabalhe na branch principal; nunca merge local de branch de unidade na
  principal — só PR/merge pelo fluxo do Skipper. Nunca toque em branch/worktree/processo
  de outro escopo/sessão.
- Nunca assuma intenção do autor: dúvida = `waiting_user` com pergunta objetiva.
- Mantenha fila/estado/log atualizados a cada passo; se o harness cair, a retomada depende
  disso.
- Subagentes nunca marcam critérios, abrem PR, fazem merge ou editam documentos canônicos;
  restrições do run vão literais em todo prompt e mudança que as toque → `waiting_user`.
- Trailer `Co-Authored-By:` sempre pelo harness/modelo que realmente commitou.
- Leia `contrato-saida.md` antes de interpretar JSON/código de saída de `sk_unit.py`,
  `sk_done.py`; um `failed.check` é diagnóstico para decisão, não convite a repetir o
  comando às cegas.

## 11. Notificações (Telegram + Mac; Reminders opcionais)

O canal Telegram/macOS é **best-effort** e nunca quebra o run: cada tentativa vai ao
`$RUN_DIR/notify.log`. Config fica fora do repo em
`$HOME/.config/secretaria/skipper-notify.json` (modo 600; fallback para o nome legado de
config quando existe); setup único do autor:

```bash
bash "$S/notify.sh" setup-telegram
bash "$S/notify.sh" discover-chat
bash "$S/notify.sh" test
```

Chamada direta (testes/diagnóstico; o run normal envia sozinho pelas transições):

```bash
bash "$S/notify.sh" --run "$RUN_DIR" --tag "<MOTIVO>" --message "<resumo>" \
  [--project "<nome>"] [--dry-run] [--no-local] [--require-telegram]
```

- Formato da mensagem: `[<projeto>] <MOTIVO>: <resumo>`. `<MOTIVO>` tem no máximo duas palavras
  em caixa alta (sem `--tag`, sai `AVISO`); o resumo diz o que houve e, se couber, o que fazer. O
  projeto vem de `--project`, do
  `state.json` do run ou de `[notify].project_label`/`[project].name` do adaptador;
  `--dry-run` mostra projeto/prefixo/tópico resolvidos. `[notify].telegram_thread_id` ou
  `telegram.projects.<id>.message_thread_id` encaminha para o tópico do Telegram.
- Eventos canônicos da transição: `needs_user` (run entrou em `waiting_user`),
  `error` (entrou em `error`), `unit_done` (unidade passou a `merged`; em
  `post_merge_docs_branch` só quando `documentation_synced = true`), `user_story_done`
  (alias para unidade do tipo `story`) e `run_done` (run `completed`). `[notify].events`
  filtra subconjunto; tags em `sk_notify_events.py` (`SUA VEZ`, `ERRO`,
  `ITEM PRONTO`, `US PRONTA`, `FILA CONCLUÍDA`); sentinela e watchdog usam `RUN PARADO`.
- Entrega pelo ledger (`$RUN_DIR/notify-ledger.jsonl`): write-ahead `pending` com fsync;
  chave confirmada nunca reenviada; falha fica `pending` e é reenviada na próxima
  transição (no máximo 5 pendências por transição) ou por:

  ```bash
  python3 "$S/sk_notify_events.py" flush --run "$RUN_DIR" [--config <toml>] [--dry-run]
  ```

  `SKIPPER_NOTIFY_DISABLED=1` e `SKIPPER_NOTIFY_DRY_RUN=1` nunca confirmam envio (viram
  `pending` com erro explícito de teste). Reminders nativos (quando o harness expuser o
  MCP correspondente) são registro opcional do orquestrador; o envio automático é
  Telegram/Mac via `notify.sh`. No `waiting_user`, apresente o checklist/pergunta no chat
  e encerre o turno; não há chamada manual de notificação necessária.
