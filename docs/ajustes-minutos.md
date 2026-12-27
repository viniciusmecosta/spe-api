# Duração dos ajustes

O banco armazena a duração solicitada e aprovada em minutos inteiros nas colunas `amount_minutes` e `approved_amount_minutes`. Para criar abonos ou revisar excedentes, envie `amount_minutes` ou `approved_amount_minutes` como números inteiros. As respostas de ajustes incluem esses campos; relatórios também podem apresentá-los.

Para manter integrações anteriores, a API ainda aceita e retorna `amount_hours` e `approved_amount_hours`. Não envie a mesma duração nas duas unidades na mesma requisição. Conversões de horas para minutos arredondam para o inteiro mais próximo; nos empates, afastam-se de zero. Valores positivos que arredondariam para zero não são aceitos para abonos.

A migração `013` ([`013_adjustment_minutes.py`](../alembic/versions/013_adjustment_minutes.py)) aplica o mesmo arredondamento aos registros existentes. Ao desfazê-la, os valores em horas são reconstruídos a partir dos minutos e não recuperam frações de minuto descartadas na migração.

## Composição do `DAILY_EXCESS` (migração `014`)

A migração `014` ([`014_daily_excess_composition.py`](../alembic/versions/014_daily_excess_composition.py)) adiciona a decomposição estruturada do excedente diário em jornada excedente e retorno antecipado do almoço:

- `adjustment_requests`: novas colunas `work_excess_minutes` e `early_return_minutes` (`Integer`, anuláveis).
- `daily_summaries`: novas colunas `work_excess_minutes` e `early_return_minutes` (`Numeric(14, 6)`, `NOT NULL DEFAULT 0`), protegidas pela constraint `ck_daily_summaries_excess_components_nonnegative` (`work_excess_minutes >= 0 AND early_return_minutes >= 0`).

### Regra de divisão única e arredondamento (`ROUND_HALF_UP`)

As parcelas nunca são arredondadas de forma independente para depois serem somadas. A regra pura vive em [`app/shared/daily_excess_composition.py`](../app/shared/daily_excess_composition.py):

- `T = max(0, total_excess_seconds)`
- `A = min(T, max(0, early_return_seconds))`
- `almoco_min = clamp(round_half_up(A / 60), 0, total_min)`
- `jornada_min = total_min - almoco_min`

Em `daily_summaries`, tanto `excess_minutes` quanto `early_return_minutes` são quantizados em 6 casas decimais com `ROUND_HALF_UP` (com `early_return_minutes` limitado a `excess_minutes`), e `work_excess_minutes` é obtido pela diferença exata (`excess_minutes - early_return_minutes`).

### Registros legados e valores indisponíveis

Para exibir a composição sem gravar no banco nem reabrir folhas durante leituras, a resolução segue a ordem de prioridade abaixo:

1. Colunas estruturadas válidas da própria fonte (não negativas, somando o total; em `daily_summaries`, rejeitando `0 + 0` quando `excess_minutes > 0`).
2. Outra fonte estruturada válida do mesmo colaborador, dia e total (`adjustment_requests` ↔ `daily_summaries`).
3. Leitura auxiliar de `reason_text` pelos padrões `(\d+)min de jornada excedente` e `(\d+)min de almoço adiantado`, aceitando apenas uma parcela quando ela sozinha explica o total; padrões duplicados, inconsistentes ou ambíguos são rejeitados e `0 + 0` com total positivo nunca é aceito.

Quando a composição não estiver disponível:

- Na API de ajustes (`metadata_info`), `jornada_excedente_minutos` e `almoco_adiantado_minutos` retornam `null`.
- Nos relatórios (`DailyExcessInfo`), `work_excess_minutes` / `early_return_minutes` retornam `0` e `work_excess_time` / `early_return_time` retornam `"00:00"`.

### Exemplo de `DAILY_EXCESS` em `GET /api/v1/adjustments`

```json
{
  "id": 42,
  "user_id": 7,
  "user_name": "Ana Silva",
  "adjustment_type": "DAILY_EXCESS",
  "target_date": "2026-12-15",
  "status": "APPROVED",
  "manager_id": 2,
  "manager_name": "Carlos Gestor",
  "amount_minutes": 45,
  "approved_amount_minutes": 30,
  "metadata_info": {
    "tempo_excedente_minutos": 45,
    "tempo_aprovado_minutos": 30,
    "motivo": "Excedente automático detectado: 30min de jornada excedente, 15min de almoço adiantado",
    "jornada_excedente_minutos": 30,
    "almoco_adiantado_minutos": 15,
    "trabalhado_minutos": 525,
    "expediente_previsto_minutos": 480,
    "periodo_fechado": false
  }
}
```

## Reversão parcial (`PUT /api/v1/adjustments/admin/{id}/revert-status`)

Restrito a `MAINTAINER`, o endpoint aceita o campo opcional `approved_amount_minutes` (`int | null`, `>= 0`). O campo é aplicado apenas quando o ajuste é do tipo `DAILY_EXCESS` (para outros tipos, é ignorado). Quando o novo status é igual ao status atual, o ajuste é retornado sem alteração.

| Novo `status` | `approved_amount_minutes` enviado | Valor gravado | Resposta |
| --- | --- | --- | --- |
| `PENDING` | omitido ou qualquer valor `>= 0` | `null` | `200 OK` (reverte ação se vinha de `APPROVED`) |
| `REJECTED` | omitido ou qualquer valor `>= 0` | `0` | `200 OK` (reverte ação se vinha de `APPROVED`) |
| `APPROVED` | omitido ou `null` | `amount_minutes` (integral) | `200 OK` |
| `APPROVED` | `0 <= valor <= amount_minutes` | `valor` | `200 OK` |
| `APPROVED` | `valor > amount_minutes` | não altera | `400 Bad Request` |
| qualquer | `valor < 0` | não altera | `422 Unprocessable Content` |

Exemplo de requisição de reversão parcial:

```json
{
  "status": "APPROVED",
  "comment": "Aprovação parcial revisada após conferência",
  "approved_amount_minutes": 20
}
```

## Ordem de implantação e limites do downgrade (`014`)

- **Implantação (expand-first)**: aplique a migração `014` antes (ou durante o rollout) da nova versão da aplicação. Como as colunas em `adjustment_requests` são anuláveis e em `daily_summaries` têm `DEFAULT 0`, a versão anterior continua operando normalmente enquanto o rollout é concluído.
- **Backfill no `upgrade()`**: preenche `adjustment_requests` quando `reason_text` é não ambíguo e fecha exatamente com `amount_minutes`, e preenche `daily_summaries` quando há um único ajuste `DAILY_EXCESS` ativo com composição válida e mesmo total.
- **Downgrade (`014 -> 013`)**: remove as colunas `work_excess_minutes` e `early_return_minutes` de ambas as tabelas e a constraint `ck_daily_summaries_excess_components_nonnegative`. Os campos `amount_minutes`, `approved_amount_minutes`, `excess_minutes` e `reason_text` são preservados, mas composições estruturadas que não constem no `reason_text` são descartadas.
