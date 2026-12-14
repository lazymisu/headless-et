"""Gmail ingestion settings, read from ``GMAIL_*`` environment variables (or ``.env``)."""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class GmailSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="GMAIL_", extra="ignore")

    enabled: bool = False
    credentials_file: Path = Path("secrets/gmail_token.json")
    """Client id/secret + refresh token, written by ``python -m headless_et.gmail.authorize``."""

    extra_senders: str = ""
    """Comma-separated addresses or ``@domain``s of banks without a template (read with Claude)."""
    card_accounts: str = ""
    """Card last 4 digits to Firefly asset account id: ``1234=5,9876=6,9876/USD=7``."""

    pubsub_topic: str = ""
    """``projects/<project>/topics/<topic>``. Empty: no push, polling only."""
    pubsub_subscription: str = ""
    """``projects/<project>/subscriptions/<sub>`` (pull). Works behind NAT, no public URL."""
    push_token: str = ""
    """If set, ``POST /gmail/pubsub?token=...`` accepts Pub/Sub push deliveries."""
    watch_label_ids: str = "INBOX"

    poll_interval_seconds: int = 300
    lookback_days: int = 7
    """How far back the first sync (or a resync after a long downtime) looks."""

    claude_fallback: bool = True
    extraction_model: str = "claude-opus-5-5"

    @property
    def extra_sender_list(self) -> list[str]:
        return [s.strip().lower() for s in self.extra_senders.split(",") if s.strip()]

    @property
    def label_ids(self) -> list[str]:
        return [s.strip() for s in self.watch_label_ids.split(",") if s.strip()]


def parse_card_accounts(raw: str) -> dict[str, str]:
    """``"1234=5,9876/USD=7"`` -> ``{"1234": "5", "9876/USD": "7"}``."""
    mapping: dict[str, str] = {}
    for item in raw.split(","):
        key, sep, value = item.partition("=")
        if sep and key.strip() and value.strip():
            mapping[key.strip().upper()] = value.strip()
    return mapping
