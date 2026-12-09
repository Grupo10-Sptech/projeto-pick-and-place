import os
import time
from collections import Counter
from datetime import datetime, time as day_time, timedelta
from zoneinfo import ZoneInfo

import boto3

VALID_PERIODS = ("24h", "7d", "30d", "90d")
PERIOD_DURATIONS = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
}
PLANNED_HOURS_PER_DAY = 20
DOWNTIME_COST_PER_INCIDENT = 150
LOCAL_TIMEZONE = ZoneInfo("America/Sao_Paulo")


def _athena_client():
    return boto3.client(
        "athena",
        region_name=os.getenv("AWS_REGION", os.getenv("AWS_DEFAULT_REGION", "us-east-1")),
    )


def _run_athena(query):
    database = os.getenv("GLUE_DATABASE", "iot_lakehouse")
    output = os.getenv(
        "ATHENA_OUTPUT",
        "s3://lakehouse-vibradata-gold/athena-results/",
    )
    client = _athena_client()
    execution = client.start_query_execution(
        QueryString=query,
        QueryExecutionContext={"Database": database},
        ResultConfiguration={"OutputLocation": output},
    )
    query_id = execution["QueryExecutionId"]
    deadline = time.monotonic() + int(os.getenv("ATHENA_QUERY_TIMEOUT", "90"))

    while time.monotonic() < deadline:
        status = client.get_query_execution(QueryExecutionId=query_id)[
            "QueryExecution"
        ]["Status"]
        state = status["State"]
        if state == "SUCCEEDED":
            break
        if state in ("FAILED", "CANCELLED"):
            reason = status.get("StateChangeReason", "motivo não informado")
            raise RuntimeError(f"Consulta Athena {state}: {reason}")
        time.sleep(1)
    else:
        client.stop_query_execution(QueryExecutionId=query_id)
        raise TimeoutError("Consulta Athena excedeu o tempo limite.")

    rows = []
    paginator = client.get_paginator("get_query_results")
    first_row = True
    for page in paginator.paginate(QueryExecutionId=query_id):
        page_rows = page.get("ResultSet", {}).get("Rows", [])
        if first_row and page_rows:
            page_rows = page_rows[1:]  # remove cabeçalho
            first_row = False
        for row in page_rows:
            rows.append([
                cell.get("VarCharValue")
                for cell in row.get("Data", [])
            ])
    return rows


def _load_incidents(start_time, end_time):
    database = os.getenv("GLUE_DATABASE", "iot_lakehouse")
    table = os.getenv("GOLD_INCIDENTS_TABLE", "gold_azure_incidents")
    # Timestamp in the incident Gold table is stored as local wall time
    # after Glue applies America/Sao_Paulo.
    start_sql = start_time.strftime("%Y-%m-%d %H:%M:%S")
    end_sql = end_time.strftime("%Y-%m-%d %H:%M:%S")
    query = f"""
SELECT machine_id, event_time, reason
FROM {database}.{table}
WHERE event_time >= TIMESTAMP '{start_sql}'
  AND event_time <= TIMESTAMP '{end_sql}'
ORDER BY event_time DESC
"""
    records = []
    for values in _run_athena(query):
        if len(values) < 3 or not values[1]:
            continue
        records.append({
            "machine": values[0] or "Não informado",
            "time": values[1],
            "reason": values[2] or "Não informado",
        })
    return records


def get_management_data(period):
    if period not in VALID_PERIODS:
        raise ValueError("Período inválido.")

    end_time = datetime.now(LOCAL_TIMEZONE)
    start_time = end_time - PERIOD_DURATIONS[period]
    incidents = _load_incidents(start_time, end_time)

    daily = Counter()
    combined_daily = Counter()
    reasons = Counter()
    planned_hours_daily = {}

    day = start_time.date()
    while day <= end_time.date():
        day_start = datetime.combine(day, day_time.min, tzinfo=LOCAL_TIMEZONE)
        day_end = day_start + timedelta(days=1)
        overlap_start = max(start_time, day_start)
        overlap_end = min(end_time, day_end)
        day_key = day.isoformat()

        daily[day_key] = 0
        combined_daily[day_key] = 0
        planned_hours_daily[day_key] = round(
            max((overlap_end - overlap_start).total_seconds(), 0)
            / 3600
            * PLANNED_HOURS_PER_DAY
            / 24,
            2,
        )
        day += timedelta(days=1)

    for incident in incidents:
        timestamp_text = incident["time"]
        # Athena returns timestamp without offset; it represents Sao Paulo time.
        local_time = datetime.fromisoformat(timestamp_text)
        if local_time.tzinfo is None:
            local_time = local_time.replace(tzinfo=LOCAL_TIMEZONE)
        else:
            local_time = local_time.astimezone(LOCAL_TIMEZONE)

        day_key = local_time.date().isoformat()
        reason = incident["reason"]
        if day_key not in daily:
            continue

        daily[day_key] += 1
        reasons[reason] += 1
        if reason == "temperatura_e_vibracao":
            combined_daily[day_key] += 1

    most_expensive_day = None
    if combined_daily and max(combined_daily.values()) > 0:
        day_key, count = max(combined_daily.items(), key=lambda item: item[1])
        most_expensive_day = {
            "date": day_key,
            "cost": count * DOWNTIME_COST_PER_INCIDENT,
            "incident_count": count,
        }

    most_incident_day = None
    if daily and max(daily.values()) > 0:
        day_key, count = max(daily.items(), key=lambda item: item[1])
        most_incident_day = {"date": day_key, "count": count}

    primary_cause = None
    if reasons:
        reason, count = max(reasons.items(), key=lambda item: item[1])
        primary_cause = {"reason": reason, "count": count}

    return {
        "incidents": {
            "total": len(incidents),
            "daily": dict(sorted(daily.items())),
            "combined_daily": dict(sorted(combined_daily.items())),
            "planned_hours_daily": dict(sorted(planned_hours_daily.items())),
            "reasons": dict(reasons),
            "most_expensive_day": most_expensive_day,
            "most_incident_day": most_incident_day,
            "primary_cause": primary_cause,
            "combined_total": reasons.get("temperatura_e_vibracao", 0),
        },
        # The management frontend does not display sensor peaks. Gold's
        # hourly averages are not misrepresented as raw sensor peaks.
        "temperature_peak": None,
        "vibration_peak": None,
        "source": "AWS Glue Gold / Athena",
        "incident_table": os.getenv("GOLD_INCIDENTS_TABLE", "gold_azure_incidents"),
    }
