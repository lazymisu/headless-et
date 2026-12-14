"""Ephemeral draft storage in Redis (pending user confirmation)."""

from __future__ import annotations

from redis.asyncio import Redis

from headless_et.telegram.models import ActionDraft, BudgetDraft, ExpenseDraft

_DRAFT_KEY = "tg:draft:{}"
_UPDATE_KEY = "tg:update:{}"
_BUDGET_KEY = "tg:budget:{}"
_ACTION_KEY = "tg:action:{}"


class DraftStore:
    def __init__(self, redis: Redis, *, ttl_seconds: int) -> None:
        self._redis = redis
        self._ttl = ttl_seconds

    async def save(self, draft: ExpenseDraft) -> None:
        await self._redis.set(
            _DRAFT_KEY.format(draft.draft_id), draft.model_dump_json(), ex=self._ttl
        )

    async def get(self, draft_id: str) -> ExpenseDraft | None:
        raw = await self._redis.get(_DRAFT_KEY.format(draft_id))
        return ExpenseDraft.model_validate_json(raw) if raw else None

    async def claim(self, draft_id: str) -> ExpenseDraft | None:
        """Atomically take the draft out of Redis, so a double tap writes once."""
        raw = await self._redis.getdel(_DRAFT_KEY.format(draft_id))
        return ExpenseDraft.model_validate_json(raw) if raw else None

    async def restore(self, draft: ExpenseDraft) -> None:
        """Put a claimed draft back (e.g. the ledger write failed)."""
        await self.save(draft)

    async def delete(self, draft_id: str) -> bool:
        return bool(await self._redis.delete(_DRAFT_KEY.format(draft_id)))

    async def save_budget(self, draft: BudgetDraft) -> None:
        await self._redis.set(
            _BUDGET_KEY.format(draft.draft_id), draft.model_dump_json(), ex=self._ttl
        )

    async def claim_budget(self, draft_id: str) -> BudgetDraft | None:
        raw = await self._redis.getdel(_BUDGET_KEY.format(draft_id))
        return BudgetDraft.model_validate_json(raw) if raw else None

    async def delete_budget(self, draft_id: str) -> bool:
        return bool(await self._redis.delete(_BUDGET_KEY.format(draft_id)))

    async def save_action(self, draft: ActionDraft) -> None:
        await self._redis.set(
            _ACTION_KEY.format(draft.draft_id), draft.model_dump_json(), ex=self._ttl
        )

    async def claim_action(self, draft_id: str) -> ActionDraft | None:
        raw = await self._redis.getdel(_ACTION_KEY.format(draft_id))
        return ActionDraft.model_validate_json(raw) if raw else None

    async def delete_action(self, draft_id: str) -> bool:
        return bool(await self._redis.delete(_ACTION_KEY.format(draft_id)))

    async def first_time_seen(self, update_id: int) -> bool:
        """Telegram retries webhooks; process each update_id once (kept 1 day)."""
        return bool(await self._redis.set(_UPDATE_KEY.format(update_id), 1, nx=True, ex=86400))
