"""Media ingestion: receipt photos (Claude vision) and voice notes (Whisper).

Nothing here writes to the ledger. A photo becomes an expense proposal; a voice note becomes
text that the Telegram flow handles exactly like a typed message (parser, else the agent).
Every expense is shown as a draft and only written after the user confirms.
"""

from headless_et.media.ingest import (
    MediaIngestor,
    MediaProposal,
    MediaRejected,
    Transcript,
    media_kind,
)
from headless_et.media.receipts import (
    ClaudeReceiptExtractor,
    ReceiptExtraction,
    ReceiptExtractionError,
    ReceiptExtractor,
    ReceiptReading,
    check_receipt,
)
from headless_et.media.transcription import (
    OpenAICompatibleTranscriber,
    Transcriber,
    TranscriptionError,
)

__all__ = [
    "ClaudeReceiptExtractor",
    "MediaIngestor",
    "MediaProposal",
    "MediaRejected",
    "OpenAICompatibleTranscriber",
    "ReceiptExtraction",
    "ReceiptExtractionError",
    "ReceiptExtractor",
    "ReceiptReading",
    "Transcriber",
    "Transcript",
    "TranscriptionError",
    "check_receipt",
    "media_kind",
]
