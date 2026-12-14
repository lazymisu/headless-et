"""Punto de entrada de la API FastAPI."""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI

from headless_et import __version__
from headless_et.config import get_settings
from headless_et.telegram import build_telegram_router
from headless_et.telegram.wiring import telegram_service


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    async with AsyncExitStack() as stack:
        if settings.telegram_enabled:
            app.state.telegram_service = await stack.enter_async_context(telegram_service(settings))
            if settings.alerts_enabled:
                from headless_et.alerts.scheduler import run_forever
                from headless_et.alerts.wiring import alert_engine

                engine, redis = await stack.enter_async_context(alert_engine(settings))
                task = asyncio.create_task(
                    run_forever(
                        engine, redis, interval_seconds=settings.alerts_interval_minutes * 60
                    )
                )
                stack.push_async_callback(_cancel, task)
        yield


async def _cancel(task: asyncio.Task[None]) -> None:
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


app = FastAPI(title="Headless Expense Tracker", version=__version__, lifespan=lifespan)

if get_settings().telegram_enabled:
    app.include_router(build_telegram_router(webhook_secret=get_settings().telegram_webhook_secret))


@app.get("/health")
def health() -> dict[str, str]:
    """Liveness: responde si el proceso está vivo. No consulta dependencias externas."""
    return {"status": "ok", "version": __version__, "env": get_settings().app_env}
