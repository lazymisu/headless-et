from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest
from fake_firefly import FakeFirefly

from headless_et.firefly import FireflyClient


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def fake() -> FakeFirefly:
    return FakeFirefly()


@pytest.fixture
async def client(fake: FakeFirefly) -> AsyncIterator[FireflyClient]:
    async with FireflyClient(
        "http://firefly.test",
        "token",
        retry_backoff=0,
        transport=httpx.MockTransport(fake.handle),
    ) as c:
        yield c
