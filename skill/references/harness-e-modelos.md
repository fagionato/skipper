# Harness e modelos por papel

Leia ao iniciar um run, ao retomar e antes de lançar um subagente. Este arquivo é a parte comum;
lançamento, espera por evento, retomada e pausa de cota de cada harness ficam nas referências
próprias. Leia **só a do harness em uso** e a de cada runner externo que o perfil usar. `status`
não troca modelos.

| Harness orquestrador | Leia também |
|---|---|
| Claude Code | [`harness-claude.md`](harness-claude.md) |
| Codex | [`harness-codex.md`](harness-codex.md) |
| OpenCode | [`harness-opencode.md`](harness-opencode.md) |
| DSH | [`harness-dsh.md`](harness-dsh.md) |
| Muse (orquestrador) | harness Muse: ver S7/probes (`docs/DESIGN.md` §6.3); hoje o Muse só existe como runner externo (`runner-muse.md`) |

| Runner externo no perfil (`runner:`) | Leia também |
|---|---|
| `runner: opencode` | [`runner-opencode.md`](runner-opencode.md) |
| `runner: codex` | [`runner-codex.md`](runner-codex.md) |
| `runner: claude` | [`runner-claude.md`](runner-claude.md) |
| `runner: muse` | [`runner-muse.md`](runner-muse.md) |
| sem `runner` | subagente nativo do harness (definição do agente ou `spawn`/ferramenta nativa) |

O desenho dos níveis, da tabela e de D1/D2 está em `docs/DESIGN.md` §6.1–§6.2. A tabela
machine-readable é `profiles/agents.toml`; os arquivos de definição dos agentes nativos estão em
`agents/` (`claude/` e `opencode/`).

## Identificar o harness e a sessão

Use a identidade da sessão atual e as ferramentas realmente expostas. Ter outro CLI instalado, o
nome da branch ou a sintaxe da invocação não decidem o harness. Se a identidade continuar ambígua,
pergunte ao autor e aguarde. O harness vai em `sk_state.py init --harness` e define a tabela do
perfil e o `Co-Authored-By:` de cada papel (sempre com o modelo real de quem commitou).

- **Claude Code:** sessão em `CLAUDE_CODE_SESSION_ID` (UUID de 36 caracteres; o ID de host fica em
  `CLAUDE_CODE_HOST_SESSION_ID`). Confira sessão e perfil efetivo na transcrição local
  (`$CLAUDE_CONFIG_DIR/projects`, padrão `$HOME/.claude/projects`):

  ```bash
  python3 "$SKIPPER_DIR/scripts/sk_claude_profile.py" session --run "$RUN_DIR"
  python3 "$SKIPPER_DIR/scripts/sk_claude_profile.py" agent --run "$RUN_DIR" \
    --id <agentId> --role <implementer|implementer_risk|implementer_fallback|reviewer|reviewer_risk|arbiter>
  ```

  `session` lê o modelo/esforço da última resposta do orquestrador; `agent` lê o subagente nativo
  pelo ID devolvido pela ferramenta `Agent`. `match: false` (saída 1) ou transcrição
  ausente/ambígua (saída 2) é divergência de perfil: trate por § Falha, sem trocar modelo.
  Papel com runner externo (`runner` em `state.profile.roles.<papel>`) é recusado por `agent`
  (saída 2): use o `verify` do runner.

- **Codex:** sessão em `CODEX_THREAD_ID`; transcrições em `$CODEX_HOME/sessions` (padrão
  `$HOME/.codex/sessions`). Confira a conversa e, opcionalmente, a unidade:

  ```bash
  python3 "$SKIPPER_DIR/scripts/sk_codex_profile.py" session --run "$RUN_DIR" [--unit <ID>]
  python3 "$SKIPPER_DIR/scripts/sk_codex_profile.py" agent --run "$RUN_DIR" \
    --role <implementer|implementer_risk|implementer_fallback|reviewer|reviewer_risk|arbiter|arbiter_risk> \
    (--id <UUID> | --agent /root/<task_name>)
  ```

  `session` exige que a sessão atual seja a do orquestrador gravada no estado; com `--unit` usa o
  papel de orquestrador selecionado para aquele nível (normal/complexo). `agent` exige o
  orquestrador como pai e compara **todos** os `turn_context` do subagente. A configuração global
  do Codex não prova o perfil de uma conversa aberta. Papel com runner externo é recusado por
  `agent`: use `sk_codex_runner.py verify`/`sk_opencode_runner.py verify`/`sk_muse_runner.py verify`
  conforme o runner.

- **OpenCode:** a sessão do orquestrador é a sessão aberta no OpenCode (`state.orchestrator.session_id`
  é o ID usado pelo watchdog; quando o harness expõe o identificador da sessão, como
  `OPENCODE_SESSION_ID`, use-o em `--orchestrator-session`). Não há helper de transcrição do
  orquestrador OpenCode; informe ao
  `check-orchestrator` o modelo/esforço que a sessão efetivamente expõe. Os papéis nativos são
  lançados pelo próprio OpenCode com o modelo/variante do perfil; papéis externos são conferidos pelo
  `verify`/`probe` do runner.

- **DSH:** sessão em `$DSH_SESSION_ID`; o harness vai em `state.orchestrator.harness` como `dsh`
  (não é mais shim do Codex). O perfil vem de `sk_profiles.py resolve --harness dsh`; não há helper
  dedicado de transcrição do orquestrador DSH. Confira modelo/esforço efetivo no runtime/Paseo da
  sessão e passe esses valores ao `check-orchestrator`. A seleção de papéis por unidade funciona com
  `sk_codex_profile.py roles --run "$RUN_DIR" --unit <ID>` (suporta `dsh`); para subagentes Paseo,
  confira modelo/esforço no `paseo inspect <agent-id> --json`.

- **Muse (orquestrador):** harness Muse: ver S7/probes (`docs/DESIGN.md` §6.3). O motor ainda não
  tem `arm`/retomada nem conferência de perfil efetivo para orquestrador Muse; não invente esse
  mecanismo. Para o Muse como runner externo de papéis do Codex, leia
  [`runner-muse.md`](runner-muse.md).

## Perfil em dois níveis

`profiles/agents.toml` (schema 1) declara `[rank]` e `[agents.<harness>.<normal|complexo>.<papel>]`
com `model`, `effort` e `runner` opcional. É a fonte da verdade; `docs/DESIGN.md` §6.2 é o espelho
testado.

- O nível **normal** usa os papéis sem sufixo (`orchestrator`, `implementer`, `reviewer`, `arbiter`
  e, quando existir, `implementer_fallback`). O nível **complexo** vira papéis com sufixo `_risk`
  (`orchestrator_risk`, `implementer_risk`, `reviewer_risk`, `arbiter_risk`).
- `implementer_fallback` só existe no nível normal; override de fallback em `complexo` falha fechado.
  Na tabela base, fallback existe nos defaults do Claude Code e do OpenCode; nos demais harnesses
  não há fallback e uma falha de capacidade vai a `waiting_user`.
- O orquestrador é sempre a sessão em que o autor iniciou o run; `orchestrator_risk` é a
  recomendação/recomendação do nível complexo quando a fila tem unidade complexa.
- **D1 — unidade complexa sobe os papéis de risco:** unidade complexa usa `implementer_risk`,
  `reviewer_risk` e (se existir) `arbiter_risk`; não existe a assimetria "sobe só o revisor".
  Implementador, revisor e árbitro do nível complexo vêm todos da coluna complexa da tabela.
- **O que é complexo:** `complexo = risco alto ∪ [Opus] ∪ fundação Android`, por unidade, gravado
  em `queue[i].risk` (`normal|alto`) e `risk_source`. Fontes:
  - parser: marcadores do repositório (no parser `stories_md`, marcas `[Opus]`/`[fundação]` do
    título/prosa só elevam quando `platform == "android"`; no iOS só o `[Opus]` da seção de fases
    da spec (`queue[i].opus`) eleva e `foundation`/`opus_marker` ficam `normal`). Nos parsers
    `backlog_dir` e `cc_plan`, o envelope sem marcação fica `normal` e o risco vem do backlog;
  - pré-voo: o orquestrador classifica cada unidade na confirmação (`risk_source: pre_voo`);
  - override explícito do autor.
- Para Codex e DSH a seleção pronta de papéis da unidade é:

  ```bash
  python3 "$SKIPPER_DIR/scripts/sk_codex_profile.py" roles --run "$RUN_DIR" --unit <ID>
  ```

  Ele devolve `implementation_role`, `review_role`, `arbiter_role` (quando houver),
  `orchestrator_role` e as specs de `orchestrator`/`implementation`/`review`/`arbiter`. Nos demais
  harnesses, escolha pelo mesmo critério (`queue[i].risk == "alto"` ou unidade complexa →
  sufixo `_risk`).
- Para resolver, mostrar ou conferir o perfil:

  ```bash
  python3 "$SKIPPER_DIR/scripts/sk_profiles.py" show --harness "<claude|codex|opencode|dsh|muse>" \
    --repo "$CANONICAL"
  python3 "$SKIPPER_DIR/scripts/sk_profiles.py" resolve --harness "<claude|codex|opencode|dsh|muse>" \
    --repo "$CANONICAL" > "$TMPD/profile.json"
  ```

  `--config <toml>` substitui `--repo` quando o adaptador está fora do checkout. `show` imprime a
  tabela mesclada com os overrides do repositório; `resolve` devolve o perfil no formato de
  `sk_state.py init --profile-file` (papéis normais + `_risk`, `table_version`, `table_digest`).

### Override por repositório

No `$CANONICAL/.skipper.toml` a seção efetiva é `[agents.<harness>.<normal|complexo>.<papel>]`
(não existe `[profiles]` no adaptador atual), com os campos `model`, `effort` e, opcionalmente,
`runner`: `runner = ""` remove o runner (papel nativo); omitir o campo preserva o valor da tabela.
O adaptador aceita só esses campos; chave de harness/nível/papel/campo desconhecida, valor vazio
ou incompatibilidade de runner falham fechado (saída 2 citando a chave). `sk_config.py --repo
"$CANONICAL"` valida a seção no pré-voo. Modelo indisponível nunca é trocado em silêncio: a
indisponibilidade é tratada por § Falha (ou fallback pré-autorizado no nível normal). Runs antigos
continuam lendo o `state.profile` que gravaram.

### D2 — orquestrador efetivo

O orquestrador efetivo é a sessão atual com o modelo/esforço que o autor escolheu. A tabela traz o
**recomendado**, não uma imposição. No pré-voo, depois de resolver o perfil e antes do `init`,
rode:

```bash
python3 "$SKIPPER_DIR/scripts/sk_profiles.py" check-orchestrator --harness "<harness>" \
  --model "<modelo efetivo>" --effort "<esforço efetivo>" [--queue-has-complexo] \
  --repo "$CANONICAL"
```

- `--queue-has-complexo` deve ser passado quando a fila tem alguma unidade complexa; a comparação
  usa o orquestrador recomendado do nível correspondente (normal ou complexo).
- Para harness/modelo/esforço válidos o comando **nunca recusa**: sai `0`. `status: "ok"` segue;
  `status: "warn"` alerta o autor com a recomendação e **siga com a escolha dele**. Nunca troque
  modelo/esforço por conta própria. Entrada inválida (harness desconhecido, por exemplo) sai `2`.
- `arbiter_writes_briefings` diz se o árbitro do nível escreve os briefings do pré-voo (`§4.3` de
  `handoff-templates.md`). É `true` quando o orquestrador efetivo é mais fraco que o árbitro do
  perfil daquele nível: comparação por `[rank]` da tabela; empate de rank desempata pelo esforço
  (`low < medium < high < xhigh < max`). Modelo fora da ordem é tratado conservadoramente como mais
  fraco; árbitro fora da ordem é tratado como teto. Quando o árbitro escreve, você confere o
  briefing devolvido antes de apresentar.
- `init` com `--harness codex` exige `--profile-file` e `--model` igual a um dos orquestradores do
  perfil (`orchestrator` ou `orchestrator_risk`); nos demais harnesses o `--model` gravado é o
  modelo efetivo da sessão. `--harness dsh` grava `dsh` real; `--harness muse` é aceito no estado,
  mas retomada/efetivo do Muse orquestrador ficam em S7/probes.

### Regra de família entre implementador, revisor e árbitro

No mesmo nível, **revisor e árbitro nunca são da mesma família do implementador**. A família é
derivada do prefixo do modelo (`deepseek`, `glm`, `gpt`, `claude`, `muse`). A regra é validada por
`sk_profiles.py resolve`/`sk_config.py`, e revalidada por `sk_state.py init` para perfis novos com
`table_version`; dois papéis da mesma família falham fechado citando as chaves
`agents.<harness>.<nível>.<papel>` e `agents.<harness>.<nível>.implementer`.

Há **uma exceção registrada e pinada no código**: no Claude Code, nível `complexo`, o `arbiter_risk`
`claude-opus-5-5` compartilha a família `claude` com o `implementer_risk` `claude-opus-5-5`
(`(harness, nível, papel, modelo do implementador, modelo do papel)`). O revisor de risco do
Claude Code continua de outra família (`gpt-6.1-sol`, Codex). Trocar qualquer um dos modelos pinados
faz a validação voltar a recusar o par. Perfis antigos sem `table_version` não são revalidados.

## Fallback de capacidade

Só troque de implementador por **capacidade** quando o perfil confirmado tiver
`implementer_fallback` (somente nível normal) e o autor tiver pré-autorizado o fallback na
confirmação do run. Unidade complexa nunca usa fallback: usa `implementer_risk` e, se este falhar
por capacidade, vai a `waiting_user`. O gatilho, o registro e o retorno ao papel primário estão na
referência do harness/runner (por exemplo `harness-claude.md` § Fallback do implementador e
`runner-opencode.md` § Falha de capacidade). `verification.match: false`, sandbox/agente ausente ou
política divergente **não** são falha de capacidade: pare com `waiting_user` (§ Falha) e não troque
modelo.

## Falha

- Escolha não definida, alteração que depende do autor ou modelo/esforço/variante/delegação
  indisponível, ou perfil efetivo divergente → `waiting_user` (`reason: "other"`), com papel, perfil
  pedido, diagnóstico e evidência; preserve worktree e branch. Nunca substitua por outro modelo,
  reduza esforço ou simule a revisão para avançar.
- `verification.match: false` nunca é aceito como entrega nem dispara troca silenciosa; a
  verificação do perfil real vale para nativo e para todo runner externo.
- Retome o implementador ativo da mesma unidade antes de abrir outro. Nova rodada de review sempre
  tem revisor novo. Mudança de harness no meio do run não converte sessões/IDs de agente: reconcilie
  o trabalho e registre a seleção no log antes da parte dependente.

## Métricas

`sk_metrics.py collect --run "$RUN_DIR" --unit <ID> --write` lê tokens por papel sem imprimir
prompt, resposta nem credencial; ausência de fonte vira `tokens: null` com motivo, nunca estimativa
nem zero. A forma de atribuir a sessão depende do runner/harness e está na referência respectiva:
Claude Code (transcrição do orquestrador/subagente), OpenCode (`step_finish` em `evidence/` ou
`session export`), Codex (`token_count` do rollout ou eventos do runner), Muse (`session.jsonl`),
DSH (`assistant/message usage` em `session.v4.jsonl.zstd`). Registre em `queue[i].agents`
`role`, `runner`, `session`, `model`, `effort`, `started_at`, `ended_at` e `result_file` (e `call`
quando for árbitro); runner Muse/DSH sem sessão no estado também usam o fim do agente para
atribuição.
