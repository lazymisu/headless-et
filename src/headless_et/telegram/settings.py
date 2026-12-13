from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from headless_et.config import Settings


def parse_chat_ids(raw: str) -> frozenset[int]:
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
    def from_settings(cls, s: Settings) -> TelegramSettings:
        return cls(
            bot_token=s.telegram_bot_token,
            webhook_secret=s.telegram_webhook_secret,
            allowed_chat_ids=parse_chat_ids(s.telegram_allowed_chat_ids),
            default_currency=s.default_currency,
            timezone=s.tz,
            draft_ttl_seconds=s.telegram_draft_ttl_seconds,
        )
