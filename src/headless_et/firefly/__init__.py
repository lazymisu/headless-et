"""Firefly III client and create-or-enrich deduplication."""

from .client import (
    FireflyClient,
    FireflyConnectionError,
    FireflyDuplicateError,
    FireflyError,
    FireflyNotFoundError,
    FireflyValidationError,
)
from .dedup import (
    DedupConfig,
    Ledger,
    Match,
    MatchReason,
    Outcome,
    Result,
    merchant_similarity,
    normalize_merchant,
)
from .models import (
    Account,
    AttachmentRef,
    NewTransaction,
    Pagination,
    TransactionGroup,
    TransactionLinkRef,
    TransactionSplit,
    TransactionType,
)

__all__ = [
    "Account",
    "AttachmentRef",
    "DedupConfig",
    "FireflyClient",
    "FireflyConnectionError",
    "FireflyDuplicateError",
    "FireflyError",
    "FireflyNotFoundError",
    "FireflyValidationError",
    "Ledger",
    "Match",
    "MatchReason",
    "NewTransaction",
    "Outcome",
    "Pagination",
    "Result",
    "TransactionGroup",
    "TransactionLinkRef",
    "TransactionSplit",
    "TransactionType",
    "merchant_similarity",
    "normalize_merchant",
]
