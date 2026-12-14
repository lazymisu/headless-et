"""Collects alerts from the ledger and sends the new ones by Telegram, within limits.

Limits, so the bot informs without nagging:

- each alert is sent once (its key is remembered in Redis);
- nothing is sent during quiet hours: pending alerts wait for the next run;
- at most ``max_messages_per_day`` messages a day, each grouping up to ``max_items`` alerts.

Alerts never change anything in the ledger.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

from redis.asyncio import Redis

from headless_et.agent.ledger_view import LedgerView
from headless_et.alerts.rules import (
    Alert,
    AnomalyRules,
    BudgetRules,
    Due,
    anomaly_alerts,
    bill_dues,
    budget_alerts,
    card_dues,
    due_alerts,
    recurring_dues,
)
from headless_et.budgets import BudgetSource, month_bounds, statuses
from headless_et.firefly import FireflyClient

log = logging.getLogger(__name__)


class Sender(Protocol):
    async def send_message(self, chat_id: int, text: str) -> object: ...


class DueSource(Protocol):
    async def upcoming(self, today: date, days_ahead: int) -> list[Due]: ...


class FireflyDues:
    """Bills, credit-card payment days and recurring expenses from Firefly."""

    def __init__(self, client: FireflyClient) -> None:
        self._client = client

    async def upcoming(self, today: date, days_ahead: int) -> list[Due]:
        # Start earlier so payments made just before the due date show up in paid_dates.
        bills = await self._client.list_bills(
            today - timedelta(days=20), today + timedelta(days_ahead)
        )
        accounts = await self._client.list_accounts("asset")
        dues = bill_dues(bills, today, days_ahead) + card_dues(accounts, today, days_ahead)
        try:
            recurrences = await self._client.list_recurrences()
        except Exception:
            # Bills and cards still go out if recurrences can't be read.
            log.warning("could not read recurring transactions", exc_info=True)
            recurrences = []
        return dues + recurring_dues(recurrences, today, days_ahead)


class AlertState(Protocol):
    async def was_sent(self, key: str) -> bool: ...
    async def mark_sent(self, keys: Iterable[str]) -> None: ...
    async def sent_count(self, day: date) -> int: ...
    async def count_message(self, day: date) -> None: ...


class RedisAlertState:
    def __init__(self, redis: Redis, *, keep_days: int = 90) -> None:
        self._redis = redis
        self._ttl = keep_days * 86400

    async def was_sent(self, key: str) -> bool:
        return bool(await self._redis.exists(f"alerts:sent:{key}"))

    async def mark_sent(self, keys: Iterable[str]) -> None:
        for key in keys:
            await self._redis.set(f"alerts:sent:{key}", 1, ex=self._ttl)

    async def sent_count(self, day: date) -> int:
        return int(await self._redis.get(f"alerts:count:{day.isoformat()}") or 0)

    async def count_message(self, day: date) -> None:
        key = f"alerts:count:{day.isoformat()}"
        await self._redis.incr(key)
        await self._redis.expire(key, 2 * 86400)


def parse_quiet_hours(raw: str) -> tuple[int, int] | None:
    """``"22-8"`` -> (22, 8): quiet from 22:00 to 07:59. Empty -> never quiet."""
    raw = raw.strip()
    if not raw:
        return None
    start, _, end = raw.partition("-")
    hours = (int(start), int(end))
    if not all(0 <= h <= 23 for h in hours):
        raise ValueError(f"ALERTS_QUIET_HOURS inválido: {raw!r}")
    return hours


def is_quiet(hour: int, quiet: tuple[int, int] | None) -> bool:
    if quiet is None or quiet[0] == quiet[1]:
        return False
    start, end = quiet
    return start <= hour < end if start < end else hour >= start or hour < end


@dataclass(frozen=True)
class AlertConfig:
    chat_ids: frozenset[int]
    timezone: str = "America/Lima"
    quiet_hours: tuple[int, int] | None = (22, 8)
    max_messages_per_day: int = 4
    max_items: int = 5
    due_days_ahead: int = 3
    history_days: int = 180
    budgets: BudgetRules = field(default_factory=BudgetRules)
    anomalies: AnomalyRules = field(default_factory=AnomalyRules)


@dataclass
class RunReport:
    collected: list[Alert] = field(default_factory=list)
    pending: list[Alert] = field(default_factory=list)
    sent: list[Alert] = field(default_factory=list)
    skipped: str | None = None
    """Why nothing was sent: quiet hours, daily limit, no chats..."""
    errors: list[str] = field(default_factory=list)


def compose(alerts: list[Alert]) -> str:
    if len(alerts) == 1:
        return alerts[0].text
    return "🔔 Avisos de tus cuentas:\n\n" + "\n\n".join(a.text for a in alerts)


class AlertEngine:
    def __init__(
        self,
        *,
        view: LedgerView,
        sender: Sender,
        state: AlertState,
        config: AlertConfig,
        budgets: BudgetSource | None = None,
        dues: DueSource | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._view = view
        self._sender = sender
        self._state = state
        self._config = config
        self._budgets = budgets
        self._dues = dues
        zone = ZoneInfo(config.timezone)
        self._now = now or (lambda: datetime.now(zone))

    async def collect(self, today: date, report: RunReport) -> list[Alert]:
        cfg = self._config
        alerts: list[Alert] = []
        start = min(today - timedelta(days=cfg.history_days), month_bounds(today)[0])
        movements = None
        try:
            movements = await self._view.movements(start, today)
            alerts += anomaly_alerts(movements, today, cfg.anomalies)
        except Exception as exc:
            log.exception("anomaly alerts failed")
            report.errors.append(f"movimientos: {type(exc).__name__}")
        if self._budgets is not None and movements is not None:
            try:
                m_start, m_end = month_bounds(today)
                plans = await self._budgets.plans(m_start, m_end)
                alerts += budget_alerts(statuses(plans, movements, today), today, cfg.budgets)
            except Exception as exc:
                log.exception("budget alerts failed")
                report.errors.append(f"presupuestos: {type(exc).__name__}")
        if self._dues is not None:
            try:
                alerts += due_alerts(await self._dues.upcoming(today, cfg.due_days_ahead), today)
            except Exception as exc:
                log.exception("due-date alerts failed")
                report.errors.append(f"vencimientos: {type(exc).__name__}")
        return sorted(alerts, key=lambda a: a.priority)

    async def run_once(self, *, dry_run: bool = False) -> RunReport:
        cfg = self._config
        now = self._now()
        today = now.date()
        report = RunReport()
        report.collected = await self.collect(today, report)
        report.pending = [a for a in report.collected if not await self._state.was_sent(a.key)]
        if dry_run or not report.pending:
            return report
        if not cfg.chat_ids:
            report.skipped = "no hay chats autorizados"
            return report
        if is_quiet(now.hour, cfg.quiet_hours):
            report.skipped = "horario de silencio"
            return report
        if await self._state.sent_count(today) >= cfg.max_messages_per_day:
            report.skipped = "límite diario de avisos"
            return report

        batch = report.pending[: cfg.max_items]
        text = compose(batch)
        delivered = False
        for chat_id in sorted(cfg.chat_ids):
            try:
                await self._sender.send_message(chat_id, text)
                delivered = True
            except Exception as exc:
                log.exception("could not send alerts to chat %s", chat_id)
                report.errors.append(f"telegram: {type(exc).__name__}")
        if delivered:
            await self._state.mark_sent(a.key for a in batch)
            await self._state.count_message(today)
            report.sent = batch
        return report
