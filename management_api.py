import os
import threading
import time
from collections import Counter
from datetime import datetime, time as day_time, timedelta, timezone
from zoneinfo import ZoneInfo

import boto3
from influxdb_client import InfluxDBClient

from machine_catalog import MACHINE_NAMES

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
INFLUX_URL = os.getenv("INFLUX_URL", "http://127.0.0.1:8086")
INFLUX_ORG = os.getenv("INFLUX_ORG", "projeto-iot")
INFLUX_BUCKET = os.getenv("INFLUX_BUCKET", "sensores")
INCIDENT_QUERY_CACHE_SECONDS = max(
    0,
    int(os.getenv("INCIDENT_QUERY_CACHE_SECONDS", "30")),
)

_query_cache = {}
_query_cache_lock = threading.Lock()


def get_incident_data_source():
    source = os.getenv("INCIDENT_DATA_SOURCE", "athena").strip().lower()
    if source not in ("athena", "influx"):
        raise RuntimeError(
            "INCIDENT_DATA_SOURCE deve ser 'athena' ou 'influx'."
        )
    return source


def _cached_query(key, query):
    if INCIDENT_QUERY_CACHE_SECONDS == 0:
        return query()

    now = time.monotonic()
    with _query_cache_lock:
        cached = _query_cache.get(key)
        if cached and cached[0] > now:
            return cached[1]

        result = query()
        _query_cache[key] = (
            time.monotonic() + INCIDENT_QUERY_CACHE_SECONDS,
            result,
        )
        return result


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


def _format_athena_time(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=LOCAL_TIMEZONE)
    else:
        value = value.astimezone(LOCAL_TIMEZONE)
    return value.strftime("%Y-%m-%d %H:%M:%S")


def _load_athena_incidents(start_time, end_time):
    database = os.getenv("GLUE_DATABASE", "iot_lakehouse")
    table = os.getenv("GOLD_INCIDENTS_TABLE", "gold_azure_incidents")
    start_sql = _format_athena_time(start_time)
    end_sql = _format_athena_time(end_time)
    query = f"""
SELECT machine_id, event_time, reason, temperature, vibration
FROM {database}.{table}
WHERE event_time >= TIMESTAMP '{start_sql}'
  AND event_time < TIMESTAMP '{end_sql}'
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
            "temperature": float(values[3]) if len(values) > 3 and values[3] else None,
            "vibration": float(values[4]) if len(values) > 4 and values[4] else None,
        })
    return records


def _format_flux_time(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=LOCAL_TIMEZONE)
    return (
        value.astimezone(timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _load_influx_incidents(start_time, end_time):
    token = os.getenv("INFLUX_TOKEN")
    if not token:
        raise RuntimeError("INFLUX_TOKEN não configurado.")

    start = _format_flux_time(start_time)
    stop = _format_flux_time(end_time)
    query = f'''from(bucket: "{INFLUX_BUCKET}")
  |> range(start: {start}, stop: {stop})
  |> filter(fn: (r) => r._measurement == "sensor_incident")
  |> filter(fn: (r) =>
    r._field == "incident" or
    r._field == "temperature" or
    r._field == "vibration"
  )
  |> pivot(
    rowKey: ["_time", "machine", "reason"],
    columnKey: ["_field"],
    valueColumn: "_value"
  )
  |> filter(fn: (r) => exists r.incident)
  |> sort(columns: ["_time"], desc: true)'''

    with InfluxDBClient(
        url=INFLUX_URL,
        token=token,
        org=INFLUX_ORG,
    ) as client:
        tables = client.query_api().query(query, org=INFLUX_ORG)

    records = []
    for table in tables:
        for record in table.records:
            values = record.values
            timestamp = record.get_time()
            if timestamp is None:
                continue
            records.append({
                "machine": values.get("machine") or "Não informado",
                "time": timestamp.isoformat().replace("+00:00", "Z"),
                "reason": values.get("reason") or "Não informado",
                "temperature": values.get("temperature"),
                "vibration": values.get("vibration"),
            })
    return records


def get_incidents(start_time, end_time):
    source = get_incident_data_source()
    key = (
        "incidents",
        source,
        _format_athena_time(start_time),
        _format_athena_time(end_time),
    )

    def load():
        if source == "athena":
            return _load_athena_incidents(start_time, end_time)
        return _load_influx_incidents(start_time, end_time)

    return _cached_query(key, load)


def _load_athena_alert_summary():
    database = os.getenv("GLUE_DATABASE", "iot_lakehouse")
    table = os.getenv("GOLD_INCIDENTS_TABLE", "gold_azure_incidents")
    count_rows = _run_athena(
        f"SELECT COUNT(*) FROM {database}.{table}"
    )
    count = int(count_rows[0][0]) if count_rows and count_rows[0][0] else 0

    recent_start = datetime.now(LOCAL_TIMEZONE) - timedelta(days=30)
    recent_start_sql = _format_athena_time(recent_start)
    query = f"""
SELECT machine_id, event_time, reason
FROM {database}.{table}
WHERE event_time >= TIMESTAMP '{recent_start_sql}'
ORDER BY event_time DESC
LIMIT 10
"""
    incidents = []
    for values in _run_athena(query):
        if len(values) < 3 or not values[1]:
            continue
        machine = values[0] or "Não informado"
        incidents.append({
            "timestamp": values[1],
            "machine_name": MACHINE_NAMES.get(
                machine,
                "Máquina não identificada",
            ),
            "reason": values[2] or "incidente",
        })
    return {"count": count, "incidents": incidents}


def _load_influx_alert_summary():
    token = os.getenv("INFLUX_TOKEN")
    if not token:
        raise RuntimeError("INFLUX_TOKEN não configurado.")

    count_query = f'''from(bucket: "{INFLUX_BUCKET}")
  |> range(start: 0)
  |> filter(fn: (r) => r._measurement == "sensor_incident")
  |> filter(fn: (r) => r._field == "incident")
  |> group()
  |> count()'''
    recent_query = f'''from(bucket: "{INFLUX_BUCKET}")
  |> range(start: -30d)
  |> filter(fn: (r) => r._measurement == "sensor_incident")
  |> filter(fn: (r) => r._field == "incident")
  |> keep(columns: ["_time", "machine", "reason"])
  |> group()
  |> sort(columns: ["_time"], desc: true)
  |> limit(n: 10)'''

    with InfluxDBClient(
        url=INFLUX_URL,
        token=token,
        org=INFLUX_ORG,
    ) as client:
        query_api = client.query_api()
        count_tables = query_api.query(count_query, org=INFLUX_ORG)
        recent_tables = query_api.query(recent_query, org=INFLUX_ORG)

    count = sum(
        int(record.get_value())
        for table in count_tables
        for record in table.records
    )
    incidents = []
    for table in recent_tables:
        for record in table.records:
            machine = record.values.get("machine")
            incidents.append({
                "timestamp": record.get_time().isoformat().replace("+00:00", "Z"),
                "machine_name": MACHINE_NAMES.get(
                    machine,
                    "Máquina não identificada",
                ),
                "reason": record.values.get("reason") or "incidente",
            })
    incidents.sort(
        key=lambda incident: incident["timestamp"],
        reverse=True,
    )
    return {"count": count, "incidents": incidents}


def get_alert_summary():
    source = get_incident_data_source()
    key = ("alert-summary", source)
    loader = (
        _load_athena_alert_summary
        if source == "athena"
        else _load_influx_alert_summary
    )
    return _cached_query(key, loader)


def get_management_data(period):
    if period not in VALID_PERIODS:
        raise ValueError("Período inválido.")

    end_time = datetime.now(LOCAL_TIMEZONE)
    start_time = end_time - PERIOD_DURATIONS[period]
    incidents = get_incidents(start_time, end_time)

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
        local_time = datetime.fromisoformat(
            timestamp_text.replace("Z", "+00:00")
        )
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
        "source": (
            "AWS Glue Gold / Athena"
            if get_incident_data_source() == "athena"
            else "InfluxDB local"
        ),
        "incident_table": os.getenv("GOLD_INCIDENTS_TABLE", "gold_azure_incidents"),
    }
