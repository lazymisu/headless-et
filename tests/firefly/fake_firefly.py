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
        self.budgets: dict[str, dict[str, Any]] = {}
        self.limits: dict[str, dict[str, Any]] = {}
        self.bills: dict[str, dict[str, Any]] = {}
        self.categories: dict[str, dict[str, Any]] = {}
        self.recurrences: dict[str, dict[str, Any]] = {}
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

    def add_budget(self, name: str, **extra: Any) -> str:
        budget_id = self._new_id()
        self.budgets[budget_id] = {
            "name": name,
            "active": True,
            "auto_budget_type": None,
            "auto_budget_amount": None,
            "auto_budget_period": None,
            "currency_code": None,
            **extra,
        }
        return budget_id

    def add_limit(self, budget_id: str, start: str, end: str, amount: str, currency="PEN") -> str:
        limit_id = self._new_id()
        self.limits[limit_id] = {
            "budget_id": budget_id,
            "start": f"{start}T00:00:00-05:00",
            "end": f"{end}T23:59:59-05:00",
            "amount": amount,
            "currency_code": currency,
        }
        return limit_id

    def add_bill(self, name: str, **attrs: Any) -> str:
        bill_id = self._new_id()
        self.bills[bill_id] = {
            "name": name,
            "active": True,
            "amount_min": "40.00",
            "amount_max": "40.00",
            "currency_code": "PEN",
            "repeat_freq": "monthly",
            "pay_dates": [],
            "paid_dates": [],
            **attrs,
        }
        return bill_id

    def _list(self, kind: str, items: dict[str, dict[str, Any]], page: int) -> dict[str, Any]:
        ids = list(items)
        chunk = ids[(page - 1) * self.page_size : page * self.page_size]
        return {
            "data": [{"type": kind, "id": i, "attributes": items[i]} for i in chunk],
            "meta": {
                "pagination": {
                    "total": len(ids),
                    "count": len(chunk),
                    "per_page": self.page_size,
                    "current_page": page,
                    "total_pages": max(1, -(-len(ids) // self.page_size)),
                }
            },
        }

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

        page = int(params.get("page", 1))
        if path == "/accounts" and method == "POST":
            body = json.loads(request.content)
            names = {a["name"].lower() for a in self.accounts.values()}
            if body["name"].lower() in names:
                return httpx.Response(422, json={"message": "invalid", "errors": {"name": ["x"]}})
            extra = {k: v for k, v in body.items() if k not in {"name", "type"}}
            account_id = self.add_account(
                body["name"], body.get("opening_balance", "0"), type=body["type"], **extra
            )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "type": "accounts",
                        "id": account_id,
                        "attributes": self.accounts[account_id],
                    }
                },
            )
        if (m := re.fullmatch(r"/accounts/(\d+)", path)) and method == "DELETE":
            acc_id = m.group(1)
            del self.accounts[acc_id]
            # Like Firefly: the account's transactions go with it.
            self.groups = {
                gid: g
                for gid, g in self.groups.items()
                if not any(
                    acc_id in (str(t.get("source_id")), str(t.get("destination_id")))
                    for t in g["transactions"]
                )
            }
            return httpx.Response(204)
        if (m := re.fullmatch(r"/accounts/(\d+)/transactions", path)) and method == "GET":
            acc_id = m.group(1)
            ids = [
                gid
                for gid, g in self.groups.items()
                if any(
                    acc_id in (str(t.get("source_id")), str(t.get("destination_id")))
                    for t in g["transactions"]
                )
            ]
            return httpx.Response(200, json=self._page(ids, page))
        if (m := re.fullmatch(r"/accounts/(\d+)", path)) and method == "PUT":
            self.accounts[m.group(1)].update(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "data": {
                        "type": "accounts",
                        "id": m.group(1),
                        "attributes": self.accounts[m.group(1)],
                    }
                },
            )
        if path == "/categories" and method == "GET":
            return httpx.Response(200, json=self._list("categories", self.categories, page))
        if path == "/categories" and method == "POST":
            category_id = self._new_id()
            self.categories[category_id] = {"name": json.loads(request.content)["name"]}
            return httpx.Response(
                200,
                json={
                    "data": {
                        "type": "categories",
                        "id": category_id,
                        "attributes": self.categories[category_id],
                    }
                },
            )
        if path == "/recurrences" and method == "GET":
            return httpx.Response(200, json=self._list("recurrences", self.recurrences, page))
        if path == "/recurrences" and method == "POST":
            body = json.loads(request.content)
            rec_id = self._new_id()
            for tx in body["transactions"]:
                tx.setdefault("id", self._new_id())
                for side in ("source", "destination"):
                    acc = self.accounts.get(str(tx.get(f"{side}_id")))
                    tx[f"{side}_name"] = acc["name"] if acc else None
            for rep in body["repetitions"]:
                rep.setdefault("occurrences", [body["first_date"]])
            self.recurrences[rec_id] = body
            return httpx.Response(
                200, json={"data": {"type": "recurrences", "id": rec_id, "attributes": body}}
            )
        if m := re.fullmatch(r"/recurrences/(\d+)", path):
            rec_id = m.group(1)
            if rec_id not in self.recurrences:
                return httpx.Response(404, json={"message": "Resource not found"})
            if method == "DELETE":
                del self.recurrences[rec_id]
                return httpx.Response(204)
            if method == "PUT":
                body = json.loads(request.content)
                if not body.get("transactions"):
                    # Real Firefly 6.7.17: «Se necesita al menos una transacción».
                    return httpx.Response(
                        422,
                        json={"message": "invalid", "errors": {"transactions": ["required"]}},
                    )
                for change in body.pop("transactions", []):
                    for tx in self.recurrences[rec_id]["transactions"]:
                        if tx["id"] == change.get("id"):
                            tx.update(change)
                self.recurrences[rec_id].update(body)
            return httpx.Response(
                200,
                json={
                    "data": {
                        "type": "recurrences",
                        "id": rec_id,
                        "attributes": self.recurrences[rec_id],
                    }
                },
            )
        if path == "/budgets" and method == "GET":
            return httpx.Response(200, json=self._list("budgets", self.budgets, page))
        if path == "/budgets" and method == "POST":
            body = json.loads(request.content)
            names = {b["name"].lower() for b in self.budgets.values()}
            if body["name"].lower() in names:
                return httpx.Response(422, json={"message": "invalid", "errors": {"name": ["x"]}})
            budget_id = self.add_budget(
                body["name"],
                **{k: v for k, v in body.items() if k.startswith("auto_budget_")},
            )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "type": "budgets",
                        "id": budget_id,
                        "attributes": self.budgets[budget_id],
                    }
                },
            )
        if (m := re.fullmatch(r"/budgets/(\d+)", path)) and method == "PUT":
            self.budgets[m.group(1)].update(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "data": {
                        "type": "budgets",
                        "id": m.group(1),
                        "attributes": self.budgets[m.group(1)],
                    }
                },
            )
        if m := re.fullmatch(r"/budgets/(\d+)/limits", path):
            budget_id = m.group(1)
            if method == "GET":
                start, end = params["start"], params["end"]
                mine = {
                    i: lim
                    for i, lim in self.limits.items()
                    if lim["budget_id"] == budget_id
                    and lim["start"][:10] <= end
                    and lim["end"][:10] >= start
                }
                return httpx.Response(200, json=self._list("budget_limits", mine, page))
            body = json.loads(request.content)
            limit_id = self.add_limit(
                budget_id, body["start"], body["end"], body["amount"], body["currency_code"]
            )
            return httpx.Response(
                200,
                json={
                    "data": {
                        "type": "budget_limits",
                        "id": limit_id,
                        "attributes": self.limits[limit_id],
                    }
                },
            )
        if (m := re.fullmatch(r"/budgets/(\d+)/limits/(\d+)", path)) and method == "PUT":
            self.limits[m.group(2)].update(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "data": {
                        "type": "budget_limits",
                        "id": m.group(2),
                        "attributes": self.limits[m.group(2)],
                    }
                },
            )
        if path == "/bills" and method == "GET":
            assert "start" in params and "end" in params
            return httpx.Response(200, json=self._list("bills", self.bills, page))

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
