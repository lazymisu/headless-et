"""In-memory fake of the Firefly III endpoints the client uses, served via httpx.MockTransport."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any

import httpx


class FakeFirefly:
    def __init__(self, page_size: int = 2) -> None:
        self.groups: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.attachments: dict[str, dict[str, Any]] = {}
        self.uploads: dict[str, bytes] = {}
        self.links: list[dict[str, Any]] = []
        self.accounts: dict[str, dict[str, Any]] = {}
        self.page_size = page_size
        # Queued faults: each request pops one and raises it (exception) or answers it (status).
        self.faults: list[Exception | int] = []
        self._next_id = 1

    # ---------------------------------------------------------------- seeding

    def _new_id(self) -> str:
        value = str(self._next_id)
        self._next_id += 1
        return value

    def add(self, **split: Any) -> str:
        """Seed a single-split withdrawal. Returns the group id."""
        group_id = self._new_id()
        journal = {
            "transaction_journal_id": self._new_id(),
            "type": "withdrawal",
            "currency_code": "PEN",
            "tags": [],
            "notes": None,
            "external_id": None,
            "source_name": "Visa",
            **split,
        }
        journal["amount"] = f"{float(journal['amount']):.12f}"
        if isinstance(journal["date"], date) and not isinstance(journal["date"], datetime):
            journal["date"] = f"{journal['date'].isoformat()}T00:00:00-05:00"
        self.groups[group_id] = {"group_title": None, "transactions": [journal]}
        return group_id

    def add_account(self, name: str, balance: str, *, type: str = "asset", **extra: Any) -> str:
        account_id = self._new_id()
        self.accounts[account_id] = {
            "name": name,
            "type": type,
            "currency_code": "PEN",
            "current_balance": balance,
            "active": True,
            "include_net_worth": True,
            **extra,
        }
        return account_id

    def split(self, group_id: str) -> dict[str, Any]:
        return self.groups[group_id]["transactions"][0]

    # ---------------------------------------------------------------- http

    def _resource(self, group_id: str) -> dict[str, Any]:
        return {"type": "transactions", "id": group_id, "attributes": self.groups[group_id]}

    def _page(self, ids: list[str], page: int) -> dict[str, Any]:
        total = len(ids)
        pages = max(1, -(-total // self.page_size))
        chunk = ids[(page - 1) * self.page_size : page * self.page_size]
        return {
            "data": [self._resource(i) for i in chunk],
            "meta": {
                "pagination": {
                    "total": total,
                    "count": len(chunk),
                    "per_page": self.page_size,
                    "current_page": page,
                    "total_pages": pages,
                }
            },
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.faults:
            fault = self.faults.pop(0)
            if isinstance(fault, Exception):
                raise fault
            return httpx.Response(fault, text="Bad Gateway")
        path = request.url.path.removeprefix("/api/v1")
        params = request.url.params
        method = request.method

        if method == "GET" and path == "/transactions":
            start = date.fromisoformat(params["start"])
            end = date.fromisoformat(params["end"])
            wanted = params.get("type")
            ids = [
                gid
                for gid, g in self.groups.items()
                if any(
                    start <= datetime.fromisoformat(s["date"]).date() <= end
                    and (wanted is None or s["type"] == wanted)
                    for s in g["transactions"]
                )
            ]
            return httpx.Response(200, json=self._page(ids, int(params.get("page", 1))))

        if method == "GET" and path == "/accounts":
            ids = [i for i, a in self.accounts.items() if a["type"] == params.get("type", "asset")]
            page = int(params.get("page", 1))
            chunk = ids[(page - 1) * self.page_size : page * self.page_size]
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"type": "accounts", "id": i, "attributes": self.accounts[i]} for i in chunk
                    ],
                    "meta": {
                        "pagination": {
                            "total": len(ids),
                            "count": len(chunk),
                            "per_page": self.page_size,
                            "current_page": page,
                            "total_pages": max(1, -(-len(ids) // self.page_size)),
                        }
                    },
                },
            )

        if method == "GET" and path == "/search/transactions":
            match = re.fullmatch(
                r'(external_id_is|external_id_contains):"([^"\\]*)"', params["query"]
            )
            assert match, f"unexpected query {params['query']}"
            operator, value = match.groups()
            ids = [
                gid
                for gid, g in self.groups.items()
                if any(
                    s["external_id"] is not None
                    and (
                        s["external_id"] == value
                        if operator == "external_id_is"
                        else value in s["external_id"]
                    )
                    for s in g["transactions"]
                )
            ]
            return httpx.Response(200, json=self._page(ids, int(params.get("page", 1))))

        if method == "POST" and path == "/transactions":
            body = json.loads(request.content)
            incoming = body["transactions"][0]
            if body.get("error_if_duplicate_hash"):
                for gid, g in self.groups.items():
                    s = g["transactions"][0]
                    if (
                        s["description"] == incoming["description"]
                        and float(s["amount"]) == float(incoming["amount"])
                        and s["date"][:10] == incoming["date"][:10]
                    ):
                        return httpx.Response(
                            422,
                            json={
                                "message": "The given data was invalid.",
                                "errors": {"transactions.0.description": [f"Duplicate of #{gid}."]},
                            },
                        )
            group_id = self.add(**incoming)
            self.groups[group_id]["group_title"] = body.get("group_title")
            return httpx.Response(200, json={"data": self._resource(group_id)})

        if m := re.fullmatch(r"/transactions/(\d+)", path):
            group_id = m.group(1)
            if group_id not in self.groups:
                return httpx.Response(404, json={"message": "Resource not found"})
            if method == "GET":
                return httpx.Response(200, json={"data": self._resource(group_id)})
            if method == "PUT":
                body = json.loads(request.content)
                for change in body["transactions"]:
                    for s in self.groups[group_id]["transactions"]:
                        if s["transaction_journal_id"] == change["transaction_journal_id"]:
                            s.update(change)
                return httpx.Response(200, json={"data": self._resource(group_id)})
            if method == "DELETE":
                del self.groups[group_id]
                return httpx.Response(204)

        if method == "POST" and path == "/attachments":
            body = json.loads(request.content)
            att_id = self._new_id()
            self.attachments[att_id] = body
            return httpx.Response(
                200, json={"data": {"type": "attachments", "id": att_id, "attributes": body}}
            )

        if m := re.fullmatch(r"/attachments/(\d+)/upload", path):
            self.uploads[m.group(1)] = request.content
            return httpx.Response(204)

        if method == "POST" and path == "/transaction-links":
            body = json.loads(request.content)
            link_id = self._new_id()
            self.links.append({"id": link_id, **body})
            return httpx.Response(
                200,
                json={"data": {"type": "transaction_links", "id": link_id, "attributes": body}},
            )

        return httpx.Response(500, json={"message": f"fake has no route {method} {path}"})

    def writes(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method in {"POST", "PUT", "DELETE"}]
