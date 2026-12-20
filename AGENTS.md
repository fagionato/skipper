# Skipper — guia para agentes que mantêm e evoluem este repositório

Ponto de entrada de qualquer agente (Claude Code, Codex, OpenCode, DSH, Muse) que vá **mudar o
Skipper**. Para **usar** o Skipper num projeto, o contrato é `skill/SKILL.md`.

## Mapa da documentação (fonte única de cada assunto)

| Assunto | Documento |
|---|---|
| Desenho, premissas, fases S0–S10 e decisões do autor | [`docs/DESIGN.md`](docs/DESIGN.md) |
| **Estado atual, lacunas conhecidas e backlog priorizado** | [`docs/DESIGN.md` §14](docs/DESIGN.md#14-estado-atual-e-backlog) |
| Instalação, doctor e primeiro run | [`README.md`](README.md) |
| Contrato da skill (o que o orquestrador faz) | [`skill/SKILL.md`](skill/SKILL.md) |
| Pipeline por unidade, entrega, estado/retomada, cotas, handoffs | `skill/references/*.md` (índice no `SKILL.md` §1) |
| Harness ↔ runner ↔ referência | [`skill/references/harness-e-modelos.md`](skill/references/harness-e-modelos.md) |
| Tabela global de perfis por papel | [`profiles/agents.toml`](profiles/agents.toml) |
| Probes de CLIs externas | [`docs/probes/`](docs/probes/) |

Conhecimento de processo/arquitetura fica **aqui, versionado** — nunca só na memória do agente.
Descobriu algo não óbvio ao mexer no motor? Registre no documento da tabela acima, no mesmo PR.

## Regras de trabalho

- **Repositório público.** Nenhum nome de cliente, caminho de dado real, segredo ou conteúdo privado
  dos projetos que usam o Skipper. Fixtures são sintéticas.
- **Nunca na `main`.** Branch + worktree a partir da `origin/main` atualizada
  (`git -C <repo> worktree add -b <tipo>/<descricao> <caminho> origin/main`); PR com merge commit
  (nunca squash/rebase); merge só com autorização explícita do autor.
- **Somente biblioteca padrão do Python** nos scripts. CLIs externas (`gh`, `opencode`, `codex`,
  `dsh`, `muse`, `agy`) são dependências de runtime, nunca de import.
- **Fail closed.** Estado/evidência inválidos → erro claro, nunca "conserto" silencioso.
- Mudou comportamento do motor? Atualize a referência de `skill/references/` correspondente e,
  se for decisão de desenho, a `docs/DESIGN.md` (§13 para decisões do autor, §14 para backlog).

## Testes

```bash
cd <worktree>/scripts && python3 -m unittest discover -s tests -t .
```

- Suíte completa leva ~13 min; rode-a antes de todo PR (resultado no corpo do PR).
- **Nunca rode a suíte numa worktree que está sendo editada** (implementador ou correção em
  andamento): o resultado não vale nem para o SHA antigo. Rode só com a árvore parada — depois da
  triagem (revisão aprovou) ou depois das correções; se rodar em paralelo à revisão, espere a suíte
  terminar antes de mandar corrigir. Anote no PR o SHA em que ela rodou.
- Todo arquivo `tests/test_*.py` importa o fail-safe no topo (há teste que exige):
  `try: from . import _failsafe` / `except ImportError: import _failsafe`.
- CLIs externas são simuladas por binários falsos (ex.: `SKIPPER_AGY`); teste real de modelo é
  probe manual, registrado no PR, nunca na suíte.

## Como adicionar um runner externo (modelo de referência: `sk_antigravity_runner.py`)

1. `sk_profiles.py`: família do modelo em `model_family` e nome em `RUNNERS`.
2. `sk_state.py` `validate_profile`: regra de papéis/modelo/esforço do runner (e exceção no bloco
   do `arbiter`, se valer para árbitro).
3. `scripts/sk_<runner>_runner.py` com `run` e `probe`: papéis somente leitura conferem a worktree
   antes/depois; evidência JSON + texto final no `--out-dir`; `--delivery-file` para revisão final
   Android (formato aceito por `review-final --finish`).
4. `skill/references/runner-<runner>.md` + linha em `harness-e-modelos.md` + item no `SKILL.md` §1.
5. Testes com CLI falsa e probe real documentado no PR.
