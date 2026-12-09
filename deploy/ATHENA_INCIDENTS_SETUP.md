# Eventos de incidentes na Gold (sem alterar as dashboards)

Este complemento preserva o contrato de `/api/management` consumido por `assets/js/gerencial.js`.
Nenhum HTML, CSS ou JavaScript de dashboard foi alterado.

## Fluxo

1. `azure_iot_gateway.py` identifica um incidente real após cinco leituras consecutivas acima dos limites, respeitando o limite diário de cinco eventos e os motivos existentes.
2. O payload do IoT Hub inclui `incidents`, sem misturar esses eventos com `alerts`/`criticals`.
3. `azure_eventhub_to_s3.py` grava os eventos em `s3://lakehouse-vibradata-bronze/telemetria_azure_incidentes/`.
4. `glue_bronze_incidents_to_silver.py` converte JSON Lines em Parquet Silver.
5. `glue_silver_incidents_to_gold.py` publica os eventos na Gold e atualiza as partições do Glue Catalog.
6. `management_api.py` consulta `iot_lakehouse.gold_azure_incidents` pelo Athena.

O campo `reason` é preservado; portanto, o painel só conta como incidente combinado os eventos `temperatura_e_vibracao`. Leituras anômalas e contadores `alerts` não são convertidos em incidentes.

## 1. Configuração do backend

No `.env` da EC2, acrescente:

```dotenv
GOLD_INCIDENTS_TABLE=gold_azure_incidents
GLUE_DATABASE=iot_lakehouse
AWS_REGION=us-east-1
ATHENA_OUTPUT=s3://lakehouse-vibradata-gold/athena-results/
```

A role de instância EC2 precisa permitir Athena `StartQueryExecution`, `GetQueryExecution`, `GetQueryResults`, `StopQueryExecution` e escrita/leitura no prefixo `athena-results/`.

## 2. Criar a tabela Gold no Athena

Execute no Athena, região `us-east-1`, database `iot_lakehouse`:

```sql
CREATE EXTERNAL TABLE IF NOT EXISTS iot_lakehouse.gold_azure_incidents (
  machine_id string,
  event_time timestamp,
  reason string,
  temperature double,
  vibration double
)
PARTITIONED BY (
  year string,
  month string,
  day string
)
STORED AS PARQUET
LOCATION 's3://lakehouse-vibradata-gold/gold_azure_incidents/'
TBLPROPERTIES ('parquet.compress'='SNAPPY');
```

## 3. Enviar os scripts Glue para o S3

A partir da raiz do projeto na EC2:

```bash
aws s3 cp glue_bronze_incidents_to_silver.py   s3://lakehouse-vibradata-silver/_scripts/glue_bronze_incidents_to_silver.py

aws s3 cp glue_silver_incidents_to_gold.py   s3://lakehouse-vibradata-gold/_scripts/glue_silver_incidents_to_gold.py
```

## 4. Criar dois Glue Jobs

Crie os jobs na região `us-east-1`, com role `LabRole` (ou a role Glue já usada pelo projeto), Glue 4.0 e worker type/quantidade compatíveis com os jobs existentes.

**Job 1: `pick-and-place-bronze-incidents-to-silver`**

- Script: `s3://lakehouse-vibradata-silver/_scripts/glue_bronze_incidents_to_silver.py`
- Arguments:

```text
--BRONZE_PATH = s3://lakehouse-vibradata-bronze/telemetria_azure_incidentes/
--SILVER_PATH = s3://lakehouse-vibradata-silver/telemetria_azure_incidentes_silver/
```

**Job 2: `pick-and-place-silver-incidents-to-gold`**

- Script: `s3://lakehouse-vibradata-gold/_scripts/glue_silver_incidents_to_gold.py`
- Arguments:

```text
--SILVER_PATH = s3://lakehouse-vibradata-silver/telemetria_azure_incidentes_silver/
--GOLD_PATH = s3://lakehouse-vibradata-gold/gold_azure_incidents/
--DATABASE = iot_lakehouse
--TABLE = gold_azure_incidents
--ATHENA_OUTPUT = s3://lakehouse-vibradata-gold/athena-results/
```

## 5. Ordem de execução

Depois de atualizar e reiniciar o gateway e o consumidor `azure_eventhub_to_s3.py`:

1. Aguarde novos eventos reais serem gravados na Bronze.
2. Execute `pick-and-place-bronze-incidents-to-silver`.
3. Execute `pick-and-place-silver-incidents-to-gold`.
4. Valide no Athena:

```sql
SELECT machine_id, event_time, reason, temperature, vibration
FROM iot_lakehouse.gold_azure_incidents
ORDER BY event_time DESC
LIMIT 20;
```

5. Reinicie o backend Python e teste `/api/management?period=7d`.

## Observações importantes

- A tabela Gold antiga `gold` contém apenas agregados de incidentes sem `reason` e com cobertura curta. Ela não é usada para inferir incidentes combinados.
- Os eventos históricos anteriores à implantação deste complemento não são reconstruídos a partir de `anomalous_readings` ou `alerts`. A Gold de incidentes começa a acumular eventos reais a partir da implantação.
- O timezone de processamento permanece `America/Sao_Paulo`.
- `management_api.py` mantém os campos esperados pelo frontend. `temperature_peak` e `vibration_peak` continuam presentes no JSON, mas como `null`, pois a tabela Gold horária guarda médias e não máximos brutos; o painel gerencial atual não utiliza esses campos.
