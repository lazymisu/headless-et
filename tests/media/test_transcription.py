import httpx
import pytest

from headless_et.config import Settings
from headless_et.media.transcription import OpenAICompatibleTranscriber, TranscriptionError

pytestmark = pytest.mark.anyio


async def test_posts_multipart_with_model_language_and_key():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = request.content
        return httpx.Response(200, json={"text": " Almuerzo 25 soles. "})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        stt = OpenAICompatibleTranscriber(
            http, base_url="https://api.openai.com/v1/", model="whisper-1", api_key="k"
        )
        text = await stt.transcribe(b"OggS-fake", "nota.ogg", "audio/ogg")
    assert text == "Almuerzo 25 soles."
    assert seen["url"] == "https://api.openai.com/v1/audio/transcriptions"
    assert seen["auth"] == "Bearer k"
    assert b'name="model"\r\n\r\nwhisper-1' in seen["body"]
    assert b'name="language"\r\n\r\nes' in seen["body"]
    assert b'filename="nota.ogg"' in seen["body"]


async def test_gpt_transcribe_gets_language_list():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.content
        return httpx.Response(200, json={"text": "taxi 18 soles", "languages": [{"code": "es"}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        stt = OpenAICompatibleTranscriber(
            http, base_url="https://api.openai.com/v1", model="gpt-transcribe", api_key="k"
        )
        assert await stt.transcribe(b"x", "a.ogg", "audio/ogg") == "taxi 18 soles"
    assert b'name="languages[]"\r\n\r\nes' in seen["body"]
    assert b'name="language"\r\n' not in seen["body"]


async def test_local_server_needs_no_key_and_errors_are_wrapped():
    def handler(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        stt = OpenAICompatibleTranscriber(http, base_url="http://whisper:8000/v1", model="m")
        with pytest.raises(TranscriptionError):
            await stt.transcribe(b"x", "a.ogg", "audio/ogg")


def _settings(**overrides) -> Settings:
    """Settings isolated from the developer's .env and environment variables."""
    base = {
        "transcription_provider": "off",
        "transcription_base_url": "",
        "transcription_api_key": "",
        "transcription_model": "",
    }
    return Settings(_env_file=None, **{**base, **overrides})


def test_provider_selection_from_env():
    assert _settings(transcription_provider="off").transcription_config is None
    # OpenAI without a key stays off rather than failing at the first voice note.
    assert _settings(transcription_provider="openai").transcription_config is None
    assert _settings(
        transcription_provider="openai", transcription_api_key="k"
    ).transcription_config == ("https://api.openai.com/v1", "gpt-transcribe")
    assert _settings(transcription_provider="local").transcription_config == (
        "http://whisper:8000/v1",
        "Systran/faster-whisper-small",
    )
    assert _settings(
        transcription_provider="LOCAL",
        transcription_base_url="http://pc:9000/v1",
        transcription_model="Systran/faster-whisper-medium",
    ).transcription_config == ("http://pc:9000/v1", "Systran/faster-whisper-medium")
