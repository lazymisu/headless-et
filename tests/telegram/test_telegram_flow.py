from datetime import date
from decimal import Decimal

import fakeredis
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from headless_et.telegram.drafts import DraftStore
from headless_et.telegram.ledger import WriteOutcome, WriteResult
from headless_et.telegram.models import Candidate
from headless_et.telegram.router import build_telegram_router
from headless_et.telegram.service import TelegramExpenseService
from headless_et.telegram.settings import TelegramSettings

CHAT = 4242
SECRET = "s3cret"


class FakeBot:
    def __init__(self):
        self.sent, self.edits, self.answers, self.actions = [], [], [], []

    async def send_message(self, chat_id, text, *, reply_markup=None, reply_to_message_id=None):
        self.sent.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return {"message_id": 900 + len(self.sent)}

    async def edit_message_text(self, chat_id, message_id, text, *, reply_markup=None):
        self.edits.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": text,
                "reply_markup": reply_markup,
            }
        )

    async def answer_callback_query(self, callback_query_id, text=None):
        self.answers.append(text)

    async def send_chat_action(self, chat_id, action="typing"):
        self.actions.append(action)


class FakeLedger:
    """Records writes; can fail or report ambiguity on demand."""

    def __init__(self, fail_times=0):
        self.written = {}
        self.fail_times = fail_times
        self.ambiguous_with: list[Candidate] = []
        self.enriched: list[tuple[str, str]] = []

    def _maybe_fail(self):
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("firefly down")

    async def record(self, draft):
        self._maybe_fail()
        if self.ambiguous_with:
            return WriteResult(WriteOutcome.AMBIGUOUS, candidates=self.ambiguous_with)
        return await self.record_as_new(draft)

    async def record_as_new(self, draft):
        self._maybe_fail()
        if draft.external_id in self.written:
            return WriteResult(WriteOutcome.UNCHANGED, tx_id=self.written[draft.external_id][0])
        self.written[draft.external_id] = (str(len(self.written) + 1), draft)
        return WriteResult(WriteOutcome.CREATED, tx_id=self.written[draft.external_id][0])

    async def record_into(self, draft, candidate):
        self._maybe_fail()
        self.enriched.append((candidate.group_id, draft.external_id))
        return WriteResult(WriteOutcome.ENRICHED, tx_id=candidate.group_id)


@pytest.fixture
def env():
    return make_env()


def make_env(agent=None, redis=None, categorizer=None, budgets=None, groups=None, book=None):
    bot, ledger = FakeBot(), FakeLedger()
    redis = redis or fakeredis.FakeAsyncRedis()
    settings = TelegramSettings(
        bot_token="t", webhook_secret=SECRET, allowed_chat_ids=frozenset({CHAT})
    )
    service = TelegramExpenseService(
        settings=settings,
        bot=bot,
        drafts=DraftStore(redis, ttl_seconds=60),
        ledger=ledger,
        agent=agent,
        today=lambda: date(2026, 12, 13),
        categorizer=categorizer,
        budgets=budgets,
        groups=groups,
        book=book,
    )
    app = FastAPI()
    app.include_router(build_telegram_router(webhook_secret=SECRET, service=service))
    client = TestClient(app)
    counter = iter(range(1, 10_000))

    def post(update, secret=SECRET):
        update = {"update_id": next(counter), **update}
        headers = {"X-Telegram-Bot-Api-Secret-Token": secret} if secret else {}
        return client.post("/telegram/webhook", json=update, headers=headers)

    return post, bot, ledger


def text_msg(text, chat=CHAT, message_id=1):
    return {"message": {"message_id": message_id, "chat": {"id": chat}, "text": text}}


def tap(data, chat=CHAT, cq_id="cq1"):
    return {
        "callback_query": {
            "id": cq_id,
            "data": data,
            "message": {"message_id": 901, "chat": {"id": chat}},
        }
    }


def draft_button(bot, which=0):
    return bot.sent[-1]["reply_markup"]["inline_keyboard"][0][which]["callback_data"]


def test_rejects_missing_or_wrong_secret(env):
    post, bot, _ = env
    assert post(text_msg("taxi 10"), secret=None).status_code == 401
    assert post(text_msg("taxi 10"), secret="nope").status_code == 401
    assert bot.sent == []


def test_ignores_unknown_chat(env):
    post, bot, _ = env
    assert post(text_msg("taxi 10", chat=1)).status_code == 200
    assert bot.sent == []


def test_text_to_confirmed_expense(env):
    post, bot, ledger = env
    post(text_msg("taxi S/ 18 ayer", message_id=77))
    assert "¿Registro este gasto?" in bot.sent[-1]["text"]
    assert "S/ 18.00" in bot.sent[-1]["text"]
    assert ledger.written == {}  # nothing written before confirmation

    post(tap(draft_button(bot)))
    ((_tx_id, draft),) = ledger.written.values()
    assert draft.external_id == f"telegram:{CHAT}:77"
    assert draft.amount == Decimal(18) and draft.date == date(2026, 12, 12)
    assert draft.description == "taxi"
    assert bot.edits[-1]["text"].startswith("Registrado ✅")


def test_double_tap_writes_once(env):
    post, bot, ledger = env
    post(text_msg("café 9.50"))
    data = draft_button(bot)
    post(tap(data, cq_id="a"))
    post(tap(data, cq_id="b"))
    assert len(ledger.written) == 1
    assert "ya no está disponible" in bot.answers[-1]


def test_cancel_discards_draft(env):
    post, bot, ledger = env
    post(text_msg("café 9.50"))
    confirm, cancel = draft_button(bot, 0), draft_button(bot, 1)
    post(tap(cancel))
    post(tap(confirm))
    assert ledger.written == {}


def test_other_chat_cannot_confirm(env):
    post, bot, ledger = env
    post(text_msg("café 9.50"))
    post(tap(draft_button(bot), chat=999))
    assert ledger.written == {}


def test_ledger_failure_keeps_draft_for_retry(env):
    post, bot, ledger = env
    ledger.fail_times = 1
    post(text_msg("café 9.50"))
    data = draft_button(bot)
    post(tap(data))
    assert ledger.written == {}
    assert "No pude registrar" in bot.edits[-1]["text"]
    post(tap(data))
    assert len(ledger.written) == 1


def test_unparseable_message_gets_help(env):
    post, bot, _ledger = env
    post(text_msg("hola"))
    assert "No pude entender" in bot.sent[-1]["text"]
    assert bot.sent[-1]["reply_markup"] is None


def test_retried_update_is_processed_once(env):
    post, bot, _ = env
    # Same update_id twice, as Telegram does when it retries a webhook.
    post({"update_id": 5000, **text_msg("taxi 10")})
    post({"update_id": 5000, **text_msg("taxi 10")})
    assert len(bot.sent) == 1


def buttons(bot):
    markup = (bot.edits[-1] if bot.edits else bot.sent[-1])["reply_markup"]
    return [b["callback_data"] for row in markup["inline_keyboard"] for b in row]


def test_ambiguous_asks_and_enriches_chosen_candidate(env):
    post, bot, ledger = env
    ledger.ambiguous_with = [
        Candidate(group_id="10", journal_id="11", label="12/12 · CABIFY · PEN 18.00"),
        Candidate(group_id="20", journal_id="21", label="13/12 · (no name) · PEN 18.00"),
    ]
    post(text_msg("taxi 18", message_id=5))
    post(tap(draft_button(bot)))
    assert ledger.written == {}
    assert "¿Es alguno de estos" in bot.edits[-1]["text"]
    assert "1) 12/12 · CABIFY" in bot.edits[-1]["text"]

    pick_first = buttons(bot)[0]
    post(tap(pick_first))
    assert ledger.enriched == [("10", f"telegram:{CHAT}:5")]
    assert bot.edits[-1]["text"].startswith("Ya estaba en el libro (#10)")


def test_ambiguous_then_new_creates(env):
    post, bot, ledger = env
    ledger.ambiguous_with = [Candidate(group_id="10", journal_id="11", label="x")]
    post(text_msg("taxi 18"))
    post(tap(draft_button(bot)))
    new = next(b for b in buttons(bot) if b.startswith("new:"))
    post(tap(new))
    assert len(ledger.written) == 1
    assert ledger.enriched == []
    assert bot.edits[-1]["text"].startswith("Registrado ✅")


# ------------------------------------------------------------------ agent routing


class FakeAgent:
    def __init__(self, text="respuesta", propose=None, fail=False):
        self.calls, self.text, self.to_propose, self.fail = [], text, propose or [], fail

    async def answer(self, *, chat_id, text, propose=None, propose_budget=None):
        from headless_et.agent import AgentReply, ProposedExpense

        self.calls.append(text)
        if self.fail:
            raise RuntimeError("claude down")
        for amount, desc in self.to_propose:
            await propose(
                ProposedExpense(
                    description=desc,
                    amount=Decimal(amount),
                    currency="PEN",
                    date=date(2026, 12, 12),
                )
            )
        return AgentReply(text=self.text, trace_id="t")


def test_questions_go_to_the_agent():
    agent = FakeAgent("Este mes llevas S/ 230.00 en restaurantes.")
    post, bot, ledger = make_env(agent)
    post(text_msg("¿cuánto gasté en restaurantes este mes?"))
    assert agent.calls == ["¿cuánto gasté en restaurantes este mes?"]
    assert bot.sent[-1]["text"] == "Este mes llevas S/ 230.00 en restaurantes."
    assert bot.actions == ["typing"]
    assert ledger.written == {}


def test_question_with_a_number_still_goes_to_the_agent():
    agent = FakeAgent()
    post, _bot, _ledger = make_env(agent)
    post(text_msg("cuanto gaste en los ultimos 3 meses"))
    assert agent.calls == ["cuanto gaste en los ultimos 3 meses"]


def test_simple_expense_takes_the_fast_path():
    agent = FakeAgent()
    post, bot, _ledger = make_env(agent)
    post(text_msg("taxi 18"))
    assert agent.calls == []
    assert "¿Registro este gasto?" in bot.sent[-1]["text"]


ACCOUNT_ORDER = "borra las 2 cuentas actuales y crea dos nuevas llamadas Personal y Familiar"


def test_account_instruction_goes_to_the_agent_not_to_an_expense_draft():
    agent = FakeAgent("Te dejé los borradores para confirmar.")
    post, bot, ledger = make_env(agent)
    post(text_msg(ACCOUNT_ORDER))
    assert agent.calls == [ACCOUNT_ORDER]
    assert all("¿Registro este gasto?" not in m["text"] for m in bot.sent)
    assert ledger.written == {}


def test_account_instruction_without_agent_gets_help_not_a_draft(env):
    post, bot, ledger = env
    post(text_msg(ACCOUNT_ORDER))
    assert "No pude entender" in bot.sent[-1]["text"]
    assert bot.sent[-1]["reply_markup"] is None
    assert ledger.written == {}


def test_agent_drafts_still_need_confirmation():
    agent = FakeAgent(
        "Te dejé los borradores.", propose=[("45", "estacionamiento"), ("12", "propina")]
    )
    post, bot, ledger = make_env(agent)
    post(text_msg("ayer pagué 45 de estacionamiento y 12 de propina", message_id=31))
    assert agent.calls  # two amounts: the parser gives up, the agent takes it
    drafts = [m for m in bot.sent if m["reply_markup"]]
    assert len(drafts) == 2 and bot.sent[-1]["text"] == "Te dejé los borradores."
    assert ledger.written == {}

    for d in drafts:
        post(tap(d["reply_markup"]["inline_keyboard"][0][0]["callback_data"]))
    assert sorted(ledger.written) == [f"telegram:{CHAT}:31", f"telegram:{CHAT}:31:1"]


def test_agent_failure_gets_an_apology():
    post, bot, _ledger = make_env(FakeAgent(fail=True))
    post(text_msg("¿cuánto gasté?"))
    assert "no pude consultar" in bot.sent[-1]["text"]


def test_help_mentions_questions_when_agent_is_on():
    post, bot, _ledger = make_env(FakeAgent())
    post(text_msg("/start"))
    assert "¿me alcanza para viajar en marzo?" in bot.sent[-1]["text"]


def test_strangers_do_not_fill_redis():
    redis = fakeredis.FakeAsyncRedis()
    post, bot, _ledger = make_env(redis=redis)
    post(text_msg("taxi 10", chat=1))
    post(tap("ok:abc", chat=1))
    import asyncio

    assert asyncio.run(redis.keys("tg:update:*")) == []
    assert bot.sent == [] and bot.answers == [None]
