# Dolibarr AI Agent — NLCNPM23CS-09

Trợ lý AI tích hợp trực tiếp vào hệ thống ERP/CRM **Dolibarr 19.0.2** dưới dạng **Custom Extension Module** (`dolibarr_custom/aiagent/`) và **FastAPI REST API**, xây dựng theo kiến trúc **3 tầng tách biệt (Harness – Loop – Graph)** kèm lưu trữ HITL bền vững bằng SQLite (TTL 15 phút) và nhật ký kiểm toán JSONL.

---

## 1. Kiến trúc 3 tầng (Harness – Loop – Graph)

```text
Dolibarr 19.0.2 Custom Module (/custom/aiagent/index.php) hoặc Direct Demo UI
        │  (truyền tự động $user->login qua ?user=...)
        ▼
┌──────────────────────────────────────────────────────────────────────┐
│ Tầng 1 — Harness (harness_service.py)                                │
│ • FastAPI Gateway (/api/chat, /api/tickets/{id}/assist & /confirm,   │
│   /api/audit-logs, /health)                                          │
│ • Gatekeeper trung tâm: execute_tool_via_harness()                   │
│   - RBAC (TOOL_REGISTRY, ALLOWED_MODULES), chặn cứng DELETE          │
│   - Pydantic v2 (@field_validator) & inspect.signature               │
│   - Chạy I/O đồng bộ không nghẽn event loop qua asyncio.to_thread    │
│   - Lưu HITL chờ duyệt vào SQLite (TTL 15 phút) & Audit JSONL        │
└───────────────┬──────────────────────────────────────┬───────────────┘
                │                                      │
                ▼                                      ▼
┌───────────────────────────────┐      ┌───────────────────────────────┐
│ Tầng 2 — Loop (agent_loop.py) │      │ Tầng 3 — Graph (agent_graph.py)│
│ • Vòng ReAct qua google-genai │      │ • LangGraph StateGraph        │
│ • Không import dolibarr_tools │      │ • fetch_ticket → investigate  │
│ • Tự fallback model 404/429/503│     │   → draft → [HITL Pause]      │
│ • Tự sửa lỗi đọc tối đa 3 lần │      │   → execute_reply             │
└───────────────┬───────────────┘      └───────────────┬───────────────┘
                └──────────────────┬───────────────────┘
                                   ▼
                 ┌───────────────────────────────────┐
                 │ Adapter (dolibarr_tools.py)       │
                 │ • REST API client tới Dolibarr 19 │
                 │ • get_stock, list_orders,         │
                 │   list_invoices, get_sales_summary│
                 │   get_tickets, get_ticket_by_id,  │
                 │   reply_ticket (POST /tickets/    │
                 │   newmessage kèm track_id)        │
                 └───────────────────────────────────┘
```

### Cấu trúc thư mục chính

```text
D:\Nien_luan/
├── dolibarr_custom/aiagent/  # Native Dolibarr 19.0.2 custom module (PHP)
│   ├── core/modules/modAiAgent.class.php
│   ├── admin/setup.php       # Trang cấu hình AIAGENT_HARNESS_URL
│   ├── index.php             # Trang nhúng giao diện AI Agent trong Dolibarr
│   └── langs/{en_US,vi_VN}/aiagent.lang
├── harness_service.py        # FastAPI Gateway, Gatekeeper, SQLite HITL & Audit Log
├── agent_loop.py             # Vòng lặp ReAct (google-genai)
├── agent_graph.py            # Workflow LangGraph xử lý ticket (interrupt_before)
├── dolibarr_tools.py         # Adapter gọi Dolibarr 19 REST API
├── static/index.html         # Giao diện Demo UI tiếng Việt (zero build)
├── tests/                    # Bộ kiểm thử pytest (mock hoàn toàn)
├── Dockerfile                # Image Python 3.12-slim cho FastAPI AI Agent
├── docker-compose.yml        # Full stack: MariaDB + Dolibarr + AI Agent
├── requirements.txt          # Danh sách dependency Python đã ghim phiên bản
└── .env.example              # Mẫu cấu hình biến môi trường
```

---

## 2. Cấu hình môi trường (`.env`)

1. Sao chép file mẫu `.env.example` thành `.env`:

```powershell
Copy-Item .env.example .env
```

2. Điền đầy đủ các biến trong `.env` (không commit `.env` lên Git):

| Biến môi trường | Mô tả |
| :--- | :--- |
| `DOLAPIKEY` | API Key của technical user phân quyền tối thiểu trong Dolibarr |
| `DOLIBARR_BASE_URL` | URL REST API cho chạy local (mặc định `http://localhost:18080/api/index.php`; trong Docker Compose tự động ghi đè thành `http://dolibarr/api/index.php`) |
| `DOLI_URL_ROOT` | URL gốc Dolibarr (mặc định `http://localhost:18080`) |
| `GEMINI_API_KEY` | Khóa API Google Gemini |
| `GEMINI_MODEL` | Model Gemini ưu tiên (mặc định `gemini-3.5-flash-lite`, tự fallback khi 404/429/503) |
| `HARNESS_DB_PATH` | Đường dẫn SQLite lưu HITL chờ duyệt (mặc định `data/harness_state.db`) |
| `AUDIT_LOG_PATH` | Đường dẫn nhật ký kiểm toán JSONL (mặc định `logs/audit.jsonl`) |
| `HARNESS_PENDING_TTL_SECONDS` | Thời gian hết hạn thao tác HITL chờ duyệt tính bằng giây (mặc định `900` = 15 phút) |
| `MYSQL_*` | Thông tin kết nối MariaDB cho `docker-compose.yml` |

---

## 3. Khởi chạy Full Stack bằng Docker Compose

*(Lưu ý: Nếu trước đó bạn có chạy `uvicorn` cục bộ trên cổng `8001`, hãy dừng tiến trình đó trước.)*

```powershell
docker compose up -d --build
```

Sau khi 3 container (`mariadb`, `dolibarr`, `ai-agent`) khởi động:
- **Dolibarr ERP/CRM:** `http://localhost:18080`
- **AI Agent Harness & Demo UI:** `http://127.0.0.1:8001/`
- **Health Check:** `http://127.0.0.1:8001/health`
- **Audit Logs (Read-only):** `http://127.0.0.1:8001/api/audit-logs?limit=20`
- **OpenAPI Swagger:** `http://127.0.0.1:8001/docs`
- **MariaDB (host port):** `localhost:13306`

*(Chạy phát triển cục bộ không dùng container `ai-agent`: `.\.venv\Scripts\uvicorn.exe harness_service:app --host 0.0.0.0 --port 8001 --reload`)*

---

## 4. Kích hoạt module `AI Agent` trong giao diện Dolibarr

1. Đăng nhập tài khoản quản trị (Admin) tại **`http://localhost:18080`**.
2. Vào menu **Setup → Modules/Applications** (*Thiết lập → Mô-đun/Ứng dụng*).
3. Tìm mục **Other Modules** (*Mô-đun khác*) và bật công tắc **AI Agent** (`Module500100`).
4. Nhấn biểu tượng bánh răng (**Setup**) của module **AI Agent** để kiểm tra cấu hình `AIAGENT_HARNESS_URL` (mặc định `http://127.0.0.1:8001`) rồi nhấn **Save**.
5. Nhấn mục **AI Agent** trên thanh menu trên cùng của Dolibarr — giao diện trợ lý AI sẽ được nhúng trực tiếp ngay bên trong Dolibarr và tự động truyền tài khoản `$user->login` vào ô `User`.

---

## 5. Các API Endpoint chính

| Method & Path | Mô tả |
| :--- | :--- |
| `GET /` hoặc `GET /demo` | Giao diện Demo UI tiếng Việt (hỗ trợ `?user=<login>&embed=1`) |
| `GET /health` | Kiểm tra trạng thái hoạt động & cấu hình `DOLAPIKEY` |
| `GET /api/audit-logs?limit=20` | Xem danh sách bản ghi kiểm toán JSONL gần nhất (chỉ đọc, không lộ secret) |
| `POST /api/chat` | Hội thoại qua ReAct Loop + Harness Gatekeeper + SQLite HITL (TTL 15 phút) |
| `POST /api/tickets/{ticket_id}/assist` | Chạy LangGraph điều tra & soạn nháp, tạm dừng trước `human_approval` |
| `POST /api/tickets/{ticket_id}/confirm` | Gửi `{"session_id": "...", "approved": true/false}` để phê duyệt ghi hoặc hủy |

---

## 6. Kiểm thử tự động (`pytest`)

```powershell
.\.venv\Scripts\pytest.exe -v -W error::DeprecationWarning
```

Kiểm tra cú pháp PHP của module Dolibarr bên trong container:

```powershell
docker exec nien_luan-dolibarr-1 sh -c "for f in /var/www/html/custom/aiagent/index.php /var/www/html/custom/aiagent/admin/setup.php /var/www/html/custom/aiagent/core/modules/modAiAgent.class.php; do php -l \$f || exit 1; done"
```
