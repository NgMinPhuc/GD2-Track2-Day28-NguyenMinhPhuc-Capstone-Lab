.PHONY: models up up-core up-data up-agents up-obs verify verify-cp1 verify-cp2 verify-cp3 verify-cp5 verify-cp6 status stop test test-unit

PYTHON ?= python3
ENVF = --env-file .env $(if $(wildcard .litellm-keys.env),--env-file .litellm-keys.env)
BASE = docker compose $(ENVF) -f docker-compose.yml
ALL  = $(BASE) -f docker-compose.cp4.yml -f docker-compose.cp5.yml -f docker-compose.obs.yml --profile core --profile data

models:
	$(PYTHON) scripts/download-models.py

# Idempotent: re-running on a live system must not break anything.
up: models
	$(PYTHON) scripts/init-env.py
	$(BASE) --profile core up -d
	$(PYTHON) scripts/wait-ready.py --stage core
	$(PYTHON) scripts/init-litellm-keys.py
	$(PYTHON) data-gen/generate.py
	$(PYTHON) data-gen/load_postgres.py
	$(BASE) --profile core --profile data up -d
	$(PYTHON) scripts/wait-ready.py --stage data
	$(MAKE) up-agents
	$(MAKE) up-obs

up-agents:
	$(ALL) up -d --build mcp-data mcp-knowledge mcp-actions research-agent sandbox-runner agent-api
	$(PYTHON) scripts/wait-ready.py --stage agents

up-obs:
	$(ALL) up -d prometheus grafana clickhouse redis langfuse-worker langfuse-web
	$(PYTHON) scripts/wait-ready.py --stage obs

verify-cp1:
	$(PYTHON) scripts/verify-cp1.py

verify-cp2:
	$(PYTHON) scripts/verify-cp2.py

verify-cp3:
	set -a; . ./.env; set +a; $(PYTHON) scripts/verify_cp3.py

verify-cp5:
	$(PYTHON) scripts/verify_cp5.py

verify-cp6:
	$(PYTHON) scripts/verify_cp6.py

verify: verify-cp1 verify-cp2 verify-cp3 verify-cp5 verify-cp6

status:
	$(ALL) ps

stop:
	$(ALL) down

test-unit:
	$(PYTHON) -m pytest tests/unit -q

# Acceptance: 10 real /chat cases against the running stack (exit != 0 on any failed assert).
test:
	$(PYTHON) -m pytest tests/acceptance -v -x --no-header -p no:cacheprovider
