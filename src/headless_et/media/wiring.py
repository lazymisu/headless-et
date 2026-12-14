"""Build the media ingestor from the app settings (None if neither reader is configured)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import anthropic
import httpx

from headless_et.config import Settings
from headless_et.media.ingest import MediaIngestor
from headless_et.media.receipts import ClaudeReceiptExtractor
from headless_et.media.telegram_files import TelegramFiles
from headless_et.media.transcription import OpenAICompatibleTranscriber


@asynccontextmanager
async def media_ingestor(settings: Settings, bot_token: str) -> AsyncIterator[MediaIngestor | None]:
    voice = settings.transcription_config
    if not settings.anthropic_api_key and voice is None:
        yield None
        return
    async with (
        httpx.AsyncClient(timeout=30) as files_http,
        # Local CPU transcription of a long note can take a while.
        httpx.AsyncClient(timeout=120) as stt_http,
    ):
        claude = (
            anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key, timeout=90)
            if settings.anthropic_api_key
            else None
        )
        try:
            yield MediaIngestor(
                TelegramFiles(files_http, bot_token),
                receipts=(
                    ClaudeReceiptExtractor(
                        claude, model=settings.receipt_model, effort=settings.receipt_effort
                    )
                    if claude
                    else None
                ),
                transcriber=(
                    OpenAICompatibleTranscriber(
                        stt_http,
                        base_url=voice[0],
                        model=voice[1],
                        api_key=settings.transcription_api_key,
                        language=settings.transcription_language or None,
                    )
                    if voice
                    else None
                ),
                default_currency=settings.default_currency,
            )
        finally:
            if claude is not None:
                await claude.close()
