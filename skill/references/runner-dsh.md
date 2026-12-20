# Runner DSH — papéis externos no DSH headless

Leia se o perfil do run tem `runner: dsh` em algum papel. Leia junto a referência do harness
orquestrador ([`harness-claude.md`](harness-claude.md), [`harness-codex.md`](harness-codex.md),
[`harness-opencode.md`](harness-opencode.md), [`harness-dsh.md`](harness-dsh.md) ou
[`harness-muse.md`](harness-muse.md)) e a parte comum
[`harness-e-modelos.md`](harness-e-modelos.md). Use `S="$SKIPPER_DIR/scripts"`.

## Papéis aceitos e perfil

O validador aceita `runner: dsh` em **qualquer papel externo** — nunca em
`orchestrator`/`orchestrator_risk` — e em qualquer harness orquestrador: `implementer`,
`implementer_risk`, `implementer_fallback`, `reviewer`, `reviewer_risk`, `arbiter` e
`arbiter_risk`. Nenhum default da tabela usa o runner: só vale com spec explícita (override do
adaptador ou perfil confirmado).

O modelo segue o formato `provider/model` do DSH/Paseo (como no runner OpenCode): na base,
`opencode-go/deepseek-v4.1-flash` (DeepSeek V4.1 Flash) e `opencode-go/glm-5.3` (GLM-5.3). O
esforço válido é `low`, `medium`, `high`, `xhigh` ou `max` (o default DSH da base usa `max`,
`medium` e `high`). Exemplo de override para o revisor no Claude Code:

```toml
[agents.claude.normal.reviewer]
model = "opencode-go/glm-5.3"
effort = "high"
runner = "dsh"
```

A regra de família continua valendo (revisor/árbitro não podem ser da família do implementador,
usando o sufixo do modelo: `deepseek`, `glm`, `gpt`, `claude`, `muse`, `gemini`). O
`init`/`validate_profile` recusa `runner: dsh` em orquestrador, com modelo sem `provider/model`
ou com esforço fora da lista; o runner repete a recusa (saída 2) e exige que o papel do perfil
confirmado tenha `runner: dsh`.

O DSH headless não aceita flags de modelo/esforço: o modelo real é aplicado pelo overlay YAML
passado em `--patch` (por exemplo o patch do provider/modelo/esforço do papel). O caminho do
patch é **parâmetro/config** do run, nunca caminho fixo no repositório do Skipper; o runner
valida que o arquivo existe, repassa `--patch <arquivo>` ao `dsh` e registra na evidência o
modelo/esforço **pedidos** (o stream do DSH não informa o modelo efetivo). `--patch` é
**obrigatório** no `run` e no `probe` quando há modelo/esforço (`--run` ou
`--model/--effort`); sem ele o runner recusa com saída `2` (só o `probe` mínimo, sem
modelo/esforço, dispensa o patch). A evidência nunca registra `verification.match: true` sem
overlay aplicado.

## Probe antes do `init`

```bash
python3 "$S/sk_dsh_runner.py" probe --model opencode-go/deepseek-v4.1-flash --effort max --patch "$PATCH"
# com o run já criado (lê modelo/esforço do papel no state.profile):
python3 "$S/sk_dsh_runner.py" probe --run "$RUN_DIR" --role reviewer --patch "$PATCH"
```

`probe` confere que o `dsh` está instalado (no `PATH` ou em `SKIPPER_DSH`) e roda uma execução
mínima `dsh --profile headless [--patch "$PATCH"] --json --permission-mode read-only
--approval-policy never`, em diretório temporário (ou em `--worktree`, quando informada),
pedindo apenas `OK`. Exige evento `final` com `reason.kind == "completed"` e texto contendo
`OK` e processo sem erro. Sem `--run` nem `--model/--effort`, só confere o binário e a execução
mínima (sem patch); com qualquer um deles, `--patch` é obrigatório. Saída `0` com `status: ok`
libera; `1` é falha de execução/resposta; `2` é uso/perfil inválido. `ok: false` ou saída `2`
é erro de capacidade/perfil: mostre o check que falhou e peça decisão ao autor, sem trocar
modelo sozinho.

## Invocação do `run`

O runner executa, na worktree da unidade:

```text
dsh --profile headless --patch <patch.yml> --json [--session-id <id>] \
  --permission-mode <workspace-write|read-only> --approval-policy never \
  [--add-dir <git-common-dir> [--add-dir <extra>]...] -
```

O prompt é o arquivo de `--prompt-file` enviado pelo **stdin** (`-`), nunca no argv. Em papéis
de escrita (`workspace-write`), o `git-common-dir` da worktree entra automaticamente em
`--add-dir` (commits/estado do Git), mais os `--add-dir` explícitos; em papéis somente leitura
nenhum `--add-dir` é passado e `--add-dir` explícito é recusado com saída `2`. Todas as
execuções usam `--approval-policy never` e `--patch` obrigatório.

### Implementador e corretor (escrita)

```bash
python3 "$S/sk_dsh_runner.py" run --run "$RUN_DIR" --role implementer --unit <ID> \
  --worktree "$WT" --prompt-file "$RUN_DIR/prompts/<ID>-coder.md" \
  --patch "$PATCH" --out-dir "$RUN_DIR/evidence"
# correção: mesma sessão devolvida no sessionId da evidência/topo do run
python3 "$S/sk_dsh_runner.py" run --run "$RUN_DIR" --role implementer --unit <ID> \
  --worktree "$WT" --session-id <session-...> \
  --prompt-file "$RUN_DIR/prompts/<ID>-fixer.md" \
  --patch "$PATCH" --out-dir "$RUN_DIR/evidence"
```

- Papéis: `implementer`, `implementer_risk` ou `implementer_fallback`.
- Modo: `--permission-mode workspace-write`. O implementador cria a sessão quando
  `--session-id` não é passado; o DSH informa o ID no primeiro evento com `sessionId`/`session_id`
  (o primeiro evento `session`). A **correção continua a mesma sessão do implementador** passando
  `--session-id <sessionId>` (o DSH adota a sessão persistida e recusa ID inexistente ou de outra
  worktree). Se a sessão foi perdida, abra sessão nova com o estado real da worktree.
- O runner não injeta preâmbulo nem altera o prompt: monte o prompt do template do papel
  (Coder/Fixer em `handoff-templates.md`) com o preâmbulo/trailer do adaptador quando o harness
  exigir. O trailer de commit do implementador no DSH é
  `Co-Authored-By: DSH <modelo> <noreply@deepseek.com>` (modelo real do papel; o
  `commit.trailer_template` do adaptador manda). Exija árvore limpa e `## Relatório final` no
  texto final antes de abrir revisão ou publicar (a checagem de entrega é do orquestrador).
- Registre em `queue[i].agents` `role`, `runner: "dsh"`, `session` (= `sessionId`), `model`,
  `effort`, `started_at`, `ended_at` e `result_file` (evidência `.json`), como nas métricas do
  DSH.

### Revisor e árbitro (somente leitura)

```bash
python3 "$S/sk_dsh_runner.py" run --run "$RUN_DIR" --role reviewer --unit <ID> \
  --worktree "$WT" --prompt-file "$RUN_DIR/prompts/<ID>-review-r1.md" \
  --patch "$PATCH" --out-dir "$RUN_DIR/evidence"
# árbitro (ex.: normal Sol high ou risco GLM high pelo perfil):
python3 "$S/sk_dsh_runner.py" run --run "$RUN_DIR" --role arbiter_risk --unit <ID> \
  --worktree "$WT" --prompt-file "$RUN_DIR/prompts/<ID>-arbiter.md" \
  --patch "$PATCH" --out-dir "$RUN_DIR/evidence"
```

- Papéis: `reviewer`, `reviewer_risk`, `arbiter`, `arbiter_risk`.
- Modo: `--permission-mode read-only`; **sessão nova sempre** — `--session-id` é recusado
  (saída 2); `--add-dir` também é recusado (saída 2) e o `git-common-dir` não é passado. Não
  reutilize sessão entre rodadas/chamadas de revisão/arbitragem.
- A worktree é fotografada antes/depois (`head`, `branch`, `dirty_files`/`dirty_paths` e
  `dirty_hashes`, o SHA-256 do conteúdo dos arquivos sujos/não rastreados); qualquer mudança de
  HEAD, branch, arquivo sujo ou conteúdo de arquivo já sujo invalida a execução (`status:
  failed`, saída `1`) e é reportada no problema `papel somente leitura alterou a worktree`.
  Worktree suja antes do início aparece em `git_before` (e reprova a prova de `review-final`).

## Evidência, entrega e saída

Em `--out-dir` (padrão: diretório pai da worktree), por execução:

- `dsh-<unidade>-<papel>-<timestamp>.events.jsonl` — stream JSONL bruto do `dsh --json` (o
  evento `session` com `sessionId` alimenta `sk_metrics.py collect`);
- `dsh-<unidade>-<papel>-<timestamp>.md` — texto do evento `final` (`text`/`content`);
- `dsh-<unidade>-<papel>-<timestamp>.json` — evidência com `sessionId`, `status`, `role`,
  `unit`, `model_requested`, `effort_requested`, `mode`, `patch`, `argv` (sem prompt),
  `started_at`/`finished_at`/`elapsed_seconds`, `git_before`/`git` (com `dirty_hashes`),
  `usage` agregado com o parser de eventos do `sk_metrics.py`, `problems`, `verification`
  (`match` — só verdadeiro com `--patch` aplicado, final `completed`, sem problemas —, método
  `requested-model+dsh-final`, modelo/esforço pedidos) e `final_text`;
- com `--delivery-file <json>` (`{review_id, candidate}` da tentativa aberta por
  `review-final --start`), `dsh-<unidade>-<papel>-<timestamp>-final-result.json` com a evidência
  mais o campo `delivery`, aceito por `review-final --finish --result` (mesmo formato do runner
  Antigravity).

Saída: `0` quando o processo do `dsh` termina sem erro, há evento `final` com
`reason.kind == "completed"` e texto não vazio, há `sessionId` e (nos papéis somente leitura) a
worktree ficou inalterada; `1` em falha (sem evento `final`, `reason` ausente ou `kind`
diferente de `completed`, relatório vazio, código de saída diferente de zero, timeout ou
worktree alterada por papel somente leitura — inclusive conteúdo de arquivo já sujo); `2` em
uso ou perfil inválido (inclusive `--run` sem `runner: dsh` no papel, `--session-id` ou
`--add-dir` em revisor/árbitro, `--patch` ausente onde é obrigatório, modelo/esforço inválidos
ou prompt/delivery inválidos); `4` em limite/cota detectado no stream/stderr (`status: failed`,
`limit` na evidência e no JSON de saída; o `probe` também devolve `limit` e sai `4`).
`--dry-run` imprime argv, cwd, modo e tag sem executar nem gravar evidência.

## Limites conhecidos

- **Modelo efetivo não é observável no stream**: o DSH headless não tem flag de modelo/esforço e
  o evento `final` não traz o modelo aplicado; a evidência registra o modelo/esforço **pedidos**
  e o overlay `--patch` é a configuração que os aplica. Divergência de modelo/esforço do perfil
  ou do patch é falha de perfil (`waiting_user`), nunca troca silenciosa.
- O `--patch` deve ser fornecido pelo run/adaptador (obrigatório no `run` e no `probe` com
  modelo/esforço); ele não é versionado no repositório do Skipper nem tem caminho privado
  embutido no código.
- Sem guarda preventiva de cota nem pausa automática antes de estourar cota (mesmo limite do
  runner Antigravity). Limite/cota que estoura no meio da execução é classificado pelo
  `sk_quota.classify_limit` só a partir de eventos de erro do provedor, do `reason` de falha do
  `final` (sem `text`/`content`) e do stderr (com `provider: dsh`); texto final/relatório do
  agente, eventos sem tipo de erro e problemas locais não classificam. Grava `limit` na evidência
  e sai `4`; o orquestrador registra a espera pelo reset com `wait-limit` e relança o mesmo
  passo/papel/modelo/sessão (runbook §3 e [`cotas-e-pausa.md`](cotas-e-pausa.md)). Erros sem
  assinatura de limite continuam falha genérica (`1`).
- O stream `--json` do DSH é uma projeção com limites (o `final` é lossless; os demais eventos
  têm teto de bytes). O runner grava o stream bruto e não tenta reconstruir a sessão.
- A adoção por `--session-id` exige a mesma worktree/cwd; a sessão não é retomada por outro
  diretório. Revisor/árbitro nunca retomam sessão.
- Timeout (`--timeout-minutes`, padrão 120) encerra o processo filho e marca a execução como
  `failed`; evidência parcial dos eventos já emitidos é preservada.
