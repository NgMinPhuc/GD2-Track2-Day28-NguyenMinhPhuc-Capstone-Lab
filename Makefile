.PHONY: models up up-core up-data verify verify-cp1 verify-cp2 verify-cp3 status stop test

PYTHON ?= python3
COMPOSE = docker compose --profile core --profile data

models:
	$(PYTHON) scripts/download-models.py

up: models
	$(PYTHON) scripts/init-env.py
	docker compose --profile core up -d
	$(PYTHON) scripts/wait-ready.py --stage core
	$(PYTHON) scripts/init-litellm-keys.py
	$(PYTHON) data-gen/generate.py
	$(PYTHON) data-gen/load_postgres.py
	docker compose --profile core --profile data up -d
	$(PYTHON) scripts/wait-ready.py --stage data

verify-cp1:
	$(PYTHON) scripts/verify-cp1.py

verify-cp2:
	$(PYTHON) scripts/verify-cp2.py

verify-cp3:
	$(PYTHON) scripts/verify_cp3.py

verify: verify-cp1 verify-cp2 verify-cp3

status:
	$(COMPOSE) ps

stop:
	$(COMPOSE) down

test: verify
