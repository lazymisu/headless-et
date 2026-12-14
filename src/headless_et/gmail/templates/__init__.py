"""Pluggable per-bank templates. See :mod:`.base` to add one."""

from __future__ import annotations

from .base import BankTemplate, RegexTemplate, TemplateMismatch, parse_spanish_datetime
from .peru import BCP, INTERBANK

DEFAULT_TEMPLATES: tuple[BankTemplate, ...] = (BCP, INTERBANK)
"""Templates used when none are passed explicitly. Order matters: the first match wins."""

__all__ = [
    "BCP",
    "DEFAULT_TEMPLATES",
    "INTERBANK",
    "BankTemplate",
    "RegexTemplate",
    "TemplateMismatch",
    "parse_spanish_datetime",
]
