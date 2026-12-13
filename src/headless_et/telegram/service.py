"""Conversation logic: text -> draft -> confirmation -> ledger write."""

from __future__ import annotations

import logging
import secrets
from collections.abc import Callable
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from headless_et.telegram.bot_api import BotApi
from headless_et.telegram.drafts import DraftStore
from headless_et.telegram.ledger import LedgerWriter
from headless_et.telegram.models import ExpenseDraft
from headless_et.telegram.parser import ParseError, parse_expense
from headless_et.telegram.settings import TelegramSettings

log = logging.getLogger(__name__)

CONFIRM = "ok"
CANCEL = "no"

HELP_TEXT = (
    "Escríbeme un gasto así: «almuerzo 25.50», «taxi S/ 18 ayer» o «uber $12 03/12». "
    "Te mostraré un borrador y solo lo registro cuando lo confirmes."
)


def _fmt_amount(draft: ExpenseDraft) -> str:
    symbol = {"PEN": "S/", "USD": "US$", "EUR": "€"}.get(draft.currency, draft.currency)
    return f"{symbol} {draft.amount:,.2f}"


def draft_summary(draft: ExpenseDraft) -> str:
    return (
        f"Gasto: {draft.description}\n"
        f"Monto: {_fmt_amount(draft)}\n"
        f"Fecha: {draft.date.strftime('%d/%m/%Y')}"
    )


def confirm_keyboard(draft_id: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Registrar", "callback_data": f"{CONFIRM}:{draft_id}"},
                {"text": "✖️ Cancelar", "callback_data": f"{CANCEL}:{draft_id}"},
            ]
        ]
    }


class TelegramExpenseService:
    def __init__(
        self,
        *,
        settings: TelegramSettings,
        bot: BotApi,
        drafts: DraftStore,
        ledger: LedgerWriter,
        today: Callable[[], date] | None = None,
    ) -> None:
        self._settings = settings
        self._bot = bot
        self._drafts = drafts
        self._ledger = ledger
        tz = ZoneInfo(settings.timezone)
        self._today = today or (lambda: datetime.now(tz).date())

    def _allowed(self, chat_id: int | None) -> bool:
        # Fail closed: with no allowlist configured, nobody can write.
        return chat_id is not None and chat_id in self._settings.allowed_chat_ids

    async def handle_update(self, update: dict[str, Any]) -> None:
        update_id = update.get("update_id")
        if update_id is not None and not await self._drafts.first_time_seen(update_id):
            return
        if "callback_query" in update:
            await self._handle_callback(update["callback_query"])
        elif "message" in update:
            await self._handle_message(update["message"])

    async def _handle_message(self, message: dict[str, Any]) -> None:
        chat_id = (message.get("chat") or {}).get("id")
        if not self._allowed(chat_id):
            log.warning("telegram message from non-allowed chat %s ignored", chat_id)
            return
        text = (message.get("text") or "").strip()
        if not text:
            await self._bot.send_message(
                chat_id, "Por ahora solo entiendo mensajes de texto. " + HELP_TEXT
            )
            return
        if text.startswith("/"):
            await self._bot.send_message(chat_id, HELP_TEXT)
            return
        try:
            parsed = parse_expense(
                text,
                today=self._today(),
                default_currency=self._settings.default_currency,
            )
        except ParseError as exc:
            await self._bot.send_message(
                chat_id,
                f"No pude entender el gasto ({exc}). {HELP_TEXT}",
                reply_to_message_id=message.get("message_id"),
            )
            return

        draft = ExpenseDraft(
            draft_id=secrets.token_urlsafe(9),
            chat_id=chat_id,
            message_id=message["message_id"],
            amount=parsed.amount,
            currency=parsed.currency,
            description=parsed.description,
            date=parsed.date,
            source_text=text,
        )
        await self._drafts.save(draft)
        await self._bot.send_message(
            chat_id,
            f"¿Registro este gasto?\n\n{draft_summary(draft)}",
            reply_markup=confirm_keyboard(draft.draft_id),
            reply_to_message_id=draft.message_id,
        )

    async def _handle_callback(self, cq: dict[str, Any]) -> None:
        cq_id = cq["id"]
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        if not self._allowed(chat_id):
            await self._bot.answer_callback_query(cq_id)
            return
        action, _, draft_id = (cq.get("data") or "").partition(":")
        bot_msg_id = msg.get("message_id")

        if action == CANCEL:
            await self._drafts.delete(draft_id)
            await self._bot.answer_callback_query(cq_id, "Cancelado")
            await self._bot.edit_message_text(
                chat_id, bot_msg_id, "Borrador descartado. No registré nada."
            )
            return
        if action != CONFIRM:
            await self._bot.answer_callback_query(cq_id)
            return

        draft = await self._drafts.claim(draft_id)
        if draft is None or draft.chat_id != chat_id:
            if draft is not None:
                await self._drafts.restore(draft)
            await self._bot.answer_callback_query(
                cq_id, "Este borrador ya no está disponible"
            )
            await self._bot.edit_message_text(
                chat_id,
                bot_msg_id,
                "Este borrador expiró o ya fue procesado. Envíame el gasto de nuevo.",
            )
            return

        try:
            tx_id = await self._ledger.create_expense(draft)
        except Exception:
            log.exception("ledger write failed for %s", draft.external_id)
            await self._drafts.restore(draft)
            await self._bot.answer_callback_query(
                cq_id, "No pude registrarlo, intenta de nuevo"
            )
            await self._bot.edit_message_text(
                chat_id,
                bot_msg_id,
                "No pude registrar el gasto en el libro. Puedes reintentar.\n\n"
                + draft_summary(draft),
                reply_markup=confirm_keyboard(draft.draft_id),
            )
            return

        await self._bot.answer_callback_query(cq_id, "Registrado")
        await self._bot.edit_message_text(
            chat_id, bot_msg_id, f"Registrado ✅ (#{tx_id})\n\n{draft_summary(draft)}"
        )
