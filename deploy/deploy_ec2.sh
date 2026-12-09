#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_USER="$(id -un)"
APP_GROUP="$(id -gn)"

log() { echo -e "\n[DEPLOY] $*"; }
fail() { echo "[ERRO] $*" >&2; exit 1; }

[[ "$EUID" -ne 0 ]] || fail "Execute como usuario normal, sem sudo. O script solicitara sudo quando necessario."
[[ -f "$APP_DIR/package.json" ]] || fail "package.json nao encontrado. Execute dentro do repositorio clonado."
[[ -f "$APP_DIR/run_project.py" ]] || fail "run_project.py nao encontrado."
[[ -f "$APP_DIR/requirements.txt" ]] || fail "requirements.txt nao encontrado."
[[ -f "$APP_DIR/requirements-ec2.txt" ]] || fail "requirements-ec2.txt nao encontrado."
[[ -f "$APP_DIR/scripts/eventhub_to_mqtt.py" ]] || fail "scripts/eventhub_to_mqtt.py nao encontrado."
[[ -f "$APP_DIR/deploy/compose.production.yaml" ]] || fail "Compose de producao nao encontrado."

cd "$APP_DIR"

log "Verificando configuracao de producao"
if [[ ! -f .env ]]; then
    cp deploy/.env.production.example .env
    chmod 600 .env
    fail "Arquivo .env criado a partir do modelo. Edite-o com as configuracoes reais e execute o instalador novamente."
fi

chmod 600 .env

if grep -q 'SUBSTITUA_' .env; then
    fail "O .env ainda contem valores de exemplo. Configure-o antes de continuar."
fi

for variable in AWS_REGION BUCKET_PREFIX GLUE_DATABASE PORT MQTT_URL MQTT_TOPIC INFLUX_URL INFLUX_ORG INFLUX_BUCKET INFLUX_TOKEN DOCKER_INFLUXDB_INIT_PASSWORD DOCKER_INFLUXDB_INIT_ORG DOCKER_INFLUXDB_INIT_BUCKET DOCKER_INFLUXDB_INIT_ADMIN_TOKEN AZURE_EVENTHUB_CONNECTION_STRING AZURE_EVENTHUB_CONSUMER_GROUP MQTT_TOPIC_PREFIX; do
    if ! grep -qE "^${variable}=" .env; then
        fail "Variavel obrigatoria ausente no .env: ${variable}"
    fi
done

log "Atualizando pacotes do Ubuntu"
sudo apt-get update
sudo apt-get install -y ca-certificates curl git docker.io docker-compose-v2 python3 python3-venv python3-pip

log "Habilitando Docker"
sudo systemctl enable --now docker

log "Instalando Node.js 22"
if ! command -v node >/dev/null 2>&1 || [[ "$(node -p 'Number(process.versions.node.split(".")[0])')" -lt 22 ]]; then
    curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
    sudo apt-get install -y nodejs
fi

NODE_MAJOR="$(node -p 'Number(process.versions.node.split(".")[0])')"
[[ "$NODE_MAJOR" -ge 22 ]] || fail "Node.js 22 ou superior e necessario."

log "Instalando dependencias e compilando a interface web"
npm ci
npm run build
npm prune --omit=dev

log "Preparando ambiente Python isolado do consumidor Azure"
python3 -m venv .venv-backend
.venv-backend/bin/python -m pip install --upgrade pip
.venv-backend/bin/python -m pip install -r requirements.txt

log "Validando configuracao do Docker Compose"
sudo docker compose --env-file .env -f deploy/compose.production.yaml config --quiet

log "Iniciando MQTT e InfluxDB"
sudo docker compose --env-file .env -f deploy/compose.production.yaml up -d

log "Aguardando InfluxDB ficar saudavel"
for attempt in $(seq 1 30); do
    health="$(sudo docker inspect --format '{{.State.Health.Status}}' iot-influxdb 2>/dev/null || true)"
    if [[ "$health" == "healthy" ]]; then
        break
    fi
    if [[ "$attempt" -eq 30 ]]; then
        sudo docker compose --env-file .env -f deploy/compose.production.yaml logs --tail=80 influxdb
        fail "InfluxDB nao ficou saudavel dentro do tempo esperado."
    fi
    sleep 10
done

log "Criando servico systemd do backend"
sudo tee /etc/systemd/system/pick-and-place-backend.service >/dev/null <<UNIT
[Unit]
Description=Pick and Place IoT Lakehouse Backend
After=network-online.target docker.service
Wants=network-online.target
Requires=docker.service

[Service]
Type=simple
User=${APP_USER}
Group=${APP_GROUP}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${APP_DIR}/.env
Environment=PICK_AND_PLACE_NO_BROWSER=1
ExecStart=${APP_DIR}/.venv-backend/bin/python ${APP_DIR}/run_project.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT

log "Criando servico systemd do consumidor Azure Event Hub"
sudo tee /etc/systemd/system/pick-and-place-eventhub.service >/dev/null <<UNIT
[Unit]
Description=Pick and Place Azure Event Hub to MQTT Consumer
After=network-online.target docker.service pick-and-place-backend.service
Wants=network-online.target
Requires=docker.service

[Service]
Type=simple
User=${APP_USER}
Group=${APP_GROUP}
WorkingDirectory=${APP_DIR}
EnvironmentFile=${APP_DIR}/.env
ExecStart=${APP_DIR}/.venv-backend/bin/python ${APP_DIR}/scripts/eventhub_to_mqtt.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT

log "Habilitando e iniciando os servicos"
sudo systemctl daemon-reload
sudo systemctl enable pick-and-place-backend.service
sudo systemctl enable pick-and-place-eventhub.service
sudo systemctl restart pick-and-place-backend.service
sudo systemctl restart pick-and-place-eventhub.service

log "Implantacao concluida"
echo
echo "Diretorio: ${APP_DIR}"
echo "Backend:   sudo systemctl status pick-and-place-backend"
echo "Event Hub: sudo systemctl status pick-and-place-eventhub"
echo "Logs:      sudo journalctl -u pick-and-place-backend -f"
echo "Logs:      sudo journalctl -u pick-and-place-eventhub -f"
echo "Containers: sudo docker compose --env-file .env -f deploy/compose.production.yaml ps"
echo
echo "A aplicacao sera iniciada automaticamente apos reinicializacoes da EC2."
