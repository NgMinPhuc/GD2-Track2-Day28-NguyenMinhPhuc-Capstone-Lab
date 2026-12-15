# CP3 · Định nghĩa tầng Gold & Tài liệu bàn giao (B -> C)

## 1. Định nghĩa chỉ số Gold (`gold/account_facts`, `gold/region_summary`, `serving.account_features`)

- **`confirmed_order_count`**: số lượng đơn hàng trong `silver/orders` có `status IN ('confirmed', 'paid')`.
- **`confirmed_total_vnd`**: tổng `amount_vnd` của các đơn hàng trong `silver/orders` có `status IN ('confirmed', 'paid')` (`COALESCE(SUM(amount_vnd), 0)`).
- **`open_credit_requests`**: số yêu cầu trong `silver/credit_requests` có `status = 'submitted'`.
- **Trần hạn mức theo phân khúc (ODCS contract `contracts/silver_contract.yaml`, 21 kiểm tra SQL)**:
  - `sme`: `credit_vnd <= 400_000_000`
  - `mid`: `credit_vnd <= 2_000_000_000`
  - `enterprise`: `credit_vnd <= 10_000_000_000`
- Khi bất kỳ kiểm tra nào trong `silver_contract.yaml` trả về `violations > 0`:
  - `POST /steps/contract` ghi báo cáo vào `s3://lake/contracts/<run_id>.json`, ghi quarantine vào `s3://lake/quarantine/contract/<run_id>.json`, phát OpenLineage `FAIL`, và trả **HTTP 422**.
  - Task Airflow `contract_check` có `retries=0` và ném `AirflowFailException` khi gặp 422 -> `silver_to_gold` chuyển sang `upstream_failed`, phiên bản Gold đã công bố (`manifests/latest.json` và `serving.account_features`) **không thay đổi**.

## 2. Cổng dịch vụ & Giao diện cho phần C (`mcp-data`, `mcp-knowledge`)

| Dịch vụ | Host (127.0.0.1) | Internal URL (Docker) | Xác thực |
|---|---|---|---|
| `pipeline` | `127.0.0.1:28116` | `http://pipeline:28116` | `Authorization: Bearer $PIPELINE_TOKEN` (trừ `/health`, `/metrics`) |
| `airflow-webserver` | `127.0.0.1:28102` | `http://airflow-webserver:8080` | Basic / Airflow UI (`AIRFLOW_ADMIN_USER`) |

Các endpoint `mcp-data` sử dụng trên `pipeline:28116`:
- `GET /publication` -> `{gold_version, published_at, cdc_delay_seconds, account_facts_rows, ...}`
- `GET /facts/{account_id}` -> bản ghi `account_facts` đọc đúng theo `gold_version` đã công bố
- `GET /gold/region_summary` -> `{gold_version, rows: [...]}`
- `GET /tables` -> danh sách version và số dòng mọi bảng Delta (`bronze/*`, `silver/*`, `gold/*`)
- `GET /lineage/events?limit=20` -> các sự kiện OpenLineage mới nhất

Collection Qdrant cho `mcp-knowledge`:
- Tên collection: `docs`
- Vector: 384 chiều, `COSINE`, embed qua LiteLLM `POST /v1/embeddings` (`model="embed"`)
- Payload fields: `doc_id`, `title`, `category`, `min_role`, `content`, `revision`
- Payload indexes (KEYWORD): `doc_id`, `category`, `min_role`

## 3. Biến môi trường bổ sung trong `.env.example`

- `AIRFLOW_ADMIN_PASSWORD` (tự sinh qua `scripts/init-env.py`)
- Virtual key LiteLLM cho pipeline: `LITELLM_PIPELINE_KEY` (tự sinh vào `.litellm-keys.env` bởi `scripts/init-litellm-keys.py`)
- Nguồn tài liệu chính sách: mount `./data-gen/out:/data/docs:ro` (`DOCS_SOURCE_DIR=/data/docs/documents.json`)

## 4. Trạng thái bàn giao

- Toàn bộ CP3 (`services/pipeline/`, `contracts/silver_contract.yaml`, `airflow/dags/`, dịch vụ `pipeline` & `airflow-*` trong `docker-compose.yml`, `scripts/verify_cp3.py`) đã tích hợp với phần A (CP1 + CP2) và kiểm chứng đầy đủ các bất biến bằng bộ test `tests/unit/test_cp3_pipeline.py`.
- Khi chạy stack Docker: `make up` khởi động cả CP1 + CP2 + CP3; chạy `make verify-cp3` để sinh `evidence/cp3-lakehouse.txt`.
