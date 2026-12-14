"""Decode a raw RFC 822 email into an :class:`EmailMessage`."""

from __future__ import annotations

import email
import email.policy
import re
from datetime import UTC, datetime
from email.message import EmailMessage as StdEmailMessage
from email.utils import parseaddr, parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser

from .models import EmailMessage

_BLOCK_TAGS = {
    "p", "div", "br", "tr", "li", "table", "h1", "h2", "h3", "h4", "h5", "h6", "section",
    "article", "header", "footer", "ul", "ol", "tbody", "thead",
}  # fmt: skip
_CELL_TAGS = {"td", "th"}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "head", "title"}:
            self._skip += 1
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in _CELL_TAGS:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "head", "title"}:
            self._skip = max(0, self._skip - 1)
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in _CELL_TAGS:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(html: str) -> str:
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    text = unescape("".join(parser.parts)).replace("\u00a0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _body_text(msg: StdEmailMessage) -> str:
    plain = msg.get_body(preferencelist=("plain",))
    html = msg.get_body(preferencelist=("html",))
    # Banks often send an HTML body with a stub text part ("ver en HTML"): prefer HTML when the
    # plain part is short.
    plain_text = plain.get_content().strip() if plain is not None else ""
    if html is not None and len(plain_text) < 200:
        return html_to_text(html.get_content())
    if plain_text:
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in plain_text.splitlines()]
        return "\n".join(ln for ln in lines if ln)
    return ""


def parse_email(raw: bytes, *, gmail_id: str, internal_date_ms: int | None = None) -> EmailMessage:
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    assert isinstance(msg, StdEmailMessage)
    received: datetime | None = None
    if internal_date_ms is not None:
        received = datetime.fromtimestamp(internal_date_ms / 1000, tz=UTC)
    elif msg["Date"]:
        try:
            received = parsedate_to_datetime(str(msg["Date"]))
        except (TypeError, ValueError):
            received = None
    if received is None:
        received = datetime.now(tz=UTC)
    if received.tzinfo is None:
        received = received.replace(tzinfo=UTC)
    message_id = str(msg["Message-ID"]).strip().strip("<>") if msg["Message-ID"] else None
    return EmailMessage(
        gmail_id=gmail_id,
        message_id=message_id,
        sender=parseaddr(str(msg["From"] or ""))[1].lower(),
        subject=str(msg["Subject"] or "").strip(),
        received_at=received,
        text=_body_text(msg),
        raw=raw,
    )
