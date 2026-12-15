# Skipper

Skill global de execução de fases para agentes de código (Claude Code, Codex, OpenCode, Muse e
DeepSeek Harness): resolve a fila de unidades de um repositório, orquestra implementação e revisão
por subagentes, verifica critérios de aceite e entrega por PR, com estado persistido e retomada
automática.

Cada repositório que usa o Skipper declara um adaptador `.skipper.toml`. O desenho está em
[`docs/DESIGN.md`](docs/DESIGN.md). O `[commit].trailer_template` deve conter `{model}` e não embutir
um modelo concreto no template; o modelo real do papel vem do perfil do run.

Status: em desenho.

## Testes

Da raiz do checkout:

```bash
python3 -B -m unittest discover -s scripts/tests -t scripts
```
