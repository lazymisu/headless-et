"""Telegram ingestion: text message -> draft in Redis -> user confirms -> ledger write.

Mount in the FastAPI app with::

    from headless_et.telegram import build_telegram_router, TelegramSettings
    app.include_router(build_telegram_router(webhook_secret=..., service=...))

See ``src/headless_et/telegram/README.md`` for the flow and the env vars it reads.
"""

from headless_et.telegram.ledger import LedgerWriter, WriteOutcome, WriteResult
from headless_et.telegram.models import ExpenseDraft
from headless_et.telegram.router import build_telegram_router
from headless_et.telegram.settings import TelegramSettings

__all__ = [
    "ExpenseDraft",
    "LedgerWriter",
    "TelegramSettings",
    "WriteOutcome",
    "WriteResult",
    "build_telegram_router",
]
