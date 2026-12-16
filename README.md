# Capstone Day 28 · Trợ lý dữ liệu nội bộ (repo học viên)

Nhóm 3–6 người dựng lại **toàn bộ** một nền tảng "trợ lý dữ liệu nội bộ" chạy bằng Docker Compose trên laptop, rồi nộp **link repo công khai** lên LMS.

> Repo chứa cả đặc tả lẫn bản dựng của nhóm (CP1–CP7). Xem mục **Chạy nhanh** bên dưới.

## Bài toán

Một nhà phân phối thiết bị văn phòng cần trợ lý trả lời bằng tiếng Việt về khách hàng, đơn hàng, hạn mức tín dụng và chính sách nội bộ; được phép đề xuất **nâng hạn mức** nhưng chỉ ghi vào ERP sau khi người có quyền duyệt. Mọi câu trả lời phải đi qua dữ liệu thật của hệ thống (CRM/ERP -> CDC -> lakehouse Gold), có phân quyền, có vết (trace) và đo được (metrics).

## Hệ thống cần dựng (22 container, ~9 GiB RAM đo thực tế)

```
Postgres(CRM,ERP) --Debezium--> Kafka --> Bronze -> Silver -> [contract] -> Gold -> publish   (Delta trên MinIO, Airflow điều phối)
Tài liệu chính sách --> embed (LiteLLM -> vLLM embedding) --> Qdrant (lọc theo vai trò)
Agent API (FastAPI + LangChain/LangGraph, nhớ hội thoại trong Postgres, duyệt người trước khi ghi)
   -> LiteLLM gateway (alias `llm` -> nhà cung cấp mô hình của nhóm: OpenRouter, OpenAI, Anthropic...) -> 3 MCP server (data / knowledge / actions) -> Postgres, Gold, Qdrant
   -> sandbox-runner (chạy Python lạ, không mạng) ; research-agent (A2A)
Prometheus + Grafana (SLO) ; Langfuse (+ClickHouse, Redis) trace
```

![Tổng quan kiến trúc](assets/diagrams/overview.png)

## Đọc theo thứ tự

1. [guides/00-SETUP-LAPTOP.md](guides/00-SETUP-LAPTOP.md) : máy, Docker, API key mô hình của nhóm, chia vai
2. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md), [docs/SERVICES.md](docs/SERVICES.md) : kiến trúc, danh sách service, cổng, phiên bản
3. [docs/DATA-SPEC.md](docs/DATA-SPEC.md), [docs/API-SPEC.md](docs/API-SPEC.md) : dữ liệu và hợp đồng API
4. [guides/PHASES.md](guides/PHASES.md) : 7 chặng với checkpoint tự kiểm
5. [pseudocode/](pseudocode/) : thuật toán từng thành phần (không phải code để chép)
6. [tests/ACCEPTANCE.md](tests/ACCEPTANCE.md) : 10 case chấp nhận + cách giảng viên chấm
7. [RUBRIC.md](RUBRIC.md), [SUBMISSION.md](SUBMISSION.md), [TROUBLESHOOTING.md](TROUBLESHOOTING.md)

## Quy trình làm việc

Một người tạo repo công khai của nhóm từ repo này (Use this template / fork), mời các bạn còn lại. Mỗi vai một nhánh, hợp nhất bằng Pull Request có review chéo (lịch sử commit là bằng chứng đóng góp). Điền [TEAM.md](TEAM.md). Không commit bí mật (`.env`, khóa mô hình): repo công khai, lộ khóa là bị trừ điểm nặng và khóa bị thu hồi.

## Chạy nhanh (từ máy trống, Docker Desktop >= 12 GiB RAM)

```bash
git clone <repo> && cd <repo>
python3 scripts/init-env.py                 # sinh .env (khóa ngẫu nhiên)
printf 'LLM_API_KEY=...\nLLM_MODEL=openrouter/anthropic/claude-haiku-4.5\n' > .llm.env && chmod 600 .llm.env
make up                                     # models -> core -> data -> MCP/agent -> quan sát (idempotent)
make verify                                 # CP1..CP6 từng chặng, ghi evidence/
make test                                   # 10 case chấp nhận qua POST /chat thật
make test-unit                              # unit test (không cần Docker)
make status / make stop
```

## Cổng (bind 127.0.0.1)

| Dịch vụ | Cổng | Dịch vụ | Cổng |
|---|---|---|---|
| agent-api | 28101 | grafana | 28105 |
| airflow | 28102 | prometheus | 28106 |
| minio / console | 28103 / 28104 | qdrant | 28107 |
| litellm | 28108 | langfuse | 28109 |
| research-agent | 28111 | mcp-data / knowledge / actions | 28112 / 28113 / 28114 |
| connect (Debezium) | 28115 | pipeline | 28116 |

`sandbox-runner` (28117) chỉ nằm trong mạng nội bộ. Người dùng thử: `analyst` / `viewer` (mật khẩu trong `.env`: `ANALYST_PASSWORD`, `VIEWER_PASSWORD`).

## Vai trò thành viên (theo lịch sử git)

| Vai | Checkpoint | Người làm |
|---|---|---|
| A | CP1 Core, CP2 CDC | Do Quoc Khanh (dqk2210) |
| B | CP3 Lakehouse + Airflow | Mai Le Ba Vuong (bavuong2005) |
| C | CP4 Gateway, MCP, A2A | Vũ Quang Minh |
| D | CP5 Agent, sandbox | Nguyễn Minh Phúc (NgMinPhuc) |
| E | CP6 Quan sát, CP7 Tích hợp | Nguyễn Minh Phúc (NgMinPhuc) |
