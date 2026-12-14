"""Build the alert engine from the app settings."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal

import httpx
from redis.asyncio import Redis

from headless_et.accounts import FireflyAccountBook
from headless_et.agent import FireflyLedgerView
from headless_et.alerts.engine import (
    AlertConfig,
    AlertEngine,
    FireflyDues,
    RedisAlertState,
    parse_quiet_hours,
)
from headless_et.alerts.rules import AnomalyRules, BudgetRules
from headless_et.budgets import FireflyBudgets
from headless_et.config import Settings
from headless_et.firefly import FireflyClient
from headless_et.telegram.bot_api import HttpBotApi
from headless_et.telegram.settings import parse_chat_ids


def alert_config(settings: Settings) -> AlertConfig:
    return AlertConfig(
        chat_ids=parse_chat_ids(settings.telegram_allowed_chat_ids),
        timezone=settings.tz,
        quiet_hours=parse_quiet_hours(settings.alerts_quiet_hours),
        max_messages_per_day=settings.alerts_max_per_day,
        due_days_ahead=settings.alert_due_days_ahead,
        budgets=BudgetRules(
            thresholds=tuple(
                int(x) for x in settings.alert_budget_thresholds.replace(" ", "").split(",") if x
            )
        ),
        anomalies=AnomalyRules(
            default_currency=settings.default_currency,
            large_amount=Decimal(settings.alert_large_amount),
            merchant_factor=Decimal(settings.alert_merchant_factor),
        ),
    )


@asynccontextmanager
async def alert_engine(settings: Settings) -> AsyncIterator[tuple[AlertEngine, Redis]]:
    redis = Redis.from_url(settings.redis_url)
    async with (
        httpx.AsyncClient(timeout=10) as tg_http,
        FireflyClient(settings.firefly_url, settings.firefly_token) as firefly,
    ):
        try:
            book = FireflyAccountBook(firefly, default_currency=settings.default_currency)
            engine = AlertEngine(
                view=FireflyLedgerView(
                    firefly, default_currency=settings.default_currency, directory=book
                ),
                sender=HttpBotApi(tg_http, settings.telegram_bot_token),
                state=RedisAlertState(redis),
                config=alert_config(settings),
                budgets=FireflyBudgets(firefly, default_currency=settings.default_currency),
                dues=FireflyDues(firefly),
            )
            yield engine, redis
        finally:
            await redis.aclose()
