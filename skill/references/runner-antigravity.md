# Runner Antigravity (Gemini e Claude via `agy`)

Papel com `runner: antigravity` no perfil roda no **Antigravity CLI** (`agy`), com os modelos
expostos pelo CLI — hoje Gemini (`gemini-*`) e Claude (`claude-opus-5-5`, `claude-sonnet-5-5`).
Vale em **qualquer harness** e em **qualquer papel externo**: implementador
(`implementer`, `implementer_risk`, `implementer_fallback`), revisor (`reviewer`,
`reviewer_risk`) e árbitro (`arbiter`, `arbiter_risk`). Nunca o orquestrador. Os perfis default de
DSH, Codex, OpenCode, Muse e Antigravity usam este runner em parte dos papéis (Helium, Opus e
Sonnet; ver a tabela em `profiles/agents.toml`). Com `--run` nos harnesses Codex, DSH, Muse e
Antigravity, o runner recusa (saída `2`) papel que não corresponde ao risco da unidade.

## Perfil

```toml
[agents.dsh.complexo.arbiter]
model = "claude-opus-5-5"   # modelo BASE (sem -low/-medium/-high/-xhigh)
effort = "medium"           # Gemini: low|medium|high|xhigh · Claude Opus/Sonnet: low|medium|high
runner = "antigravity"
```

- O nome com sufixo de esforço (`gemini-4-hydrogen-xhigh`, `claude-opus-5-5-medium`) é recusado:
  o `agy` rejeita sufixo + `--effort`. Descubra os modelos com `agy models` (use o prefixo antes
  do último sufixo de esforço).
- Família: `gemini-*` é `gemini`, `claude-*` é `claude`. Famílias distintas são recomendadas, mas não obrigatórias.
- No DSH, o árbitro Opus usa `runner: antigravity` (CLI `agy`), não o runner `claude` do OpenCode
  nem o Opus nativo do harness Claude Code.

## Comandos

```bash
# antes do init: confere CLI, login e modelo/esforço
python3 "$SKIPPER_DIR/scripts/sk_antigravity_runner.py" probe --model gemini-helium --effort high
python3 "$SKIPPER_DIR/scripts/sk_antigravity_runner.py" probe --model claude-opus-5-5 --effort medium

# papel do perfil do run (ou --model/--effort explícitos no lugar de --run)
python3 "$SKIPPER_DIR/scripts/sk_antigravity_runner.py" run --run "$RUN_DIR" --role arbiter \
  --unit <ID> --worktree <WT> --prompt-file <prompt.md> --out-dir "$RUN_DIR/evidence"
```

- Com `--run`, o modelo/esforço vêm do papel no perfil confirmado via
  `sk_profiles.state_role_spec` (mesma validação do runner DSH; perfil legado sem `arbiter_risk`
  cai em `arbiter`); o papel precisa ter `runner: antigravity`.
- **Implementador/corretor:** `--mode auto` (edita e roda shell). A correção continua a sessão
  com `--conversation <conversation_id>` devolvido pela execução anterior.
- **Revisor/árbitro:** `--mode plan`, sessão nova por chamada (`--conversation` é recusado); a
  execução **falha** se HEAD, branch ou arquivos sujos da worktree mudarem.
- Sempre com `--dangerously-skip-permissions`: em headless o `agy` nega shell sem pedir
  (resposta vazia + `denied_actions`). Ação negada é falha da execução.
- `--add-dir` recebe automaticamente o `git-common-dir` (commits em worktree).
- O runner não injeta preâmbulo: o prompt deve começar pelo preâmbulo de
  `sk_preamble.py show --config <toml> --role <papel> --harness <h> --model <modelo> --runner antigravity` quando o
  adaptador exigir trailer/limites. O trailer de commit vem de `[commit].trailer_template` do
  adaptador, com o modelo real do papel; o runner não fixa um trailer próprio.
- **Revisão final Android:** passe `--delivery-file <json>` com `{review_id, candidate}` da
  tentativa aberta por `review-final --start`; o runner grava `*-final-result.json` no formato
  aceito por `review-final --finish --result`.
- Saída: `0` ok, `1` falha (status do `agy`, resposta vazia ou worktree alterada por papel
  somente leitura), `2` uso/capacidade, `4` limite/cota detectado (`status: failed`, campo
  `limit` na evidência e no JSON de saída; o `probe` também devolve `limit` e sai `4`).
  Evidência em `antigravity-<unidade>-<papel>-<ts>.json` (`conversation_id`, `usage`, git
  antes/depois, `limit`) e texto final em `.md`.

## Limites conhecidos

- O JSON do `agy` não informa o modelo efetivo: a verificação registra o modelo **pedido** +
  `status: SUCCESS` (`verification.method = requested-model+agy-status`).
- **Sem guarda preventiva de cota nem pausa** antes de estourar a cota (decisão do autor,
  2026-12-19). Se a cota estourar no meio da chamada, o runner classifica a assinatura
  (`status: ERROR` com `Individual quota reached... Resets in 163h43m41s.` no stdout ou
  `AGY_ERROR`/`RESOURCE_EXHAUSTED` 429 no stderr) pelo `sk_quota.classify_limit`, grava
  `limit` (`kind: quota`, `provider: antigravity`, `reset_at` relativo convertido para ISO com
  timezone) e sai `4` para o orquestrador registrar a espera pelo reset (`wait-limit`) em vez
  de falha genérica; só a fonte de erro do provedor (`status`/`error` do `agy` ou stderr do
  CLI) entra no classificador — `response`/relatório do agente e problemas locais (somente
  leitura violada, ação negada) nunca viram limite. Trate pelo runbook §3 e por
  [`cotas-e-pausa.md`](cotas-e-pausa.md) § Limite/cota no meio do passo.
