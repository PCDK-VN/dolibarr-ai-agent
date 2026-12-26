"""Integration tests cho LangGraph ticket workflow qua /api/tickets/{id}/assist và /confirm."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import agent_graph
import dolibarr_tools


class FakeTicketLLM:
    def __init__(self, tool_call: dict | None = None, draft_text: str = ""):
        self._tool_call = tool_call
        self._draft_text = draft_text or (
            "Chào anh/chị, hóa đơn INV-99 đã được thanh toán đầy đủ. Cảm ơn anh/chị!"
        )

    def bind_tools(self, tools):
        return self

    async def ainvoke(self, messages):
        prompt = messages[0].content
        if "Phân tích ticket" in prompt:
            calls = [self._tool_call] if self._tool_call is not None else []
            return SimpleNamespace(content="Đã kiểm tra thông tin liên quan.", tool_calls=calls)
        return SimpleNamespace(content=self._draft_text)


def test_ticket_assist_pauses_and_reject_cancels_with_zero_writes(client):
    reply_calls = []

    def fake_get_ticket(ticket_id: int) -> str:
        return json.dumps(
            {
                "ticket_id": ticket_id,
                "ref": f"TK-{ticket_id}",
                "subject": "Hỏi trạng thái hóa đơn",
                "message": "Hóa đơn INV-99 của tôi đã thanh toán chưa?",
            },
            ensure_ascii=False,
        )

    def fake_list_invoices(limit: int = 5) -> str:
        return json.dumps([{"invoice_id": 99, "ref": "INV-99", "paye": "1"}], ensure_ascii=False)

    def fake_reply(ticket_id: int, message: str) -> str:
        reply_calls.append((ticket_id, message))
        return json.dumps({"status": "success"})

    agent_graph.set_llm_factory(
        lambda: FakeTicketLLM(tool_call={"name": "list_invoices", "args": {"limit": 5}})
    )

    with patch.object(dolibarr_tools, "get_ticket_by_id", side_effect=fake_get_ticket) as mock_get, \
         patch.object(dolibarr_tools, "get_tickets") as mock_list_all, \
         patch.object(dolibarr_tools, "list_invoices", side_effect=fake_list_invoices), \
         patch.object(dolibarr_tools, "reply_ticket", side_effect=fake_reply):
        # 1. /assist dừng tại interrupt_before=["human_approval"]
        r_assist = client.post("/api/tickets/42/assist", json={"session_id": "sess-reject"})
        assert r_assist.status_code == 200
        body = r_assist.json()
        assert body["status"] == "pending_confirmation"
        assert body["requires_confirmation"] is True
        assert body["ticket_id"] == 42
        assert "INV-99" in body["draft_reply"]
        assert reply_calls == []
        mock_get.assert_called_once_with(ticket_id=42)
        mock_list_all.assert_not_called()

        # 2. /confirm với approved=False -> hủy sạch, 0 lời gọi ghi
        r_cancel = client.post(
            "/api/tickets/42/confirm",
            json={"session_id": "sess-reject", "approved": False},
        )
        assert r_cancel.status_code == 200
        assert r_cancel.json()["status"] == "cancelled"
        assert r_cancel.json()["requires_confirmation"] is False
        assert reply_calls == []

        # 3. Gọi lại /confirm trên phiên đã hủy -> HTTP 409
        r_dup = client.post(
            "/api/tickets/42/confirm",
            json={"session_id": "sess-reject", "approved": True},
        )
        assert r_dup.status_code == 409
        assert reply_calls == []


def test_ticket_assist_and_approve_executes_reply_exactly_once(client):
    reply_calls = []

    def fake_get_ticket(ticket_id: int) -> str:
        return json.dumps(
            {
                "ticket_id": ticket_id,
                "ref": f"TK-{ticket_id}",
                "subject": "Kiểm tra tồn kho",
                "message": "iPhone còn hàng không?",
            },
            ensure_ascii=False,
        )

    def fake_get_stock(product_query: str = "") -> str:
        return json.dumps([{"name": "iPhone", "stock": 10}], ensure_ascii=False)

    def fake_reply(ticket_id: int, message: str) -> str:
        reply_calls.append((ticket_id, message))
        return json.dumps(
            {"status": "success", "message": f"Đã gửi phản hồi cho ticket {ticket_id}"},
            ensure_ascii=False,
        )

    draft = "Chào anh/chị, sản phẩm iPhone hiện còn 10 máy sẵn sàng giao ngay."
    agent_graph.set_llm_factory(
        lambda: FakeTicketLLM(
            tool_call={"name": "get_stock", "args": {"product_query": "iPhone"}},
            draft_text=draft,
        )
    )

    with patch.object(dolibarr_tools, "get_ticket_by_id", side_effect=fake_get_ticket), \
         patch.object(dolibarr_tools, "get_stock", side_effect=fake_get_stock), \
         patch.object(dolibarr_tools, "reply_ticket", side_effect=fake_reply):
        r_assist = client.post("/api/tickets/7/assist", json={"session_id": "sess-ok"})
        assert r_assist.status_code == 200
        assert r_assist.json()["requires_confirmation"] is True
        assert r_assist.json()["draft_reply"] == draft
        assert reply_calls == []

        # Sai ticket_id trên cùng session_id -> HTTP 409
        r_mismatch = client.post(
            "/api/tickets/999/confirm",
            json={"session_id": "sess-ok", "approved": True},
        )
        assert r_mismatch.status_code == 409
        assert reply_calls == []

        # Đúng ticket_id và approved=True -> thực thi reply_ticket đúng 1 lần qua Gatekeeper
        r_ok = client.post(
            "/api/tickets/7/confirm",
            json={"session_id": "sess-ok", "approved": True},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["status"] == "success"
        assert body["requires_confirmation"] is False
        assert reply_calls == [(7, draft)]

        # Gọi lại /confirm sau khi đã hoàn tất -> HTTP 409
        r_again = client.post(
            "/api/tickets/7/confirm",
            json={"session_id": "sess-ok", "approved": True},
        )
        assert r_again.status_code == 409
        assert len(reply_calls) == 1


def test_investigate_node_sanitizes_malicious_llm_args_without_crashing(client):
    """LLM sinh tham số lạ (extra='forbid') bị chặn an toàn, không gọi dolibarr_tools."""
    agent_graph.set_llm_factory(
        lambda: FakeTicketLLM(
            tool_call={"name": "list_invoices", "args": {"limit": 5, "evil_injection": "drop"}},
            draft_text="Cảm ơn anh/chị đã liên hệ, chúng tôi đang kiểm tra lại thông tin.",
        )
    )

    with patch.object(
        dolibarr_tools,
        "get_ticket_by_id",
        return_value=json.dumps({"ticket_id": 15, "subject": "Test", "message": "Hi"}),
    ), patch.object(dolibarr_tools, "list_invoices") as mock_invoices:
        resp = client.post("/api/tickets/15/assist", json={"session_id": "sess-bad-args"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "pending_confirmation"
        assert "error" in body["related_context"]
        mock_invoices.assert_not_called()


def test_ticket_confirm_applies_edited_draft_reply_via_gatekeeper(client):
    """HITL state editing: chỉnh sửa bản nháp AI trước khi phê duyệt -> gửi đúng nội dung đã sửa."""
    reply_calls = []

    def fake_get_ticket(ticket_id: int) -> str:
        return json.dumps(
            {
                "ticket_id": ticket_id,
                "ref": f"TK-{ticket_id}",
                "subject": "Hỏi tồn kho",
                "message": "Sản phẩm còn hàng không?",
            },
            ensure_ascii=False,
        )

    def fake_reply(ticket_id: int, message: str) -> str:
        reply_calls.append((ticket_id, message))
        return json.dumps({"status": "success", "ticket_id": ticket_id}, ensure_ascii=False)

    ai_draft = "Bản nháp AI ban đầu: Hiện kho còn 10 sản phẩm."
    edited_draft = "Chào quý khách, kho còn 8 sản phẩm sẵn sàng giao trong hôm nay. Trân trọng!"

    agent_graph.set_llm_factory(
        lambda: FakeTicketLLM(tool_call=None, draft_text=ai_draft)
    )

    with patch.object(dolibarr_tools, "get_ticket_by_id", side_effect=fake_get_ticket), \
         patch.object(dolibarr_tools, "reply_ticket", side_effect=fake_reply):
        r_assist = client.post("/api/tickets/19/assist", json={"session_id": "sess-edit"})
        assert r_assist.status_code == 200
        assert r_assist.json()["requires_confirmation"] is True
        assert r_assist.json()["draft_reply"] == ai_draft
        assert reply_calls == []

        r_confirm = client.post(
            "/api/tickets/19/confirm",
            json={
                "session_id": "sess-edit",
                "approved": True,
                "draft_reply": f"  {edited_draft}  ",
            },
        )
        assert r_confirm.status_code == 200
        body = r_confirm.json()
        assert body["status"] == "success"
        assert body["requires_confirmation"] is False
        assert body["draft_reply"] == edited_draft
        assert reply_calls == [(19, edited_draft)]

    # Xác nhận audit log ghi nhận metadata edited=True
    r_audit = client.get("/api/audit-logs?limit=10")
    assert r_audit.status_code == 200
    approved_events = [
        item for item in r_audit.json()["items"]
        if item["decision"] == "approved" and item["session_id"] == "sess-edit"
    ]
    assert len(approved_events) == 1
    assert approved_events[0]["metadata"]["edited"] is True


@pytest.mark.parametrize("bad_draft", ["", "   \t\n  ", "Nội dung lỗi\x00chứa ký tự điều khiển"])
def test_ticket_confirm_rejects_invalid_edited_draft_with_422_and_zero_writes(client, bad_draft):
    """Từ chối draft_reply rỗng/khoảng trắng/ký tự điều khiển bằng HTTP 422 và không ghi gì."""
    reply_calls = []

    def fake_reply(ticket_id: int, message: str) -> str:
        reply_calls.append((ticket_id, message))
        return json.dumps({"status": "success"})

    agent_graph.set_llm_factory(
        lambda: FakeTicketLLM(tool_call=None, draft_text="Bản nháp AI hợp lệ.")
    )

    with patch.object(
        dolibarr_tools,
        "get_ticket_by_id",
        return_value=json.dumps({"ticket_id": 21, "subject": "Test", "message": "Hi"}),
    ), patch.object(dolibarr_tools, "reply_ticket", side_effect=fake_reply):
        r_assist = client.post("/api/tickets/21/assist", json={"session_id": "sess-invalid-draft"})
        assert r_assist.status_code == 200
        assert r_assist.json()["requires_confirmation"] is True

        r_bad = client.post(
            "/api/tickets/21/confirm",
            json={
                "session_id": "sess-invalid-draft",
                "approved": True,
                "draft_reply": bad_draft,
            },
        )
        assert r_bad.status_code == 422
        assert reply_calls == []


def test_ticket_confirm_records_real_approver_user_id_in_audit_logs(client):
    """Truyền user_id='khoa_admin' vào /confirm phải ghi đúng user_id cho cả approved, executed và cancelled."""
    reply_calls = []

    def fake_get_ticket(ticket_id: int) -> str:
        return json.dumps(
            {
                "ticket_id": ticket_id,
                "ref": f"TK-{ticket_id}",
                "subject": "Kiểm tra hóa đơn",
                "message": "Vui lòng phản hồi giúp tôi.",
            },
            ensure_ascii=False,
        )

    def fake_reply(ticket_id: int, message: str) -> str:
        reply_calls.append((ticket_id, message))
        return json.dumps({"status": "success", "ticket_id": ticket_id}, ensure_ascii=False)

    agent_graph.set_llm_factory(
        lambda: FakeTicketLLM(tool_call=None, draft_text="Cảm ơn quý khách, chúng tôi đã ghi nhận yêu cầu.")
    )

    with patch.object(dolibarr_tools, "get_ticket_by_id", side_effect=fake_get_ticket), \
         patch.object(dolibarr_tools, "reply_ticket", side_effect=fake_reply):
        # 1. Phê duyệt bởi khoa_admin -> cả approved và executed đều ghi user_id='khoa_admin'
        r_assist_ok = client.post(
            "/api/tickets/31/assist",
            json={"session_id": "sess-audit-approve", "user_id": "staff_a"},
        )
        assert r_assist_ok.status_code == 200

        r_approve = client.post(
            "/api/tickets/31/confirm",
            json={
                "session_id": "sess-audit-approve",
                "approved": True,
                "user_id": "khoa_admin",
            },
        )
        assert r_approve.status_code == 200
        assert len(reply_calls) == 1

        # 2. Từ chối bởi khoa_admin -> cancelled ghi user_id='khoa_admin' và không gọi reply_ticket
        r_assist_rej = client.post(
            "/api/tickets/32/assist",
            json={"session_id": "sess-audit-reject", "user_id": "staff_b"},
        )
        assert r_assist_rej.status_code == 200

        r_reject = client.post(
            "/api/tickets/32/confirm",
            json={
                "session_id": "sess-audit-reject",
                "approved": False,
                "user_id": "khoa_admin",
            },
        )
        assert r_reject.status_code == 200
        assert r_reject.json()["status"] == "cancelled"
        assert len(reply_calls) == 1

    r_audit = client.get("/api/audit-logs?limit=20")
    assert r_audit.status_code == 200
    items = r_audit.json()["items"]

    approved_items = [
        item for item in items
        if item["session_id"] == "sess-audit-approve"
        and item["tool"] == "reply_ticket"
        and item["decision"] == "approved"
    ]
    executed_items = [
        item for item in items
        if item["session_id"] == "sess-audit-approve"
        and item["tool"] == "reply_ticket"
        and item["decision"] == "executed"
    ]
    cancelled_items = [
        item for item in items
        if item["session_id"] == "sess-audit-reject"
        and item["tool"] == "reply_ticket"
        and item["decision"] == "cancelled"
    ]

    assert len(approved_items) == 1
    assert approved_items[0]["user_id"] == "khoa_admin"
    assert len(executed_items) == 1
    assert executed_items[0]["user_id"] == "khoa_admin"
    assert len(cancelled_items) == 1
    assert cancelled_items[0]["user_id"] == "khoa_admin"
    assert all(item["user_id"] != "ticket_confirm" for item in items)
