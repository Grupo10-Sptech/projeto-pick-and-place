import sys
import time
import boto3
from awsglue.context import GlueContext
from awsglue.job import Job
from awsglue.utils import getResolvedOptions
from pyspark.context import SparkContext
from pyspark.sql import functions as F

args = getResolvedOptions(
    sys.argv,
    ["JOB_NAME", "SILVER_PATH", "GOLD_PATH", "DATABASE", "TABLE", "ATHENA_OUTPUT"],
)
REGION = "us-east-1"
spark_tz = "America/Sao_Paulo"

sc = SparkContext.getOrCreate()
glue = GlueContext(sc)
spark = glue.spark_session
job = Job(glue)
job.init(args["JOB_NAME"], args)
spark.conf.set("spark.sql.session.timeZone", spark_tz)

silver_path = args["SILVER_PATH"].rstrip("/") + "/"
gold_path = args["GOLD_PATH"].rstrip("/") + "/"

events = spark.read.option("basePath", silver_path).parquet(silver_path + "year=*")
required = {"machine_id", "event_time", "reason", "temperature", "vibration"}
missing = required.difference(events.columns)
if missing:
    raise RuntimeError(f"Incident Silver schema missing: {sorted(missing)}")

gold = (
    events.select(
        F.col("machine_id").cast("string"),
        F.col("event_time").cast("timestamp"),
        F.col("reason").cast("string"),
        F.col("temperature").cast("double"),
        F.col("vibration").cast("double"),
    )
    .where(F.col("event_time").isNotNull())
    .dropDuplicates(["machine_id", "event_time", "reason"])
    .withColumn("year", F.date_format("event_time", "yyyy"))
    .withColumn("month", F.date_format("event_time", "MM"))
    .withColumn("day", F.date_format("event_time", "dd"))
)

count = gold.count()
if count == 0:
    raise RuntimeError("No incident events in Silver; Gold was not overwritten.")

(gold.repartition("year", "month", "day")
 .write.mode("overwrite").format("parquet")
 .option("compression", "snappy")
 .partitionBy("year", "month", "day")
 .save(gold_path))

athena = boto3.client("athena", region_name=REGION)
query = f"MSCK REPAIR TABLE {args['DATABASE']}.{args['TABLE']}"
qid = athena.start_query_execution(
    QueryString=query,
    QueryExecutionContext={"Database": args["DATABASE"]},
    ResultConfiguration={"OutputLocation": args["ATHENA_OUTPUT"]},
)["QueryExecutionId"]

while True:
    status = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]
    if status["State"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
        break
    time.sleep(3)
if status["State"] != "SUCCEEDED":
    raise RuntimeError(status.get("StateChangeReason", "MSCK REPAIR TABLE failed"))

print(f"Silver -> Gold incident events: {count}; Athena query={qid}")
job.commit()
