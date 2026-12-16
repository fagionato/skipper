# Doctor e instalação

Referência do doctor (`scripts/sk_doctor.py`) e do instalador (`install.sh`) para o orquestrador e para quem prepara um
repositório novo. O passo a passo resumido fica no `README.md`; aqui está o contrato de uso e de
saída. Use `python3 "$SKIPPER_DIR/scripts/sk_doctor.py"` a partir do checkout do Skipper.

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
   - `handoff_golden`: todos os papéis do handoff renderizam pelo montador de handoff com `--repo`
     sem placeholder de configuração faltando.

   Exit `0` quando não há `✗` (ok ou apenas avisos) e `1` com `✗`. Nada em `check` executa build,
   teste, rede ou chama modelo.

3. Confira o ambiente e a instalação global:

   ```bash
   bash "$SKIPPER_DIR/install.sh"
   python3 "$SKIPPER_DIR/scripts/sk_doctor.py" env --repo "$CANONICAL"
   ```

   O `env` confere symlinks da skill por harness, agentes globais instalados com hash igual ao repo,
   definições locais `<repo>/.opencode/agents/skipper-*` divergentes da global (⚠ — a local sombreia a
   global no runner OpenCode), presença de `gh` autenticado (`gh auth status`), `opencode`, `codex`,
   `muse` e `paseo`, hook `Stop` do Codex em `.codex/hooks.json` (caminho absoluto literal do
   `sk_codex_quota.py`), Telegram via `notify.sh --dry-run` e presença/versão dos leitores de cota por
   provider (`claude`, `codex`, `opencode`, `muse`). Os probes do Muse **não** são executados: o item
   apenas aponta `sk_muse_probe.py all` para rodar quando o Muse for o orquestrador. Sem `--repo`, o
   `env` pula a checagem de agentes locais do projeto e procura o hook global do Codex em `$HOME`.

## Saída, JSON e correções

Os três subcomandos aceitam `--json` e usam a mesma forma:

```json
{
  "command": "check",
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

## Instalação (`install.sh`)

`bash "$SKIPPER_DIR/install.sh" --dry-run` mostra o que faria sem criar nada. Sem `--dry-run`, cria
symlinks da skill em `~/.agents/skills/skipper`, `~/.claude/skills/skipper`,
`~/.codex/skills/skipper` e `${XDG_CONFIG_HOME:-~/.config}/opencode/skills/skipper`, além dos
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
