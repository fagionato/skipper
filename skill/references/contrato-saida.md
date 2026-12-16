# Contrato de saída do `sk_unit.py`

Todo subcomando imprime **um JSON** em stdout (`{"ok", "step", "unit", "done", "failed", ...}`)
e termina com um código de saída estável. O orquestrador decide o próximo passo pelo código.

| Código | Significado | `ok` / `failed` | Ação do orquestrador |
|---|---|---|---|
| `0` | comando concluído | `true` / `null` | seguir o fluxo |
| `1` | checagem do procedimento falhou | `false` / `{"check","detail"}` | tratar o diagnóstico; não repetir às cegas |
| `2` | uso ou ambiente inválido | `false` / `{"check":"uso_ou_ambiente"\|"estado","detail"}` | corrigir adaptador/comando/estado antes de retomar |
| `3` | pendente de CI/merge (`merge` ou `reconcile` com `merge=label` ou `ci=reconcile`) | `true` / `null`; `pending: true`, `status: "pending"` | **não é falha nem sucesso**: encerrar o turno e reavaliar depois com `reconcile` ou repetindo o comando |

## Pendência de CI/merge

- O comando `merge` não bloqueia com `--watch`; ele registra `queue[i].pending_ci =
  {"pr": <número>, "head": <sha>, "since": <ISO local>}` e sai com `3`.
- `reconcile` (ou repetir `merge`) reavalia o PR:
  - `MERGED` com o head esperado: conclui a entrega e limpa `pending_ci`;
  - `CLOSED` sem merge: falha `pr_closed` e limpa `pending_ci`;
  - aberto: continua pendente (`3`), preservando `since` se PR/head não mudaram;
    head divergente inicia novo ciclo (novo `since`, gates revalidados).
- Acima de `delivery.ci_timeout_min` (padrão 60 min) o pendente vira falha estruturada
  `ci_timeout` (código `1`) com `step` e `evidence`.
- Com `delivery.auto_merge=false`, `merge`/`reconcile` só prosseguem com o verde do autor
  (`qa-green`) ou com `pending_ci` vigente correspondente a PR/head; senão falham
  `auto_merge_disabled`.

## Estados de saída que não são JSON de falha

`sk_state.die` (estado ilegível ou recusado) também sai com `2`; erros de argumento do
`argparse` saem com `2` sem JSON. Qualquer outra exceção não tratada é bug do script.
