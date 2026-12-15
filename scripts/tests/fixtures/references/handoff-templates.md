# Prompts e templates

Modelos prontos para os subagentes, PR e relatório. Substitua `<...>` pelos valores reais; o prompt
entregue ao subagente deve ser **autossuficiente** (sessão fria). `<trailer>` é o `Co-Authored-By:` do
harness e do modelo real do papel (tabela do `AGENTS.md`), ex.: Claude Code →
`Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`; OpenCode →
`Co-Authored-By: opencode DeepSeek V4.1 Flash <noreply@opencode.ai>`; Codex →
`Co-Authored-By: Codex GPT-6.1 Sol <noreply@openai.com>`; Muse →
`Co-Authored-By: Muse Ember 1.1 <noreply@meta.com>`; DSH →
`Co-Authored-By: DSH DeepSeek V4.1 Flash <noreply@deepseek.com>`. O implementador externo
commita com o trailer do runtime e do modelo que de fato escreveram, não com o do orquestrador.

## 0. Qualidade do prompt (leia antes de montar qualquer handoff)

O template fixa a moldura (caminhos, proibições, comandos, formato do relatório). O que decide a
qualidade da entrega é o **briefing da unidade**, escrito no pré-voo (`briefing.md`) e colado no
prompt. O subagente começa do zero: só sabe o que o prompt diz e o que ele mesmo ler.

### 0.1 O briefing de cada unidade tem estes nove campos

1. **Objetivo e porquê** (1–2 linhas): o que muda para a criança ou para o adulto e como se reconhece
   que está pronto.
2. **Onde mexer**: arquivo + símbolo que **existem** (conferidos com busca no pré-voo). O que não foi
   conferido leva a palavra "hipótese" na frente; nunca apresente palpite como fato.
3. **Reuso obrigatório**: o que já existe e deve ser reaproveitado, com arquivo e símbolo
   (`QUALITY.md` item 7) e o precedente mais parecido no código. "Nenhum encontrado" é resposta válida.
4. **Armadilha**: onde a abordagem óbvia dá errado, ou o que é difícil na unidade (concorrência, ordem
   de eventos, gate de compilação, fronteira entre subsistemas). Sem armadilha conhecida, escreva isso.
5. **Não-objetivos**: o que parece parte da unidade e pertence a outra US, ou não deve ser tocado.
6. **Prova por critério**: para cada critério aberto, qual teste ou comando o comprova (classe de
   teste existente a estender, quando houver). Critério que só o autor verifica fica marcado como tal.
7. **Leitura dirigida**: até seis itens `documento § seção — por que importa aqui`. É o que o
   subagente lê antes de codar; o resto ele consulta sob demanda.
8. **Decisões do autor e pontos de parada**: as decisões do pré-voo que tocam a unidade, literais, e as
   situações em que o implementador deve parar e reportar.
9. **Risco e foco da revisão**: `normal`/`alto` e os 2–4 lugares onde um defeito mais provavelmente se
   esconderia. Este campo vai ao revisor, não ao implementador.

### 0.2 Regras de montagem

- **Aponte, não despeje.** Nunca mande ler um documento canônico inteiro: `ARCHITECTURE.md`,
  `DEVELOPMENT.md`, `AGENTS.md` e `QUALITY.md` somam centenas de KB. Cite a seção. As únicas leituras
  fixas são as listadas no template.
- **Cole o bloco da unidade.** O texto da US (ou do bug) entra literal no prompt, com critérios, casos
  de borda e notas de implementação; o subagente não precisa abrir a `STORIES.md` de 800 KB para achá-lo.
- **Diga o porquê das restrições** quando ele não for óbvio; uma regra com motivo é aplicada melhor nos
  casos que o prompt não previu.
- **Não repita a moldura** no briefing nem enfatize com maiúsculas o que o template já diz.
- **Do `CONTEXTO.md`**, cole as seções 1–3 só no que toca os arquivos e subsistemas da unidade.
- **Teto de tamanho**, sem contar o bloco da unidade colado: briefing até ~40 linhas; prompt do
  implementador até ~8 KB; do revisor até ~6 KB; do árbitro até ~6 KB. Passou do teto: corte contexto
  acessório, nunca os campos 2–6 do briefing.
- **Antes de enviar**, releia como quem não viu o pré-voo: dá para começar sem perguntar nada? Algum
  termo do prompt só existe na sua cabeça ou no `RUN_LOG.md`?
- **Unidade `android`**: o brief da §0.3 substitui a SPEC inteira no prompt e é registrado no run
  (`brief_path`); relatório e revisão também (`report_path`/`review_path`, `sk_unit.py artifacts`).
  No runner OpenCode o sandbox não lê fora da worktree: **cole o brief**, não só o caminho.
- **Lançamento Android no runner:** acrescente `--allow-ro` do SDK/JDK, `--allow-rw` somente do AVD
  (`ANDROID_AVD_HOME`) e do cache isolado da unidade, irmão da worktree
  (`$(dirname "$WT")/.gradle-$(basename "$WT")`), e `--env ANDROID_HOME --env ANDROID_SDK_ROOT --env
  JAVA_HOME --env ANDROID_AVD_HOME --env GRADLE_USER_HOME --env GRADLE_OPTS`, conforme o bloco de toolchain do
  `runbook-execucao.md` §3; nunca libere `$HOME/.gradle` global. Toolchain ausente → pare e reporte.

## 0.3 Brief da unidade Android (≤25k tokens)

O orquestrador escreve no run dir (`brief-<unidade>.md`), registra com
`sk_unit.py artifacts --brief` e cola no prompt do implementador e do revisor. A base é
`MULTI_AGENT.md` §7, com o contexto exato e ranges em vez de arquivos inteiros:

```markdown
# <ID> — <título>

## Objetivo
<1–3 frases: o que muda e como se reconhece que está pronto>

## Não-objetivos
<o que parece parte do pacote e pertence a outra US; o que não deve ser tocado>

## US
<bloco da US colado literal de STORIES.md, com critérios abertos, casos de borda e notas>

## Base
- Regra do núcleo: portar do código iOS + testes (ranges abaixo); a apresentação é reescrita a
  partir da SPEC/inventário, não traduzida.
- Não copiar a arquitetura iOS (god object, hacks, dead code); não ler arquivo inteiro.

## Contexto exato
- Este brief (colado no prompt; `brief_path` no estado)
- `shared/catalog/...`, `shared/fixtures/...` (quando o pacote consome)
- BI-xx: endereço iOS (`arquivo:linha`) e Android (`módulo/arquivo`) — `PARITY.md` §7.3
- iOS referência: `<arquivo:linha>` (somente estes ranges)
- SPEC: <seções extraídas> · §0: <linhas/digest>
- `shared/fixtures/matrix.json` (famílias exigidas pelo pacote)

## Contrato
<o que é dado, o que é regra, o que é apresentação; o que fica para o `shared/`>

## Criar/modificar
- <caminhos>

## Aceite
- [ ] <fixture/teste/comando: `make android-test`, `make parity`; `make test-all` no SHA candidato (D-065)>
- [ ] <device/a11y/back quando aplicável>

## Guardrails
- sem SDK de terceiros · sem hardcode de conteúdo · sem alocação no draw
- sem escopo extra · <armadilhas do pacote>

## Relatório
<template do MULTI_AGENT.md §8; o relatório vai ao run via `artifacts --report`>
```

Teto: ~25k tokens (estimativa ≈4 caracteres/token); passou, corte contexto acessório, nunca os
campos-chave. Os comandos de verificação da unidade são os do `runbook-execucao.md` §5 — o brief
cita só os que o pacote usa.

## 1. Coder (implementador) — subagente novo

No [runner OpenCode](runner-opencode.md) (`sk_opencode_runner.py run`), o texto abaixo é o conteúdo de
`--prompt-file`: a sessão é fria e não interativa, sem MCP nem web, e o modelo/variante vêm do perfil
do run. Nesse caso troque o item 4 por "Não faça push: o orquestrador publica a branch depois do seu
relatório" (o agente não tem `git push`) e mantenha o resto. A última mensagem do agente é o relatório
pedido no fim do prompt, encabeçado por `## Relatório final`; o runner trata a seção ausente como
entrega incompleta. No [runner Codex](runner-codex.md#implementador-no-codex) valem as mesmas trocas,
com o trailer `Co-Authored-By: Codex <modelo> <noreply@openai.com>`.

```text
Você é o implementador da <US-NNN — título> do app Projeto, em uma worktree isolada. Trabalhe
SOMENTE no caminho absoluto abaixo (use `cd`/`workdir` nele em todo comando):

  Worktree: <WT absoluto>
  Branch:   <feat/us-nnn-slug> (já criada a partir de origin/main; `make gen` já rodou)
  US:       <US-NNN> em STORIES.md  |  Fase <...>  |  Refs: <§x.y da SPEC>

Leia antes de codar, na worktree e nesta ordem:
1. AGENTS.md § "Guardrails (non-negotiable)", § "Conventions" e § "Tests".
2. SPEC.md: <§x.y da US> (o §0 só pelo protocolo de leitura do AGENTS.md).
3. Leitura dirigida desta unidade:
   <campo 7 do briefing: documento § seção — por que importa aqui>
Consulte outras seções de DEVELOPMENT.md, QUALITY.md e ARCHITECTURE.md quando precisar; não leia
esses documentos inteiros. Em unidade `android`, o brief da §0.3 colado neste prompt substitui a
SPEC inteira: leia o brief e só as seções que ele citar.

Bloco da unidade (critérios abertos: <lista dos `[ ]`>):
<bloco da US colado literal de STORIES.md, com casos de borda e notas>

Briefing do orquestrador:
- Objetivo: <campo 1>
- Onde mexer: <campo 2; palpites marcados como "hipótese">
- Reuso obrigatório: <campo 3>
- Armadilha: <campo 4>
- Não-objetivos: <campo 5>
- Prova por critério: <campo 6>
- Decisões do autor e pontos de parada: <campo 8>
Restrições do autor neste run (tocar nelas = pare e reporte): <state.constraints literal>.
Contexto de unidades anteriores: <trecho pertinente do CONTEXTO.md>.

Escopo: implemente exatamente os critérios abertos acima. Não refaça critérios já marcados `[x]`; não
amplie escopo. Em divergência entre US e SPEC, a SPEC vence (§0 × seção: regra de divergência do
AGENTS.md). Casos de borda da US valem como critério. Antes de criar tipo, view ou fluxo novo, procure
o que já existe e reutilize.

Comandos longos (`make build`, `make test TEST_ONLY=...`, baterias e repetições) rodam **em primeiro
plano**, com timeout de shell suficiente (600000 ms quando a ferramenta permitir). Não encerre o turno
"aguardando o job": no runner OpenCode o processo em segundo plano morre junto e nada o retoma. Só
encerre com os commits feitos e o relatório final.

Obrigatório:
1. `ios`: `make gen` ao adicionar ou mover arquivos; depois `make build`. `android`: não rode
   `make gen` (o compile vem de `make android-test`; `make android-build` quando o alvo existir).
2. Testes focados do que mudou:
   - `ios`: `make test TEST_ONLY="ProjetoTests/<Classe>[/<metodo>]"` (um ou mais alvos; ver
     DEVELOPMENT.md), incluindo as classes existentes dos subsistemas que tocou. Não rode a suíte
     completa: o orquestrador roda depois.
   - `android`: `make android-test` + `make parity`. `make test-all` só se o diff tocar algo
     fora de `android/` e de documentação (`*.md`); senão o orquestrador o roda no SHA candidato (D-065). Nunca `make test-shards` em unidade `android`. Teste instrumentado só por
     `make android-device-test`, serializado por `Scripts/run_android.py` (US-413); sem o script,
     pare e reporte em vez de rodar sem o lock do AVD.
3. Commits pequenos em PT-BR, terminando com:
   <trailer>
4. `git push -u origin HEAD:refs/heads/<branch>` ao terminar (dry-run antes, conforme AGENTS.md).
5. Última mensagem com a seção `## Relatório final` e o corpo abaixo. O runner devolve
   `status: incomplete` (saída ≠ 0) se a árvore estiver suja ou a seção faltar; o orquestrador retoma
   esta mesma sessão.

Proibido: marcar critérios em STORIES.md; editar SPEC.md; abrir PR; mexer em outros branches/
worktrees; `git push` para outro ref; rodar a suíte iOS completa (`make test-shards`) — em `android`
o `make test-all` só roda no caso do item 2; tocar no checkout principal.

Dúvida, caso de borda não coberto pela SPEC, decisão de produto ou "onde mexer" do briefing que não
bate com o código → pare e reporte com evidência. Não escolha sozinho.

## Relatório final

- Arquivos alterados (por área) e o porquê.
- Comandos rodados + resultado (build, TEST_ONLY).
- Critério aberto → implementação (arquivo:linha) → teste que comprova (um a um).
- Onde o briefing estava errado ou incompleto (ou "em nada").
- Aprendizados candidatos (regra/decisão/gotcha que mereça SPEC/ARCHITECTURE/DEVELOPMENT/QUALITY/
  catálogo, ou "nenhum"). Não edite os docs canônicos; apenas proponha.
- Achados fora do escopo (bug/divergência visto no caminho e não corrigido) ou "nenhum".
- Dúvidas/pendências (ou "nenhuma").
```

**Fila de bugs.** Troque o cabeçalho e o escopo: `Você é o implementador da correção do <BUG-NNN>`,
`Branch: <fix/bug-nnn-slug>`, `Bug: <BUG-NNN> em BUG_REPORTS.md (sintoma, causa_raiz, impacto)`, cole o
bloco do bug, e "Escopo: corrija a causa raiz descrita (se ela estiver errada, pare e reporte com
evidência) e escreva um teste de regressão que falha sem a correção". Proibido também: editar
`BUG_REPORTS.md` (o orquestrador fecha o report; proponha no relatório o texto de `resolucao` e
`regressao`). No relatório, troque "Critério aberto → implementação" por "sintoma → correção
(arquivo:linha) → teste de regressão (nome) → prova de que falha sem a correção". Mantenha a seção
`## Relatório final` e a regra de comandos longos em primeiro plano.

**Modo diagnóstico primeiro** (causa incerta: flake, falha intermitente, sintoma sem reprodução).
Acrescente ao prompt:

```text
Mandato: diagnóstico antes de correção. 1) Reproduza o sintoma (sob carga/shards se for o caso) e
registre comandos e resultados. 2) Só corrija uma causa CONFIRMADA pela reprodução. Proibido: timeout
ou espera maior "no chute", retry que esconda a falha, desligar o teste. 3) Sem causa confirmada:
NÃO corrija; entregue o diagnóstico (hipóteses testadas, evidência, próximo experimento) e diga
explicitamente que o bug não está resolvido.
```

## 2. Reviewer — subagente novo a cada rodada

Revisor externo de risco alto: salve este prompt num arquivo e lance pelo runner do perfil
([runner Codex](runner-codex.md) no Claude Code, também para o revisor normal; [runner OpenCode](runner-opencode.md) com
`--role reviewer_risk` no Codex), sessão nova, sem `--session`. O revisor externo não roda build nem
testes: a evidência vem no prompt. Correções voltam ao implementador da unidade, nunca ao revisor.

A higiene mecânica (branch, árvore limpa, commits com trailer, push) não é trabalho do revisor: o
orquestrador roda `sk_unit.py hygiene` antes de abrir a rodada e só chama o revisor com ela verde.

```text
Você é o revisor adversarial da <US-NNN> no app Projeto. Não edite nada; audite e reporte.

  Worktree: <WT absoluto>   Branch: <feat/us-nnn-slug>   Plataforma: <ios|android>
  Diff:  `git -C <WT> log --oneline origin/main..HEAD` e `git -C <WT> diff origin/main...HEAD`
  US:    <US-NNN> em STORIES.md | Refs: <§x.y> | Rodada: <n> | Risco: <normal/alto>

Bloco da unidade:
<bloco da US colado literal, com casos de borda>

O que o implementador recebeu além da US (decisões já tomadas; não as reabra):
- Decisões do autor: <campo 8 do briefing + state.decisions da unidade, literais>
- Não-objetivos: <campo 5>
- Restrições do autor neste run: <state.constraints literal>
- Tipos de achado já rejeitados neste run (não reporte de novo): <CONTEXTO.md § Achados rejeitados>

Onde um defeito mais provavelmente se esconderia nesta unidade (comece por aqui, não pare aqui):
<campo 9 do briefing>

Evidência do orquestrador: <build e testes focados: comandos + resultado; `sk_unit.py hygiene` ok>;
em `android`, `make android-test`/`make parity` (o `make test-all` do SHA roda em paralelo com esta
revisão; nunca `make test-shards`).

Em unidade `android`, o brief da §0.3 (colado neste prompt) é o contexto do pacote: avalie o diff
contra ele e as fixtures/BI, sem exigir leitura da SPEC inteira. Leia as seções da SPEC citadas e,
do AGENTS.md, § "Guardrails (non-negotiable)" e § "Tests"; QUALITY.md e DEVELOPMENT.md só nas seções
que o diff tocar. Audite:
1. Cada critério aberto tem implementação correta e evidência real (não tautológica) no diff/testes?
2. Casos de borda da US e regressões nos subsistemas tocados.
3. Guardrails: offline-first, zero SDK, Kids/Parental Gate, hitbox ≥70pt, som de animal só no acerto,
   sem feedback negativo, Engine/Models/Validation sem SpriteKit/UIKit, sem loading.
4. Testes: cobrem o comportamento novo? Algum teste fraco, tautológico ou removido indevidamente?
5. Escopo e reuso: mudança fora do escopo? Código que duplica algo já existente (QUALITY.md item 7)?
   Código morto, warning novo, arquivo temporário?
6. Documentação: aprendizado claramente devido (SPEC/ARCHITECTURE/…)? Regra viva só na US?

Formato da resposta (obrigatório):
## Veredito
APROVAR | MUDANÇAS NECESSÁRIAS
## Achados
1. [blocker|major|minor|nit] <arquivo:linha> — problema — critério/§ afetado — por que importa —
   correção sugerida.
(ordem de severidade; "Nenhum." se não houver)
## Cobertura dos critérios
- <critério> → evidência encontrada / faltando
## Guardrails e testes
- <checagem> → ok / problema (detalhe)

Severidade: blocker = quebra critério, guardrail ou dado do usuário; major = comportamento errado
alcançável ou critério sem prova real; minor = defeito real de baixo impacto; nit = preferência.
Blockers e majors impedem o merge. O orquestrador faz a triagem de cada achado: seja específico, cite
`arquivo:linha` e diga por que importa (achado sem `arquivo:linha` volta como impreciso). Real e fora
do escopo da unidade → marque "[fora do escopo]" em vez de pedir correção. Não corrija, não marque
critérios, não crie PR.
```

Fila de bugs: troque `US`/critérios por `Bug: <BUG-NNN> em BUG_REPORTS.md` e audite 1) a causa raiz
corrigida (não só o sintoma), 2) o teste de regressão falha sem a correção, além dos itens 2–6.

**Rodada 2/3 (escopo estreito).** A rodada 2 só existe quando a rodada 1 teve **blocker ou major
aceito** (runbook §4); a 3ª só com a aprovação explícita do autor e usa este mesmo modo estreito.
Troque a lista "Audite" por:

```text
Esta é a rodada <n> (2 ou 3). A rodada anterior teve estes achados ACEITOS pelo orquestrador: <lista com ref>.
Audite SOMENTE: 1) cada achado aceito foi fechado (evidência no diff dos commits novos:
`git -C <WT> diff <sha da rodada anterior>..HEAD`); 2) a correção não quebrou nada nem saiu do escopo.
Não reabra achados rejeitados nem faça nova auditoria geral.
```

## 2.1 Revisão final Android do candidato/PR

Este modo é independente das rodadas estreitas 2/3. Use após fechamento, sync-main, publish e PR;
na primeira vez, em paralelo com a rodada 1 e o `test-gate` no mesmo SHA (runbook §4.1). Monte o prompt com o template §2 (auditoria completa) e acrescente:

```text
Revisão final da entrega Android, somente leitura.
Unidade: <ID>. PR: <repositório>#<número>, ID estável <pr_id>.
Candidato: <candidate_id>. Head <SHA completo>. Base main <SHA completo incorporado>.
Confira o candidato completo, critérios e integração com essa base. O branch deve permanecer
limpo e no mesmo SHA durante a revisão. Use o brief <conteúdo/trecho do brief compilado>.
Retorne o veredito e relatório do template §2. Não aprove com evidência incompleta.
Esta tentativa não autoriza correções adicionais; achados seguem triagem e limite do runbook §4.
```

Depois de uma correção (runbook §4.1 passo 6), a revisão final nova faz a auditoria completa **e**
substitui a rodada 2 estreita; acrescente:

```text
Fechamento dos achados aceitos. A revisão anterior (rodada 1 e/ou revisão final no SHA <sha>) teve
estes achados ACEITOS pelo orquestrador: <lista com ref>. Além da auditoria completa, confirme que
cada um foi fechado (`git -C <WT> diff <sha anterior>..HEAD`) e que a correção não quebrou nada.
Não reabra achados rejeitados: <lista com motivo>.
```

Para runner externo, `--final-review` registra identidade e prova automaticamente. Para nativo,
`review-final --start` precede o lançamento, e `--finish` importa a prova conferida pelo
orquestrador. Schema/comandos: [delivery-state.md](delivery-state.md). Cada retry é outra tentativa;
nunca sobrescreva um resultado ou apague tentativa incompleta antiga.

## 3. Fixer — continuação da sessão do coder

```text
O review adversarial da <US-NNN> (rodada <n>) levantou achados; o orquestrador fez a triagem e estes
foram ACEITOS. Corrija CADA um (não há deferimento: se um deles estiver errado ou for inviável, PARE e
explique com evidência). Não mexa no que não está na lista. Depois (tudo em primeiro plano; não deixe
job em segundo plano nem encerre o turno "aguardando retomada"):
- rode o gate da plataforma do que mudou: `ios` → `make build` + `make test TEST_ONLY=...`;
  `android` → `make android-test` + `make parity` (+ `make test-all` só no caso do item 2 do
  template §1; instrumentado só com `Scripts/run_android.py`, sem ele pare e reporte);
- commit em PT-BR (trailer: <trailer>);
- `git push` na mesma branch.

Achados aceitos:
<somente os aceitos, copiados literalmente do revisor, com a nota de triagem se houver>

## Relatório final

- Por achado → status (corrigido/defendido+motivo) + evidência (arquivo/teste).
```

No runner OpenCode, envie este prompt com `run --session <ses_…>` para manter a sessão e troque o
`git push` por "não faça push; o orquestrador publica". A última mensagem leva a seção
`## Relatório final`; árvore suja ou seção ausente devolve `status: incomplete` (saída ≠ 0) e a mesma
sessão é retomada com `--session`.

## 4. Árbitro — subagente novo a cada chamada (papel `arbiter`, opcional)

Somente leitura, contexto frio, uma chamada curta por decisão. Existe quando o perfil do run tem
`arbiter` (runbook § Árbitro diz quando chamar). O árbitro **opina**; quem grava a triagem, marca
critérios e fala com o autor continua sendo o orquestrador. Ele nunca recebe o relatório do
implementador como prova: recebe o que conferir no código.

### 4.1 Triagem contestada

```text
Você é o árbitro de uma triagem de code review no app Projeto. Não edite nada. O revisor levantou os
achados abaixo e o orquestrador quer REJEITAR (ou não sabe decidir). Decida cada um com evidência do
código, não com a opinião de nenhum dos dois.

  Worktree: <WT absoluto>   Diff: `git -C <WT> diff origin/main...HEAD`
  Unidade:  <US-NNN — título> | Refs: <§x.y> | Risco: <normal/alto>
  Decisões do autor e não-objetivos: <literais>

Achados em disputa:
1. [<severidade>] <arquivo:linha> — <texto literal do revisor>
   Motivo do orquestrador para rejeitar: <motivo>

Para cada um leia o `arquivo:linha`, o entorno e a § citada. Responda:
## Decisões
1. ACEITAR | REJEITAR — severidade correta: <blocker|major|minor|nit> — evidência (arquivo:linha ou §)
   — em uma frase, o que acontece com o usuário se ficar como está.
Regra: na dúvida entre aceitar e rejeitar um blocker ou major, ACEITAR. Rejeição de blocker que você
confirmar ainda vai ao autor.
```

### 4.2 Verificação de critérios (unidade de risco alto)

```text
Você é o árbitro da verificação de critérios da <US-NNN> no app Projeto, último portão antes do merge
automático. Não edite nada. Para cada critério, decida se a prova é real.

  Worktree: <WT absoluto>   Diff: `git -C <WT> diff origin/main...HEAD`
  Suíte completa do orquestrador: <resultado; caminho do run.json; flakes>
  Decisões do autor: <literais>

Critérios e a evidência que o orquestrador pretende usar:
1. <critério literal> → <teste/comando/arquivo:linha>

Para cada critério, abra o teste e o código que ele exercita. Responda:
## Critérios
1. COMPROVADO | NÃO COMPROVADO | SÓ O AUTOR VERIFICA — evidência (teste + arquivo:linha) — se não
   comprovado: o que falta (teste tautológico, caminho não exercitado, critério lido de forma estreita).
## Riscos fora dos critérios
- <regressão ou guardrail que o diff ameaça e nenhum teste cobre> (ou "nenhum")
Prova tautológica = o teste passaria mesmo com a implementação removida ou errada.
```

### 4.3 Briefing do pré-voo (orquestrador de modelo mais fraco que o árbitro: perfil leve do Claude Code; OpenCode)

```text
Você é o árbitro do pré-voo de um run da skill skipper no app Projeto. Não edite nada no
repositório. Escreva o briefing de cada unidade da fila abaixo, no formato dos nove campos de
`<SKILL_DIR>/references/handoff-templates.md` § 0.1 (leia essa seção primeiro).

  Checkout de leitura: <caminho com origin/main atual>
  Fila: <IDs, títulos, fase, critérios abertos>

Para cada unidade leia o bloco em STORIES.md (ou BUG_REPORTS.md), as § da SPEC citadas e o código que
ela toca; confira com busca cada arquivo/símbolo que citar. Devolva um bloco Markdown por unidade com
os nove campos, a classificação de risco com o motivo, as dependências entre unidades e a ordem
sugerida, e a lista de decisões de produto previsíveis (pergunta + alternativas + recomendação).
```

## 5. Corpo do PR

```markdown
## <US-NNN> — <título>

Refs: <§x.y da SPEC> · Fase <...> · Plataforma: <ios|android> · Story: `STORIES.md`.

### O que mudou
<2–4 bullets por área>

### Verificação do orquestrador
- <critério> → <evidência: teste/comando/arquivo:linha>
- Gate: `make test-shards` (iOS) | `make android-test` + `make parity` + `make test-all` no SHA
  mesclado (Android, D-065) — <verde / retry registrado: ...>
- Árbitro (se houve): <critérios comprovados / divergência e como foi resolvida>

### Implementação
- <papel: implementer (DeepSeek V4.1 Flash max) | implementer_risk (perfil do run; unidade [Opus]
  ou fundação Android) | implementer_fallback (Sonnet high, motivo: <erro de capacidade do runner>)>

### Review adversarial
- Rodada 1 (<harness/modelo/esforço>; risco <normal/alto>): <n achados> → aceitos: <lista> ·
  rejeitados: <achado — motivo>
- Android: revisão final em paralelo com a rodada 1 (<review_id>, mesmo SHA) — <veredito, achados,
  aceitos/rejeitados>; revisão final após a correção (rodada 2) — <fechamento + auditoria completa>
- Rodada 2 (iOS, se houve, escopo estreito): <fechamento> · ou "dispensada: só minor/nit aceitos,
  conferidos pelo orquestrador no diff <sha>..<sha>"
- Rodada 3 (se houve, autorizada pelo autor, escopo estreito): <fechamento — aprovação registrada
  no registro da rodada>
- **Majors rejeitados (auditar):** <achado — motivo da rejeição — árbitro: confirmou/não houve> (ou "nenhum")

### Aprendizados e decisões
- <SPEC §0 #NNN (resumo) / ARCHITECTURE / ... / "nenhum">

### Pendência (se houver)
- <QA do autor: checklist resumido / asset: ...>

Commit base: `<sha>` · Verificação inicial da main: `<sha origin/main>` ·
Fluxo autorizado pela skill `skipper` (autorização permanente da invocação, <data>).
```

## 6. Relatório final do run (também no RUN_LOG.md)

```markdown
## Relatório final

- Run: <run-id> · escopo: <input> · período: <início>→<fim>
- Resultado: <x US mergeadas / y aguardando autor / z puladas (já entregues)>
- Por US: <US-NNN> — <título> — PR #<n> — <desfecho> (<pendência se houver>)

### Resumo do que foi feito
<3–6 bullets: funcionalidades, docs canônicos atualizados, decisões registradas>

### Pendências abertas (se houver)
- <US>: <pergunta/QA/asset> — <o que fazer>

### Majors rejeitados na triagem (auditar)
- <unidade> — PR #<n> — <achado> — <motivo> (ou "nenhum")

### Candidatos a bug (do CONTEXTO.md)
- <flake reincidente / achado fora do escopo / divergência SPEC × código> — <evidência> — registrar?
  (só com pedido do autor, pelo RUNBOOK_NEW_BUG_REPORT.md)

### Métricas do run
<saída de `sk_metrics.py report --run "$RUN_DIR"`: tokens por papel e por unidade, achados aceitos/
rejeitados por severidade, rodadas; fontes sem leitura aparecem como indisponíveis, não como zero>

Skill livre para um novo run? <sim/não (motivo)>
```
