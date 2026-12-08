"""Unit tests cho dolibarr_tools.py (validation, xử lý lỗi HTTP/timeout, báo cáo doanh số)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
import requests

import dolibarr_tools


@pytest.mark.parametrize("bad_id", [0, -1, -99, True, False, "1", "1/../users", 1.5, None])
def test_get_ticket_by_id_rejects_invalid_ticket_id(bad_id):
    with patch("dolibarr_tools.requests.get") as mock_get:
        with pytest.raises(ValueError, match="ticket_id"):
            dolibarr_tools.get_ticket_by_id(bad_id)
        mock_get.assert_not_called()


@pytest.mark.parametrize("bad_id", [0, -5, True, False, "7", "7/../admin", 2.3, None])
def test_reply_ticket_rejects_invalid_ticket_id(bad_id):
    with patch("dolibarr_tools.requests.get") as mock_get, \
         patch("dolibarr_tools.requests.post") as mock_post:
        with pytest.raises(ValueError, match="ticket_id"):
            dolibarr_tools.reply_ticket(bad_id, "Xin chào quý khách")
        mock_get.assert_not_called()
        mock_post.assert_not_called()


@pytest.mark.parametrize("bad_message", ["", "   ", None, 123])
def test_reply_ticket_rejects_empty_or_non_string_message(bad_message):
    with patch("dolibarr_tools.requests.get") as mock_get, \
         patch("dolibarr_tools.requests.post") as mock_post:
        with pytest.raises(ValueError, match="message"):
            dolibarr_tools.reply_ticket(5, bad_message)
        mock_get.assert_not_called()
        mock_post.assert_not_called()


@pytest.mark.parametrize("bad_limit", [0, -2, True, False, 101, "10"])
def test_list_tools_reject_invalid_limit(bad_limit):
    with pytest.raises(ValueError, match="limit"):
        dolibarr_tools.get_sales_summary(limit=bad_limit)


def test_missing_api_key_returns_structured_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DOLAPIKEY", "")
    with patch("dolibarr_tools.requests.get") as mock_get:
        result = json.loads(dolibarr_tools.get_ticket_by_id(1))
        assert "error" in result
        assert "DOLAPIKEY" in result["error"]
        mock_get.assert_not_called()


def test_timeout_error_returns_clean_json():
    with patch("dolibarr_tools.requests.get", side_effect=requests.exceptions.Timeout):
        result = json.loads(dolibarr_tools.get_ticket_by_id(3))
        assert "error" in result
        assert "Timeout" in result["error"]


def test_connection_error_returns_clean_json():
    with patch("dolibarr_tools.requests.get", side_effect=requests.exceptions.ConnectionError):
        result = json.loads(dolibarr_tools.list_orders(limit=3))
        assert "error" in result
        assert "Không thể kết nối" in result["error"]


def test_http_error_returns_status_and_body():
    mock_resp = MagicMock()
    mock_resp.status_code = 500
    mock_resp.text = "Internal Dolibarr Error"
    mock_resp.raise_for_status.side_effect = requests.exceptions.HTTPError("500 error")

    with patch("dolibarr_tools.requests.get", return_value=mock_resp):
        result = json.loads(dolibarr_tools.get_ticket_by_id(9))
        assert "error" in result
        assert "500" in result["error"]


def test_get_ticket_by_id_calls_exact_endpoint_and_normalizes():
    mock_resp = MagicMock()
    mock_resp.raise_for_status.return_value = None
    mock_resp.json.return_value = {
        "id": "42",
        "ref": "TS2612-0042",
        "track_id": "abc123",
        "subject": "Cần kiểm tra hóa đơn",
        "message": "Tôi đã chuyển khoản hôm qua.",
        "fk_statut": "1",
        "fk_soc": "15",
    }

    with patch("dolibarr_tools.requests.get", return_value=mock_resp) as mock_get:
        data = json.loads(dolibarr_tools.get_ticket_by_id(42))

    mock_get.assert_called_once()
    call_url = mock_get.call_args.args[0]
    assert call_url == "http://localhost:8080/api/index.php/tickets/42"
    assert mock_get.call_args.kwargs["headers"]["DOLAPIKEY"] == "test-dolibarr-key"
    assert data == {
        "ticket_id": "42",
        "ref": "TS2612-0042",
        "track_id": "abc123",
        "subject": "Cần kiểm tra hóa đơn",
        "message": "Tôi đã chuyển khoản hôm qua.",
        "status": "1",
        "customer_id": "15",
    }


def test_get_sales_summary_aggregates_orders_and_invoices():
    orders_payload = [
        {"id": 1, "total_ttc": "1200.50"},
        {"id": 2, "total_ttc": 800},
        {"id": 3, "total_ttc": None},
    ]
    invoices_payload = [
        {"id": 10, "total_ttc": "1000.25", "paye": "1"},
        {"id": 11, "total_ttc": "500.75", "paye": 1},
        {"id": 12, "total_ttc": "250.00", "paye": "0"},
        {"id": 13, "total_ttc": "100.00", "paye": False},
    ]

    with patch.object(dolibarr_tools, "_make_request", side_effect=[orders_payload, invoices_payload]) as mock_req:
        summary = json.loads(dolibarr_tools.get_sales_summary(limit=25))

    assert mock_req.call_count == 2
    assert summary == {
        "sample_limit": 25,
        "total_orders": 3,
        "orders_total_ttc": 2000.5,
        "total_invoices": 4,
        "total_revenue_ttc": 1851.0,
        "paid_revenue_ttc": 1501.0,
        "unpaid_revenue_ttc": 350.0,
        "paid_invoices_count": 2,
        "unpaid_invoices_count": 2,
    }


def test_get_sales_summary_propagates_upstream_error():
    with patch.object(
        dolibarr_tools,
        "_make_request",
        side_effect=[[{"id": 1, "total_ttc": "100"}], {"error": "Timeout"}],
    ):
        result = json.loads(dolibarr_tools.get_sales_summary(limit=10))
        assert "error" in result
        assert "Timeout" in result["error"]


def test_reply_ticket_fetches_track_id_and_posts_to_newmessage():
    mock_get_resp = MagicMock()
    mock_get_resp.raise_for_status.return_value = None
    mock_get_resp.json.return_value = {"id": "5", "track_id": "cgsvfsnruxjwevko"}

    mock_post_resp = MagicMock()
    mock_post_resp.raise_for_status.return_value = None
    mock_post_resp.json.return_value = 5

    with patch("dolibarr_tools.requests.get", return_value=mock_get_resp) as mock_get, \
         patch("dolibarr_tools.requests.post", return_value=mock_post_resp) as mock_post:
        result = json.loads(dolibarr_tools.reply_ticket(5, "  Đã xử lý đơn hàng.  "))

    mock_get.assert_called_once()
    assert mock_get.call_args.args[0] == "http://localhost:8080/api/index.php/tickets/5"
    mock_post.assert_called_once()
    assert mock_post.call_args.args[0] == "http://localhost:8080/api/index.php/tickets/newmessage"
    assert mock_post.call_args.kwargs["json"] == {
        "track_id": "cgsvfsnruxjwevko",
        "message": "Đã xử lý đơn hàng.",
    }
    assert result["status"] == "success"
    assert result["ticket_id"] == 5
    assert result["track_id"] == "cgsvfsnruxjwevko"
    assert result["dolibarr_result"] == 5


def test_reply_ticket_returns_error_when_track_id_missing():
    mock_get_resp = MagicMock()
    mock_get_resp.raise_for_status.return_value = None
    mock_get_resp.json.return_value = {"id": "5", "ref": "TS-0005"}

    with patch("dolibarr_tools.requests.get", return_value=mock_get_resp), \
         patch("dolibarr_tools.requests.post") as mock_post:
        result = json.loads(dolibarr_tools.reply_ticket(5, "Nội dung phản hồi"))

    assert "error" in result
    assert "track_id" in result["error"]
    mock_post.assert_not_called()


def test_reply_ticket_returns_error_when_ticket_lookup_fails():
    mock_get_resp = MagicMock()
    mock_get_resp.status_code = 404
    mock_get_resp.text = "Ticket not found"
    mock_get_resp.raise_for_status.side_effect = requests.exceptions.HTTPError("404")

    with patch("dolibarr_tools.requests.get", return_value=mock_get_resp), \
         patch("dolibarr_tools.requests.post") as mock_post:
        result = json.loads(dolibarr_tools.reply_ticket(999, "Nội dung phản hồi"))

    assert "error" in result
    assert "404" in result["error"]
    mock_post.assert_not_called()
