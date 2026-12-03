
import json
import os
import signal
import sys
import time

import paho.mqtt.client as mqtt
from azure.eventhub import EventHubConsumerClient

# =========================================================
# CARREGAMENTO DO .ENV
# =========================================================

from pathlib import Path

env_file = Path(__file__).resolve().parent / ".env"

if env_file.exists():
    for line in env_file.read_text().splitlines():
        line = line.strip()

        if not line or line.startswith("#") or "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")

        os.environ[key] = value

# =========================================================
# CONFIGURACAO
# =========================================================

EVENTHUB_CONNECTION_STRING = os.environ.get(
    "AZURE_EVENTHUB_CONNECTION_STRING"
)

CONSUMER_GROUP = os.environ.get(
    "AZURE_EVENTHUB_CONSUMER_GROUP",
    "ec2-influx-consumer",
)

MQTT_HOST = "127.0.0.1"
MQTT_PORT = 1884
MQTT_TOPIC_PREFIX = os.environ.get(
    "MQTT_TOPIC_PREFIX",
    "fabrica",
)

if not EVENTHUB_CONNECTION_STRING:
    raise RuntimeError(
        "AZURE_EVENTHUB_CONNECTION_STRING nao configurada."
    )


# =========================================================
# MQTT
# =========================================================

mqtt_client = mqtt.Client(
    mqtt.CallbackAPIVersion.VERSION2,
    client_id="eventhub-to-mqtt",
)

mqtt_client.reconnect_delay_set(
    min_delay=1,
    max_delay=30,
)

mqtt_client.connect(MQTT_HOST, MQTT_PORT, 60)
mqtt_client.loop_start()

print("Conectado ao broker MQTT local.")


# =========================================================
# PROCESSAMENTO
# =========================================================

received_events = 0
published_readings = 0


def process_event(partition_context, event):
    global received_events, published_readings

    if event is None:
        return

    try:
        body = b"".join(event.body)
        payload = json.loads(body.decode("utf-8"))

        machines = payload.get("machines", [])

        if not isinstance(machines, list):
            raise ValueError("Campo machines nao e uma lista.")

        received_events += 1
        event_published = 0

        for item in machines:
            machine = item.get("machine")

            if not machine:
                continue

            temperature = item.get("temp_avg")
            vibration = item.get("vib_avg")

            if temperature is None or vibration is None:
                print(
                    f"Resumo ignorado: medidas ausentes "
                    f"para {machine}."
                )
                continue

            reading = {
                "machine_id": machine,
                "timestamp": item.get("end")
                    or payload.get("generated_at"),
                "temperature": float(temperature),
                "vibration": float(vibration),
                "status": (
                    "Critical"
                    if int(item.get("criticals", 0)) > 0
                    else (
                        "Alert"
                        if int(item.get("alerts", 0)) > 0
                        else "Normal"
                    )
                ),
                "sequence": item.get("sequence"),
                "sample_count": item.get("n"),
                "temperature_threshold": item.get(
                    "temperature_threshold"
                ),
                "vibration_threshold": item.get(
                    "vibration_threshold"
                ),
                "temp_min": item.get("temp_min"),
                "temp_max": item.get("temp_max"),
                "vib_peak": item.get("vib_peak"),
                "alerts": item.get("alerts", 0),
                "criticals": item.get("criticals", 0),
                "window_start": item.get("start"),
                "window_end": item.get("end"),
                "gateway": payload.get("gateway"),
            }

            topic = (
                f"{MQTT_TOPIC_PREFIX}/"
                f"{machine}/telemetria"
            )

            info = mqtt_client.publish(
                topic,
                json.dumps(reading, ensure_ascii=False),
                qos=1,
            )

            info.wait_for_publish(timeout=10)

            if info.is_published():
                event_published += 1
                published_readings += 1
            else:
                print(
                    f"Falha ao publicar resumo de {machine}."
                )

        print(
            f"Event Hub: evento recebido | "
            f"máquinas={len(machines)} | "
            f"publicadas={event_published} | "
            f"total={published_readings}"
        )

    except Exception as exc:
        print(
            f"Erro ao processar evento: "
            f"{type(exc).__name__}: {exc}"
        )


# =========================================================
# EVENT HUB
# =========================================================

def main():
    print(
        "Iniciando consumidor Event Hub | "
        f"grupo={CONSUMER_GROUP}"
    )

    consumer = EventHubConsumerClient.from_connection_string(
        conn_str=EVENTHUB_CONNECTION_STRING,
        consumer_group=CONSUMER_GROUP,
    )

    try:
        with consumer:
            consumer.receive(
                on_event=process_event,
                starting_position="@latest",
                max_wait_time=30,
            )

    except KeyboardInterrupt:
        print("Encerrando consumidor...")

    finally:
        consumer.close()
        mqtt_client.loop_stop()
        mqtt_client.disconnect()


if __name__ == "__main__":
    main()
