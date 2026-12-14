"""Minimal async client for the Gmail API (read-only) and Cloud Pub/Sub pull.

Only ``gmail.readonly`` is used against Gmail: the service lists and reads messages, and starts
the push ``watch``. Access tokens come from a stored OAuth refresh token (see ``authorize.py``).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

log = logging.getLogger(__name__)

GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
PUBSUB_SCOPE = "https://www.googleapis.com/auth/pubsub"
TOKEN_URL = "https://oauth2.googleapis.com/token"
GMAIL_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
PUBSUB_BASE = "https://pubsub.googleapis.com/v1"


class GmailError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"Google API error {status_code}: {message}")
        self.status_code = status_code


class HistoryExpired(GmailError):
    """``startHistoryId`` is too old (Gmail keeps about a week): do a full resync."""


@dataclass(frozen=True)
class OAuthCredentials:
    client_id: str
    client_secret: str
    refresh_token: str

    @classmethod
    def load(cls, path: Path) -> OAuthCredentials:
        data = json.loads(path.read_text())
        return cls(data["client_id"], data["client_secret"], data["refresh_token"])

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "refresh_token": self.refresh_token,
                }
            )
        )
        path.chmod(0o600)


class TokenSource:
    """Exchanges the refresh token for short-lived access tokens, cached until near expiry."""

    def __init__(self, creds: OAuthCredentials, http: httpx.AsyncClient) -> None:
        self._creds = creds
        self._http = http
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    async def token(self) -> str:
        async with self._lock:
            if self._token is None or time.monotonic() > self._expires_at - 60:
                response = await self._http.post(
                    TOKEN_URL,
                    data={
                        "client_id": self._creds.client_id,
                        "client_secret": self._creds.client_secret,
                        "refresh_token": self._creds.refresh_token,
                        "grant_type": "refresh_token",
                    },
                )
                if response.status_code != 200:
                    # Never log the body of a token response.
                    raise GmailError(response.status_code, "could not refresh Google token")
                body = response.json()
                self._token = body["access_token"]
                self._expires_at = time.monotonic() + int(body.get("expires_in", 3600))
            return self._token

    def invalidate(self) -> None:
        self._token = None


class GmailApi:
    def __init__(self, tokens: TokenSource, http: httpx.AsyncClient) -> None:
        self._tokens = tokens
        self._http = http

    async def _call(self, method: str, url: str, **kwargs: Any) -> Any:
        for attempt in range(4):
            headers = {"Authorization": f"Bearer {await self._tokens.token()}"}
            try:
                response = await self._http.request(method, url, headers=headers, **kwargs)
            except httpx.TransportError as exc:
                if attempt == 3:
                    raise GmailError(0, str(exc) or type(exc).__name__) from exc
                await asyncio.sleep(2**attempt)
                continue
            if response.status_code == 401 and attempt == 0:
                self._tokens.invalidate()
                continue
            if response.status_code in {429, 500, 502, 503, 504} and attempt < 3:
                await asyncio.sleep(2**attempt)
                continue
            if response.status_code >= 400:
                try:
                    message = response.json().get("error", {}).get("message", "")
                except ValueError:
                    message = response.text[:200]
                if response.status_code == 404 and "history" in url:
                    raise HistoryExpired(404, message)
                raise GmailError(response.status_code, message)
            return response.json() if response.content else None
        raise GmailError(0, "unreachable")

    # ------------------------------------------------------------------ gmail

    async def profile_history_id(self) -> str:
        return str((await self._call("GET", f"{GMAIL_BASE}/profile"))["historyId"])

    async def list_message_ids(self, query: str, *, max_results: int = 500) -> list[str]:
        ids: list[str] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"q": query, "maxResults": min(max_results, 500)}
            if page_token:
                params["pageToken"] = page_token
            body = await self._call("GET", f"{GMAIL_BASE}/messages", params=params)
            ids += [m["id"] for m in body.get("messages", [])]
            page_token = body.get("nextPageToken")
            if not page_token or len(ids) >= max_results:
                return ids[:max_results]

    async def history_message_ids(self, start_history_id: str) -> tuple[list[str], str]:
        """Ids of messages added since ``start_history_id`` and the latest history id."""
        ids: list[str] = []
        page_token: str | None = None
        latest = start_history_id
        while True:
            params: dict[str, Any] = {
                "startHistoryId": start_history_id,
                "historyTypes": "messageAdded",
                "maxResults": 500,
            }
            if page_token:
                params["pageToken"] = page_token
            body = await self._call("GET", f"{GMAIL_BASE}/history", params=params)
            for record in body.get("history", []):
                for added in record.get("messagesAdded", []):
                    message_id = added["message"]["id"]
                    if message_id not in ids:
                        ids.append(message_id)
            latest = str(body.get("historyId", latest))
            page_token = body.get("nextPageToken")
            if not page_token:
                return ids, latest

    async def message_sender(self, message_id: str) -> str:
        """The ``From`` header only, to decide whether to read the message at all."""
        body = await self._call(
            "GET",
            f"{GMAIL_BASE}/messages/{message_id}",
            params={"format": "metadata", "metadataHeaders": "From"},
        )
        for header in body.get("payload", {}).get("headers", []):
            if header.get("name", "").lower() == "from":
                return str(header.get("value", ""))
        return ""

    async def message_raw(self, message_id: str) -> tuple[bytes, int | None]:
        body = await self._call(
            "GET", f"{GMAIL_BASE}/messages/{message_id}", params={"format": "raw"}
        )
        raw = base64.urlsafe_b64decode(body["raw"] + "=" * (-len(body["raw"]) % 4))
        internal = body.get("internalDate")
        return raw, int(internal) if internal else None

    async def watch(self, topic: str, label_ids: list[str]) -> dict[str, Any]:
        payload: dict[str, Any] = {"topicName": topic, "labelFilterBehavior": "INCLUDE"}
        if label_ids:
            payload["labelIds"] = label_ids
        return await self._call("POST", f"{GMAIL_BASE}/watch", json=payload)

    # ------------------------------------------------------------------ pub/sub

    async def pubsub_pull(self, subscription: str, *, max_messages: int = 10) -> list[str]:
        """Pull and acknowledge notifications. Returns the decoded payloads.

        Payloads only say "something changed" (``emailAddress`` and ``historyId``); the sync reads
        the actual changes from Gmail's history, so acknowledging right away loses nothing.
        """
        body = await self._call(
            "POST",
            f"{PUBSUB_BASE}/{subscription}:pull",
            json={"maxMessages": max_messages},
            timeout=httpx.Timeout(60.0),
        )
        received = (body or {}).get("receivedMessages", [])
        if not received:
            return []
        await self._call(
            "POST",
            f"{PUBSUB_BASE}/{subscription}:acknowledge",
            json={"ackIds": [r["ackId"] for r in received]},
        )
        payloads = []
        for r in received:
            data = r.get("message", {}).get("data", "")
            payloads.append(base64.b64decode(data).decode("utf-8", "replace") if data else "")
        return payloads
