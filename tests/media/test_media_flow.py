"""Photo / voice note -> draft -> confirmation, through the real Telegram webhook flow."""

import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import fakeredis
import pytest
from conftest import load_extraction
from fastapi import FastAPI
from fastapi.testclient import TestClient

from headless_et.media import MediaIngestor
from headless_et.media.receipts import ReceiptExtractionError
from headless_et.media.transcription import TranscriptionError
from headless_et.telegram.drafts import DraftStore
from headless_et.telegram.router import build_telegram_router
from headless_et.telegram.service import TelegramExpenseService
from headless_et.telegram.settings import TelegramSettings

sys.path.insert(0, str(Path(__file__).parents[1] / "telegram"))
from test_telegram_flow import CHAT, SECRET, FakeAgent, FakeBot, FakeLedger, tap

PHOTO_SIZES = [
    {"file_id": "small", "file_size": 1_000, "width": 90, "height": 160},
    {"file_id": "big", "file_size": 90_000, "width": 720, "height": 1280},
]


class FakeFiles:
    def __init__(self):
        self.downloaded = []

    async def download(self, file_id):
        self.downloaded.append(file_id)
        return b"\xff\xd8 receipt bytes" if file_id != "voice1" else b"OggS voice bytes"


class FakeExtractor:
    def __init__(self, fixture="receipt_tambo.json", error=None):
        self.fixture, self.error, self.calls = fixture, error, []

    async def extract(self, image, media_type, *, hint=None):
        self.calls.append((image, media_type, hint))
        if self.error:
            raise self.error
        return load_extraction(self.fixture)


class FakeTranscriber:
    def __init__(self, text="Almuerzo 25 soles ayer.", error=None):
        self.text, self.error, self.calls = text, error, []

    async def transcribe(self, audio, filename, mime_type):
        self.calls.append((filename, mime_type))
        if self.error:
            raise self.error
        return self.text


@pytest.fixture
def make_env():
    def build(*, extractor=None, transcriber=None, media=True, agent=None):
        bot, ledger, files = FakeBot(), FakeLedger(), FakeFiles()
        ingestor = (
            MediaIngestor(
                files,
                receipts=extractor or FakeExtractor(),
                transcriber=transcriber or FakeTranscriber(),
                default_currency="PEN",
            )
            if media
            else None
        )
        service = TelegramExpenseService(
            settings=TelegramSettings(
                bot_token="t", webhook_secret=SECRET, allowed_chat_ids=frozenset({CHAT})
            ),
            bot=bot,
            drafts=DraftStore(fakeredis.FakeAsyncRedis(), ttl_seconds=60),
            ledger=ledger,
            today=lambda: date(2026, 12, 13),
            agent=agent,
            media=ingestor,
        )
        app = FastAPI()
        app.include_router(build_telegram_router(webhook_secret=SECRET, service=service))
        client = TestClient(app)
        counter = iter(range(1, 10_000))

        def post(update):
            body = {"update_id": next(counter), **update}
            headers = {"X-Telegram-Bot-Api-Secret-Token": SECRET}
            return client.post("/telegram/webhook", json=body, headers=headers)

        return post, bot, ledger, files

    return build


def photo_msg(message_id=10, caption=None, chat=CHAT):
    msg = {"message_id": message_id, "chat": {"id": chat}, "photo": PHOTO_SIZES}
    if caption:
        msg["caption"] = caption
    return {"message": msg}


def voice_msg(message_id=20):
    return {
        "message": {
            "message_id": message_id,
            "chat": {"id": CHAT},
            "voice": {"file_id": "voice1", "duration": 3, "mime_type": "audio/ogg"},
        }
    }


def last_draft_button(bot):
    return bot.edits[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]


def test_receipt_photo_becomes_draft_then_expense(make_env):
    post, bot, ledger, files = make_env()
    post(photo_msg(message_id=10))

    assert bot.sent[-1]["text"].startswith("📷 Leyendo")
    assert files.downloaded == ["big"]  # the largest size Telegram sent
    draft_text = bot.edits[-1]["text"]
    assert "¿Registro este gasto?" in draft_text
    assert "S/ 23.60" in draft_text and "12/12/2026" in draft_text
    assert "Sandwich triple" in draft_text
    assert "revisa monto y fecha" in draft_text
    assert ledger.written == {}  # nothing is written from a photo without confirmation

    post(tap(last_draft_button(bot)))
    ((_id, draft),) = ledger.written.values()
    assert draft.amount == Decimal("23.60") and draft.currency == "PEN"
    assert draft.merchant == "Tambo+ Miraflores" and draft.description == "Tambo+ Miraflores"
    assert draft.source == "photo" and draft.tags == ["telegram", "recibo"]
    assert draft.external_id == f"telegram:{CHAT}:10"
    assert draft.evidence.file_id == "big" and draft.evidence.mime_type == "image/jpeg"
    assert bot.edits[-1]["text"].startswith("Registrado ✅")


def test_caption_is_used_as_description_and_hint(make_env):
    extractor = FakeExtractor()
    post, bot, _ledger, _ = make_env(extractor=extractor)
    post(photo_msg(caption="snacks oficina"))
    assert extractor.calls[0][2] == "snacks oficina"
    assert "Gasto: snacks oficina" in bot.edits[-1]["text"]
    assert "Comercio: Tambo+ Miraflores" in bot.edits[-1]["text"]


def test_inconsistent_receipt_shows_warnings(make_env):
    post, bot, _, _ = make_env(extractor=FakeExtractor("receipt_misread_total.json"))
    post(photo_msg())
    text = bot.edits[-1]["text"]
    assert "⚠️ Los importes no cuadran" in text
    assert "S/ 86.00" in text  # shown as read, for the user to check against the photo


def test_image_sent_as_file_is_read(make_env):
    extractor = FakeExtractor()
    post, bot, _, files = make_env(extractor=extractor)
    doc = {"file_id": "doc1", "file_name": "boleta.png", "mime_type": "image/png"}
    post({"message": {"message_id": 11, "chat": {"id": CHAT}, "document": doc}})
    assert files.downloaded == ["doc1"]
    assert extractor.calls[0][1] == "image/png"
    assert "¿Registro este gasto?" in bot.edits[-1]["text"]


@pytest.mark.parametrize(
    ("extractor", "expected"),
    [
        (FakeExtractor("not_a_receipt.json"), "No parece un recibo"),
        (FakeExtractor(error=ReceiptExtractionError("refusal")), "No pude leer el recibo"),
        (FakeExtractor(error=RuntimeError("boom")), "Algo falló"),
    ],
)
def test_unreadable_photo_creates_no_draft(make_env, extractor, expected):
    post, bot, ledger, _ = make_env(extractor=extractor)
    post(photo_msg())
    assert expected in bot.edits[-1]["text"]
    assert bot.edits[-1]["reply_markup"] is None
    assert ledger.written == {}


def test_voice_note_goes_through_text_parser(make_env):
    transcriber = FakeTranscriber("Almuerzo 25 soles ayer.")
    post, bot, ledger, _ = make_env(transcriber=transcriber)
    post(voice_msg(message_id=20))
    assert bot.sent[0]["text"].startswith("🎙️ Escuchando")
    assert transcriber.calls == [("nota-de-voz-20.ogg", "audio/ogg")]
    assert bot.edits[-1]["text"] == "🎙️ Escuché: «Almuerzo 25 soles ayer.»"
    draft_msg = bot.sent[-1]
    assert "¿Registro este gasto?" in draft_msg["text"]
    assert "S/ 25.00" in draft_msg["text"] and "12/12/2026" in draft_msg["text"]

    data = draft_msg["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    post(tap(data))
    ((_id, draft),) = ledger.written.values()
    assert draft.description == "Almuerzo" and draft.amount == Decimal(25)
    assert draft.source == "voice" and "nota-de-voz" in draft.tags
    assert draft.evidence.file_id == "voice1"
    assert draft.source_text == "nota de voz: «Almuerzo 25 soles ayer.»"


def test_voice_question_reaches_the_agent(make_env):
    # Real case: a spoken question has no amount, so the parser alone said "no encontré un monto".
    agent = FakeAgent("Tu último gasto fue Tambo+ por S/ 23.60 el 12/12.")
    question = "puedes decirme cuál es el último gasto que tengo registrado"
    post, bot, ledger, _ = make_env(transcriber=FakeTranscriber(question), agent=agent)
    post(voice_msg())
    assert agent.calls == [question]
    assert bot.sent[-1]["text"] == "Tu último gasto fue Tambo+ por S/ 23.60 el 12/12."
    assert ledger.written == {}


def test_voice_expenses_proposed_by_agent_keep_the_audio(make_env):
    agent = FakeAgent("Te dejé dos borradores.", propose=[("12", "taxi"), ("30", "cena")])
    text = "ayer gasté 12 en taxi y 30 en la cena"
    post, bot, ledger, _ = make_env(transcriber=FakeTranscriber(text), agent=agent)
    post(voice_msg(message_id=21))
    assert agent.calls == [text]
    drafts = [m for m in bot.sent if "¿Registro este gasto?" in m["text"]]
    assert len(drafts) == 2
    data = drafts[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    post(tap(data))
    ((_id, draft),) = ledger.written.values()
    assert draft.source == "voice" and draft.evidence.file_id == "voice1"
    assert draft.proposed_by_agent


def test_voice_without_amount_and_no_agent_explains(make_env):
    post, bot, ledger, _ = make_env(transcriber=FakeTranscriber("hola, ¿cómo estás?"))
    post(voice_msg())
    assert bot.edits[-1]["text"] == "🎙️ Escuché: «hola, ¿cómo estás?»"
    assert "No pude entender el gasto" in bot.sent[-1]["text"]
    assert ledger.written == {}


def test_failing_stt_creates_nothing(make_env):
    agent = FakeAgent()
    post, bot, ledger, _ = make_env(
        transcriber=FakeTranscriber(error=TranscriptionError("x")), agent=agent
    )
    post(voice_msg())
    assert "No pude transcribir" in bot.edits[-1]["text"]
    assert agent.calls == [] and ledger.written == {}


def test_without_media_configured_photos_get_text_only_help(make_env):
    post, bot, _, _ = make_env(media=False)
    post(photo_msg())
    assert "solo entiendo mensajes de texto" in bot.sent[-1]["text"]


def test_photo_from_unknown_chat_is_ignored(make_env):
    post, bot, _, files = make_env()
    post(photo_msg(chat=1))
    assert bot.sent == [] and files.downloaded == []
