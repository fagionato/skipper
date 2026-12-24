# Revisão por convergência com disjuntor estrutural

**Estado:** implementada (v1, unidade regular, 2026-12-21) — decisões **D10–D15 aceitas pelo autor
em 2026-12-21** no `docs/DESIGN.md` §13; D16–D18 continuam adiadas. Fases R0–R5 entregues:
relatório versionado, achados estruturados e triagem protegida, templates de convergência e
`arbiter_structural`, `converge`/disjuntores/métricas `shadow`, modo `convergence` e documentação.
Atualizado em 2026-12-21: por decisão do autor, o padrão em unidade regular passa a ser
`review_mode = "convergence"` ("review inteligente"); o `/skipper doctor` explica os dois modos
(`convergence` e `budget`) e informa que o padrão é o review inteligente. Android e etapas de
bug sem `review_mode` explícito caem automaticamente para `"budget"` até a D18 (`convergence`
explícito continua recusado fail closed); `shadow` segue disponível como modo opcional.
(D15).
**Histórico:** v1 escrita em 2026-12-21; revisada por Gemini Helium (`high`, runner Antigravity,
somente leitura) com veredito "aprovar com ajustes"; v2 incorporou os ajustes aceitos (§8); v3
inclui comparação por escopo na transição estreita→completa, evidência obrigatória para
`[estrutural]` e isenção única do `LOCAL` na rodada 1 (§8.1).
**Escopo da primeira entrega:** unidade regular (fluxo `standard`). Revisão final Android e etapas
de bug continuam no modo atual até as pendências do §7 serem resolvidas (D15) — `sk_state.py init`
recusa `review_mode = "convergence"` nesses casos.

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
- **O corretor só tem a saída "corrigir"** (template `fixer`: "corrija CADA um").
- **O único critério de parada é a contagem.** Nada mede se o ciclo está melhorando ou piorando;
  o autor é o único detector de divergência.
- **A triagem é texto livre** (`sk_state.py push queue.<i>.findings`, campo não protegido) e os
  achados não têm identidade estável (`arquivo:linha` muda a cada edição), então nenhum script
  consegue calcular progresso nem recorrência.

## 2. Princípios

1. **Quem libera rodada é um script determinístico, não o orquestrador.** `sk_review.py` decide
   a partir de dados imutáveis (relatório com SHA-256, bloco estruturado validado, git). Dado
   ausente ou inválido → não libera (fail closed).
2. **Rodada só vale enquanto converge**, com teto absoluto.
3. **Divergência não se resolve com mais uma rodada.** Sinal de remendo abre um disjuntor: nada de
   corretor até um árbitro de contexto frio olhar o diff inteiro e o histórico.
4. **Detectar cedo é mais barato.** A rodada 1 julga a abordagem antes das linhas; o corretor tem
   saída de emergência; a partir da 3ª rodada a revisão volta a ser completa.
5. **Autor por exceção.** Rodadas saudáveis seguem sozinhas; decisão estrutural (descartar
   trabalho, mudar abordagem) é sempre do autor nesta versão.
6. **Nada destrutivo automático.** Nenhum `reset --hard`, force-push ou troca de modelo sem o
   autor (o `sk_unit.py` continua "nunca força").

## 3. Mecanismo

### 3.1 Achados estruturados com identidade estável

O relatório do revisor mantém o Markdown atual e ganha uma seção obrigatória
`## Achados (estruturado)` com um bloco JSON — **fonte de verdade** para o motor:

```json
[
  {"id": "R2-1", "severity": "major", "file": "app/x.kt", "line": 120,
   "tags": ["nao_fechado"], "parent": "R1-3", "out_of_scope": false},
  {"id": "R2-2", "severity": "minor", "file": "app/y.kt", "line": 40,
   "tags": ["novo"], "parent": null, "out_of_scope": false}
]
```

- `id` = `R<rodada>-<k>`, único na rodada; a lista Markdown cita os mesmos ids
  (`1. [R2-1][major][nao_fechado ← R1-3] app/x.kt:120 — ...`).
- `tags`: `estrutural` (opcional, qualquer rodada); em rodada ≥2 **todo** achado tem exatamente
  uma de `nao_fechado` (exige `parent` = id de achado **aceito** da rodada anterior) ou `novo`
  (proíbe `parent`). Na rodada 1 tudo é `novo` implicitamente.
- Quando `tags` inclui `estrutural`, três campos adicionais não vazios tornam-se obrigatórios
  (evidência verificável antes de acionar o árbitro):
  - `structural_signal` (enum fechado: `estado_duplicado`, `fallback_silencioso`,
    `caso_especial_em_vez_de_invariante`, `wrapper_sobre_contrato_quebrado`,
    `vazamento_entre_subsistemas`, `contradiz_contrato_ou_decisao`);
  - `why_patch_fails` (por que a correção local não resolve o defeito);
  - `alternative` (abordagem alternativa concreta).
- `sk_unit.py review-report` valida o bloco (JSON válido, ids únicos, `parent` existente e aceito,
  severidades do conjunto, campos de `[estrutural]` quando presente, coerência com o veredito:
  `APROVAR` sem blocker/major) **antes** de gravar o relatório. Inválido → recusa com erro claro; o
  orquestrador relança o revisor (a rodada reservada não é consumida até o `review-complete`).
- O registro da rodada grava também `audit_mode` (`full|narrow`) e `head_sha` (já salvo pelo
  `review-begin`), além de `short_circuit: true` quando a rodada 1 parou no item 0 sem listar
  achados de linha — necessários para a comparação por escopo do §3.3 sobreviver a retomadas.
- **Pré-requisito:** o relatório passa a ser gravado por chave/ciclo/rodada
  (`report-reviewer-<chave>-c<ciclo>-r<rodada>.md`), com leitura do nome legado
  `report-reviewer-<N>.md` para runs antigos. Hoje o nome sem chave/ciclo colide em novo ciclo.

### 3.2 Triagem protegida

`sk_state.py review-triage --run --unit --round N --findings-file <json>` (novo, protegido):

- cada entrada referencia um `id` do bloco estruturado da rodada; ids desconhecidos ou faltando
  são recusados (todo achado do revisor recebe veredito);
- grava `verdict` (`aceito|rejeitado`), `motivo`, `severity` corrigida (a original fica em
  `reported_severity`, imutável), `arbiter?`; a triagem pode **acrescentar** `estrutural`, nunca
  remover tag do revisor;
- persiste em `state.reviews[...].cycles[].rounds[].triage` (protegido) e projeta em
  `queue[i].findings` (métricas/PR, compatível). `push` direto em `queue.*.findings` passa a ser
  recusado no modo `shadow`/`convergence`.

### 3.3 Convergência (libera rodada além do orçamento)

Contagens **brutas** do bloco estruturado da rodada n (`reported_severity`; exclui só o que o
próprio revisor marcou `out_of_scope`; **não** desconta rejeições, nem as confirmadas pelo
árbitro — rejeitar achado não pode fabricar convergência):

- `B_n` blockers, `M_n` majors, `N_n` achados `novo` de qualquer severidade.

`sk_review.py converge --run --unit` (depois da correção n, antes do `review-begin` n+1) devolve
`converge: true` só se todos valem:

| # | Sinal | Regra |
|---|---|---|
| C1 | Gravidade cai | `B_n ≤ B_ref` **e** `B_n + M_n < B_ref + M_ref` |
| C2 | Defeitos novos não crescem | `N_n ≤ N_ref` (pega erosão por minors e remendo que cria defeito) |
| C3 | Nenhum disjuntor aberto no ciclo | §3.4 |

A referência `ref` evita comparar auditoria completa com auditoria estreita:

- **Mesmo escopo ou estreitando** (ex.: `R2` estreita vs `R1`, ou `R4` completa vs `R3` completa):
  `ref` é a rodada anterior (`n-1`).
- **Transição estreita → completa** (caso típico: `R3` completa após `R2` estreita): o
  `sk_review.py` separa as contagens deterministicamente pelo git (`git diff --name-only
  <head_da_ultima_completa>..HEAD`, nunca autodeclarado pelo revisor) e exige **ambas**:
  - **Completa vs última completa** (ignorando rodadas R1 que deram `short_circuit: true`):
    `B_n ≤ B_prev_full` **e** `B_n + M_n < B_prev_full + M_prev_full`;
  - **Delta vs rodada estreita anterior (`n-1`):** considerando só achados `nao_fechado` ou
    localizados em arquivos tocados desde `<head_da_ultima_completa>`,
    `B_n_delta ≤ B_{n-1}` **e** `B_n_delta + M_n_delta < B_{n-1} + M_{n-1}`, **e**
    `N_n_delta ≤ N_{n-1}` (inclui `minor`s novos *nos arquivos que a correção mexeu*; achados
    `minor` intocados descobertos pela auditoria completa não disparam `B4` sozinhos).

*(Nota: em arquivos muito grandes, o recorte por arquivo de `git diff --name-only` é levemente
conservador se a correção mexeu em outra função do mesmo arquivo; em troca, é simples, padrão e
imune a manipulação.)*

O resultado vira um **ticket** gravado em estado protegido, amarrado ao `HEAD` atual; o
`review-begin` da rodada além do orçamento exige ticket válido para o mesmo SHA.

Também registrados, **só informativos** (PR/métricas, sem bloquear na v1): tamanho da correção
(`git diff --numstat`, separando docs × código por `sk_scope.py`), achados `novo` no mesmo arquivo
em rodadas seguidas, contagem de minors e se a comparação ingênua `R_n` vs `R_{n-1}` teria aberto
`B4` onde a comparação por escopo aprovou.

### 3.4 Disjuntor

Qualquer sinal abre:

| # | Sinal |
|---|---|
| B1 | Achado blocker/major com tag `estrutural` (revisor ou triagem), em qualquer rodada — inclusive na 1ª, antes de qualquer correção |
| B2 | Corretor devolve `BLOQUEIO ESTRUTURAL` (§3.6), com árvore limpa e `HEAD` igual ao da rodada |
| B3 | Recorrência: achado `nao_fechado` cujo `parent` já era `nao_fechado` na rodada anterior (mesmo defeito não fecha duas vezes) |
| B4 | Rodada além do orçamento pedida sem convergência (C1 ou C2 falhou) |

Estado: `cycles[].breakers: [{id, round, signals, head_sha, opened_at, verdict, closed_by,
closed_at}]` — lista imutável, sobrevive a retomada. Com disjuntor aberto:

- `review-begin` é recusado (`review_breaker_open`);
- achados não vão ao corretor; se o `HEAD` andar com o disjuntor aberto (alguém corrigiu mesmo
  assim), o motor grava isso no disjuntor e o fechamento só aceita decisão do autor.

### 3.5 Revisão estrutural (árbitro, contexto frio)

Novo template `arbiter_structural` (handoff §4.4), papel `arbiter`/`arbiter_risk`, sessão nova,
somente leitura, preferencialmente de família distinta do implementador. Recebe diff inteiro (`origin/<main>...HEAD`), bloco da
unidade, briefing, decisões/não-objetivos, histórico do ciclo (achados com ids/tags/desfecho,
correções) e os sinais que abriram o disjuntor. Pergunta: *os achados são sintomas de defeito de
desenho? A abordagem cumpre a unidade sem remendos?* Responde em bloco estruturado validado:

| Veredito | Efeito |
|---|---|
| `LOCAL` | Fecha o disjuntor e libera **+1 rodada de auditoria completa** (fora da contagem de convergência, dentro do teto). Em geral, segundo disjuntor no mesmo ciclo → autor. **Exceção única na R1:** quando o primeiro `B1` da rodada 1 (antes de qualquer correção, `short_circuit: true`) recebe `LOCAL`, esse falso alarme **não** consome a cota de disjuntor do ciclo de correção (fica registrado no histórico, limitado a **1** isenção por ciclo; um segundo `B1` na R1 segue a regra normal e vai ao autor). |
| `ESTRUTURAL` | Grava diagnóstico pronto (`cause`, `corrective_action`, `evidence`, `approach`, `return_point` sugerido) e vai a `waiting_user` (`question`, `reason: structural`) com opções (§3.7). Disjuntor continua aberto até a resposta. |
| `AUTOR` | Árbitro não decide, ou a saída toca decisão/não-objetivo/escopo → `waiting_user` com a análise. |

Falhas do árbitro **mantêm o disjuntor aberto**: limite/cota (saída `4`) → `wait-limit` e retoma o
mesmo passo; veredito malformado → uma nova chamada com sessão nova; malformado de novo →
`waiting_user`. Discordância orquestrador ↔ árbitro → `waiting_user` (regra atual do §4.1).

### 3.6 Abordagem primeiro (prevenção na origem)

- **Rodada 1 (`reviewer`) — curto-circuito de abordagem.** Item 0, antes dos demais, com checklist
  curto de sinais de remendo (estado duplicado, fallback silencioso, caso especial no lugar de
  invariante, wrapper sobre contrato quebrado, lógica de um subsistema vazando para outro,
  contradição com contrato/decisão): *se a abordagem estiver errada, reporte **só** o achado
  `[estrutural]` com `structural_signal`, `why_patch_fails` e `alternative` (§3.1) e pare; não
  liste achados de linha.* Sem esses três campos, o `review-report` recusa o achado.
- **Rodada 2 (`reviewer_round`)** continua estreita (é a mais barata e a maioria dos ciclos
  termina nela), agora com tags obrigatórias `nao_fechado`/`novo` e `estrutural` permitida.
- **Rodada ≥3 = auditoria completa** (template `reviewer` com item 0) + lista dos achados
  anteriores com ids para marcar `nao_fechado`. Rodada além do orçamento é exatamente onde a
  revisão estreita esconde o defeito estrutural; aqui o custo extra se paga.
- **Corretor (`fixer`) — saída de emergência:** *se fechar algum achado exige mudar a abordagem
  (não só o trecho citado), não corrija nada: responda `BLOQUEIO ESTRUTURAL` com o id do achado,
  por que o remendo não basta e a alternativa.* O motor só aceita B2 com árvore limpa e
  `HEAD == head_sha` da rodada; edição parcial → erro claro (fail closed), nunca disjuntor sobre
  árvore suja.

### 3.7 Resposta do autor a `ESTRUTURAL`

A pergunta traz o diagnóstico do árbitro e opções fechadas:

1. **Reimplementar em branch nova** a partir da base, com o diagnóstico no briefing, implementador
   em sessão nova (recomendado; tentativa anterior preservada intacta na branch antiga);
2. **Reimplementar a partir de um SHA** da própria unidade (o motor confere que é ancestral do
   `HEAD` e posterior à base);
3. **Seguir corrigindo** (o autor converte em `LOCAL`; vale como uma rodada de auditoria completa);
4. **Ajustar a unidade/critério** e voltar ao pré-voo.

A resposta entra pelo caminho existente (`resume --answer-file` + `--diagnosis-file`, com
fingerprint e `diagnosis_repeated`), que abre o novo ciclo. Subir o implementador para o nível
complexo é **opção apresentada** ao autor, nunca automática (D1/D5).

### 3.8 Tabela de decisão (modo `convergence`, unidade regular)

| Rodada pedida | Disjuntor | Árbitro no perfil | Resultado |
|---|---|---|---|
| ≤ `review_budget` | fechado | — | libera (como hoje) |
| ≤ `review_budget` | aberto | sim | revisão estrutural (§3.5) |
| ≤ `review_budget` | aberto | não | `waiting_user` (`structural`) |
| `budget+1` … `review_hard_cap` | fechado, `converge: true` | sim | libera sem pergunta + notificação informativa |
| `budget+1` … `review_hard_cap` | `converge: false` (abre B4) | sim | revisão estrutural (§3.5) |
| `budget+1` … `review_hard_cap` | — | não | regra atual: pergunta `review_extra` (D7) |
| > `review_hard_cap` (ciclo) ou > `review_total_cap` (chave) | — | — | `review_limit` + diagnóstico do autor (como hoje) |

`review_extra_with_author` só vale nos modos `budget`/`shadow` e na linha sem árbitro. Os tetos
contam por **chave de revisão** (na v1, a unidade `<ID>`); a rodada `LOCAL` conta no teto.

### 3.9 Autor é chamado só em

(a) `ESTRUTURAL` ou `AUTOR`; (b) segundo disjuntor no mesmo ciclo (exceto o primeiro `B1` da R1
revertido para `LOCAL`, limitado a 1 por ciclo); (c) tetos; (d) discordância
orquestrador ↔ árbitro; (e) perfil sem árbitro com disjuntor ou além do orçamento; (f) `HEAD`
andou com disjuntor aberto; (g) rejeição de blocker (regra atual).

### 3.10 Visibilidade

- Corpo do PR: seção **Convergência** — por rodada `B/M/N`, tipo de revisão (estreita/completa),
  ticket `converge`, disjuntores (sinal, veredito, quem fechou) e os informativos de tamanho.
- `sk_metrics.py`: rodadas liberadas por convergência, disjuntores por sinal, vereditos, taxa de
  rejeição de `[estrutural]` na R1 (barrados por falta de evidência no `review-report` ou
  revertidos para `LOCAL` pelo árbitro), `B4` evitados pela comparação por escopo (transição
  estreita → completa), e no modo `shadow` a concordância entre o que o motor decidiria e o que o
  autor decidiu.

## 4. Configuração (`.skipper.toml`)

```toml
[delivery]
review_budget = 2                 # inalterado: rodadas livres
review_extra_with_author = true   # modos budget/shadow e fallback sem árbitro
review_mode = "convergence"       # "convergence" (padrão) | "budget" | "shadow"
review_hard_cap = 5               # rodadas por ciclo
review_total_cap = 8              # rodadas por chave, somando ciclos
```

- `shadow`: aplica tudo que **não** muda o fluxo — bloco estruturado, triagem protegida, templates
  novos (item 0, tags, rodada ≥3 completa, `BLOQUEIO ESTRUTURAL`) — e calcula `converge`/disjuntor
  só para registro; D7 continua decidindo. Disjuntor em `shadow` vira aviso no log/PR, sem parar.
- `convergence`: aplica §3.3–§3.9. Recusado na `init` para unidade Android/etapas de bug na v1
  (essas seguem `budget`).

## 5. Decisões necessárias do autor

- **D10 — Rodada além do orçamento por convergência.** Em `review_mode = "convergence"`, com
  `arbiter` no perfil, rodada além de `review_budget` é liberada por ticket do
  `sk_review.py converge` (C1–C3 sobre contagens brutas), sem pergunta, até `review_hard_cap`/
  `review_total_cap`. **Altera D7**, que passa a valer para os modos `budget`/`shadow`, para perfil
  sem árbitro e para além dos tetos (tabela §3.8).
- **D11 — Disjuntor estrutural.** B1–B4 interrompem o ciclo em qualquer rodada; com disjuntor aberto
  não há `review-begin` nem envio ao corretor até decisão registrada do árbitro (`LOCAL`) ou do autor.
- **D12 — Revisão estrutural com decisão do autor.** O árbitro (contexto frio, preferencialmente de família distinta do
  implementador) dá `LOCAL | ESTRUTURAL | AUTOR`. Só `LOCAL` segue sozinho (+1 rodada de auditoria
  completa; segundo disjuntor → autor, com isenção única para o primeiro `B1` da R1 revertido para
  `LOCAL` antes de qualquer correção). `ESTRUTURAL` sempre vai ao autor com diagnóstico e opções
  fechadas; nada de reset, force-push ou troca de modelo automática. Falha do árbitro mantém o
  disjuntor aberto.
- **D13 — Achados estruturados e triagem protegida.** Relatório do revisor com bloco JSON validado
  (ids estáveis, `parent`, tags obrigatórias na rodada ≥2, campos `structural_signal`/
  `why_patch_fails`/`alternative` obrigatórios quando `[estrutural]`); triagem por `review-triage`
  protegido, que não remove tag do revisor; severidade original imutável; `push` em
  `queue.*.findings` recusado nos modos novos.
- **D14 — Abordagem primeiro e auditoria completa a partir da 3ª rodada.** Curto-circuito de
  abordagem na rodada 1; rodada 2 estreita com tags; rodada ≥3 completa; `BLOQUEIO ESTRUTURAL` do
  corretor só com árvore limpa.
- **D15 — Implantação.** *(Atualizada em 2026-12-21.)* Padrão em unidade regular passa a ser
  `convergence` ("review inteligente"), com `/skipper doctor` explicando os dois modos
  (`convergence` vs `budget`) e informando o padrão; `shadow` permanece opcional por repo.
  Android e etapas de bug seguem fora da v1 (D18): sem `review_mode` explícito caem para `budget`
  com aviso, e `convergence` explícito é recusado fail closed.

**Decisões adiadas (fora da v1, registradas para não se perderem):**

- **D16 — Reimplementação automática** depois de `ESTRUTURAL` (recomendação quando vier: branch
  nova, nunca reescrever a publicada). Só com dados de produção mostrando que o árbitro acerta.
- **D17 — Escalonamento automático do implementador** para o nível complexo após `ESTRUTURAL`.
- **D18 — Extensão a Android e etapas de bug** (depende do §7).

## 6. Fases de implementação

| Fase | Entrega | Verificação |
|---|---|---|
| R0 | Nome de relatório por chave/ciclo/rodada com leitura do legado | testes de `review-report`/`review-complete` em novo ciclo e run antigo |
| R1 | Bloco `## Achados (estruturado)`: parser/validação no `review-report` (incluindo campos obrigatórios de `[estrutural]`, `audit_mode` e `short_circuit`); `review-triage` protegido com projeção em `queue.*.findings`; recusa de `push` nos modos novos | testes com relatórios sintéticos (válido, JSON quebrado, id duplicado, `parent` inexistente/rejeitado, tag faltando na rodada ≥2, `[estrutural]` sem evidência, `APROVAR` com major) |
| R2 | Templates: item 0 com curto-circuito e evidência obrigatória, tags na rodada 2, rodada ≥3 completa, `BLOQUEIO ESTRUTURAL`, `arbiter_structural` §4.4 | golden tests de `sk_handoff render` |
| R3 | `sk_review.py converge` (com comparação por escopo `completa↔completa` + `delta↔estreita`), disjuntores persistidos, modo `shadow` (log, PR, métricas de concordância, taxa de rejeição de `[estrutural]` na R1 e `B4` evitados) | golden tests por cenário: convergente; estagnado; troca de 1 blocker por 2 majors; erosão por minors; transição `R2 estreita → R3 completa` (intocados não abrem `B4`; regressão nova em arquivo tocado abre `B4`); recorrência por `parent`; `BLOQUEIO` com árvore suja; caso histórico reconstruído sinteticamente (remendos sucessivos com achado estrutural só visível em auditoria completa); dado ausente → não converge |
| R4 | Modo `convergence`: ticket no `review-begin`, recusa com disjuntor aberto, `HEAD` andando com disjuntor aberto, fluxo `LOCAL`/`ESTRUTURAL`/`AUTOR` (incluindo isenção única do primeiro `B1` da R1 revertido para `LOCAL`), falhas do árbitro, tabela §3.8 | testes de `review-begin` por linha da tabela, primeiro `B1` R1 `LOCAL` vs segundo `B1` R1, retomada com disjuntor aberto, perfil sem árbitro, tetos |
| R5 | Docs: `runbook` §4, `handoff-templates`, `state-e-retomada`, `contrato-saida`, `SKILL.md`; `.skipper.toml` de exemplo; DESIGN §13/§14 | suíte completa; run real em `shadow` registrado no PR |

Cada fase: branch + worktree, suíte completa antes do PR, merge só com OK do autor.

## 7. Pendências para estender além da v1 (D18)

- **Etapas de bug:** `sk_state.py step --action review` faz reserva + vínculo + conclusão depois
  que o revisor já rodou, e `execution_plan.steps.*.findings` não é protegido. Precisa separar a
  reserva antes do lançamento (ou checagem de disjuntor no `review-precheck` e no `step --action
  fix`) e proteger `steps.*.findings`.
- **Android:** `sk_delivery.py` não tem ciclos, `begin_review` exige D7 em `correction_round ≥ 3`,
  a triagem única por SHA junta rodada 1 + revisão final + `test-gate` (deduplicar por id) e
  candidatos/logs de `test-gate` são por SHA. Precisa de contrato próprio.
- **Escopo por unidade:** um sinal "correção fora do escopo" exige declarar caminhos permitidos
  por unidade no pré-voo (`sk_scope.py` só classifica docs × código).

## 8. O que mudou da v1 para a v2 (revisão do Helium)

| Ponto da revisão | Decisão |
|---|---|
| C3 dependia de escopo por unidade que `sk_scope.py` não tem | cortado; vira pendência (§7) |
| `report-reviewer-<N>.md` colide em novo ciclo | pré-requisito R0 |
| Disjuntor não bloqueia etapas de bug (`step` pós-hoc) | etapas fora da v1 (§7, D18) |
| `reset --hard` + force-push contraria o motor e o Android | removido; `ESTRUTURAL` vai ao autor; branch nova como opção (D12, D16) |
| Rodada estreita cega os sinais | rodada ≥3 é auditoria completa (D14) |
| `3·B + M` manipulável; desconto por árbitro | contagens brutas com regra lexicográfica (C1) |
| Erosão por minors escapava | C2 sobre achados `novo` de qualquer severidade |
| Piso de 40 linhas e `git blame` ruidosos | cortados; tamanho só informativo |
| Parser de Markdown frágil; `arquivo:linha` instável | bloco JSON com ids e `parent` (D13) |
| Autoridade excessiva do árbitro; escalonamento silencioso | `ESTRUTURAL` sempre ao autor; escalonamento só como opção (D12, D17) |
| Falha/cota do árbitro indefinida | mantém disjuntor aberto; `wait-limit`; uma nova tentativa (§3.5) |
| Tetos ambíguos; tag Git global | tetos por chave de revisão; sem tags (não há reset) |
| `shadow` não calibra rodadas 3+ | expectativa corrigida: concordância com as decisões D7 do autor (D15) |
| `BLOQUEIO` com árvore suja | exige árvore limpa e `HEAD` da rodada (B2) |
| Disjuntor sem histórico persistido | lista `breakers` imutável por ciclo |
| Interação budget/extra/hard cap | tabela §3.8 |
| Revisor sem tag → orquestrador infere | tags obrigatórias na rodada ≥2, validadas na entrada |

Não adotado: rastrear acoplamento por módulo/símbolo no diff acumulado (complexo; a auditoria
completa a partir da 3ª rodada cobre o mesmo risco) e gatilho de auditoria completa por tamanho
do diff acumulado (sem limiar confiável; fica como informativo).

### 8.1 Ajustes da v2 para a v3 (custo real de tokens e falsos positivos do árbitro)

| Risco identificado | Ajuste incorporado |
|---|---|
| Transição `R2 estreita → R3 completa` disparando `B4` (e `arbiter_structural`) por comparar escopos diferentes | C1/C2 comparam `completa↔última completa` (ignorando R1 `short_circuit`) **e** `delta↔estreita` via `git diff --name-only` (§3.3) |
| Falso positivo barato no item 0 da R1 acionando o árbitro por preferência de estilo | Campos obrigatórios `structural_signal`, `why_patch_fails` e `alternative` validados no `review-report` (§3.1, §3.6) |
| Primeiro `B1` da R1 revertido para `LOCAL` consumindo a cota única de disjuntor do ciclo | Isenção única por ciclo para `LOCAL` no `B1` da R1 antes de qualquer correção; segundo `B1` na R1 vai ao autor (§3.5, §3.9) |
| Calibração sem visibilidade desses dois riscos no `shadow` | Métricas de taxa de rejeição de `[estrutural]` na R1 e de `B4` evitados pela comparação por escopo (§3.10, D15) |
