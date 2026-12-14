"""Keep Firefly in step with the card emails: Gmail history sync, push and polling.

Every trigger (Pub/Sub pull, push endpoint, poll timer) only wakes :meth:`GmailWorker.run`; the
actual work is always :meth:`GmailSync.sync`, which reads Gmail's history since the last cursor.
So a missed notification is caught by the next poll, and a notification never causes double work.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Sequence
from email.utils import parseaddr

from .api import GmailApi, HistoryExpired
from .ingest import CardEmailIngestor, IngestResult, Status
from .mime import parse_email
from .settings import GmailSettings
from .state import GmailState
from .templates import BankTemplate

log = logging.getLogger(__name__)


def sender_allowlist(templates: Sequence[BankTemplate], extra: Sequence[str]) -> list[str]:
    senders: list[str] = []
    for template in templates:
        senders += [s.lower() for s in getattr(template, "senders", ())]
    senders += [s.lower() for s in extra]
    return list(dict.fromkeys(senders))


def sender_allowed(sender: str, allowlist: Sequence[str]) -> bool:
    sender = sender.lower()
    for allowed in allowlist:
        if allowed.startswith("@"):
            domain = allowed[1:]
            if sender.endswith(f"@{domain}") or sender.endswith(f".{domain}"):
                return True
        elif sender == allowed:
            return True
    return False


def search_query(allowlist: Sequence[str], lookback_days: int) -> str:
    terms = [s.lstrip("@") for s in allowlist]
    return f"from:({' OR '.join(terms)}) newer_than:{lookback_days}d"


class GmailSync:
    def __init__(
        self,
        api: GmailApi,
        state: GmailState,
        ingestor: CardEmailIngestor,
        *,
        allowlist: Sequence[str],
        lookback_days: int = 7,
    ) -> None:
        self.api = api
        self.state = state
        self.ingestor = ingestor
        self.allowlist = list(allowlist)
        self.lookback_days = lookback_days
        self._lock = asyncio.Lock()

    async def _full_scan(self) -> tuple[list[str], str]:
        # Take the cursor first: anything arriving during the scan shows up in the next sync.
        history_id = await self.api.profile_history_id()
        ids = await self.api.list_message_ids(search_query(self.allowlist, self.lookback_days))
        return list(reversed(ids)), history_id  # oldest first

    async def sync(self) -> list[IngestResult]:
        async with self._lock:
            cursor = await self.state.history_id()
            if cursor is None:
                ids, new_cursor = await self._full_scan()
            else:
                try:
                    ids, new_cursor = await self.api.history_message_ids(cursor)
                except HistoryExpired:
                    log.warning("gmail history %s expired; rescanning", cursor)
                    ids, new_cursor = await self._full_scan()
            pending = list(dict.fromkeys([*await self.state.retry_ids(), *ids]))
            results = []
            for gmail_id in pending:
                result = await self.process(gmail_id)
                if result is not None:
                    results.append(result)
            await self.state.set_history_id(new_cursor)
            return results

    async def process(self, gmail_id: str) -> IngestResult | None:
        if await self.state.is_done(gmail_id):
            return None
        try:
            sender = parseaddr(await self.api.message_sender(gmail_id))[1]
            if not sender_allowed(sender, self.allowlist):
                # Not a bank: never read the body, never send it anywhere.
                return None
            raw, internal_date = await self.api.message_raw(gmail_id)
            email = parse_email(raw, gmail_id=gmail_id, internal_date_ms=internal_date)
            result = await self.ingestor.ingest(email)
        except Exception:
            # Firefly, Gmail or Claude unavailable: try this message again next sync.
            log.exception("gmail %s: ingestion failed; will retry", gmail_id)
            await self.state.add_retry(gmail_id)
            return None
        if result.status is Status.NEEDS_REVIEW:
            charge = result.charge
            await self.state.push_review(
                {
                    "gmail_id": gmail_id,
                    "subject": email.subject,
                    "sender": email.sender,
                    "detail": result.detail,
                    "amount": format(charge.amount, "f") if charge else None,
                    "currency": charge.currency if charge else None,
                    "merchant": charge.merchant if charge else None,
                    "date": charge.occurred_at.isoformat() if charge else None,
                    "candidates": result.candidates,
                }
            )
        await self.state.mark_done(gmail_id, result.record())
        log.info("gmail %s: %s %s", gmail_id, result.status.value, result.detail)
        return result

    async def resolve(self, gmail_id: str, group_id: str | None) -> IngestResult:
        """Answer to a review item: ``group_id`` is the same movement, ``None`` means a new one."""
        raw, internal_date = await self.api.message_raw(gmail_id)
        email = parse_email(raw, gmail_id=gmail_id, internal_date_ms=internal_date)
        if group_id is None:
            result = await self.ingestor.ingest_as_new(email)
        else:
            result = await self.ingestor.ingest_into(email, group_id)
        await self.state.mark_done(gmail_id, result.record())
        return result


class GmailWorker:
    """Background loops: poll timer, Pub/Sub pull and the daily ``watch`` renewal."""

    def __init__(self, sync: GmailSync, api: GmailApi, settings: GmailSettings) -> None:
        self.sync = sync
        self.api = api
        self.settings = settings
        self._wake = asyncio.Event()

    def notify(self) -> None:
        """Something changed in the mailbox (push delivery): sync now."""
        self._wake.set()

    async def run(self) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._sync_loop())
            if self.settings.pubsub_topic:
                tasks.create_task(self._watch_loop())
            if self.settings.pubsub_subscription:
                tasks.create_task(self._pull_loop())

    async def _sync_loop(self) -> None:
        while True:
            try:
                await self.sync.sync()
            except Exception:
                log.exception("gmail sync failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.settings.poll_interval_seconds)
            self._wake.clear()

    async def _watch_loop(self) -> None:
        # Gmail stops pushing after 7 days unless watch is called again; renew daily.
        while True:
            try:
                await self.api.watch(self.settings.pubsub_topic, self.settings.label_ids)
                log.info("gmail watch renewed on %s", self.settings.pubsub_topic)
                delay = 24 * 3600
            except Exception:
                log.exception("gmail watch failed")
                delay = 600
            await asyncio.sleep(delay)

    async def _pull_loop(self) -> None:
        while True:
            try:
                if await self.api.pubsub_pull(self.settings.pubsub_subscription):
                    self.notify()
                else:
                    await asyncio.sleep(5)  # pull can return at once when there is nothing
            except Exception:
                log.exception("pub/sub pull failed")
                await asyncio.sleep(30)
