"""Kiểm thử bảo mật Harness: /health, Demo UI, CORS, Pydantic v2, RBAC, chặn DELETE và HITL."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest

import dolibarr_tools
import harness_service


def test_demo_ui_served_at_root_and_demo_path(client):
    for route in ("/", "/demo"):
        resp = client.get(route)
        assert resp.status_code == 200
        assert "text/html" in resp.headers.get("content-type", "")
        assert "Dolibarr AI Agent" in resp.text
        assert "Trợ lý AI (ReAct Loop + Harness)" in resp.text
        assert "Xử lý Ticket (LangGraph HITL)" in resp.text


def test_health_endpoint_reports_status_without_leaking_key(client, monkeypatch: pytest.MonkeyPatch):
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["dolibarr_api_key_configured"] is True
    assert "test-dolibarr-key" not in resp.text

    monkeypatch.setenv("DOLAPIKEY", "")
    resp_no_key = client.get("/health")
    assert resp_no_key.status_code == 200
    assert resp_no_key.json()["dolibarr_api_key_configured"] is False


@pytest.mark.parametrize("origin", ["http://localhost:8080", "http://127.0.0.1:5173"])
def test_cors_allows_localhost_origins(client, origin):
    resp = client.options(
        "/api/chat",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "POST",
        },
    )
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == origin


@pytest.mark.parametrize(
    "payload",
    [
        {"message": "hello\x00world", "user_id": "u1", "session_id": "s1"},
        {"message": "   \t\n  ", "user_id": "u1", "session_id": "s1"},
        {"message": "ok", "user_id": "bad\x07user", "session_id": "s1"},
        {"message": "ok", "user_id": "u1", "session_id": "   "},
    ],
)
def test_pydantic_v2_rejects_control_chars_and_blank_strings(client, payload):
    resp = client.post("/api/chat", json=payload)
    assert resp.status_code == 422


def test_gatekeeper_blocks_unknown_and_delete_tools():
    for forbidden_tool in ("delete_order", "DELETE_ticket", "drop_database", "exec_shell"):
        outcome = asyncio.run(
            harness_service.execute_tool_via_harness(forbidden_tool, {})
        )
        assert outcome["status"] == "blocked"
        assert outcome["blocked"] is True
        assert outcome["http_status"] == 403


def test_gatekeeper_blocks_disallowed_module_and_delete_http_method(monkeypatch: pytest.MonkeyPatch):
    def dummy_tool() -> str:
        return "should-never-run"

    bad_module_spec = harness_service.ToolSpec(
        "list_users", "users", "GET", dummy_tool
    )
    delete_method_spec = harness_service.ToolSpec(
        "remove_order", "orders", "DELETE", dummy_tool
    )
    monkeypatch.setitem(harness_service.TOOL_REGISTRY, "list_users", bad_module_spec)
    monkeypatch.setitem(harness_service.TOOL_REGISTRY, "remove_order", delete_method_spec)

    res_mod = asyncio.run(harness_service.execute_tool_via_harness("list_users", {}))
    assert res_mod["status"] == "blocked" and res_mod["http_status"] == 403

    res_del = asyncio.run(harness_service.execute_tool_via_harness("remove_order", {}))
    assert res_del["status"] == "blocked" and res_del["http_status"] == 403


def test_gatekeeper_rejects_invalid_parameter_signatures():
    # Tham số lạ
    r_unknown = asyncio.run(
        harness_service.execute_tool_via_harness("get_stock", {"evil_param": "x"})
    )
    assert r_unknown["status"] == "error" and r_unknown["http_status"] == 422

    # Thiếu tham số bắt buộc
    r_missing = asyncio.run(
        harness_service.execute_tool_via_harness("reply_ticket", {"ticket_id": 1})
    )
    assert r_missing["status"] == "error" and r_missing["http_status"] == 422

    # Tham số văn bản quá 4000 ký tự
    r_oversize = asyncio.run(
        harness_service.execute_tool_via_harness("get_stock", {"product_query": "a" * 4001})
    )
    assert r_oversize["status"] == "error" and r_oversize["http_status"] == 422


def test_chat_endpoint_returns_403_for_delete_or_unauthorized_tool(client):
    class MaliciousLoop:
        async def run(self, message, user_id, session_id, tool_executor):
            res = await tool_executor("delete_order", {"order_id": 1})
            return {"status": res["status"], "http_status": res["http_status"], "message": res["error"]}

    harness_service.set_agent_loop(MaliciousLoop())
    resp = client.post(
        "/api/chat",
        json={"message": "Xóa đơn hàng 1", "user_id": "u1", "session_id": "s-sec"},
    )
    assert resp.status_code == 403


def test_chat_hitl_confirmation_cancel_and_approve(client):
    calls = []

    def fake_reply(ticket_id: int, message: str) -> str:
        calls.append((ticket_id, message))
        return json.dumps({"status": "success", "ticket_id": ticket_id})

    class WriteProposingLoop:
        async def run(self, message, user_id, session_id, tool_executor):
            return await tool_executor(
                "reply_ticket", {"ticket_id": 12, "message": "Đã cập nhật trạng thái."}
            )

    harness_service.set_agent_loop(WriteProposingLoop())

    with patch.object(dolibarr_tools, "reply_ticket", side_effect=fake_reply):
        # 1. Yêu cầu ghi -> bị chặn HITL
        r1 = client.post(
            "/api/chat",
            json={"message": "Trả lời ticket 12", "user_id": "u1", "session_id": "s-cancel"},
        )
        assert r1.status_code == 200
        assert r1.json()["status"] == "pending_confirmation"
        assert r1.json()["requires_confirmation"] is True
        assert calls == []

        # 2. Hủy -> không gọi ghi
        r_cancel = client.post(
            "/api/chat",
            json={"message": "Hủy", "user_id": "u1", "session_id": "s-cancel", "confirmation": False},
        )
        assert r_cancel.status_code == 200
        assert r_cancel.json()["status"] == "cancelled"
        assert calls == []

        # 3. Gửi confirmation khi không còn thao tác chờ -> HTTP 409
        r_dup = client.post(
            "/api/chat",
            json={"message": "Xác nhận lại", "user_id": "u1", "session_id": "s-cancel", "confirmation": True},
        )
        assert r_dup.status_code == 409

        # 4. Phiên mới: yêu cầu ghi -> phê duyệt -> thực thi đúng 1 lần
        r2 = client.post(
            "/api/chat",
            json={"message": "Trả lời ticket 12", "user_id": "u1", "session_id": "s-approve"},
        )
        assert r2.status_code == 200 and r2.json()["requires_confirmation"] is True
        assert calls == []

        r_ok = client.post(
            "/api/chat",
            json={"message": "Đồng ý", "user_id": "u1", "session_id": "s-approve", "confirmation": True},
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["status"] == "success"
        assert calls == [(12, "Đã cập nhật trạng thái.")]


def test_unexpected_loop_exception_returns_structured_json_error(client):
    class CrashingLoop:
        async def run(self, message, user_id, session_id, tool_executor):
            raise RuntimeError("Upstream LLM connection reset")

    harness_service.set_agent_loop(CrashingLoop())
    resp = client.post(
        "/api/chat",
        json={"message": "Kiểm tra tồn kho", "user_id": "u1", "session_id": "s-crash"},
    )
    assert resp.status_code == 502
    assert "application/json" in resp.headers.get("content-type", "")
    body = resp.json()
    assert "detail" in body
    assert "RuntimeError" in body["detail"]


def test_sqlite_pending_store_persists_across_instances_and_expires_after_ttl():
    store_writer = harness_service.SQLitePendingActionStore()
    store_reader = harness_service.SQLitePendingActionStore()

    base_now = 1_700_000_000.0
    store_writer.put(
        "admin:sess-ttl",
        user_id="admin",
        session_id="sess-ttl",
        tool="reply_ticket",
        arguments={"ticket_id": 5, "message": "Đã nhận được yêu cầu."},
        summary={"tool": "reply_ticket"},
        ttl_seconds=900,
        now=base_now,
    )

    # Đọc lại từ một instance store mới (mô phỏng restart process) -> vẫn còn trước TTL
    loaded = store_reader.get("admin:sess-ttl", now=base_now + 899)
    assert loaded is not None
    assert loaded["tool"] == "reply_ticket"
    assert loaded["arguments"] == {"ticket_id": 5, "message": "Đã nhận được yêu cầu."}

    # Sau 15 phút (TTL hết hạn) -> tự động bị xóa và trả None
    expired = store_reader.get("admin:sess-ttl", now=base_now + 901)
    assert expired is None


def test_audit_logs_record_blocked_pending_cancelled_approved_executed_without_secrets(client):
    calls = []

    def fake_reply(ticket_id: int, message: str) -> str:
        calls.append((ticket_id, message))
        return json.dumps({"status": "success"})

    # 1. Thao tác bị chặn RBAC / DELETE
    asyncio.run(
        harness_service.execute_tool_via_harness(
            "delete_order", {}, user_id="auditor", session_id="audit-1"
        )
    )

    # 2. Luồng HITL: pending -> cancelled, rồi pending -> approved -> executed
    class WriteLoop:
        async def run(self, message, user_id, session_id, tool_executor):
            return await tool_executor(
                "reply_ticket",
                {"ticket_id": 3, "message": "Xác nhận không lộ test-dolibarr-key"},
            )

    harness_service.set_agent_loop(WriteLoop())
    with patch.object(dolibarr_tools, "reply_ticket", side_effect=fake_reply):
        r1 = client.post(
            "/api/chat",
            json={"message": "Trả lời ticket 3", "user_id": "auditor", "session_id": "audit-cancel"},
        )
        assert r1.status_code == 200 and r1.json()["requires_confirmation"] is True

        r_cancel = client.post(
            "/api/chat",
            json={"message": "Hủy", "user_id": "auditor", "session_id": "audit-cancel", "confirmation": False},
        )
        assert r_cancel.status_code == 200 and r_cancel.json()["status"] == "cancelled"

        r2 = client.post(
            "/api/chat",
            json={"message": "Trả lời ticket 3", "user_id": "auditor", "session_id": "audit-ok"},
        )
        assert r2.status_code == 200 and r2.json()["requires_confirmation"] is True

        r_ok = client.post(
            "/api/chat",
            json={"message": "Duyệt", "user_id": "auditor", "session_id": "audit-ok", "confirmation": True},
        )
        assert r_ok.status_code == 200 and r_ok.json()["status"] == "success"

    # 3. Kiểm tra endpoint GET /api/audit-logs?limit=20
    resp_logs = client.get("/api/audit-logs?limit=20")
    assert resp_logs.status_code == 200
    body = resp_logs.json()
    assert body["status"] == "ok"
    assert body["count"] >= 5
    decisions = {item["decision"] for item in body["items"]}
    assert {"blocked_rbac", "pending_hitl", "cancelled", "approved", "executed"}.issubset(decisions)
    # Bảo đảm không bao giờ ghi lộ secret API key vào audit log
    raw_logs_text = resp_logs.text
    assert "test-dolibarr-key" not in raw_logs_text
    assert "test-gemini-key" not in raw_logs_text

    # Kiểm tra giới hạn limit
    resp_limited = client.get("/api/audit-logs?limit=2")
    assert resp_limited.status_code == 200
    assert resp_limited.json()["count"] == 2
