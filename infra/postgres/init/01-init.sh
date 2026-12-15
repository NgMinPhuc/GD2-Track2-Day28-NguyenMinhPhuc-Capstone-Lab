#!/usr/bin/env bash
set -euo pipefail

# Initialize databases, least-privilege roles, pgvector, CRM/ERP/serving schemas,
# and Debezium logical replication publication.
# Runs automatically on first boot when the Postgres data volume is empty.

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres <<EOSQL
-- 1. Create least-privilege roles
CREATE ROLE cdc WITH LOGIN REPLICATION PASSWORD '${CDC_PASSWORD}';
CREATE ROLE ingest WITH LOGIN PASSWORD '${INGEST_DB_PASSWORD}';
CREATE ROLE agent_app WITH LOGIN PASSWORD '${APP_DB_PASSWORD}';
CREATE ROLE airflow WITH LOGIN PASSWORD '${AIRFLOW_DB_PASSWORD}';
CREATE ROLE litellm WITH LOGIN PASSWORD '${LITELLM_DB_PASSWORD}';
CREATE ROLE langfuse WITH LOGIN PASSWORD '${LANGFUSE_DB_PASSWORD}';
CREATE ROLE agent_state WITH LOGIN PASSWORD '${AGENT_DB_PASSWORD}';

-- 2. Create service databases
CREATE DATABASE capstone OWNER "${POSTGRES_USER}";
CREATE DATABASE airflow OWNER airflow;
CREATE DATABASE litellm OWNER litellm;
CREATE DATABASE langfuse OWNER langfuse;
CREATE DATABASE agent OWNER agent_state;
EOSQL

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname capstone <<'EOSQL'
-- 3. Enable pgvector extension
CREATE EXTENSION IF NOT EXISTS vector;

-- 4. Create schemas
CREATE SCHEMA IF NOT EXISTS crm;
CREATE SCHEMA IF NOT EXISTS erp;
CREATE SCHEMA IF NOT EXISTS serving;

-- 5. Source tables (CRM & ERP)
CREATE TABLE IF NOT EXISTS crm.accounts (
    id TEXT PRIMARY KEY CHECK (id ~ '^C-[0-9]+$'),
    display_name TEXT NOT NULL CHECK (length(trim(display_name)) > 0),
    region TEXT NOT NULL CHECK (length(trim(region)) > 0),
    segment TEXT NOT NULL CHECK (segment IN ('sme', 'mid', 'enterprise')),
    status TEXT NOT NULL CHECK (status IN ('active', 'paused', 'pending')),
    credit_vnd BIGINT NOT NULL CHECK (credit_vnd >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS erp.orders (
    id TEXT PRIMARY KEY CHECK (id ~ '^O-[0-9]+$'),
    account_id TEXT NOT NULL REFERENCES crm.accounts(id) ON DELETE CASCADE,
    amount_vnd BIGINT NOT NULL CHECK (amount_vnd >= 0),
    status TEXT NOT NULL CHECK (status IN ('draft', 'confirmed', 'paid')),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS erp.credit_requests (
    id TEXT PRIMARY KEY CHECK (id ~ '^R-[0-9]+$'),
    account_id TEXT NOT NULL REFERENCES crm.accounts(id) ON DELETE CASCADE,
    requested_vnd BIGINT NOT NULL CHECK (requested_vnd > 0),
    reason TEXT NOT NULL CHECK (length(trim(reason)) > 0),
    status TEXT NOT NULL CHECK (status IN ('submitted', 'approved', 'rejected')),
    idempotency_key TEXT NOT NULL UNIQUE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_orders_account_id ON erp.orders(account_id);
CREATE INDEX IF NOT EXISTS idx_orders_status ON erp.orders(status);
CREATE INDEX IF NOT EXISTS idx_credit_requests_account_id ON erp.credit_requests(account_id);

-- 6. Serving table (published from Gold by pipeline)
CREATE TABLE IF NOT EXISTS serving.account_features (
    account_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    region TEXT NOT NULL,
    segment TEXT NOT NULL,
    status TEXT NOT NULL,
    credit_vnd BIGINT NOT NULL,
    confirmed_order_count INTEGER NOT NULL DEFAULT 0,
    confirmed_total_vnd BIGINT NOT NULL DEFAULT 0,
    open_credit_requests INTEGER NOT NULL DEFAULT 0,
    gold_version BIGINT NOT NULL,
    published_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 7. Logical replication setup for Debezium
ALTER TABLE crm.accounts REPLICA IDENTITY FULL;
ALTER TABLE erp.orders REPLICA IDENTITY FULL;
ALTER TABLE erp.credit_requests REPLICA IDENTITY FULL;

CREATE PUBLICATION day28_publication FOR TABLE
    crm.accounts,
    erp.orders,
    erp.credit_requests;

-- 8. Least-privilege grants
REVOKE ALL ON SCHEMA public FROM PUBLIC;

-- cdc: REPLICATION + SELECT on source tables
GRANT CONNECT ON DATABASE capstone TO cdc;
GRANT USAGE ON SCHEMA crm, erp TO cdc;
GRANT SELECT ON crm.accounts, erp.orders, erp.credit_requests TO cdc;

-- ingest: write serving.*
GRANT CONNECT ON DATABASE capstone TO ingest;
GRANT USAGE, CREATE ON SCHEMA serving TO ingest;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA serving TO ingest;
ALTER DEFAULT PRIVILEGES IN SCHEMA serving
    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO ingest;

-- agent_app: read CRM/ERP/serving, ONLY INSERT on erp.credit_requests
GRANT CONNECT ON DATABASE capstone TO agent_app;
GRANT USAGE ON SCHEMA crm, erp, serving TO agent_app;
GRANT SELECT ON ALL TABLES IN SCHEMA crm TO agent_app;
GRANT SELECT ON ALL TABLES IN SCHEMA erp TO agent_app;
GRANT SELECT ON ALL TABLES IN SCHEMA serving TO agent_app;
GRANT INSERT ON erp.credit_requests TO agent_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA serving
    GRANT SELECT ON TABLES TO agent_app;
EOSQL

# Enable pgvector in agent database as well (useful for semantic memory if needed)
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname agent <<'EOSQL'
CREATE EXTENSION IF NOT EXISTS vector;
EOSQL

echo "[pg-init] Completed database, role, schema, pgvector, and publication setup."
