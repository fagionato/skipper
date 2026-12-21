# Proposta — Revisão por convergência com disjuntor estrutural

**Estado:** proposta (2026-12-21), aguardando decisão do autor. Nada aqui vale até as decisões
D10–D15 entrarem como aceitas no `docs/DESIGN.md` §13.
**Escopo:** ciclo revisão → triagem → correção do runbook §4 (unidade regular, etapa de bug
`<ID>#<ETAPA>` e revisão final Android).

## 1. Problema

Hoje o orçamento é fixo: `review_budget` (padrão 2) + uma rodada extra só com pergunta dedicada
ao autor (D7); além disso, só `review_limit` + diagnóstico do autor abre novo ciclo. Na prática:

1. **Duas rodadas muitas vezes não bastam**, e os achados das rodadas seguintes costumam estar
   certos. O autor vira gargalo aprovando a 3ª rodada quase sempre.
2. **Uma vez o ciclo divergiu:** havia falha estrutural/arquitetural; cada rodada remendou um
   sintoma e o código piorou. É por isso que o autor não deixa o orquestrador decidir sozinho
   quantas rodadas fazer.

Causas no desenho atual (não no modelo):

- **A rodada N≥2 é estreita por construção** (`reviewer_round`: "audite SOMENTE se os aceitos
  fecharam e se a correção não quebrou nada; não faça nova auditoria geral"). Um defeito de
  desenho nunca aparece como tal; aparece como uma sequência de sintomas locais, cada um
  "corretamente" remendado.
- **O corretor só tem a saída "corrigir"** (template `fixer`: "corrija CADA um"). Não há como dizer
  "isto não fecha sem mudar a abordagem" de forma que o motor entenda.
- **O único critério de parada é a contagem.** Nada mede se o ciclo está melhorando ou piorando;
  o autor é o único detector de divergência.
- **A triagem é texto livre** (`sk_state.py push queue.<i>.findings`, campo não protegido), então
  nenhum script consegue hoje calcular progresso de forma confiável.

## 2. Princípios

1. **Quem libera rodada é um script determinístico, não o orquestrador.** O orquestrador executa;
   `sk_review.py` decide `continuar | disjuntor | parar` a partir de dados imutáveis (relatórios
   com SHA-256, git). Dado ausente ou inválido → `parar` (fail closed → caminho atual D7).
2. **Rodada só vale enquanto converge.** A quantidade de rodadas é consequência do progresso
   medido, com teto absoluto como cinto de segurança.
3. **Divergência não se resolve com mais uma rodada.** Sinal de remendo interrompe o ciclo de
   correção e troca o *modo*: revisão estrutural de contexto frio sobre o diff inteiro + histórico.
4. **Detectar cedo é mais barato que detectar tarde.** A rodada 1 julga a abordagem antes das
   linhas; o corretor ganha uma saída de emergência.
5. **Autor por exceção, com auditoria posterior.** O autor é chamado só quando há decisão dele em
   jogo; o resto vai para o PR (tabela de convergência).

## 3. Mecanismo

### 3.1 Dados por rodada (gravados por comando protegido)

A triagem deixa de ser `push` livre e passa a um comando protegido
`sk_state.py review-triage --run --unit [--step] --round N --findings-file <json>` que:

- parseia o relatório imutável da rodada (`report-reviewer-<N>.md`, já com SHA-256) e confere que
  cada achado do JSON corresponde a um item do relatório (mesma `ref`, severidade original
  preservada em `reported_severity`; severidade corrigida pela triagem fica em `severity`);
- grava em `state.reviews[...].cycles[].rounds[].triage` (protegido): achados com
  `reported_severity`, `severity`, `ref`, `verdict`, `motivo`, `arbiter?`, `tags`
  (`estrutural`, `novo`, `nao_fechado`, `fora_do_escopo`);
- mantém a projeção em `queue[i].findings` para métricas/PR (compatibilidade).

Ao abrir a rodada N+1 (ou ao fechar o ciclo), o motor grava também a **correção N**:
`fix_from_sha` (head da rodada N) → `fix_to_sha` (head atual), `git diff --numstat` (linhas
adicionadas/removidas, arquivos) e o resultado de `sk_scope.py` sobre esse diff.

### 3.2 Pontuação de gravidade

`S_n = 3·B_n + M_n`, onde `B_n`/`M_n` contam blockers/majors **do relatório da rodada n**
(`reported_severity`, não a severidade rebaixada pela triagem), excluindo apenas:

- achados rejeitados com árbitro que confirmou (`arbiter: confirmou`);
- achados que o próprio revisor marcou `[fora do escopo]`.

Usar a severidade original impede que o orquestrador "fabrique" convergência rebaixando ou
rejeitando achados. Minor/nit não entram (já têm regra própria: sem 2ª rodada só por eles).

### 3.3 Sinais de convergência (todos necessários para rodada além do orçamento)

Avaliados por `sk_review.py converge --run --unit [--step]` depois da correção N e antes do
`review-begin` da rodada N+1:

| # | Sinal | Regra |
|---|---|---|
| C1 | Gravidade cai | `S_n < S_{n-1}` (estrito) |
| C2 | Correção encolhe | `F_n ≤ max(F_{n-1}, piso)`; `F` = linhas adicionadas+removidas da correção; `piso` padrão 40 |
| C3 | Correção no escopo | `sk_scope.py` sem arquivo fora do escopo da unidade/etapa no diff da correção N |
| C4 | Nada recorrente | nenhum blocker/major da rodada n com tag `nao_fechado` que já era `nao_fechado` na n−1; nenhum blocker/major `novo` no mesmo arquivo de um blocker/major `novo` da n−1 |

Dentro do orçamento (rodadas ≤ `review_budget`) as rodadas continuam livres como hoje; os sinais
C1–C4 só são exigidos para passar do orçamento. Os **sinais de disjuntor** (3.4) valem em
qualquer rodada.

### 3.4 Disjuntor (qualquer um dispara)

| # | Sinal | Origem |
|---|---|---|
| B1 | Achado blocker/major com tag `estrutural` (revisor ou triagem) | relatório/triagem |
| B2 | Corretor devolve `BLOQUEIO ESTRUTURAL` (3.6) | relatório do corretor |
| B3 | Mesmo achado `nao_fechado` em duas rodadas seguidas | triagem |
| B4 | Achado `novo` blocker/major no mesmo arquivo em duas rodadas seguidas (remendo gera defeito novo onde mexeu) | triagem + git |
| B5 | Correção desfaz a anterior: linhas removidas na correção N cuja autoria (`git blame` em `fix_from_sha`) é commit da correção N−1, acima de um limiar (padrão 30% das linhas removidas) | git |
| B6 | Rodada além do orçamento sem convergência (C1–C4 falhou) | `converge` |

Disjuntor aberto: **proibido** `review-begin` de nova rodada e proibido mandar achados ao corretor
até a revisão estrutural decidir. O estado grava `breaker: {round, signals, at}` (protegido).

### 3.5 Revisão estrutural (papel `arbiter`/`arbiter_risk`, contexto frio)

Novo template `arbiter_structural` (handoff §4.4), somente leitura, sessão nova, família ≠
implementador (regra atual). Recebe:

- diff inteiro `origin/<main>...HEAD`, bloco da unidade, briefing, decisões/não-objetivos;
- histórico completo do ciclo: achados de todas as rodadas com tags e desfecho, tamanhos das
  correções, sinais que dispararam o disjuntor;
- pergunta explícita: *os achados são sintomas de um defeito de desenho/abordagem? A abordagem
  do implementador cumpre a unidade sem remendos?*

Responde com um de três vereditos, mais evidência `arquivo:linha`:

| Veredito | Efeito |
|---|---|
| `LOCAL` | Os achados são independentes. Libera **+1 rodada** cuja revisão é **auditoria completa** (template `reviewer`, não `reviewer_round`), não estreita. Disjuntor fecha. Se disparar de novo no mesmo ciclo → `AUTOR`. |
| `ESTRUTURAL` | Grava um **diagnóstico** (`cause`, `corrective_action`, `evidence` + `return_point: base\|round1\|<sha>` + `approach`), reaproveitando `apply_diagnosis` (fingerprint, `diagnosis_repeated`) para abrir **novo ciclo** com orçamento novo. Reimplementação a partir do ponto de retorno (3.7). Sem pergunta ao autor se a nova abordagem respeita decisões, não-objetivos e escopo. |
| `AUTOR` | A nova abordagem contradiz decisão/não-objetivo do autor, muda escopo da unidade, ou o árbitro não consegue decidir → `waiting_user` (`question`, `reason: structural`) com o diagnóstico e as opções. |

Discordância orquestrador ↔ árbitro continua `waiting_user` (regra atual do §4.1).

### 3.6 Prevenção na origem

- **Revisor da rodada 1 (template `reviewer`):** novo item 0 antes dos demais: *"A abordagem está
  certa para a unidade? Se não, um único achado `[estrutural]` com a razão e a alternativa, antes
  de qualquer achado de linha."* Formato do achado passa a aceitar tags:
  `1. [major][estrutural] <arquivo:linha> — ...`. Achado estrutural na rodada 1 vai **direto** à
  revisão estrutural (B1), antes de qualquer correção.
- **Revisor de rodada estreita (`reviewer_round`):** cada achado é marcado `[nao_fechado]` (aceito
  da rodada anterior que não fechou) ou `[novo]` (defeito introduzido pela correção), e pode usar
  `[estrutural]`. Sem a tag, a triagem classifica pelo `ref` contra os aceitos anteriores.
- **Corretor (template `fixer`):** saída de emergência — *"Se fechar algum achado exige mudar a
  abordagem (não só o trecho citado), NÃO corrija nada: responda `BLOQUEIO ESTRUTURAL` com o achado,
  por que o remendo não basta e a abordagem alternativa."* Isso dispara B2 sem commit.

### 3.7 Reimplementação após `ESTRUTURAL`

1. Preservar a tentativa: tag `skipper/<unidade>/tentativa-<k>` no head atual (push da tag), nunca
   apagar commits sem referência.
2. Voltar a worktree ao `return_point` (`git reset --hard`) e publicar com
   `--force-with-lease` (o PR mantém número; candidato/test-gate Android são invalidados pelo SHA
   novo, como já acontece).
3. Implementador **em sessão nova** (sem herdar o contexto da abordagem que falhou), no nível
   complexo (`implementer_risk`) mesmo se a unidade era normal; briefing = briefing original +
   diagnóstico + "abordagem descartada e por quê".
4. Novo ciclo de revisão começa na rodada 1 com auditoria completa.
5. **No máximo uma** reimplementação estrutural automática por unidade/etapa
   (`structural_resets`, padrão 1). A segunda vira `AUTOR`.

### 3.8 Teto e saídas para o autor

`review_hard_cap` (padrão 5) rodadas por ciclo e `review_total_cap` (padrão 8) por
unidade/etapa somando ciclos. Atingiu → caminho atual (`review_limit`, diagnóstico do autor, D7).

O autor é chamado **somente** em: (a) veredito `AUTOR`; (b) segundo disjuntor no mesmo ciclo após
`LOCAL`; (c) segunda reimplementação estrutural; (d) teto; (e) discordância orquestrador ↔ árbitro;
(f) perfil sem `arbiter` (ver 3.9); (g) rejeição de blocker (regra atual, inalterada).
Rodada além do orçamento liberada por convergência gera **notificação informativa** (sem pergunta).

### 3.9 Perfil sem árbitro

Sem `arbiter` no perfil não há revisão estrutural independente: disjuntor → `waiting_user`
(`reason: structural`) e rodada além do orçamento continua exigindo D7. Ou seja: a automação
completa depende de árbitro no perfil.

### 3.10 Revisão final Android e etapas de bug

- **Android:** a "rodada" é a revisão final por SHA (`delivery.correction_round`); a triagem única
  por SHA alimenta `review-triage` com chave `<ID>`; `F_n` é o diff entre candidatos. A revisão
  final já é auditoria completa, então `LOCAL` não muda o modo, só libera a correção. Extensões por
  diagnóstico (`correction_extensions`) passam a poder ser abertas pelo veredito `ESTRUTURAL`.
- **Etapas de bug:** chave `<BUG>#<ETAPA>`; `return_point` limitado a `entry_sha` da etapa; escopo
  C3 é o da etapa.

### 3.11 Visibilidade

- Corpo do PR ganha a seção **Convergência**: tabela por rodada (`S_n`, `F_n`, achados por tag,
  sinais), disjuntores, vereditos estruturais e tags de tentativa preservadas.
- `sk_metrics.py`: rodadas além do orçamento por convergência, disjuntores por sinal, vereditos
  `LOCAL/ESTRUTURAL/AUTOR`, reimplementações.

## 4. Configuração (`.skipper.toml`)

```toml
[delivery]
review_budget = 2                 # inalterado: rodadas livres
review_extra_with_author = true   # inalterado: usado quando review_mode = "budget" ou fallback
review_mode = "budget"            # "budget" (atual) | "shadow" | "convergence"
review_hard_cap = 5               # por ciclo
review_total_cap = 8              # por unidade/etapa, somando ciclos
structural_resets = 1             # reimplementações automáticas por unidade/etapa
convergence_fix_floor = 40        # piso de linhas do C2
breaker_revert_ratio = 0.3        # limiar do B5
```

- `shadow`: calcula e registra `converge`/disjuntor no log e no PR, **sem** mudar comportamento
  (D7 continua mandando). Serve para calibrar limiares com runs reais.
- `convergence`: aplica 3.3–3.8.

## 5. Decisões necessárias do autor

- **D10 — Rodada além do orçamento por convergência.** Com `review_mode = "convergence"` e
  `arbiter` no perfil, rodada além de `review_budget` é liberada por `sk_review.py converge`
  (C1–C4, sem disjuntor), sem pergunta ao autor, até `review_hard_cap`. **Altera D7:** D7 passa a
  valer para o modo `budget`, para o fallback (sem árbitro, `parar`) e para tudo além dos tetos.
- **D11 — Disjuntor estrutural.** Os sinais B1–B6 interrompem o ciclo de correção em qualquer
  rodada (inclusive dentro do orçamento); nenhum achado vai ao corretor até a revisão estrutural.
- **D12 — Revisão estrutural decide reimplementação.** O árbitro (contexto frio, família ≠
  implementador) dá `LOCAL | ESTRUTURAL | AUTOR`; `ESTRUTURAL` pode, sem pergunta ao autor, voltar
  ao ponto de retorno (com tag preservando a tentativa e `--force-with-lease`) e reimplementar em
  sessão nova no nível complexo, no máximo `structural_resets` vez(es) por unidade/etapa, desde que
  respeite decisões, não-objetivos e escopo.
- **D13 — Triagem estruturada e protegida.** Triagem por `review-triage` (protegido, conferido
  contra o relatório imutável); pontuação pela severidade original do revisor. `push` em
  `queue.*.findings` deixa de ser o caminho de gravação.
- **D14 — Abordagem primeiro.** Rodada 1 julga a abordagem (achado `[estrutural]`), rodada estreita
  marca `[nao_fechado]`/`[novo]`, corretor tem `BLOQUEIO ESTRUTURAL`. Rodada após `LOCAL` é
  auditoria completa.
- **D15 — Implantação em sombra.** O padrão continua `budget`; o autor liga `shadow` por repo,
  revisa os números de pelo menos N runs (sugestão: 10 unidades com ≥2 rodadas, incluindo o caso
  histórico de divergência reconstruído) e só então liga `convergence`.

## 6. Fases de implementação

| Fase | Entrega | Verificação |
|---|---|---|
| R1 | Parser de achados com tags no relatório; `review-triage` protegido; gravação de `fix_*`/numstat/escopo por rodada; projeção em `queue.*.findings` | testes de parser (relatórios reais anonimizados), imutabilidade, recusa de achado que não está no relatório |
| R2 | `sk_review.py converge` (C1–C4, B3–B6) + `review_mode = "shadow"` com log/PR | golden tests por cenário: convergente, estagnado, remendo em cascata (reconstrução sintética do caso histórico), revert, fora de escopo, dado ausente → `parar` |
| R3 | Templates: item 0 do revisor, tags na rodada estreita, `BLOQUEIO ESTRUTURAL` no corretor, `arbiter_structural` §4.4 | golden tests de `sk_handoff render` |
| R4 | Modo `convergence`: `review-begin` aceita rodada além do orçamento só com ticket `converge` válido (mesmo SHA, gravado em estado protegido); disjuntor bloqueia `review-begin`; vereditos e reimplementação (tag, reset, sessão nova, novo ciclo via `apply_diagnosis`) | testes de `review-begin` com/sem ticket, SHA divergente, disjuntor aberto, `structural_resets` esgotado, sem árbitro |
| R5 | Android/etapas de bug; métricas; seção Convergência do PR; docs (`runbook` §4, `handoff-templates`, `state-e-retomada`, `entrega`, `bugs-em-etapas`, `contrato-saida`) | testes de `review-final`/etapas; run real em sombra |

## 7. Riscos e perguntas em aberto

1. **Limiares (`piso`, `breaker_revert_ratio`, pesos 3/1)** são chutes iniciais; por isso D15.
2. **Rodada estreita esconde o problema estrutural** mesmo com tags: o disjuntor depende de o
   revisor/triagem perceberem recorrência. Alternativa a avaliar: auditoria completa barata a cada
   2 rodadas estreitas além do orçamento.
3. **`git reset --hard` + `--force-with-lease`** reescreve histórico do PR. Alternativa: nova
   branch `<branch>-t2` e PR novo (mais limpo para auditoria, pior para continuidade). A tag
   preserva a tentativa em ambos.
4. **Árbitro como ponto único de julgamento** para reimplementação: vale exigir confirmação de um
   segundo modelo (ex.: `reviewer_risk`) antes de `ESTRUTURAL`, ou o custo não compensa?
5. **Gaming residual:** a triagem ainda escolhe tags (`novo`/`nao_fechado`); mitigação proposta:
   tag do revisor prevalece e divergência da triagem fica registrada e vai ao PR.
6. **Custo:** revisão estrutural usa o modelo mais caro do perfil; ela só roda com disjuntor
   aberto, que deve ser raro — a métrica de `shadow` mostra a frequência real.
