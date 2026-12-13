"""Punto de entrada de la API FastAPI."""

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
        yield


app = FastAPI(title="Headless Expense Tracker", version=__version__, lifespan=lifespan)

if get_settings().telegram_enabled:
    app.include_router(build_telegram_router(webhook_secret=get_settings().telegram_webhook_secret))


@app.get("/health")
def health() -> dict[str, str]:
    """Liveness: responde si el proceso está vivo. No consulta dependencias externas."""
    return {"status": "ok", "version": __version__, "env": get_settings().app_env}
