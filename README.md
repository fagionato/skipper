# Skipper

Skill global de execução de fases para agentes de código (Claude Code, Codex, OpenCode, Muse e
DeepSeek Harness): resolve a fila de unidades de um repositório, orquestra implementação e revisão
por subagentes, verifica critérios de aceite e entrega por PR, com estado persistido e retomada
automática.

Cada repositório que usa o Skipper declara um adaptador `.skipper.toml`. O desenho está em
[`docs/DESIGN.md`](docs/DESIGN.md) (estado e backlog na §14); agentes que mantêm o Skipper começam por
[`AGENTS.md`](AGENTS.md). O `[commit].trailer_template` deve conter `{model}` e não embutir
um modelo concreto no template; o modelo real do papel vem do perfil do run.

## Instalação

Requisitos: `bash`, `python3` 3.11+ (biblioteca padrão, `tomllib`) e `git`. Os CLIs dos harnesses
(`claude`, `codex`, `opencode`, `muse`, `paseo`, `gh`) entram conforme o uso; `doctor env` confere
presença e versão sem gastar chamadas de modelo.

Na raiz deste checkout:

```bash
bash install.sh --dry-run
bash install.sh
```

O `install.sh` cria symlinks idempotentes:

- skill: `~/.agents/skills/skipper`, `~/.claude/skills/skipper`, `~/.codex/skills/skipper` e
  `${XDG_CONFIG_HOME:-~/.config}/opencode/skills/skipper` → `<repo>/skill`;
- agentes globais: `~/.claude/agents/skipper-*.md` e
  `${XDG_CONFIG_HOME:-~/.config}/opencode/agents/skipper-*.md` → `<repo>/agents/{claude,opencode}/`.

Muse e DSH só são instalados quando o diretório de skills é confirmado por probe/convenção
(`SKIPPER_MUSE_SKILLS_DIR` / `SKIPPER_DSH_SKILLS_DIR`, absoluto ou `~/...`; relativo é pulado);
sem confirmação, o script imprime o que faltou e pula. Caminhos alheios nunca são sobrescritos (o
script avisa e pula). A posse de um symlink é o alvo resolvido igual ao alvo esperado daquele
destino; `--uninstall` remove só esses; `--dry-run` não escreve nada. O exit é `0` com sucesso ou só
caminhos pulados (aviso) e `1` se alguma escrita falhar (o resumo traz `falhas=`). O `SKILL.md`
resolve o diretório real pelo `realpath`, então o symlink leva ao checkout clonado do Skipper. O
detalhamento do doctor e do instalador está em
[`skill/references/doctor.md`](skill/references/doctor.md).

## Doctor

O `sk_doctor.py` tem cinco subcomandos (`init`, `check`, `env`, `plan`, `apply`); todos aceitam
`--json` e devolvem checklist humano com `✓`/`⚠`/`✗` (exit `0` sem `✗`, `1` com `✗`; avisos e
perguntas não falham; uso/entrada inválida sai `2`). Todo comando de correção sai com caminho
absoluto.

```bash
# 1) Propõe .skipper.toml detectando stack, fila, docs, CI e origin/HEAD
python3 scripts/sk_doctor.py init --repo /caminho/absoluto/do/projeto
python3 scripts/sk_doctor.py init --repo /caminho/absoluto/do/projeto --write

# 2) Valida o adaptador (schema, caminhos, fila em queue.ref, comandos, guardrails, map, handoff)
python3 scripts/sk_doctor.py check --repo /caminho/absoluto/do/projeto

# 3) Confere skill/agentes globais, definições locais, CLIs dos runners, hook Stop, Telegram, disco e git
python3 scripts/sk_doctor.py env --repo /caminho/absoluto/do/projeto
python3 scripts/sk_doctor.py env --repo /caminho/absoluto/do/projeto --probe

# 4) Detecta o repo e lista só as perguntas não dedutíveis (adaptador válido: lista vazia)
python3 scripts/sk_doctor.py plan --repo /caminho/absoluto/do/projeto --json

# 5) Aplica respostas, mostra o TOML final + diff e valida (sem criar run)
python3 scripts/sk_doctor.py apply --repo /caminho/absoluto/do/projeto --answers /tmp/answers.json --json
python3 scripts/sk_doctor.py apply --repo /caminho/absoluto/do/projeto --answers /tmp/answers.json --write
```

`init` só imprime o TOML proposto; com `--write` grava `.skipper.toml` e recusa sobrescrever um
arquivo existente. Campos sem certeza — e toda heurística de docs, `lang` e `stories` ausente no
`cc_plan` — levam `# CONFIRMAR` com o motivo. `check` não faz rede nem roda build/teste:
confere schema via `sk_config`, resolve a fila no `queue.ref` congelado, valida comandos no
`PATH`/Makefile, avisa diretórios de código descobertos em `verify.map` e renderiza o golden do
handoff. `env` usa `notify.sh --dry-run`, só consulta versão dos leitores de cota e apenas aponta os
probes do Muse/CLIs; com `--probe` executa os probes caros dos runners instalados. `plan`/`apply`
alimentam o modo `/skipper doctor` (`$skipper doctor`/`@skipper doctor`), em que o orquestrador
pergunta na conversa uma por vez e só grava o adaptador com OK do autor (novo com `O_EXCL`;
existente só com `--replace` via temporário + rename).

## Primeiro run

1. No repositório do projeto, rode `init`, revise os campos `# CONFIRMAR` e valide com `check`.
   O único arquivo novo no projeto é `.skipper.toml`; entregue-o pelo fluxo de git do repo.
2. Na máquina, rode `bash install.sh` (deste checkout do Skipper) e confira `env`.
3. Abra a sessão no checkout canônico do projeto e invoque explicitamente a skill (`/skipper`,
   `$skipper` ou `@skipper`) com o escopo desejado. O orquestrador resolve a fila, apresenta o
   pré-voo e os perfis, pede a confirmação única e então cria o run; o estado fica em
   `paths.state_root` (`~/Library/Developer/skipper/runs/<project.id>/` por padrão) e os logs em
   `RUN_LOG.md`/`CONTEXTO.md` dentro do diretório do run.
4. Use `doctor check`/`doctor env` de novo quando mudar o adaptador, atualizar o checkout do
   Skipper ou trocar de máquina.

## Testes

Da raiz do checkout:

```bash
python3 -B -m unittest discover -s scripts/tests -t scripts
```
