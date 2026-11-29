import json
import os
from datetime import datetime, timezone

from azure.iot.device import IoTHubDeviceClient


connection_string = os.environ.get(
    "AZURE_IOTHUB_DEVICE_CONNECTION_STRING"
)

if not connection_string:
    raise RuntimeError(
        "A variável de conexão do Azure IoT não foi definida."
    )

telemetry = {
    "id_maquina": "pick-and-place-01",
    "id_sensor": "gateway-test",
    "temperatura_motor": 42.5,
    "vibracao": 1.25,
    "status_maquina": "Normal",
    "timestamp": datetime.now(timezone.utc).isoformat(),
    "origem": "teste-gateway"
}

client = IoTHubDeviceClient.create_from_connection_string(
    connection_string
)

try:
    client.connect()

    message = json.dumps(telemetry, ensure_ascii=False)
    client.send_message(message)

    print("Mensagem enviada ao Azure IoT Hub com sucesso.")
    print("Dispositivo: gateway-pick-and-place")
    print("Máquina: pick-and-place-01")

finally:
    client.disconnect()
