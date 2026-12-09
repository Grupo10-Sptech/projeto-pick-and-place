"""
Consumidor Azure IoT Hub Event Hubs-compatible -> S3 Bronze.

Teste inicial:
- Consumer group: s3-bronze-consumer
- Prefixo de teste: telemetria_azure_teste/
- Formato de saída: JSON Lines com esquema compatível com glue_bronze_to_silver.py

Variáveis necessárias:
- AZURE_IOTHUB_EVENTHUB_CONNECTION_STRING
Opcional:
- S3_BUCKET_BRONZE (padrão: lakehouse-vibradata-bronze)
- AWS_DEFAULT_REGION / AWS_REGION (padrão: us-east-1)
- AZURE_S3_PREFIX (padrão: telemetria_azure_teste/)
- AZURE_EVENTHUB_CONSUMER_GROUP (padrão: s3-bronze-consumer)
"""

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import boto3
from azure.eventhub import EventHubConsumerClient


CONNECTION_STRING = os.getenv("AZURE_IOTHUB_EVENTHUB_CONNECTION_STRING", "").strip()
CONSUMER_GROUP = os.getenv("AZURE_EVENTHUB_CONSUMER_GROUP", "s3-bronze-consumer")
S3_BUCKET = os.getenv("S3_BUCKET_BRONZE", "lakehouse-vibradata-bronze")
AWS_REGION = os.getenv("AWS_DEFAULT_REGION") or os.getenv("AWS_REGION") or "us-east-1"
S3_PREFIX = os.getenv("AZURE_S3_PREFIX", "telemetria_azure_teste/").strip("/")
FLUSH_INTERVAL_SECONDS = 30
MAX_BUFFER_ROWS = 500

BASE_DIR = Path(__file__).resolve().parent
BUFFER_DIR = BASE_DIR / "data" / "buffer_azure_s3"
PENDING_DIR = BUFFER_DIR / "pending"
ACTIVE_FILE = BUFFER_DIR / "active.jsonl"
INCIDENT_ACTIVE_FILE = BUFFER_DIR / "incidents-active.jsonl"
INCIDENT_PENDING_DIR = BUFFER_DIR / "incidents_pending"
INCIDENT_S3_PREFIX = os.getenv("AZURE_INCIDENTS_S3_PREFIX", "telemetria_azure_incidentes").strip("/")

buffer_lock = threading.Lock()
buffer_row_count = 0
stop_event = threading.Event()


def utc_now():
    return datetime.now(timezone.utc)


def ensure_directories():
    BUFFER_DIR.mkdir(parents=True, exist_ok=True)
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    INCIDENT_PENDING_DIR.mkdir(parents=True, exist_ok=True)


def parse_timestamp(value):
    """Converte timestamp ISO para datetime timezone-aware."""
    if not value:
        return utc_now()
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        return utc_now()


def event_body_to_records(event):
    body = event.body_as_str(encoding="UTF-8")
    payload = json.loads(body)

    machines = payload.get("machines")
    if not isinstance(machines, list):
        raise ValueError("Payload Azure sem lista 'machines'.")

    records = []
    for item in machines:
        if not isinstance(item, dict):
            continue

        machine = item.get("machine")
        sequence = item.get("sequence")
        timestamp = item.get("end") or item.get("timestamp") or payload.get("generated_at")
        temperature = item.get("temp_avg")
        vibration = item.get("vib_avg")
        temperature_threshold = item.get("temperature_threshold")
        vibration_threshold = item.get("vibration_threshold")

        if not machine:
            raise ValueError("Registro agregado sem campo 'machine'.")
        if sequence is None:
            raise ValueError(f"Registro de {machine} sem campo 'sequence'.")
        if timestamp is None:
            raise ValueError(f"Registro de {machine} sem timestamp.")
        if any(value is None for value in (
            temperature, vibration, temperature_threshold, vibration_threshold
        )):
            raise ValueError(f"Registro de {machine} sem métrica ou limite obrigatório.")

        records.append({
            "machine": str(machine),
            "sequence": int(sequence),
            "timestamp": str(timestamp),
            "temperature": float(temperature),
            "vibration": float(vibration),
            "temperature_threshold": float(temperature_threshold),
            "vibration_threshold": float(vibration_threshold),
            # Metadados do agregado; o Glue pode ignorar campos extras.
            "n": int(item.get("n", 0)),
            "alerts": int(item.get("alerts", 0)),
            "criticals": int(item.get("criticals", 0)),
            "gateway": payload.get("gateway", "gateway-pick-and-place"),
            "period_seconds": int(payload.get("period_seconds", 60)),
        })

    if not records:
        raise ValueError("Payload Azure não produziu registros de máquina.")
    return records


def event_body_to_incidents(event):
    payload = json.loads(event.body_as_str(encoding="UTF-8"))
    items = payload.get("incidents", [])
    if not isinstance(items, list):
        raise ValueError("Campo 'incidents' do payload Azure deve ser uma lista.")

    records = []
    for item in items:
        if not isinstance(item, dict):
            continue
        machine = str(item.get("machine", "")).strip()
        timestamp = item.get("timestamp")
        reason = str(item.get("reason", "")).strip()
        if not machine or not timestamp or reason not in (
            "temperatura", "vibracao", "temperatura_e_vibracao"
        ):
            raise ValueError("Evento de incidente sem máquina, timestamp ou motivo válido.")

        records.append({
            "machine_id": machine,
            "event_time": str(timestamp),
            "reason": reason,
            "temperature": float(item["temperature"]),
            "vibration": float(item["vibration"]),
            "gateway": payload.get("gateway", "gateway-pick-and-place"),
        })
    return records


def append_incident_records(records):
    if not records:
        return
    INCIDENT_PENDING_DIR.mkdir(parents=True, exist_ok=True)
    lines = "".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        for record in records
    )
    with buffer_lock:
        with INCIDENT_ACTIVE_FILE.open("a", encoding="utf-8", newline="\n") as file:
            file.write(lines)
            file.flush()
            os.fsync(file.fileno())


def rotate_incident_buffer():
    with buffer_lock:
        if not INCIDENT_ACTIVE_FILE.exists() or INCIDENT_ACTIVE_FILE.stat().st_size == 0:
            return
        stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
        target = INCIDENT_PENDING_DIR / f"incidents-{stamp}-{uuid.uuid4().hex}.jsonl"
        INCIDENT_ACTIVE_FILE.replace(target)


def upload_pending_incidents(s3_client):
    INCIDENT_PENDING_DIR.mkdir(parents=True, exist_ok=True)
    for path in sorted(INCIDENT_PENDING_DIR.glob("incidents-*.jsonl")):
        try:
            stamp_text = path.name.split("-", 2)[1]
            batch_time = datetime.strptime(stamp_text, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            key = (
                f"{INCIDENT_S3_PREFIX}/ano={batch_time:%Y}/mes={batch_time:%m}/"
                f"dia={batch_time:%d}/{path.name}"
            )
            body = path.read_bytes()
            s3_client.put_object(
                Bucket=S3_BUCKET, Key=key, Body=body,
                ContentType="application/x-ndjson",
                ServerSideEncryption="AES256",
            )
            path.unlink()
            print(f"[AZURE S3] Incidentes enviados: {body.count(bytes([10]))} | s3://{S3_BUCKET}/{key}")
        except Exception as exc:
            print(f"[AZURE S3] Falha no envio de incidentes {path.name}; mantido para nova tentativa: {exc}")


def append_records(records):
    global buffer_row_count

    lines = "".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
        for record in records
    )

    with buffer_lock:
        with ACTIVE_FILE.open("a", encoding="utf-8", newline="\n") as file:
            file.write(lines)
            file.flush()
            os.fsync(file.fileno())
        buffer_row_count += len(records)

        if buffer_row_count >= MAX_BUFFER_ROWS:
            rotate_active_buffer_locked()


def rotate_active_buffer_locked():
    global buffer_row_count

    if not ACTIVE_FILE.exists() or ACTIVE_FILE.stat().st_size == 0:
        buffer_row_count = 0
        return

    stamp = utc_now().strftime("%Y%m%dT%H%M%SZ")
    pending_name = f"azure-{stamp}-{uuid.uuid4().hex}.jsonl"
    pending_path = PENDING_DIR / pending_name
    ACTIVE_FILE.replace(pending_path)
    buffer_row_count = 0
    print(f"[AZURE S3 BUFFER] Lote preparado: {pending_name}")


def rotate_active_buffer():
    with buffer_lock:
        rotate_active_buffer_locked()


def upload_pending_files(s3_client):
    pending_files = sorted(PENDING_DIR.glob("azure-*.jsonl"))
    for path in pending_files:
        try:
            stamp_text = path.name.split("-", 2)[1]
            batch_time = datetime.strptime(stamp_text, "%Y%m%dT%H%M%SZ").replace(
                tzinfo=timezone.utc
            )
            key = (
                f"{S3_PREFIX}/ano={batch_time:%Y}/mes={batch_time:%m}/"
                f"dia={batch_time:%d}/hora={batch_time:%H}/{path.name}"
            )

            with path.open("rb") as file:
                body = file.read()

            s3_client.put_object(
                Bucket=S3_BUCKET,
                Key=key,
                Body=body,
                ContentType="application/x-ndjson",
                ServerSideEncryption="AES256",
            )
            path.unlink()
            print(
                f"[AZURE S3] Lote enviado: {body.count(bytes([10]))} registros | "
                f"s3://{S3_BUCKET}/{key}"
            )
        except Exception as exc:
            # O arquivo pendente é mantido para nova tentativa.
            print(f"[AZURE S3] Falha no envio de {path.name}; será tentado novamente: {exc}")


def flush_worker(s3_client):
    while not stop_event.wait(FLUSH_INTERVAL_SECONDS):
        rotate_active_buffer()
        upload_pending_files(s3_client)
        rotate_incident_buffer()
        upload_pending_incidents(s3_client)


def on_event(partition_context, event):
    if event is None:
        return

    try:
        records = event_body_to_records(event)
        incidents = event_body_to_incidents(event)
        if records:
            append_records(records)
        if incidents:
            append_incident_records(incidents)
        print(
            f"[AZURE EVENT HUB] Evento recebido | partição={partition_context.partition_id} "
            f"| máquinas={len(records)} | incidentes={len(incidents)}"
        )
    except Exception as exc:
        print(f"[AZURE EVENT HUB] Evento ignorado por formato inválido: {exc}")


def main():
    if not CONNECTION_STRING:
        raise RuntimeError(
            "AZURE_IOTHUB_EVENTHUB_CONNECTION_STRING não está carregada nesta sessão."
        )

    ensure_directories()

    session = boto3.Session(region_name=AWS_REGION)
    s3_client = session.client("s3")

    # Recupera lotes pendentes e o buffer ativo de uma execução anterior.
    rotate_active_buffer()
    upload_pending_files(s3_client)
    rotate_incident_buffer()
    upload_pending_incidents(s3_client)

    flusher = threading.Thread(
        target=flush_worker,
        args=(s3_client,),
        name="azure-s3-flusher",
        daemon=True,
    )
    flusher.start()

    print("[AZURE EVENT HUB] Iniciando consumidor...")
    print(f"[AZURE EVENT HUB] Consumer group: {CONSUMER_GROUP}")
    print(f"[AZURE S3] Destino de teste: s3://{S3_BUCKET}/{S3_PREFIX}/")
    print(
        "[AZURE EVENT HUB] Posição inicial: @latest "
        "(consumirá eventos novos a partir da inicialização)."
    )

    client = EventHubConsumerClient.from_connection_string(
        conn_str=CONNECTION_STRING,
        consumer_group=CONSUMER_GROUP,
    )

    try:
        with client:
            client.receive(
                on_event=on_event,
                starting_position="@latest",
            )
    except KeyboardInterrupt:
        print("\n[AZURE EVENT HUB] Encerrando consumidor...")
    finally:
        stop_event.set()
        rotate_active_buffer()
        upload_pending_files(s3_client)
        rotate_incident_buffer()
        upload_pending_incidents(s3_client)
        print("[AZURE EVENT HUB] Consumidor encerrado.")


if __name__ == "__main__":
    main()
