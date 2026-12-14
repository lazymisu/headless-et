import json
from datetime import date
from decimal import Decimal

import anthropic
import httpx
import httpx2
import pytest
from conftest import FIXTURES, load_extraction

from headless_et.media.receipts import (
    ClaudeReceiptExtractor,
    ReceiptExtractionError,
    ReceiptRejected,
    check_receipt,
    parse_amount,
)

TODAY = date(2026, 12, 13)


def check(ex, **kw):
    return check_receipt(ex, today=TODAY, default_currency="PEN", **kw)


def test_consistent_receipt_has_no_warnings():
    r = check(load_extraction("receipt_tambo.json"))
    assert r.amount == Decimal("23.60")
    assert (r.currency, r.date, r.merchant) == ("PEN", date(2026, 12, 12), "Tambo+ Miraflores")
    assert len(r.items) == 3
    assert r.warnings == []


def test_misread_total_is_flagged_not_fixed():
    r = check(load_extraction("receipt_misread_total.json"))
    # We keep what was read and tell the user; we never "correct" the number ourselves.
    assert r.amount == Decimal("86.00")
    joined = " ".join(r.warnings)
    assert "no cuadran" in joined and "68.00" in joined
    assert "suma de los ítems" not in joined  # items match the subtotal: only the total is off
    assert "con dificultad" in joined


def test_not_a_receipt_is_rejected():
    with pytest.raises(ReceiptRejected, match="recibo"):
        check(load_extraction("not_a_receipt.json"))


@pytest.mark.parametrize("total", [None, "0", "1,234.50", "doce", "12.345", "-5"])
def test_unusable_total_is_rejected(total):
    ex = load_extraction("receipt_tambo.json").model_copy(update={"total": total})
    with pytest.raises(ReceiptRejected, match="total"):
        check(ex)


def test_missing_date_and_currency_fall_back_with_warnings():
    ex = load_extraction("receipt_tambo.json").model_copy(
        update={"date": None, "currency": "S/", "items": []}
    )
    r = check(ex)
    assert r.date == TODAY and r.currency == "PEN"
    assert any("fecha" in w for w in r.warnings)
    assert any("moneda" in w for w in r.warnings)


def test_future_date_uses_today_and_old_date_is_flagged():
    base = load_extraction("receipt_tambo.json")
    future = check(base.model_copy(update={"date": "2027-01-05"}))
    assert future.date == TODAY and any("futuro" in w for w in future.warnings)
    old = check(base.model_copy(update={"date": "2024-03-01"}))
    assert old.date == date(2024, 3, 1) and any("más de un año" in w for w in old.warnings)


def test_items_summing_to_total_with_tax_included_are_fine():
    ex = load_extraction("receipt_tambo.json").model_copy(update={"subtotal": None, "tax": None})
    assert check(ex).warnings == []


def test_parse_amount_is_strict():
    assert parse_amount("12") == Decimal(12)
    assert parse_amount(" 12.5 ") == Decimal("12.5")
    assert parse_amount("12,50") is None
    assert parse_amount("S/ 12") is None


# ------------------------------------------------------------------ Claude API call


def _api_response(payload: dict, stop_reason: str = "end_turn") -> dict:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-opus-5-5",
        "content": [{"type": "text", "text": json.dumps(payload)}],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 1500, "output_tokens": 200},
    }


def _client(handler) -> anthropic.AsyncAnthropic:
    return anthropic.AsyncAnthropic(
        api_key="test-key",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )


@pytest.mark.anyio
async def test_claude_extractor_sends_image_and_schema():
    seen = {}
    payload = json.loads((FIXTURES / "receipt_tambo.json").read_text())

    def handler(request: httpx2.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        seen["beta"] = request.headers.get("anthropic-beta", "")
        return httpx2.Response(200, json=_api_response(payload))

    extractor = ClaudeReceiptExtractor(_client(handler))
    ex = await extractor.extract(b"\xff\xd8fake-jpeg", "image/jpeg", hint="almuerzo")
    assert ex.merchant == "Tambo+ Miraflores" and ex.total == "23.60"

    body = seen["body"]
    assert body["model"] == "claude-opus-5-5"
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert "total" in body["output_config"]["format"]["schema"]["properties"]
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in seen["beta"]
    image, text = body["messages"][0]["content"]
    assert image["type"] == "image" and image["source"]["media_type"] == "image/jpeg"
    assert "almuerzo" in text["text"]


@pytest.mark.anyio
async def test_claude_refusal_or_bad_output_raises():
    def refusal(request):
        return httpx2.Response(
            200, json={**_api_response({}), "content": [], "stop_reason": "refusal"}
        )

    with pytest.raises(ReceiptExtractionError):
        await ClaudeReceiptExtractor(_client(refusal)).extract(b"x", "image/jpeg")

    def server_error(request):
        return httpx2.Response(500, json={"type": "error", "error": {"type": "api_error"}})

    with pytest.raises(ReceiptExtractionError):
        await ClaudeReceiptExtractor(_client(server_error)).extract(b"x", "image/jpeg")
