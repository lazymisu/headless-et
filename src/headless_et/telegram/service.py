"""Conversation logic: text -> draft -> confirmation -> ledger write."""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo

from headless_et.accounts.groups import GROUPS, budget_name, label
from headless_et.telegram.bot_api import BotApi
from headless_et.telegram.drafts import DraftStore
from headless_et.telegram.ledger import LedgerWriter, WriteOutcome, WriteResult
from headless_et.telegram.models import ActionDraft, BudgetDraft, Evidence, ExpenseDraft
from headless_et.telegram.parser import ParseError, looks_like_question, parse_expense
from headless_et.telegram.settings import TelegramSettings

if TYPE_CHECKING:
    from headless_et.accounts import AccountBook, GroupGuesser
    from headless_et.agent import AgentReply, ProposedExpense
    from headless_et.agent.tools import (
        ActionProposer,
        BudgetProposer,
        ProposedAction,
        ProposedBudget,
        Proposer,
    )
    from headless_et.budgets import BudgetStore, Categorizer
    from headless_et.media import MediaIngestor

log = logging.getLogger(__name__)

CONFIRM = "ok"
CANCEL = "no"
AS_NEW = "new"
IS_EXISTING = "is"
BUDGET_OK = "bok"
BUDGET_NO = "bno"
SET_GROUP = "grp"
"""Change the group of a draft (and show it again)."""
CONFIRM_IN_GROUP = "okg"
"""Pick the group and register in one tap."""
ACTION_OK = "aok"
ACTION_NO = "ano"

_DONE_TEXT = {
    WriteOutcome.CREATED: "Registrado ✅ (#{id})",
    WriteOutcome.ENRICHED: "Ya estaba en el libro (#{id}). Le añadí tu mensaje como evidencia ✅",
    WriteOutcome.UNCHANGED: "Ya estaba registrado (#{id}) ✅",
    WriteOutcome.DUPLICATE: (
        "Firefly ya tiene un gasto idéntico (misma descripción, monto y fecha). No registré otro."
    ),
}

HELP_TEXT = (
    "Escríbeme un gasto así: «almuerzo 25.50», «taxi S/ 18 ayer» o «uber $12 03/12». "
    "Te mostraré un borrador y solo lo registro cuando lo confirmes."
)
AGENT_HELP_TEXT = (
    HELP_TEXT + "\n\nTambién puedes preguntarme por tus cuentas: «¿cuánto gasté en restaurantes "
    "este mes?», «¿en qué gasté más en noviembre?» o «¿me alcanza para viajar en marzo?»."
)
MEDIA_HELP = "También puedes enviarme la foto de un recibo o una nota de voz."
AGENT_DOWN_TEXT = "Ahora no pude consultar tus cuentas. Inténtalo de nuevo en un momento."


class Answerer(Protocol):
    """What the service needs from :class:`headless_et.agent.FinanceAgent`."""

    async def answer(
        self,
        *,
        chat_id: int,
        text: str,
        propose: Proposer | None = None,
        propose_budget: BudgetProposer | None = None,
        propose_action: ActionProposer | None = None,
    ) -> AgentReply: ...


def _fmt_amount(draft: ExpenseDraft | BudgetDraft) -> str:
    symbol = {"PEN": "S/", "USD": "US$", "EUR": "€"}.get(draft.currency, draft.currency)
    return f"{symbol} {draft.amount:,.2f}"


def budget_summary(draft: BudgetDraft) -> str:
    lines = [f"Presupuesto: {draft.name}", f"Monto mensual: {_fmt_amount(draft)}"]
    if draft.group != "personal":
        lines.append(f"Grupo: {label(draft.group)} (cuenta los gastos de sus cuentas)")
    if draft.previous:
        lines.append(f"Antes: {draft.previous}")
    lines.append("Aplica desde este mes y se renueva cada mes.")
    return "\n".join(lines)


def budget_keyboard(draft_id: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Guardar", "callback_data": f"{BUDGET_OK}:{draft_id}"},
                {"text": "✖️ Cancelar", "callback_data": f"{BUDGET_NO}:{draft_id}"},
            ]
        ]
    }


def draft_summary(draft: ExpenseDraft, *, with_details: bool = True) -> str:
    lines = [f"Gasto: {draft.description}"]
    if draft.merchant and draft.merchant != draft.description:
        lines.append(f"Comercio: {draft.merchant}")
    lines += [f"Monto: {_fmt_amount(draft)}", f"Fecha: {draft.date.strftime('%d/%m/%Y')}"]
    if draft.category:
        budget = f" (presupuesto {draft.budget})" if draft.budget else ""
        lines.append(f"Categoría: {draft.category}{budget}")
    if draft.group:
        account = f" · cuenta {draft.account_name}" if draft.account_name else ""
        lines.append(f"Grupo: {label(draft.group)}{account}")
    elif len(draft.groups_available) > 1:
        lines.append("Grupo: ¿personal o familiar? Elige abajo.")
    if with_details and draft.details:
        lines += ["", *draft.details]
    return "\n".join(lines)


def _done_text(result: WriteResult) -> str:
    text = _DONE_TEXT[result.outcome].format(id=result.tx_id)
    if result.evidence_attached is True:
        text += "\n📎 Adjunté el archivo como evidencia."
    elif result.evidence_attached is False:
        text += "\n⚠️ No pude adjuntar el archivo; el gasto sí quedó registrado."
    return text


@dataclass(frozen=True)
class _Origin:
    """Where a piece of text came from, so drafts built from it keep the right evidence."""

    source: str = "text"
    evidence: Evidence | None = None
    details: list[str] = field(default_factory=list)

    def source_text(self, text: str) -> str:
        return f"nota de voz: «{text}»" if self.source == "voice" else text


_TYPED = _Origin()


def confirm_keyboard(draft_id: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Registrar", "callback_data": f"{CONFIRM}:{draft_id}"},
                {"text": "✖️ Cancelar", "callback_data": f"{CANCEL}:{draft_id}"},
            ]
        ]
    }


def draft_keyboard(draft: ExpenseDraft) -> dict:
    """Registrar/Cancelar, plus the group buttons when there is more than one group."""
    choices = [g for g in GROUPS if g in draft.groups_available]
    if draft.group is None and len(choices) > 1:
        return {
            "inline_keyboard": [
                [
                    {
                        "text": label(g),
                        "callback_data": f"{CONFIRM_IN_GROUP}:{draft.draft_id}:{g}",
                    }
                    for g in choices
                ],
                [{"text": "✖️ Cancelar", "callback_data": f"{CANCEL}:{draft.draft_id}"}],
            ]
        }
    keyboard = confirm_keyboard(draft.draft_id)
    others = [g for g in choices if g != draft.group]
    if others:
        keyboard["inline_keyboard"].append(
            [
                {
                    "text": f"Cambiar a {label(g)}",
                    "callback_data": f"{SET_GROUP}:{draft.draft_id}:{g}",
                }
                for g in others
            ]
        )
    return keyboard


def action_keyboard(draft_id: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "✅ Confirmar", "callback_data": f"{ACTION_OK}:{draft_id}"},
                {"text": "✖️ Cancelar", "callback_data": f"{ACTION_NO}:{draft_id}"},
            ]
        ]
    }


def candidates_keyboard(draft: ExpenseDraft) -> dict:
    picks = [
        {"text": f"Es el {i + 1}", "callback_data": f"{IS_EXISTING}:{draft.draft_id}:{i}"}
        for i in range(len(draft.candidates))
    ]
    return {
        "inline_keyboard": [
            picks,
            [
                {"text": "🆕 Es nuevo", "callback_data": f"{AS_NEW}:{draft.draft_id}"},
                {"text": "✖️ Cancelar", "callback_data": f"{CANCEL}:{draft.draft_id}"},
            ],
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
        agent: Answerer | None = None,
        today: Callable[[], date] | None = None,
        media: MediaIngestor | None = None,
        categorizer: Categorizer | None = None,
        budgets: BudgetStore | None = None,
        groups: GroupGuesser | None = None,
        book: AccountBook | None = None,
    ) -> None:
        self._groups = groups
        self._book = book
        self._categorizer = categorizer
        self._budgets = budgets
        self._settings = settings
        self._bot = bot
        self._drafts = drafts
        self._ledger = ledger
        self._agent = agent
        self._media = media
        self._chat_locks: dict[int, asyncio.Lock] = {}
        tz = ZoneInfo(settings.timezone)
        self._today = today or (lambda: datetime.now(tz).date())

    def _allowed(self, chat_id: int | None) -> bool:
        # Fail closed: with no allowlist configured, nobody can write.
        return chat_id is not None and chat_id in self._settings.allowed_chat_ids

    @property
    def _help(self) -> str:
        text = AGENT_HELP_TEXT if self._agent else HELP_TEXT
        return f"{text}\n\n{MEDIA_HELP}" if self._media else text

    async def _save_draft(self, draft: ExpenseDraft) -> ExpenseDraft:
        """Add the suggested category (if any) and store the draft until confirmed."""
        if self._categorizer is not None and draft.category is None:
            try:
                found = await self._categorizer.suggest(draft.description, draft.merchant)
            except Exception:
                log.exception("categorizer failed for %r", draft.description)
                found = None
            if found is not None:
                draft = draft.model_copy(
                    update={"category": found.category, "budget": found.budget}
                )
        if self._groups is not None and draft.group is None:
            try:
                available = await self._groups.groups_in_use()
                guess = await self._groups.guess(
                    draft.description, draft.merchant, draft.requested_group
                )
            except Exception:
                log.exception("could not guess the group of %r", draft.description)
                available, guess = [], None
            draft = draft.model_copy(update={"groups_available": available})
            if guess is not None:
                draft = await self._with_group(draft, guess)
        await self._drafts.save(draft)
        return draft

    async def _with_group(self, draft: ExpenseDraft, guess: Any) -> ExpenseDraft:
        """Put the draft in ``guess.group`` and re-pick the budget for that group."""
        update: dict[str, Any] = {
            "group": guess.group,
            "account_id": guess.account_id,
            "account_name": guess.account_name,
        }
        if guess.note and guess.note not in draft.details:
            update["details"] = [*draft.details, guess.note]
        if self._categorizer is not None and draft.category:
            try:
                update["budget"] = await self._categorizer.budget_for(draft.category, guess.group)
            except Exception:
                log.warning("could not pick the budget for %r", draft.category, exc_info=True)
        return draft.model_copy(update=update)

    async def _regroup(self, draft: ExpenseDraft, group: str) -> ExpenseDraft:
        assert self._groups is not None
        if group not in GROUPS:
            raise ValueError(group)
        return await self._with_group(draft, await self._groups.for_group(group))  # type: ignore[arg-type]

    async def handle_update(self, update: dict[str, Any]) -> None:
        # Check the allowlist before touching Redis, so strangers can't fill it with update ids.
        if "callback_query" in update:
            chat_id = ((update["callback_query"].get("message") or {}).get("chat") or {}).get("id")
        else:
            chat_id = ((update.get("message") or {}).get("chat") or {}).get("id")
        if not self._allowed(chat_id):
            log.warning("telegram update from non-allowed chat %s ignored", chat_id)
            if "callback_query" in update:
                await self._bot.answer_callback_query(update["callback_query"]["id"])
            return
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
        if self._media is not None and await self._handle_media(chat_id, message):
            return
        text = (message.get("text") or "").strip()
        if not text:
            await self._bot.send_message(
                chat_id, "Por ahora solo entiendo mensajes de texto. " + self._help
            )
            return
        if text.startswith("/"):
            await self._bot.send_message(chat_id, self._help)
            return
        await self._handle_text(message, text, _TYPED)

    async def _handle_text(self, message: dict[str, Any], text: str, origin: _Origin) -> None:
        """Typed text and voice transcripts: parser fast path, else the agent."""
        chat_id = message["chat"]["id"]
        # Fast path: a plain expense the deterministic parser understands never reaches the LLM.
        if self._agent is not None and looks_like_question(text):
            await self._ask_agent(message, text, origin)
            return
        try:
            parsed = parse_expense(
                text,
                today=self._today(),
                default_currency=self._settings.default_currency,
            )
        except ParseError as exc:
            if self._agent is not None:
                await self._ask_agent(message, text, origin)
                return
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
            source_text=origin.source_text(text),
            source=origin.source,
            evidence=origin.evidence,
            details=origin.details,
            requested_group=parsed.group,
        )
        draft = await self._save_draft(draft)
        await self._bot.send_message(
            chat_id,
            f"¿Registro este gasto?\n\n{draft_summary(draft)}",
            reply_markup=draft_keyboard(draft),
            reply_to_message_id=draft.message_id,
        )

    async def _ask_agent(
        self, message: dict[str, Any], text: str, origin: _Origin = _TYPED
    ) -> None:
        assert self._agent is not None
        chat_id = message["chat"]["id"]
        message_id = message["message_id"]
        try:
            await self._bot.send_chat_action(chat_id, "typing")
        except Exception:
            log.debug("send_chat_action failed", exc_info=True)

        seq = 0

        async def propose(p: ProposedExpense) -> str:
            nonlocal seq
            draft = ExpenseDraft(
                draft_id=secrets.token_urlsafe(9),
                chat_id=chat_id,
                message_id=message_id,
                amount=p.amount,
                currency=p.currency,
                description=p.description,
                date=p.date,
                source_text=origin.source_text(text),
                source=origin.source,
                evidence=origin.evidence,
                seq=seq,
                proposed_by_agent=True,
                requested_group=p.group,
            )
            seq += 1
            draft = await self._save_draft(draft)
            await self._bot.send_message(
                chat_id,
                f"¿Registro este gasto?\n\n{draft_summary(draft)}",
                reply_markup=draft_keyboard(draft),
                reply_to_message_id=message_id,
            )
            return "borrador enviado: " + draft_summary(draft).replace("\n", "; ")

        async def propose_budget(p: ProposedBudget) -> str:
            return await self._propose_budget(chat_id, message_id, p)

        async def propose_action(p: ProposedAction) -> str:
            return await self._propose_action(chat_id, message_id, p)

        kwargs: dict[str, Any] = {"propose": propose}
        if self._budgets is not None:
            kwargs["propose_budget"] = propose_budget
        if self._book is not None:
            kwargs["propose_action"] = propose_action
        try:
            # One agent turn per chat at a time, so the conversation history stays in order.
            async with self._chat_locks.setdefault(chat_id, asyncio.Lock()):
                reply = await self._agent.answer(chat_id=chat_id, text=text, **kwargs)
        except Exception:
            log.exception("agent failed for chat %s", chat_id)
            await self._bot.send_message(chat_id, AGENT_DOWN_TEXT, reply_to_message_id=message_id)
            return
        if reply.text:
            await self._bot.send_message(chat_id, reply.text, reply_to_message_id=message_id)

    async def _propose_action(self, chat_id: int, message_id: int, p: ProposedAction) -> str:
        fields = {
            "NewAccount": "new_account",
            "AccountGroupChange": "account_group",
            "AccountChange": "account_change",
            "NewRecurring": "new_recurring",
            "RecurringChange": "recurring_change",
        }
        draft = ActionDraft(
            draft_id=secrets.token_urlsafe(9),
            chat_id=chat_id,
            **{fields[type(p.spec).__name__]: p.spec},
        )
        await self._drafts.save_action(draft)
        await self._bot.send_message(
            chat_id,
            f"¿Lo guardo?\n\n{draft.summary()}",
            reply_markup=action_keyboard(draft.draft_id),
            reply_to_message_id=message_id,
        )
        return "borrador enviado: " + draft.summary().replace("\n", "; ")

    async def _handle_action_callback(
        self, cq_id: str, chat_id: int, bot_msg_id: int | None, action: str, draft_id: str
    ) -> None:
        if action == ACTION_NO:
            await self._drafts.delete_action(draft_id)
            await self._bot.answer_callback_query(cq_id, "Cancelado")
            await self._bot.edit_message_text(chat_id, bot_msg_id, "Descartado. No cambié nada.")
            return
        draft = await self._drafts.claim_action(draft_id)
        if draft is None or draft.chat_id != chat_id or self._book is None:
            if draft is not None:
                await self._drafts.save_action(draft)
            await self._bot.answer_callback_query(cq_id, "Este borrador ya no está disponible")
            await self._bot.edit_message_text(
                chat_id, bot_msg_id, "Este borrador expiró o ya fue procesado. Pídemelo de nuevo."
            )
            return
        try:
            if draft.new_account is not None:
                ref = await self._book.create_account(draft.new_account)
                done = f"Creé la cuenta ✅ (#{ref})"
            elif draft.account_group is not None:
                ref = await self._book.set_account_group(draft.account_group)
                done = f"Cambié el grupo de la cuenta ✅ (#{ref})"
            elif draft.account_change is not None:
                ref = await self._book.change_account(draft.account_change)
                done = {
                    "rename": "Renombré la cuenta ✅ (#{ref})",
                    "archive": "Archivé la cuenta ✅ (#{ref})",
                    "delete": "Eliminé la cuenta ✅ (#{ref})",
                }[draft.account_change.action].format(ref=ref)
            elif draft.new_recurring is not None:
                ref = await self._book.create_recurring(draft.new_recurring)
                done = f"Creé el recurrente ✅ (#{ref})"
            else:
                assert draft.recurring_change is not None
                ref = await self._book.change_recurring(draft.recurring_change)
                verb = {
                    "pause": "Pausé",
                    "resume": "Reactivé",
                    "delete": "Eliminé",
                    "set_amount": "Actualicé",
                }[draft.recurring_change.action]
                done = f"{verb} el recurrente ✅ (#{ref})"
        except Exception:
            log.exception("account/recurring write failed for draft %s", draft_id)
            await self._drafts.save_action(draft)
            await self._bot.answer_callback_query(cq_id, "No pude guardarlo, intenta de nuevo")
            await self._bot.edit_message_text(
                chat_id,
                bot_msg_id,
                "No pude guardarlo en Firefly. Puedes reintentar.\n\n" + draft.summary(),
                reply_markup=action_keyboard(draft.draft_id),
            )
            return
        await self._bot.answer_callback_query(cq_id, "Listo")
        await self._bot.edit_message_text(chat_id, bot_msg_id, f"{done}\n\n{draft.summary()}")

    async def _propose_budget(self, chat_id: int, message_id: int, p: ProposedBudget) -> str:
        from headless_et.agent.primitives import money
        from headless_et.budgets import month_bounds
        from headless_et.budgets.plans import same_name

        assert self._budgets is not None
        previous: str | None = None
        try:
            start, end = month_bounds(self._today())
            for plan in await self._budgets.plans(start, end):
                if same_name(plan.name, budget_name(p.name, p.group)):
                    previous = money(plan.amount, plan.currency)
                    break
        except Exception:
            log.warning("could not read the current budget %r", p.name, exc_info=True)
        draft = BudgetDraft(
            draft_id=secrets.token_urlsafe(9),
            chat_id=chat_id,
            name=budget_name(p.name, p.group),
            group=p.group,
            amount=p.amount,
            currency=p.currency,
            previous=previous,
        )
        await self._drafts.save_budget(draft)
        await self._bot.send_message(
            chat_id,
            f"¿Guardo este presupuesto?\n\n{budget_summary(draft)}",
            reply_markup=budget_keyboard(draft.draft_id),
            reply_to_message_id=message_id,
        )
        return "borrador enviado: " + budget_summary(draft).replace("\n", "; ")

    async def _handle_budget_callback(
        self, cq_id: str, chat_id: int, bot_msg_id: int | None, action: str, draft_id: str
    ) -> None:
        if action == BUDGET_NO:
            await self._drafts.delete_budget(draft_id)
            await self._bot.answer_callback_query(cq_id, "Cancelado")
            await self._bot.edit_message_text(
                chat_id, bot_msg_id, "Presupuesto descartado. No cambié nada."
            )
            return
        draft = await self._drafts.claim_budget(draft_id)
        if draft is None or draft.chat_id != chat_id or self._budgets is None:
            if draft is not None:
                await self._drafts.save_budget(draft)
            await self._bot.answer_callback_query(cq_id, "Este borrador ya no está disponible")
            await self._bot.edit_message_text(
                chat_id, bot_msg_id, "Este borrador expiró o ya fue procesado. Pídemelo de nuevo."
            )
            return
        try:
            result = await self._budgets.set_monthly(
                draft.name, draft.amount, draft.currency, self._today()
            )
        except Exception:
            log.exception("budget write failed for %r", draft.name)
            await self._drafts.save_budget(draft)
            await self._bot.answer_callback_query(cq_id, "No pude guardarlo, intenta de nuevo")
            await self._bot.edit_message_text(
                chat_id,
                bot_msg_id,
                "No pude guardar el presupuesto en Firefly. Puedes reintentar.\n\n"
                + budget_summary(draft),
                reply_markup=budget_keyboard(draft.draft_id),
            )
            return
        verb = "Creé" if result.outcome == "created" else "Actualicé"
        await self._bot.answer_callback_query(cq_id, "Listo")
        await self._bot.edit_message_text(
            chat_id,
            bot_msg_id,
            f"{verb} el presupuesto ✅ (#{result.budget_id})\n\n" + budget_summary(draft),
        )

    async def _handle_media(self, chat_id: int, message: dict[str, Any]) -> bool:
        """Photo -> receipt draft; voice -> transcript -> same path as typed text.

        Returns False if the message has no media this bot can read.
        """
        from headless_et.media import MediaRejected, media_kind

        assert self._media is not None
        kind = media_kind(message)
        if kind is None or not self._media.can_read(kind):
            return False
        reply_to = message.get("message_id")
        working = "📷 Leyendo el recibo…" if kind == "photo" else "🎙️ Escuchando la nota de voz…"
        sent = await self._bot.send_message(chat_id, working, reply_to_message_id=reply_to)
        status_id = sent.get("message_id")

        async def show(text: str, markup: dict | None = None) -> None:
            if status_id is not None:
                await self._bot.edit_message_text(chat_id, status_id, text, reply_markup=markup)
            else:
                await self._bot.send_message(
                    chat_id, text, reply_markup=markup, reply_to_message_id=reply_to
                )

        try:
            if kind == "voice":
                transcript = await self._media.transcribe(message)
            else:
                proposal = await self._media.read(message, today=self._today())
        except MediaRejected as exc:
            await show(str(exc))
            return True
        except Exception:
            log.exception("media ingestion failed for message %s", reply_to)
            await show("Algo falló al leer el archivo. Inténtalo de nuevo o escríbeme el gasto.")
            return True

        if kind == "voice":
            heard = f"Escuché: «{transcript.text}»"
            await show(f"🎙️ {heard}")
            origin = _Origin(source="voice", evidence=transcript.evidence, details=[heard])
            await self._handle_text(message, transcript.text, origin)
            return True

        draft = ExpenseDraft(
            draft_id=secrets.token_urlsafe(9),
            chat_id=chat_id,
            message_id=message["message_id"],
            amount=proposal.amount,
            currency=proposal.currency,
            description=proposal.description,
            date=proposal.date,
            source_text=proposal.source_text,
            source=proposal.source,
            merchant=proposal.merchant,
            evidence=proposal.evidence,
            details=proposal.details,
        )
        draft = await self._save_draft(draft)
        await show(f"¿Registro este gasto?\n\n{draft_summary(draft)}", draft_keyboard(draft))
        return True

    async def _handle_callback(self, cq: dict[str, Any]) -> None:
        cq_id = cq["id"]
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        if not self._allowed(chat_id):
            await self._bot.answer_callback_query(cq_id)
            return
        action, _, rest = (cq.get("data") or "").partition(":")
        draft_id, _, arg = rest.partition(":")
        bot_msg_id = msg.get("message_id")

        if action in (BUDGET_OK, BUDGET_NO):
            await self._handle_budget_callback(cq_id, chat_id, bot_msg_id, action, draft_id)
            return
        if action in (ACTION_OK, ACTION_NO):
            await self._handle_action_callback(cq_id, chat_id, bot_msg_id, action, draft_id)
            return
        if action == SET_GROUP:
            await self._handle_set_group(cq_id, chat_id, bot_msg_id, draft_id, arg)
            return
        if action == CANCEL:
            await self._drafts.delete(draft_id)
            await self._bot.answer_callback_query(cq_id, "Cancelado")
            await self._bot.edit_message_text(
                chat_id, bot_msg_id, "Borrador descartado. No registré nada."
            )
            return
        if action not in (CONFIRM, AS_NEW, IS_EXISTING, CONFIRM_IN_GROUP):
            await self._bot.answer_callback_query(cq_id)
            return

        draft = await self._drafts.claim(draft_id)
        if draft is None or draft.chat_id != chat_id:
            if draft is not None:
                await self._drafts.restore(draft)
            await self._bot.answer_callback_query(cq_id, "Este borrador ya no está disponible")
            await self._bot.edit_message_text(
                chat_id,
                bot_msg_id,
                "Este borrador expiró o ya fue procesado. Envíame el gasto de nuevo.",
            )
            return

        if action == CONFIRM_IN_GROUP and self._groups is not None:
            try:
                draft = await self._regroup(draft, arg)
            except Exception:
                log.exception("could not set group %r on %s", arg, draft.draft_id)
                await self._drafts.restore(draft)
                await self._bot.answer_callback_query(cq_id, "No pude cambiar el grupo")
                return

        try:
            if action == AS_NEW:
                result = await self._ledger.record_as_new(draft)
            elif action == IS_EXISTING:
                result = await self._ledger.record_into(draft, draft.candidates[int(arg)])
            else:
                result = await self._ledger.record(draft)
        except Exception:
            log.exception("ledger write failed for %s", draft.external_id)
            await self._drafts.restore(draft)
            await self._bot.answer_callback_query(cq_id, "No pude registrarlo, intenta de nuevo")
            await self._bot.edit_message_text(
                chat_id,
                bot_msg_id,
                "No pude registrar el gasto en el libro. Puedes reintentar.\n\n"
                + draft_summary(draft),
                reply_markup=draft_keyboard(draft),
            )
            return

        if result.outcome is WriteOutcome.AMBIGUOUS:
            draft = draft.model_copy(update={"candidates": result.candidates})
            await self._drafts.save(draft)
            await self._bot.answer_callback_query(cq_id, "¿Ya estaba registrado?")
            lines = "\n".join(f"{i + 1}) {c.label}" for i, c in enumerate(draft.candidates))
            await self._bot.edit_message_text(
                chat_id,
                bot_msg_id,
                f"{draft_summary(draft)}\n\nEncontré movimientos parecidos que ya están en el "
                f"libro:\n{lines}\n\n¿Es alguno de estos o es un gasto nuevo?",
                reply_markup=candidates_keyboard(draft),
            )
            return

        await self._bot.answer_callback_query(cq_id, "Listo")
        await self._bot.edit_message_text(
            chat_id,
            bot_msg_id,
            f"{_done_text(result)}\n\n" + draft_summary(draft, with_details=False),
        )

    async def _handle_set_group(
        self, cq_id: str, chat_id: int, bot_msg_id: int | None, draft_id: str, group: str
    ) -> None:
        draft = await self._drafts.get(draft_id)
        if draft is None or draft.chat_id != chat_id or self._groups is None:
            await self._bot.answer_callback_query(cq_id, "Este borrador ya no está disponible")
            return
        try:
            draft = await self._regroup(draft, group)
        except Exception:
            log.exception("could not set group %r on %s", group, draft_id)
            await self._bot.answer_callback_query(cq_id, "No pude cambiar el grupo")
            return
        await self._drafts.save(draft)
        await self._bot.answer_callback_query(cq_id, label(draft.group))
        await self._bot.edit_message_text(
            chat_id,
            bot_msg_id,
            f"¿Registro este gasto?\n\n{draft_summary(draft)}",
            reply_markup=draft_keyboard(draft),
        )
