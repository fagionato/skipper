# Skipper — desenho da skill global de execução de fases

Status: **aprovado pelo autor** em 2026-12-15, com as decisões D1–D4 da §13.

O Skipper é a skill global que substitui as quatro famílias de "executar-fase": `ac-` (Achei),
`ef-` (TemplateApp e DiarioApp, scripts idênticos; só a doc de perfis divergiu), `cc-`
(ConciliaCartão) e `rs-` (ReelStudio, fora do escopo). Ele é composto por um **motor** comum,
versionado neste repo, e por um **adaptador** por repositório (`.skipper.toml`). A base é a
`ac-executar-fase` do Achei; recursos que só existem em `ef-` ou `cc-` entram no motor (§3.7).

Levantamento que embasa este desenho (somente leitura, `arquivo:linha` em cada afirmação), em
`~/Library/Developer/executar-global-pesquisa/` (fora do repo):
`r1.md` (fatiamento do `ac_unit.py`, ganchos, paralelização, testes — DeepSeek V4.1 Flash `max`),
`r2.md` (handoffs — Muse Ember 1.1 `max`), `r3.md` (famílias `ef`/`cc`, contrato de fila, TOMLs —
DeepSeek), `r4.md` (cota, retomada, métricas, Telegram, perfis — Ember).

## 1. Premissas do autor (contrato)

| # | Premissa | Onde |
|---|---|---|
| P1 | Projetos iniciais: Achei, DiarioApp, ConciliaCartão, TemplateApp | §4, §11 |
| P2 | Skills atuais ficam **intactas** até o Skipper ser validado em cada repo | §10 |
| P3 | Orquestrador pode ser Codex, Claude Code, OpenCode, Muse ou DeepSeek Harness (DSH) | §6 |
| P4 | A guarda de retomada não gasta tokens à toa | §7.1 |
| P5 | Mesmo canal Telegram, com o projeto identificado em cada mensagem | §8.3 |
| P6 | `doctor` para configurar repos novos | §9 |
| P7 | Toda a paralelização atual é mantida | §3.4 |
| P8 | Testes chamados de forma inteligente, sem suíte completa sem necessidade | §5 |
| P9 | Fim de subagente acorda o orquestrador na hora, sem esperar o loop | §7.2 |
| P10 | Handoffs (implementador, revisor, árbitro) do Achei vão para o global sem perder qualidade | §3.3 |
| P11 | Métricas e logs como no Achei, em todos os harnesses | §8 |
| P12 | Tabela de agentes por orquestrador, só 2 níveis (normal e complexo), default global + override por repo | §6.2 |
| P13 | Pausa por cota de todos os providers migrada como está | §7.3 |
| P14 | Pipeline Android do Achei entra no núcleo | §3.5 |
| P15 | Repo público `fagionato/skipper`; só o autor e os agentes dele mesclam na `main` | §12 |

## 2. Visão geral

```
skipper/                          (este repo; symlink em cada harness — §9.2)
  SKILL.md                        contrato do orquestrador (genérico)
  references/                     runbook, handoffs, estado, harness-*, runner-*, cota, entrega…
  profiles/agents.toml            tabela global: harness orquestrador × nível × papel
  agents/                         definições genéricas dos subagentes (Claude Code e OpenCode)
  scripts/skipper/                pacote Python, só stdlib (tomllib do 3.11+)
    config.py        carrega/valida .skipper.toml + defaults
    state.py unit.py wait.py sentinel.py quota.py codex_quota.py metrics.py merge_lock.py
    queue/           contrato + parsers stories_md, backlog_dir, cc_plan
    delivery/        perfis de entrega standard, android_candidate (+ estratégias on_done)
    runners/         opencode, codex, claude, muse (+ preâmbulo comum)
    prompts.py       montagem dos handoffs: templates + TOML
    tests_select.py  seleção inteligente de testes
    review.py        orçamento e provas de revisão
    notify_events.py notificações por transição de estado (ledger)
    doctor.py        diagnóstico e scaffold de adaptador
  scripts/notify.sh  scripts/watchdog.sh  install.sh
  tests/
  docs/DESIGN.md (este)  docs/MIGRATION.md
```

No repo do projeto fica só o `.skipper.toml`. As regras de negócio continuam nos docs canônicos do
próprio repo (`AGENTS.md`, SPEC, guardrails…), que o adaptador **aponta**; ele não as copia.

## 3. Motor

### 3.1 O que vem do Achei sem mudança de comportamento

Estado e retomada (`state.json`, `RUN_LOG.md`, `CONTEXTO.md`, `claim`/`arm`/`beat`), sentinela,
`wait`, trava de merge, cota, métricas, runners, `notify.sh`, `watchdog.sh`, pré-voo de decisões,
briefing de 9 campos, triagem (blocker/major aceitos por padrão, nit rejeitado), árbitro, bugs em
etapas, `waiting_user`, autorização permanente do run, QA não bloqueante, troca de sessão em fila
longa, relatório final com candidatos a bug.

Mudam só nomes e parâmetros: `ACHEI_*` vira `SKIPPER_*` (lendo `ACHEI_*` como fallback durante a
convivência), `ac-` sai dos nomes, valores fixos viram campos do adaptador (§3.2).

### 3.2 O que vira parâmetro do adaptador

Tudo o que o R1 §2 achou fixo no Achei: raízes de estado e worktrees, `make gen` no `open`, comandos
de build/teste, arquivos gerados ignorados na higiene (`.xcodeproj`), travas de recurso
(`Achei-sim.lock`, `Scripts/run_android.py`), checagens pré-PR (`Scripts/check_spec_s0.py`), docs
canônicos e de aprendizado, guardrails do produto, exceções de sandbox (Xcode/CoreSimulator,
Android/Gradle), idioma e trailer de commit, padrões de branch, timeouts calibrados (600 s de comando
longo, 10.800 s do `test-all`), teto do brief Android. Schema em §4.

### 3.3 Handoffs (implementador, revisor, corretor, árbitro)

O prompt que o subagente recebe tem 3 camadas (R2): moldura dos templates + definição do agente no
harness + texto injetado pelo runner. O desenho:

1. **Literal no núcleo:** `handoff-templates.md` §0 inteiro (prompt autossuficiente para sessão
   fria; os 9 campos do briefing com hipótese marcada e reuso com `arquivo:símbolo`; campo 9 só ao
   revisor; "aponte a seção, não despeje o doc"; colar o bloco da unidade; dizer o porquê; tetos de
   ~40 linhas de briefing e ~8/6/6 KB para implementador/revisor/árbitro, cortando acessório e nunca
   os campos 2–6; reler como quem não viu o pré-voo), o formato do revisor (veredito, severidades,
   `arquivo:linha` obrigatório, evidência não tautológica), rodadas estreitas, a regra do árbitro "na
   dúvida, aceitar blocker/major", a definição de prova tautológica e o contrato `## Relatório final`
   (heading único compartilhado entre template e checagem dos runners).
2. **Placeholder do TOML:** nome do projeto, docs e seções a ler, protocolo de leitura da spec,
   bloco da unidade, marcadores de critério aberto/entregue, comandos de verificação, guardrails do
   produto e checagens do revisor, regra de reuso (`QUALITY.md` item 7 no Achei), docs de
   aprendizado, trailer, branch principal.
3. **Falha fechado:** placeholder obrigatório vazio (guardrails do revisor, docs canônicos,
   comandos) é erro de montagem, nunca prompt silenciosamente pobre.
4. **Preâmbulo comum** injetado pelo núcleo em todo runner sem camada própria (hoje Muse e
   revisor/árbitro do Codex recebem prompt cru).
5. **Uma fonte só:** as definições de agente (Claude e OpenCode) e o preâmbulo do Codex perdem os
   `make build`/`TEST_ONLY`/trailer DeepSeek literais; tudo vem do TOML e da tabela de perfis.
6. **Divergências resolvidas:** o revisor do OpenCode hoje manda ler `AGENTS.md`/`QUALITY.md`
   inteiros, contra a regra §0.2 (fica a §0.2). "Revisor pode rodar build/teste focado" vira
   capacidade explícita por harness (hoje é sim no Claude nativo e não no OpenCode e no template).
7. **Estratégia por sandbox:** tabela harness × forma de entregar contexto (colar, anexar material
   git pré-gerado como faz o runner Claude, ou caminho) no núcleo; o perfil só declara o conteúdo.
8. **Golden tests:** o prompt gerado para uma unidade do Achei tem que ser igual ao atual, exceto
   nomes de skill/script. É o critério de "sem perda de qualidade".

### 3.4 Paralelização (mantida integralmente — R1 §5)

- **QA não trava a fila:** unidade com critério do autor vai a QA no checkout principal; se ele já
  está ocupado por QA de outra unidade do run, a corrente vira `qa_queued` e o run segue com a
  próxima unidade independente; o "verde" mescla e promove a primeira `qa_queued`.
- **Android, três em paralelo no mesmo SHA:** rodada 1 ‖ revisão final identificada ‖ `test-gate`
  em segundo plano; triagem conjunta só depois do `test-gate` daquele SHA; correção única e novo
  ciclo paralelo no SHA novo.
- **Subagentes em segundo plano** com espera por evento; revisor novo por rodada; vários revisores
  no mesmo SHA permitidos (só modo duplicado ou agente de escrita são recusados).
- **Serializações que ficam:** suíte iOS por trava, device Android por `run_android.py`, `--finish`
  da revisão final antes de commit de correção, D-029/QA/merge depois das revisões, nunca duas
  sessões na mesma worktree, processo ativo nunca duplicado.
- **Guarda de cota do Claude Code:** janela de 5 h acima de 60% lança subagentes nativos um por vez.
- **Novo:** "uma execução por vez" passa a ser **por projeto** (§3.6), então projetos diferentes
  rodam em paralelo.

### 3.5 Perfis de entrega e ganchos (R1 §3)

O `ac_unit.py` (2.309 linhas) é fatiado em núcleo (CLI, `Ctx`, travas, `run/git/gh`, seleção da
próxima unidade, pré-existência de branch/PR, fetch/worktree/push com refspec explícito,
`sync-main` sem rebase, higiene de trailer, PR, merge via `gh`, trava de repositório, triagem,
limites de rodada, espera por evento, JSON/exit codes) mais **ganchos** que o perfil de entrega
implementa. O TOML guarda dados; o módulo do perfil guarda comportamento.

Ganchos (entradas e saídas no R1 §3): `pre_open`, `prepare_worktree`, `hygiene_extra`,
`pr_extra_checks`, `pr_identity`, `pr_event`, `publish_after`, `on_base_advanced`,
`validate_artifact`, `evidence_collect`, `observe`, `design_review_required`, `final_review`,
`candidate_gate` (+ `candidate_gate_required`), `integration_checks`, `qa_prepare`, `qa_green`,
`merge`, `post_merge_cleanup`, `project_status`, `integration_capability`. Contrato de retorno
`{done, warnings, data}` ou `Fail`/`Usage`, como hoje; o gancho recebe a fachada `ctx` e nunca abre
trava própria.

Perfis na v1:

- **`standard`** — fluxo iOS atual do Achei e das famílias `ef`/`cc`: PR → CI → merge automático
  ou QA do autor. Variações por configuração: merge direto por `gh pr merge --merge
  --match-head-commit` sob trava (Achei, `ef`) ou por label `verde` + workflow do repo (`cc`); espera
  de CI com `--watch` ou por reconciliação na retomada (`cc`, sem turno parado).
- **`android_candidate`** — `ac_delivery.py` inteiro: candidato/PR/SHA, revisão final identificada,
  `test-gate` com prova vinculada ao SHA, D-029 (fundação), `merged_pending_validation`,
  `integration-*`, worktree preservada. Os comandos e docs dele (`make android-test`, `make parity`,
  `make test-all`, `make android-device-test` via `Scripts/run_android.py`, `PARITY.md`, brief ≤25k
  tokens) saem do código para o adaptador do Achei.

A unidade escolhe o perfil por `facets.platform` (parser) + `[delivery.by_platform]` (adaptador).
`foundation` continua booleano separado do nível: é política de gate (D-029), não de modelo.

Estratégias de marcar entrega (`queue.on_done`): `markdown_before_pr` (Achei: checkboxes,
`SPEC §16`, `BUG_REPORTS.md`), `frontmatter_before_pr` (`ef`: `state: done` + seções por tipo),
`post_merge_docs_branch` (`cc`: branch leva `implemented`; após merge confirmado, branch
documental própria leva `delivered`, com `sync-gate`).

### 3.6 Estado, convivência e travas

- Backend `external` (default): `~/Library/Developer/skipper/runs/<projeto>/<run-id>/`. Backend
  `git-common-dir` (opção do `cc`): `<git-common-dir>/skipper/<run-id>/`, com `location.json`. O motor
  valida que a raiz não muda entre runs.
- "Uma execução por vez" é **por projeto**.
- Antes do `init`, o Skipper procura run ativo nas raízes legadas declaradas no adaptador
  (`Achei-execucao`, `executar-fase/<repo>`, `<common>/cc-execucao`) e recusa se achar: skill antiga e
  Skipper nunca rodam juntos no mesmo repo.
- Trava de merge: o Skipper adquire também as travas legadas declaradas (`achei-merge.lock`…).

### 3.7 O que vem de `ef` e `cc` (R3 §1)

Entra no motor para todos os repos:

| Origem | Recurso | Como entra |
|---|---|---|
| `cc` C11 | Estado `error` (falha operacional/gate) distinto de `waiting_user`; `resume` exige resposta/evidência | estado do motor |
| `cc` C5 | Orçamento persistente de revisão: reserva de rodada, revisor novo obrigatório, relatório com SHA-256 imutável, diagnóstico estruturado para reabrir | `review.py`; limite por repo (Achei 2 + 3ª com o autor; `cc` 3) |
| `cc` C10 | Notificações disparadas pela transição de estado, com ledger e deduplicação (aviso nunca é resposta humana) | `notify_events.py`; substitui os ganchos manuais do Achei |
| `cc` C6 | Classificação determinística do diff em `docs` × `code` | alimenta a seleção de testes (§5) e a revisão |
| `cc` C3/C4 | `depends_on`, `decision_gates`, elegibilidade ligada à `main` atual, `selection_token` | campos do contrato de fila; o motor respeita dependências e gates de qualquer parser (a CLI de `cc_plan.next_unit` fica para fase futura) |
| `cc` C12 | Contrato de recuperação do OpenCode v2 (claim com cooldown/stall, erro condicionado ao estado observado) | funde com o `watchdog.sh` do Achei |
| `cc` C1 | Política "resposta humana válida libera o merge sem novo comando" | `delivery.qa.release_on_valid_answer` |
| `ef` E1/E2 | Tipos `story/task/bug/epic`, máquina de estados no frontmatter, unidade não pronta vira pergunta no pré-voo | parser `backlog_dir` + campo `runnable` |
| `ef` E5 | Fechamento de épico por critério de sucesso medido (`MET-###`) | relatório final, quando o parser expõe épico |
| `ef` E4 | Validadores de docs como gate (o comando de "novo doc" para aprendizados fica para fase futura) | `verify.docs_checks` |

Fica de fora: snapshot/restore de estado em branch para o Claude Code na nuvem (`cc` C9). O Skipper
é só para desenvolvimento local na máquina do autor (D3); nenhum harness, runner ou estado em nuvem.

## 4. Adaptador `.skipper.toml`

### 4.1 Contrato de fila (R3 §3.2)

Todos os parsers devolvem o mesmo envelope (`schema: 1`, `source_sha`, `selector`, `scope`,
`ordering.digest`) e a mesma unidade canônica: `id`, `kind` (`story|task|bug|spike|epic`),
`title`, `source_path`, `source_status`, `status` (`todo|ready|in_progress|implemented|delivered|
dropped|retired`), `runnable`, `checks {total, open}`, `depends_on[]`, `decision_gates[]`,
`risk {level: normal|complexo, source: parser|pre_voo|override, reasons[]}`, `facets {platform,
epic, milestone, workstream, priority, severity, foundation, …}`, `definition_digest`, `extra`.

Parsers: `stories_md` (Achei: `STORIES.md` + `BUG_REPORTS.md` + marcas `[Opus]`/`[fundação]` da
SPEC §16, fase com prefixo `12.3`, bugs da fase), `backlog_dir` (`ef`: um arquivo por unidade com
frontmatter, épico por refs no corpo, lista mista), `cc_plan` (`cc`: frontmatter JSON estrito, DAG
validada, `plan-order-v1`, marco/workstream, `--include-deps` explícito, nunca cria/renumera).
`queue.options` só aceita as chaves declaradas por cada parser: chave desconhecida é erro citando
a chave. `selector.include_deps` só é verdadeiro nos parsers com DAG (`cc_plan` e `plan_table`); `stories_md` e
`backlog_dir` não expandem dependências e gravam `false` no envelope (com aviso em stderr quando
pedido `true`).
`plan_table` (D32) lê as unidades como linhas de uma tabela Markdown de um plano (`plan_file`,
`id_prefix`, nomes de coluna e listas `*_states` em `queue.options`), usa a célula de dependências
como DAG, ordena por ela e pela ordem das linhas (`plan-table-order-v1`), aceita
`--include-deps` e marco, e falha fechado em estado, ID ou dependência que não entende. A entrega é
a própria célula de estado, com `on_done = markdown_before_pr`. `depends_column = ""` e
`acceptance_column = ""` declaram que a tabela não tem a coluna (D33): a ausência nunca é inferida
pelo parser, `""` com a coluna presente é erro, e a lacuna vai em `extra.undeclared` para o pré-voo.
O doctor sugere o mapeamento (`plan_table_mapping.py`); só o autor confirma.

Garantias de digest e compatibilidade:

- `definition_digest` é o SHA-256 do texto canônico da unidade no formato de origem do parser. O
  texto não integra o envelope, então `validate_envelope` confere apenas o formato hexadecimal; a
  garantia de conteúdo é do parser, coberta pelos testes que comparam o digest ao SHA-256 do texto
  de origem.
- `ordering.digest` usa uma fórmula única entre os três parsers: SHA-256 (hex) de
  `json.dumps(facts, ensure_ascii=False, sort_keys=True)` em UTF-8, onde `facts` é a lista, na ordem
  de `ordering.priority_ids`, de `{"id": id, "depends_on": sorted(depends_on), "decision_gates":
  sorted(decision_gates)}`. `validate_envelope` recalcula o digest e rejeita divergência. A chave
  `decisions` do `cc_queue.py` original virou `decision_gates` nessa fórmula única; por isso o
  digest do `cc_plan` difere do original para o mesmo escopo. Estados e envelopes do `cc` original
  não são reaproveitados — o Skipper usa `state_root` próprio (coexistência §10), então não há
  migração.

### 4.2 Schema

```toml
schema = 1

[project]          # id, name (vai no Telegram), main_branch, lang ("pt-BR")
[paths]            # state_backend, state_root, worktree_root ("{repo_parent}/{repo}-worktrees/{run_id}"),
                   # legacy_state_roots = [...]
[branches]         # story/bug/task/spike/docs; placeholders {id}, {num}, {slug}, {harness}
                   # ex.: = "feat/us-{num}-{slug}"…
[queue]            # parser, ref = "origin/<main_branch>" (default origin/main), on_done, [queue.options] do parser
[risk]             # complexo_when = ["marker:[Opus]", "android_foundation", "pre_voo"]
[docs]             # agent_rules, spec, spec_read_protocol, canonical[], learnings{tipo = doc},
                   # quality_reuse_rule (new_doc_cmd fica para fase futura)
[guardrails]       # source (doc/seção), reviewer_checks[] — obrigatório
[verify]           # bootstrap, build, focused ("make test TEST_ONLY={tests}"), full, full_when[],
                   # docs_checks[], map{glob = [alvos]}, long_cmd_timeout_s, locks[]
[gate]             # pr_checks[] ([[gate.checks]] declarativos ficam para fase futura)
[delivery]         # profile por plataforma, auto_merge, merge (gh|label), ci, review_budget,
                   # review_mode (budget|shadow|convergence), review_hard_cap, review_total_cap,
                   # [delivery.qa], [delivery.android], [delivery.post_merge]
[agents]           # override da tabela global (§6.2); vazio na v1
[sandbox]          # extra_ro[], extra_rw[], env[]
[locks]            # merge_lock_legacy[]
[notify]           # project_label, telegram_thread_id (opcional)
[commit]           # lang, trailer_template ("Co-Authored-By: {model} <{email}>")
```

### 4.3 Os 4 adaptadores

Rascunhos completos no `r3.md` §5 (Achei, DiarioApp, TemplateApp, ConciliaCartão), a converter para
este schema na fase S2. Resumo:

| | Achei | DiarioApp | TemplateApp | ConciliaCartão |
|---|---|---|---|---|
| Parser | `stories_md` | `backlog_dir` | `backlog_dir` | `cc_plan` |
| `on_done` | `markdown_before_pr` | `frontmatter_before_pr` | `frontmatter_before_pr` | `post_merge_docs_branch` |
| Risco | marcas `[Opus]`/`[fundação]` + pré-voo | pré-voo | pré-voo | pré-voo (sem risco de unidade hoje) |
| Verificação | `make gen`/`build`/`test TEST_ONLY`/`test-shards`; Android `android-test`/`parity`/`test-all` | `check-docs.mjs` + `xcodegen`/`xcodebuild` quando toca `ios/` | só `check-docs.mjs` | `check_docs.py`; Maven/npm/fronteiras quando `code`; `verify-bootstrap.sh` |
| Entrega | `standard` (iOS) + `android_candidate` | `standard`, CI `docs.yml` | `standard`, CI `docs.yml` | `standard` com merge por label `verde`, CI por reconciliação |
| Estado | `external` | `external` | `external` | `git-common-dir` |

## 5. Testes inteligentes

O Achei já faz isso por texto (R1 §6): implementador roda build + teste focado e nunca a suíte;
suíte completa só pelo orquestrador; Android roda `test-all` uma vez por SHA candidato; 2ª rodada
dispensada quando só minor/nit aceitos e o diff de correção é estreito; `sync-main` no-op não gera
commit; prova ligada ao SHA impede rodar a suíte duas vezes. O Skipper transforma isso em regra de
motor:

| Momento | Quem | O que roda |
|---|---|---|
| Implementação e correção | implementador | `verify.build` + `verify.focused` dos testes selecionados |
| Revisão | revisor | nada, ou focado, pela capacidade do harness (§3.3) |
| Cada SHA intermediário | orquestrador | `verify.focused` do diff (`gate.checks` de `stage = each_sha` ficam para fase futura) |
| SHA candidato (uma vez) | orquestrador | `verify.full`, **só** se o diff tocar `full_when` (`gate.checks` de candidato ficam para fase futura) |
| Diff classificado `docs` | orquestrador | só `verify.docs_checks`; nenhum teste de código |

Seleção (`tests_select.py`): `verify.map` associa globs a alvos de teste; a sintaxe vem de
`verify.focused` (`{tests}`). Arquivo tocado sem mapa cai no default conservador declarado (teste do
módulo; ou a suíte, se o repo não tiver focado), nunca em "nenhum teste". Toda prova de suíte é
vinculada ao SHA e ao digest do log.

## 6. Harnesses e perfis de agentes

### 6.1 Níveis: normal e complexo

`complexo = risco alto ∪ [Opus] ∪ fundação Android`, por unidade. Sinais: parser (marcas do repo),
pré-voo (orquestrador propõe, autor confirma) ou override do autor; `alto` (`ef`) e `opus` (Achei)
são lidos como alias de `complexo`. Complexo usa o implementador, revisor e árbitro do nível
complexo; o fallback do implementador só existe no normal; o árbitro verifica critérios só no
complexo.

**Carve-out dos marcadores (S2).** O parser `stories_md` eleva `[Opus]`/`[fundação]` do
título/prosa somente no Android; no iOS só o `[Opus]` da seção de fases da spec (`opus`) eleva o
risco, e `foundation`/`opus_marker` ficam `normal` — é o comportamento real do projeto de origem,
mantido por decisão do orquestrador na S2. Nos parsers `backlog_dir` e `cc_plan`, o nível de risco
vem do próprio backlog (o envelope sem marcação fica `normal`).

**Orquestrador (D2):** é sempre a sessão em que o autor iniciou o run, com o modelo e o esforço que
ele escolheu. A tabela §6.2 traz o orquestrador **recomendado** por nível. No pré-voo o Skipper confere
o modelo/esforço efetivo da sessão e, se divergir do recomendado (inclusive quando a fila tem unidade
complexa e a sessão está no nível normal), **alerta** com a recomendação e segue com o que o autor
confirmar. Nunca troca nem recusa por isso. Quando o orquestrador escolhido é mais fraco que o árbitro
do perfil, o árbitro escreve os briefings do pré-voo (regra do antigo "perfil leve" do Claude Code,
que deixa de existir como perfil separado).

A família `ef` já opera assim (alto sobe implementador **e** revisor); a assimetria do Achei iOS
("alto sem [Opus] sobe só o revisor") deixa de existir — decisão D1.

### 6.2 Tabela global (`profiles/agents.toml`)

Fusão: onde "alto" e "[Opus]" já coincidiam, nada muda; onde divergiam (quase sempre o
implementador), o complexo herda a coluna `[Opus]`. Famílias distintas são recomendadas,
sem obrigatoriedade; no pré-voo, sugira alternativas onde a tabela as repete.

| Orquestrador | Papel | Normal | Complexo |
|---|---|---|---|
| **Claude Code** | Orquestrador (recomendado) | Opus 5.5 `medium` | Opus 5.5 `medium` |
| | Implementador | DeepSeek V4.1 Flash `max` (OpenCode) | Opus 5.5 `xhigh` |
| | Revisor | Sonnet 5.5 `high` | GPT-6.2 Sol `xhigh` (Codex) |
| | Árbitro | Opus 5.5 `high` | Opus 5.5 `high` |
| | Fallback do implementador | Sonnet 5.5 `high` (pré-autorizado) | — |
| **Codex** | Orquestrador (recomendado) | GPT-6 Luna `high` | GPT-6.2 Sol `medium` |
| | Implementador | DeepSeek V4.1 Flash `max` (OpenCode) | Gemini Helium `xhigh` (Antigravity) |
| | Revisor | Gemini Helium `high` (Antigravity) | GPT-6.2 Sol `high` |
| | Árbitro | GPT-6.2 Sol `medium` | GPT-6.2 Sol `high` |
| **OpenCode** | Orquestrador (recomendado) | DeepSeek V4.1 Flash `high` | DeepSeek V4.1 Flash `max` |
| | Implementador | DeepSeek V4.1 Flash `max` | Gemini Helium `xhigh` (Antigravity) |
| | Revisor | Gemini Helium `high` (Antigravity) | DeepSeek V4.1 Flash `high` |
| | Árbitro | Sonnet 5.5 `high` (runner Claude) | Opus 5.5 `high` (runner Claude) |
| | Fallback do implementador | Gemini Helium `high` (Antigravity) | — (`waiting_user`) |
| **DSH** | Orquestrador (recomendado) | DeepSeek V4.1 Flash `max` | DeepSeek V4.1 Flash `max` |
| | Implementador | DeepSeek V4.1 Flash `max` (DSH) | Gemini Helium `xhigh` (Antigravity) |
| | Revisor | Gemini Helium `high` (Antigravity) | DeepSeek V4.1 Flash `max` (DSH) |
| | Árbitro | Opus 5.5 `medium` (Antigravity) | Opus 5.5 `medium` (Antigravity) |
| **Muse** (novo) | Orquestrador (recomendado) | Muse Ember 1.1 `high` | Muse Ember 1.1 `max` |
| | Implementador | DeepSeek V4.1 Flash `max` (OpenCode) | GPT-6.2 Sol `medium` (Codex) |
| | Revisor | Gemini Helium `high` (Antigravity) | DeepSeek V4.1 Flash `max` (OpenCode) |
| | Árbitro | GPT-6.2 Sol `medium` (Codex) | Opus 5.5 `medium` (Antigravity) |
| **Antigravity** (novo) | Orquestrador (recomendado) | Gemini Helium `high` | Gemini Helium `xhigh` |
| | Implementador | DeepSeek V4.1 Flash `max` (OpenCode) | GPT-6.2 Sol `medium` (Codex) |
| | Revisor | Sonnet 5.5 `high` (Antigravity) | DeepSeek V4.1 Flash `max` (OpenCode) |
| | Árbitro | GPT-6.2 Sol `medium` (Codex) | Opus 5.5 `medium` (Antigravity) |

A fonte da tabela é `profiles/agents.toml`; esta tabela em `docs/DESIGN.md` é espelho e um teste
garante que as duas não divirjam. As versões são o mínimo: o run novo usa a mais recente da linha
(D34). A ordem de força de "mais fraco que o árbitro" (D2) fica em
`[rank]` no TOML, com esforço como desempate no mesmo rank. Metadados de lançamento específicos do
DSH (`provider`, `runtime`, `access`, `launch`, `sandbox`) pertencem à camada de harness (S6), não
à tabela global.

Override por repo: `[agents.<harness>.<nível>.<papel>] model/effort/runner` no `.skipper.toml`,
validado no `init`; modelo indisponível nunca é trocado em silêncio. Na v1 nenhum repo sobrescreve.
Runs antigos continuam lendo o perfil gravado no próprio estado.

### 6.3 Muse como orquestrador (novo)

Hoje o Muse é só runner. A CLI não tem cron/heartbeat/hook; a **sessão** tem `cron_create`,
`monitor` e bash em segundo plano que acorda a sessão (R4 §2), análogos ao Claude Code. Faltam no
código: `harness: muse` no estado, `arm`/`claim` com o cron da sessão, leitor de cota
`muse usage --json`, ramo de métricas do orquestrador e conferência do perfil efetivo. Tudo nasce
**atrás de probes** (cota logada, continuação por `exec --session-id`, wake por `session-message`,
hook de fim de turno). Probe que falhar vira degradação documentada (sentinela + aviso), nunca
suposição. O catálogo de modelos do Muse também precisa de probe antes de fixar a linha da tabela.

## 7. Retomada, espera e cota

### 7.1 Retomada sem gastar tokens

Por harness, como hoje: cron na sessão a cada 30 min fora de `:00/:30`, só com sessão ociosa
(Claude Code); heartbeat de uma hora na conversa + hook `Stop` síncrono (Codex); watchdog externo sem modelo
(OpenCode, com o contrato de claim do `cc_recover`); heartbeat do Paseo (DSH); cron da sessão (Muse).
O `claim` decide sob trava (`stop`/`skip`/`continue`, cooldown de 5 min, heartbeat recente < 2 min) e
3 tentativas sem heartbeat viram `error` com `step = watchdog_timeout`. A sentinela externa só observa e notifica.

### 7.2 Fim de subagente acorda na hora

Espera por evento em todo harness: subagente nativo notifica sozinho; processo externo é aguardado
por `wait.py` (segundo plano no Claude Code e no Muse; primeiro plano no Codex/OpenCode/DSH) ou pelo
`notifyOnFinish` do Paseo, o que chegar primeiro. A retomada periódica é uma rede de segurança para quedas.

### 7.3 Pausa por cota (todos os providers)

Contrato intacto: pausa acima de 90%, retomada abaixo; leitura ausente = continuar com aviso (nunca
0%, nunca neutraliza outra fonte bloqueada); amostra vale 300 s; saídas `0/10/20`; pausa não consome
tentativas. Leitores: Claude (`get_usage` / status line), Codex (`app-server
account/rateLimits/read`), OpenCode Go (`/api/experimental/usage/limits`, que deu 404 no OpenCode
2.0.19 e segue com aviso), Paseo (`paseo usage`). Dormir sem turnos: `quota sleep` em segundo plano
(Claude Code), hook `Stop` (Codex), watchdog (OpenCode).

Lacunas que o R4 achou e a v1 corrige:

1. **DSH** não pausa o periódico: cada heartbeat durante a cota é um turno. Correção: pausar o
   heartbeat do Paseo, `quota sleep` em segundo plano e acordar a conversa ao liberar.
2. A fonte `muse` não é inferida para o implementador do DSH (o perfil usa `provider`/`runtime`, não
   `runner`) e `muse` não está em `PROVIDERS`. Correção: inferir pelas duas chaves e ligar o leitor
   `muse usage --json` (atrás de probe).
3. **Codex:** cadência da pausa descrita como 5 min na referência e 15/30/60 min no guard. Fica a do
   guard, que é a que roda.
4. O hook `Stop` do Codex casa a frase literal "Aguardando a renovação da cota do Achei.": vira
   "Aguardando a renovação da cota do Skipper (<projeto>)." com o mesmo casamento exato.

## 8. Métricas, logs e notificações

### 8.1 Métricas

Iguais às do Achei: tokens `input/output/cache_read/cache_write` (+ `reasoning`), turnos, janela,
rodadas, achados por severidade, PR, avisos; por unidade e por papel; ausência = `null`, nunca zero
nem estimativa. Fontes: Claude (transcrições), OpenCode (`step_finish`), Codex (`token_count` do
rollout), Muse (`session.jsonl`), DSH (`session.v4.jsonl.zstd`). Acrescenta o ramo de orquestrador
Muse, corrige a classificação de UUID (hoje todo UUID é tratado como Codex) e troca o regex fixo de
`BUG-` pelos padrões de ID do parser.

### 8.2 Logs

`RUN_LOG.md`, `CONTEXTO.md`, `sentinel.log`, `watchdog.log`, `notify.log`, `quota-samples/` —
mesmos formatos, mais o ledger de notificações (§3.7).

### 8.3 Telegram multi-projeto

Mesmo bot e mesmo chat. Formato `[<Projeto>] <MOTIVO>: <resumo>` (D29), com o projeto vindo de `--project`
ou do `state.json` do run (sem mudar os chamadores). Config compartilhada em
`~/.config/secretaria/skipper-notify.json`, com fallback para a do Achei; `message_thread_id`
opcional por projeto (tópicos do Telegram), sem obrigar. Watchdog, sentinela e hook de cota usam o
mesmo formato; `--dry-run` mostra projeto/prefixo/tópico resolvidos. Corrige o
`ACHEI_TELEGRAM_TOKEN_FILE`, hoje documentado e não lido. Reminders continuam onde o harness tiver o
MCP.

## 9. Doctor

`skipper doctor` roda num repo (`--repo <abs>`) e faz três coisas:

1. **Scaffold** (`--init`): detecta stack (Makefile, `package.json`, `pyproject`, XcodeGen, Gradle,
   Maven), formato de fila (`STORIES.md`, `docs/product/backlog/`, `docs/execution/`), docs canônicos,
   CI e travas; grava um `.skipper.toml` proposto com `# CONFIRMAR` onde não teve certeza.
2. **Validação do adaptador:** schema, caminhos, o parser resolve a fila de `origin/main`, comandos
   existem, guardrails não vazios, `verify.map` cobre os diretórios de código, golden test do prompt.
3. **Ambiente:** symlinks da skill em cada harness, CLIs (`gh` autenticado, `opencode`, `codex`,
   `muse`, `paseo`), hook `Stop` global do Codex (D22), Telegram (`notify.sh test`), leitores de cota por
   provider, probes de sandbox e de modelo.

Saída: checklist com o comando de correção de cada item, sempre com caminho absoluto.

### 9.2 Instalação

`install.sh` cria os symlinks (`~/.agents/skills/skipper`, `~/.claude/skills/skipper`,
`~/.codex/skills/skipper`, OpenCode, Muse e DSH — os dois últimos confirmados por probe) e as
definições globais de agente (`~/.claude/agents/skipper-*.md`, agentes do OpenCode).

O runner OpenCode procura os agentes primeiro em `<worktree>/.opencode/agents/` e depois no
diretório global (`~/.config/opencode/agents/` ou `$XDG_CONFIG_HOME/opencode/agents/`). Uma
definição na worktree sombreia a global, a mesma precedência do próprio OpenCode; o runner
valida a política de permissões contra o arquivo encontrado e só ela (o corpo do arquivo do
projeto é confiável). O `doctor` (S8) deve avisar quando houver definição local `skipper-*`
divergente da global instalada.

## 10. Convivência com as skills atuais

- Nenhum arquivo das skills atuais é alterado. Nomes novos (`skipper`, `skipper-implementador`…)
  não colidem com `ac-*`, `executar-fase`, `cc-*`.
- Estado separado, recusa de run simultâneo com a skill legada e travas legadas compartilhadas (§3.6).
- O único arquivo novo em cada repo é o `.skipper.toml`, entregue num PR do próprio repo, seguindo o
  fluxo de git dele.
- A remoção das skills antigas é a fase S10, por repo, só depois da validação e com ordem do autor.

## 11. Fases de implementação

| Fase | Entrega | Verificação |
|---|---|---|
| S0 | Repo, este desenho, `MIGRATION.md` | aprovação do autor |
| S1 | Motor portado do Achei (renomeação, `config.py`, estado `error`); testes do Achei portados | suíte verde |
| S2 | Contrato de fila + `stories_md`, `backlog_dir`, `cc_plan`; 4 adaptadores | fixtures reais dos 4 repos em `origin/main` |
| S3 | Handoffs parametrizados, agentes globais, preâmbulo comum | golden tests do Achei |
| S4 | Perfis de 2 níveis, tabela global, override | testes de seleção por harness |
| S5 | Perfis de entrega `standard` (+ label/reconciliação) e `android_candidate`; estratégias `on_done`; orçamento de revisão | testes do `ac_delivery` portados |
| S6 | Harnesses Claude, Codex, OpenCode, DSH; lacunas de cota; Telegram multi-projeto; notificações por estado | probes + testes |
| S7 | Muse como orquestrador | probes da §6.3 |
| S8 | Doctor + `install.sh` | doctor verde nos 4 repos |
| S9 | Validação real: TemplateApp → DiarioApp → ConciliaCartão → Achei iOS → Achei Android | um run real por repo |
| S10 | Remoção das skills antigas, por repo | ordem do autor |

Execução: esta sessão orquestra; cada fase tem briefing de 9 campos, implementação delegada a
DeepSeek V4.1 Flash `max` (OpenCode) ou Muse Ember 1.1 `max` em worktree deste repo, revisão por
modelo preferencialmente de família diferente da do implementador, triagem e merge por PR.

## 12. Repositório

Público em `github.com/fagionato/skipper`, conta gratuita (sem depender de recurso pago). Merge
sempre por PR com merge commit (nunca squash/rebase) e `--match-head-commit`. Só o autor tem escrita;
os agentes usam a conta dele. Nada de segredo no repo: tokens e configs ficam em
`~/.config/secretaria/`. Como o repo é público, nenhum nome de cliente, caminho de dado real ou
conteúdo privado dos projetos entra em fixtures — fixtures são sintéticas, no formato real.

## 13. Decisões do autor

- **D1 (aceita)** — Nível complexo sobe implementador **e** revisor (como `ef` já faz). Custo: unidades "alto
  sem [Opus]" passam a usar o implementador forte (Claude Code: Opus `xhigh` em vez de DeepSeek; Codex
  e OpenCode: Gemini Helium em vez de DeepSeek, desde a D35).
- **D2 (decidida)** — Não há perfil leve. O orquestrador é o modelo/esforço com que o autor iniciou a
  sessão; o Skipper alerta quando diverge do recomendado e segue com a escolha do autor (§6.1).
- **D3 (decidida)** — Nada em nuvem, nem agora nem no futuro: só desenvolvimento local na máquina do
  autor.
- **D4 (aceita)** — Notificações disparadas pela transição de estado, com ledger, para todos os repos,
  no lugar dos ganchos manuais do Achei.
- **D5 (decidida, 2026-12-19)** — Toda invocação **manual** confirma com o autor, antes de agir: run
  novo **e** `continuar`. A confirmação mostra fila restante, modelo/esforço por papel, orquestrador
  efetivo detectado agora, decisões e restrições gravadas e o próximo passo; só segue com o OK.
  Retomada **automática** (cron, heartbeat, watchdog) não pergunta e só usa o que já foi confirmado;
  qualquer mudança vira `waiting_user`. **Supera** a regra herdada da `ac-executar-fase`
  ("retomadas não perguntam de novo", pedido de 2026-10-07).
  **Reforço (2026-12-20):** um orquestrador DSH criou run sem perguntar, alegando a política de
  aprovação "never ask" da sessão e a "autorização permanente". Agora o `sk_state.py init` exige
  `--author-confirmation` com a resposta literal do autor (gravada em `state.author_confirmation`
  e no `RUN_LOG.md`), e o texto da `ac-executar-fase` voltou: seção própria em
  `harness-e-modelos.md` ("nada foi iniciado"), "confirma ou altera no pré-voo" no
  `harness-dsh.md`, e a regra de que nenhuma política de sessão nem a autorização permanente
  (que cobre só entrega depois do `init`) dispensa a confirmação.
- **D6 (decidida, 2026-12-19)** — O orquestrador é **sempre** a sessão que invocou a skill, com o
  modelo/esforço dela (como na `ac-executar-fase`). É detectado em toda invocação manual e regravado
  no estado; a tabela só *recomenda*. Nunca é texto fixo em restrições, prompts ou relatório.
- **D7 (decidida, 2026-12-19)** — Aprovação de rodada além do orçamento só vale como resposta a uma
  pergunta específica sobre aquela rodada. Retomar ("continue", "pode seguir") não é aprovação.
- **D8 (decidida, 2026-12-19)** — O setup de cada repositório é feito pelo autor com
  `/skipper doctor` (§14.4). Os agentes não migram nem configuram outros repositórios.
- **D9 (2026-12-21, Fase A do Antigravity)** — O probe empírico (`docs/probes/antigravity.md`,
  `agy` 1.6.1) confirmou retomada nativa (`schedule`, hook `Stop` e, sob Paseo, heartbeat), além
  de skill global (`/skipper`), shell/runners externos e leitura de modelo+esforço em
  `transcript.jsonl`/hook `Stop`. Portanto o harness `antigravity` **não** cai no cenário "sem
  retomada" e segue para a Fase B. Como o disparo de cron de 30 min e a sobrevivência a reinício
  completo do CLI não foram observados, a sentinela externa (`sk_sentinel.py`) permanece como rede
  de segurança. A guarda preventiva de cota do Gemini continua fora de escopo (decisão de
  2026-12-19). Em 2026-12-21 o autor também aprovou a atualização de `[rank]` em
  `profiles/agents.toml` (incluindo `gemini-4-neon`, `gemini-pro-orchestrator-neon` e
  `gemini-helium`, reavaliando `deepseek-v4.1-flash` 1214, `muse-ember-1.1`, `claude-sonnet-5-5`,
  `gpt-6.2-sol` e `gpt-6-luna`, e removendo `gpt-6.1-sol` da escala).
- **D10–D15 (aceitas pelo autor em 2026-12-21)** — Revisão por convergência com disjuntor
  estrutural, implementada na v1 (unidade regular, fases R0–R5): rodada além do orçamento
  liberada por script quando o ciclo converge por comparação de escopo (D10, altera D7 — D7
  continua nos modos `budget`/`shadow`, no perfil sem árbitro e nos tetos), disjuntor
  persistido que interrompe remendos (D11), revisão estrutural do árbitro de contexto frio
  em que só `LOCAL` segue sozinho (+1 rodada completa; segundo disjuntor → autor) e
  `ESTRUTURAL`/`AUTOR` vão ao autor com diagnóstico e opções fechadas (D12), achados
  estruturados (`## Achados (estruturado)`) e triagem protegida `review-triage` sem remover
  tag do revisor (D13), abordagem primeiro na rodada 1, rodada 2 estreita com tags,
  auditoria completa a partir da 3ª rodada e `BLOQUEIO ESTRUTURAL` do corretor só com árvore
  limpa (D14), e implantação com `convergence` ("review inteligente") por padrão em
  **todos** os fluxos — unidade regular, Android (`android_candidate`) e etapas de bug
  (`execution_plan`); `shadow` opcional por repo e `budget` opcional (D15, atualizada em
  2026-12-21). Texto completo em
  [`docs/propostas/revisao-por-convergencia.md`](propostas/revisao-por-convergencia.md) §5.
- **D16–D17 (adiadas em 2026-12-21)** — Reimplementação automática após `ESTRUTURAL` (D16) e
  escalonamento automático do implementador para o nível complexo (D17).
- **D18 (entregue em 2026-12-21)** — Revisão por convergência estendida a **Android
  (`android_candidate`) e etapas de bug (`execution_plan`)**: `review_mode = "convergence"` é o
  padrão universal em todos os fluxos (regular, iOS, Android e bugs em etapas), mantendo `budget`
  e `shadow` como opções explícitas. Android usa a chave `<ID>#final` (ou
  `<ID>#final@<integration_id>` em `merged_pending_validation`) em `state.reviews`
  (deduplicação da triagem única + `test-gate`, liberação de `cycle_round > budget` por ticket
  ou `LOCAL`, `ESTRUTURAL`/`review_limit` abrindo novo ciclo e extensão via
  `sk_delivery.grant_extension`); etapas de bug usam `<BUG>#<ETAPA>` com `review-begin` +
  `review-report --step` + `step --action review`, proteção de
  `execution_plan.steps.*.findings` e bloqueio de `step --action fix/review` por disjuntor.
- **D19 (decidida, 2026-12-21)** — Aviso de clone do Skipper desatualizado no pré-voo e no
  `continuar`: o helper `sk_doctor.py self-check` faz `git fetch` no clone e compara `HEAD`
  com `origin/main`; atrás mostra `Skipper N commits atrás` e o `pull` com caminho absoluto,
  sem rede mostra `Skipper não verificado`. Fica **só como aviso**: não bloqueia e não faz
  `pull` automático (trocar o código no meio de um run sem o autor saber fica fora de
  escopo). A decisão do autor é aviso apenas (a pergunta "avisar ou bloquear?" foi
  respondida com a recomendação de só avisar). **Paridade:** a base `ac-executar-fase` não
  tem aviso equivalente — o pré-voo (§0) e a reconciliação fazem fetch só do checkout do
  projeto; este aviso do clone do Skipper é uma adição específica do Skipper, registrada
  aqui (D19).
- **D20 (decidida pelo autor, 2026-12-21)** — `/skipper doctor` em repo já configurado sempre diz o
  tipo de code review em uso (`review_mode`, do `.skipper.toml` ou o padrão), mostra as opções e
  pergunta se mantém ou troca. Comandos de teste não ganham pergunta: a skill usa o padrão de cada
  repositório.
- **D21 (decidida pelo autor, 2026-12-21)** — a confirmação única do pré-voo informa o tipo de code
  review em uso e sua origem (`.skipper.toml` ou padrão), sem pergunta adicional; a troca continua
  no `/skipper doctor`.
- **D22 (decidida, 2026-12-21)** — Hook `Stop` do Codex é **do usuário, não do repositório**:
  uma entrada em `~/.codex/hooks.json` (`$CODEX_HOME`) vale para todos os projetos, porque o
  script é do motor e o que é do projeto já está no `.skipper.toml`. Sem adaptador a partir do
  diretório da sessão, o hook sai em silêncio (adaptador inválido segue erro); o doctor exige o
  global, avisa quando só há hook no repo e aceita repo com hooks alheios. Os demais harnesses
  não pedem arquivo por repo.
- **D23 (decidida pelo autor, 2026-12-22)** — o `/skipper doctor` **não pergunta** perfil de agentes
  nem tipo de code review: mostra a tabela de agentes que será usada e o modo de review (como
  funciona e as opções) e diz que, para mudar, é só pedir. Substitui, na D20, o "pergunta se mantém
  ou troca". Vale também para repo novo e para valor inválido (aparece como falha no `check`).
- **D24 (decidida, 2026-12-22)** — Runner OpenCode (`sk_opencode_runner.py`) recusa (`Usage`,
  saída 2) qualquer chamada sob `sandbox-exec` que não passe `--standalone` e não seja uma das
  quatro flags globais que a CLI resolve antes de falar com qualquer servidor
  (`--version`/`-v`/`--help`/`-h`; confirmado em `opencode --help` na CLI 2.6.6 — nenhuma delas
  aparece junto de `--standalone`/`--server` no `--help` de nenhum subcomando). Motivo: em
  2026-12-22 o Paseo parou de falar com o provider `opencode` (`Transport: OpenCode /api/plugin
  failed (HTTP 500)`) porque `resolved_rules()` chamava `opencode debug agents` sem `--standalone`;
  sem a flag, a CLI decide sozinha falar com o serviço compartilhado
  (`~/.local/state/opencode/service.json`) e autoiniciá-lo se não achar um vivo — nascido sob
  `sandbox-exec` dentro de um run do implementador, o `opencode serve --service` persistiu fora do
  runner negando leitura para si e para os filhos (git, MCPs, a ponte do Paseo) até ser reiniciado
  manualmente fora do sandbox. As três variáveis de ambiente cogitadas inicialmente
  (`OPENCODE_HOST`/`OPENCODE_SKIP_START`/`OPENCODE_SERVER_USERNAME`) não existem na CLI 2.6.6
  (confirmado buscando por elas no binário instalado); não fazem parte da correção — eram
  resíduo do ambiente externo, não algo que este runner define. Validação: `opencode debug agents
  --standalone` corrigido no único ponto sem a flag; `Context.argv` passou a recusar qualquer argv
  fora da allowlist, cobrindo chamadas futuras sem depender de lembrar a flag por comando; suíte
  focada (`tests.test_sk_opencode_runner`, 75 testes) verde, incluindo os três testes de regressão
  do incidente (`needs_standalone`, recusa sob sandbox real, `debug agents` com `--standalone` no
  probe); `paseo provider ls` (`opencode available`) e `paseo provider models opencode`
  reconferidos manualmente após a mudança, sem reiniciar o daemon do Paseo nem o serviço do
  OpenCode. Rollback: reverter o commit restaura o comportamento anterior (chamada sem
  `--standalone`, sem a recusa estrutural); não há migração de dado/estado a desfazer, e o perfil
  de sandbox (`sandbox_profile`) não muda.
- **D25 (pedida pelo autor, 2026-12-22)** — o e-mail do trailer acompanha quem commita:
  `commit.trailer_template` aceita `{email}`, resolvido pelo runtime (runner externo ou harness);
  runtime desconhecido falha fechado. O doctor gera esse formato e, em projeto já configurado com
  e-mail fixo de harness, avisa e propõe a troca (só grava com o OK do autor).
- **D26 (pedida pelo autor, 2026-12-22)** — trocar o trailer fixo de harness é **automático, sem
  pergunta**: o `plan` não emite `commit_trailer` para esse caso; devolve `auto_fixes` com o template
  normalizado para `{model} <{email}>`, e o `apply` aplica a migração mesmo sem resposta explícita
  (o autor continua decidindo só a gravação/PR; o trailer em si segue o runtime que commita). Vale
  para e-mail de harness, `noreply@example.test` e nome de harness antes de `{model}`; template
  inválido/ausente continua sendo pergunta. Substitui a parte de D25 que pedia confirmação da troca.
- **D27 (pedida pelo autor, 2026-12-22)** — o runner Codex aceita `arbiter_risk` no Claude Code (e
  roda o papel nos harnesses cujo validador já o aceitava): mesmo modo do `arbiter` (somente leitura,
  `--call`), com registro próprio em `external-agents/`. À época a regra de família não mudou; ver decisão posterior de diversidade de famílias.
- **D28 (pedida pelo autor, 2026-12-22)** — `arbiter_risk` é tratado como árbitro em todo o
  motor, sem regra paralela: o runner OpenCode aceita o papel (somente leitura, `--call`, agente
  `*-arbitro`, título e registro próprios), `validate_profile` aceita `runner: codex` em `arbiter`
  e `arbiter_risk` no OpenCode e `runner: opencode` em `arbiter_risk` no Claude Code, os runners
  Codex e OpenCode conferem o papel esperado pelo nível da unidade com o helper único
  `sk_codex_profile.check_unit_role` em DSH/Muse/Antigravity (e no Codex para o runner OpenCode,
  sem depender de `orchestrator_risk`: X_risk só é esperado quando existe no perfil, senão X;
  `implementer_fallback` é aceito só no normal e recusado no complexo); `selected_roles` continua
  fail closed (complexo exige `implementer_risk`/`reviewer_risk` no perfil) e as métricas
  normalizam `arbiter_risk` como árbitro. À época a regra de família não mudou; ver decisão posterior de diversidade de famílias.
- **D29 (pedida pelo autor, 2026-12-22)** — todo aviso segue `[<Projeto>] <MOTIVO>: <resumo>`:
  motivo com no máximo duas palavras em caixa alta e resumo prático, sem identificador de run nem
  código interno de diagnóstico (o código continua no `sentinel.log`).

- **D30 (pedida pelo autor, 2026-12-23)** — Sugira modelos de famílias distintas para os papéis;
  a escolha do autor pode repetir famílias. Substitui as restrições anteriores de família;
  regras de modelo, esforço e runner permanecem.

- **D31 (pedida pelo autor, 2026-12-24)** — No Codex, o heartbeat da conversa roda por padrão
  a cada hora, conforme a frequência aceita pelo agendador. Nos demais harnesses, a cadência
  padrão continua em 30 minutos.
- **D32 (pedida pelo autor, 2026-12-29)** — repositório que já controla o trabalho numa tabela de
  um plano não precisa criar outro backlog: o parser `plan_table` (§3.3) lê a própria tabela.
- **D33 (pedida pelo autor, 2026-12-29)** — no `plan_table`, as colunas de dependência e de aceite
  são opcionais só por configuração explícita (`""`), e o doctor sugere o mapeamento de colunas,
  prefixo e estados. Sem a coluna de dependência, a ordem é a das linhas e não há paralelismo sem
  confirmação do autor; sem a de aceite, os critérios são fechados no briefing.

- **D34 (pedida pelo autor, 2026-12-29)** — Modelos sobem de versão sozinhos, em qualquer CLI. O
  modelo da tabela e do adaptador é a versão **mínima**; ao resolver o perfil de um run novo, cada
  papel usa a maior versão da mesma linha que o CLI executor oferece e que aceita o esforço do
  papel. A versão aparece na confirmação e fica fixa no run. Nunca muda linha, provider, runner ou
  esforço; linha nova continua exigindo cadastro. Override só do run é literal. Catálogo
  indisponível é erro, com `--pinned` como saída explícita. Detalhes em
  `skill/references/harness-e-modelos.md` § Versão mais recente.

- **D35 (pedida pelo autor, 2026-12-31)** — GLM sai de todos os perfis default e do `[rank]`; os
  modelos dele estavam indisponíveis na conta. No lugar entram modelos já usados na tabela, pelo
  runner Antigravity: Gemini Helium implementa o complexo e revisa o normal (Codex, OpenCode; no
  Muse só revisa) e é o fallback do OpenCode; Opus arbitra o complexo do Muse e do Antigravity;
  Sonnet revisa o normal do Antigravity. Custos aceitos: esses papéis dependem da cota do `agy`, e
  o fallback do OpenCode repete a família do revisor. GLM continua aceito em override.

## 14. Estado atual e backlog

Atualize esta seção no mesmo PR que entregar ou descobrir um item. Datas absolutas.

### 14.1 Estado das fases (2026-12-21)

| Fase | Estado |
|---|---|
| S0–S8 | entregues (motor, fila, handoffs, perfis, entrega, harnesses, Muse, doctor/install) |
| S9 | parcial: runs reais no ConciliaCartão (unidade de spike) e no Achei Android (USs e bugs da Fase 19, com paralelismo). A validação restante em TemplateApp, DiarioApp e Achei iOS passou a ser do autor via `/skipper doctor` (D8) |
| S10 | não iniciada — só com ordem do autor |
| F1–F8 | entregues: F1 (#31), F2 (#34), F3 (#35), F4 (#36), F5 (#37), F6 (#33), F7 (#38) e F8 (PR #39) |
| Confirmação antes do `init` | PR #40: `sk_state.py init` exige `--author-confirmation` com a resposta literal do autor, gravada em `state.author_confirmation` e no cabeçalho do `RUN_LOG.md`; nenhuma política de sessão nem a autorização permanente dispensa. Validado em run real da Fase 19 do Achei (2026-12-20): confirmação literal idêntica no estado e no log, sem worktree, heartbeat ou notificação antes da resposta |
| Perfil DSH padrão (orquestrador DeepSeek) | PR #41: implementador normal DeepSeek V4.1 Flash `max` via DSH, complexo Gemini Helium `xhigh` via Antigravity; revisor normal Helium `high` via Antigravity, complexo DeepSeek `max` via DSH; árbitro Opus 5.5 `medium` via Antigravity (runner `antigravity` aceita Gemini e Claude). Validado no mesmo run real |
| Antigravity orquestrador | Fase A documentada (`docs/probes/antigravity.md`, D9) e Fase B implementada nesta branch (`HARNESSES`, `profiles/agents.toml`, `check-orchestrator` com normalização de sufixo, `harness-antigravity.md`, `install.sh`/doctor em `~/.gemini/config/skills/skipper`). Pendente: run curto real orquestrado pelo Gemini (confirmação → implementação → revisão → PR) |
| Revisão por convergência (R0–R5 + D18) | entregue em 2026-12-21 (D10–D15 + D18): relatório versionado por chave/ciclo/rodada com fallback legado, achados estruturados e `review-triage` protegida, templates de convergência e `arbiter_structural`, `converge` com disjuntores/tickets e métricas `shadow`, modo `convergence` universal (unidade regular, Android `android_candidate` em `<ID>#final`/`#final@<integration_id>` e etapas de bug em `<BUG>#<ETAPA>`). `/skipper doctor` explica `convergence` (padrão, review inteligente) vs `budget` (fixo) vs `shadow` (opcional) |
| Aviso de clone do Skipper desatualizado (D19) | `sk_doctor.py self-check` (fetch + comparação `HEAD` × `origin/main`, atrás/atualizado/não verificado), aviso na confirmação do pré-voo e no `confirm-resume` do `continuar`, sem bloquear nem fazer `pull` (PR #48) |
| Versão mais recente dos modelos (D34) | entregue em 2026-12-29: `sk_models.py`, `model_updates` no perfil e `--pinned`. |
| Perfis sem GLM (D35) | entregue em 2026-12-31: nenhum papel default usa GLM. Pendente: primeiro run real com os papéis novos no Antigravity |

Runners externos disponíveis: `opencode`, `codex`, `claude`, `muse`, `antigravity` (Gemini via `agy`,
PR #28) e `dsh` (PR #34). Recursos entregues após o desenho: rodadas extras de revisão final por
diagnóstico e `reconcile --author-approved` (PR #26); test-gate solta a trava de entrega e usa trava
de simulador por repositório (PR #27); confirmação do `continuar` e orquestrador efetivo (F1), runner
DSH (F2), revisor nativo (F3), limite/cota como espera (F4), override por papel só no run (F5),
métricas de rodadas/DSH/revisor nativo (F6) e `/skipper doctor` interativo (F7).

O `apply` do `/skipper doctor` aceita `runner = ""` em override de perfil para remover um runner
herdado e validar o papel como nativo do harness; omitir `runner` continua preservando o valor atual.
O teste de regressão cobre a migração de dois papéis Codex de OpenCode para nativos.

O run real de validação também confirmou o pré-voo: unidades já entregues entraram como
`merged`/`skipped` e ficaram sem briefing; só as unidades pendentes receberam briefing e brief.

### 14.2 Backlog priorizado

Cada item: pendência real → encaminhamento → verificação. O que F1–F8 e as decisões D5–D8 já
resolveram saiu daqui; S9 e S10 não são trabalho de agente.

1. **Validação S9 nos demais repositórios (autor, D8).** TemplateApp, DiarioApp e Achei iOS: o autor
   roda `/skipper doctor` em cada repositório (env → plan → perguntas → apply/diff → PR do
   `.skipper.toml`) e faz um run curto; corrigir o que aparecer. Agentes não migram nem configuram
   outros repositórios (D8).
2. **Guarda preventiva de cota do Gemini (adiada).** Decisão do autor (2026-12-19): não bloquear
   `agy`/Gemini antes de estourar a cota. Por ora, cota estourada vira espera pelo reset via
   classificação (`sk_quota.classify_limit`), código `4` e `sk_state.py wait-limit` (F4). Reavaliar
   só com novo pedido do autor.
3. **S10 — remoção das skills antigas (só com ordem do autor).** Remover `ac-`/`ef-`/`cc-`, o
   fallback `achei-*` do `notify.sh` e `ACHEI_EXEC_ROOT`, por repositório, somente depois da
   validação S9 e com ordem explícita do autor.
4. **Revisão por convergência — calibração em `shadow` (implementada em 2026-12-21, D10–D15/D18).**
   Fases R0–R5 entregues para unidade regular e estendidas em D18 para Android
   (`android_candidate` em `<ID>#final` e `<ID>#final@<integration_id>`) e etapas de bug
   (`<BUG>#<ETAPA>`): relatório versionado, achados estruturados, `review-triage` protegida,
   templates, `converge`, disjuntores, modo `convergence` e documentação. **Padrão universal é
   `convergence`** (`[delivery] review_mode = "budget"` ou `"shadow"` explícitos continuam
   disponíveis). Falta a calibração do autor: ligar `shadow` por repo quando desejar medir ruído
   de disjuntor, taxa de rejeição de `[estrutural]` na R1, `B4` evitados pela comparação por
   escopo e concordância com as decisões D7 do autor (sugestão: ≥10 unidades com ≥2 rodadas).
   Verificação: golden tests por cenário (incluindo o caso histórico reconstruído) e números do
   modo `shadow` revisados pelo autor.
5. **Itens de desenho deixados para "fase futura" (baixa prioridade, sem fase definida).** CLI
   `cc_plan.next_unit` (§3.7); comando de "novo doc" (`[docs].learnings`/`new_doc_cmd`, §4.2);
   `[[gate.checks]]` declarativos por `stage` (`each_sha`/candidato, §4.2 e §5).

### 14.3 Plano de execução F1–F8 (registrado em 2026-12-19; concluído em 2026-12-20)

Substitui a ordem do §14.2 para os itens que cobre. A migração dos outros repositórios **não**
faz parte (D8).

**Regra de paridade (obrigatória em toda fase).** O Skipper porta uma skill que já funcionava
(`ac-executar-fase`, em `.agents/skills/ac-executar-fase/` do Achei). Antes de codar qualquer fase:
(1) leia o comportamento equivalente na skill base (SKILL.md + referência + script) e cite
`arquivo:linha` no briefing; (2) escreva no PR a tabela "base faz X → Skipper faz X" de cada
comportamento tocado; (3) toda divergência da base só entra como decisão do autor no §13 (ex.: D5);
(4) teste que trava o comportamento herdado. Erros já cometidos por não seguir esta regra, para não
repetir: run sem perfil gravado; `continuar` sem confirmação; "continue" tratado como aprovação de
rodada extra; orquestrador congelado no `init`; linha do §0 de projeto apagada em vez de mantida;
métricas de rodadas e de implementador erradas; prompts/resultados de revisão montados à mão.

| Fase | Entrega | Verificação |
|---|---|---|
| **F1** | D5, D6 e D7: confirmação no `continuar` manual (fila restante, perfil, orquestrador detectado, decisões, restrições, próximo passo) com `waiting_user` até o OK; retomada automática sem pergunta e sem mudar nada confirmado; detecção e regravação do orquestrador em toda invocação manual (tabela = "recomendado"); restrições sem orquestrador; aprovação de rodada extra só por pergunta dedicada (`--author-approved` exige o id da pergunta) | testes de reconciliação, de `review-begin`/`review-final` com aprovação e de perfil; um `continuar` real |
| **F6** | Métricas: rodadas de revisão/correção contadas; consumo do implementador DSH (formato `session-…`) e do revisor nativo | testes de `sk_metrics` com runs reais anonimizados |
| **F2** | `sk_dsh_runner.py` (`run`/`probe`; evento `final`, `sessionId`, correção com `--session-id`, evidência, consumo, trailer) + `runner-dsh.md`; perfil aceita `runner: dsh` | testes com `dsh` falso + uma unidade real |
| **F3** | Revisor nativo sem trabalho manual: `sk_handoff render` para rodada N estreita (aceitos/rejeitados, delta `SHA..HEAD`) e revisão final (candidato/PR/base); helper que grava o relatório do subagente; `review-final --native-result` monta o JSON a partir do texto e do git real | golden tests; uma revisão real |
| **F4** | Limite/cota viram espera: assinaturas do limite de 5 h do Claude e de `RESOURCE_EXHAUSTED` do `agy` → `waiting` com horário de reset e retomada automática. Guarda preventiva de cota do Gemini fora (decisão do autor) | testes com saídas reais |
| **F5** | Override de modelo por papel só no run, validado pelo runner, gravado no perfil (sem run "sem perfil") | testes de `init`/`validate_profile` |
| **F7** | `/skipper doctor` interativo (§14.4) | testes por cenário (repo novo, adaptador válido, inválido, parcial) |
| **F8** | README, `install.sh`, `AGENTS.md` e §14 atualizados | doctor verde no próprio Achei |

Cada fase: branch + worktree, suíte completa, PR com a tabela de paridade, merge só com OK do autor.

Todas as fases F1–F8 foram entregues e mescladas (PRs #31, #33, #34, #35, #36, #37, #38 e o PR da
F8); o backlog vigente é o §14.2.

### 14.4 Especificação do `/skipper doctor`

Invocado pelo autor em qualquer repositório (`/skipper doctor`, `$skipper doctor`, `@skipper doctor`).
Diagnostica primeiro, propõe o detectável e **só pergunta o que não dá para deduzir**, uma pergunta
por vez, cada uma com recomendação.

1. **Ambiente (sem perguntas):** `git`, `gh` (login), CLIs dos runners (`opencode`, `codex`, `dsh`,
   `agy`, `muse`, `claude`) com `probe` dos instalados; skill e agentes globais instalados e na versão
   do repo; hook `Stop`/retomada do harness; Telegram (se configurado); espaço em disco;
   `origin/HEAD` e branch principal.
2. **Detecção:** stack (iOS, Android, web, mista); fonte da fila (`STORIES.md`, `BUG_REPORTS.md`,
   diretório de backlog, plano) e parser; comandos de verificação; documentos canônicos (spec,
   guardrails, guia de dev, regra de divergência); CI; fluxo de git documentado no repo.
3. **Perguntas (só o que faltar):** (1) fila — arquivo/formato e estratégia `on_done`;
   (2) plataformas e se há entrega `android_candidate`; (3) comandos de teste por nível (rápido,
   completo, gate); (4) documentos que o agente deve ler e regra de divergência; (5) entrega — merge
   automático, QA do autor ou merge só com OK; (6) perfil por papel — tabela global ou override,
   fallback do implementador; (7) rótulos que marcam unidade complexa/risco; (8) trailer de commit
   (com `{model}`); (9) notificações (Telegram sim/não, chat); (10) caminhos de worktrees e de estado
   (padrão sugerido).
4. **Saída:** mostra o `.skipper.toml` proposto (diff se já existir); com OK, grava em branch +
   worktree do próprio repo, valida (`sk_config.py`, fila resolvida, dry-run do pré-voo) e abre PR —
   merge só com OK do autor; lista o que falta no ambiente com comandos de caminho absoluto.
5. **Reexecução:** repo já configurado → só revalida e pergunta o que mudou ou está inválido; nunca o
   questionário inteiro. A tabela de agentes e o tipo de code review com as opções aparecem sempre, sem pergunta (D23).

