"""Download the files users send to the bot (photos, voice notes) via the Bot API."""

from __future__ import annotations

from typing import Protocol

import httpx

# The Bot API refuses getFile above 20 MB.
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024


class FileTooLarge(Exception):
    pass


class FileSource(Protocol):
    async def download(self, file_id: str) -> bytes: ...


class TelegramFiles:
    def __init__(self, client: httpx.AsyncClient, token: str) -> None:
        self._client = client
        self._api = f"https://api.telegram.org/bot{token}"
        self._files = f"https://api.telegram.org/file/bot{token}"

    async def download(self, file_id: str) -> bytes:
        resp = await self._client.post(f"{self._api}/getFile", json={"file_id": file_id})
        resp.raise_for_status()
        body = resp.json()
        if not body.get("ok"):
            raise RuntimeError(f"Telegram getFile failed: {body.get('description')}")
        info = body["result"]
        if (info.get("file_size") or 0) > MAX_DOWNLOAD_BYTES:
            raise FileTooLarge(file_id)
        content = await self._client.get(f"{self._files}/{info['file_path']}")
        content.raise_for_status()
        return content.content
