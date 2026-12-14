"""Ingestion state in Redis: Gmail history cursor, processed messages, retries, review queue."""

from __future__ import annotations

import json
from typing import Any

from redis.asyncio import Redis

_DONE_TTL = 60 * 60 * 24 * 120  # Longer than any history window or lookback.


class GmailState:
    def __init__(self, redis: Redis, prefix: str = "gmail:") -> None:
        self._r = redis
        self._p = prefix

    async def history_id(self) -> str | None:
        value = await self._r.get(f"{self._p}history_id")
        return value.decode() if isinstance(value, bytes) else value

    async def set_history_id(self, history_id: str) -> None:
        await self._r.set(f"{self._p}history_id", history_id)

    async def is_done(self, gmail_id: str) -> bool:
        return bool(await self._r.exists(f"{self._p}done:{gmail_id}"))

    async def mark_done(self, gmail_id: str, record: dict[str, Any]) -> None:
        await self._r.set(f"{self._p}done:{gmail_id}", json.dumps(record), ex=_DONE_TTL)
        await self._r.srem(f"{self._p}retry", gmail_id)

    async def add_retry(self, gmail_id: str) -> None:
        await self._r.sadd(f"{self._p}retry", gmail_id)

    async def retry_ids(self) -> list[str]:
        members = await self._r.smembers(f"{self._p}retry")
        return sorted(m.decode() if isinstance(m, bytes) else m for m in members)

    async def push_review(self, item: dict[str, Any]) -> None:
        """Queue a movement the user must look at (ambiguous match, unreadable email)."""
        await self._r.rpush(f"{self._p}review", json.dumps(item, default=str))

    async def reviews(self) -> list[dict[str, Any]]:
        items = await self._r.lrange(f"{self._p}review", 0, -1)
        return [json.loads(i) for i in items]
