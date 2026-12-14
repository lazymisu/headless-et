"""Card email -> Firefly, end to end against the in-memory Firefly fake."""

from __future__ import annotations

import json
from datetime import date

import pytest
from conftest import LIMA, load_email
from fake_firefly import FakeFirefly

from headless_et.firefly import Ledger
from headless_et.gmail import CardAccounts, CardEmailIngestor, EmailMessage, Status
from headless_et.gmail.extractor import RawExtraction
from headless_et.telegram.ledger import FireflyLedgerWriter, WriteOutcome
from headless_et.telegram.models import ExpenseDraft

pytestmark = pytest.mark.anyio


class FakeExtractor:
    def __init__(self, answer: RawExtraction | None) -> None:
        self.answer = answer
        self.calls: list[str] = []

    async def extract(self, email: EmailMessage) -> RawExtraction | None:
        self.calls.append(email.gmail_id)
        return self.answer


def ingestor(ledger: Ledger, extractor: FakeExtractor | None = None) -> CardEmailIngestor:
    return CardEmailIngestor(
        ledger,
        accounts=CardAccounts.parse("1234=10,9876=20,9876/USD=21", default="99"),
        tz=LIMA,
        extractor=extractor,
    )


def created_payload(fake: FakeFirefly) -> dict:
    post = next(r for r in fake.writes() if r.url.path == "/api/v1/transactions")
    return json.loads(post.content)["transactions"][0]


async def test_template_email_creates_transaction_with_evidence(ledger, fake) -> None:
    extractor = FakeExtractor(None)
    result = await ingestor(ledger, extractor).ingest(load_email("bcp_consumo.eml", "g1"))

    assert result.status is Status.CREATED
    assert extractor.calls == []  # the template was enough
    tx = created_payload(fake)
    assert tx["type"] == "withdrawal"
    assert tx["amount"] == "45.90"
    assert tx["currency_code"] == "PEN"
    assert tx["date"].startswith("2026-12-10T13:23:00-05:00")
    assert tx["description"] == "TANTA LARCOMAR"
    assert tx["destination_name"] == "TANTA LARCOMAR"
    assert tx["source_id"] == "10"  # card 1234
    assert tx["external_id"] == "gmail:g1"
    assert "rfc822msgid" in tx["external_url"]
    assert tx["tags"] == ["gmail", "bcp", "tarjeta-1234"]
    assert "«S/ 45.90»" in tx["notes"] and "Operación: 004512" in tx["notes"]
    # The original email is attached to the journal.
    [attachment] = fake.attachments.values()
    assert attachment["filename"] == "gmail-g1.eml"
    assert attachment["attachable_id"] == fake.split(result.tx_id)["transaction_journal_id"]
    assert b"TANTA LARCOMAR" in next(iter(fake.uploads.values()))


async def test_same_email_twice_is_not_duplicated(ledger, fake) -> None:
    ing = ingestor(ledger)
    first = await ing.ingest(load_email("bcp_consumo.eml", "g1"))
    second = await ing.ingest(load_email("bcp_consumo.eml", "g1"))

    assert first.status is Status.CREATED
    assert second.status is Status.UNCHANGED
    assert second.tx_id == first.tx_id
    assert len(fake.groups) == 1
    assert len(fake.attachments) == 1


async def test_usd_card_charge_goes_to_usd_account(ledger, fake) -> None:
    result = await ingestor(ledger).ingest(load_email("interbank_consumo_usd.eml", "g2"))
    assert result.status is Status.CREATED
    tx = created_payload(fake)
    assert (tx["amount"], tx["currency_code"], tx["source_id"]) == ("15.49", "USD", "21")


async def test_refund_is_a_deposit_into_the_card(ledger, fake) -> None:
    result = await ingestor(ledger).ingest(load_email("bcp_devolucion.eml", "g3"))
    assert result.status is Status.CREATED
    tx = created_payload(fake)
    assert tx["type"] == "deposit"
    assert tx["destination_id"] == "10"
    assert tx["source_name"] == "SAGA FALABELLA"


async def test_promotion_is_ignored_without_claude(ledger, fake) -> None:
    extractor = FakeExtractor(None)
    result = await ingestor(ledger, extractor).ingest(load_email("bcp_promo.eml"))
    assert result.status is Status.IGNORED
    assert extractor.calls == []
    assert fake.writes() == []


async def test_new_layout_falls_back_to_verified_claude(ledger, fake) -> None:
    extractor = FakeExtractor(
        RawExtraction(
            is_card_movement=True,
            kind="purchase",
            amount_quote="S/ 89.50",
            merchant_quote="WONG BENAVIDES",
            date_quote="13/12/2026 a las 19:05",
            card_quote="terminada en 1234",
        )
    )
    result = await ingestor(ledger, extractor).ingest(
        load_email("bcp_consumo_formato_nuevo.eml", "g4")
    )

    assert result.status is Status.CREATED
    tx = created_payload(fake)
    assert tx["amount"] == "89.50"
    assert "gmail-ia" in tx["tags"]
    assert "Lector: claude" in tx["notes"]


async def test_invented_amount_is_never_written(ledger, fake) -> None:
    extractor = FakeExtractor(
        RawExtraction(
            is_card_movement=True,
            kind="purchase",
            amount_quote="S/ 98.50",  # not in the email
            merchant_quote="WONG BENAVIDES",
            date_quote=None,
            card_quote=None,
        )
    )
    result = await ingestor(ledger, extractor).ingest(load_email("bcp_consumo_formato_nuevo.eml"))

    assert result.status is Status.NEEDS_REVIEW
    assert fake.writes() == []


async def test_unknown_format_without_claude_needs_review(ledger, fake) -> None:
    result = await ingestor(ledger, None).ingest(load_email("scotiabank_consumo.eml"))
    assert result.status is Status.NEEDS_REVIEW
    assert fake.writes() == []


async def test_card_email_enriches_the_telegram_entry(ledger, fake) -> None:
    """The user logs lunch by chat; the BCP email for the same charge arrives later."""
    telegram = FireflyLedgerWriter(ledger, source_account_id="10")
    draft = ExpenseDraft(
        draft_id="d",
        chat_id=1,
        message_id=7,
        amount="45.90",
        currency="PEN",
        description="tanta",
        date=date(2026, 12, 10),
        source_text="tanta 45.90",
    )
    written = await telegram.record(draft)
    assert written.outcome is WriteOutcome.CREATED

    result = await ingestor(ledger).ingest(load_email("bcp_consumo.eml", "g1"))

    assert result.status is Status.ENRICHED
    assert result.tx_id == written.tx_id
    assert len(fake.groups) == 1
    split = fake.split(written.tx_id)
    assert split["external_id"] == "telegram:1:7"
    assert "Ref: gmail:g1" in split["notes"]
    assert "gmail" in split["tags"] and "telegram" in split["tags"]
    assert split["destination_name"] == "TANTA LARCOMAR"  # filled in from the email
    assert len(fake.attachments) == 1

    # Processing the same email again finds it through the ref.
    again = await ingestor(ledger).ingest(load_email("bcp_consumo.eml", "g1"))
    assert again.status is Status.UNCHANGED
    assert len(fake.attachments) == 1


async def test_ambiguous_match_writes_nothing(ledger, fake) -> None:
    for _ in range(2):
        fake.add(date=date(2026, 12, 10), amount="45.90", description="x", destination_name="Tanta")
    before = len(fake.writes())

    result = await ingestor(ledger).ingest(load_email("bcp_consumo.eml", "g1"))

    assert result.status is Status.NEEDS_REVIEW
    assert len(result.candidates) == 2
    assert len(fake.writes()) == before


async def test_chat_entry_without_merchant_asks_the_user(ledger, fake) -> None:
    """ "almuerzo 45.90" does not name the shop: the user confirms instead of a guess."""
    gid = fake.add(
        date=date(2026, 12, 10),
        amount="45.90",
        description="almuerzo",
        destination_name="(no name)",
        external_id="telegram:1:8",
    )
    ing = ingestor(ledger)
    email = load_email("bcp_consumo.eml", "g1")

    result = await ing.ingest(email)
    assert result.status is Status.NEEDS_REVIEW
    assert [c["group_id"] for c in result.candidates] == [gid]
    assert fake.writes() == []

    confirmed = await ing.ingest_into(email, gid)
    assert confirmed.status is Status.ENRICHED
    assert fake.split(gid)["destination_name"] == "TANTA LARCOMAR"
    assert "Ref: gmail:g1" in fake.split(gid)["notes"]


async def test_user_says_it_is_a_new_charge(ledger, fake) -> None:
    fake.add(date=date(2026, 12, 10), amount="45.90", description="almuerzo", destination_name=None)
    ing = ingestor(ledger)
    result = await ing.ingest_as_new(load_email("bcp_consumo.eml", "g1"))
    assert result.status is Status.CREATED
    assert len(fake.groups) == 2
