"""The only thing this module needs from the ledger: write one confirmed expense.

The shared Firefly client (``headless_et.firefly``) should implement this protocol,
or be wrapped by a tiny adapter. Until then ``FireflyHttpLedger`` talks to the
Firefly III API directly so the flow works end to end.
"""

from __future__ import annotations

from typing import Protocol

import httpx

from headless_et.telegram.models import ExpenseDraft


class LedgerWriter(Protocol):
    async def create_expense(self, draft: ExpenseDraft) -> str:
        """Persist the expense and return the ledger's transaction id.

        Must be idempotent on ``draft.external_id``: if a transaction with that
        external id already exists, return its id instead of creating another.
        """
        ...


class FireflyHttpLedger:
    """Minimal Firefly III adapter. Replace with the shared client once it lands."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        source_account_id: str,
        default_destination_name: str = "Gastos varios",
    ) -> None:
        self._client = client  # base_url=FIREFLY_URL, Authorization: Bearer <token>
        self._source_account_id = source_account_id
        self._default_destination_name = default_destination_name

    async def _find_by_external_id(self, external_id: str) -> str | None:
        resp = await self._client.get(
            "/api/v1/search/transactions",
            params={"query": f'external_id_is:"{external_id}"', "limit": 1},
            headers={"Accept": "application/vnd.api+json"},
        )
        resp.raise_for_status()
        data = resp.json().get("data") or []
        return str(data[0]["id"]) if data else None

    async def create_expense(self, draft: ExpenseDraft) -> str:
        existing = await self._find_by_external_id(draft.external_id)
        if existing:
            return existing
        payload = {
            "error_if_duplicate_hash": True,
            "apply_rules": True,
            "fire_webhooks": True,
            "transactions": [
                {
                    "type": "withdrawal",
                    "date": draft.date.isoformat(),
                    "amount": str(draft.amount),
                    "currency_code": draft.currency,
                    "description": draft.description,
                    "source_id": self._source_account_id,
                    "destination_name": self._default_destination_name,
                    "external_id": draft.external_id,
                    "tags": draft.tags,
                    "notes": f"Telegram: {draft.source_text}",
                }
            ],
        }
        resp = await self._client.post(
            "/api/v1/transactions",
            json=payload,
            headers={"Accept": "application/vnd.api+json"},
        )
        resp.raise_for_status()
        return str(resp.json()["data"]["id"])
