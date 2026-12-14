"""Templates for Peruvian banks.

The formats follow the card alerts these banks send (field labels such as «Monto», «Empresa» or
«Comercio»). Banks change their emails without notice: when a template stops matching, the email
falls back to the verified Claude extraction, and the fixture in ``tests/gmail/fixtures`` shows
which version a template was written for. Calibrate a template by adding a real (anonymised)
email as a fixture.
"""

from __future__ import annotations

from .base import RegexTemplate

_VALUE_LINE = r"[:\s]*\n?\s*(?P<value>[^\n]+)"

BCP = RegexTemplate(
    name="bcp-consumo",
    bank="bcp",
    senders=("@notificacionesbcp.com.pe", "@bcp.com.pe"),
    movement_subject=r"consumo|compra|devoluci[oó]n|extorno",
    refund_subject=r"devoluci[oó]n|extorno",
    amount=r"^\s*(?:monto|importe)(?: total)?" + _VALUE_LINE,
    merchant=r"^\s*(?:empresa|comercio|establecimiento)" + _VALUE_LINE,
    date=r"^\s*fecha(?: y hora)?" + _VALUE_LINE,
    card_last4=r"^\s*(?:n[uú]mero de )?tarjeta(?: de (?:cr[eé]dito|d[eé]bito))?(?: bcp)?"
    + _VALUE_LINE,
    operation_id=r"^\s*(?:n[uú]mero de )?operaci[oó]n" + _VALUE_LINE,
)

INTERBANK = RegexTemplate(
    name="interbank-consumo",
    bank="interbank",
    senders=("@netinterbank.com.pe", "@interbank.pe", "@intercorp.com.pe"),
    movement_subject=r"consumo|compra|devoluci[oó]n|extorno",
    refund_subject=r"devoluci[oó]n|extorno",
    amount=r"^\s*(?:monto|importe)(?: de la compra| del consumo)?" + _VALUE_LINE,
    merchant=r"^\s*(?:comercio|establecimiento|empresa)" + _VALUE_LINE,
    date=r"^\s*fecha(?: y hora)?(?: de la operaci[oó]n)?" + _VALUE_LINE,
    card_last4=r"^\s*tarjeta(?: de (?:cr[eé]dito|d[eé]bito))?(?: interbank)?" + _VALUE_LINE,
    operation_id=r"^\s*(?:n[uú]mero de )?(?:operaci[oó]n|referencia)" + _VALUE_LINE,
)
