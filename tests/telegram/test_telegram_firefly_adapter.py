import asyncio
import json
from datetime import date
from decimal import Decimal

import httpx

from headless_et.telegram.ledger import FireflyHttpLedger
from headless_et.telegram.models import ExpenseDraft

DRAFT = ExpenseDraft(
    draft_id="d",
    chat_id=1,
    message_id=7,
    amount=Decimal("18.00"),
    currency="PEN",
    description="taxi",
    date=date(2026, 12, 12),
    source_text="taxi 18 ayer",
)


def run(existing: list):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path == "/api/v1/search/transactions":
            return httpx.Response(200, json={"data": existing})
        return httpx.Response(200, json={"data": {"id": "321"}})

    async def go():
        async with httpx.AsyncClient(
            base_url="http://ff", transport=httpx.MockTransport(handler)
        ) as c:
            return await FireflyHttpLedger(c, source_account_id="1").create_expense(
                DRAFT
            )

    return asyncio.run(go()), calls


def test_creates_withdrawal_with_evidence():
    tx_id, calls = run(existing=[])
    assert tx_id == "321"
    body = json.loads(calls[-1].content)
    tx = body["transactions"][0]
    assert (
        tx["type"] == "withdrawal"
        and tx["amount"] == "18.00"
        and tx["currency_code"] == "PEN"
    )
    assert tx["external_id"] == "telegram:1:7" and tx["tags"] == ["telegram"]
    assert tx["date"] == "2026-12-12"


def test_reuses_existing_transaction():
    tx_id, calls = run(existing=[{"id": "55"}])
    assert tx_id == "55"
    assert all(c.method == "GET" for c in calls)
