# Skipper — guia para agentes que mantêm e evoluem este repositório

Ponto de entrada de qualquer agente (Claude Code, Codex, OpenCode, DSH, Muse) que vá **mudar o
Skipper**. Para **usar** o Skipper num projeto, o contrato é `skill/SKILL.md`.

## Mapa da documentação (fonte única de cada assunto)

| Assunto | Documento |
|---|---|
| Desenho, premissas, fases S0–S10 e decisões do autor | [`docs/DESIGN.md`](docs/DESIGN.md) |
| **Estado atual, lacunas conhecidas e backlog priorizado** | [`docs/DESIGN.md` §14](docs/DESIGN.md#14-estado-atual-e-backlog) |
| Instalação, `/skipper doctor` e primeiro run | [`README.md`](README.md) |
| Doctor (`init`/`check`/`env`/`plan`/`apply`), fluxo do `/skipper doctor` e `install.sh` | [`skill/references/doctor.md`](skill/references/doctor.md) |
| Contrato da skill (o que o orquestrador faz) | [`skill/SKILL.md`](skill/SKILL.md) |
| Pipeline por unidade, entrega, estado/retomada, cotas, handoffs | `skill/references/*.md` (índice no `SKILL.md` §1) |
| Harness ↔ runner ↔ referência | [`skill/references/harness-e-modelos.md`](skill/references/harness-e-modelos.md) |
| Runners externos (`opencode`, `codex`, `claude`, `muse`, `antigravity`, `dsh`) | `skill/references/runner-*.md`, incluindo [`runner-dsh.md`](skill/references/runner-dsh.md) e [`runner-antigravity.md`](skill/references/runner-antigravity.md) |
| Tabela global de perfis por papel | [`profiles/agents.toml`](profiles/agents.toml) |
| Probes de CLIs externas | [`docs/probes/`](docs/probes/) |
| Propostas de desenho em avaliação (não valem até decisão no §13) | [`docs/propostas/`](docs/propostas/) |

Conhecimento de processo/arquitetura fica **aqui, versionado** — nunca só na memória do agente.
Descobriu algo não óbvio ao mexer no motor? Registre no documento da tabela acima, no mesmo PR.

## Regras de trabalho

- **Repositório público.** Nenhum nome de cliente, caminho de dado real, segredo ou conteúdo privado
  dos projetos que usam o Skipper. Fixtures são sintéticas.
- **Nunca na `main`.** Branch + worktree a partir da `origin/main` atualizada
  (`git -C <repo> worktree add -b <tipo>/<descricao> <caminho> origin/main`); PR com merge commit
  (nunca squash/rebase); merge só com autorização explícita do autor.
- **Limpeza pós-merge (obrigatória, sem pedir autorização).** A autorização de merge inclui a
  limpeza; a tarefa só termina depois dela. Logo após o merge:
  1. arquive os agentes e workspaces criados para a tarefa;
  2. atualize a `main` do checkout principal (`git pull --ff-only`);
  3. remova a worktree da tarefa e apague a branch local e a remota;
  4. remova também outras worktrees e branches já contidas na `origin/main`, se estiverem limpas,
     sem processo em uso e sem PR aberto.
  Nunca use `--force` nem `-D`. Worktree com alteração sem commit ou branch não mesclada: não
  toque, só informe. No fim, diga o que foi removido e o que ficou.
- **Somente biblioteca padrão do Python** nos scripts. CLIs externas (`gh`, `opencode`, `codex`,
  `dsh`, `muse`, `agy`) são dependências de runtime, nunca de import.
- **Fail closed.** Estado/evidência inválidos → erro claro, nunca "conserto" silencioso.
- Mudou comportamento do motor? Atualize a referência de `skill/references/` correspondente e,
  se for decisão de desenho, a `docs/DESIGN.md` (§13 para decisões do autor, §14 para backlog).

## Testes

```bash
# módulos afetados, durante a implementação:
cd <worktree>/scripts && python3 -m unittest tests.test_<modulo> ...
# suíte completa (2 workers; --list confere shards/contagem antes):
cd <worktree>/scripts && python3 run_tests_parallel.py --workers 2
```

- **A suíte completa roda uma vez por PR, como último passo** (sequencial levava ~27 min; pelo runner
  paralelo, menos — resultado, tempo e SHA no corpo do PR). O runner é a mesma suíte do
  `unittest discover`, fatiada em subprocessos por módulo/classe; `--durations` aceita o JSON de
  uma rodada anterior para ordenar os shards do maior para o menor. Ordem obrigatória:
  1. implemente rodando **só os testes dos módulos afetados**
     (`python3 -m unittest tests.test_<modulo> ...`);
  2. faça a revisão/triagem e aplique todas as correções, conferindo de novo com os testes afetados;
  3. faça `git fetch` e traga a `origin/main` para a branch com **merge** (nunca rebase),
     resolvendo conflitos e números de decisão repetidos na `docs/DESIGN.md` §13;
  4. só então rode a suíte completa e abra o PR.
- **Não rode a suíte completa** logo após implementar, antes ou durante a revisão, nem "para
  adiantar": qualquer correção ou merge posterior invalida o resultado. Se o autor ainda não pediu
  revisão, faça a sua própria leitura do diff antes dela.
- Se o código ou os testes da branch mudarem depois da suíte (achado novo, falha, merge da
  `origin/main` com mudança em `scripts/`, `skill/`, `agents/`, `profiles/` ou `install.sh`), rode-a
  de novo no SHA final. Exceção: se o merge da `origin/main` feito depois da suíte trouxe **só
  arquivos `.md`**, rode os testes afetados (`tests.test_skill_docs` e `tests.test_no_private_data`
  no mínimo) e registre no PR os dois SHAs e o que rodou em cada um.
- **Nunca rode a suíte numa worktree que está sendo editada** (implementador ou correção em
  andamento): o resultado não vale nem para o SHA antigo. Rode só com a árvore parada.
- Todo arquivo `tests/test_*.py` importa o fail-safe no topo (há teste que exige):
  `try: from . import _failsafe` / `except ImportError: import _failsafe`.
- CLIs externas são simuladas por binários falsos (ex.: `SKIPPER_AGY`); teste real de modelo é
  probe manual, registrado no PR, nunca na suíte.

## Como adicionar um runner externo (modelo de referência: `sk_antigravity_runner.py`)

1. `sk_profiles.py`: família do modelo em `model_family` e nome em `RUNNERS`.
2. `sk_state.py`: regra de papéis/modelo/esforço do runner em `validate_profile` (e exceção no bloco
   do `arbiter`, se valer para árbitro) e o script na tupla `RUNTIME_FILES` (cópia de runtime do
   `arm`; o `install.sh` confere o checkout contra ela).
3. `scripts/sk_<runner>_runner.py` com `run`, `probe` e `check_model(model, effort)`:
   - papéis somente leitura conferem a worktree antes/depois; evidência JSON + texto final no
     `--out-dir`; `--dry-run` mostra o argv sem executar;
   - `check_model` é a validação de modelo/esforço usada pelo override por papel só no run (F5):
     `sk_profiles.py resolve --override role=...,model=...,effort=...[,runner=...]` revalida pelo
     runner declarado e o perfil grava `override: true`/`override_reason`; modelo de família
     desconhecida só passa com runner declarado ou OpenCode nativo validado (`unknown:<prefixo>`);
     famílias distintas são recomendadas, não obrigatórias, e `orchestrator`/`orchestrator_risk` não aceitam override (D2/D6). O runner recusa
     uso/papel/harness/modelo inválido com saída `2`;
   - limite/cota vira espera (F4): o runner classifica **só** a fonte de erro do provedor com
     `sk_quota.classify_limit` (nunca texto final/relatório do agente nem problemas locais), grava
     `limit` (com `reset_at`/provider/kind) na evidência e no JSON de saída e sai `4` — inclusive no
     `probe`; o orquestrador chama `sk_state.py wait-limit` e retoma o mesmo passo/papel/modelo no
     reset. Erros sem assinatura de limite continuam falha genérica (`1`);
   - `--delivery-file <json>` (`{review_id, candidate}` da tentativa aberta por
     `review-final --start`) gera `*-final-result.json` com a evidência + `delivery`, no formato
     aceito por `review-final --finish --result` (revisão final Android).
4. `sk_doctor.py`: incluir CLI e script em `RUNNER_CLIS`, o comando do probe em
   `_runner_probe_command` e o CLI na lista de presença do `env` (o `env --probe` mostra o que falta
   e roda o probe dos instalados).
5. `skill/references/runner-<runner>.md` + linha em `harness-e-modelos.md` + item no `SKILL.md` §1.
6. Testes com CLI falsa (sucesso, falha, uso/perfil inválido saída `2`, limite/código `4`,
   `check_model`/override, `--delivery-file`, papel somente leitura que altera a worktree) e probe
   real documentado no PR, nunca na suíte; rode a suíte completa antes do PR.
