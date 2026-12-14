"""Thin async wrapper over the Telegram Bot API methods this flow uses."""

from __future__ import annotations

from typing import Any, Protocol

import httpx


class BotApi(Protocol):
    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
        reply_to_message_id: int | None = None,
    ) -> dict[str, Any]: ...

    async def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        reply_markup: dict | None = None,
    ) -> None: ...

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None
    ) -> None: ...

    async def send_chat_action(self, chat_id: int, action: str = "typing") -> None: ...


class HttpBotApi:
    def __init__(self, client: httpx.AsyncClient, token: str) -> None:
        self._client = client
        self._base = f"https://api.telegram.org/bot{token}"

    async def _call(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = await self._client.post(f"{self._base}/{method}", json=payload)
        resp.raise_for_status()
        body = resp.json()
        if not body.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {body.get('description')}")
        return body.get("result") or {}

    async def send_message(self, chat_id, text, *, reply_markup=None, reply_to_message_id=None):
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        if reply_to_message_id:
            payload["reply_parameters"] = {"message_id": reply_to_message_id}
        return await self._call("sendMessage", payload)

    async def edit_message_text(self, chat_id, message_id, text, *, reply_markup=None):
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        await self._call("editMessageText", payload)

    async def answer_callback_query(self, callback_query_id, text=None):
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text
        await self._call("answerCallbackQuery", payload)

    async def send_chat_action(self, chat_id, action="typing"):
        await self._call("sendChatAction", {"chat_id": chat_id, "action": action})
