"""Build the Telegram service and its resources from the app settings."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from redis.asyncio import Redis

from headless_et.config import Settings
from headless_et.firefly import FireflyClient, Ledger
from headless_et.media.wiring import media_ingestor
from headless_et.telegram.bot_api import HttpBotApi
from headless_et.telegram.drafts import DraftStore
from headless_et.telegram.ledger import FireflyLedgerWriter
from headless_et.telegram.service import TelegramExpenseService
from headless_et.telegram.settings import TelegramSettings


@asynccontextmanager
async def telegram_service(settings: Settings) -> AsyncIterator[TelegramExpenseService]:
    tg = TelegramSettings.from_settings(settings)
    redis = Redis.from_url(settings.redis_url)
    async with (
        httpx.AsyncClient(timeout=10) as tg_http,
        FireflyClient(settings.firefly_url, settings.firefly_token) as firefly,
        media_ingestor(settings, tg.bot_token) as media,
    ):
        try:
            yield TelegramExpenseService(
                settings=tg,
                bot=HttpBotApi(tg_http, tg.bot_token),
                drafts=DraftStore(redis, ttl_seconds=tg.draft_ttl_seconds),
                ledger=FireflyLedgerWriter(
                    Ledger(firefly),
                    source_account_id=settings.firefly_source_account_id,
                    evidence=media.files if media else None,
                ),
                media=media,
            )
        finally:
            await redis.aclose()
