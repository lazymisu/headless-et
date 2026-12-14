from datetime import date, datetime
from decimal import Decimal

import fakeredis
import pytest

from headless_et.agent.ledger_view import InMemoryLedgerView, LedgerSnapshot, Movement
from headless_et.alerts import AlertConfig, AlertEngine, Due, RedisAlertState
from headless_et.alerts.engine import is_quiet, parse_quiet_hours
from headless_et.alerts.scheduler import run_locked
from headless_et.budgets import BudgetPlan, InMemoryBudgets

pytestmark = pytest.mark.anyio
CHAT = 4242
NOON = datetime(2026, 12, 13, 12, 0)


class Bot:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def send_message(self, chat_id, text):
        if self.fail:
            raise RuntimeError("telegram down")
        self.sent.append((chat_id, text))


class Dues:
    def __init__(self, dues):
        self.dues = dues

    async def upcoming(self, today, days_ahead):
        return self.dues


def movements():
    def mv(id_, day, amount, cp):
        return Movement(
            str(id_), day, "withdrawal", Decimal(amount), "PEN", "compra", cp, "Restaurantes"
        )

    return [
        mv(1, date(2026, 12, 2), "700", "La Lucha"),
        mv(2, date(2026, 12, 12), "1500", "Joyería X"),
    ]


def make(now=NOON, bot=None, redis=None, **config):
    plan = BudgetPlan(
        "7", "Restaurantes", Decimal("800"), "PEN", date(2026, 12, 1), date(2026, 12, 31)
    )
    bot = bot or Bot()
    redis = redis or fakeredis.FakeAsyncRedis()
    engine = AlertEngine(
        view=InMemoryLedgerView(LedgerSnapshot(movements=movements())),
        sender=bot,
        state=RedisAlertState(redis),
        config=AlertConfig(chat_ids=frozenset({CHAT}), **config),
        budgets=InMemoryBudgets([plan]),
        dues=Dues([Due("bill:3:2026-12-14", "Netflix", date(2026, 12, 14), "S/ 44.90")]),
        now=lambda: now,
    )
    return engine, bot, redis


async def test_sends_new_alerts_once_grouped_by_priority():
    engine, bot, _ = make()
    report = await engine.run_once()
    assert [a.key for a in report.sent] == [
        "bill:3:2026-12-14",
        "anomaly:2",
        "budget:7:2026-12-01:100",
    ]
    [(chat, text)] = bot.sent
    assert chat == CHAT and text.startswith("🔔 Avisos de tus cuentas:")
    assert text.index("Netflix") < text.index("Joyería X") < text.index("Restaurantes")

    again = await engine.run_once()
    assert again.pending == [] and len(bot.sent) == 1


async def test_quiet_hours_postpone_alerts():
    redis = fakeredis.FakeAsyncRedis()
    engine, bot, _ = make(now=datetime(2026, 12, 13, 23, 30), redis=redis)
    report = await engine.run_once()
    assert report.skipped == "horario de silencio" and bot.sent == []
    later, bot2, _ = make(redis=redis)
    assert len((await later.run_once()).sent) == 3 and len(bot2.sent) == 1


async def test_daily_limit_and_batch_size():
    engine, bot, _ = make(max_messages_per_day=1, max_items=2)
    first = await engine.run_once()
    assert len(first.sent) == 2
    second = await engine.run_once()
    assert second.skipped == "límite diario de avisos" and len(bot.sent) == 1
    assert [a.key for a in second.pending] == ["budget:7:2026-12-01:100"]


async def test_failed_send_is_retried_next_run():
    redis = fakeredis.FakeAsyncRedis()
    engine, _, _ = make(bot=Bot(fail=True), redis=redis)
    report = await engine.run_once()
    assert report.sent == [] and report.errors == ["telegram: RuntimeError"]
    retry, _bot, _ = make(redis=redis)
    assert len((await retry.run_once()).sent) == 3


async def test_dry_run_sends_and_marks_nothing():
    engine, bot, _ = make()
    report = await engine.run_once(dry_run=True)
    assert len(report.pending) == 3 and bot.sent == []
    assert len((await engine.run_once()).sent) == 3


async def test_a_failing_source_does_not_block_the_others():
    engine, _bot, _ = make()

    class Broken:
        async def upcoming(self, today, days_ahead):
            raise RuntimeError("bills down")

    engine._dues = Broken()
    report = await engine.run_once()
    assert report.errors == ["vencimientos: RuntimeError"]
    assert [a.key for a in report.sent] == ["anomaly:2", "budget:7:2026-12-01:100"]


async def test_scheduler_lock_prevents_parallel_runs():
    engine, bot, redis = make()
    await redis.set("alerts:lock", "other", ex=60)
    assert await run_locked(engine, redis, lock_seconds=60) is False
    await redis.delete("alerts:lock")
    assert await run_locked(engine, redis, lock_seconds=60) is True
    assert len(bot.sent) == 1 and not await redis.exists("alerts:lock")


def test_quiet_hours_parsing():
    assert parse_quiet_hours("22-8") == (22, 8)
    assert parse_quiet_hours("") is None
    assert is_quiet(23, (22, 8)) and is_quiet(7, (22, 8)) and not is_quiet(8, (22, 8))
    assert is_quiet(13, (13, 15)) and not is_quiet(15, (13, 15))
    with pytest.raises(ValueError):
        parse_quiet_hours("25-8")
