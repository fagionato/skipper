# Doctor e instalação

Referência do doctor (`scripts/sk_doctor.py`) e do instalador (`install.sh`) para o orquestrador e
para quem prepara um repositório novo. O passo a passo resumido fica no `README.md`; aqui está o
contrato de uso e de saída. Use `python3 "$SKIPPER_DIR/scripts/sk_doctor.py"` a partir do checkout
do Skipper.

## `/skipper doctor` interativo

Invocado pelo autor em qualquer repositório (`/skipper doctor`, `$skipper doctor`,
`@skipper doctor`), é um **modo próprio**: o orquestrador conduz o diagnóstico e as perguntas
**na conversa** — os subcomandos do motor são não interativos e nunca perguntam no terminal. O
doctor **nunca cria run** (nem para validar o pré-voo; `apply` só faz dry-run).

Fluxo do agente:

1. `env`: rode `python3 "$SKIPPER_DIR/scripts/sk_doctor.py" env --repo "$CANONICAL" --json`
   (sem `--probe`; probes caros dos runners instalados só quando o autor pedir/confirmar). Mostre
   o que falta no ambiente com os comandos de correção de caminho absoluto (cada item traz `fix`
   com caminho absoluto).
2. `plan`: rode `python3 "$SKIPPER_DIR/scripts/sk_doctor.py" plan --repo "$CANONICAL" --harness <H> --json`
   (`<H>`: `claude`, `codex`, `opencode`, `dsh`, `muse` ou `antigravity`, o da sessão).
   Ele detecta stack/plataformas, fila/parser, comandos de verificação, docs canônicos e regra de
   divergência, CI e fluxo de git, valida o adaptador existente e devolve `questions` só do que
   não é dedutível. Repo já configurado só revalida e lista perguntas do que está inválido ou
   mudou, nunca o questionário inteiro; adaptador válido não devolve pergunta nenhuma.
   **Trailer automático (D26):** quando `commit.trailer_template` fixa o e-mail de um harness (ou o
   antigo `noreply@example.test`) ou um nome de harness antes de `{model}`, o `plan` **não pergunta**:
   devolve a migração em `auto_fixes` (`{id: "commit_trailer", field: "commit.trailer_template",
   current, value, reason}`), com `value` já normalizado para `{model} <{email}>`. O `apply` aplica
   essa migração sozinho quando não há resposta explícita para `commit_trailer`. O e-mail e o modelo
   finais são resolvidos pelo runtime que de fato commita. Migre sem run ativo: a cópia de runtime
   antiga não conhece `{email}`. Comandos de teste não são perguntados: vale o padrão do repositório
   em `[verify]`.
3. Informe, **sem perguntar** (D23), antes de qualquer pergunta:
   - **Tabela de agentes** (`agents.rows`: nível, papel, modelo, esforço, runner e origem; inclui o
     fallback do implementador) e que, se quiser ajuste no padrão, é só pedir ali mesmo. Se
     `agents.errors` não estiver vazio, avise que o override do repo está inválido.
   - **Tipo de code review** (`review_mode`): como vai funcionar o modo em uso, se vem do
     `.skipper.toml` ou do padrão, todas as `options` e que, se quiser mudar, é só pedir.
4. Perguntas: faça **uma pergunta por vez** ao autor, com a `recommendation` do plano e as
   `options` (e `fields`/`field` para dizer o que a resposta preenche no `.skipper.toml`). Só
   pergunte os itens de `questions`; não invente valores não deduzíveis sem confirmar. Não pergunte
   nada sobre `auto_fixes`: a migração do trailer é automática. Sem pergunta, sem `auto_fixes` e
   sem pedido de ajuste, não há `apply` a fazer. Com `auto_fixes`, rode o `apply` com
   `{"schema": 1, "answers": {}}` (ou com as demais respostas) para ver o diff e a validação; o
   pedido de gravação continua sendo só com o OK do autor. Pedido de ajuste de agentes ou de review
   entra nas respostas como `profile` ou `review_mode`.
5. `apply`: monte `ANSWERS.json` (formato abaixo) e rode
   `python3 "$SKIPPER_DIR/scripts/sk_doctor.py" apply --repo "$CANONICAL" --answers "$TMPD/answers.json" --json`
   (ou sem `--json` para ver o TOML final no stdout e o diff/checklist no stderr). Mostre o TOML
   final e o diff contra o `.skipper.toml` existente. Sem `--write` nada é gravado; o `apply`
   valida com `sk_config.py`, resolve a fila com `sk_queue.py`; em seguida faz o dry-run do pré-voo (sem
   criar run).
6. Gravação só com OK do autor: crie branch + worktree no **próprio repositório** a partir da
   branch principal atualizada (fluxo de git do repo; nunca trabalhe na branch principal), rode
   `apply --write --repo <worktree> --answers <arquivo>` (adaptador novo usa
   `O_CREAT|O_EXCL|O_NOFOLLOW`; adaptador existente exige `--replace` e grava por arquivo
   temporário + rename atômico, sempre depois de o diff ter sido exibido), valide com
   `sk_doctor.py check --repo <worktree>`, commite com o trailer do adaptador e abra o PR; merge
   só com OK explícito do autor. Nunca grave sem o diff exibido e o OK.
7. Liste o que falta no ambiente com os comandos de correção de caminho absoluto (itens `fix`
   de `env`/`apply` e `perguntas` de ambiente); não configure outros repositórios (D8).

Respostas (JSON estável):

```json
{
  "schema": 1,
  "answers": {
    "queue": "stories_md:markdown_before_pr",
    "platforms": {"by_platform": {"ios": "standard", "android": "android_candidate"},
                  "android": {"each_sha": ["make test", "make build"]}},
    "verify": {"bootstrap": ["make gen"], "build": "make build",
               "focused": "make test TESTS=\"{tests}\"", "full": "make test-shards"},
    "docs": "detected",
    "delivery": "auto_merge",
    "profile": "global",
    "risk": "parser-markers",
    "commit_trailer": "Co-Authored-By: {model} <{email}>",
    "notifications": "off",
    "paths": "default"
  }
}
```

Cada resposta pode ser o `value` de uma opção ou um objeto com os campos da pergunta; chave de
pergunta desconhecida, opção inválida, `commit_trailer` sem `{model}` ou `--replace` sem `--write`
falham com saída `2` e não gravam nada. Também se aceita o objeto de respostas sem o envelope
(`{"queue": "..."}`) para respostas diretas.

Em `profile`, `runner = ""` remove um runner herdado e deixa o papel nativo do harness. Omitir
`runner` preserva o runner já configurado no adaptador ou, quando não houver, o runner da tabela
global (que pode ser nativo ou externo).

Ids aceitos nas respostas (`profile` e `review_mode` nunca são perguntados, só entram a pedido do autor):

| `id` | Pergunta | Campo principal (`fields`) |
|---|---|---|
| `queue` | fila/arquivo/formato e estratégia `on_done` | `queue.parser` (`queue.parser`, `queue.options`, `queue.on_done`, `queue.ref`; objeto aceita `on_done_sections`/`on_done_edit`) |
| `platforms` | plataformas e entrega `android_candidate` | `delivery.by_platform` (`delivery.by_platform`, `delivery.android`, `queue.options.platforms`, `default_platform`) |
| `verify` | comandos de teste por nível (rápido/completo/gate) | `verify.focused` (`bootstrap`, `build`, `focused`, `full`, `docs_checks`/`gate`, `map`, `full_when`, ...) |
| `docs` | documentos, regra de divergência e guardrails | `docs.canonical` (`docs.*`, `guardrails.source`, `guardrails.reviewer_checks`; a regra de divergência vai em `docs.spec_read_protocol`) |
| `delivery` | merge automático, QA do autor ou merge só com OK | `delivery.auto_merge` (`delivery.auto_merge`, `merge`, `merge_label`, `ci`, `ci_timeout_min`, `review_budget`, `review_extra_with_author`, `review_mode`, `review_hard_cap`, `review_total_cap`) |
| `review_mode` | modo de code review: **review inteligente (`convergence`, padrão)** ou fixo (`budget`) | `delivery.review_mode` (`delivery.review_mode`, `review_budget`, `review_extra_with_author`, `review_hard_cap`, `review_total_cap`; explica os dois modos e recomenda `convergence` em todos os fluxos — unidade regular, Android e bugs em etapas; aceita também o modo opcional `shadow`) |
| `profile` | tabela global ou override por papel; fallback | `agents` (`agents.<harness>.<nível>.<papel>`; `override` aceita objeto `overrides`/`harness`/`fallback`) |
| `risk` | rótulos/estratégia de complexidade/risco | `risk.seed` (`risk.levels`, `risk.seed`, `risk.complexo_when`) |
| `commit_trailer` | trailer de commit (com `{model}` e, por padrão, `{email}`) e idioma | `commit.trailer_template` (`commit.lang`, `commit.trailer_template`) |
| `notifications` | Telegram/notificações e chat/tópico | `notify.events` (`project_label`, `telegram_thread_id`, `events`) |
| `paths` | caminhos de worktrees e estado | `paths.worktree_root` (`paths.state_root`, `paths.worktree_root`, `paths.legacy_state_roots`) |
| `git_flow` | branch principal/padrões de branch (quando `origin/HEAD` ausente, mudou ou `[branches]` inválido) | `project.main_branch` (`project.main_branch`, `branches.*`) |
| `project` | `[project]` ausente/inválido | `project.id` (`project.id`, `project.name`, `project.main_branch`) |

Mapeamentos adicionais: `delivery` `qa`/`ok_only` gravam `delivery.auto_merge = false` (a QA do
autor é preparada no run pelos comandos `qa-prepare`/`qa-green`; `ok_only` só libera com o OK/verde
do autor); `docs` `detected` grava a regra de divergência detectada em `docs.spec_read_protocol`
(ou a informada em `spec_read_protocol`/`divergence_rule`). Escolher `custom` numa pergunta exige
objeto com os campos; string `custom` isolada é erro de entrada (saída `2`).

## Antes do primeiro run de um repositório

1. Gere o adaptador proposto e revise tudo que estiver marcado com `# CONFIRMAR`:

   ```bash
   python3 "$SKIPPER_DIR/scripts/sk_doctor.py" init --repo "$CANONICAL"
   python3 "$SKIPPER_DIR/scripts/sk_doctor.py" init --repo "$CANONICAL" --write
   ```

   `init` detecta Makefile, `package.json`, `pyproject.toml`, XcodeGen (`project.yml`), Gradle e
   Maven; detecta a fila (`STORIES.md` → `stories_md`, `docs/product/backlog/` → `backlog_dir`,
   `docs/execution/` → `cc_plan`), docs canônicos, CI (`.github/workflows`) e `main_branch` por
   `origin/HEAD`. Sem `--write` imprime o TOML em stdout e o checklist em stderr; com `--write`
   recusa sobrescrever um `.skipper.toml` existente (abertura `O_CREAT|O_EXCL|O_NOFOLLOW`). O
   scaffold nunca inventa valor sem marcar `# CONFIRMAR`: só nomes canônicos exatos
   (`AGENTS.md`/`CLAUDE.md`, `SPEC.md`, `ARCHITECTURE.md`/`ARQUITETURA.md`,
   `DEVELOPMENT.md`/`DESENVOLVIMENTO.md`, `QUALITY.md`/`QUALIDADE.md`) dispensam a marca;
   heurísticas por prefixo (inclusive `README.md` como `agent_rules`), `lang = "pt-BR"` e
   `docs.stories` de `cc_plan` ausente ganham `# CONFIRMAR` com o motivo.

2. Valide o adaptador antes do pré-voo:

   ```bash
   python3 "$SKIPPER_DIR/scripts/sk_doctor.py" check --repo "$CANONICAL"
   ```

   Itens do `check`:

   - `adapter`: schema e regras do adaptador via `sk_config.py` (falha fechado em chave inválida).
   - `confirmacoes`: aviso quando ainda há `# CONFIRMAR` no `.skipper.toml`.
   - `paths`: docs declarados (`agent_rules`, `spec`, `stories`, `bugs`, `canonical`, etc.) existem no
     checkout.
   - `queue`: o parser de `queue.parser` resolve a fila no ref congelado de `queue.ref` (default
     `origin/<main_branch>`), com envelope validado por `sk_queue.py`.
   - `verify_commands`: comandos de build/teste/`pr_checks`/Android existem no `PATH` ou como alvo do
     Makefile; caminho relativo ao repo precisa existir.
   - `guardrails`: `guardrails.source` e `guardrails.reviewer_checks` não podem ficar vazios.
   - `verify_map`: avisa (⚠) diretórios de código top-level sem cobertura em `verify.map`.
   - `commit_trailer`: avisa (⚠) quando `commit.trailer_template` fixa o e-mail de um harness (ou
     `noreply@example.test`) em vez de `{email}`, ou o nome de um harness antes de `{model}`; o
     `apply` migra automaticamente para `{model} <{email}>` (D26), sem pergunta.
   - `handoff_golden`: todos os papéis do handoff renderizam pelo montador de handoff com `--repo`
     sem placeholder de configuração faltando.

   Exit `0` quando não há `✗` (ok ou apenas avisos) e `1` com `✗`. Nada em `check` executa build,
   teste, rede ou chama modelo.

3. Confira o ambiente e a instalação global:

   ```bash
   bash "$SKIPPER_DIR/install.sh"
   python3 "$SKIPPER_DIR/scripts/sk_doctor.py" env --repo "$CANONICAL"
   ```

   O `env` confere `git`, symlinks da skill por harness, agentes globais instalados com hash igual ao
   repo, definições locais `<repo>/.opencode/agents/skipper-*` divergentes da global (⚠ — a local
   sombreia a global no runner OpenCode), `gh` autenticado (`gh auth status`), CLIs dos runners
   (`opencode`, `codex`, `dsh`, `agy`, `muse`, `claude` e `paseo`), hook `Stop` do Codex no arquivo do usuário
   `~/.codex/hooks.json` ou `$CODEX_HOME/hooks.json` (caminho absoluto literal do `sk_codex_quota.py`;
   hook só no repo vira aviso com o comando que instala o global), helpers de retomada
   (`harness_resume`), Telegram via `notify.sh --dry-run`, disco (`disk`), `origin/HEAD` e branch
   principal (`project.main_branch` contra `origin/HEAD`) e presença/versão dos leitores de cota por
   provider (`claude`, `codex`, `opencode`, `muse`). Por padrão os probes caros dos runners **não**
   são executados; `env --probe` roda o `probe` de cada CLI de runner instalada (modelos/esforços
   padrão da tabela; cota/limite vira aviso) e o item `muse_probes` aponta `sk_muse_probe.py all`.
   Sem `--repo`, o `env` pula as checagens de repositório (`repo_git`, `origin_head`,
   `main_branch`, agentes locais); o hook do Codex é conferido no arquivo do usuário de qualquer forma.

   **Clone do Skipper (aviso, não bloqueia):**

   ```bash
   python3 "$SKIPPER_DIR/scripts/sk_doctor.py" self-check --json
   ```

   Faz `git fetch` no clone do Skipper (padrão: o checkout que contém o script; `--repo` ou
   `SKIPPER_SELF_CHECK_ROOT` apontam outro clone) e compara `HEAD` com `origin/main`. Saída
   JSON: `{command, schema, root, repo, status: "behind"|"up_to_date"|"unverified",
   warning, behind, ahead, head, origin_main, pull_command, message, detail, ok,
   exit_code: 0}`. Atrás: `Skipper N commits atrás — atualize: git -C <caminho absoluto>
   pull --ff-only origin main`; sem rede/sem `origin/main`: `Skipper não verificado (...)`.
   É só aviso: sai `0` em todos os estados, nunca bloqueia e nunca faz `pull` automático.
   O `confirm-resume` do `continuar` roda o mesmo self-check e inclui o aviso na confirmação.

   **Higiene Git pós-merge (`sweep`):**

   ```bash
   python3 "$SKIPPER_DIR/scripts/sk_doctor.py" sweep --repo "$CANONICAL" --json
   python3 "$SKIPPER_DIR/scripts/sk_doctor.py" sweep --repo "$CANONICAL" --apply --json
   ```

   Varre o repositório direto (independente do `state.json` de um run específico) para
   remover worktrees órfãs (`prunable`), worktrees limpas com proveniência de `open`,
   branches locais (sempre `git branch -d`, ajustando upstream para `origin/<main_branch>`
   antes e restaurando se recusado) e branches remotas confirmadas via `gh` (PR mesclado no
   head exato e base `<main_branch>`, sem PR aberto como head nem como base). Sem `--apply`,
   só planeja (`status: "pending"` ou `"clean"`, ou `"blocked"`/`"busy"` com saída `1` se a
   coleta ou a trava falhar). Perfil `android_candidate`, worktree suja, travada, com HEAD
   solto, sem proveniência, branch em uso, fora do escopo ou sem prova de merge (`--no-ff`)
   ficam preservados; qualquer `state.json` ilegível bloqueia a varredura inteira. Nunca usa
   `--force` nem `-D`. Saída humana imprime linhas simples (`removido:`/`mantido (motivo):`),
   não checklist `✓`/`⚠`/`✗`. Saída JSON: `{command: "sweep", schema, repo, applied, status:
   "clean"|"pending"|"swept"|"partial"|"blocked"|"busy", removed, candidates, kept, warnings,
   ok, exit_code}`. Exit `0` em `clean`/`pending`/`swept` (inclusive com avisos de proteção),
   `1` em `blocked`/`busy`/`partial`, `2` em erro de uso/adaptador. Detalhes em
   `scripts/sk_sweep.py`.

4. Planeje e aplique o adaptador (sem criar run):

   ```bash
   python3 "$SKIPPER_DIR/scripts/sk_doctor.py" plan --repo "$CANONICAL" --json
   # sem perguntas e com auto_fixes: use {"schema": 1, "answers": {}} em answers.json
   python3 "$SKIPPER_DIR/scripts/sk_doctor.py" apply --repo "$CANONICAL" --answers "$TMPD/answers.json" --json
   python3 "$SKIPPER_DIR/scripts/sk_doctor.py" apply --repo "$CANONICAL" --answers "$TMPD/answers.json" --write --json
   python3 "$SKIPPER_DIR/scripts/sk_doctor.py" apply --repo "$CANONICAL" --answers "$TMPD/answers.json" --write --replace --json
   ```

   O `plan` é somente leitura: devolve `detected` (stack/plataformas, fila/parser e fontes,
   comandos de verificação, docs canônicos/divergência/guardrails, CI, fluxo de git documentado),
   `items` (validação do adaptador existente), `agents` e `review_mode` (informativos),
   `questions` (só o não dedutível; com adaptador válido, vazio) e `auto_fixes` (migrações
   determinísticas, hoje o trailer fixo de harness). O `apply` aplica as respostas e os `auto_fixes`
   sobre a proposta do `init` (ou sobre o adaptador existente), calcula o diff contra o
   `.skipper.toml` existente, valida com `sk_config.py`, resolve a fila (`sk_queue.py`) e faz o
   pré-voo em seco (sem criar run). Só grava com `--write`: novo usa
   `O_CREAT|O_EXCL|O_NOFOLLOW`; existente exige `--replace` e grava por arquivo temporário + rename
   atômico; `.skipper.toml` existente que seja symlink é recusado com erro claro já na leitura
   (`O_NOFOLLOW`), sem seguir nem sobrescrever o alvo. Falha de validação ou escrita recusada não
   altera o arquivo.

## Saída, JSON e correções

Os sete subcomandos (`init`, `check`, `env`, `plan`, `apply`, `self-check`, `sweep`) aceitam `--json`.
`init`, `check` e `env` usam o envelope de checklist:

```json
{
  "command": "check",
  "schema": 1,
  "repo": "/caminho/absoluto/do/projeto",
  "ok": true,
  "exit_code": 0,
  "counts": {"ok": 8, "warn": 0, "fail": 0},
  "items": [
    {"id": "queue", "status": "ok", "message": "...", "fix": null}
  ]
}
```

Na saída humana cada item aparece como `✓ id: mensagem`, `⚠ ...` ou `✗ ...`, e todo item com
correção traz `corrigir: <comando>` com caminho absoluto (sem `~` e sem `./`), por exemplo
`bash /caminho/absoluto/do/skipper/install.sh` ou
`python3 /caminho/absoluto/do/skipper/scripts/sk_doctor.py check --repo /caminho/absoluto/do/projeto`.
Exit `0` sem `✗` e `1` com `✗`; um aviso nunca derruba o exit code.

Formas adicionais estáveis (todas com `schema: 1`):

- `plan` (`--json`): `{command, schema, repo, configured, adapter: {path, exists, valid, error},
  detected: {stack, platforms, queue, verify, docs, ci, git, code_dirs}, items, questions,
  auto_fixes, counts: {ok, warn, fail, questions}, ok, exit_code, toml, agents: {harness, rows:
  [{harness, level, role, model, effort, runner, source: "table"|"adapter"}], errors, message},
  review_mode: {value, source: "adapter"|"default", valid, options: [{value, name, label, in_use}],
  message}}`. Cada pergunta é `{id, text, options: [{value, label}], recommendation, field, fields,
  reason, allow_custom, current}`; cada `auto_fix` é `{id, field, current, value, reason}`;
  `recommendation` é sempre um `value` de `options`. `toml` é a proposta do `init`
  (repo novo) ou o adaptador existente. Saída humana imprime detecção, checklist, `auto_fixes` e
  perguntas.
- `apply` (`--json`): `{command, schema, repo, path, answers_path, configured_before, ok,
  exit_code, changed, written, replaced, counts, answers: {provided, applied, auto, changed}, toml,
  diff, validation: {ok, items, queue}, preflight: {ok, dry_run: true, run_created: false, items},
  items}`. `diff` é `null` em repo novo e string unified diff quando já existe `.skipper.toml`;
  `answers.applied` lista os ids aplicados (`provided` ∪ `auto`) e `answers.auto` lista os
  `auto_fixes` aplicados sem resposta. Sem `--write` o stdout humano recebe o TOML final e o
  stderr recebe diff + checklist; com `--write` imprime diff (quando houver) + checklist.
- Erros de uso/entrada (argumento inválido, `--answers` ausente/JSON inválido, pergunta desconhecida,
  opção inválida, `--replace` sem `--write`, repo inexistente em `plan`/`apply`) devolvem
  `{command, schema, repo, ok: false, exit_code: 2, error, counts, items: []}` em `--json` e
  mensagem `sk_doctor: ...` no stderr, exit `2`.

Códigos de saída de todos os subcomandos: `0` = sucesso/plano gerado sem falha (avisos e perguntas
não falham; apply válido impresso ou gravado); `1` = falha de diagnóstico/validação, pré-voo com
falha, escrita recusada (ex.: existente sem `--replace`) ou arquivo inválido; `2` = erro de
uso/entrada. O `apply` nunca grava quando a validação falha e nunca cria run.

## Instalação (`install.sh`)

`bash "$SKIPPER_DIR/install.sh" --dry-run` mostra o que faria sem criar nada. Sem `--dry-run`, cria
symlinks da skill em `~/.agents/skills/skipper`, `~/.claude/skills/skipper`,
`~/.codex/skills/skipper`, `${XDG_CONFIG_HOME:-~/.config}/opencode/skills/skipper` e
`~/.gemini/config/skills/skipper`, além dos
agentes globais em `~/.claude/agents/skipper-*.md` e
`${XDG_CONFIG_HOME:-~/.config}/opencode/agents/skipper-*.md`. `XDG_CONFIG_HOME` relativo cai para
`~/.config` em ambos (instalador e doctor). Muse e DSH só ganham symlink quando o diretório é
confirmado por `SKIPPER_MUSE_SKILLS_DIR`/`SKIPPER_DSH_SKILLS_DIR` (absoluto ou `~/...` expandido;
relativo é pulado com aviso); senão o script informa o que faltou. A operação é idempotente, respeita
`HOME` e `XDG_CONFIG_HOME` alternativos e nunca sobrescreve arquivo ou symlink alheio (avisa e pula).
Posse de um symlink é o alvo resolvido **igual ao alvo esperado daquele destino** (`<repo>/skill`
para skills; o arquivo-fonte de mesmo nome para agentes, ou `<repo>/agents/<harness>/<nome>` para
agente extinto); `--uninstall` remove somente esses. Nenhum arquivo de skill antiga é tocado.

Cada escrita (criar, atualizar, remover) é confirmada por pós-checagem do link e conta falha em
`falhas`; o exit é `0` quando tudo deu certo **ou** houve apenas caminhos alheios pulados (aviso) e
`1` quando alguma escrita falhou. A revalidação e a ação ficam no mesmo processo Python, sem `-f`;
um escritor concorrente no mesmo diretório ainda define a janela residual entre o `lstat` e o
syscall, tratada como falha sem contar sucesso.

O `SKILL.md` instalado por symlink resolve `SKIPPER_DIR` com `realpath` (o caminho do symlink leva ao
checkout real), então `$SKILL_DIR` é `<repo>/skill` e `$SKIPPER_DIR` é a raiz do checkout.
