"""Build the Telegram service and its resources from the app settings."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
from redis.asyncio import Redis

from headless_et.accounts import FireflyAccountBook, GroupGuesser
from headless_et.agent import FinanceAgent, FireflyLedgerView
from headless_et.agent.history import RedisHistoryStore
from headless_et.agent.tracing import JsonlTracer
from headless_et.budgets import FireflyBudgets, RuleCategorizer, load_rules
from headless_et.config import Settings
from headless_et.firefly import FireflyClient, Ledger
from headless_et.media.wiring import media_ingestor
from headless_et.telegram.bot_api import HttpBotApi
from headless_et.telegram.drafts import DraftStore
from headless_et.telegram.ledger import FireflyLedgerWriter
from headless_et.telegram.service import TelegramExpenseService
from headless_et.telegram.settings import TelegramSettings


def build_book(settings: Settings, firefly: FireflyClient) -> FireflyAccountBook:
    zone = ZoneInfo(settings.tz)
    return FireflyAccountBook(
        firefly,
        default_currency=settings.default_currency,
        preferred_account_id=settings.firefly_source_account_id or None,
        today=lambda: datetime.now(zone).date(),
    )


def build_agent(
    settings: Settings,
    firefly: FireflyClient,
    redis: Redis,
    book: FireflyAccountBook | None = None,
) -> FinanceAgent:
    import anthropic

    book = book or build_book(settings, firefly)
    return FinanceAgent(
        client=anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key, timeout=120),
        view=FireflyLedgerView(firefly, default_currency=settings.default_currency, directory=book),
        book=book,
        history=RedisHistoryStore(
            redis,
            max_turns=settings.agent_history_turns,
            ttl_seconds=settings.agent_history_ttl_seconds,
        ),
        tracer=JsonlTracer(settings.agent_trace_path or None),
        model=settings.agent_model,
        effort=settings.agent_effort,
        max_iterations=settings.agent_max_iterations,
        use_fallbacks=settings.agent_fallbacks,
        timezone=settings.tz,
        default_currency=settings.default_currency,
        budgets=FireflyBudgets(firefly, default_currency=settings.default_currency),
    )


@asynccontextmanager
async def telegram_service(settings: Settings) -> AsyncIterator[TelegramExpenseService]:
    tg = TelegramSettings.from_settings(settings)
    redis = Redis.from_url(settings.redis_url)
    zone = ZoneInfo(settings.tz)
    async with (
        httpx.AsyncClient(timeout=10) as tg_http,
        FireflyClient(settings.firefly_url, settings.firefly_token) as firefly,
        media_ingestor(settings, tg.bot_token) as media,
    ):
        budgets = FireflyBudgets(firefly, default_currency=settings.default_currency)
        book = build_book(settings, firefly)
        view = FireflyLedgerView(
            firefly, default_currency=settings.default_currency, directory=book
        )
        categorizer = RuleCategorizer(
            view,
            rules=load_rules(settings.category_rules_file or None),
            budgets=budgets,
            today=lambda: datetime.now(zone).date(),
        )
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
                agent=(
                    build_agent(settings, firefly, redis, book) if settings.agent_enabled else None
                ),
                media=media,
                categorizer=categorizer,
                budgets=budgets,
                groups=GroupGuesser(book, view, today=lambda: datetime.now(zone).date()),
                book=book,
            )
        finally:
            await redis.aclose()
