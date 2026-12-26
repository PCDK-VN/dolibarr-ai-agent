"""Harness layer for the Dolibarr AI Agent.

The Harness is the trust boundary between the Agent Loop / LangGraph workflows
and Dolibarr.  Neither the Loop nor the Graph gets unchecked write access to
the Dolibarr adapter.  All tool calls pass through the central async Gatekeeper
(``execute_tool_via_harness``), which enforces RBAC, blocks DELETE, validates
parameter signatures, executes synchronous Dolibarr I/O via ``asyncio.to_thread``,
persists pending HITL write approvals in SQLite with TTL, and writes structured
JSONL audit logs.

Run locally with:
    uvicorn harness_service:app --host 0.0.0.0 --port 8001

Required environment variables (.env):
    DOLAPIKEY=<key of a dedicated, least-privilege Dolibarr technical user>
    GEMINI_API_KEY=<Gemini API key>
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Path as FastAPIPath, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, field_validator

import agent_graph
import agent_loop
import dolibarr_tools

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

logger = logging.getLogger(__name__)

API_TITLE = "Dolibarr AI Agent Harness"
API_VERSION = "1.2.0"
STATIC_DIR = BASE_DIR / "static"
DEMO_INDEX_FILE = STATIC_DIR / "index.html"
DEFAULT_HARNESS_DB_PATH = BASE_DIR / "data" / "harness_state.db"
DEFAULT_AUDIT_LOG_PATH = BASE_DIR / "logs" / "audit.jsonl"
DEFAULT_PENDING_TTL_SECONDS = 15 * 60  # 15 phút

ALLOWED_MODULES = frozenset({"products", "orders", "invoices", "tickets"})
READ_METHODS = frozenset({"GET"})
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH"})
DESTRUCTIVE_METHODS = frozenset({"DELETE"})
SENSITIVE_KEY_MARKERS = ("key", "secret", "password", "passwd", "token", "authorization")
DEFAULT_CONVERSATIONAL_REPLY = (
    "Xin chào! Tôi có thể hỗ trợ tra cứu tồn kho sản phẩm, đơn hàng, "
    "hóa đơn, báo cáo doanh số hoặc ticket hỗ trợ trên Dolibarr. Bạn muốn kiểm tra thông tin nào?"
)

_DB_LOCK = threading.Lock()
_AUDIT_LOCK = threading.Lock()


def _get_technical_api_key() -> str:
    """Đọc động DOLAPIKEY từ biến môi trường; không bao giờ nhận từ chat request."""
    return os.getenv("DOLAPIKEY", "").strip()


def _get_harness_db_path() -> Path:
    raw = os.getenv("HARNESS_DB_PATH", "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else BASE_DIR / p
    return DEFAULT_HARNESS_DB_PATH


def _get_audit_log_path() -> Path:
    raw = os.getenv("AUDIT_LOG_PATH", "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else BASE_DIR / p
    return DEFAULT_AUDIT_LOG_PATH


def _get_pending_ttl_seconds() -> float:
    raw = os.getenv("HARNESS_PENDING_TTL_SECONDS", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return float(DEFAULT_PENDING_TTL_SECONDS)


def _scrub_secret_text(text: str) -> str:
    """Che giấu các chuỗi bí mật đang cấu hình trong môi trường trước khi ghi audit."""
    scrubbed = text
    for env_name in ("DOLAPIKEY", "GEMINI_API_KEY", "MYSQL_PASSWORD", "MYSQL_ROOT_PASSWORD"):
        secret = os.getenv(env_name, "").strip()
        if secret and len(secret) >= 6:
            scrubbed = scrubbed.replace(secret, "[REDACTED]")
    return scrubbed


def _sanitize_value(value: Any) -> Any:
    """Làm sạch dữ liệu lồng nhau để không bao giờ ghi API key hay mật khẩu vào audit log."""
    if isinstance(value, Mapping):
        cleaned: Dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if any(marker in key_str.lower() for marker in SENSITIVE_KEY_MARKERS):
                cleaned[key_str] = "[REDACTED]"
            else:
                cleaned[key_str] = _sanitize_value(v)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, str):
        text = _scrub_secret_text(value)
        return text if len(text) <= 500 else text[:497] + "..."
    return value


def record_audit_event(
    *,
    user_id: str,
    session_id: str,
    tool: str,
    action_type: str,
    decision: str,
    summary: str = "",
    metadata: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Ghi một bản ghi audit JSONL vào AUDIT_LOG_PATH (không bao giờ lưu secret)."""
    entry: Dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "user_id": _scrub_secret_text(str(user_id or "unknown")),
        "session_id": _scrub_secret_text(str(session_id or "unknown")),
        "tool": _scrub_secret_text(str(tool or "unknown")),
        "action_type": str(action_type),
        "decision": str(decision),
        "summary": _sanitize_value(str(summary or "")),
    }
    if metadata is not None:
        entry["metadata"] = _sanitize_value(dict(metadata))

    log_path = _get_audit_log_path()
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    try:
        with _AUDIT_LOCK:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        logger.exception("Không thể ghi audit log vào %s", log_path)
    return entry


def read_audit_logs(limit: int = 20) -> List[Dict[str, Any]]:
    """Đọc tối đa ``limit`` bản ghi audit gần nhất (mới nhất đứng đầu)."""
    log_path = _get_audit_log_path()
    if not log_path.exists():
        return []
    entries: List[Dict[str, Any]] = []
    with _AUDIT_LOCK:
        lines = log_path.read_text(encoding="utf-8").splitlines()
    for raw_line in reversed(lines):
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            parsed = json.loads(raw_line)
            if isinstance(parsed, dict):
                entries.append(parsed)
                if len(entries) >= limit:
                    break
        except json.JSONDecodeError:
            continue
    return entries


class SQLitePendingActionStore:
    """Kho lưu trữ bền vững các thao tác HITL chờ xác nhận bằng stdlib sqlite3 kèm TTL."""

    def _connect(self) -> sqlite3.Connection:
        db_path = _get_harness_db_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pending_actions (
                action_key TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                session_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                arguments_json TEXT NOT NULL,
                summary_json TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            )
            """
        )
        return conn

    def _purge_expired(self, conn: sqlite3.Connection, now: float) -> int:
        cursor = conn.execute("DELETE FROM pending_actions WHERE expires_at <= ?", (now,))
        return cursor.rowcount

    def put(
        self,
        action_key: str,
        *,
        user_id: str,
        session_id: str,
        tool: str,
        arguments: Mapping[str, Any],
        summary: Mapping[str, Any],
        ttl_seconds: Optional[float] = None,
        now: Optional[float] = None,
    ) -> None:
        current_time = time.time() if now is None else float(now)
        ttl = _get_pending_ttl_seconds() if ttl_seconds is None else float(ttl_seconds)
        expires_at = current_time + ttl

        with _DB_LOCK:
            conn = self._connect()
            try:
                self._purge_expired(conn, current_time)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO pending_actions (
                        action_key, user_id, session_id, tool_name,
                        arguments_json, summary_json, created_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        action_key,
                        user_id,
                        session_id,
                        tool,
                        json.dumps(dict(arguments), ensure_ascii=False),
                        json.dumps(dict(summary), ensure_ascii=False),
                        current_time,
                        expires_at,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

    def get(self, action_key: str, *, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        current_time = time.time() if now is None else float(now)
        with _DB_LOCK:
            conn = self._connect()
            try:
                self._purge_expired(conn, current_time)
                row = conn.execute(
                    "SELECT * FROM pending_actions WHERE action_key = ? AND expires_at > ?",
                    (action_key, current_time),
                ).fetchone()
                conn.commit()
                if row is None:
                    return None
                return {
                    "action_key": row["action_key"],
                    "user_id": row["user_id"],
                    "session_id": row["session_id"],
                    "tool": row["tool_name"],
                    "arguments": json.loads(row["arguments_json"]),
                    "summary": json.loads(row["summary_json"]),
                    "created_at": row["created_at"],
                    "expires_at": row["expires_at"],
                }
            finally:
                conn.close()

    def pop(self, action_key: str, *, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        current_time = time.time() if now is None else float(now)
        with _DB_LOCK:
            conn = self._connect()
            try:
                self._purge_expired(conn, current_time)
                row = conn.execute(
                    "SELECT * FROM pending_actions WHERE action_key = ? AND expires_at > ?",
                    (action_key, current_time),
                ).fetchone()
                conn.execute("DELETE FROM pending_actions WHERE action_key = ?", (action_key,))
                conn.commit()
                if row is None:
                    return None
                return {
                    "action_key": row["action_key"],
                    "user_id": row["user_id"],
                    "session_id": row["session_id"],
                    "tool": row["tool_name"],
                    "arguments": json.loads(row["arguments_json"]),
                    "summary": json.loads(row["summary_json"]),
                    "created_at": row["created_at"],
                    "expires_at": row["expires_at"],
                }
            finally:
                conn.close()

    def clear(self) -> None:
        with _DB_LOCK:
            conn = self._connect()
            try:
                conn.execute("DELETE FROM pending_actions")
                conn.commit()
            finally:
                conn.close()


_PENDING_STORE = SQLitePendingActionStore()


def _validate_clean_text(value: str) -> str:
    """Từ chối ký tự điều khiển và chuỗi chỉ chứa khoảng trắng."""
    if any(ord(character) < 32 and character not in "\t\n\r" for character in value):
        raise ValueError("Dữ liệu không được chứa ký tự điều khiển.")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Dữ liệu không được chỉ chứa khoảng trắng.")
    return cleaned


class ChatRequest(BaseModel):
    """Validated request contract exposed to the frontend widget."""

    message: str = Field(..., min_length=1, max_length=4000)
    user_id: str = Field(..., min_length=1, max_length=128)
    session_id: str = Field(..., min_length=1, max_length=128)
    confirmation: Optional[bool] = None

    @field_validator("message", "user_id", "session_id")
    @classmethod
    def reject_control_characters(cls, value: str) -> str:
        return _validate_clean_text(value)


class ChatResponse(BaseModel):
    """Stable response shape for the chat widget."""

    status: str
    message: str
    requires_confirmation: bool = False
    action_summary: Optional[Dict[str, Any]] = None
    data: Optional[Any] = None
    session_id: str


class TicketAssistRequest(BaseModel):
    """Yêu cầu khởi chạy LangGraph điều tra và soạn nháp phản hồi ticket."""

    session_id: str = Field(..., min_length=1, max_length=128)
    user_id: str = Field(default="default", min_length=1, max_length=128)

    @field_validator("session_id", "user_id")
    @classmethod
    def reject_control_characters(cls, value: str) -> str:
        return _validate_clean_text(value)


class TicketConfirmRequest(BaseModel):
    """Yêu cầu phê duyệt (có thể kèm bản nháp đã chỉnh sửa) hoặc hủy phản hồi ticket (HITL)."""

    session_id: str = Field(..., min_length=1, max_length=128)
    approved: bool
    draft_reply: Optional[str] = Field(default=None, min_length=1, max_length=4000)
    user_id: str = Field(default="default", min_length=1, max_length=128)

    @field_validator("session_id", "user_id")
    @classmethod
    def reject_control_characters(cls, value: str) -> str:
        return _validate_clean_text(value)

    @field_validator("draft_reply")
    @classmethod
    def validate_optional_draft_reply(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _validate_clean_text(value)


class TicketWorkflowResponse(BaseModel):
    """Phản hồi chuẩn hóa cho workflow xử lý support ticket qua LangGraph."""

    status: str
    message: str
    requires_confirmation: bool = False
    ticket_id: int
    session_id: str
    draft_reply: Optional[str] = None
    related_context: Optional[Dict[str, Any]] = None
    data: Optional[Any] = None


class AuditLogsResponse(BaseModel):
    """Phản hồi chuẩn hóa cho endpoint chỉ đọc GET /api/audit-logs."""

    status: str = "ok"
    count: int
    items: List[Dict[str, Any]]


@dataclass(frozen=True)
class ToolSpec:
    """A tool allowed to cross the Harness Gatekeeper boundary."""

    name: str
    module: str
    http_method: str
    function: Callable[..., Any]
    write: bool = False
    adapter_attr: Optional[str] = None


# Only these wrappers are reachable through the Harness Gatekeeper.  An LLM
# cannot select an arbitrary Python callable, endpoint, HTTP method, or module.
TOOL_REGISTRY: Dict[str, ToolSpec] = {
    "get_stock": ToolSpec(
        "get_stock", "products", "GET", dolibarr_tools.get_stock, adapter_attr="get_stock"
    ),
    "list_orders": ToolSpec(
        "list_orders", "orders", "GET", dolibarr_tools.list_orders, adapter_attr="list_orders"
    ),
    "list_invoices": ToolSpec(
        "list_invoices", "invoices", "GET", dolibarr_tools.list_invoices, adapter_attr="list_invoices"
    ),
    "get_sales_summary": ToolSpec(
        "get_sales_summary",
        "invoices",
        "GET",
        dolibarr_tools.get_sales_summary,
        adapter_attr="get_sales_summary",
    ),
    "get_tickets": ToolSpec(
        "get_tickets", "tickets", "GET", dolibarr_tools.get_tickets, adapter_attr="get_tickets"
    ),
    "get_ticket_by_id": ToolSpec(
        "get_ticket_by_id",
        "tickets",
        "GET",
        dolibarr_tools.get_ticket_by_id,
        adapter_attr="get_ticket_by_id",
    ),
    "reply_ticket": ToolSpec(
        "reply_ticket",
        "tickets",
        "POST",
        dolibarr_tools.reply_ticket,
        write=True,
        adapter_attr="reply_ticket",
    ),
}


def _action_key(user_id: str, session_id: str) -> str:
    return f"{user_id}:{session_id}"


def _summary(
    spec: ToolSpec, arguments: Mapping[str, Any], summary_text: str = ""
) -> Dict[str, Any]:
    return {
        "tool": spec.name,
        "module": spec.module,
        "http_method": spec.http_method,
        "arguments": dict(arguments),
        "description": summary_text or f"Thực hiện {spec.name} trên module {spec.module}.",
        "warning": "Thao tác ghi dữ liệu sẽ được gửi đến Dolibarr sau khi người dùng xác nhận.",
    }


def _safe_arguments(spec: ToolSpec, arguments: Mapping[str, Any]) -> Dict[str, Any]:
    """Allow only the named function parameters and reject oversized input."""
    if not isinstance(arguments, Mapping):
        raise ValueError("Tham số tool phải là dict hợp lệ.")

    parameters = inspect.signature(spec.function).parameters
    unknown = set(arguments) - set(parameters)
    if unknown:
        raise ValueError(f"Tham số không được phép: {sorted(unknown)}.")
    missing = [
        name
        for name, parameter in parameters.items()
        if parameter.default is inspect.Parameter.empty
        and parameter.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        and name not in arguments
    ]
    if missing:
        raise ValueError(f"Thiếu tham số bắt buộc: {missing}.")
    if any(isinstance(value, str) and len(value) > 4000 for value in arguments.values()):
        raise ValueError("Tham số văn bản vượt quá giới hạn.")
    return dict(arguments)


async def execute_tool_via_harness(
    tool_name: str,
    arguments: Optional[Mapping[str, Any]] = None,
    *,
    user_id: str = "system",
    session_id: str = "default",
    allow_write: bool = False,
    summary: str = "",
    store_pending: bool = True,
) -> Dict[str, Any]:
    """Central async Gatekeeper cho mọi tool call từ Loop và Graph.

    Thực thi đồng bộ:
    1. Chặn cứng mọi thao tác ``DELETE`` (theo tên tool hoặc HTTP method).
    2. Kiểm tra RBAC (``TOOL_REGISTRY`` & ``ALLOWED_MODULES``).
    3. Xác thực chặt chữ ký tham số bằng ``inspect.signature``.
    4. Chặn thao tác ghi để lưu SQLite HITL (TTL 15 phút) trừ khi ``allow_write=True``.
    5. Chạy hàm đồng bộ ``dolibarr_tools`` trong ``asyncio.to_thread`` & ghi audit log JSONL.
    """
    if not isinstance(tool_name, str) or not tool_name.strip():
        return {
            "status": "error",
            "http_status": 422,
            "error": "Tên tool không hợp lệ.",
        }

    normalized_name = tool_name.strip()
    spec = TOOL_REGISTRY.get(normalized_name)

    # Hard block DELETE (theo cả HTTP method lẫn ý định tên tool)
    if normalized_name.lower().startswith("delete") or (
        spec is not None and spec.http_method.upper() in DESTRUCTIVE_METHODS
    ):
        record_audit_event(
            user_id=user_id,
            session_id=session_id,
            tool=normalized_name,
            action_type="destructive",
            decision="blocked_rbac",
            summary="Chặn cứng thao tác DELETE tại Harness Gatekeeper.",
        )
        return {
            "status": "blocked",
            "blocked": True,
            "http_status": 403,
            "error": "Mọi thao tác DELETE đều bị Harness Gatekeeper cấm.",
        }

    if spec is None or spec.module not in ALLOWED_MODULES:
        record_audit_event(
            user_id=user_id,
            session_id=session_id,
            tool=normalized_name,
            action_type="unknown",
            decision="blocked_rbac",
            summary=f"Tool '{normalized_name}' hoặc module không nằm trong RBAC policy.",
        )
        return {
            "status": "blocked",
            "blocked": True,
            "http_status": 403,
            "error": f"Tool '{normalized_name}' hoặc module không nằm trong RBAC policy.",
        }

    method = spec.http_method.upper()
    if method in DESTRUCTIVE_METHODS or method not in READ_METHODS | WRITE_METHODS:
        record_audit_event(
            user_id=user_id,
            session_id=session_id,
            tool=normalized_name,
            action_type="destructive" if method in DESTRUCTIVE_METHODS else "unknown",
            decision="blocked_rbac",
            summary=f"Phương thức HTTP {method} bị Harness chặn.",
        )
        return {
            "status": "blocked",
            "blocked": True,
            "http_status": 403,
            "error": "Thao tác bị Harness chặn vì phương thức HTTP không an toàn.",
        }
    if spec.write and method not in WRITE_METHODS:
        record_audit_event(
            user_id=user_id,
            session_id=session_id,
            tool=normalized_name,
            action_type="write",
            decision="blocked_rbac",
            summary="Tool ghi dữ liệu có phương thức HTTP không hợp lệ.",
        )
        return {
            "status": "blocked",
            "blocked": True,
            "http_status": 403,
            "error": "Tool ghi dữ liệu có phương thức không hợp lệ.",
        }

    raw_args = {} if arguments is None else arguments
    try:
        safe_args = _safe_arguments(spec, raw_args)
    except ValueError as exc:
        return {
            "status": "error",
            "http_status": 422,
            "error": str(exc),
        }

    action_type = "write" if spec.write else "read"

    # HITL interception cho mọi thao tác ghi khi chưa có phê duyệt tường minh
    if spec.write and not allow_write:
        action_summary = _summary(spec, safe_args, summary)
        if store_pending:
            _PENDING_STORE.put(
                _action_key(user_id, session_id),
                user_id=user_id,
                session_id=session_id,
                tool=spec.name,
                arguments=safe_args,
                summary=action_summary,
            )
        record_audit_event(
            user_id=user_id,
            session_id=session_id,
            tool=spec.name,
            action_type="write",
            decision="pending_hitl",
            summary=action_summary["description"],
            metadata={"module": spec.module, "http_method": spec.http_method, "arguments": safe_args},
        )
        return {
            "status": "pending_confirmation",
            "requires_confirmation": True,
            "message": "Vui lòng xác nhận thao tác trước khi ghi dữ liệu vào Dolibarr.",
            "action_summary": action_summary,
            "data": None,
        }

    if not _get_technical_api_key():
        return {
            "status": "error",
            "http_status": 503,
            "error": "Chưa cấu hình DOLAPIKEY cho technical user.",
        }

    target_fn = (
        getattr(dolibarr_tools, spec.adapter_attr)
        if spec.adapter_attr
        else spec.function
    )
    try:
        result = await asyncio.to_thread(target_fn, **safe_args)
    except ValueError as exc:
        return {
            "status": "error",
            "http_status": 422,
            "error": str(exc),
        }
    except Exception:  # noqa: BLE001
        logger.exception("Tool execution failed via Gatekeeper: %s", spec.name)
        return {
            "status": "error",
            "http_status": 502,
            "error": "Không thể thực thi tool an toàn.",
        }

    record_audit_event(
        user_id=user_id,
        session_id=session_id,
        tool=spec.name,
        action_type=action_type,
        decision="executed",
        summary=f"Thực thi thành công tool {spec.name} ({spec.http_method} /{spec.module}).",
        metadata={"module": spec.module, "http_method": spec.http_method, "arguments": safe_args},
    )
    return {"status": "ok", "data": result}


class ReActAgentLoop:
    """Adapter nối agent_loop.process_chat_message vào Harness Gatekeeper."""

    async def run(
        self,
        message: str,
        user_id: str,
        session_id: str,
        tool_executor: agent_loop.ToolExecutor,
    ) -> Dict[str, Any]:
        return await agent_loop.process_chat_message(
            user_message=message,
            tool_executor=tool_executor,
            user_id=user_id,
            session_id=session_id,
        )


_agent_loop: Any = ReActAgentLoop()
_ticket_graph: Any = agent_graph.ticket_graph


async def _default_graph_gatekeeper(
    tool_name: str,
    arguments: Mapping[str, Any],
    allow_write: bool = False,
) -> Dict[str, Any]:
    return await execute_tool_via_harness(
        tool_name,
        arguments,
        user_id="ticket_graph",
        session_id="default",
        allow_write=allow_write,
        store_pending=False,
    )


# Gắn Harness Gatekeeper làm executor mặc định cho LangGraph workflow
agent_graph.set_tool_executor(_default_graph_gatekeeper)


def set_agent_loop(custom_loop: Any) -> None:
    """Tiêm Agent Loop tùy biến (hỗ trợ cả giao diện run() mới lẫn plan() cho test DI)."""
    if not callable(getattr(custom_loop, "run", None)) and not callable(
        getattr(custom_loop, "plan", None)
    ):
        raise TypeError("Agent Loop phải cung cấp phương thức run() hoặc plan().")
    global _agent_loop
    _agent_loop = custom_loop


def set_ticket_graph(custom_graph: Any) -> None:
    """Tiêm LangGraph workflow tùy biến (phục vụ kiểm thử / DI)."""
    global _ticket_graph
    _ticket_graph = custom_graph


app = FastAPI(title=API_TITLE, version=API_VERSION)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:18080",
        "http://127.0.0.1:18080",
        "http://localhost:8080",
        "http://127.0.0.1:8080",
        "http://localhost:8001",
        "http://127.0.0.1:8001",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Đảm bảo mọi lỗi hệ thống ngoài dự kiến luôn trả về JSON thay vì plain-text 500."""
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={
            "status": "error",
            "detail": f"Lỗi hệ thống nội bộ ({type(exc).__name__}). Vui lòng kiểm tra log server.",
        },
    )


@app.get("/", include_in_schema=False)
@app.get("/demo", include_in_schema=False)
async def serve_demo_ui() -> FileResponse:
    """Phục vụ giao diện Demo UI gọn nhẹ tại GET / và GET /demo."""
    if not DEMO_INDEX_FILE.exists():
        raise HTTPException(status_code=404, detail="Không tìm thấy giao diện demo static/index.html.")
    return FileResponse(DEMO_INDEX_FILE, media_type="text/html; charset=utf-8")


@app.get("/health")
async def health() -> Dict[str, Any]:
    """Kiểm tra trạng thái hoạt động của dịch vụ Harness."""
    return {
        "status": "ok",
        "service": API_TITLE,
        "version": API_VERSION,
        "dolibarr_api_key_configured": bool(_get_technical_api_key()),
    }


@app.get("/api/audit-logs", response_model=AuditLogsResponse)
async def get_audit_logs(
    limit: int = Query(default=20, ge=1, le=200),
) -> AuditLogsResponse:
    """Endpoint chỉ đọc trả về các bản ghi audit gần nhất (mới nhất đứng đầu)."""
    items = read_audit_logs(limit=limit)
    return AuditLogsResponse(status="ok", count=len(items), items=items)


async def _handle_legacy_plan(
    plan: Mapping[str, Any], request: ChatRequest
) -> ChatResponse:
    """Hỗ trợ các test/adapter cũ trả về dict kế hoạch {tool, arguments, summary}."""
    if "tool" in plan and plan["tool"] is None:
        reply = str(plan.get("reply") or plan.get("summary") or "").strip()
        return ChatResponse(
            status="success",
            message=reply or DEFAULT_CONVERSATIONAL_REPLY,
            session_id=request.session_id,
        )

    tool_name = plan.get("tool")
    arguments = plan.get("arguments", {})
    if not isinstance(tool_name, str) or not isinstance(arguments, Mapping):
        raise HTTPException(status_code=422, detail="Agent Loop trả về kế hoạch không hợp lệ.")

    outcome = await execute_tool_via_harness(
        tool_name,
        arguments,
        user_id=request.user_id,
        session_id=request.session_id,
        allow_write=False,
        summary=str(plan.get("summary") or ""),
        store_pending=True,
    )
    if outcome.get("status") == "blocked":
        raise HTTPException(
            status_code=int(outcome.get("http_status", 403)),
            detail=str(outcome.get("error") or "Thao tác bị Harness chặn."),
        )
    if outcome.get("status") == "pending_confirmation":
        return ChatResponse(
            status="pending_confirmation",
            message=str(outcome.get("message") or "Vui lòng xác nhận thao tác."),
            requires_confirmation=True,
            action_summary=outcome.get("action_summary"),
            session_id=request.session_id,
        )
    if outcome.get("status") != "ok":
        raise HTTPException(
            status_code=int(outcome.get("http_status", 502)),
            detail=str(outcome.get("error") or "Không thể thực thi tool an toàn."),
        )
    return ChatResponse(
        status="success",
        message="Đã hoàn tất tra cứu.",
        data=outcome.get("data"),
        session_id=request.session_id,
    )


@app.post("/api/chat", response_model=ChatResponse)
async def chat(request: ChatRequest) -> ChatResponse:
    """Process one chat turn through Agent Loop + Harness Gatekeeper with SQLite HITL."""
    if not _get_technical_api_key():
        raise HTTPException(status_code=503, detail="Chưa cấu hình DOLAPIKEY cho technical user.")

    key = _action_key(request.user_id, request.session_id)
    pending = _PENDING_STORE.get(key)

    if request.confirmation is not None and pending is None:
        raise HTTPException(status_code=409, detail="Không có thao tác nào đang chờ xác nhận hoặc đã hết hạn.")

    if pending is not None:
        _PENDING_STORE.pop(key)
        if request.confirmation is not True:
            record_audit_event(
                user_id=request.user_id,
                session_id=request.session_id,
                tool=pending["tool"],
                action_type="write",
                decision="cancelled",
                summary=f"Người dùng đã hủy thao tác ghi {pending['tool']}.",
                metadata={"arguments": pending["arguments"]},
            )
            return ChatResponse(
                status="cancelled",
                message="Thao tác đã bị hủy, chưa có request ghi nào được gửi đến Dolibarr.",
                session_id=request.session_id,
            )

        record_audit_event(
            user_id=request.user_id,
            session_id=request.session_id,
            tool=pending["tool"],
            action_type="write",
            decision="approved",
            summary=f"Người dùng đã phê duyệt HITL cho thao tác ghi {pending['tool']}.",
            metadata={"arguments": pending["arguments"]},
        )
        outcome = await execute_tool_via_harness(
            pending["tool"],
            pending["arguments"],
            user_id=request.user_id,
            session_id=request.session_id,
            allow_write=True,
            store_pending=False,
        )
        if outcome.get("status") != "ok":
            raise HTTPException(
                status_code=int(outcome.get("http_status", 502)),
                detail=str(outcome.get("error") or "Không thể thực thi thao tác ghi an toàn."),
            )
        return ChatResponse(
            status="success",
            message="Thao tác đã được xác nhận và thực thi thành công.",
            data=outcome.get("data"),
            session_id=request.session_id,
        )

    # Định tuyến qua ReActAgentLoop (mặc định) + Harness Gatekeeper callback
    if callable(getattr(_agent_loop, "run", None)):

        async def _chat_gatekeeper(
            tool_name: str, arguments: Mapping[str, Any]
        ) -> Dict[str, Any]:
            return await execute_tool_via_harness(
                tool_name,
                arguments,
                user_id=request.user_id,
                session_id=request.session_id,
                allow_write=False,
                store_pending=True,
            )

        try:
            result = _agent_loop.run(
                request.message,
                request.user_id,
                request.session_id,
                _chat_gatekeeper,
            )
            if inspect.isawaitable(result):
                result = await result
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception("Agent Loop execution failed on /api/chat")
            raise HTTPException(
                status_code=502,
                detail=f"Lỗi khi xử lý AI Agent Loop ({type(exc).__name__}): {exc}",
            ) from exc

        if not isinstance(result, Mapping):
            raise HTTPException(status_code=502, detail="Agent Loop trả về kết quả không hợp lệ.")

        status = str(result.get("status", "success"))
        if status == "blocked":
            raise HTTPException(
                status_code=int(result.get("http_status", 403)),
                detail=str(result.get("message") or "Thao tác bị Harness Gatekeeper chặn."),
            )
        if status == "error" and result.get("http_status"):
            raise HTTPException(
                status_code=int(result["http_status"]),
                detail=str(result.get("message") or "Lỗi khi gọi mô hình AI."),
            )
        if status == "pending_confirmation" or result.get("requires_confirmation") is True:
            return ChatResponse(
                status="pending_confirmation",
                message=str(
                    result.get("message")
                    or "Vui lòng xác nhận thao tác trước khi ghi dữ liệu vào Dolibarr."
                ),
                requires_confirmation=True,
                action_summary=result.get("action_summary"),
                session_id=request.session_id,
            )
        return ChatResponse(
            status=status,
            message=str(result.get("message") or DEFAULT_CONVERSATIONAL_REPLY),
            requires_confirmation=False,
            data=result.get("data"),
            session_id=request.session_id,
        )

    # Nhánh tương thích cho custom loop theo giao diện plan()
    try:
        plan = _agent_loop.plan(request.message, request.user_id, request.session_id)
        if inspect.isawaitable(plan):
            plan = await plan
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("Legacy Agent Loop plan() failed on /api/chat")
        raise HTTPException(
            status_code=502,
            detail=f"Lỗi khi lập kế hoạch Agent Loop ({type(exc).__name__}): {exc}",
        ) from exc

    if not isinstance(plan, Mapping):
        raise HTTPException(status_code=502, detail="Agent Loop không trả về kế hoạch hợp lệ.")
    return await _handle_legacy_plan(plan, request)


@app.post("/api/tickets/{ticket_id}/assist", response_model=TicketWorkflowResponse)
async def assist_ticket(
    request: TicketAssistRequest,
    ticket_id: int = FastAPIPath(..., gt=0),
) -> TicketWorkflowResponse:
    """Chạy LangGraph điều tra & soạn nháp ticket, dừng tại interrupt_before=['human_approval']."""
    if not _get_technical_api_key():
        raise HTTPException(status_code=503, detail="Chưa cấu hình DOLAPIKEY cho technical user.")

    async def _assist_gatekeeper(
        tool_name: str, arguments: Mapping[str, Any], allow_write: bool = False
    ) -> Dict[str, Any]:
        # Trong pha assist tuyệt đối không cho phép thực thi write tool
        del allow_write
        return await execute_tool_via_harness(
            tool_name,
            arguments,
            user_id=request.user_id,
            session_id=request.session_id,
            allow_write=False,
            store_pending=False,
        )

    config = {
        "configurable": {
            "thread_id": request.session_id,
            "tool_executor": _assist_gatekeeper,
        }
    }
    initial_state: agent_graph.AgentState = {
        "ticket_id": ticket_id,
        "ticket_content": "",
        "related_context": {},
        "draft_reply": "",
        "user_approved": False,
    }

    try:
        await _ticket_graph.ainvoke(initial_state, config=config)
        snapshot = await _ticket_graph.aget_state(config)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Ticket assist graph failed for ticket_id=%s", ticket_id)
        raise HTTPException(
            status_code=502,
            detail=f"Không thể chạy workflow hỗ trợ ticket: {exc}",
        ) from exc

    values = dict(snapshot.values or {})
    next_nodes = tuple(snapshot.next or ())
    if "human_approval" not in next_nodes:
        raise HTTPException(
            status_code=502,
            detail="Workflow không dừng đúng điểm kiểm soát human_approval.",
        )

    draft_reply = str(values.get("draft_reply") or "")
    record_audit_event(
        user_id=request.user_id,
        session_id=request.session_id,
        tool="reply_ticket",
        action_type="write",
        decision="pending_hitl",
        summary=f"LangGraph đã soạn bản nháp cho ticket #{ticket_id} và tạm dừng chờ HITL.",
        metadata={"ticket_id": ticket_id},
    )
    return TicketWorkflowResponse(
        status="pending_confirmation",
        message="Đã soạn bản nháp phản hồi ticket. Vui lòng xác nhận trước khi gửi lên Dolibarr.",
        requires_confirmation=True,
        ticket_id=ticket_id,
        session_id=request.session_id,
        draft_reply=draft_reply,
        related_context=values.get("related_context"),
    )


@app.post("/api/tickets/{ticket_id}/confirm", response_model=TicketWorkflowResponse)
async def confirm_ticket_reply(
    request: TicketConfirmRequest,
    ticket_id: int = FastAPIPath(..., gt=0),
) -> TicketWorkflowResponse:
    """Phê duyệt hoặc hủy bản nháp ticket đang tạm dừng tại human_approval (HITL)."""
    if not _get_technical_api_key():
        raise HTTPException(status_code=503, detail="Chưa cấu hình DOLAPIKEY cho technical user.")

    base_config = {"configurable": {"thread_id": request.session_id}}
    snapshot = await _ticket_graph.aget_state(base_config)
    values = dict(snapshot.values or {}) if snapshot is not None else {}
    next_nodes = tuple(snapshot.next or ()) if snapshot is not None else ()

    if "human_approval" not in next_nodes or values.get("ticket_id") != ticket_id:
        raise HTTPException(
            status_code=409,
            detail="Không có bản nháp ticket nào đang chờ phê duyệt cho phiên này.",
        )

    if request.approved is False:
        async def _cancel_gatekeeper(
            tool_name: str, arguments: Mapping[str, Any], allow_write: bool = False
        ) -> Dict[str, Any]:
            del allow_write
            return await execute_tool_via_harness(
                tool_name,
                arguments,
                user_id=request.user_id,
                session_id=request.session_id,
                allow_write=False,
                store_pending=False,
            )

        cancel_config = {
            "configurable": {
                "thread_id": request.session_id,
                "tool_executor": _cancel_gatekeeper,
            }
        }
        await _ticket_graph.aupdate_state(cancel_config, {"user_approved": False})
        await _ticket_graph.ainvoke(None, config=cancel_config)
        record_audit_event(
            user_id=request.user_id,
            session_id=request.session_id,
            tool="reply_ticket",
            action_type="write",
            decision="cancelled",
            summary=f"Người dùng đã từ chối gửi phản hồi cho ticket #{ticket_id}.",
            metadata={"ticket_id": ticket_id},
        )
        return TicketWorkflowResponse(
            status="cancelled",
            message="Đã hủy phản hồi ticket, chưa có thao tác ghi nào được gửi đến Dolibarr.",
            requires_confirmation=False,
            ticket_id=ticket_id,
            session_id=request.session_id,
            draft_reply=str(values.get("draft_reply") or ""),
            related_context=values.get("related_context"),
        )

    original_draft = str(values.get("draft_reply") or "").strip()
    final_draft = request.draft_reply if request.draft_reply is not None else original_draft
    if not final_draft:
        raise HTTPException(status_code=422, detail="Nội dung phản hồi không được để trống.")

    was_edited = request.draft_reply is not None and request.draft_reply != original_draft
    state_update: Dict[str, Any] = {"user_approved": True}
    if request.draft_reply is not None:
        state_update["draft_reply"] = request.draft_reply

    record_audit_event(
        user_id=request.user_id,
        session_id=request.session_id,
        tool="reply_ticket",
        action_type="write",
        decision="approved",
        summary=f"Người dùng đã phê duyệt gửi phản hồi cho ticket #{ticket_id}.",
        metadata={"ticket_id": ticket_id, "edited": was_edited},
    )

    async def _approved_gatekeeper(
        tool_name: str, arguments: Mapping[str, Any], allow_write: bool = False
    ) -> Dict[str, Any]:
        # Chỉ cho phép ghi đúng tool reply_ticket sau khi đã xác nhận approved=True
        can_write = bool(allow_write and tool_name == "reply_ticket")
        return await execute_tool_via_harness(
            tool_name,
            arguments,
            user_id=request.user_id,
            session_id=request.session_id,
            allow_write=can_write,
            store_pending=False,
        )

    approve_config = {
        "configurable": {
            "thread_id": request.session_id,
            "tool_executor": _approved_gatekeeper,
        }
    }
    try:
        await _ticket_graph.aupdate_state(approve_config, state_update)
        final_state = await _ticket_graph.ainvoke(None, config=approve_config)
    except Exception as exc:  # noqa: BLE001
        logger.exception("Ticket confirm graph failed for ticket_id=%s", ticket_id)
        raise HTTPException(
            status_code=502,
            detail=f"Không thể hoàn tất gửi phản hồi ticket: {exc}",
        ) from exc

    related = dict(final_state.get("related_context") or {})
    if related.get("reply_status") and related.get("reply_status") != "ok":
        raise HTTPException(
            status_code=502,
            detail=str(related.get("error") or "Không thể gửi phản hồi ticket lên Dolibarr."),
        )

    return TicketWorkflowResponse(
        status="success",
        message="Đã phê duyệt và gửi phản hồi ticket thành công qua Harness Gatekeeper.",
        requires_confirmation=False,
        ticket_id=ticket_id,
        session_id=request.session_id,
        draft_reply=str(final_state.get("draft_reply") or ""),
        related_context=related,
        data=related.get("reply_result"),
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
