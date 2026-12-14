"""Runs the alert engine periodically inside the API process."""

from __future__ import annotations

import asyncio
import logging
import secrets

from redis.asyncio import Redis

from headless_et.alerts.engine import AlertEngine

log = logging.getLogger(__name__)

LOCK_KEY = "alerts:lock"


async def run_locked(engine: AlertEngine, redis: Redis, *, lock_seconds: int) -> bool:
    """One run, unless another process (a second API replica) holds the lock. True if it ran."""
    token = secrets.token_hex(8)
    if not await redis.set(LOCK_KEY, token, nx=True, ex=lock_seconds):
        return False
    try:
        report = await engine.run_once()
        log.info(
            "alerts run: %d collected, %d pending, %d sent%s%s",
            len(report.collected),
            len(report.pending),
            len(report.sent),
            f", skipped: {report.skipped}" if report.skipped else "",
            f", errors: {report.errors}" if report.errors else "",
        )
    finally:
        if await redis.get(LOCK_KEY) in (token, token.encode()):
            await redis.delete(LOCK_KEY)
    return True


async def run_forever(
    engine: AlertEngine, redis: Redis, *, interval_seconds: float, initial_delay: float = 60
) -> None:
    await asyncio.sleep(initial_delay)
    while True:
        try:
            await run_locked(engine, redis, lock_seconds=max(60, int(interval_seconds)))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("alerts run failed")
        await asyncio.sleep(interval_seconds)
