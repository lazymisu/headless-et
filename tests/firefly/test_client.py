from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import httpx
import pytest
from fake_firefly import FakeFirefly

from headless_et.firefly import (
    FireflyClient,
    FireflyConnectionError,
    FireflyDuplicateError,
    FireflyError,
    FireflyNotFoundError,
    NewTransaction,
    TransactionType,
)

pytestmark = pytest.mark.anyio


async def test_create_sends_typed_payload_and_parses_response(
    client: FireflyClient, fake: FakeFirefly
) -> None:
    tx = NewTransaction(
        date=date(2026, 12, 10),
        amount=Decimal("45.90"),
        description="Almuerzo",
        merchant="Tanta",
        source_name="Visa BCP",
        category_name="Restaurantes",
        tags=["telegram"],
        external_id="tg:123",
    )
    group = await client.create_transaction(tx)

    body = json.loads(fake.writes()[0].content)
    assert body["error_if_duplicate_hash"] is True
    split = body["transactions"][0]
    assert split["amount"] == "45.90"
    assert split["destination_name"] == "Tanta"
    assert split["source_name"] == "Visa BCP"
    assert "budget_id" not in split  # unset fields are not sent

    assert group.first.amount == Decimal("45.90")
    assert group.first.counterparty == "Tanta"
    assert group.first.type is TransactionType.WITHDRAWAL
    assert fake.requests[0].headers["Authorization"] == "Bearer token"


async def test_deposit_merchant_goes_to_source(client: FireflyClient, fake: FakeFirefly) -> None:
    tx = NewTransaction(
        type=TransactionType.DEPOSIT,
        date=date(2026, 12, 1),
        amount=Decimal("3000"),
        description="Sueldo",
        merchant="Empresa SAC",
        destination_name="Cuenta sueldo",
    )
    await client.create_transaction(tx)
    split = json.loads(fake.writes()[0].content)["transactions"][0]
    assert split["source_name"] == "Empresa SAC"
    assert split["destination_name"] == "Cuenta sueldo"


async def test_duplicate_hash_raises_typed_error(client: FireflyClient, fake: FakeFirefly) -> None:
    fake.add(date=date(2026, 12, 10), amount="10", description="Cafe")
    with pytest.raises(FireflyDuplicateError) as info:
        await client.create_transaction(
            NewTransaction(date=date(2026, 12, 10), amount=Decimal("10"), description="Cafe")
        )
    assert info.value.status_code == 422
    assert "transactions.0.description" in info.value.errors


async def test_not_found(client: FireflyClient) -> None:
    with pytest.raises(FireflyNotFoundError):
        await client.get_transaction("999")


async def test_iter_transactions_follows_pagination(
    client: FireflyClient, fake: FakeFirefly
) -> None:
    for day in range(1, 6):
        fake.add(date=date(2026, 12, day), amount="1", description=f"t{day}")
    fake.add(date=date(2026, 11, 1), amount="1", description="out of range")

    groups = [g async for g in client.iter_transactions(date(2026, 12, 1), date(2026, 12, 31))]

    assert sorted(g.first.description for g in groups) == ["t1", "t2", "t3", "t4", "t5"]
    pages = [r.url.params["page"] for r in fake.requests]
    assert pages == ["1", "2", "3"]


@pytest.mark.parametrize(
    ("external_id", "query"),
    [
        ("gmail:18c2f0a", 'external_id_is:"gmail:18c2f0a"'),
        # Firefly does not unescape backslashes in a quoted value: search by a safe fragment.
        ("bcp\\2026\\op-991", 'external_id_contains:"op-991"'),
        ('gmail:"quoted"-id', 'external_id_contains:"gmail:"'),
    ],
)
async def test_find_by_external_id_handles_unsafe_characters(
    client: FireflyClient, fake: FakeFirefly, external_id: str, query: str
) -> None:
    target = fake.add(date=date(2026, 12, 1), amount="5", description="a", external_id=external_id)
    # Shares the searched fragment but is a different id: must be filtered out locally.
    fake.add(date=date(2026, 12, 1), amount="5", description="b", external_id=external_id + "x")

    groups = await client.find_by_external_id(external_id)

    assert [g.id for g in groups] == [target]
    assert fake.requests[0].url.params["query"] == query


async def test_find_by_external_id_reads_every_search_page(
    client: FireflyClient, fake: FakeFirefly
) -> None:
    # All six share the searched fragment "statement-2026"; the fake serves 2 per page.
    for n in range(5):
        fake.add(
            date=date(2026, 12, 1), amount="5", description="x", external_id=f"statement-2026\\{n}"
        )
    target = fake.add(
        date=date(2026, 12, 1), amount="5", description="t", external_id="statement-2026\\9"
    )

    groups = await client.find_by_external_id("statement-2026\\9")

    assert [g.id for g in groups] == [target]
    assert [r.url.params["page"] for r in fake.requests] == ["1", "2", "3"]


async def test_find_by_external_id_without_searchable_fragment(
    client: FireflyClient, fake: FakeFirefly
) -> None:
    assert await client.find_by_external_id('\\"') == []
    assert fake.requests == []


# ------------------------------------------------------------------ retries


@pytest.mark.parametrize(
    "fault",
    [
        httpx.ConnectError("connection refused"),
        httpx.RemoteProtocolError("Server disconnected without sending a response."),
        httpx.ReadError("connection reset by peer"),
        502,
        503,
    ],
)
async def test_get_retries_while_firefly_restarts(
    client: FireflyClient, fake: FakeFirefly, fault: Exception | int
) -> None:
    gid = fake.add(date=date(2026, 12, 1), amount="5", description="a")
    fake.faults = [fault, fault]

    group = await client.get_transaction(gid)

    assert group.id == gid
    assert len(fake.requests) == 3


async def test_gives_up_after_max_retries(client: FireflyClient, fake: FakeFirefly) -> None:
    fake.faults = [httpx.ConnectError("down")] * 10

    with pytest.raises(FireflyConnectionError):
        await client.get_transaction("1")
    assert len(fake.requests) == 4  # first try + 3 retries


async def test_post_retried_only_if_never_sent(client: FireflyClient, fake: FakeFirefly) -> None:
    new = NewTransaction(date=date(2026, 12, 1), amount=Decimal("5"), description="a")

    fake.faults = [httpx.ConnectError("refused")]
    await client.create_transaction(new)
    assert len(fake.groups) == 1

    # The request may have reached Firefly: resending could create it twice.
    fake.faults = [httpx.RemoteProtocolError("disconnected")]
    with pytest.raises(FireflyConnectionError):
        await client.create_transaction(new.model_copy(update={"description": "b"}))
    fake.faults = [503]
    with pytest.raises(FireflyError):
        await client.create_transaction(new.model_copy(update={"description": "c"}))
    assert len(fake.groups) == 1


async def test_retry_backoff_grows(fake: FakeFirefly, monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("headless_et.firefly.client.asyncio.sleep", fake_sleep)
    fake.faults = [503, 503, 503]
    gid = fake.add(date=date(2026, 12, 1), amount="5", description="a")
    async with FireflyClient(
        "http://firefly.test", "t", retry_backoff=0.5, transport=httpx.MockTransport(fake.handle)
    ) as c:
        await c.get_transaction(gid)

    assert sleeps == [0.5, 1.0, 2.0]


async def test_update_only_sends_changes(client: FireflyClient, fake: FakeFirefly) -> None:
    gid = fake.add(date=date(2026, 12, 1), amount="5", description="a")
    journal = fake.split(gid)["transaction_journal_id"]

    group = await client.update_transaction(gid, journal, {"category_name": "Comida"})

    body = json.loads(fake.writes()[0].content)
    assert body["transactions"] == [{"transaction_journal_id": journal, "category_name": "Comida"}]
    assert group.first.category_name == "Comida"
    assert group.first.description == "a"


async def test_upload_attachment_creates_then_uploads(
    client: FireflyClient, fake: FakeFirefly
) -> None:
    ref = await client.upload_attachment("7", "recibo.jpg", b"\xff\xd8jpeg", title="Recibo")

    assert fake.attachments[ref.id]["attachable_type"] == "TransactionJournal"
    assert fake.attachments[ref.id]["attachable_id"] == "7"
    assert fake.uploads[ref.id] == b"\xff\xd8jpeg"
    assert fake.requests[1].headers["Content-Type"] == "application/octet-stream"


async def test_link_transactions(client: FireflyClient, fake: FakeFirefly) -> None:
    link = await client.link_transactions("1", "10", "11", notes="mismo gasto")
    assert (link.inward_id, link.outward_id) == ("10", "11")
    assert fake.links[0]["notes"] == "mismo gasto"
