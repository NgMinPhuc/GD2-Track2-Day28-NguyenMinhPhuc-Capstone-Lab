# CP4 · Shared JWT, 3 MCP Servers, LiteLLM `/mcp` & A2A `research-agent` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement and verify the CP4 subsystem — shared HS256 JWT verification, 3 RBAC-enforcing MCP servers (`mcp-data`, `mcp-knowledge`, `mcp-actions`), LiteLLM `/mcp` JWT header forwarding, and the A2A `research-agent` — ready to integrate with teammate-owned Postgres, Qdrant, LiteLLM, Pipeline, and `agent-api` services.

**Architecture:** Every MCP server exposes Streamable HTTP at `/mcp` and independently verifies `Authorization: Bearer <token>` (HS256, `iss="vin-day28"`) rather than trusting upstream callers. LiteLLM (`28108`) aggregates all 3 MCP servers behind a single `/mcp` endpoint and forwards per-request user JWTs; `research-agent` (`28111`) exposes a public A2A agent card and a bearer-protected JSON-RPC `POST /` endpoint that mints a short-lived `research` JWT to query `mcp-knowledge`.

**Tech Stack:** Python 3.12, FastAPI / Starlette, Official MCP Python SDK (Streamable HTTP), `a2a-sdk`, `pyjwt`, `httpx`, `psycopg[binary]`, `qdrant-client`, `prometheus-client`, LiteLLM `v1.111.0`, Docker Compose (`agents-net`, `core-net`).

**Spec:** [docs/API-SPEC.md](../API-SPEC.md), [docs/SERVICES.md](../SERVICES.md), [docs/ARCHITECTURE.md](../ARCHITECTURE.md), [pseudocode/03-auth-mcp.md](../../pseudocode/03-auth-mcp.md), [pseudocode/05-sandbox-a2a.md](../../pseudocode/05-sandbox-a2a.md), [guides/PHASES.md](../../guides/PHASES.md)

## Global Constraints

- **Scope Boundary:** This plan covers **only** `services/shared/`, `services/mcp_data/`, `services/mcp_knowledge/`, `services/mcp_actions/`, `services/research_agent/`, LiteLLM `mcp_servers` config, and CP4 Compose/test files. Postgres (`capstone`), Qdrant (`docs`), `pipeline:28116`, LiteLLM core (`llm`/`embed`), and `agent-api:28101` are owned by teammates.
- **JWT Contract:** `HS256` only (reject `"none"`), `iss="vin-day28"`, required claims `exp`, `sub`, `role`, `iat`; allowed roles `{viewer, analyst, admin, research}`.
- **Two-Layer RBAC:** Never read `role` or `sub` from tool arguments; always extract and verify `Authorization: Bearer <token>` from the HTTP request headers in every MCP server.
- **Ports & Limits:** Bind host ports strictly to `127.0.0.1` (`research-agent: 28111`, `mcp-data: 28112`, `mcp-knowledge: 28113`, `mcp-actions: 28114`); set `mem_limit: 384m` per service.
- **Secret Hygiene:** Read `JWT_SECRET`, `A2A_TOKEN`, `QDRANT_API_KEY`, `LITELLM_API_KEY`, `DATABASE_URL` from environment variables only; never log tokens or secrets.

## Review Focus

1. **`alg: "none"` or missing/expired claims in JWT:** `verify_token()` must reject unsigned tokens, wrong issuer, missing `exp`/`sub`/`role`, or unknown roles with `401`/`403` (Task 1).
2. **Direct MCP bypass attempt by `viewer`:** Calling `mcp-data:28112/mcp` (`read_erp`) or `mcp-actions:28114/mcp` (`create_credit_request`) directly with a `viewer` JWT must be rejected with `403` and increment `day28_agent_tool_denied_total{tool,role}` (Task 3, Task 5).
3. **Post-filtering leak in `mcp-knowledge`:** `min_role` filtering must happen inside the Qdrant `Filter` payload query (`min_role` in allowed roles for caller), never by filtering top-k results in Python afterward (Task 4).
4. **Duplicate rows on `create_credit_request` retry:** Replaying the same `idempotency_key` must return the original `R-<num>` with `created=false, idempotent_replay=true` and leave exactly 1 row in `erp.credit_requests` (Task 5).
5. **A2A public card vs protected execution & hanging tasks:** `GET /.well-known/agent-card.json` must succeed without auth, `POST /` must require constant-time `A2A_TOKEN` comparison, and downstream errors must transition the A2A task to `failed` instead of hanging (Task 7).

---

## Dependency Graph

```
Task 1 (Shared JWT Auth: services/shared/auth.py)
  └── Task 2 (Shared Metrics: services/shared/metrics.py)
        ├── Task 3 (mcp-data: 28112)
        ├── Task 4 (mcp-knowledge: 28113)
        └── Task 5 (mcp-actions: 28114)
              └── Task 6 (LiteLLM /mcp JWT Forwarding + docker-compose.cp4.yml)
                    └── Task 7 (research-agent A2A: 28111 + CP4 Checkpoint Verification)
```

---

## Tasks

### Task 1: Shared HS256 JWT Auth Module
**Depends on:** None | **Security-Sensitive:** **CRITICAL**

**Files:**
- Create: `services/shared/__init__.py`
- Create: `services/shared/auth.py`
- Test: `tests/unit/test_shared_auth.py`

**Interfaces:**
- Produces:
  - `Claims(sub: str, role: str, iss: str, iat: int, exp: int)` (dataclass/TypedDict)
  - `AuthError(status_code: int, detail: str)` (Exception)
  - `issue_token(sub: str, role: str, ttl: int = 3600, secret: str | None = None) -> str`
  - `verify_token(token: str, secret: str | None = None) -> Claims`
  - `extract_bearer_token(authorization_header: str | None) -> str`
  - `require_role(claims: Claims, allowed_roles: set[str]) -> None`

- [ ] **Step 1: Write failing unit tests for JWT issuance & verification**
  Test in `tests/unit/test_shared_auth.py`: valid round-trip (`viewer`, `analyst`, `admin`, `research`), reject `alg="none"` token, reject expired token, reject wrong `iss`, reject missing `sub`/`role`/`exp`, reject invalid role `"superuser"`, reject missing/malformed `Bearer` header.
- [ ] **Step 2: Run test to verify it fails**
  Run: `pytest tests/unit/test_shared_auth.py -v` -> FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement `services/shared/auth.py`**
  Use `pyjwt` with `algorithms=["HS256"]`, `issuer="vin-day28"`, `options={"require": ["exp", "sub", "role", "iat"]}`. Validate `role in {"viewer", "analyst", "admin", "research"}`.
- [ ] **Step 4: Run tests**
  Run: `pytest tests/unit/test_shared_auth.py -v` -> PASS.
- [ ] **Step 5: Commit**
  `git add services/shared/ tests/unit/test_shared_auth.py && git commit -m "feat(cp4): add shared HS256 JWT issue and verify module"`

**Acceptance Criteria:**
- All negative security cases raise `AuthError` with `401` (invalid/expired token) or `403` (invalid/unauthorized role).

---

### Task 2: Shared Prometheus Metrics & RBAC Helper
**Depends on:** Task 1 | **Security-Sensitive:** No

**Files:**
- Create: `services/shared/metrics.py`
- Test: `tests/unit/test_shared_metrics.py`

**Interfaces:**
- Consumes: `services.shared.auth` (`Claims`, `AuthError`, `extract_bearer_token`, `verify_token`, `require_role`)
- Produces:
  - `TOOL_DENIED_COUNTER`: `day28_agent_tool_denied_total{tool, role}`
  - `MCP_CALLS_COUNTER`: `day28_mcp_calls_total{server, tool, outcome}`
  - `A2A_TASKS_COUNTER`: `day28_a2a_tasks_total{outcome}`
  - `authorize_mcp_call(auth_header: str | None, tool: str, allowed_roles: set[str]) -> Claims` (verifies JWT, checks role, increments `day28_agent_tool_denied_total` on 403 before raising `AuthError`)

- [ ] **Step 1: Write failing test for `authorize_mcp_call` metric increment**
  Assert calling `authorize_mcp_call` with `viewer` token for `read_erp` (`{"analyst", "admin"}`) raises `AuthError(403)` and increments `day28_agent_tool_denied_total{tool="read_erp",role="viewer"}` by 1.
- [ ] **Step 2: Run test to verify it fails**
  Run: `pytest tests/unit/test_shared_metrics.py -v` -> FAIL.
- [ ] **Step 3: Implement `services/shared/metrics.py`**
- [ ] **Step 4: Run test**
  Run: `pytest tests/unit/test_shared_metrics.py -v` -> PASS.
- [ ] **Step 5: Commit**
  `git add services/shared/metrics.py tests/unit/test_shared_metrics.py && git commit -m "feat(cp4): add shared prometheus metrics and mcp rbac helper"`

---

### Task 3: `mcp-data` Server (`28112`)
**Depends on:** Task 2 | **Security-Sensitive:** **CRITICAL** (enforces `read_erp` restriction for `viewer` & `research`)

**Files:**
- Create: `services/mcp_data/Dockerfile`
- Create: `services/mcp_data/requirements.txt`
- Create: `services/mcp_data/app/__init__.py`
- Create: `services/mcp_data/app/server.py`
- Test: `tests/unit/test_mcp_data.py`

**Interfaces:**
- Consumes: `services.shared.auth`, `services.shared.metrics`, Postgres `capstone` (`DATABASE_URL`), `pipeline:28116` (`PIPELINE_URL`, `PIPELINE_TOKEN`)
- Produces: Streamable HTTP `/mcp`, `/health`, `/metrics` on port `28112` with 5 tools:
  - `describe_dataset(name: str | None = None)` -> roles `{viewer, analyst, admin, research}`
  - `read_crm(account_id: str | None = None, region: str | None = None, segment: str | None = None, limit: int = 20)` -> roles `{viewer, analyst, admin}`
  - `read_erp(account_id: str | None = None, kind: str = "orders", status: str | None = None, limit: int = 20)` -> roles **`{analyst, admin}`**
  - `query_gold(view: str = "account_facts", account_id: str | None = None)` -> roles `{viewer, analyst, admin}` (returns `gold_version` from `pipeline`)
  - `get_lineage(limit: int = 20)` -> roles `{viewer, analyst, admin}`

- [ ] **Step 1: Write failing unit tests for `mcp-data` RBAC & parameter validation**
  Test: (a) `viewer` calling `read_erp` raises `403` and increments `day28_agent_tool_denied_total`; (b) `research` calling `read_crm` or `read_erp` raises `403`; (c) `analyst` calling `read_erp(kind="invalid")` raises validation error; (d) `query_gold` attaches `gold_version`.
- [ ] **Step 2: Run test to verify it fails**
  Run: `pytest tests/unit/test_mcp_data.py -v` -> FAIL.
- [ ] **Step 3: Implement `services/mcp_data/app/server.py` + `Dockerfile`**
  Use FastAPI/Starlette + MCP SDK Streamable HTTP; extract `Authorization` from HTTP request context (`ctx.request_context.request.headers`) inside every tool. Write clear docstrings per `docs/API-SPEC.md`.
- [ ] **Step 4: Run unit tests**
  Run: `pytest tests/unit/test_mcp_data.py -v` -> PASS.
- [ ] **Step 5: Commit**
  `git add services/mcp_data/ tests/unit/test_mcp_data.py && git commit -m "feat(cp4): implement mcp-data server with 5 tools and rbac"`

---

### Task 4: `mcp-knowledge` Server (`28113`)
**Depends on:** Task 2 | **Security-Sensitive:** **CRITICAL** (Qdrant query-level `min_role` filtering)

**Files:**
- Create: `services/mcp_knowledge/Dockerfile`
- Create: `services/mcp_knowledge/requirements.txt`
- Create: `services/mcp_knowledge/app/__init__.py`
- Create: `services/mcp_knowledge/app/server.py`
- Test: `tests/unit/test_mcp_knowledge.py`

**Interfaces:**
- Consumes: `services.shared.auth`, `services.shared.metrics`, LiteLLM `POST /v1/embeddings` (`model="embed"`), Qdrant collection `docs` (`QDRANT_URL`, `QDRANT_API_KEY`)
- Produces: Streamable HTTP `/mcp`, `/health`, `/metrics` on port `28113` with 2 tools:
  - `search_documents(query: str, top_k: int = 5, category: str | None = None)` -> roles `{viewer, analyst, admin, research}`
  - `get_document(doc_id: str)` -> roles `{viewer, analyst, admin, research}`

- [ ] **Step 1: Write failing unit tests for Qdrant `min_role` filter**
  Mock Qdrant client and assert: (a) `viewer` token builds Qdrant filter `min_role in ["viewer"]`; (b) `analyst` builds `min_role in ["viewer", "analyst"]`; (c) `admin` builds `min_role in ["viewer", "analyst", "admin"]`; (d) `get_document` denies `viewer` when doc payload has `min_role="analyst"`; (e) rejects `top_k < 1` or `> 20`.
- [ ] **Step 2: Run test to verify it fails**
  Run: `pytest tests/unit/test_mcp_knowledge.py -v` -> FAIL.
- [ ] **Step 3: Implement `services/mcp_knowledge/app/server.py` + `Dockerfile`**
  Call `POST {LITELLM_URL}/v1/embeddings` with `{"model": "embed", "input": query}` and pass `FieldCondition(key="min_role", match=MatchAny(any=allowed_min_roles(claims.role)))` to Qdrant `query_points`.
- [ ] **Step 4: Run unit tests**
  Run: `pytest tests/unit/test_mcp_knowledge.py -v` -> PASS.
- [ ] **Step 5: Commit**
  `git add services/mcp_knowledge/ tests/unit/test_mcp_knowledge.py && git commit -m "feat(cp4): implement mcp-knowledge server with qdrant role filtering"`

---

### Task 5: `mcp-actions` Server (`28114`)
**Depends on:** Task 2 | **Security-Sensitive:** **CRITICAL** (RBAC `analyst`/`admin` only, idempotent ERP write, input bounds)

**Files:**
- Create: `services/mcp_actions/Dockerfile`
- Create: `services/mcp_actions/requirements.txt`
- Create: `services/mcp_actions/app/__init__.py`
- Create: `services/mcp_actions/app/server.py`
- Test: `tests/unit/test_mcp_actions.py`

**Interfaces:**
- Consumes: `services.shared.auth`, `services.shared.metrics`, Postgres `capstone` (`agent_app` role)
- Produces: Streamable HTTP `/mcp`, `/health`, `/metrics` on port `28114` with 1 tool:
  - `create_credit_request(account_id: str, requested_vnd: int, reason: str, idempotency_key: str) -> dict` -> roles **`{analyst, admin}`**
  - Returns `{"request_id": "R-<num>", "status": "submitted", "created": bool, "idempotent_replay": bool}`

- [ ] **Step 1: Write failing unit tests for validation, RBAC, and idempotency**
  Test: (a) `viewer` calling `create_credit_request` raises `403`; (b) `requested_vnd <= 0` or `> 5_000_000_000` raises validation error; (c) `len(idempotency_key) < 8` or `> 80` raises validation error; (d) unknown `account_id` returns clear error without inserting; (e) two calls with identical `idempotency_key` yield same `R-<num>`, call 1 `created=True, idempotent_replay=False`, call 2 `created=False, idempotent_replay=True`.
- [ ] **Step 2: Run test to verify it fails**
  Run: `pytest tests/unit/test_mcp_actions.py -v` -> FAIL.
- [ ] **Step 3: Implement `services/mcp_actions/app/server.py` + `Dockerfile`**
  Derive deterministic `R-<num>` via `int(hashlib.sha256(idempotency_key.encode()).hexdigest()[:10], 16) % 10**9`. Execute `INSERT INTO erp.credit_requests (...) VALUES (...) ON CONFLICT (idempotency_key) DO NOTHING RETURNING id, status`, falling back to `SELECT id, status FROM erp.credit_requests WHERE idempotency_key = %s` on conflict.
- [ ] **Step 4: Run unit tests**
  Run: `pytest tests/unit/test_mcp_actions.py -v` -> PASS.
- [ ] **Step 5: Commit**
  `git add services/mcp_actions/ tests/unit/test_mcp_actions.py && git commit -m "feat(cp4): implement idempotent mcp-actions server"`

---

### Task 6: LiteLLM `/mcp` JWT Forwarding & CP4 Compose Config
**Depends on:** Task 3, Task 4, Task 5 | **Security-Sensitive:** Yes (JWT header forwarding, `127.0.0.1` port binding)

**Files:**
- Create: `infra/litellm/mcp_servers.yaml` (or merge snippet for teammate's `infra/litellm/config.yaml`)
- Create: `docker-compose.cp4.yml` (defines `mcp-data`, `mcp-knowledge`, `mcp-actions`, `research-agent` with `mem_limit: 384m`, `127.0.0.1` ports `28111–28114`, healthchecks)
- Test: `tests/unit/test_cp4_config.py`

**Interfaces:**
- Produces: LiteLLM `mcp_servers` configuration exposing all 3 servers behind `/mcp` and forwarding `Authorization` / `x-mcp-<server>-authorization` headers.

- [ ] **Step 1: Write failing config validation test**
  Assert `docker-compose.cp4.yml` binds `127.0.0.1` on ports `28111–28114`, sets `mem_limit: 384m`, and `mcp_servers.yaml` declares all 3 MCP server URLs (`mcp-data:28112/mcp`, `mcp-knowledge:28113/mcp`, `mcp-actions:28114/mcp`) with header forwarding enabled.
- [ ] **Step 2: Run test to verify it fails**
  Run: `pytest tests/unit/test_cp4_config.py -v` -> FAIL.
- [ ] **Step 3: Create `infra/litellm/mcp_servers.yaml` and `docker-compose.cp4.yml`**
- [ ] **Step 4: Run config test**
  Run: `pytest tests/unit/test_cp4_config.py -v` -> PASS.
- [ ] **Step 5: Commit**
  `git add infra/litellm/mcp_servers.yaml docker-compose.cp4.yml tests/unit/test_cp4_config.py && git commit -m "feat(cp4): add litellm mcp_servers config and cp4 compose services"`

---

### Task 7: `research-agent` (A2A, `28111`) & CP4 Checkpoint Verification
**Depends on:** Task 4, Task 6 | **Security-Sensitive:** Yes (`A2A_TOKEN` constant-time auth, short-TTL `research` JWT)

**Files:**
- Create: `services/research_agent/Dockerfile`
- Create: `services/research_agent/requirements.txt`
- Create: `services/research_agent/app/__init__.py`
- Create: `services/research_agent/app/main.py`
- Test: `tests/integration/test_cp4_checkpoints.py`

**Interfaces:**
- Consumes: `services.shared.auth` (`issue_token`), `services.shared.metrics` (`A2A_TASKS_COUNTER`), `mcp-knowledge:28113/mcp`, LiteLLM `POST /v1/chat/completions` (`model="llm"`)
- Produces:
  - `GET /.well-known/agent-card.json` (public: `name`, `description`, `url`, `skills: ["policy-research"]`, `capabilities`)
  - `GET /health`, `GET /metrics` (public)
  - `POST /` (JSON-RPC A2A, requires `Authorization: Bearer <A2A_TOKEN>` via `hmac.compare_digest`)

- [ ] **Step 1: Write failing CP4 integration test covering all 4 user checkpoints**
  Test in `tests/integration/test_cp4_checkpoints.py`:
  1. `tools/list` via LiteLLM `/mcp` returns all 8 tools (`describe_dataset`, `read_crm`, `read_erp`, `query_gold`, `get_lineage`, `search_documents`, `get_document`, `create_credit_request`).
  2. `viewer` JWT calling `read_erp` is denied (403) both via LiteLLM `/mcp` and directly at `http://127.0.0.1:28112/mcp`.
  3. `analyst` JWT calling `create_credit_request` twice with the same `idempotency_key` returns the same `R-<num>`, `idempotent_replay=True` on call 2, and SQL `SELECT count(*) FROM erp.credit_requests WHERE idempotency_key = %s` equals `1`.
  4. `GET http://127.0.0.1:28111/.well-known/agent-card.json` returns `200` without token; `POST http://127.0.0.1:28111/` returns `401` without token and `completed` task with `answer` + `sources` (`[DOC-...]`) when called with `Bearer $A2A_TOKEN`.
- [ ] **Step 2: Run test to verify it fails**
  Run: `pytest tests/integration/test_cp4_checkpoints.py -v` -> FAIL.
- [ ] **Step 3: Implement `services/research_agent/app/main.py` + `Dockerfile`**
  - Task execution: `working` -> `issue_token("research-agent", "research", ttl=120)` -> `mcp_knowledge.search_documents(question, top_k=4)` -> LiteLLM `llm` (`temperature=0`, `<= 5` sentences, cite `[DOC-...]`) -> emit `answer` & `sources` artifacts -> `completed` (or `failed` on any exception, incrementing `day28_a2a_tasks_total{outcome}`).
- [ ] **Step 4: Run unit + CP4 integration tests**
  Run: `pytest tests/unit/test_shared_auth.py tests/unit/test_shared_metrics.py tests/unit/test_mcp_data.py tests/unit/test_mcp_knowledge.py tests/unit/test_mcp_actions.py tests/unit/test_cp4_config.py -v`
  Run (against running CP1/CP2 + CP4 stack): `pytest tests/integration/test_cp4_checkpoints.py -v`
  Expected: All PASS; save output to `evidence/cp4-gateway-mcp-a2a.txt`.
- [ ] **Step 5: Commit**
  `git add services/research_agent/ tests/integration/test_cp4_checkpoints.py && git commit -m "feat(cp4): implement a2a research-agent and cp4 checkpoint verification"`

---

## Self-Review Summary

- **Scoped cleanly to CP4:** Covers only shared JWT, 3 MCP servers (`mcp-data`, `mcp-knowledge`, `mcp-actions`), LiteLLM `/mcp` JWT forwarding, and A2A `research-agent`.
- **All 4 checkpoints verified:** `tools/list` completeness, `viewer` denied on `read_erp` at both gateway/backend and direct MCP, `create_credit_request` idempotency (1 row), and A2A public agent card vs token-protected task execution.
- **No implementation yet:** Awaiting user approval before writing any service code.
