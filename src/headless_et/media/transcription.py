"""Voice note -> text, through any OpenAI-compatible ``/audio/transcriptions`` endpoint.

The same client covers both deployments:

* ``TRANSCRIPTION_PROVIDER=openai``: OpenAI's hosted Whisper (needs ``TRANSCRIPTION_API_KEY``).
* ``TRANSCRIPTION_PROVIDER=local``: the ``whisper`` container in docker-compose (Speaches,
  faster-whisper), which serves the same API on the private network, no key needed.
"""

from __future__ import annotations

from typing import Protocol

import httpx

MAX_AUDIO_BYTES = 25 * 1024 * 1024  # OpenAI's limit; also a sane cap for the local server.


class TranscriptionError(Exception):
    pass


class Transcriber(Protocol):
    async def transcribe(self, audio: bytes, filename: str, mime_type: str) -> str: ...


class OpenAICompatibleTranscriber:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str,
        model: str,
        api_key: str = "",
        language: str | None = "es",
    ) -> None:
        self._client = client
        self._url = base_url.rstrip("/") + "/audio/transcriptions"
        self._model = model
        self._api_key = api_key
        self._language = language

    async def transcribe(self, audio: bytes, filename: str, mime_type: str) -> str:
        if len(audio) > MAX_AUDIO_BYTES:
            raise TranscriptionError("audio too large")
        # Every supported server answers JSON with a "text" field by default.
        data: dict[str, str | list[str]] = {"model": self._model}
        if self._language:
            # OpenAI's gpt-transcribe takes a list of language hints; Whisper models take one.
            if self._model.startswith("gpt-transcribe"):
                data["languages[]"] = [self._language]
            else:
                data["language"] = self._language
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        try:
            resp = await self._client.post(
                self._url,
                data=data,
                files={"file": (filename, audio, mime_type)},
                headers=headers,
            )
            resp.raise_for_status()
            text = resp.json().get("text")
        except (httpx.HTTPError, ValueError) as exc:
            raise TranscriptionError(str(exc)) from exc
        if not isinstance(text, str):
            raise TranscriptionError("response without text")
        return text.strip()
