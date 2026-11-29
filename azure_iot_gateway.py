import json
import os
import time
import threading
from datetime import datetime, timezone

import paho.mqtt.client as mqtt
from azure.iot.device import IoTHubDeviceClient, Message


# =========================================================
# CONFIGURAÇÕES
# =========================================================

MQTT_HOST = "127.0.0.1"
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_TOPIC = "projeto-iot/sensores/pick-and-place-01"

GATEWAY_ID = "gateway-pick-and-place"
FLUSH_INTERVAL_SECONDS = 60

# Limite conservador para manter o consumo F1 previsível.
# 2 KB equivalem a aproximadamente 4 unidades de mensagem.
MAX_MESSAGE_BYTES = 4096

CONNECTION_STRING = os.environ.get(
    "AZURE_IOTHUB_DEVICE_CONNECTION_STRING"
)

if not CONNECTION_STRING:
    raise RuntimeError(
        "Defina AZURE_IOTHUB_DEVICE_CONNECTION_STRING."
    )


# =========================================================
# AGREGAÇÃO
# =========================================================

aggregates = {}
aggregate_lock = threading.Lock()

# Sequência dos resumos agregados, controlada por máquina.
# Reinicia em 1 quando o gateway é reiniciado.
machine_sequences = {}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def create_aggregate(timestamp, temperature_threshold, vibration_threshold):
    return {
        "count": 0,
        "temperature_threshold": temperature_threshold,
        "vibration_threshold": vibration_threshold,
        "temp_sum": 0.0,
        "temp_min": None,
        "temp_max": None,
        "vib_sum": 0.0,
        "vib_peak": None,
        "alerts": 0,
        "criticals": 0,
        "window_start": timestamp,
        "window_end": timestamp,
    }


def add_reading(data):
    machine = data.get("machine")

    if not machine:
        print("Leitura ignorada: campo machine ausente.")
        return

    temperature = float(data["temperature"])
    vibration = float(data["vibration"])

    temperature_threshold = float(
        data.get("temperature_threshold", 38)
    )

    vibration_threshold = float(
        data.get("vibration_threshold", 1.2)
    )

    timestamp = data.get("timestamp", utc_now())

    status = str(data.get("status_maquina", "")).strip().lower()

    if status:
        is_alert = status in ("alerta", "crítico", "critico")
        is_critical = status in ("crítico", "critico")
    else:
        is_alert = (
            temperature > temperature_threshold
            or vibration > vibration_threshold
        )
        is_critical = False

    with aggregate_lock:
        agg = aggregates.setdefault(
            machine,
            create_aggregate(
                timestamp,
                temperature_threshold,
                vibration_threshold,
            ),
        )

        # Mantém os limites mais recentes recebidos para a máquina.
        agg["temperature_threshold"] = temperature_threshold
        agg["vibration_threshold"] = vibration_threshold

        agg["count"] += 1
        agg["temp_sum"] += temperature
        agg["vib_sum"] += vibration

        agg["temp_min"] = (
            temperature
            if agg["temp_min"] is None
            else min(agg["temp_min"], temperature)
        )

        agg["temp_max"] = (
            temperature
            if agg["temp_max"] is None
            else max(agg["temp_max"], temperature)
        )

        agg["vib_peak"] = (
            vibration
            if agg["vib_peak"] is None
            else max(agg["vib_peak"], vibration)
        )

        if is_alert:
            agg["alerts"] += 1

        if is_critical:
            agg["criticals"] += 1

        agg["window_end"] = timestamp


def take_snapshot():
    with aggregate_lock:
        current = aggregates.copy()
        aggregates.clear()

    result = []

    for machine, agg in current.items():
        count = agg["count"]

        if count == 0:
            continue

        # Cada resumo agregado recebe uma sequência própria por máquina.
        with aggregate_lock:
            machine_sequences[machine] = machine_sequences.get(machine, 0) + 1
            sequence = machine_sequences[machine]

        result.append({
            "machine": machine,
            "sequence": sequence,
            "n": count,
            "temperature_threshold": agg["temperature_threshold"],
            "vibration_threshold": agg["vibration_threshold"],
            "temp_avg": round(agg["temp_sum"] / count, 2),
            "temp_min": round(agg["temp_min"], 2),
            "temp_max": round(agg["temp_max"], 2),
            "vib_avg": round(agg["vib_sum"] / count, 3),
            "vib_peak": round(agg["vib_peak"], 3),
            "alerts": agg["alerts"],
            "criticals": agg["criticals"],
            "start": agg["window_start"],
            "end": agg["window_end"],
        })

    return result


# =========================================================
# MQTT
# =========================================================

def on_connect(client, userdata, flags, rc):
    if rc == 0:
        print(f"MQTT conectado: {MQTT_HOST}:{MQTT_PORT}")
        client.subscribe(MQTT_TOPIC, qos=1)
        print(f"Inscrito em: {MQTT_TOPIC}")
    else:
        print(f"Falha na conexão MQTT. Código: {rc}")

def on_message(client, userdata, message):
    try:
        data = json.loads(message.payload.decode("utf-8"))
        add_reading(data)
    except Exception as exc:
        print(f"Leitura MQTT inválida: {exc}")


# =========================================================
# AZURE IOT HUB
# =========================================================

def send_aggregate(azure_client, machines):
    payload = {
        "gateway": GATEWAY_ID,
        "period_seconds": FLUSH_INTERVAL_SECONDS,
        "generated_at": utc_now(),
        "machines": machines,
    }

    body = json.dumps(
        payload,
        separators=(",", ":"),
        ensure_ascii=False,
    )

    message_size = len(body.encode("utf-8"))

    if message_size > MAX_MESSAGE_BYTES:
        print(
            f"Resumo não enviado: {message_size} bytes "
            f"excede o limite configurado de "
            f"{MAX_MESSAGE_BYTES} bytes."
        )
        return

    message = Message(body)
    message.content_type = "application/json"
    message.content_encoding = "utf-8"

    azure_client.send_message(message)

    print(
        f"Azure: resumo enviado | "
        f"máquinas={len(machines)} | "
        f"bytes={message_size}"
    )


# =========================================================
# EXECUÇÃO
# =========================================================

def main():
    print("Conectando ao Azure IoT Hub...")

    azure_client = IoTHubDeviceClient.create_from_connection_string(
        CONNECTION_STRING
    )

    azure_client.connect()
    print("Azure IoT Hub conectado.")

    mqtt_client = mqtt.Client(
        client_id="azure-iot-gateway"
    )

    mqtt_client.on_connect = on_connect
    mqtt_client.on_message = on_message

    try:
        mqtt_client.connect(MQTT_HOST, MQTT_PORT, 60)
        mqtt_client.loop_start()

        print(
            f"Gateway iniciado. Agregação a cada "
            f"{FLUSH_INTERVAL_SECONDS} segundos."
        )

        while True:
            time.sleep(FLUSH_INTERVAL_SECONDS)

            machines = take_snapshot()

            if not machines:
                print("Nenhuma leitura recebida nesta janela.")
                continue

            try:
                send_aggregate(azure_client, machines)
            except Exception as exc:
                print(f"Falha ao enviar ao Azure: {exc}")

    except KeyboardInterrupt:
        print("Encerrando gateway...")

    finally:
        mqtt_client.loop_stop()
        mqtt_client.disconnect()
        azure_client.disconnect()


if __name__ == "__main__":
    main()
