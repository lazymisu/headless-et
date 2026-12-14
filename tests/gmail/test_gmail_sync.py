"""History sync, sender filter, retries and the push endpoint."""

from __future__ import annotations

import fakeredis
import pytest
from conftest import FIXTURES
from fastapi import FastAPI
from fastapi.testclient import TestClient

from headless_et.gmail import CardAccounts, CardEmailIngestor, Status
from headless_et.gmail.api import HistoryExpired
from headless_et.gmail.router import build_gmail_router
from headless_et.gmail.state import GmailState
from headless_et.gmail.sync import GmailSync, search_query, sender_allowed, sender_allowlist
from headless_et.gmail.templates import DEFAULT_TEMPLATES

pytestmark = pytest.mark.anyio

PERSONAL = b"""From: Mama <mama@example.com>
Subject: Almuerzo del domingo
Message-ID: <m1@example.com>
Content-Type: text/plain; charset=utf-8

Te debo S/ 45.90 del almuerzo.
"""


class FakeGmail:
    def __init__(self) -> None:
        self.messages: dict[str, bytes] = {}
        self.history: list[str] = []  # ids in arrival order; history id = index
        self.raw_reads: list[str] = []
        self.list_queries: list[str] = []
        self.expired = False

    def deliver(self, gmail_id: str, raw: bytes) -> None:
        self.messages[gmail_id] = raw
        self.history.append(gmail_id)

    async def profile_history_id(self) -> str:
        return str(len(self.history))

    async def list_message_ids(self, query: str, *, max_results: int = 500) -> list[str]:
        self.list_queries.append(query)
        newest_first = list(reversed(self.history))
        return [i for i in newest_first if b"notificacionesbcp" in self.messages[i]]

    async def history_message_ids(self, start: str) -> tuple[list[str], str]:
        if self.expired:
            raise HistoryExpired(404, "too old")
        return self.history[int(start) :], str(len(self.history))

    async def message_sender(self, gmail_id: str) -> str:
        for line in self.messages[gmail_id].splitlines():
            if line.lower().startswith(b"from:"):
                return line[5:].decode().strip()
        return ""

    async def message_raw(self, gmail_id: str) -> tuple[bytes, int | None]:
        self.raw_reads.append(gmail_id)
        return self.messages[gmail_id], None


class FlakyIngestor:
    """Wraps the real ingestor and fails the first ``failures`` calls (Firefly down)."""

    def __init__(self, inner: CardEmailIngestor, failures: int) -> None:
        self.inner = inner
        self.failures = failures

    async def ingest(self, email):
        if self.failures:
            self.failures -= 1
            raise ConnectionError("firefly down")
        return await self.inner.ingest(email)


@pytest.fixture
def gmail() -> FakeGmail:
    return FakeGmail()


@pytest.fixture
def state() -> GmailState:
    return GmailState(fakeredis.FakeAsyncRedis())


def make_sync(gmail, state, ledger, *, failures: int = 0) -> GmailSync:
    from conftest import LIMA

    ingestor = CardEmailIngestor(ledger, accounts=CardAccounts({}, "1"), tz=LIMA)
    return GmailSync(
        gmail,  # type: ignore[arg-type]
        state,
        FlakyIngestor(ingestor, failures) if failures else ingestor,  # type: ignore[arg-type]
        allowlist=sender_allowlist(DEFAULT_TEMPLATES, ["@scotiabank.com.pe"]),
    )


def test_sender_allowlist() -> None:
    allow = sender_allowlist(DEFAULT_TEMPLATES, ["alertas@otro.pe"])
    assert sender_allowed("notificaciones@notificacionesbcp.com.pe", allow)
    assert sender_allowed("x@mail.netinterbank.com.pe", allow)  # subdomain
    assert sender_allowed("alertas@otro.pe", allow)
    assert not sender_allowed("ventas@otro.pe", allow)
    assert not sender_allowed("bcp@phishing-notificacionesbcp.com.pe", allow)
    assert search_query(["@bcp.com.pe", "a@b.pe"], 7) == "from:(bcp.com.pe OR a@b.pe) newer_than:7d"


async def test_first_sync_scans_then_follows_history(gmail, state, ledger, fake) -> None:
    gmail.deliver("a", (FIXTURES / "bcp_consumo.eml").read_bytes())
    sync = make_sync(gmail, state, ledger)

    results = await sync.sync()
    assert [r.status for r in results] == [Status.CREATED]
    assert gmail.list_queries and "notificacionesbcp.com.pe" in gmail.list_queries[0]
    assert await state.history_id() == "1"

    gmail.deliver("b", PERSONAL)
    gmail.deliver("c", (FIXTURES / "interbank_consumo_usd.eml").read_bytes())
    results = await sync.sync()

    assert [r.gmail_id for r in results] == ["c"]
    assert "b" not in gmail.raw_reads  # a personal email is never read
    assert len(gmail.list_queries) == 1  # incremental: history, no rescan
    assert len(fake.groups) == 2

    assert await sync.sync() == []  # nothing new


async def test_failed_message_is_retried(gmail, state, ledger, fake) -> None:
    gmail.deliver("a", (FIXTURES / "bcp_consumo.eml").read_bytes())
    sync = make_sync(gmail, state, ledger, failures=1)

    assert await sync.sync() == []
    assert await state.retry_ids() == ["a"]
    assert fake.groups == {}

    results = await sync.sync()  # history has nothing new, but "a" is retried
    assert [r.status for r in results] == [Status.CREATED]
    assert await state.retry_ids() == []


async def test_expired_history_rescans_without_duplicates(gmail, state, ledger, fake) -> None:
    gmail.deliver("a", (FIXTURES / "bcp_consumo.eml").read_bytes())
    sync = make_sync(gmail, state, ledger)
    await sync.sync()

    gmail.expired = True
    gmail.deliver("d", (FIXTURES / "bcp_devolucion.eml").read_bytes())
    results = await sync.sync()

    assert [r.gmail_id for r in results] == ["d"]  # "a" is already done
    assert len(fake.groups) == 2


async def test_unreadable_email_goes_to_review_queue(gmail, state, ledger, fake) -> None:
    gmail.deliver("s", (FIXTURES / "scotiabank_consumo.eml").read_bytes())
    await state.set_history_id("0")
    sync = make_sync(gmail, state, ledger)  # no Claude extractor configured

    [result] = await sync.sync()

    assert result.status is Status.NEEDS_REVIEW
    [item] = await state.reviews()
    assert item["gmail_id"] == "s"
    assert "formato desconocido" in item["detail"]
    assert fake.writes() == []


async def test_resolve_review_as_new(gmail, state, ledger, fake) -> None:
    gmail.deliver("a", (FIXTURES / "bcp_consumo.eml").read_bytes())
    sync = make_sync(gmail, state, ledger)
    result = await sync.resolve("a", None)
    assert result.status is Status.CREATED
    assert await state.is_done("a")


def test_push_endpoint_checks_token() -> None:
    woken: list[bool] = []

    class Worker:
        def notify(self) -> None:
            woken.append(True)

    app = FastAPI()
    app.include_router(build_gmail_router("s3cret"))
    app.state.gmail_worker = Worker()
    client = TestClient(app)

    assert client.post("/gmail/pubsub?token=nope", json={}).status_code == 403
    assert client.post("/gmail/pubsub", json={}).status_code == 403
    assert woken == []
    assert client.post("/gmail/pubsub?token=s3cret", json={}).status_code == 204
    assert woken == [True]
