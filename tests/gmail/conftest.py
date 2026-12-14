from __future__ import annotations

import sys
from collections.abc import AsyncIterator
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from headless_et.firefly import FireflyClient, Ledger
from headless_et.gmail.mime import parse_email
from headless_et.gmail.models import EmailMessage

sys.path.insert(0, str(Path(__file__).parents[1] / "firefly"))
from fake_firefly import FakeFirefly

FIXTURES = Path(__file__).parent / "fixtures"
LIMA = ZoneInfo("America/Lima")


def load_email(name: str, gmail_id: str | None = None) -> EmailMessage:
    return parse_email((FIXTURES / name).read_bytes(), gmail_id=gmail_id or name.split(".")[0])


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def fake() -> FakeFirefly:
    return FakeFirefly()


@pytest.fixture
async def ledger(fake: FakeFirefly) -> AsyncIterator[Ledger]:
    async with FireflyClient(
        "http://firefly.test", "token", retry_backoff=0, transport=httpx.MockTransport(fake.handle)
    ) as client:
        yield Ledger(client)
