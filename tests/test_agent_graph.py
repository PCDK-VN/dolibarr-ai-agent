"""Integration tests cho LangGraph ticket workflow qua /api/tickets/{id}/assist và /confirm."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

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
