"""Build the Gmail worker from settings and run it for the app's lifetime."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from zoneinfo import ZoneInfo

import anthropic
import httpx
from redis.asyncio import Redis

from headless_et.config import Settings
from headless_et.firefly import FireflyClient, Ledger

from .api import GmailApi, OAuthCredentials, TokenSource
from .extractor import ClaudeExtractor
from .ingest import CardAccounts, CardEmailIngestor
from .settings import GmailSettings
from .state import GmailState
from .sync import GmailSync, GmailWorker, sender_allowlist
from .templates import DEFAULT_TEMPLATES

log = logging.getLogger(__name__)


@asynccontextmanager
async def gmail_worker(settings: Settings, gmail: GmailSettings) -> AsyncIterator[GmailWorker]:
    if not gmail.credentials_file.is_file():
        raise RuntimeError(
            f"GMAIL_ENABLED=true pero no existe {gmail.credentials_file}. "
            "Autoriza Gmail con: uv run python -m headless_et.gmail.authorize "
            "--client-secrets <client_secret.json>"
        )
    creds = OAuthCredentials.load(gmail.credentials_file)
    redis = Redis.from_url(settings.redis_url)
    async with (
        httpx.AsyncClient(timeout=30) as http,
        FireflyClient(settings.firefly_url, settings.firefly_token) as firefly,
    ):
        extractor = None
        claude: anthropic.AsyncAnthropic | None = None
        if gmail.claude_fallback and not os.environ.get("ANTHROPIC_API_KEY"):
            log.warning("ANTHROPIC_API_KEY no definida: los formatos desconocidos irán a revisión")
        elif gmail.claude_fallback:
            claude = anthropic.AsyncAnthropic()
            extractor = ClaudeExtractor(claude, model=gmail.extraction_model)
        api = GmailApi(TokenSource(creds, http), http)
        ingestor = CardEmailIngestor(
            Ledger(firefly),
            accounts=CardAccounts.parse(gmail.card_accounts, settings.firefly_source_account_id),
            tz=ZoneInfo(settings.tz),
            templates=DEFAULT_TEMPLATES,
            extractor=extractor,
        )
        sync = GmailSync(
            api,
            GmailState(redis),
            ingestor,
            allowlist=sender_allowlist(DEFAULT_TEMPLATES, gmail.extra_sender_list),
            lookback_days=gmail.lookback_days,
        )
        worker = GmailWorker(sync, api, gmail)
        task = asyncio.create_task(worker.run(), name="gmail-worker")
        try:
            yield worker
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
            if claude is not None:
                await claude.close()
            await redis.aclose()
