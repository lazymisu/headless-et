"""Media ingestion: receipt photos (Claude vision) and voice notes (Whisper).

Nothing here writes to the ledger. Each reader turns a file into the same kind of
proposal the text parser produces; the Telegram flow shows it as a draft and only writes
after the user confirms.
"""

from headless_et.media.ingest import MediaIngestor, MediaProposal, MediaRejected, media_kind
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
    "TranscriptionError",
    "check_receipt",
    "media_kind",
]
