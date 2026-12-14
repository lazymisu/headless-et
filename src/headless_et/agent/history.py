"""Short conversation memory per chat, so follow-ups like «¿y el mes pasado?» work.

Only the text of each exchange is kept (what the user wrote, what the agent answered), never
tool calls or thinking blocks. It expires after a while of silence.
"""

from __future__ import annotations

import json
from typing import Protocol

from redis.asyncio import Redis

_KEY = "agent:history:{}"


class HistoryStore(Protocol):
    async def load(self, chat_id: int) -> list[dict[str, str]]: ...

    async def append(self, chat_id: int, user_text: str, answer: str) -> None: ...


class RedisHistoryStore:
    def __init__(self, redis: Redis, *, max_turns: int = 6, ttl_seconds: int = 7200) -> None:
        self._redis = redis
        self._max = max_turns
        self._ttl = ttl_seconds

    async def load(self, chat_id: int) -> list[dict[str, str]]:
        raw = await self._redis.get(_KEY.format(chat_id))
        return json.loads(raw) if raw else []

    async def append(self, chat_id: int, user_text: str, answer: str) -> None:
        turns = await self.load(chat_id)
        turns += [{"role": "user", "text": user_text}, {"role": "assistant", "text": answer}]
        turns = turns[-2 * self._max :]
        await self._redis.set(_KEY.format(chat_id), json.dumps(turns), ex=self._ttl)


class MemoryHistoryStore:
    def __init__(self, max_turns: int = 6) -> None:
        self._max = max_turns
        self.turns: dict[int, list[dict[str, str]]] = {}

    async def load(self, chat_id: int) -> list[dict[str, str]]:
        return list(self.turns.get(chat_id, []))

    async def append(self, chat_id: int, user_text: str, answer: str) -> None:
        turns = self.turns.setdefault(chat_id, [])
        turns += [{"role": "user", "text": user_text}, {"role": "assistant", "text": answer}]
        del turns[: -2 * self._max]
