"""Async client for the Firefly III API v1.

Only the endpoints the service needs are wrapped. Every call goes through ``_request`` so errors
surface as :class:`FireflyError` subclasses instead of raw HTTP responses.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from datetime import date
from types import TracebackType
from typing import Any, Self

import httpx

from .models import (
    Account,
    AttachmentRef,
    Bill,
    Budget,
    BudgetLimit,
    Category,
    NewTransaction,
    Pagination,
    Recurrence,
    TransactionGroup,
    TransactionLinkRef,
    TransactionType,
)


class FireflyError(Exception):
    """Firefly answered with an error status."""

    def __init__(self, status_code: int, message: str, payload: Any = None) -> None:
        super().__init__(f"Firefly API error {status_code}: {message}")
        self.status_code = status_code
        self.message = message
        self.payload = payload


class FireflyConnectionError(FireflyError):
    """Firefly could not be reached, or dropped the connection, after all retries."""

    def __init__(self, message: str) -> None:
        super().__init__(0, message)


class FireflyNotFoundError(FireflyError):
    pass


class FireflyValidationError(FireflyError):
    """422 from Firefly. ``errors`` maps field names to messages."""

    @property
    def errors(self) -> dict[str, list[str]]:
        if isinstance(self.payload, dict):
            return self.payload.get("errors", {}) or {}
        return {}


class FireflyDuplicateError(FireflyValidationError):
    """Firefly rejected the write because of ``error_if_duplicate_hash``."""


_IDEMPOTENT = frozenset({"GET", "HEAD", "PUT", "DELETE"})
# Firefly behind a proxy answers these while it restarts.
_RETRY_STATUSES = frozenset({502, 503, 504})


def _can_retry(method: str, exc: httpx.TransportError) -> bool:
    """Retry any request that never reached Firefly; resend a sent one only if idempotent.

    A POST that may have reached Firefly is not resent, since it could create the transaction
    twice. The caller's next create-or-enrich finds it if it did go through.
    """
    if isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout | httpx.PoolTimeout):
        return True
    return method in _IDEMPOTENT


# Characters Firefly's search parser does not handle reliably inside a quoted value: a backslash
# is not unescaped (seen on Firefly 6.7), and a quote would end the value.
_UNSAFE_QUERY_CHARS = re.compile(r'[\\"]')


def _external_id_query(external_id: str) -> str | None:
    """Search query that finds ``external_id`` (possibly with extra hits), or None if impossible.

    Safe ids use ``external_id_is``. Otherwise search for the longest safe fragment with
    ``external_id_contains``; the caller re-checks every hit for an exact match.
    """
    if not _UNSAFE_QUERY_CHARS.search(external_id):
        return f'external_id_is:"{external_id}"'
    fragment = max(_UNSAFE_QUERY_CHARS.split(external_id), key=len)
    if not fragment:
        return None
    return f'external_id_contains:"{fragment}"'


class FireflyClient:
    """Thin typed wrapper over Firefly III's REST API.

    Pass ``transport`` (or a ready ``http_client``) to plug in a mock in tests.
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 15.0,
        max_retries: int = 3,
        retry_backoff: float = 0.5,
        transport: httpx.AsyncBaseTransport | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._owns_client = http_client is None
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff
        self._http = http_client or httpx.AsyncClient(
            base_url=base_url.rstrip("/") + "/api/v1",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.api+json",
                "Content-Type": "application/json",
            },
            timeout=timeout,
            transport=transport,
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._http.aclose()

    # ------------------------------------------------------------------ transport

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        content: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        attempt = 0
        while True:
            try:
                response = await self._http.request(
                    method, path, params=params, json=json, content=content, headers=headers
                )
            except httpx.TransportError as exc:
                if attempt >= self._max_retries or not _can_retry(method, exc):
                    raise FireflyConnectionError(str(exc) or type(exc).__name__) from exc
            else:
                retry_status = response.status_code in _RETRY_STATUSES and method in _IDEMPOTENT
                if not retry_status or attempt >= self._max_retries:
                    break
            await asyncio.sleep(self._retry_backoff * 2**attempt)
            attempt += 1
        if response.status_code >= 400:
            raise self._error_from(response)
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    @staticmethod
    def _error_from(response: httpx.Response) -> FireflyError:
        try:
            payload: Any = response.json()
        except ValueError:
            payload = response.text
        message = payload.get("message", "") if isinstance(payload, dict) else str(payload)
        status = response.status_code
        if status == 404:
            return FireflyNotFoundError(status, message or "not found", payload)
        if status == 422:
            text = f"{message} {payload.get('errors', '') if isinstance(payload, dict) else ''}"
            if "duplicate" in text.lower():
                return FireflyDuplicateError(status, message, payload)
            return FireflyValidationError(status, message, payload)
        return FireflyError(status, message, payload)

    # ------------------------------------------------------------------ transactions

    async def get_transaction(self, group_id: str) -> TransactionGroup:
        body = await self._request("GET", f"/transactions/{group_id}")
        return TransactionGroup.from_api(body["data"])

    async def create_transaction(
        self,
        tx: NewTransaction,
        *,
        group_title: str | None = None,
        error_if_duplicate_hash: bool = True,
        apply_rules: bool = True,
        fire_webhooks: bool = True,
    ) -> TransactionGroup:
        payload: dict[str, Any] = {
            "error_if_duplicate_hash": error_if_duplicate_hash,
            "apply_rules": apply_rules,
            "fire_webhooks": fire_webhooks,
            "transactions": [tx.to_split_payload()],
        }
        if group_title:
            payload["group_title"] = group_title
        body = await self._request("POST", "/transactions", json=payload)
        return TransactionGroup.from_api(body["data"])

    async def update_transaction(
        self,
        group_id: str,
        journal_id: str,
        changes: dict[str, Any],
        *,
        apply_rules: bool = False,
        fire_webhooks: bool = True,
    ) -> TransactionGroup:
        """Patch fields of one split. Fields not in ``changes`` are left untouched."""
        payload = {
            "apply_rules": apply_rules,
            "fire_webhooks": fire_webhooks,
            "transactions": [{"transaction_journal_id": journal_id, **changes}],
        }
        body = await self._request("PUT", f"/transactions/{group_id}", json=payload)
        return TransactionGroup.from_api(body["data"])

    async def delete_transaction(self, group_id: str) -> None:
        await self._request("DELETE", f"/transactions/{group_id}")

    async def list_transactions_page(
        self,
        start: date,
        end: date,
        *,
        type: TransactionType | None = None,
        page: int = 1,
        limit: int = 100,
    ) -> tuple[list[TransactionGroup], Pagination]:
        params: dict[str, Any] = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "page": page,
            "limit": limit,
        }
        if type is not None:
            params["type"] = type.value
        body = await self._request("GET", "/transactions", params=params)
        return self._parse_page(body)

    async def iter_transactions(
        self,
        start: date,
        end: date,
        *,
        type: TransactionType | None = None,
        limit: int = 100,
    ) -> AsyncIterator[TransactionGroup]:
        """All groups with a split dated in ``[start, end]`` (inclusive), across pages."""
        page = 1
        while True:
            groups, pagination = await self.list_transactions_page(
                start, end, type=type, page=page, limit=limit
            )
            for group in groups:
                yield group
            if page >= pagination.total_pages or not groups:
                return
            page += 1

    async def search_transactions(
        self, query: str, *, page: int = 1, limit: int = 100
    ) -> list[TransactionGroup]:
        """Run a Firefly search query (same syntax as the search box). One page."""
        return (await self._search_page(query, page=page, limit=limit))[0]

    async def _search_page(
        self, query: str, *, page: int, limit: int
    ) -> tuple[list[TransactionGroup], Pagination]:
        body = await self._request(
            "GET",
            "/search/transactions",
            params={"query": query, "page": page, "limit": limit},
        )
        return self._parse_page(body)

    async def find_by_external_id(self, external_id: str) -> list[TransactionGroup]:
        """Groups whose split has exactly this ``external_id``.

        Every hit is re-checked locally: ids with a backslash or quote are searched by a fragment
        (see :func:`_external_id_query`), which can return other transactions too.
        """
        query = _external_id_query(external_id)
        if query is None:
            return []
        found: list[TransactionGroup] = []
        page = 1
        while True:
            groups, pagination = await self._search_page(query, page=page, limit=100)
            found += [
                g for g in groups if any(s.external_id == external_id for s in g.transactions)
            ]
            if page >= pagination.total_pages or not groups:
                return found
            page += 1

    @staticmethod
    def _parse_page(body: dict[str, Any]) -> tuple[list[TransactionGroup], Pagination]:
        groups = [TransactionGroup.from_api(item) for item in body.get("data", [])]
        raw = body.get("meta", {}).get("pagination", {})
        return groups, Pagination(**raw)

    # ------------------------------------------------------------------ accounts

    async def list_accounts(self, type: str = "asset") -> list[Account]:
        """All accounts of ``type`` (``asset``, ``expense``, ``revenue``...), across pages."""
        accounts: list[Account] = []
        page = 1
        while True:
            body = await self._request(
                "GET", "/accounts", params={"type": type, "page": page, "limit": 100}
            )
            accounts += [Account.from_api(item) for item in body.get("data", [])]
            pagination = Pagination(**body.get("meta", {}).get("pagination", {}))
            if page >= pagination.total_pages or not body.get("data"):
                return accounts
            page += 1

    async def create_account(self, payload: dict[str, Any]) -> Account:
        """``POST /accounts``. Asset accounts need ``account_role``."""
        body = await self._request("POST", "/accounts", json=payload)
        return Account.from_api(body["data"])

    async def update_account(self, account_id: str, payload: dict[str, Any]) -> Account:
        body = await self._request("PUT", f"/accounts/{account_id}", json=payload)
        return Account.from_api(body["data"])

    async def delete_account(self, account_id: str) -> None:
        """``DELETE /accounts/{id}``. Firefly deletes the account's transactions too."""
        await self._request("DELETE", f"/accounts/{account_id}")

    async def count_account_transactions(self, account_id: str) -> int:
        """How many transactions touch the account (from the pagination total)."""
        body = await self._request(
            "GET", f"/accounts/{account_id}/transactions", params={"limit": 1, "page": 1}
        )
        total = body.get("meta", {}).get("pagination", {}).get("total")
        return int(total) if total is not None else len(body.get("data", []))

    async def find_or_create_account(self, name: str, type: str) -> Account:
        """Expense or revenue account called ``name`` (case-insensitive), created if missing.

        Recurrences need account ids on both sides, unlike transactions which take a name.
        """
        wanted = name.strip().casefold()
        for account in await self.list_accounts(type):
            if account.name.strip().casefold() == wanted:
                return account
        return await self.create_account({"name": name.strip(), "type": type})

    # ------------------------------------------------------------------ categories

    async def list_categories(self) -> list[Category]:
        return [Category.from_api(item) for item in await self._list_all("/categories")]

    async def find_or_create_category(self, name: str) -> Category:
        wanted = name.strip().casefold()
        for category in await self.list_categories():
            if category.name.strip().casefold() == wanted:
                return category
        body = await self._request("POST", "/categories", json={"name": name.strip()})
        return Category.from_api(body["data"])

    # ------------------------------------------------------------------ recurrences

    async def list_recurrences(self) -> list[Recurrence]:
        return [Recurrence.from_api(item) for item in await self._list_all("/recurrences")]

    async def get_recurrence(self, recurrence_id: str) -> Recurrence:
        body = await self._request("GET", f"/recurrences/{recurrence_id}")
        return Recurrence.from_api(body["data"])

    async def create_recurrence(self, payload: dict[str, Any]) -> Recurrence:
        body = await self._request("POST", "/recurrences", json=payload)
        return Recurrence.from_api(body["data"])

    async def update_recurrence(self, recurrence_id: str, payload: dict[str, Any]) -> Recurrence:
        body = await self._request("PUT", f"/recurrences/{recurrence_id}", json=payload)
        return Recurrence.from_api(body["data"])

    async def delete_recurrence(self, recurrence_id: str) -> None:
        await self._request("DELETE", f"/recurrences/{recurrence_id}")

    async def _list_all(
        self, path: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Every ``data`` item of a paginated list endpoint."""
        items: list[dict[str, Any]] = []
        page = 1
        while True:
            body = await self._request(
                "GET", path, params={**(params or {}), "page": page, "limit": 100}
            )
            data = body.get("data", []) if body else []
            items += data
            pagination = Pagination(**(body or {}).get("meta", {}).get("pagination", {}))
            if page >= pagination.total_pages or not data:
                return items
            page += 1

    # ------------------------------------------------------------------ budgets

    async def list_budgets(self) -> list[Budget]:
        return [Budget.from_api(item) for item in await self._list_all("/budgets")]

    async def list_budget_limits(self, budget_id: str, start: date, end: date) -> list[BudgetLimit]:
        """Limits of a budget that overlap ``[start, end]``."""
        items = await self._list_all(
            f"/budgets/{budget_id}/limits",
            {"start": start.isoformat(), "end": end.isoformat()},
        )
        return [BudgetLimit.from_api(item) for item in items]

    async def create_budget(self, payload: dict[str, Any]) -> Budget:
        body = await self._request("POST", "/budgets", json=payload)
        return Budget.from_api(body["data"])

    async def update_budget(self, budget_id: str, payload: dict[str, Any]) -> Budget:
        body = await self._request("PUT", f"/budgets/{budget_id}", json=payload)
        return Budget.from_api(body["data"])

    async def create_budget_limit(
        self, budget_id: str, start: date, end: date, amount: str, currency_code: str
    ) -> BudgetLimit:
        payload = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "amount": amount,
            "currency_code": currency_code,
        }
        body = await self._request("POST", f"/budgets/{budget_id}/limits", json=payload)
        return BudgetLimit.from_api(body["data"])

    async def update_budget_limit(self, budget_id: str, limit_id: str, amount: str) -> BudgetLimit:
        body = await self._request(
            "PUT", f"/budgets/{budget_id}/limits/{limit_id}", json={"amount": amount}
        )
        return BudgetLimit.from_api(body["data"])

    # ------------------------------------------------------------------ bills

    async def list_bills(self, start: date, end: date) -> list[Bill]:
        """All bills, with the pay dates Firefly expects and the ones it saw paid in the range."""
        items = await self._list_all("/bills", {"start": start.isoformat(), "end": end.isoformat()})
        return [Bill.from_api(item) for item in items]

    # ------------------------------------------------------------------ evidence

    async def upload_attachment(
        self,
        journal_id: str,
        filename: str,
        content: bytes,
        *,
        title: str | None = None,
        notes: str | None = None,
    ) -> AttachmentRef:
        """Attach a file (receipt photo, email source…) to a transaction journal."""
        meta: dict[str, Any] = {
            "filename": filename,
            "attachable_type": "TransactionJournal",
            "attachable_id": journal_id,
        }
        if title:
            meta["title"] = title
        if notes:
            meta["notes"] = notes
        body = await self._request("POST", "/attachments", json=meta)
        data = body["data"]
        ref = AttachmentRef(id=str(data["id"]), **data.get("attributes", {}))
        await self._request(
            "POST",
            f"/attachments/{ref.id}/upload",
            content=content,
            headers={"Content-Type": "application/octet-stream"},
        )
        return ref

    async def link_transactions(
        self,
        link_type_id: str,
        inward_journal_id: str,
        outward_journal_id: str,
        *,
        notes: str | None = None,
    ) -> TransactionLinkRef:
        payload: dict[str, Any] = {
            "link_type_id": link_type_id,
            "inward_id": inward_journal_id,
            "outward_id": outward_journal_id,
        }
        if notes:
            payload["notes"] = notes
        body = await self._request("POST", "/transaction-links", json=payload)
        data = body["data"]
        attributes = {k: str(v) for k, v in data.get("attributes", {}).items() if v is not None}
        return TransactionLinkRef(
            id=str(data["id"]),
            link_type_id=attributes.get("link_type_id", link_type_id),
            inward_id=attributes.get("inward_id", inward_journal_id),
            outward_id=attributes.get("outward_id", outward_journal_id),
        )
