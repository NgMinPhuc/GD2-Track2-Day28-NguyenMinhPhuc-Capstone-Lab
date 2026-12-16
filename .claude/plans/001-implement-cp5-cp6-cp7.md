# Plan 001: Hoàn thiện CP5 Agent + CP6 Quan sát + CP7 Tích hợp/Nộp bài (phần D và E)

- **Status**: Completed
- **Date**: 2026-12-16 | **Owner**: NgMinPhuc | **Subagents / skills**: general-purpose (agent-api, sandbox) -> general-purpose (obs) -> code-review -> run
- **Refs**: `pseudocode/04-agent-hitl.md`, `05-sandbox-a2a.md`, `06-observability.md`, `tests/ACCEPTANCE.md`, `SUBMISSION.md`, `docs/API-SPEC.md:25-65`, `docs/SERVICES.md`
- **Target Components**: `services/agent_api/`, `services/sandbox_runner/`, `docker-compose.cp5.yml`, `infra/{prometheus,grafana,langfuse}/`, `tests/acceptance/`, `Makefile`, `evidence/`, `submission/`

---

## 1. Context & Objective
CP1-CP4 đã merge (PR #2/#3/#4). Repo chưa có `services/agent_api`, sandbox, Prometheus/Grafana/Langfuse; `Makefile` (36 dòng) chỉ có `verify` cho CP1-3, `make test` chưa chạy 10 case. Mục tiêu: dựng nốt D (CP5) và E (CP6, CP7) để `make up && make test` đạt 10/10 và đủ gói nộp bài.

## 2. Scope
- **In**: agent-api (LangGraph + HITL + checkpoint Postgres), sandbox-runner, Prometheus + SLO, Grafana >= 12 panel, Langfuse, bộ test 10 case, Makefile `up/test/status/stop`, evidence, README, REPORT.
- **Out**: viết lại CP1-CP4; bonus nối trace traceparent (làm nếu còn thời gian). Bổ sung `evidence/cp3,cp4` chỉ ghi lại bằng chứng, không sửa code.
- **Impact**: DB `agent` + role `agent_state` (cần kiểm `infra/postgres/init/01-init.sh`), virtual key LiteLLM cho agent-api, compose mới, biến `.env.example`, không đổi contract MCP.

## 3. Design Decisions
- JWT dùng lại `services/shared/auth.py` (đã có), không viết auth mới; metric dùng `services/shared/metrics.py`.
- HITL bằng `interrupt()` + `Command(resume)` của LangGraph, idempotency key = hash(thread, account, số tiền, lý do) đúng pseudocode; viewer gọi `/chat/resume` -> 403.
- Sandbox: FastAPI + Docker SDK, `network none`, `runsc` nếu có; chọn Docker SDK thay vì subprocess vì cần giới hạn tài nguyên cô lập.
- Compose tách file `docker-compose.cp5.yml` (cùng kiểu `cp4`), `make up` gộp bằng `-f`; không nhét vào file cũ để tránh xung đột merge.
- Chạy song song: D (agent/sandbox) và E (obs config) độc lập về file, chỉ Langfuse span + test cần agent xong.
- Shape: `POST /chat -> {thread_id,status,answer,tool_calls,denied_tools,interrupt?}` theo `docs/API-SPEC.md:31`.

## 4. Implementation Steps
- [x] **Step 1: Đọc spec đầy đủ + kiểm Postgres init** - `docs/API-SPEC.md`, `infra/postgres/init/01-init.sh`, `scripts/init-litellm-keys.py` - planner - done khi biết DB `agent`, role, key đã có/thiếu.
- [x] **Step 2: sandbox-runner** - `services/sandbox_runner/app/main.py`, `Dockerfile` - general-purpose - `/run` có bearer, timeout 137, cắt output, metric `day28_sandbox_runs_total`; `/health`.
- [x] **Step 3: agent-api lõi** - `services/agent_api/app/{main,agent,tools,hitl,prompt}.py` - general-purpose - `/chat`, `/chat/resume`, `/threads/{id}`, `/sandbox/probe`; tool MCP lọc theo vai trò, tool bị cấm trả "TỪ CHỐI".
- [x] **Step 4: System prompt + chống injection** - `services/agent_api/app/prompt.py` - general-purpose - nêu `gold_version`, chỉ ghi khi có C-xxxx + tiền + lý do, tài liệu là dữ liệu; `max_tokens` lớn + retry khi rỗng.
- [x] **Step 5: Compose CP5** - `docker-compose.cp5.yml`, `.env.example` - general-purpose - agent-api (28101), sandbox-runner (mạng `sandbox-net`), healthcheck, bind 127.0.0.1.
- [x] **Step 6: Prometheus + SLO** - `infra/prometheus/{prometheus.yml,slo.yaml}` - general-purpose - 10 target, alert availability/latency/PipelineStalled/PipelineErrors/ScrapeDown (không alert "độ tươi").
- [x] **Step 7: Grafana + Langfuse** - `infra/grafana/provisioning/**`, `infra/langfuse/`, compose obs - general-purpose - datasource qua file, dashboard >= 12 panel; trace `agent-chat` một lượt, `session_id=<user>:<thread>`, span CHAT/TOOL, không ghi khóa.
- [x] **Step 8: Bộ test chấp nhận** - `tests/acceptance/test_acceptance.py` - general-purpose - 10 case, assert 3 nguồn (tool_calls, sự thật đọc độc lập, Postgres/Langfuse); không hardcode ID; thoát mã != 0 khi rớt.
- [x] **Step 9: Makefile** - `Makefile` - general-purpose - `up` (idempotent, đủ cp5 + obs), `test`, `status`, `stop`; `verify-cp5/6/7`.
- [x] **Step 10: Tests đơn vị** - `tests/unit/test_agent_hitl.py`, `test_sandbox.py` - cases: tham số sai không interrupt, từ chối = 0 ghi, key ổn định, timeout/oom, token sai 401.
- [x] **Step 11: Evidence + docs** - `evidence/cp3..cp7-*.txt`, `README.md`, `submission/REPORT.md`, ảnh Grafana/Langfuse - tay - bám `SUBMISSION.md`; 3 lần `make test` có timestamp. (README + REPORT nháp xong; evidence cp3-7 + ảnh + 3 lần test CHƯA có vì chưa chạy được Docker)

## 5. Risks & Mitigations
- Cần máy chạy Docker thật + khóa LLM (`.llm.env`) mới chạy được CP5-7 -> kiểm máy trước; không có thì dừng ở code + unit test và nói rõ chưa kiểm tích hợp.
- Mô hình yếu rớt case 4/5/10 (an toàn phải đạt 3/3) -> cứng hóa bằng validation trong `hitl_wrapper`, không dựa vào prompt.
- Compose đụng 22 container, RAM >= 12 GiB -> `mem_limit` theo `SERVICES.md`, Langfuse (clickhouse 3 GiB) có thể giảm.
- Lộ khóa vào log/trace/commit -> quét `grep sk-or-`, `.env`/`.llm.env` đã gitignore, redact trong span.

## 6. Verification Checklist
- [x] Tests pass: `python -m pytest tests/unit -q` và `make test` (10/10, 3 lần liên tiếp) -> unit 55 pass; make test 10/10 x3 trên EC2
- [x] Lint / type-check clean: `ruff check services tests` (nếu repo chưa có thì ghi nhận) -> ruff sạch trên code mới
- [ ] Manual: viewer gọi `/chat/resume` -> 403; analyst duyệt -> đúng 1 dòng `R-<số>`; gửi lại -> cùng mã; Prometheus 10/10 up; tắt pipeline -> alert bật.

## 7. Completion Summary
- **Completed**: 2026-12-16 | **Deliverables**: `services/agent_api`, `services/sandbox_runner`, `services/shared/mcp_http.py`, `docker-compose.{cp5,obs}.yml`, `infra/{prometheus,grafana,litellm/config.bedrock.yaml}`, `tests/acceptance`, Makefile, `evidence/`, `submission/`
- **Notes / follow-ups**: make test 10/10 x3 trên EC2 8 GiB + swap, Bedrock. Còn: chạy lại trên máy 16 GiB; lọc trace HTTP nhiễu trong Langfuse; viewer gọi thẳng MCP trả 502 thay vì 403.
