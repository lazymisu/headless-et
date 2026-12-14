"""Create-or-enrich: store a movement once, no matter how many sources report it.

The same purchase can arrive as a Telegram message, a receipt photo and a card email. Before
writing, :class:`Ledger` looks for an existing transaction that is the same movement:

1. **external_id**: an exact match on the source's stable id (e.g. the Gmail message id) wins.
2. **heuristic**: same type, same amount (or same foreign amount), a date within a window and a
   similar merchant name.

Each source names its ids ``<source>:<id>`` (``telegram:1:7``, ``gmail:18c2…``). Firefly keeps one
``external_id`` per transaction, so when a movement is enriched from a second source, that
source's id is recorded in the notes as a ``Ref: <source>:<id>`` line. A transaction's *evidence
ids* are its ``external_id`` plus those refs. The rule between ids is:

- the incoming id is among the evidence ids: it is that movement (exact match);
- the transaction already has evidence from the *same source* with another id: two separate
  movements (two identical coffees, two card emails), never merged;
- evidence only from *other* sources: the heuristic decides, so a chat entry and the card email
  for the same charge become one transaction.

If one transaction matches, it is *enriched*: empty fields are filled, tags are merged and notes
are appended. Amount, date, accounts and description are never overwritten. If no transaction
matches, a new one is created. If the evidence is not enough to choose, nothing is written and the
candidates are returned so the agent can ask the user.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

from .client import FireflyClient
from .models import NewTransaction, TransactionGroup, TransactionSplit, TransactionType

# Names Firefly or banks use for "unknown counterparty".
_EMPTY_COUNTERPARTIES = {"", "(no name)", "(sin nombre)", "cash account", "(cash)"}

# Legal-form suffixes and filler words that do not help tell merchants apart.
_MERCHANT_STOPWORDS = {
    "sa", "sac", "saa", "sas", "srl", "eirl", "ltda", "ltd", "inc", "llc", "corp", "cia",
    "co", "spa", "the", "de", "del", "la", "el", "los", "las", "y", "and", "www", "com",
    "pe", "mx", "ar", "cl", "es", "net", "org", "pos", "compra", "pago", "tienda",
}  # fmt: skip


def normalize_merchant(name: str | None) -> str:
    """Lowercase, strip accents, punctuation, digits and legal suffixes.

    ``"PAYPAL *NETFLIX.COM 1234"`` becomes ``"paypal netflix"``.
    """
    if not name:
        return ""
    text = unicodedata.normalize("NFKD", name)
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    # "s.a.c." -> "sac" so legal suffixes written with dots are dropped too.
    text = re.sub(r"\b(?:[a-z]\.){2,}", lambda m: m.group(0).replace(".", ""), text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    tokens = [t for t in text.split() if not t.isdigit() and t not in _MERCHANT_STOPWORDS]
    return " ".join(tokens)


def merchant_similarity(a: str | None, b: str | None) -> float | None:
    """Similarity in ``[0, 1]`` between two merchant names, or ``None`` if either is unknown."""
    if _is_empty_counterparty(a) or _is_empty_counterparty(b):
        return None
    na, nb = normalize_merchant(a), normalize_merchant(b)
    if not na or not nb:
        return None
    if na == nb:
        return 1.0
    ta, tb = set(na.split()), set(nb.split())
    # "netflix" vs "paypal netflix": one name contained in the other.
    if ta <= tb or tb <= ta:
        return 0.9
    jaccard = len(ta & tb) / len(ta | tb)
    ratio = difflib.SequenceMatcher(None, na, nb).ratio()
    return max(jaccard, ratio)


def _is_empty_counterparty(name: str | None) -> bool:
    return name is None or name.strip().lower() in _EMPTY_COUNTERPARTIES


@dataclass(frozen=True)
class DedupConfig:
    date_window_days: int = 3
    """Card charges often post one to three days after the purchase."""
    amount_tolerance: Decimal = Decimal("0")
    """Absolute tolerance on the amount. Keep at 0 unless a source rounds amounts."""
    merchant_threshold: float = 0.6
    """Minimum :func:`merchant_similarity` to treat two merchant names as the same."""
    clear_winner_margin: float = 0.15
    """Score lead the best candidate needs over the runner-up to be chosen automatically."""
    auto_match_unknown_merchant: bool = False
    """If True, a single same-amount candidate with no merchant info on one side is enriched.
    If False (default), it is returned as ambiguous so the user confirms."""


class MatchReason(StrEnum):
    EXTERNAL_ID = "external_id"
    HEURISTIC = "heuristic"


@dataclass(frozen=True)
class Match:
    group: TransactionGroup
    split: TransactionSplit
    reason: MatchReason
    score: float
    merchant_similarity: float | None = None
    days_apart: int = 0


class Outcome(StrEnum):
    CREATED = "created"
    ENRICHED = "enriched"
    UNCHANGED = "unchanged"
    """A match was found and it already had everything the incoming evidence carries."""
    AMBIGUOUS = "ambiguous"
    """Nothing written. ``candidates`` holds the possible matches for the user to choose from."""


@dataclass
class Result:
    outcome: Outcome
    group: TransactionGroup | None = None
    match: Match | None = None
    changes: dict[str, Any] = field(default_factory=dict)
    candidates: list[Match] = field(default_factory=list)


REF_PREFIX = "Ref: "
"""Notes line that records the id of a source other than the one in ``external_id``."""

_REF_LINE = re.compile(rf"^{re.escape(REF_PREFIX)}(\S+)\s*$", re.MULTILINE)


def id_source(external_id: str) -> str:
    """Source part of a ``<source>:<id>`` external id (``"gmail:abc"`` -> ``"gmail"``)."""
    return external_id.split(":", 1)[0].strip().lower()


def evidence_ids(split: TransactionSplit) -> set[str]:
    """``external_id`` plus every ``Ref:`` id recorded in the notes."""
    ids = set(_REF_LINE.findall(split.notes or ""))
    if split.external_id:
        ids.add(split.external_id)
    return ids


def _same_source_conflict(known: set[str], incoming: str) -> bool:
    source = id_source(incoming)
    return any(id_source(known_id) == source and known_id != incoming for known_id in known)


def _amount_matches(split: TransactionSplit, tx: NewTransaction, tolerance: Decimal) -> bool:
    if (
        split.currency_code is None
        or tx.currency_code is None
        or split.currency_code == tx.currency_code
    ) and abs(split.amount - tx.amount) <= tolerance:
        return True
    # A purchase in USD booked in PEN keeps the USD amount as the foreign amount.
    return (
        split.foreign_amount is not None
        and tx.currency_code is not None
        and split.foreign_currency_code == tx.currency_code
        and abs(split.foreign_amount - tx.amount) <= tolerance
    )


def score_candidate(
    split: TransactionSplit, tx: NewTransaction, config: DedupConfig
) -> tuple[float, float | None, int] | None:
    """Score how likely ``split`` is the same movement as ``tx``.

    Returns ``(score, merchant_similarity, days_apart)`` or ``None`` if it cannot be the same.
    """
    if split.type != tx.type:
        return None
    if tx.external_id and _same_source_conflict(evidence_ids(split), tx.external_id):
        # The same source already reported a different movement here: two separate charges.
        return None
    if not _amount_matches(split, tx, config.amount_tolerance):
        return None
    days_apart = abs((split.date.date() - tx.day).days)
    if days_apart > config.date_window_days:
        return None

    similarity = merchant_similarity(split.counterparty, tx.counterparty)
    if similarity is None:
        similarity_desc = merchant_similarity(split.description, tx.description)
        if similarity_desc is not None and similarity_desc >= config.merchant_threshold:
            similarity = similarity_desc
    if similarity is not None and similarity < config.merchant_threshold:
        return None

    merchant_part = similarity if similarity is not None else 0.0
    date_part = 1 - days_apart / (config.date_window_days + 1)
    return merchant_part + 0.25 * date_part, similarity, days_apart


def compute_enrichment(split: TransactionSplit, tx: NewTransaction) -> dict[str, Any]:
    """Fields to send to Firefly so ``split`` carries the evidence in ``tx``.

    Only fills gaps: never touches amount, date, description or existing accounts.
    """
    changes: dict[str, Any] = {}
    notes_to_add: list[str] = []
    if tx.notes and tx.notes.strip() not in (split.notes or ""):
        notes_to_add.append(tx.notes)
    if tx.external_id and split.external_id and tx.external_id not in evidence_ids(split):
        # Firefly holds one external_id: keep the first and record this one as a ref.
        notes_to_add.append(f"{REF_PREFIX}{tx.external_id}")
    for name in ("external_id", "external_url", "category_name", "budget_id"):
        incoming = getattr(tx, name)
        if incoming and not getattr(split, name):
            changes[name] = incoming

    merged_tags = list(split.tags)
    for tag in tx.tags:
        if tag not in merged_tags:
            merged_tags.append(tag)
    if merged_tags != list(split.tags):
        changes["tags"] = merged_tags

    if notes_to_add:
        existing = (split.notes or "").strip()
        changes["notes"] = "\n\n".join([existing, *notes_to_add] if existing else notes_to_add)

    if tx.counterparty and _is_empty_counterparty(split.counterparty):
        key = "source_name" if split.type is TransactionType.DEPOSIT else "destination_name"
        changes[key] = tx.counterparty
    return changes


class Ledger:
    """Create-or-enrich on top of :class:`FireflyClient`."""

    def __init__(self, client: FireflyClient, config: DedupConfig | None = None) -> None:
        self.client = client
        self.config = config or DedupConfig()

    async def find_matches(self, tx: NewTransaction) -> list[Match]:
        """Possible existing copies of ``tx``, best first. Does not write."""
        if tx.external_id:
            for group in await self.client.find_by_external_id(tx.external_id):
                for split in group.transactions:
                    if split.external_id == tx.external_id:
                        return [Match(group, split, MatchReason.EXTERNAL_ID, score=2.0)]

        window = self.config.date_window_days
        start, end = tx.day - timedelta(days=window), tx.day + timedelta(days=window)
        matches: list[Match] = []
        async for group in self.client.iter_transactions(start, end, type=tx.type):
            for split in group.transactions:
                if tx.external_id and tx.external_id in evidence_ids(split):
                    # Recorded earlier as a ref: same movement, whatever the heuristic says.
                    return [Match(group, split, MatchReason.EXTERNAL_ID, score=2.0)]
                scored = score_candidate(split, tx, self.config)
                if scored is None:
                    continue
                score, similarity, days_apart = scored
                matches.append(
                    Match(group, split, MatchReason.HEURISTIC, score, similarity, days_apart)
                )
        matches.sort(key=lambda m: (-m.score, m.days_apart))
        return matches

    def choose(self, matches: list[Match]) -> Match | list[Match] | None:
        """Pick the match to enrich, ``None`` to create, or a list when the user must decide."""
        if not matches:
            return None
        best = matches[0]
        if best.reason is MatchReason.EXTERNAL_ID:
            return best
        if best.merchant_similarity is None:
            if len(matches) == 1 and self.config.auto_match_unknown_merchant:
                return best
            return matches
        if len(matches) > 1 and best.score - matches[1].score < self.config.clear_winner_margin:
            return matches
        return best

    async def create_or_enrich(self, tx: NewTransaction) -> Result:
        matches = await self.find_matches(tx)
        choice = self.choose(matches)
        if isinstance(choice, list):
            return Result(Outcome.AMBIGUOUS, candidates=choice)
        if choice is None:
            return await self.create(tx)
        return await self.enrich(choice, tx)

    async def create(self, tx: NewTransaction) -> Result:
        group = await self.client.create_transaction(tx)
        return Result(Outcome.CREATED, group=group)

    async def enrich(self, match: Match, tx: NewTransaction) -> Result:
        changes = compute_enrichment(match.split, tx)
        if not changes:
            return Result(Outcome.UNCHANGED, group=match.group, match=match)
        group = await self.client.update_transaction(
            match.group.id, match.split.transaction_journal_id, changes
        )
        return Result(Outcome.ENRICHED, group=group, match=match, changes=changes)
