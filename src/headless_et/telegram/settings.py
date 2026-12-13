from __future__ import annotations

import os
from dataclasses import dataclass, field


def _int_set(raw: str) -> frozenset[int]:
    return frozenset(int(x) for x in raw.replace(" ", "").split(",") if x)


@dataclass(frozen=True)
class TelegramSettings:
    bot_token: str
    webhook_secret: str
    allowed_chat_ids: frozenset[int] = field(default_factory=frozenset)
    default_currency: str = "PEN"
    timezone: str = "America/Lima"
    draft_ttl_seconds: int = 60 * 60 * 24

    @classmethod
    def from_env(cls) -> TelegramSettings:
        """Read settings from the process env. No config files are touched here."""
        return cls(
            bot_token=os.environ["TELEGRAM_BOT_TOKEN"],
            webhook_secret=os.environ["TELEGRAM_WEBHOOK_SECRET"],
            allowed_chat_ids=_int_set(os.environ.get("TELEGRAM_ALLOWED_CHAT_IDS", "")),
            default_currency=os.environ.get("DEFAULT_CURRENCY", "PEN"),
            timezone=os.environ.get("TZ_USER", "America/Lima"),
            draft_ttl_seconds=int(
                os.environ.get("TELEGRAM_DRAFT_TTL_SECONDS", "86400")
            ),
        )
