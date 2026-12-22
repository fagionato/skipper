# Bugs com etapas opcionais

Variáveis dos comandos: `S="$SKIPPER_DIR/scripts"` (ver `../SKILL.md` §0).

Leia somente quando o autor pedir execução em etapas de um bug ou confirmar um plano de
etapas no pré-voo. O padrão continua sendo **uma leva por bug**: sem `execution_plan`,
nada muda. A existência de um relatório longo ou a classificação de risco não ativa esta
opção por si só; o autor pode pedir explicitamente uma leva mesmo que o relatório sugira
etapas.

Os checkpoints vivem em `queue[i].execution_plan` no `state.json` (schema em
`state-e-retomada.md`) e são operados por `sk_state.py steps-plan` e `sk_state.py step`.
O esquema de etapas **não** cria unidades/IDs fictícios e não altera o escopo do run. Os IDs de bug seguem o padrão do parser do adaptador (não invente IDs); o `steps-plan`/`step`
exigem atualmente uma unidade de bug cujo ID canônico começa por `BUG-`. Use o ID devolvido pelo envelope.

## Preparação

1. No pré-voo, confirme com o autor: ordem das etapas, objetivo/título de cada uma,
   critérios e testes, limites, e qual é a etapa final de integração. O plano aprovado é
   referência de trabalho; use IDs curtos (ex.: `E1`, `E2`, `E3`), sem reutilizar o ID do
   bug com sufixo como unidade em scripts.
2. Depois do `init` normal e **antes de iniciar a unidade** (status `pending`/`partial`),
   registre o plano em um arquivo no run, uma lista JSON de objetos com exatamente
   `id`, `title` e `briefing` (todos textos não vazios; `id` casa
   `[A-Za-z][A-Za-z0-9_-]*`; sem campos de runtime):

   ```json
   [
     {"id": "E1", "title": "<título da etapa>", "briefing": "<escopo, critérios, limites e contrato desta etapa>"},
     {"id": "E2", "title": "<integração>", "briefing": "<validação integral, contratos acumulados e matriz de critérios>"}
   ]
   ```

   ```bash
   python3 "$S/sk_state.py" steps-plan --run "$RUN_DIR" --unit "<BUG-NNN>" \
     --file "$RUN_DIR/etapas-<BUG-NNN>.json"
   python3 "$S/sk_state.py" step --run "$RUN_DIR" --unit "<BUG-NNN>" --action current
   ```

   O helper valida a lista e o formato, rejeita ID repetido/campo extra/etapa fora de
   forma e só registra em bug (`BUG-*`) pertencente à fila, antes do início. Reaplicar o
   mesmo plano é idempotente e preserva o progresso; qualquer alteração/omissão do plano
   registrado é recusada ("plano já registrado; não substituir etapas nem apagar
   checkpoints"). O plano não fica preso a um único pipeline: `steps` recebe
   `entry_sha`/`exit_sha`, `agents`, `findings`, `rounds`, `evidence`, `handoff` e status
   `pending|implementing|review|fixing|verifying|completed`, com `current_step`.
   `step --action current` é somente leitura (pode ser consultado inclusive em
   `waiting_user`/`error`); sem plano, os comandos de etapa recusam.

## Pipeline dentro do bug

Crie/reconcilie **uma** branch/worktree pelo fluxo normal (`sk_unit.py open --unit
"<BUG-NNN>" --kind bug`) e mantenha `current_us` com o ID real do bug. Para cada etapa, na
ordem:

1. **Conferir a base da etapa.** Confira branch registrada, HEAD e worktree limpa. O
   primeiro passo registra o SHA base da etapa e a transição `pending → implementing`:

   ```bash
   python3 "$S/sk_state.py" step --run "$RUN_DIR" --unit "<BUG-NNN>" \
     --step "<E1>" --action start --commit "<SHA completo de 40 hex>"
   ```

   `--commit` é obrigatório e tem de ser o SHA completo conferido na worktree. Monte um
   briefing curto da etapa com o relatório/contrato anterior, critérios, limites e
   evidências; use o perfil por risco confirmado do run (papéis `_risk` em unidade
   complexa; `runbook-execucao.md` §0).
2. **Implementador novo por etapa**, com contexto frio (não reutilize a sessão do
   implementador de outra etapa). Ele entrega testes junto do código e não marca o bug
   resolvido, não edita o documento de especificação e não abre PR. Use o handoff do
   `runbook-execucao.md` §3, com o briefing da etapa e o caminho da worktree; em Android,
   o brief do pacote continua valendo.
3. **Revisor novo por rodada**, com escopo incremental mas sem limitar a regressão:

   Nos modos `shadow`/`convergence` (padrão D18), **reserve antes** de lançar o revisor com
   `sk_state.py review-begin --run "$RUN_DIR" --unit "<BUG-NNN>#<ETAPA>"` (e
   `review-bind`), grave o relatório versionado com `sk_unit.py review-report --run
   "$RUN_DIR" --unit "<BUG-NNN>" --step "<E1>" --round <N> --text-file <F>` (com a seção
   `## Achados (estruturado)`) e finalize com `step --action review` (que reaproveita a rodada
   reservada, valida o `reviewer-id` e o bloco estruturado quando ainda não gravado, incrementa
   `steps[j].rounds.review` e leva a etapa a `review`). Para renderizar o prompt da etapa em
   rodada 2+, passe `--unit "<BUG-NNN>" --step "<E1>"` (ou `--unit "<BUG-NNN>#<E1>"`) ao
   `sk_handoff.py render`.

   ```bash
   python3 "$S/sk_state.py" step --run "$RUN_DIR" --unit "<BUG-NNN>" --step "<E1>" \
     --action review --reviewer-id "<id de sessão novo>" \
     --report "<arquivo do relatório>" --review-result approved|changes
   ```

   O action `review` só é aceito a partir de `implementing`/`fixing`; internamente reserva
   (ou reaproveita rodada aberta, exigindo o mesmo `reviewer-id`), vincula e conclui uma
   rodada de revisão na chave `<BUG-NNN>#<ETAPA>`, guarda o SHA-256 do relatório e o
   resultado imutável, incrementa `steps[j].rounds.review` e leva a etapa a `review`. O
   revisor recebe o diff incremental `entry_sha..HEAD` e os contratos afetados; na etapa de
   integração final, revise também `base_main..HEAD`. Pode ler dependências anteriores, mas o
   diff incremental não limita a análise de regressão. Cada rodada é um revisor novo (o
   `reviewer-id` não pode se repetir na mesma chave `BUG#ETAPA`, mesmo entre ciclos).
4. **Triagem normal pelo orquestrador** (`runbook-execucao.md` §4): registre agentes em
   `queue[i].execution_plan.steps[j].agents` (e o índice geral `queue[i].agents`) via
   `sk_state.py push`/`set`. Em `review_mode = "budget"`, grave achados em
   `execution_plan.steps[j].findings` via `push`/`set`; nos modos `shadow`/`convergence`
   (padrão), **use exclusivamente** `sk_state.py review-triage --run "$RUN_DIR" --unit
   "<BUG-NNN>#<ETAPA>" --round <N> --findings-file <json>` (protegido; projeta em
   `steps[j].findings` e recusa `push`/`set` direto). Não edite `steps[j].rounds` por
   `set`/`push` (protegido). Com achados aceitos:

   ```bash
   python3 "$S/sk_state.py" step --run "$RUN_DIR" --unit "<BUG-NNN>" --step "<E1>" \
     --action fix [--author-approved "<texto literal do autor>"]
   ```

   `fix` é aceito a partir de `review`/`verifying`, verifica o orçamento/disjuntores da chave
   `BUG#ETAPA` (em `convergence` com árbitro, persiste `B4` quando além do orçamento sem
   ticket) e leva a etapa a `fixing`; a correção volta ao **mesmo implementador daquela
   etapa**, depois `review` com outro revisor e incremento de `rounds.fix`. Os comandos
   `converge`, `review-structural-verdict` e `review-structural-block` aceitam
   `--unit "<BUG-NNN>#<ETAPA>"` (ou `--unit "<BUG-NNN>" --key "<BUG-NNN>#<ETAPA>"`).
   No modo `budget` (ou `convergence` sem árbitro), a rodada extra exige pergunta dedicada
   `review_extra` (`sk_state.py ask-extra-round --run "$RUN_DIR" --unit "<BUG-NNN>" --step
   "<E1>" --round 3`) e `--author-approved` igual à resposta literal gravada (D7). Em
   `convergence` com árbitro, rodadas `budget+1..review_hard_cap` usam ticket válido de
   `converge`; disjuntores seguem `arbiter_structural` (`LOCAL|ESTRUTURAL|AUTOR`). Orçamento
   todo esgotado grava `error` com `step: review_limit` e `unit: BUG-NNN#ETAPA` — trate pelo
   protocolo `error`/`resume --diagnosis-file` (`state-e-retomada.md`).
5. **Verificação da etapa pelo orquestrador:**

   ```bash
   python3 "$S/sk_state.py" step --run "$RUN_DIR" --unit "<BUG-NNN>" --step "<E1>" \
     --action verify
   ```

   `verify` só é aceito a partir de `review` e leva a etapa a `verifying`. Confira
   critérios/testes da etapa, rode o gate proporcional ao perfil/plataforma
   (`runbook-execucao.md` §5) e atualize o documento canônico quando houver aprendizado
   real. Deixe commits e worktree limpa. Grave um **handoff durável** (seção do
   `CONTEXTO.md`/`RUN_LOG.md` ou arquivo no run) com APIs reais, SHAs, testes/resultados,
   logs e pendências para a etapa sucessora; não carregue todos os fontes/logs no próximo
   prompt.
6. **Concluir a etapa** (o helper exige valores, mas você confere conteúdo, commits e
   limpeza; não é executor de testes nem verificador Git):

   ```bash
   python3 "$S/sk_state.py" step --run "$RUN_DIR" --unit "<BUG-NNN>" --step "<E1>" \
     --action complete --commit "<SHA completo de 40 hex>" \
     --evidence "<referência durável dos resultados>" --handoff "<referência durável do handoff>"
   ```

   `complete` aceita só a partir de `verifying`; grava `exit_sha`, `evidence` e `handoff`
   na etapa, marca-a `completed`, zera `current_step` (ou define a próxima), deixa a
   unidade `verifying` e `current_us` no bug. Referências podem ser seções de
   `CONTEXTO.md`/`RUN_LOG.md` ou arquivos duráveis do run. Depois, consulte `current`,
   **publique os commits com o portão normal** (`sk_unit.py publish`) e inicie a próxima
   etapa, sem encerrar a unidade. Não há PR, QA, fechamento do bug nem merge entre etapas
   (`sk_unit.py pr` falha `steps_pending`; o `sk_state.py`, via `validate_step_closure`,
   recusa status terminal/PR/merge com etapas pendentes).
7. A **última etapa é a integração final**: valide integralmente o bug e seus critérios
   **antes** do `complete` dela; implementador e revisor próprios, contexto frio; corrija
   somente achados concretos. Não declare o bug resolvido porque os focos intermediários
   passaram. Se uma falha aparecer na integração e ainda houver rodada no orçamento, volte
   ao fixer; no limite, pare como no item 4 e siga o protocolo de `error`/decisão do autor.

Cada comando `step` recebe `--run "$RUN_DIR" --unit "<BUG-NNN>"`. Antes de lançar/retomar
cada agente continuam obrigatórios heartbeat (`sk_state.py beat`), guarda de cota
(`references/cotas-e-pausa.md`) e verificação de perfil real (S6d). Revisão/fix contadores
e achados são **por etapa**; não reutilize os campos do bug para esse loop. `queue[i].agents`
mantém o índice geral necessário aos verificadores/métricas, incluindo etapa/rodada na
`mission`; o checkpoint de progresso/achados autoritativo é o da etapa.

## Retomada e fechamento

Na retomada por qualquer harness (cron, heartbeat, watchdog ou `continuar`), depois do
`claim`/verificações normais, consulte:

```bash
python3 "$S/sk_state.py" step --run "$RUN_DIR" --unit "<BUG-NNN>" --action current
```

Não reenvie uma etapa `completed` nem reinicie o bug. `pending` → start; `implementing` →
retome/verifique o implementador da etapa; `review` → reconcilie relatório/triagem e
prossiga revisão; `fixing` → devolva ao mesmo corretor; `verifying` → reconcilie
evidências antes do `complete`. Agente perdido exige reconciliar commits/resultado antes
de substituí-lo. `start`, `review`, `fix` e `verify` repetidos na **mesma fase alvo** são
idempotentes (devolvem a etapa sem consumir rodada/contador novamente); `complete` de
etapa já concluída é recusado como fora de ordem — use `current`. Comandos mutantes não
atravessam `waiting_user`/`error` nem pausa de cota (o `step` exige `status: running`);
`step --action current` é leitura e continua permitido para reconciliar.

### Arquivos de agentes externos por etapa

Os registros dos runners externos usam o ID do bug (`BUG-NNN`). Ao concluir cada etapa e
antes de lançar outra com esse mesmo ID, confirme que todos os agentes terminaram e
reconcilie processos `lost`. Preserve prompts/resultados num diretório por etapa/rodada
(ex.: `$RUN_DIR/evidence/<BUG-NNN>/<etapa>/external-agents/`) e **mova** (não apenas
copie) os registros concluídos `external-agents/<BUG-NNN>*.json` para esse diretório; o
runner recusa uma rodada de review que ainda tenha resultado concluído no caminho ativo.
Nunca mova registro em execução nem apague a única prova de sessão/modelo. Se houver
falha entre a conclusão e o arquivamento, reconcilie e termine o arquivamento antes de
iniciar a sucessora. Não passe `BUG-NNN-E1` como unidade a scripts que só reconhecem o
bug; implementadores OpenCode no Claude/Codex e o revisor externo do Codex usam o ID do
bug (a chave interna `BUG#ETAPA` é do estado/revisão). Agentes nativos guardam seus IDs
por etapa.

A última etapa concluída (`all steps completed`) deixa o bug em `verifying`, **não** em
`merged`. Reconciliar as evidências (inclusive interseção com a main atual) e então siga o
fluxo normal de PR/QA/merge/notificação/higiene da unidade
(`runbook-execucao.md` §7 e `references/entrega.md`). O helper bloqueia fechamento do run
e PR/QA/status terminal do pai com etapas pendentes. O `set` genérico continua útil para
dados/achados, mas **não** deve editar checkpoints do plano; use `step`.

Se um fato novo invalidar a validação depois de concluir a última etapa (por exemplo,
integração posterior com a main), não reabra checkpoints concluídos por `set` nem finja
evidência verde: registre `waiting_user` com o fato, os testes afetados e a proposta de
continuação. O modo opcional não altera o limite de correções nem concede autorização para
descartar etapas concluídas.
