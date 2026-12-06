import sys
import time
import boto3
from awsglue.utils import getResolvedOptions
from pyspark.context import SparkContext
from awsglue.context import GlueContext
from awsglue.job import Job
from pyspark.sql import functions as F

args = getResolvedOptions(
    sys.argv,
    [
        "JOB_NAME",
        "SILVER_PATH",
        "GOLD_PATH",
        "DATABASE",
        "TABLE",
        "ATHENA_OUTPUT",
    ],
)

REGION = "us-east-1"
TIMEZONE = "America/Sao_Paulo"

sc = SparkContext.getOrCreate()
glue_context = GlueContext(sc)
spark = glue_context.spark_session
job = Job(glue_context)
job.init(args["JOB_NAME"], args)

# Keep all time-based grouping consistent with the project.
spark.conf.set("spark.sql.session.timeZone", TIMEZONE)
spark.conf.set("spark.sql.sources.partitionOverwriteMode", "static")

silver_path = args["SILVER_PATH"].rstrip("/") + "/"
gold_path = args["GOLD_PATH"].rstrip("/") + "/"

required = {
    "id_maquina",
    "data_hora",
    "temperatura_motor",
    "vibracao",
    "limite_temperatura",
    "limite_vibracao",
}

print(f"Reading Silver from {silver_path}")
silver = spark.read.option("basePath", silver_path).parquet(silver_path + "ano=*")

missing = required.difference(silver.columns)
if missing:
    raise RuntimeError(f"Silver schema is missing columns: {sorted(missing)}")

# Normalize types and discard malformed rows; preserve source timestamp semantics.
base = (
    silver
    .select(
        F.col("id_maquina").cast("string").alias("machine_id"),
        F.col("data_hora").cast("timestamp").alias("event_time"),
        F.col("vibracao").cast("double").alias("vibration"),
        F.col("temperatura_motor").cast("double").alias("temperature"),
        F.col("limite_vibracao").cast("double").alias("vibration_limit"),
        F.col("limite_temperatura").cast("double").alias("temperature_limit"),
    )
    .where(
        F.col("machine_id").isNotNull()
        & F.col("event_time").isNotNull()
        & F.col("vibration").isNotNull()
        & F.col("temperature").isNotNull()
        & F.col("vibration_limit").isNotNull()
        & F.col("temperature_limit").isNotNull()
    )
)

# Hourly aggregate. This counts anomalous readings, not distinct incidents.
hourly = (
    base
    .withColumn("hour_start", F.date_trunc("hour", F.col("event_time")))
    .groupBy("machine_id", "hour_start")
    .agg(
        F.avg("vibration").alias("avg_vibration"),
        F.avg("temperature").alias("avg_temperature"),
        F.sum(
            F.when(
                (F.col("vibration") >= F.col("vibration_limit"))
                | (F.col("temperature") >= F.col("temperature_limit")),
                F.lit(1),
            ).otherwise(F.lit(0))
        ).cast("long").alias("anomalous_readings"),
        F.count(F.lit(1)).cast("long").alias("readings"),
    )
    .withColumn("period", F.date_format("hour_start", "yyyy-MM-dd HH:mm:ss"))
    .withColumn("year", F.date_format("hour_start", "yyyy"))
    .withColumn("month", F.date_format("hour_start", "MM"))
    .withColumn("day", F.date_format("hour_start", "dd"))
    .select(
        "machine_id",
        "period",
        "avg_vibration",
        "avg_temperature",
        "anomalous_readings",
        "readings",
        "year",
        "month",
        "day",
    )
)

row_count = hourly.count()
if row_count == 0:
    raise RuntimeError("Silver produced zero Gold rows; existing Gold was not replaced.")

machine_count = hourly.select("machine_id").distinct().count()
print(f"Gold rows={row_count}; machines={machine_count}")

# Full deterministic refresh: this target is exclusively gold_azure/.
# Silver is retained and the legacy gold/ prefix is never touched.
(
    hourly
    .repartition("year", "month", "day")
    .write
    .mode("overwrite")
    .format("parquet")
    .option("compression", "snappy")
    .partitionBy("year", "month", "day")
    .save(gold_path)
)

# Register newly written partitions in the existing Glue Catalog table.
athena = boto3.client("athena", region_name=REGION)
response = athena.start_query_execution(
    QueryString=f"MSCK REPAIR TABLE {args['DATABASE']}.{args['TABLE']}",
    QueryExecutionContext={"Database": args["DATABASE"]},
    ResultConfiguration={"OutputLocation": args["ATHENA_OUTPUT"]},
)
query_id = response["QueryExecutionId"]

while True:
    execution = athena.get_query_execution(QueryExecutionId=query_id)
    state = execution["QueryExecution"]["Status"]["State"]
    if state in ("SUCCEEDED", "FAILED", "CANCELLED"):
        break
    time.sleep(5)

if state != "SUCCEEDED":
    reason = execution["QueryExecution"]["Status"].get("StateChangeReason", "unknown")
    raise RuntimeError(f"MSCK REPAIR TABLE failed ({state}): {reason}")

print(
    f"Silver -> Gold completed. table={args['DATABASE']}.{args['TABLE']} "
    f"rows={row_count} machines={machine_count} athena_query={query_id}"
)

job.commit()
