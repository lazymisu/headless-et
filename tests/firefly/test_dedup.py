from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fake_firefly import FakeFirefly

from headless_et.firefly import (
    DedupConfig,
    FireflyClient,
    Ledger,
    MatchReason,
    NewTransaction,
    Outcome,
    TransactionType,
    merchant_similarity,
    normalize_merchant,
)

pytestmark = pytest.mark.anyio


def tx(**overrides: Any) -> NewTransaction:
    base: dict[str, Any] = {
        "date": date(2026, 12, 10),
        "amount": Decimal("45.90"),
        "description": "Consumo tarjeta",
        "merchant": "Tanta",
    }
    return NewTransaction(**{**base, **overrides})


@pytest.fixture
def ledger(client: FireflyClient) -> Ledger:
    return Ledger(client)


# ------------------------------------------------------------------ merchant matching


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PAYPAL *NETFLIX.COM 1234", "paypal netflix"),
        ("Café Ñandú S.A.C.", "cafe nandu"),
        ("  ", ""),
        (None, ""),
    ],
)
def test_normalize_merchant(raw: str | None, expected: str) -> None:
    assert normalize_merchant(raw) == expected


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("TANTA LARCOMAR", "Tanta", True),
        ("PAYPAL *NETFLIX.COM", "Netflix", True),
        ("Wong Benavides", "WONG BENAVIDES 123", True),
        ("Starbucks", "Tambo", False),
        ("Rappi", "Uber Eats", False),
    ],
)
def test_merchant_similarity(a: str, b: str, same: bool) -> None:
    score = merchant_similarity(a, b)
    assert score is not None
    assert (score >= DedupConfig().merchant_threshold) is same


def test_merchant_similarity_unknown() -> None:
    assert merchant_similarity("(no name)", "Tanta") is None
    assert merchant_similarity(None, "Tanta") is None


# ------------------------------------------------------------------ create-or-enrich


async def test_creates_when_nothing_matches(ledger: Ledger, fake: FakeFirefly) -> None:
    fake.add(date=date(2026, 12, 10), amount="20", description="x", destination_name="Tanta")

    result = await ledger.create_or_enrich(tx())

    assert result.outcome is Outcome.CREATED
    assert result.group is not None
    assert len(fake.groups) == 2


async def test_external_id_match_enriches_without_heuristics(
    ledger: Ledger, fake: FakeFirefly
) -> None:
    gid = fake.add(
        date=date(2026, 12, 1),  # far outside the date window, but the id is authoritative
        amount="99",
        description="Original",
        destination_name="Otro",
        external_id="gmail:abc",
    )

    result = await ledger.create_or_enrich(tx(external_id="gmail:abc", category_name="Comida"))

    assert result.outcome is Outcome.ENRICHED
    assert result.match is not None and result.match.reason is MatchReason.EXTERNAL_ID
    assert fake.split(gid)["category_name"] == "Comida"
    assert fake.split(gid)["amount"].startswith("99")  # never overwritten
    assert len(fake.groups) == 1


async def test_card_email_enriches_chat_entry(ledger: Ledger, fake: FakeFirefly) -> None:
    """User logs a lunch by chat; two days later the card email for the same charge arrives."""
    gid = fake.add(
        date=date(2026, 12, 10),
        amount="45.90",
        description="Almuerzo con el equipo",
        destination_name="Tanta",
        tags=["telegram"],
        notes="Registrado por chat",
    )

    result = await ledger.create_or_enrich(
        tx(
            date=date(2026, 12, 12),
            merchant="TANTA LARCOMAR",
            description="Consumo Visa",
            external_id="gmail:msg-1",
            external_url="https://mail.google.com/mail/u/0/#inbox/msg-1",
            tags=["gmail", "visa"],
            notes="Correo BCP: consumo S/ 45.90",
        )
    )

    assert result.outcome is Outcome.ENRICHED
    split = fake.split(gid)
    assert split["external_id"] == "gmail:msg-1"
    assert split["external_url"].endswith("msg-1")
    assert split["tags"] == ["telegram", "gmail", "visa"]
    assert split["notes"] == "Registrado por chat\n\nCorreo BCP: consumo S/ 45.90"
    assert split["description"] == "Almuerzo con el equipo"
    assert split["destination_name"] == "Tanta"
    assert len(fake.groups) == 1


async def test_unchanged_when_evidence_already_present(ledger: Ledger, fake: FakeFirefly) -> None:
    fake.add(
        date=date(2026, 12, 10),
        amount="45.90",
        description="x",
        destination_name="Tanta",
        tags=["gmail"],
        external_id="gmail:1",
    )

    result = await ledger.create_or_enrich(tx(external_id="gmail:1", tags=["gmail"]))

    assert result.outcome is Outcome.UNCHANGED
    assert fake.writes() == []


async def test_different_external_ids_are_different_charges(
    ledger: Ledger, fake: FakeFirefly
) -> None:
    """Two coffees, same price, same shop, same day, two separate card emails."""
    fake.add(
        date=date(2026, 12, 10),
        amount="45.90",
        description="x",
        destination_name="Tanta",
        external_id="gmail:1",
    )

    result = await ledger.create_or_enrich(tx(external_id="gmail:2"))

    assert result.outcome is Outcome.CREATED
    assert len(fake.groups) == 2


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("amount", "45.91"),
        ("date", date(2026, 12, 14)),  # 4 days > default window of 3
        ("destination_name", "Starbucks"),
        ("type", "deposit"),
    ],
)
async def test_no_match_when_a_key_field_differs(
    ledger: Ledger, fake: FakeFirefly, field: str, value: Any
) -> None:
    seed: dict[str, Any] = {
        "date": date(2026, 12, 10),
        "amount": "45.90",
        "description": "x",
        "destination_name": "Tanta",
    }
    seed[field] = value
    fake.add(**seed)

    result = await ledger.create_or_enrich(tx())

    assert result.outcome is Outcome.CREATED


async def test_foreign_currency_amount_matches(ledger: Ledger, fake: FakeFirefly) -> None:
    gid = fake.add(
        date=date(2026, 12, 10),
        amount="56.10",
        currency_code="PEN",
        foreign_amount="15.49",
        foreign_currency_code="USD",
        description="Netflix",
        destination_name="PAYPAL *NETFLIX.COM",
    )

    result = await ledger.create_or_enrich(
        tx(amount=Decimal("15.49"), currency_code="USD", merchant="Netflix", tags=["gmail"])
    )

    assert result.outcome is Outcome.ENRICHED
    assert fake.split(gid)["tags"] == ["gmail"]


async def test_ambiguous_when_two_candidates_tie(ledger: Ledger, fake: FakeFirefly) -> None:
    for _ in range(2):
        fake.add(date=date(2026, 12, 10), amount="45.90", description="x", destination_name="Tanta")

    result = await ledger.create_or_enrich(tx(tags=["gmail"]))

    assert result.outcome is Outcome.AMBIGUOUS
    assert len(result.candidates) == 2
    assert fake.writes() == []


async def test_closer_and_better_named_candidate_wins(ledger: Ledger, fake: FakeFirefly) -> None:
    exact = fake.add(
        date=date(2026, 12, 10), amount="45.90", description="x", destination_name="Tanta"
    )
    fake.add(
        date=date(2026, 12, 8), amount="45.90", description="x", destination_name="Tanta Express"
    )

    result = await ledger.create_or_enrich(tx(category_name="Restaurantes"))

    assert result.outcome is Outcome.ENRICHED
    assert result.group is not None and result.group.id == exact


async def test_unknown_merchant_is_ambiguous_by_default(ledger: Ledger, fake: FakeFirefly) -> None:
    gid = fake.add(
        date=date(2026, 12, 10), amount="45.90", description="Gasto", destination_name="(no name)"
    )

    result = await ledger.create_or_enrich(tx())
    assert result.outcome is Outcome.AMBIGUOUS
    assert [c.group.id for c in result.candidates] == [gid]

    # The agent asks the user, who confirms it is the same movement.
    confirmed = await ledger.enrich(result.candidates[0], tx())
    assert confirmed.outcome is Outcome.ENRICHED
    assert fake.split(gid)["destination_name"] == "Tanta"


async def test_unknown_merchant_auto_match_when_configured(
    client: FireflyClient, fake: FakeFirefly
) -> None:
    gid = fake.add(
        date=date(2026, 12, 10), amount="45.90", description="Gasto", destination_name="(no name)"
    )
    ledger = Ledger(client, DedupConfig(auto_match_unknown_merchant=True))

    result = await ledger.create_or_enrich(tx())

    assert result.outcome is Outcome.ENRICHED
    assert fake.split(gid)["destination_name"] == "Tanta"


async def test_description_used_when_merchant_missing(ledger: Ledger, fake: FakeFirefly) -> None:
    gid = fake.add(
        date=date(2026, 12, 10), amount="45.90", description="Uber viaje", destination_name=None
    )

    result = await ledger.create_or_enrich(
        tx(merchant=None, description="UBER VIAJE", tags=["gmail"])
    )

    assert result.outcome is Outcome.ENRICHED
    assert result.group is not None and result.group.id == gid


async def test_search_window_and_type_sent_to_firefly(ledger: Ledger, fake: FakeFirefly) -> None:
    await ledger.create_or_enrich(tx(type=TransactionType.DEPOSIT))

    listing = next(r for r in fake.requests if r.url.path == "/api/v1/transactions")
    assert listing.method == "GET"
    assert listing.url.params["start"] == "2026-12-07"
    assert listing.url.params["end"] == "2026-12-13"
    assert listing.url.params["type"] == "deposit"
    created = json.loads(fake.writes()[0].content)["transactions"][0]
    assert created["source_name"] == "Tanta"


# ------------------------------------------------------------------ ids across sources


async def test_other_source_id_does_not_block_merge(ledger: Ledger, fake: FakeFirefly) -> None:
    """A chat entry (telegram id) and the card email (gmail id) for one charge become one."""
    gid = fake.add(
        date=date(2026, 12, 10),
        amount="45.90",
        description="Almuerzo",
        destination_name="Tanta",
        external_id="telegram:1:7",
        notes="Telegram: almuerzo tanta 45.90",
    )

    result = await ledger.create_or_enrich(tx(external_id="gmail:msg-1", notes="Correo BCP"))

    assert result.outcome is Outcome.ENRICHED
    split = fake.split(gid)
    assert split["external_id"] == "telegram:1:7"  # the first id stays
    assert split["notes"] == "Telegram: almuerzo tanta 45.90\n\nCorreo BCP\n\nRef: gmail:msg-1"
    assert len(fake.groups) == 1


async def test_same_source_other_id_is_another_charge(ledger: Ledger, fake: FakeFirefly) -> None:
    """Two Telegram messages for two identical coffees are two expenses."""
    fake.add(
        date=date(2026, 12, 10),
        amount="45.90",
        description="x",
        destination_name="Tanta",
        external_id="telegram:1:7",
    )

    result = await ledger.create_or_enrich(tx(external_id="telegram:1:8"))

    assert result.outcome is Outcome.CREATED
    assert len(fake.groups) == 2


async def test_ref_in_notes_blocks_same_source(ledger: Ledger, fake: FakeFirefly) -> None:
    """Chat entry already merged with card email 1; card email 2 (same price) is a new charge."""
    fake.add(
        date=date(2026, 12, 10),
        amount="45.90",
        description="x",
        destination_name="Tanta",
        external_id="telegram:1:7",
        notes="Ref: gmail:msg-1",
    )

    result = await ledger.create_or_enrich(tx(external_id="gmail:msg-2"))

    assert result.outcome is Outcome.CREATED
    assert len(fake.groups) == 2


async def test_ref_in_notes_is_an_exact_match(ledger: Ledger, fake: FakeFirefly) -> None:
    """Re-processing card email 1 finds the transaction it was merged into, even renamed."""
    gid = fake.add(
        date=date(2026, 12, 10),
        amount="45.90",
        description="x",
        destination_name="Renombrado por el usuario",
        external_id="telegram:1:7",
        notes="Correo BCP\n\nRef: gmail:msg-1",
    )

    result = await ledger.create_or_enrich(tx(external_id="gmail:msg-1", notes="Correo BCP"))

    assert result.outcome is Outcome.UNCHANGED
    assert result.match is not None and result.match.reason is MatchReason.EXTERNAL_ID
    assert result.group is not None and result.group.id == gid
    assert fake.writes() == []
