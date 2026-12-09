import sys
from awsglue.context import GlueContext
from awsglue.job import Job
from awsglue.utils import getResolvedOptions
from pyspark.context import SparkContext
from pyspark.sql import functions as F

args = getResolvedOptions(sys.argv, ["JOB_NAME", "BRONZE_PATH", "SILVER_PATH"])
sc = SparkContext.getOrCreate()
glue = GlueContext(sc)
spark = glue.spark_session
job = Job(glue)
job.init(args["JOB_NAME"], args)

TZ = "America/Sao_Paulo"
spark.conf.set("spark.sql.session.timeZone", TZ)
spark.conf.set("spark.sql.sources.partitionOverwriteMode", "dynamic")

bronze_path = args["BRONZE_PATH"].rstrip("/") + "/"
silver_path = args["SILVER_PATH"].rstrip("/") + "/"

raw = spark.read.json(bronze_path)
required = {"machine_id", "event_time", "reason", "temperature", "vibration"}
missing = required.difference(raw.columns)
if missing:
    raise RuntimeError(f"Incident Bronze schema missing: {sorted(missing)}")

events = (
    raw.select(
        F.trim(F.col("machine_id").cast("string")).alias("machine_id"),
        F.to_timestamp("event_time").alias("event_time"),
        F.trim(F.col("reason").cast("string")).alias("reason"),
        F.col("temperature").cast("double").alias("temperature"),
        F.col("vibration").cast("double").alias("vibration"),
    )
    .where(
        F.col("machine_id").rlike(r"^pick-and-place-(0[1-9]|10)$")
        & F.col("event_time").isNotNull()
        & F.col("reason").isin("temperatura", "vibracao", "temperatura_e_vibracao")
        & F.col("temperature").isNotNull()
        & F.col("vibration").isNotNull()
    )
    .dropDuplicates(["machine_id", "event_time", "reason"])
    .withColumn("year", F.date_format("event_time", "yyyy"))
    .withColumn("month", F.date_format("event_time", "MM"))
    .withColumn("day", F.date_format("event_time", "dd"))
)

count = events.count()
if count == 0:
    print("No new valid incident events; no Silver data overwritten.")
    job.commit()
    sys.exit(0)

(events.repartition("year", "month", "day")
 .write.mode("append").format("parquet")
 .option("compression", "snappy")
 .partitionBy("year", "month", "day")
 .save(silver_path))

print(f"Bronze -> Silver incident events: {count}")
job.commit()
