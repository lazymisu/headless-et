"""GmailApi against a mocked Google: token refresh, history, raw messages, Pub/Sub pull."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from headless_et.gmail.api import GmailApi, HistoryExpired, OAuthCredentials, TokenSource

pytestmark = pytest.mark.anyio


class FakeGoogle:
    def __init__(self) -> None:
        self.token_calls = 0
        self.acked: list[str] = []
        self.reject_next_token = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            self.token_calls += 1
            form = dict(x.split("=") for x in request.content.decode().split("&"))
            assert form["grant_type"] == "refresh_token" and form["refresh_token"] == "rt"
            return httpx.Response(200, json={"access_token": f"at{self.token_calls}"})
        if self.reject_next_token:
            self.reject_next_token = False
            return httpx.Response(401, json={"error": {"message": "expired"}})
        assert request.headers["authorization"].startswith("Bearer at")
        path = request.url.path
        if path.endswith("/history"):
            if request.url.params["startHistoryId"] == "1":
                return httpx.Response(
                    404, json={"error": {"message": "Requested entity was not found."}}
                )
            return httpx.Response(
                200,
                json={
                    "history": [
                        {"messagesAdded": [{"message": {"id": "m1"}}]},
                        {"messagesAdded": [{"message": {"id": "m1"}}, {"message": {"id": "m2"}}]},
                    ],
                    "historyId": "99",
                },
            )
        if path.endswith("/messages/m1"):
            raw = base64.urlsafe_b64encode(b"Subject: hola\r\n\r\ncuerpo").decode().rstrip("=")
            return httpx.Response(
                200, json={"id": "m1", "raw": raw, "internalDate": "1765390000000"}
            )
        if path.endswith(":pull"):
            data = base64.b64encode(json.dumps({"historyId": 5}).encode()).decode()
            return httpx.Response(
                200, json={"receivedMessages": [{"ackId": "ack1", "message": {"data": data}}]}
            )
        if path.endswith(":acknowledge"):
            self.acked += json.loads(request.content)["ackIds"]
            return httpx.Response(200, json={})
        return httpx.Response(500)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def setup():
    google = FakeGoogle()
    async with httpx.AsyncClient(transport=httpx.MockTransport(google.handle)) as http:
        tokens = TokenSource(OAuthCredentials("cid", "cs", "rt"), http)
        yield google, GmailApi(tokens, http)


async def test_history_dedupes_ids_and_reuses_token(setup) -> None:
    google, api = setup
    ids, latest = await api.history_message_ids("50")
    assert (ids, latest) == (["m1", "m2"], "99")
    await api.history_message_ids("50")
    assert google.token_calls == 1


async def test_old_history_raises_expired(setup) -> None:
    _, api = setup
    with pytest.raises(HistoryExpired):
        await api.history_message_ids("1")


async def test_raw_message_and_token_refresh_on_401(setup) -> None:
    google, api = setup
    await api.history_message_ids("50")
    google.reject_next_token = True
    raw, internal = await api.message_raw("m1")
    assert raw == b"Subject: hola\r\n\r\ncuerpo"
    assert internal == 1765390000000
    assert google.token_calls == 2


async def test_pubsub_pull_acks(setup) -> None:
    google, api = setup
    payloads = await api.pubsub_pull("projects/p/subscriptions/s")
    assert json.loads(payloads[0]) == {"historyId": 5}
    assert google.acked == ["ack1"]


def test_credentials_file_is_private(tmp_path) -> None:
    path = tmp_path / "secrets" / "token.json"
    OAuthCredentials("cid", "cs", "rt").save(path)
    assert OAuthCredentials.load(path) == OAuthCredentials("cid", "cs", "rt")
    assert path.stat().st_mode & 0o077 == 0
