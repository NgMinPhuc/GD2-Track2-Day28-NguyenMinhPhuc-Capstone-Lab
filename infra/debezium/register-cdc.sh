#!/usr/bin/env bash
set -euo pipefail

CONNECT_URL="${CONNECT_URL:-http://connect:8083}"
CONNECTOR_NAME="${CONNECTOR_NAME:-vin-postgres-cdc}"

echo "[register-cdc] Waiting for Debezium Connect at ${CONNECT_URL} ..."
for i in $(seq 1 60); do
    if curl -fsS "${CONNECT_URL}/connectors" >/dev/null 2>&1; then
        echo "[register-cdc] Debezium Connect is reachable."
        break
    fi
    if [ "$i" -eq 60 ]; then
        echo "[register-cdc] ERROR: Timed out waiting for Debezium Connect." >&2
        exit 1
    fi
    sleep 2
done

PAYLOAD=$(cat <<EOF
{
  "connector.class": "io.debezium.connector.postgresql.PostgresConnector",
  "tasks.max": "1",
  "database.hostname": "postgres",
  "database.port": "5432",
  "database.user": "cdc",
  "database.password": "${CDC_PASSWORD}",
  "database.dbname": "capstone",
  "topic.prefix": "vin",
  "plugin.name": "pgoutput",
  "publication.name": "day28_publication",
  "publication.autocreate.mode": "disabled",
  "slot.name": "vin_day28_slot",
  "table.include.list": "crm.accounts,erp.orders,erp.credit_requests",
  "snapshot.mode": "initial",
  "tombstones.on.delete": "true",
  "decimal.handling.mode": "string",
  "time.precision.mode": "connect",
  "key.converter": "org.apache.kafka.connect.json.JsonConverter",
  "key.converter.schemas.enable": "false",
  "value.converter": "org.apache.kafka.connect.json.JsonConverter",
  "value.converter.schemas.enable": "false"
}
EOF
)

echo "[register-cdc] Registering connector '${CONNECTOR_NAME}' idempotently ..."
HTTP_CODE=$(curl -sS -o /tmp/cdc_resp.json -w "%{http_code}" \
    -X PUT "${CONNECT_URL}/connectors/${CONNECTOR_NAME}/config" \
    -H "Content-Type: application/json" \
    -d "${PAYLOAD}")

if [ "$HTTP_CODE" -ne 200 ] && [ "$HTTP_CODE" -ne 201 ]; then
    echo "[register-cdc] ERROR: HTTP ${HTTP_CODE}" >&2
    cat /tmp/cdc_resp.json >&2
    exit 1
fi

echo "[register-cdc] Connector registered (HTTP ${HTTP_CODE}). Waiting for RUNNING state ..."
for i in $(seq 1 30); do
    STATUS=$(curl -fsS "${CONNECT_URL}/connectors/${CONNECTOR_NAME}/status" || true)
    if echo "${STATUS}" | grep -q '"state":"RUNNING"'; then
        echo "[register-cdc] Connector '${CONNECTOR_NAME}' is RUNNING."
        echo "${STATUS}"
        exit 0
    fi
    sleep 2
done

echo "[register-cdc] ERROR: Connector did not reach RUNNING state in time." >&2
curl -fsS "${CONNECT_URL}/connectors/${CONNECTOR_NAME}/status" >&2 || true
exit 1
