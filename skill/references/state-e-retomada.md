# Estado, log, retomada e notificações

Variáveis dos comandos: `S="$SKIPPER_DIR/scripts"` (ver `../SKILL.md` §0).

O run é **stateless no agente e stateful no disco**: `state.json` + `RUN_LOG.md` +
`CONTEXTO.md` dentro do `RUN_DIR` precisam bastar para retomar mesmo se o harness
inteiro cair. O orquestrador é o **único escritor normal** do estado; os helpers
(`sk_state.py`, `sk_unit.py`, `sk_done.py`) concentram as transições e as proteções. O
watchdog do OpenCode e o `claim` de cron/heartbeat só gravam a própria tentativa/desistência
da retomada sob lock; o guard (`sk_quota.py`) mantém apenas a avaliação de cota sob o lock
compartilhado. As chaves/estados de cada mecanismo por harness (cron, heartbeat, watchdog,
sentinela) ficam na referência S6d.

## Layout do run

```
<RUN_DIR>/
├── state.json                 # máquina (fonte da retomada)
├── RUN_LOG.md                 # humano, append-only
├── CONTEXTO.md                # o que a próxima unidade precisa saber
├── briefing.md                # briefing por unidade escrito no pré-voo
├── brief-<unidade>.md         # brief do pacote Android (`sk_unit.py artifacts --brief`)
├── report-<unidade>.md        # relatório do implementador (`artifacts --report`)
├── review-<unidade>.md        # última revisão adversarial (`artifacts --review`)
├── report-reviewer-<chave-segura>-c<ciclo>-r<rodada>.md  # relatório versionado do revisor (`review-report`); leitura legada de `report-reviewer-<N>.md`
├── queue-origin-main.json     # cópia recomendada do envelope resolvido (orquestrador)
├── watchdog.log               # saída do watchdog (OpenCode)
├── watchdog.lock/             # lock do watchdog (mkdir atômico; pid dentro)
├── sentinel.log               # sentinela externa (Claude Code)
├── sentinel.lock/             # lock da sentinela
├── notify.log                 # auditoria dos envios de notificação (ok/falha por canal)
├── notify-ledger.jsonl        # ledger de notificações por transição
├── runtime/                   # cópia estável dos scripts (criada no `arm`)
├── external-agents/           # registros de sessão dos agentes externos (runners)
├── evidence/                  # eventos/resultados dos runners e provas
│   ├── tests/                 # <sha>-<kind>.json + .log (sk_tests.py)
│   ├── test-gate-<cand>-<n>.log     # prova do gate do candidato Android
│   ├── final-<review-id>.json       # resultado imutável da revisão final nativa
│   └── integration-<cand>-<n>-<sufixo>.log
├── metrics/                   # <ID>.json por unidade (`sk_metrics.py collect --write`; schema anterior é recalculado na hora pelo `report`, sem regravar)
├── quota-samples/             # última leitura capturada por provedor (validade 5 min)
└── pr-<unidade>.md            # corpo de PR montado pelo orquestrador
```

`<run-id>` é gerado pelo `init`: `AAAAMMDD-HHMMSS-<slug-do-escopo>` (sufixo `-2..-10` em
colisão sem `--run-id`). Os nomes `brief-*`, `report-*`, `review-*` usam o ID da unidade
em minúsculas (`us-nnn`/`bug-nnn`). Artefatos dos runners vivem em
`evidence/`/`external-agents/` (detalhes de nomes por runner na S6d).

## state.json — schema

```jsonc
{
  "schema": 1,
  "run_id": "<run-id>",
  "created_at": "<ISO-8601 local>",
  "updated_at": "<ISO-8601 local>",
  "last_heartbeat": "<ISO-8601 local>",
  "last_heartbeat_epoch": 1790000000,
  "status": "running",                 // running|waiting_user|error|completed|aborted
  "waiting": null,                     // waiting_user:
                                       // {reason, questions:[...], checklist:[...], since}
                                       // espera automática por limite (status running):
                                       // {reason: quota_wait|rate_limit, kind, provider, unit, role,
                                       //  reset_at, reset_at_epoch, session?, evidence?,
                                       //  max_wait_hours, exceeded_cap, questions, checklist, since}
  "project": {"id": "...", "name": "...", "main_branch": "main"}, // main_branch do adaptador (default main): base de fetch/sync/PR/merge/pós-merge
  "scope": {
    "input": "<como o autor pediu>",
    "kind": "phase|range|single|bugs",
    "us_ids": ["<ID>", "..."]          // IDs das unidades na ordem da fila
  },
  "constraints": [],                   // restrições literais do autor para o run
  "decisions": [],                     // [{unit, question, answer, canonical}]
  "repo": {
    "canonical_dir": "<checkout principal>",
    "worktrees_base": "<raiz>/<run-id>", // --worktrees-base > paths.worktree_root > fórmula padrão
    "origin_main_at_start": "<sha>"
  },
  "orchestrator": {                    // D6: sempre a sessão que invocou; a tabela só recomenda
    "harness": "opencode|claude|codex|dsh|muse|antigravity",
    "session_id": "<sessão>",
    "model": "<modelo real>",
    "effort": "<esforço real>",         // gravado pelo init --effort e por `sk_state.py orchestrator`
    "cwd": "<diretório>"
  },
  "author_confirmation": {"answer": "<resposta literal do autor ao pré-voo>", "at": "<data>"},
                                       // obrigatório no init (--author-confirmation); run legado pode não ter
  "profile": {                         // JSON de `sk_profiles.py resolve` (pode ser null em run legado)
    "harness": "...", "source": "...", "table_version": 1, "table_digest": "<sha256>",
    "roles": {
      "orchestrator": {"model": "...", "effort": "..."}, // recomendado da tabela (não o efetivo)
      "implementer": {"model": "...", "effort": "...", "runner": "opencode|codex|claude|muse|antigravity|dsh"?},
      "reviewer": {...}, "arbiter": {...}, // override pontual do run: override: true, override_reason, family?: "unknown:<prefixo>"
      "implementer_fallback": {...},   // só no nível normal, se o perfil tiver
      "orchestrator_risk": {...},      // papéis do nível complexo (sufixo _risk)
      "implementer_risk": {...}, "reviewer_risk": {...}, "arbiter_risk": {...}
    },
    "orchestrator_scope": "run"         // opcional: orquestrador único do run
  },
  "queue_source": null | {
    "parser": "stories_md|backlog_dir|cc_plan|plan_table",
    "source_sha": "<sha do ref da fila>",
    "ordering": {"policy": "...", "digest": "<sha256>", "priority_ids": [...]}
  },
  "queue": [ /* item por unidade; abaixo */ ],
  "current_us": null,                  // ID da unidade ativa (ou null)
  "last_error": null,
  "error": null,                       // quando status=error:
                                       // {step, message, unit, evidence, at}
  "questions": [],                     // D7: perguntas dedicadas [{question_id, reason: review_extra,
                                       //   unit, review_key, cycle, round, question, status: waiting|answered,
                                       //   asked_at, answered_at, answer, answer_file, step?}]
  "reviews": {},                       // orçamento/rodadas por unidade ou "<ID>#<etapa>":
                                       // {unit, key, cycles:[{cycle, opened_at, legacy_rounds,
                                       //   rounds:[{round, status: reserved|bound|completed|cancelled,
                                       //     reserved_at, reviewer_id, bound_at, report, report_sha256,
                                       //     result: approved|changes, launched_at, launch_pid,
                                       //     launch_runner, extra_author, author_approval,
                                       //     head_sha, audit_mode: full|narrow, short_circuit,
                                       //     findings_structured:[{id, severity, file, line, tags, parent,
                                       //       out_of_scope, structural_signal?, why_patch_fails?, alternative?}],
                                       //     triage:{round, triaged_at, findings:[{id, reported_severity,
                                       //       severity, ref, verdict: aceito|rejeitado, motivo, tags, arbiter?}]},
                                       //     released_by_local?, forced_audit_mode?, released_by_convergence?,
                                       //     convergence_ticket_id?, ...}],
                                       //   breakers:[{id, round, signals:[B1..B4], head_sha, opened_at,
                                       //     verdict: LOCAL|ESTRUTURAL|AUTOR|null, closed_by, closed_at,
                                       //     r1_local_exempt?, head_drifted?, diagnosis?, finding_ids?}],
                                       //   convergence_tickets:[{ticket_id, round, next_round, head_sha,
                                       //     converge, reasons, checks:{C1,C2,C3}, counts:{blockers,majors,new,minors},
                                       //     reference?, scope_transition, naive_would_open_b4, informatives}],
                                       //   local_grants:[{round, breaker_id, granted_by, granted_at, used}],
                                       //   structural_rejections?, structural_diagnoses?,
                                       //   convergence_warnings?, shadow_breakers?, shadow_decisions?,
                                       //   diagnosis, fingerprint}], diagnoses:[...]}
                                       // queue[i].findings é projetado por review-triage nos modos shadow/convergence
                                       // (push/set direto recusado como protected_evidence).
  "resume_history": [],                // [{at, from_status, answer, answer_file, error, waiting,
                                       //   diagnosis?, fingerprint?, review_cycle?}]
  "watchdog": {"last_resume_at": null, "resumes": 0},
  "recovery": null | {                 // armado por `sk_state.py arm`
    "mode": "cron|heartbeat|manual",
    "cron_id" | "automation_id": "...",
    "session": "...",
    "armed_at": "<ISO>",
    "attempts": 0, "last_attempt_epoch": null, "heartbeat_seen": <epoch>,
    "poll_seconds": 1800 | 3600, "stall_seconds": 120, "cooldown_seconds": 300,
    "max_attempts": 3,
    "heartbeat_cron": "<cron de 5 campos>", "timezone": "<IANA>", // opcionais do arm
    "quota_hook": "<ticket>", "quota_pause": {...}, "restore_pending": {...}, // cota (cotas-e-pausa.md)
    "quota_resume_seen": <epoch>, "disarmed_reason": "..."
  },
  "quota": {                           // ver cotas-e-pausa.md
    "paused": false, "blocked": [], "warnings": [], "checked_at": null,
    "resumed_at": null, "action": "...", "reason": "...", "sources": [],
    "wait": {...}, "heartbeat_schedule": {...}, "dsh_pause": {...} // quando aplicável
  },
  "quota_override": null | {           // liberação pontual explícita do autor
    "provider": "codex|claude|opencode|muse", "granted_at": <epoch>,
    "expires_at": <epoch>, "reason": "<literal>"
  }
}
```

### Item de `queue[i]`

Campos gravados por `init` a partir do envelope (ou do formato antigo de fila):

```jsonc
{
  "id": "US-NNN | BUG-NNN | <ID do parser>",
  "title": "...",
  "phase": "...",                      // extra.phase / epic / milestone
  "kind": "story|task|bug|spike|epic",
  "path": "<source_path da unidade>",
  "ready": true, "runnable": true,     // runnable=false em item de backlog não pronto
  "platform": "ios|android",           // normalizado; vazio quando o parser não define
  "foundation": false,                 // [fundação] (Android)
  "opus_marker": false,                // [Opus] no texto/bloco (Android sobe os dois papéis de risco)
  "risk": "normal|alto",               // "alto" = envelope risk.level "complexo"/marcador
  "risk_source": "parser|pre_voo|override",
  "risk_reasons": [],
  "status": "pending|partial|in_progress|review|fixing|verifying|implemented|
             qa_queued|awaiting_user_qa|merged_pending_validation|merged|skipped",
  "open_criteria": 0,
  "opus": false,                       // [Opus] de fase/spec quando o parser expõe
  "depends_on": [], "decision_gates": [], "external_dependencies": [],
  "definition_digest": "<sha256>",
  "pr": null,                          // {number, url, state, merged_at}
  "worktree": null, "branch": null, "base_main": null,
  "brief_path": null, "report_path": null, "review_path": null,
  "agents": [],                        // [{role, runner, session, model, effort, mission,
                                       //   started_at, ended_at, result_file, call?, verified?, ...}]
  "rounds": {"review": 0, "fix": 0},   // contador legado/apresentação; revisão regular nova vive em state.reviews; métricas derivam rodadas concluídas de state.reviews/delivery (runbook §6.7)
  "user_test": null,                   // {needed, checklist:[{item, how}], awaiting, id?, approved?, ...}
  "design_review": null,               // projeção do gate de desenho Android (fonte: delivery)
  "notes": ""
}
```

Campos adicionados durante o fluxo (não escreva à mão os protegidos):

- `delivery_profile` — perfil de entrega escolhido/gravado no `open` (`standard` ou
  `android_candidate`); é relido nas operações seguintes mesmo que o adaptador mude.
- `delivery` — máquina de entrega Android (versão 1; fonte dos gates; `candidate`,
  `reviews`, `active_review_id`, `design_requests`, `qa_requests`, `qa_required`, `merge`,
  `test_gate`, `test_gate_required`, `integration`, `integration_history`,
  `correction_round`, `invalidated_reason`…). `queue.status`/`design_review`/`user_test`
  são **projeções** dessa máquina. Nunca grave/edite `delivery` com `sk_state.py set/push`:
  use `sk_unit.py` (`references/entrega.md`).
- `pending_ci` — `{pr, head, since}` quando `merge`/`reconcile` registra pendência de
  CI/merge do perfil (código de saída 3); limpo ao concluir/falhar.
- `test_gate`/`test_gate_required` — no Android vivem em `delivery`; o PR criado pelo
  fluxo atual marca `test_gate_required` e o merge exige prova `test_gate` verde no
  candidato.
- `documentation_synced`, `documentation_sync`, `delivery_evidence`, `completion_notified`
  — estratégia `post_merge_docs_branch`: a unidade só fica `merged` (e notifica
  `unit_done`) depois de `documentation_synced = true`; `needs_review`/`pending`/`failed`
  ficam em `documentation_sync` mantendo `implemented`.
- `qa_green_head` — iOS: SHA do commit de "verde" do autor (retomada de `qa-green` após
  queda antes do merge); protegido contra `set`/`push`.
- `execution_plan` — plano opcional de etapas de bug (`references/bugs-em-etapas.md`):
  `{current_step, steps:[{id, title, briefing, status, entry_sha, exit_sha, agents,
  findings, rounds:{review,fix}, evidence, handoff, author_approval?,
  pending_author_approval?}]}`.
- `findings` — lista de triagem registrada pelo orquestrador. No modo `budget`, com
  `sk_state.py push --run "$RUN_DIR" queue.<i>.findings '<json>'` (entrada recomendada:
  `{round, severity, ref, verdict: aceito|rejeitado, motivo, arbiter?}`). O `init` não
  cria o campo; o primeiro `push` cria a lista. Nos modos `shadow`/`convergence`, use
  `sk_state.py review-triage --run "$RUN_DIR" --unit <ID> --round <N> --findings-file
  <json>` (protegido; projeta os mesmos campos com `reported_severity`, `id`, `tags`,
  `parent` e `cycle`); `push`/`set` direto em `queue.*.findings` é recusado. O `init` não
  cria o campo. `sk_metrics.py`: lê severidade/veredito.

Campos **protegidos** (recusados por `set`/`push`): `status` saindo de
`waiting_user`/`error` (só `resume`), gravar `status = error` (só `fail`/review-limit),
`reviews`, `resume_history`, `error`, `questions`, `queue.*.findings` e
`queue.*.execution_plan.steps.*.findings` (modos `shadow`/`convergence`; use
`review-triage`), `queue.*.rounds` e `queue.*.execution_plan.steps.*.rounds` (e subchaves),
e no Android `delivery`, `design_review`, `qa_green_head`, projeções de status/PR de
candidato existente e respostas de `user_test` (só `needed`/`checklist` antes do candidato). `set`/`push`
também validam coerência de projeção/etapas pendentes antes de salvar. Use os comandos
próprios (`review-*`, `step`, `sk_unit.py`, `sk_done.py`).

## RUN_LOG.md (append-only)

O `init` cria o cabeçalho com created/escopo/kind/canonical/base de worktrees/harness/
sessão/modelo e a primeira linha. Cada entrada é uma linha:

```
- [HH:MM:SS] [tag] texto
```

Grave com `sk_state.py log --run "$RUN_DIR" --tag <tag> "<texto>"` (o `sk_state.py`, que
usa `[HH:MM:SS]` e tags como `init`, `scope`, `us-nnn`, `coder`, `review`, `fix`, `verify`,
`docs`, `pr`, `merge`, `qa`, `wait`, `resume`, `done`, `error`, `quota`, `limit`, `watchdog`,
`sentinel`; `sk_unit.py` — grava com tag = ID da unidade e prefixo do subcomando). Cada
entrada deve responder "em que ponto estamos e o que vem agora". Ao concluir o run, o
log termina com a seção `## Relatório final` (template §6) e a mensagem explícita de que
a skill está livre para um novo run.

## CONTEXTO.md

Criado no `init` com seções fixas; mantido **só pelo orquestrador**, curto: o que a
próxima unidade precisa saber, não o histórico (esse é o `RUN_LOG.md`).

```markdown
# Contexto acumulado — <run-id>

## Toolchain e orquestração
- <armadilha + como contornar>

## Padrões reaproveitáveis
- <unidade>: <padrão> — <arquivo/símbolo>

## Achados rejeitados (o próximo revisor não reporta)
- <tipo de achado> — <motivo da rejeição>

## Fora do escopo e flakes (vão ao relatório final)
- <unidade>: <achado/flake> — <evidência> — <ocorrências>

## Por unidade
- <ID> — PR #<n> (<estado>) — <1–2 linhas: o que mudou, desvio do briefing, revisão>
```

Ao montar prompts de implementador/revisor, cole as seções 1–3 inteiras e, das demais,
o trecho que toca os arquivos/subsistemas da unidade. Atualize ao fechar cada unidade;
na retomada, leia-o junto com o estado.

## Heartbeat e `beat`

`sk_state.py beat --run "$RUN_DIR"` grava `last_heartbeat`/`last_heartbeat_epoch` sob
lock. Faça beat ao iniciar/encerrar todo passo e obrigatoriamente antes de operação longa
(suíte, subagente, merge, push). `sk_unit.py` — já faz beat ao final de seus comandos e
antes de comandos longos. `claim`/watchdog usam o heartbeat para distinguir progresso de
estagnação (ver abaixo).

## Protocolo `waiting_user`

Ao parar para falar com o autor:

1. Interrompa os trabalhos dependentes, **sem deixar trabalho sem commit/push**.
2. Grave o objeto `waiting` **antes** do status (para a notificação `needs_user` já conter
   as perguntas/checklist), e então o status:

   ```bash
   python3 "$S/sk_state.py" log --run "$RUN_DIR" --tag wait "<pergunta/checklist>"
   python3 "$S/sk_state.py" set --run "$RUN_DIR" waiting \
     '{"reason":"question","questions":["<pergunta objetiva>"],"checklist":[],"since":"<ISO>"}'
   python3 "$S/sk_state.py" set --run "$RUN_DIR" status waiting_user
   ```

   Razões convencionais (texto livre, o script não valida): `question` (dúvida/caso de
   borda/decisão), `user_qa` (QA do autor preparada), `asset_pending` (asset/áudio real
   pendente), `preexisting_branch` (branch/PR já existente para a unidade),
   `preexisting_failure` (falha determinística na main fora do escopo), `resume_confirm`
   (confirmação da invocação manual de `continuar`, D5; gravada por `confirm-resume`),
   `review_extra` (pergunta dedicada para aprovar rodada extra/3ª/extensão, D7; gravada por
   `ask-extra-round` com `question_id` em `waiting`), `quota_wait`/`rate_limit` (pergunta ao
   autor quando o reset de um limite excede o teto automático; gravada por `wait-limit`),
   `structural` (disjuntor aberto / veredito `ESTRUTURAL`/`AUTOR` / segundo disjuntor /
   `HEAD` andado com disjuntor aberto; tem `options` com as 4 opções fechadas,
   `breaker_id`, `unit`/`cycle` e `diagnosis?`), `other`. Limite de rodadas de revisão
   **não** é `waiting_user`: é `error` com `step = review_limit`. A espera automática por
   limite dentro do teto mantém
   `status: running` e usa `waiting` com `reason: quota_wait`/`rate_limit` (abaixo).
3. A transição `running → waiting_user` dispara a notificação `needs_user` automaticamente
   (ledger abaixo) com `reason`, perguntas e checklist. Responda ao autor com perguntas
   objetivas (com alternativas quando houver) e/ou checklist do que testar (item + como +
   onde). No harness, desligue/pause o agendador da retomada conforme a referência S6d;
   pausa expressa do autor é `sk_state.py disarm --run "$RUN_DIR" --reason "<pedido>"`.
   **Encerre o turno.**
4. Ao retomar: grave a resposta do autor em arquivo e:

   ```bash
   python3 "$S/sk_state.py" resume --run "$RUN_DIR" --answer-file "$RUN_DIR/resposta.txt"
   ```

   O arquivo precisa existir e ter texto não vazio (vazio mantém a espera, sai != 0, não
   grava histórico). `resume` só vale para `waiting_user`/`error`; registra
   `resume_history` (`at`, `from_status`, `answer`, `answer_file`, `error`, `waiting`; em
   `review_extra` também `question_id`/`question_reason`), volta a `status: running`,
   limpa `waiting`/`error`, atualiza heartbeat e zera `attempts`/`last_attempt_epoch` da
   recuperação. Se a espera for `reason: review_extra`, `resume` marca a pergunta
   correspondente em `state.questions` como `answered`, guarda `answer`/`answer_file`/
   `answered_at` e o `question_id`; resposta de `resume_confirm` (ou "continue"/"pode
   seguir") **nunca** vira aprovação de rodada extra. `set`/`push` não forjam
   `questions` (protegido). Em `waiting_user` com `reason: structural`, o arquivo de
   resposta traz decisão explícita `LOCAL | ESTRUTURAL | ABORT`: `LOCAL` fecha o disjuntor
   pelo autor e concede +1 rodada completa; `ESTRUTURAL` exige `--diagnosis-file` (abre novo
   ciclo e valida `return_point` ancestral do `HEAD` e posterior à base quando informado);
   `ABORT` grava `status: aborted` e fecha o disjuntor pelo autor. Em seguida registre a resposta no
   `RUN_LOG.md`; decisões de produto/processo viram documentação canônica
   (`runbook-execucao.md` §6); rearme a retomada (S6d) e continue do ponto exato.
   `set`/`push` **não** tiram o run de `waiting_user`/`error`.

## Orquestrador efetivo (D6) e pergunta dedicada de rodada extra (D7)

- **D6 — orquestrador = sessão que invocou.** A tabela (`profiles/agents.toml`, `sk_profiles.py
  show`/`check-orchestrator`) traz o orquestrador **recomendado**; o efetivo é sempre a sessão
  atual, detectado pela referência do harness (S6d) em toda invocação manual. No run novo,
  `sk_state.py init` exige `--effort` (além de `--model`/`--orchestrator-session`) e grava
  `state.orchestrator`. Em `continuar`, detecte de novo e rode:

  ```bash
  python3 "$S/sk_state.py" orchestrator --run "$RUN_DIR" --harness "<H>" \
    --session "<S>" --model "<M>" --effort "<E>"
  ```

  O comando regrava `state.orchestrator` (com `effort`, preservando `cwd`/extras) e loga a
  troca (de → para). Nada no motor, relatório ou métricas (`sk_metrics.py`) lê o orquestrador
  de outro lugar; runs antigos sem `effort` continuam legíveis (só a ação nova o exige).
  Restrições do run nunca citam o orquestrador.
- **D7 — rodada extra só por pergunta dedicada.** `sk_state.py ask-extra-round --run "$RUN_DIR"
  --unit <ID> --round <N> [--step <ETAPA>] [--question "<texto>"]` cria em `state.questions` uma
  pergunta `reason: review_extra` (status `waiting`, com `question_id`, `unit`/`review_key`,
  `cycle` e `round`; o `cycle` é o atual de `state.reviews`, ou `--cycle N` explícito) e grava
  `waiting` (`reason: review_extra`) + `status: waiting_user`; para etapa de bug use `--unit
  <BUG-NNN> --step <E1>` ou `--unit <BUG-NNN>#E1`. A resposta do autor volta pelo `resume
  --answer-file` normal, que guarda `answer` e `question_id`. `review-begin --author-approved`,
  `review-final --start --author-approved` (rodada ≥3 e rodadas de extensão) e `step
  --author-approved` exigem que exista essa pergunta respondida para aquela
  unidade/rodada/ciclo e que o texto de `--author-approved` seja igual à resposta gravada;
  aprovação de um ciclo não vale no ciclo seguinte;
  sem isso recusam (`review_approval_required`, sem gravar `error`). `continue`/`pode
  seguir` e qualquer resposta de `resume_confirm` nunca valem (o texto também é recusado se
  for retomada genérica). A pergunta respondida e seu `question_id` ficam no registro da
  rodada (`author_approval_question_id`/`question_id`) e no `resume_history`.

## Estado `error`

`error` é falha operacional/gate que não é pergunta ao autor:

```bash
python3 "$S/sk_state.py" fail --run "$RUN_DIR" --step "<etapa>" --message "<texto>" \
  [--unit "<ID>"] [--evidence '<texto ou JSON>']
```

Grava `status: error`, `error: {step, message, unit, evidence, at}` (JSON em
`--evidence` é parseado; texto fica como texto), limpa `waiting`, registra no log e
dispara a notificação `error` pela transição. `error` conta como run ativo em
`sk_state.py find` (`ACTIVE_STATUSES = running, waiting_user, error`); sentinela,
watchdog e `claim` param sem retomar enquanto o status não for `running`. Entrar em
`error` por `set` é recusado; sai-se só por `resume`.

Origens de `error`:
- `fail` pelo orquestrador (erro de gate/ambiente/ferramenta);
- orçamento de revisão esgotado em `review-begin`/`step` (o `sk_state.py` — grava
  `error` com `step = "review_limit"` e a unidade/chave em `error.unit`);
- `claim` após `max_attempts` (3) tentativas de retomada sem heartbeat novo grava
  `error` com `step = "watchdog_timeout"`.

Retomada de `error` também é explícita com `resume --answer-file <arquivo não vazio>`.
Se `error.step == "review_limit"`, exige **também** `--diagnosis-file <JSON>`:

```json
{"unit": "<ID ou ID#ETAPA>", "cause": "...", "corrective_action": "...", "evidence": "<texto, lista ou objeto não vazio>"}
```

- `unit` deve ser a chave em erro (`<ID>` ou `<ID>#<etapa>`); `cause`,
  `corrective_action` e `unit` são textos não vazios; `evidence` aceita texto não vazio,
  lista não vazia ou objeto não vazio — booleano, número, `null` e contêiner vazio são
  recusados.
- O objeto inteiro normalizado (inclusive chaves extras) entra no fingerprint SHA-256;
  fingerprint repetido na mesma chave é recusado (`diagnosis_repeated`). O `resume` abre
  um **novo ciclo** de revisão para a chave (`cycles` com `diagnosis`, `fingerprint`,
  orçamento novo) e registra `resume_history` com o diagnóstico. Não use `resume` para
  aumentar orçamento de uma mesma rodada: o diagnóstico descreve a causa e a ação
  corretiva para o próximo ciclo. Em unidade Android, a rodada de extensão aberta pelo
  diagnóstico (`delivery.correction_extensions`, ex.: rodada 4) continua exigindo a
  pergunta dedicada `review_extra` daquela rodada respondida via `resume` (D7) antes de
  `review-final --start --correction-round 4 --author-approved "<resposta>"`.

## Espera por limite/cota (`wait-limit`)

Limite/cota que estoura no meio de um passo não vira `error` nem `waiting_user` automático: o
runner (ou o orquestrador, ao classificar a assinatura de um subagente nativo com
`sk_quota.py classify`) chama:

```bash
python3 "$S/sk_state.py" wait-limit --run "$RUN_DIR" --unit <ID> --role <papel> \
  --provider <provedor> --reset-at <ISO com timezone> [--kind quota|rate_limit] \
  [--evidence <arquivo|texto>] [--session <sessão>] [--max-wait-hours 24]
```

O comando só aceita run `running`, valida `--unit`/`--role`/`--provider` não vazios e
`--reset-at` ISO-8601 com offset/`Z` (entrada inválida sai `2` sem alterar o estado), lê
`--evidence` como arquivo (JSON é parseado; texto fica como texto) ou texto/JSON inline e
grava `state.waiting` com `reason: quota_wait` (kind `quota`) ou `rate_limit` (kind
`rate_limit`), `kind`, `provider`, `unit`, `role`, `reset_at`, `reset_at_epoch`, `since`,
`max_wait_hours`, `exceeded_cap`, `questions`, `checklist`, `session` (explícita em `--session`
ou inferida dos campos `session`/`sessionId`/`session_id`/`conversation_id` da evidência) e
`evidence`/`evidence_file`. Sem `--kind`, infere da evidência (`limit.kind` ou classificador) e
cai em `quota` para `antigravity` e `rate_limit` nos demais. O log ganha a tag `limit`.

- **Dentro do teto (`reset_at - agora <= --max-wait-hours`, padrão 24 h):** `status` continua
  `running`, pode haver `waiting` preenchido mesmo fora de `waiting_user`, o perfil/modelo e os
  demais campos confirmados não mudam, nenhuma pergunta é feita ao autor e a espera não consome
  tentativa. `claim` antes do reset devolve `{"action":"skip","reason":"limit",...}` sem
  consultar cota; no reset (ou depois), após o guard de cota liberar, limpa `waiting` e devolve
  `{"action":"continue","attempt":n,"limit":{...},"quota":...}` para relançar o mesmo passo
  (mesmo `unit`/`role`/modelo do perfil; `limit.session` indica a sessão do implementador a
  retomar conforme o runner). `--quota-only` devolve `continue` com `limit` sem consumir a
  espera. `waiting` com reset inválido em `claim` sai `stop`/`invalid_limit` (fail closed).
- **Acima do teto:** vira pergunta ao autor: `status: waiting_user` (dispara `needs_user`),
  `waiting.reason` `quota_wait`/`rate_limit` com `exceeded_cap: true` e uma pergunta objetiva em
  `questions`. O autor responde por `resume --answer-file` normal; `resume` registra o
  `waiting` no `resume_history`, limpa `waiting` e volta a `running`. D5 continua valendo para
  invocação manual e D7 não é afetada (a resposta não vira aprovação de rodada extra).
- O watchdog do OpenCode não injeta retomada enquanto `waiting.reset_at_epoch` está no futuro e,
  ao retomar depois do reset, consome a espera expirada (`waiting` vira `null`); a sentinela
  externa trata a espera como legítima e alerta `limit_wake_missed` se o reset vencer sem sinal
  de vida. `sk_state.py status` exibe `Espera por limite (<reason>): <provider> (<kind>);
  retomada prevista para <reset_at> — <unit>/<role>`; em `waiting_user`, mostra também a
  pergunta.

## Plano de etapas de bug no estado

`queue[i].execution_plan` só existe quando o autor opta por etapas
(`references/bugs-em-etapas.md`). Registro e checkpoints usam
`sk_state.py steps-plan` e `sk_state.py step`; `set`/`push` não editam checkpoints nem
contadores. A fonte da verdade da retomada é o checkpoint no `state.json` — nunca o
último texto do chat. Runs sem `execution_plan` seguem o pipeline normal.

## `arm`, `claim` e retomada automática (estado)

- A retomada **automática** (`claim` de cron/heartbeat e watchdog) não usa
  `confirm-resume` (D5), não pergunta e **não altera nada confirmado** (orquestrador,
  perfil, decisões, restrições); qualquer mudança confirmada que apareça vira
  `waiting_user`. `confirm-resume` manual deixa `status: waiting_user` (`resume_confirm`),
  então `claim` devolve `stop` com o status e não retoma até o OK via `resume`.
- `sk_state.py arm --run "$RUN_DIR" (--cron-id <id> | --automation-id <id>) --session
  <sessão> [--heartbeat-cron "<5 campos>"] [--timezone "<IANA>"]` só aceita run
  `running`; valida `--cron-id` para harness `claude`/`muse`, `--automation-id` para
  `codex`/`dsh` e exatamente um dos dois (`--cron-id` com `schedule` ou `--automation-id` com
  heartbeat Paseo) para `antigravity` (no Codex a sessão precisa ser a do orquestrador), valida
  cron de 5
  campos/timezone, copia os scripts para `$RUN_DIR/runtime/` e grava `recovery`
  (`mode: cron|heartbeat`, id, sessão, `armed_at`/`armed_at_epoch`, attempts 0, defaults
  `poll_seconds=3600` no Codex e `1800` nos demais harnesses aceitos, `stall_seconds=120`, `cooldown_seconds=300`, `max_attempts=3`).
  Devolve `{"action":"armed","runtime":...}`. OpenCode não usa `arm`: usa o watchdog externo
  (`scripts/watchdog.sh`, S6d); Muse usa cron da sessão (`harness-muse.md`).
- `sk_state.py claim --run "$RUN_DIR" (--cron-id <id> | --automation-id <id>)
  [--quota-only]` é o que o cron/heartbeat chama; devolve JSON:
  - `{"action":"stop","reason": "<status>|recovery_disarmed|cron_mismatch|automation_mismatch|resume_limit|invalid_limit"}`;
  - `{"action":"skip","reason": "recent_progress|cooldown|quota|limit|quota_hook|claim_in_progress"}`;
  - `{"action":"continue","attempt": n, ...}` quando pode retomar.
  Regras: só age em `running`; id/modo precisam bater; espera de limite ativa antes do reset →
  `skip limit` sem consultar cota nem consumir tentativa, e no reset → `continue` com o registro
  `limit` (mesmo passo/papel/modelo/sessão; `waiting` é limpo; `--quota-only` devolve o registro
  sem limpar); se heartbeat recente
  (`epoch - last_heartbeat_epoch < stall_seconds=120`) → `skip recent_progress`; se
  tentativa anterior há menos de `cooldown_seconds=300` → `skip cooldown`; pausa de cota
  (`quota.action == wait`) não consome tentativa; depois de `max_attempts` (3) tentativas
  sem heartbeat novo, o próximo `claim` (`attempts >= max_attempts`) grava `error`
  `step=watchdog_timeout` e devolve `stop resume_limit`; tentativa válida incrementa `attempts`, zera watchdog resume e
  grava o log. `--quota-only` consulta cota/limpa pendências de cota sem reservar
  tentativa. O lock de claim impede duas retomadas simultâneas (`claim_in_progress`).
  No modo `cron`, a primeira invocação válida (id/modo baterem, run `running`) grava
  `recovery.first_claim_at`/`first_claim_epoch` e registra no `RUN_LOG.md` a primeira
  execução do cron; o `claim` é quem prova o disparo do cron (o probe de habilidade só
  confirma criação/listagem/remoção).
- `sk_state.py disarm --run "$RUN_DIR" --reason "<texto>"` marca `recovery.mode =
  "manual"` e grava o motivo no log; usa só para pausa expressa do autor. `claim`/cota
  retornam `stop` com `recovery_disarmed`.
- A sentinela externa (`sk_sentinel.py --run "$RUN_DIR" [--poll 300] [--stall 3600]
  [--once] [--dry-run]`) só **observa**: sem modelo e sem rede além de `notify.sh`; nunca
  grava `state.json` (só `sentinel.log` e `sentinel.lock/`); avisa o autor quando não há
  sinal de vida do run por mais de `--stall`, quando um run com `recovery.mode == "cron"`
  passa de 2× a cadência (`2 * poll_seconds`) desde o mais recente entre o `arm` e o
  último sinal de vida, sem primeiro claim e sem agente externo ativo (`cron_missed`,
  degradação para sentinela externa + aviso ao autor), ou quando a espera de
  cota/limite deveria ter acabado e a sessão não acordou (`quota_wake_missed`/
  `limit_wake_missed`); a espera por limite ativa não conta como estagnação; uma notificação
  por episódio, repetida com 2 h e 6 h de estagnação contínua; após 24 h notifica uma última
  vez e sai; sai 0 quando o run deixa de estar `running`. Com cron armado a sentinela
  continua ligada como rede de segurança. Mecanismo de retomada por harness em S6d e
  `harness-muse.md`.
- `sk_wait.py` (referência em `runbook-execucao.md` §3) espera **evento** de processo
  local/Paseo e não grava estado nem faz `beat`. A retomada periódica é uma rede de segurança
  para quedas, com cadência padrão de uma hora no Codex e 30 minutos nos demais harnesses.

## Ledger de notificações

Disparo automático pela transição de estado (`sk_notify_events.emit` é chamado depois de
toda troca de status persistida — inclusive `None → running` no `init` e transições de
unidade feitas por `sk_unit.py`/`sk_done.py`) com deduplicação por ledger:

- Eventos canônicos: `needs_user` (run entrou em `waiting_user`), `error` (run entrou em
  `error`), `unit_done` (unidade entrou em `merged`; com
  `queue.on_done = post_merge_docs_branch` só quando `documentation_synced` vira verdadeiro),
  `user_story_done` (alias de `unit_done` para `kind: story`) e `run_done` (run entrou em
  `completed`). `[notify].events` no adaptador filtra quais eventos notificam; padrão
  todos.
- Arquivo `$RUN_DIR/notify-ledger.jsonl`: uma linha JSON por chave
  `{"key": "<evento>|<unidade|->|<id-da-transição>", "event": "...", "unit": "<ID>|null",
  "transition": "...", "status": "pending"|"confirmed", "attempts": 1, "at": "<ISO>",
  "tag": "...", "message": "..."}` (e `"error"` quando a tentativa falhou). Chave
  confirmada nunca é reenviada. O `stage` grava `pending` com fsync no enfileiramento
  (write-ahead); o envio atualiza a mesma chave sob `<RUN_DIR>/.notify.lock`. O aviso é
  somente leitura do estado: nunca muda `state.json` nem conta como resposta humana.
- Falha de envio fica `pending` e é reenviada na próxima transição (no máximo 5 por
  transição) ou por:

  ```bash
  python3 "$S/sk_notify_events.py" flush --run "$RUN_DIR" [--config <toml>] [--dry-run]
  ```

  `--dry-run` pré-visualiza os pendentes sem chamar o sender nem tocar no ledger.
  `SKIPPER_NOTIFY_DISABLED` e `SKIPPER_NOTIFY_DRY_RUN` nunca confirmam envio (viram
  `pending` com erro explícito). O envio é síncrono e curto (timeout ≤10 s); erro de rede
  não propaga ao comando de estado.
- O envio usa `notify.sh` (formato `[<projeto>] <MOTIVO>: <resumo>`; ver
  `runbook-execucao.md` §11). `notify.log` guarda uma linha por tentativa; `notify.sh`
  resolve projeto/tópico pelo `state.json` do run e pela seção `[notify]` do adaptador.

## Reconciliação de retomada (`continuar`, watchdog, cron ou heartbeat)

Antes de agir, valide o estado contra a realidade — **nunca presuma**. Se `sk_state.py
find` mostrar mais de um ativo em `all_active`, não toque em nenhum: reporte e pare.
Caso contrário:

1. `RUN_DIR` existe; status é `running` (ou `waiting_user`/`error` com resposta real do
   autor pronta para `resume`, ou já retomado). Confira harness/sessão/perfil gravados
   contra a sessão atual conforme a referência do harness (S6d); agentes ainda ativos não
   são duplicados; agente `lost`/`incomplete` exige reconciliar commits e worktree antes de
   relançar (S6d).
2. `CANONICAL`: `git status --short` (esperado vazio; sujo por outro motivo →
   `waiting_user` com o diagnóstico); branch atual (`project.main_branch`, default `main`,
   ou a branch da QA do run); `git fetch origin <main_branch>`.
3. `origin/<main_branch>` avançou? Se a unidade atual está aberta, `sk_unit.py sync-main`
   (e depois gates/publicação conforme o perfil).
4. Unidade atual: worktree existe? branch local/remota registradas? `git log --oneline
   origin/<main_branch>..HEAD`? Se o estado diz `in_progress` mas há commits/testes feitos, siga
   para o passo correspondente (review/verify/entrega); se a worktree sumiu indevidamente,
   reconheça divergência não trivial (abaixo).
5. PR da unidade: `gh pr view <n> --json state,mergedAt,mergeable` (iOS) ou reconcilie
   `delivery` Android/`sk_unit.py reconcile` (o estado de entrega manda; `merged_pending_validation`
   retoma pelo fluxo `integration-*` e bloqueia dependentes). PR já mesclado sem
   identidade/recibo compatíveis não autoriza marcar a entrega nem limpar em silêncio.
6. Critérios: releia a unidade na branch (ou na main, conforme o caso) e confira os `[x]`
   já gravados contra o `state.json`.
7. **Divergência trivial** (estado atrasado em um passo, PR já mesclado que só falta
   limpar) → reconheça, registre no log e siga. **Divergência não trivial** (branch
   movida, commits inesperados, PR divergente, status incoerente, agente duplicado) →
   `waiting_user` (`question`) com o diagnóstico; não "conserte" estado/git por conta
   própria.
8. **Invocação manual (`continuar`) — depois da reconciliação e antes de agir (D6/D5):**
   detecte o modelo/esforço efetivo da sessão pela referência do harness (S6d), chame
   `sk_state.py orchestrator --run "$RUN_DIR" --harness H --session S --model M --effort E`
   (regrava `state.orchestrator` e loga de → para; a tabela só recomenda) e rode
   `sk_state.py confirm-resume --run "$RUN_DIR"`. O comando imprime em texto + JSON a fila
   restante com status de cada unidade, o perfil por papel (papel com override marcado
   `(só neste run)` com o `override_reason`), o orquestrador gravado, as
   decisões e restrições e o próximo passo (checkpoint), grava `waiting`
   (`reason: resume_confirm`) + `status: waiting_user`, dispara `needs_user` e espera o OK
   do autor via `resume --answer-file` normal. Apresente a confirmação e **encerre o
   turno**; só depois do OK retome do checkpoint. O `confirm-resume` também roda o
   self-check do clone do Skipper (`sk_doctor.py self-check`): se o clone estiver atrás de
   `origin/main`, a confirmação inclui `Skipper N commits atrás` e o comando
   `git -C <caminho absoluto do clone> pull --ff-only origin main`; sem rede (ou sem
   `origin/main`), avisa `Skipper não verificado`. O aviso **não bloqueia** e o Skipper
   **nunca** faz `pull` automático. **Nota de paridade (D5):** isto
   **supera** a regra herdada da base `ac-executar-fase` "retomadas não perguntam de novo"
   (confirmação do perfil no início do run, pedido de 2026-10-07). A retomada
   **automática** (`claim` de cron/heartbeat, watchdog) não usa `confirm-resume`, não
   pergunta e não altera nada confirmado; qualquer mudança confirmada vira `waiting_user`.
9. Idempotência: repetir a mesma invocação (`continuar`) não duplica worktree/PR/merge —
   verifique antes de criar/aplicar. Nova chamada com o mesmo escopo de run ativo =
   `continuar`; escopo diferente = recusa + status do ativo; run concluído com o mesmo
   escopo = apenas reporte.

## Comando `status` (e resposta ao autor)

`sk_state.py status --run "$RUN_DIR"` é **somente leitura** (não altera nada, não consulta
rede nem cota) e imprime texto com: `Run <id> — <status> — escopo <input>`; `Progresso:
x/y US concluídas` (conta entregues de verdade, inclusive recibo Android confirmado);
linha de pausa automática de cota com previsão de despertar quando `quota.paused`;
`AVISO de cota: ...` para cada aviso; `Espera por limite (<reason>)` com provedor, kind,
previsão de retomada e unidade/papel quando há `waiting` de limite (em `waiting_user`, indica
que aguarda o autor e lista a pergunta); `Atual: <current_us>`; uma linha por unidade com ID,
status, PR (`(PR #n)` se houver), título e `[android]` quando não for iOS; para Android,
fase de entrega/candidato/head/base/review e pedidos de design/QA (inclusive
`merged_pending_validation` com o merge e a worktree de integração); revisão de desenho
pendente; `Pendências (<reason>)` com `- pergunta:` e `- testar:`; e `Erro (<step>)
[unidade]: mensagem` + `- evidência:` quando `status == error`. Sem run ativo, mostre o
último de `sk_state.py find` (ou "nenhum run ainda").

Na conversa, responda (sem alterar nada) com o run id, escopo, status e fase atual;
progresso `x/y` com estado/PR de cada unidade; **agentes em operação com missão ≤50
caracteres**; e, se houver, perguntas pendentes ou checklist do que o autor precisa
testar — nesse caso aguarde as respostas e retome depois. `status` nunca cria run nem
retoma; `continuar` é que reconcilia e retoma.

## Manutenção do estado pelos helpers

- `sk_state.py get --run "$RUN_DIR" [dot.path]` lê JSON (dot path opcional; sai 1 se o
  caminho não existe); `set --run ... <dot.path> <valor>` grava (valor JSON quando
  parseável, senão texto); `push --run ... <dot.path> <valor>` anexa a uma lista (cria a
  lista se ausente). Toda troca de status feita por `set`/`push` também emite a transição
  (e suas notificações) depois de persistir.
- `sk_state.py status` e `get` são as leituras; `sk_state.py log` só acrescenta linha;
  `beat` só atualiza heartbeat. a rotina interna `die` do `sk_state.py` (estado ilegível/recusa de gravação/uso)
  sai com código 2 e mensagem em stderr; erros de `argparse` também saem 2 sem JSON.
- `sk_review.py` é a biblioteca do orçamento de revisão chamada pelo `sk_state.py`; tem CLI
  própria para `converge --run <RUN_DIR> --unit <ID>` (mesma trava do run; equivalente a
  `sk_state.py converge`); o contrato de `review-begin/bind/complete/cancel`,
  `review-triage`, `converge`, `review-structural-verdict` e `review-structural-block`
  está em `contrato-saida.md` e em `runbook-execucao.md` §4.
