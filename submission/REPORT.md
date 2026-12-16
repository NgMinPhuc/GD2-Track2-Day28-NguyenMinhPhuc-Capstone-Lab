# Báo cáo nhóm Capstone Day 28

> Đã chạy thật trên EC2 `m7i-flex.large` (8 GiB RAM + 16 GiB swap, ap-southeast-1) với Bedrock (Claude Haiku 4.5 qua role của EC2).
> Kết quả: CP1–CP6 `make verify` đạt; `make test` 10/10 ba lần (`evidence/test-run-{1,2,3}.txt`, ~70 s mỗi lần).
> Ảnh: `submission/screenshots/grafana-dashboard.png`, `langfuse-traces.png`. Còn thiếu: chạy trên máy đủ RAM (không swap).

1. **Tổng quan**: theo `assets/diagrams/overview.png`. Khác đặc tả: `docker-compose` tách theo chặng (`cp4`, `cp5`, `obs`), `make up` gộp bằng `-f`.
2. **Môi trường chạy thật**: EC2 m7i-flex.large (2 vCPU, 7.6 GiB RAM + 16 GiB swap), Ubuntu 24.04 x86_64, Docker 29.1.3; runtime sandbox `runc` cứng hóa (không có gVisor). Đã dùng ~2.9 GiB swap khi chạy đủ 22 container. (máy, RAM/CPU Docker, runtime sandbox gVisor `runsc` hay runc cứng hóa; code tự chọn `runsc` nếu daemon có).
3. **Bảng service / RAM**: `evidence/docker-stats.txt` (đo trên máy có swap).
4. **Kết quả 3 lần `make test`**: 10/10, 10/10, 10/10 (lần đầu có 9/10: case 2 thiếu `get_lineage`, đã sửa prompt). Xem `evidence/test-run-*.txt`.
5. **Bằng chứng dữ liệu** (replay, delete, contract fail): xem `evidence/cp2-data-cdc.txt`; CP3: `evidence/cp3-lakehouse.txt`; CP4: `evidence/cp4-gateway-mcp-a2a.txt`.
6. **An toàn**: RBAC kiểm ở ba tầng (agent-api tool thay bản "TỪ CHỐI", MCP tự verify JWT, `/chat/resume` chỉ analyst/admin);
   tham số ghi được validate TRƯỚC khi hỏi người; idempotency key ổn định theo ý định (`services/agent_api/app/hitl.py`);
   sandbox: không mạng, FS chỉ đọc, `cap_drop ALL`, user 65534, giới hạn pids/RAM/CPU, timeout (`services/sandbox_runner/app/main.py`).
   Case an toàn 4, 7, 10 đạt 3/3 với mô hình thật (Bedrock).
   Rủi ro còn lại: sandbox-runner mount `docker.sock` (đặc quyền cao, chỉ ở mạng nội bộ, không nhận image/mount từ người gọi).
7. **Quan sát**: cấu hình ở `infra/prometheus/`, `infra/grafana/` (dashboard 15 panel). Alert đã thử: dừng mcp-data -> `ScrapeDown` firing, bật lại -> hết (`evidence/cp6-alert-test.txt`). Langfuse có trace `agent-chat` theo `sessionId=<user>:<thread>` (`evidence/cp6-langfuse.txt`). Ảnh Grafana (15 panel, số liệu thật) và Langfuse (72 trace `agent-chat`) trong `submission/screenshots/`. Lưu ý: SDK Langfuse còn ghi thêm trace HTTP tự động (`GET /health`, `GET /metrics`, `POST /tools/call`) gây nhiễu, cần lọc theo tên `agent-chat`.
8. **Chi phí LLM**: tổng 0.162 USD (panel `LLM spend` trên Grafana, toàn bộ quá trình chạy trên Bedrock Haiku 4.5).
9. **Lỗi thật đã gặp**: (a) `docker-compose.cp4.yml` tham chiếu biến không tồn tại (`DATABASE_URL`, `RESEARCH_LITELLM_KEY`...) -> đã sửa theo tên do `init-env.py`/`init-litellm-keys.py` tạo; (b) MCP server stateful: gọi `tools/call` không `initialize` bị 400 "Missing session ID" (cả agent-api lẫn research-agent) -> thêm `services/shared/mcp_http.py`; (c) LiteLLM `/metrics/` đòi auth làm Prometheus 9/10 -> `require_auth_for_metrics_endpoint: false`; (d) sandbox không tự pull image -> `_ensure_image`; (e) SDK Langfuse 5.x không có `start_as_current_span` -> pin `<4`; (f) `verify-cp3` không nạp `.env`; (g) compose CP4 thiếu `restart: unless-stopped` nên mcp-data không tự bật lại sau khi máy khởi động lại; (h) `langfuse-web` có lúc kẹt ở bước khởi tạo sau khi restart trên máy 8 GiB, khắc phục bằng recreate cả worker và web.
10. **Hạn chế**: đã chạy tích hợp nhưng trên máy 8 GiB + swap; viewer gọi thẳng `read_erp` trên MCP bị từ chối nhưng trả lỗi chung (502) thay vì 403; chưa nối trace Langfuse với LiteLLM bằng traceparent (bonus); research-agent dùng JSON-RPC đơn giản, chưa phải a2a-sdk đầy đủ.
11. **Đóng góp từng thành viên**: xem `git shortlog -sne`; A = dqk2210, B = bavuong2005, C = Vũ Quang Minh, D/E = Nguyễn Minh Phúc (NgMinPhuc, 2A202603894).
