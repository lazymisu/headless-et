"""FastAPI router for the Telegram webhook."""

from __future__ import annotations

import hmac
import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException, Request

from headless_et.telegram.service import TelegramExpenseService

log = logging.getLogger(__name__)


def build_telegram_router(
    *, webhook_secret: str, service: TelegramExpenseService | None = None
) -> APIRouter:
    """Router exposing ``POST /telegram/webhook``.

    ``service`` defaults to ``app.state.telegram_service``, set up in the app lifespan.

    Register the webhook with ``secret_token=<webhook_secret>``; Telegram then sends it
    in ``X-Telegram-Bot-Api-Secret-Token`` and anything without it gets a 401.
    """
    if not webhook_secret:
        raise ValueError("webhook_secret is required")
    router = APIRouter(prefix="/telegram", tags=["telegram"])

    async def _handle(svc: TelegramExpenseService, update: dict[str, Any]) -> None:
        try:
            await svc.handle_update(update)
        except Exception:
            log.exception("failed to handle telegram update %s", update.get("update_id"))

    @router.post("/webhook")
    async def telegram_webhook(
        request: Request,
        background: BackgroundTasks,
        x_telegram_bot_api_secret_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        if not x_telegram_bot_api_secret_token or not hmac.compare_digest(
            x_telegram_bot_api_secret_token, webhook_secret
        ):
            raise HTTPException(status_code=401)
        update = await request.json()
        svc = service or request.app.state.telegram_service
        # Answer Telegram right away: an agent turn can take several seconds, and a slow or
        # failed webhook makes Telegram resend the update. Errors are logged, never a 5xx.
        background.add_task(_handle, svc, update)
        return {"ok": True}

    return router
