
import sys
import boto3
from copy import deepcopy

from awsglue.context import GlueContext
from awsglue.job import Job
from awsglue.utils import getResolvedOptions

from pyspark.context import SparkContext
from pyspark.sql import functions as F


SILVER_DATABASE = "iot_lakehouse"
SILVER_TABLE = "azure_silver"
SILVER_PARTITION_KEYS = ["ano", "mes", "dia", "id_maquina"]


def register_silver_partitions(partition_rows):
    glue = boto3.client("glue")
    table = glue.get_table(
        DatabaseName=SILVER_DATABASE,
        Name=SILVER_TABLE
    )["Table"]
    storage_descriptor = table["StorageDescriptor"]
    partition_inputs = []

    for row in partition_rows:
        values = [str(row[key]) for key in SILVER_PARTITION_KEYS]
        location = SILVER_PATH.rstrip("/") + "".join(
            f"/{key}={value}"
            for key, value in zip(SILVER_PARTITION_KEYS, values)
        )
        partition_descriptor = deepcopy(storage_descriptor)
        partition_descriptor["Location"] = location
        partition_inputs.append({
            "Values": values,
            "StorageDescriptor": partition_descriptor
        })

    for start in range(0, len(partition_inputs), 100):
        response = glue.batch_create_partition(
            DatabaseName=SILVER_DATABASE,
            TableName=SILVER_TABLE,
            PartitionInputList=partition_inputs[start:start + 100]
        )
        failures = [
            error for error in response.get("Errors", [])
            if error.get("ErrorDetail", {}).get("ErrorCode")
            != "AlreadyExistsException"
        ]
        if failures:
            raise RuntimeError(
                "Falha ao registrar particoes Silver: "
                + str(failures)
            )

    print("Particoes Silver registradas:", len(partition_inputs))


# =========================================================
# 1. PARAMETROS
# =========================================================

args = getResolvedOptions(
    sys.argv,
    [
        "JOB_NAME",
        "BRONZE_PATH",
        "SILVER_PATH",
        "REJECTED_PATH"
    ]
)

BRONZE_PATH = args["BRONZE_PATH"]
SILVER_PATH = args["SILVER_PATH"]
REJECTED_PATH = args["REJECTED_PATH"]


# =========================================================
# 2. INICIALIZACAO
# =========================================================

sc = SparkContext.getOrCreate()
glue_context = GlueContext(sc)
spark = glue_context.spark_session

job = Job(glue_context)
job.init(args["JOB_NAME"], args)

# Configura a sessao Spark para o horario de Brasilia.
# Os timestamps com offset original serao interpretados
# como instantes absolutos e apresentados em America/Sao_Paulo.
spark.conf.set("spark.sql.session.timeZone", "America/Sao_Paulo")

print("========================================")
print("INICIANDO PROCESSAMENTO BRONZE -> SILVER")
print("========================================")


# =========================================================
# 3. LEITURA DO BRONZE COM JOB BOOKMARK
# =========================================================

bronze = glue_context.create_dynamic_frame.from_options(
    connection_type="s3",
    connection_options={
        "paths": [BRONZE_PATH],
        "recurse": True
    },
    format="json",
    format_options={
        "multiline": False
    },
    transformation_ctx="bronze_source"
)

df = bronze.toDF()

if not df.take(1):
    print("Nenhum arquivo novo encontrado no Bronze.")
    job.commit()
    print("Job finalizado sem novos dados.")
    sys.exit(0)


# =========================================================
# 4. VALIDACAO DOS CAMPOS DE ORIGEM
# =========================================================

required_columns = [
    "machine",
    "sequence",
    "timestamp",
    "temperature",
    "vibration",
    "temperature_threshold",
    "vibration_threshold"
]

missing_columns = [
    name for name in required_columns
    if name not in df.columns
]

if missing_columns:
    raise ValueError(
        "Campos ausentes no Bronze: "
        + ", ".join(missing_columns)
    )

# Evita conflitos com nomes de colunas de particao
# eventualmente inferidos pelo Glue.
for name in ["ano", "mes", "dia", "hora"]:
    if name in df.columns:
        df = df.drop(name)


# =========================================================
# 5. PADRONIZACAO DOS CAMPOS
# =========================================================

df = (
    df
    .withColumn(
        "id_maquina",
        F.trim(F.col("machine").cast("string"))
    )
    .withColumn(
        "sequencia",
        F.col("sequence").cast("long")
    )
    .withColumn(
        "timestamp_original",
        F.col("timestamp").cast("string")
    )
    .withColumn(
        "temperatura_motor",
        F.col("temperature").cast("double")
    )
    .withColumn(
        "vibracao",
        F.col("vibration").cast("double")
    )
    .withColumn(
        "limite_temperatura",
        F.col("temperature_threshold").cast("double")
    )
    .withColumn(
        "limite_vibracao",
        F.col("vibration_threshold").cast("double")
    )
    .withColumn(
        "data_hora",
        F.to_timestamp(
            F.col("timestamp").cast("string"),
            "yyyy-MM-dd'T'HH:mm:ssXXX"
        )
    )
    .withColumn(
        "arquivo_origem",
        F.input_file_name()
    )
)


# =========================================================
# 6. IDENTIFICACAO DE REGISTROS INVALIDOS
# =========================================================

df = df.withColumn(
    "motivo_rejeicao",
    F.when(
        F.col("id_maquina").isNull()
        | (~F.col("id_maquina").rlike(
            r"^pick-and-place-(0[1-9]|10)$"
        )),
        "Identificador de maquina invalido"
    )
    .when(
        F.col("sequencia").isNull()
        | (F.col("sequencia") < 0),
        "Sequencia ausente ou invalida"
    )
    .when(
        F.col("data_hora").isNull(),
        "Timestamp ausente ou invalido"
    )
    .when(
        F.col("temperatura_motor").isNull()
        | F.isnan("temperatura_motor"),
        "Temperatura ausente ou invalida"
    )
    .when(
        F.col("vibracao").isNull()
        | F.isnan("vibracao"),
        "Vibracao ausente ou invalida"
    )
    .when(
        F.col("limite_temperatura").isNull()
        | F.isnan("limite_temperatura"),
        "Limite de temperatura invalido"
    )
    .when(
        F.col("limite_vibracao").isNull()
        | F.isnan("limite_vibracao"),
        "Limite de vibracao invalido"
    )
)

df_rejected = df.filter(
    F.col("motivo_rejeicao").isNotNull()
)

df_valid = df.filter(
    F.col("motivo_rejeicao").isNull()
)


# =========================================================
# 7. DEDUPLICACAO
# =========================================================

# A identificacao considera maquina, sequencia e timestamp.
# Isso evita descartar leituras de maquinas diferentes
# que compartilham o mesmo numero de sequencia.

df_valid = df_valid.dropDuplicates(
    [
        "id_maquina",
        "sequencia",
        "timestamp_original"
    ]
)


# =========================================================
# 8. PARTICIONAMENTO
# =========================================================

df_valid = (
    df_valid
    .withColumn(
        "ano",
        F.date_format("data_hora", "yyyy")
    )
    .withColumn(
        "mes",
        F.date_format("data_hora", "MM")
    )
    .withColumn(
        "dia",
        F.date_format("data_hora", "dd")
    )
)


# =========================================================
# 9. ESTRUTURA FINAL DO SILVER
# =========================================================

df_silver = df_valid.select(
    "id_maquina",
    "sequencia",
    "timestamp_original",
    "data_hora",
    "temperatura_motor",
    "vibracao",
    "limite_temperatura",
    "limite_vibracao",
    "arquivo_origem",
    "ano",
    "mes",
    "dia"
)

# =========================================================
# 9.1. CARGA INCREMENTAL: COMPARACAO COM SILVER EXISTENTE
# =========================================================

chaves = [
    "id_maquina",
    "sequencia",
    "timestamp_original"
]

# Verifica se ja existem arquivos Parquet no layout esperado.
silver_uri = SILVER_PATH.replace("s3://", "", 1)
silver_bucket, _, silver_prefix = silver_uri.partition("/")

s3 = boto3.client("s3")
response = s3.list_objects_v2(
    Bucket=silver_bucket,
    Prefix=silver_prefix.rstrip("/") + "/ano=",
    MaxKeys=1000
)

has_silver_parquet = any(
    obj["Key"].endswith(".parquet")
    for obj in response.get("Contents", [])
)

if has_silver_parquet:
    df_existing = (
        spark.read
        .option("basePath", SILVER_PATH)
        .parquet(
            f"{SILVER_PATH.rstrip('/')}/ano=*/mes=*/dia=*/id_maquina=*/*.parquet"
        )
        .select(*chaves)
        .dropDuplicates(chaves)
    )
else:
    print("Silver sem Parquet no layout esperado. Iniciando carga.")
    df_existing = df_silver.select(*chaves).limit(0)

df_silver = df_silver.join(
    df_existing,
    on=chaves,
    how="left_anti"
)

print(
    "Novos registros pendentes para gravacao:",
    df_silver.count()
)

# =========================================================
# 10. CONTAGEM DOS REGISTROS
# =========================================================

valid_count = df_silver.count()
rejected_count = df_rejected.count()

print("Registros validos:", valid_count)
print("Registros rejeitados:", rejected_count)

partition_rows = (
    df_valid
    .select(*SILVER_PARTITION_KEYS)
    .distinct()
    .collect()
)

# =========================================================
# 11. GRAVACAO NO SILVER
# =========================================================

if valid_count > 0:
    (
        df_silver.write
        .mode("append")
        .format("parquet")
        .option("compression", "snappy")
        .partitionBy(
            "ano",
            "mes",
            "dia",
            "id_maquina"
        )
        .save(SILVER_PATH)
    )

    print("Dados validos gravados no S3 Silver.")

if partition_rows:
    register_silver_partitions(partition_rows)


# =========================================================
# 12. GRAVACAO DOS REJEITADOS
# =========================================================

if rejected_count > 0:

    (
        df_rejected.write
        .mode("append")
        .format("parquet")
        .option("compression", "snappy")
        .save(REJECTED_PATH)
    )

    print("Registros rejeitados armazenados.")


# =========================================================
# 13. FINALIZACAO
# =========================================================

job.commit()

print("========================================")
print("PROCESSAMENTO FINALIZADO")
print("Validos:", valid_count)
print("Rejeitados:", rejected_count)
print("========================================")

