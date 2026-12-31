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
| Muse (orquestrador) | [`harness-muse.md`](harness-muse.md) |
| Antigravity (`agy`/Gemini) | [`harness-antigravity.md`](harness-antigravity.md) |

| Runner externo no perfil (`runner:`) | Leia também |
|---|---|
| `runner: opencode` | [`runner-opencode.md`](runner-opencode.md) |
| `runner: codex` | [`runner-codex.md`](runner-codex.md) |
| `runner: claude` | [`runner-claude.md`](runner-claude.md) |
| `runner: muse` | [`runner-muse.md`](runner-muse.md) |
| `runner: antigravity` | [`runner-antigravity.md`](runner-antigravity.md) |
| `runner: dsh` | [`runner-dsh.md`](runner-dsh.md) |
| sem `runner` | subagente nativo do harness (definição do agente ou `spawn`/ferramenta nativa) |

## E-mail do trailer de commit

`[commit].trailer_template` aceita `{email}` além de `{model}` (obrigatório). O e-mail é o do
**runtime que escreve o commit**: o `runner` do papel ou, sem runner, o harness do orquestrador.

| Runtime | E-mail |
|---|---|
| `claude` | `noreply@anthropic.com` |
| `codex` | `noreply@openai.com` |
| `opencode` | `noreply@opencode.ai` |
| `muse` | `noreply@meta.com` |
| `dsh` | `noreply@deepseek.com` |
| `antigravity` | `noreply@google.com` |

No handoff (`sk_handoff.py render`), o runtime vem de `--var runner=<r>` e, na falta dele, de
`--harness`; com `--var model=` e sem nenhum dos dois, um template com `{email}` falha (saída `2`).
No preâmbulo (`sk_preamble.py show`) vale `--runner` (papel com runner externo) e, sem ele, o
`--harness`. Na marcação documental (`sk_done.py`) vale o harness do orquestrador.
Template com e-mail fixo continua valendo como está no runtime; o doctor avisa quando é o de um
harness e **migra automaticamente** para `{model} <{email}>` no `apply`, sem pergunta (D26).

O desenho dos níveis, da tabela e de D1/D2 está em `docs/DESIGN.md` §6.1–§6.2. A tabela
machine-readable é `profiles/agents.toml`; os arquivos de definição dos agentes nativos estão em
`agents/` (`claude/` e `opencode/`).

## Confirmação do autor no início do run

Pedido do autor (paridade com a `ac-executar-fase`, D5): todo **run novo** começa mostrando a fila e
qual modelo e esforço cada papel usará, com a chance de confirmar ou alterar; o `continuar` manual
confirma pelo `confirm-resume`. Retomada automática (cron, watchdog, heartbeat), `status` e as
unidades seguintes do mesmo run **não** repetem a pergunta.

1. Depois de resolver a fila e **antes** do `sk_state.py init`, apresente numa só mensagem a fila,
   a tabela de papéis (normal e complexo), as decisões do pré-voo e o pedido de restrições
   (runbook §0 item 5).
2. Faça **uma pergunta em texto** e **encerre o turno**. Nada foi iniciado: sem estado, sem
   notificação, sem retomada armada, sem worktree, sem subagente.
3. **Esta confirmação nunca é dispensada:** nenhuma política de aprovação da sessão ("never ask", modo automático, bypass), heartbeat, retomada nem a autorização permanente de entrega substitui a resposta do autor. A autorização permanente cobre só push/PR/merge/QA/limpeza **depois** que o run existe. Sem resposta literal do autor nesta conversa, não há `init` (o motor recusa sem `--author-confirmation`).
4. Na resposta, valide cada alteração; indisponível ou ambígua → explique e pergunte de novo, nunca
   substitua em silêncio. Se `origin/<main_branch>` avançou, resolva a fila de novo.
5. Passe a resposta literal em `sk_state.py init --author-confirmation "<resposta>"` junto com o
   perfil aceito (`--profile-file`).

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
    --id <agentId> --role <implementer|implementer_risk|implementer_fallback|reviewer|reviewer_risk|arbiter|arbiter_risk>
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

- **Muse (orquestrador):** sessão em `$MUSE_SESSION_ID` (a TUI exibe modelo/esforço
  efetivos); o harness vai em `state.orchestrator.harness` como `muse`. O perfil vem de
  `sk_profiles.py resolve --harness muse` e o `init --harness muse` grava esse perfil.
  Rode antes os probes de [`harness-muse.md`](harness-muse.md) (`sk_muse_probe.py`) e
  passe modelo/esforço efetivos ao `check-orchestrator` (D2 nunca recusa). Retomada por
  cron da sessão (`arm`/`claim`), espera por evento e cota estão em `harness-muse.md`;
  `session-message` e hook só valem se o probe correspondente confirmar. Para o Muse
  como runner externo de papéis do Codex ou do Claude Code, leia [`runner-muse.md`](runner-muse.md).

- **Antigravity (`agy`/Gemini):** sessão em `$ANTIGRAVITY_CONVERSATION_ID` (diretório em
  `$ANTIGRAVITY_APP_DATA_DIR`, padrão `~/.gemini/antigravity-cli`); não há helper dedicado de
  transcrição. Leia o último campo `model` do `transcript.jsonl` da conversa (ou `modelName` do
  hook `Stop`) e passe ao `check-orchestrator --harness antigravity` (normaliza o sufixo de
  esforço, falhando fechado em contradição). Veja [`harness-antigravity.md`](harness-antigravity.md)
  e os probes em `docs/probes/antigravity.md`.

## Perfil em dois níveis

`profiles/agents.toml` (schema 1) declara `[rank]` e `[agents.<harness>.<normal|complexo>.<papel>]`
com `model`, `effort` e `runner` opcional. É a fonte da verdade; `docs/DESIGN.md` §6.2 é o espelho
testado.

### Versão mais recente (D34)

Os modelos da tabela e do `[agents]` do adaptador são a versão **mínima**. `sk_profiles.py resolve`
(e `sk_codex_profile.py defaults`) sobe cada papel para a maior versão da mesma linha que o CLI
executor oferece e que aceita o esforço do papel. Linha = provider + nome sem os números:
`claude-opus-5-5` → `claude-opus-5-6` sobe; `glm-5.3` → `glm-5.4-flash` ou outro provider, não.

| Executor | Catálogo |
|---|---|
| Claude | atalho da linha (`claude -p --model opus`); uma chamada curta por linha, consome um pouco de cota |
| Codex | `codex debug models` (visíveis, com o esforço suportado) |
| OpenCode e DSH | `opencode models --standalone`, só o que aparece em 3 leituras (a lista às vezes sai antes do filtro da conta); o DSH não lista e usa os mesmos providers |
| Antigravity | `agy models` (com o esforço suportado) |
| Muse | `muse exec --list-models` |

- `model_updates` no perfil lista o que mudou (`updated`) e o que não está no catálogo nem tem versão
  mais nova (`unavailable`). **Mostre os dois na confirmação**; `unavailable` pede decisão do autor
  antes do `init`, porque o papel provavelmente vai falhar.
- Depois da confirmação a versão fica fixa em `state.profile`. Não rode `resolve` de novo para um run
  existente. Modelo novo lançado no meio do run só vale no próximo.
- Override só do run é literal, não sobe. `--pinned` usa as versões escritas, sem consultar CLIs: só
  com pedido do autor. Catálogo indisponível sai `2`; mostre o erro, sem trocar para `--pinned` sozinho.
- `show`, `check-orchestrator` e o doctor não consultam CLI e mostram as versões mínimas.
- Versão nova de linha conhecida herda a força dela no `[rank]` e conta como o orquestrador
  recomendado. Linha nova (nome novo) precisa de cadastro na tabela.

- O nível **normal** usa os papéis sem sufixo (`orchestrator`, `implementer`, `reviewer`, `arbiter`
  e, quando existir, `implementer_fallback`). O nível **complexo** vira papéis com sufixo `_risk`
  (`orchestrator_risk`, `implementer_risk`, `reviewer_risk`, `arbiter_risk`).
- `implementer_fallback` só existe no nível normal; override de fallback em `complexo` falha fechado.
  Na tabela base, fallback existe nos defaults do Claude Code e do OpenCode; nos demais harnesses
  não há fallback e uma falha de capacidade vai a `waiting_user`.
- O orquestrador é sempre a sessão que invocou a skill, com o modelo/esforço dela (D6); a
  tabela (`orchestrator`/`orchestrator_risk`) traz o **recomendado** por nível. O efetivo
  fica em `state.orchestrator` e é redetectado/regravado em toda invocação manual. Se a
  fila mistura níveis que pedem recomendados diferentes, veja § Orquestrador único do run.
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
  python3 "$SKIPPER_DIR/scripts/sk_profiles.py" show --harness "<claude|codex|opencode|dsh|muse|antigravity>" \
    --repo "$CANONICAL"
  python3 "$SKIPPER_DIR/scripts/sk_profiles.py" resolve --harness "<claude|codex|opencode|dsh|muse|antigravity>" \
    --repo "$CANONICAL" > "$TMPD/profile.json"
  ```

  `--config <toml>` substitui `--repo` quando o adaptador está fora do checkout. `show` imprime a
  tabela mesclada com os overrides do repositório, com o orquestrador marcado como
  **recomendado**; `check-orchestrator` compara o efetivo com esse recomendado. `resolve`
  devolve o perfil no formato de `sk_state.py init --profile-file` (papéis normais + `_risk`,
  `table_version`, `table_digest`). `resolve` e `show` aceitam ainda `--override` (repetível),
  `--override-file` e `--override-reason` para o override pontual do run descrito abaixo.

### Override por papel só no run

Quando o autor pedir, **só para este run**, um modelo/esforço/runner diferente para um papel
(fora da tabela ou do adaptador, inclusive um modelo de família que o motor ainda não conhece),
não edite `profiles/agents.toml` nem `.skipper.toml`: passe o override a `resolve`:

```bash
python3 "$SKIPPER_DIR/scripts/sk_profiles.py" resolve --harness "<harness>" \
  --repo "$CANONICAL" \
  --override "role=reviewer,model=gemini-4-hydrogen,effort=xhigh,runner=antigravity" \
  --override-reason "<pedido literal do autor>"
```

- `--override` é repetível (`role=<papel>,model=<m>,effort=<e>[,runner=<r>][,reason=<texto>]`) e
  `--override-file` aceita JSON: lista de objetos com `role`, `model`, `effort`, opcionais
  `runner`/`reason`, ou `{"reason": "...", "overrides": [...]}` (também aceita um mapa
  `{"<papel>": {...}}`). `--override-reason` (ou `reason`/`override_reason` no JSON) é o texto
  do autor exibido na confirmação e é **obrigatório**: override sem motivo explícito falha
  fechado (não há motivo sintetizado). Omitir `runner` preserva o runner do papel na tabela e
  `runner=` vazio torna o papel nativo.
- `orchestrator` e `orchestrator_risk` **não aceitam override** (D2/D6): o orquestrador é
  sempre a sessão que invocou a skill, detectado e regravado em `state.orchestrator`; a tabela
  só recomenda. `apply_overrides_to_profile` e `validate_profile` recusam o override nesses
  papéis citando D2/D6.
- O override é aplicado sobre o perfil resolvido e revalidado por `sk_state.validate_profile`
  (regras de papel/runner e metadados de família) **e** pela validação de modelo/esforço que cada
  runner já expõe (`check_model` em `sk_<runner>_runner.py`). No runner OpenCode o esforço
  (variante) precisa estar em `low|medium|high|xhigh|max`; o catálogo do OpenCode no probe
  continua sendo a fonte final do modelo escolhido. O papel gravado no perfil fica com
  `override: true` e `override_reason: "<texto do autor>"`; papel inexistente, campo/runner
  inválido ou validação do runner recusada falham fechado (saída 2 citando a chave, sem gravar
  run). A tabela e o adaptador nunca são alterados.
- **Família desconhecida:** modelo que não é `deepseek`/`glm`/`gpt`/`claude`/`muse`/`gemini` é
  aceito no override **quando o papel declara `runner` e a validação desse runner aprova o
  modelo/esforço**; no harness `opencode`, o override nativo (sem `runner`) também é aceito
  quando o `check_model` do OpenCode aprova modelo/esforço (`runner: opencode` continua
  recusado dentro do harness `opencode`, que só aceita papéis nativos). O perfil grava a
  família como `unknown:<prefixo>` (primeiro segmento alfanumérico do nome do modelo, sem
  provider: `foo-1.0` → `unknown:foo`). Sem runner declarado fora do harness `opencode`, ou se
  o runner recusar o modelo/esforço, o override falha fechado.
- **Diversidade de famílias:** sugira modelos de famílias distintas para implementador,
  revisor e árbitro; é uma recomendação, não uma restrição. A escolha do autor pode repetir
  famílias, inclusive `unknown:<prefixo>`, respeitando as validações do runner.
- `init` com override (`--profile-file` contendo o perfil resolvido ou `--override`/
  `--override-file`/`--override-reason` direto) **sempre grava** o perfil efetivo em
  `state.profile`; run sem perfil só existe como legado já gravado e segue legível. A
  confirmação do pré-voo (e o `confirm-resume`) mostra cada papel com `override: true` marcado
  `(só neste run)` com o motivo.

### Override por repositório

No `$CANONICAL/.skipper.toml` a seção efetiva é `[agents.<harness>.<normal|complexo>.<papel>]`
(não existe `[profiles]` no adaptador atual), com os campos `model`, `effort` e, opcionalmente,
`runner`: `runner = ""` remove o runner (papel nativo); omitir o campo preserva o valor da tabela.
O adaptador aceita só esses campos; chave de harness/nível/papel/campo desconhecida, valor vazio
ou incompatibilidade de runner falham fechado (saída 2 citando a chave). `sk_config.py --repo
"$CANONICAL"` valida a seção no pré-voo. Modelo indisponível nunca é trocado em silêncio: a
indisponibilidade é tratada por § Falha (ou fallback pré-autorizado no nível normal). Runs antigos
continuam lendo o `state.profile` que gravaram.

### D2/D6 — orquestrador efetivo

O orquestrador efetivo é a sessão atual com o modelo/esforço que o autor escolheu (D6). A tabela
traz o **recomendado**, não uma imposição; `sk_profiles.py show`/`check-orchestrator` tratam o
orquestrador da tabela como recomendado. Em **toda invocação manual** — run novo (antes do `init`,
que exige `--model`/`--effort` e os grava em `state.orchestrator`) e `continuar` — detecte o
modelo/esforço efetivo pela referência do harness e regrave o orquestrador. No pré-voo, depois de
resolver o perfil e antes do `init`, rode:

```bash
python3 "$SKIPPER_DIR/scripts/sk_profiles.py" check-orchestrator --harness "<harness>" \
  --model "<modelo efetivo>" --effort "<esforço efetivo>" [--queue-has-complexo] \
  --repo "$CANONICAL"
```

No run já existente (`continuar`), depois da reconciliação e antes de agir, chame:

```bash
python3 "$SKIPPER_DIR/scripts/sk_state.py" orchestrator --run "$RUN_DIR" \
  --harness "<harness>" --session "<sessão>" \
  --model "<modelo efetivo>" --effort "<esforço efetivo>"
```

O comando regrava `state.orchestrator` (com `effort`) e loga a troca (de → para); nada no
motor, relatório ou métricas lê o orquestrador de outro lugar que não `state.orchestrator`, e
restrições do run nunca citam o orquestrador.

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
- `init` exige `--effort` (e grava `harness`/`session_id`/`model`/`effort` em `state.orchestrator`);
  com `--harness codex` exige também `--profile-file` (perfil confirmado), mas o `--model` gravado é o
  efetivo da sessão, como nos demais harnesses — divergência do orquestrador recomendado da tabela
  vira aviso no `check-orchestrator` (D2/D6). `init` também aceita `--override`, `--override-file`
  e `--override-reason`: quando há override (do run ou do adaptador), o perfil efetivo é resolvido
  e gravado em `state.profile` mesmo sem `--profile-file`; nunca cria run sem perfil nesse caso, e
  runs legados sem perfil continuam legíveis (`confirm-resume` mostra o override marcado
  `(só neste run)` com o motivo). `--harness dsh` grava `dsh` real; Muse orquestrador
  grava `muse` e usa `harness-muse.md` (probes, retomada e cota).

### Orquestrador único do run

Quando a fila mistura unidades que pedem orquestradores diferentes (por exemplo, unidades normais
e complexas cujos `roles.orchestrator` e `roles.orchestrator_risk` do perfil resolvido diferem em
modelo ou esforço), a pergunta é feita **uma vez** no pré-voo; depois da confirmação vale para o
run inteiro, sem nova pergunta e sem troca de sessão entre unidades.

1. **Levante o orquestrador que cada unidade pede.** O nível de cada unidade (`normal` ou
   `complexo` por `queue[i].risk`/marcadores) seleciona `roles.orchestrator` ou
   `roles.orchestrator_risk` no perfil resolvido; um pedido explícito do autor na confirmação entra
   como escolha para o run. Fila homogênea (ou com specs iguais nos dois níveis) não precisa da
   opção.
2. **Escolha o mais forte.** Compare `model` pela ordem `[rank]` de `profiles/agents.toml`; no mesmo
   modelo/rank vence o esforço maior (`low < medium < high < xhigh < max`). Modelos fora da ordem ou
   candidatos que a ordem documentada não permite comparar → pergunte ao autor; não decida sozinho.
3. **Mostre na confirmação** quais unidades pedem cada orquestrador e qual vale para o run; o autor
   confirma ou escolhe outro arranjo. No Codex há default pronto que aplica o orquestrador de risco
   ao run inteiro:

   ```bash
   python3 "$SKIPPER_DIR/scripts/sk_codex_profile.py" defaults --run-wide-orchestrator
   ```

   Ele emite o perfil com `"orchestrator_scope": "run"`, `roles.orchestrator` e
   `roles.orchestrator_risk` iguais ao escolhido. Nos demais harnesses, grave no perfil confirmado
   `"orchestrator_scope": "run"` e os dois papéis `orchestrator`/`orchestrator_risk` iguais ao
   orquestrador escolhido.
4. **Validação no `init`.** `sk_state.validate_profile` só aceita `orchestrator_scope == "run"`,
   exige `roles.orchestrator` e exige que `roles.orchestrator_risk`, quando existir, seja idêntico a
   `roles.orchestrator` (mesmo modelo/esforço/runner). Com o escopo gravado no estado, a seleção de
   papéis usa esse orquestrador para todas as unidades (no Codex, `sk_codex_profile.py roles`).
5. **Sessão antes do `init`.** Se a sessão atual não estiver no modelo/esforço do orquestrador único
   escolhido, peça ao autor que troque modelo/esforço na sessão **antes** do `init`. Nunca troque a
   sessão por conta própria; o `init` grava o `--model`/`--effort` efetivos da sessão (a tabela só
   recomenda, D6).
6. **Recusa ao orquestrador único.** O autor pode recusar: nesse caso não grave
   `orchestrator_scope` e cada unidade continua usando o orquestrador do seu nível
   (`orchestrator`/`orchestrator_risk`). Ao chegar a uma unidade cujo orquestrador difere da sessão
   atual (no Codex, `sk_codex_profile.py session --run "$RUN_DIR" --unit <ID>` confirma o efetivo
   esperado), registre `waiting_user` (`reason: "other"`) pedindo ao autor que troque
   modelo/esforço nesta conversa; depois da troca verificada, retome do checkpoint. Em perfil
   legado sem `orchestrator_risk`, o papel base vale para todos os níveis.

### Diversidade de famílias entre papéis

Sugira famílias distintas para implementador, revisor e árbitro em cada nível, para obter
perspectivas independentes. A tabela fornece recomendações, não obrigações: aceite a escolha
do autor mesmo quando os papéis compartilham família. No pré-voo, se a tabela repetir
famílias, apresente alternativas concretas com runner e esforço válidos, sem aplicá-las sem a
escolha do autor: no Claude normal, árbitro `gpt-6.2-sol` `high` pelo runner `codex`; no
Claude complexo, árbitro `opencode-go/deepseek-v4.1-flash` `high` pelo runner `opencode`; no
Codex complexo, árbitro `claude-opus-5-5` `high` pelo runner `antigravity`. Sugira também
alternativas para outros perfis personalizados que repitam famílias. O orquestrador continua
sendo a sessão efetiva. Os modelos e esforços continuam sujeitos às regras do runner; famílias
desconhecidas exigem override validado conforme a seção acima.

## Fallback de capacidade

Só troque de implementador por **capacidade** quando o perfil confirmado tiver
`implementer_fallback` (somente nível normal) e o autor tiver pré-autorizado o fallback na
confirmação do run. Unidade complexa nunca usa fallback: usa `implementer_risk` e, se este falhar
por capacidade, vai a `waiting_user`. O gatilho, o registro e o retorno ao papel primário estão na
referência do harness/runner (por exemplo `harness-claude.md` § Fallback do implementador e
`runner-opencode.md` § Falha de capacidade). Saída `4` com `limit` e `reset_at` conhecido (limite/
cota no meio do passo) **não** dispara fallback: registre a espera com `sk_state.py wait-limit` e
retome o mesmo passo/papel/modelo no reset (guia em `cotas-e-pausa.md` § Limite/cota no meio do
passo); o teto de espera excedido vira pergunta ao autor. `verification.match: false`,
sandbox/agente ausente ou política divergente **não** são falha de capacidade: pare com
`waiting_user` (§ Falha) e não troque modelo.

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
Claude Code (transcrição do orquestrador/subagente; `claude-native`/`claude-cli-*` contam como
Claude e rodada sem transcript vira `n/d` com aviso), OpenCode (`step_finish` em `evidence/` ou
`session export`), Codex (`token_count` do rollout ou eventos do runner), Muse (`session.jsonl`),
DSH (`status`/`step_end usage` do `dsh --json` em `evidence/` ou `assistant/message usage` em
`session.v4.jsonl.zstd`, somando todas as execuções da sessão `session-<uuid>`). Registre em
`queue[i].agents` `role`, `runner`, `session`, `model`, `effort`, `started_at`, `ended_at` e
`result_file` (e `call` quando for árbitro); runner Muse/DSH sem sessão no estado também usam o
fim do agente para atribuição. Rodadas rev/fix e a reconstrução de revisores sem entrada em
`queue[i].agents` seguem a regra de `runbook-execucao.md` §6.7.
