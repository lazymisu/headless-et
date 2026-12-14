"""Deterministic parser for short expense messages in Spanish.

Examples it understands::

    "almuerzo 25.50"
    "gasté S/ 32 en taxi ayer"
    "uber $12,40"
    "supermercado 1.234,56 soles 03/12"

No LLM here: the amount always comes from the text the user typed.

It is a fast path for short notes only. Anything that reads like an instruction («borra las 2
cuentas…»), a question, an income or transfer, or a long sentence raises :class:`ParseError` so
the message goes to the agent instead of becoming an expense draft.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

_CURRENCY_WORDS = {
    "s/": "PEN",
    "s/.": "PEN",
    "sol": "PEN",
    "soles": "PEN",
    "pen": "PEN",
    "$": "USD",
    "us$": "USD",
    "usd": "USD",
    "dolar": "USD",
    "dólar": "USD",
    "dolares": "USD",
    "dólares": "USD",
    "€": "EUR",
    "eur": "EUR",
    "euro": "EUR",
    "euros": "EUR",
}

# A number with optional thousands separators and decimals (either "." or ",").
_NUM = r"\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?"
_CUR_PREFIX = r"(?:s/\.?|us\$|\$|€)"
_AMOUNT_RE = re.compile(
    rf"(?P<prefix>{_CUR_PREFIX})?\s*(?P<num>{_NUM})(?!\d|/)\s*(?P<suffix>soles|sol|pen|usd|d[oó]lares|d[oó]lar|euros?|eur)?\b",
    re.IGNORECASE,
)
_DATE_RE = re.compile(r"\b(?P<d>\d{1,2})/(?P<m>\d{1,2})(?:/(?P<y>\d{2,4}))?\b")
_GROUP_RE = re.compile(r"(?:^|\s)[#(]?(familiar|personal)\)?(?=\s|$|[,.])", re.IGNORECASE)
_RELATIVE_DAYS = {"hoy": 0, "ayer": 1, "anteayer": 2, "antier": 2}
_FILLER = {
    "gaste",
    "gasté",
    "pague",
    "pagué",
    "compre",
    "compré",
    "en",
    "de",
    "por",
    "un",
    "una",
    "el",
    "la",
    "los",
    "las",
    "me",
    "costo",
    "costó",
    "registra",
    "anota",
    "apunta",
}


_MAX_DESCRIPTION_WORDS = 6
"""A quick note («almuerzo con los chicos 45») is short. Longer text goes to the agent."""


def _wordset(*lines: str) -> frozenset[str]:
    return frozenset(w for line in lines for w in line.split())


# Words that make a message an instruction, a transfer or an income, not a quick expense note.
# Compared after folding accents and case, against whole words.
_COMMAND_WORDS = _wordset(
    # change data
    """
    borra borrar borrame elimina eliminar eliminame quita quitar crea crear creame cambia cambiar
    cambiame renombra renombrar archiva archivar mueve mover edita editar corrige corregir
    actualiza actualizar modifica modificar pausa pausar reactiva reactivar cancela cancelar
    configura configurar fija fijar pon ponme poner agrega agregar agregame anade anadir haz
    hazme hacer deshaz separa separar
    """,
    # ask for something
    """
    muestra muestrame mostrar ensena ensename lista listar listame dame dime explica explicame
    quiero necesito puedes podrias recuerdame avisame ayudame calcula calculame revisa revisame
    """,
    # not an expense: incomes and transfers
    """
    transferi transfiere transferir transferencia deposite depositaron deposito pagaron cobre
    recibi ingreso ingresos
    """,
    # account and budget admin
    """
    cuentas presupuesto presupuestos recurrente recurrentes
    """,
)
# A number right before one of these counts things («las 2 cuentas»), it is not money.
_COUNT_NOUNS = _wordset(
    """
    cuenta cuentas tarjeta tarjetas mes meses dia dias semana semanas ano anos vez veces persona
    personas grupo grupos movimiento movimientos gasto gastos presupuesto presupuestos categoria
    categorias ultimos ultimas primeros primeras
    """
)


def _fold(text: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)
    ).casefold()


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", _fold(text))


class ParseError(ValueError):
    """The message does not look like an expense we can register deterministically."""


@dataclass(frozen=True)
class ParsedExpense:
    amount: Decimal
    currency: str
    description: str
    date: date
    group: str | None = None
    """«familiar» or «personal» if the message names the group («taxi 18 familiar»)."""


def _to_decimal(raw: str) -> Decimal:
    # Decide which separator is the decimal one: the last one followed by 1-2 digits.
    m = re.search(r"[.,](\d{1,2})$", raw)
    if m:
        integer = re.sub(r"[.,]", "", raw[: m.start()])
        normalized = f"{integer}.{m.group(1)}"
    else:
        normalized = re.sub(r"[.,]", "", raw)
    try:
        return Decimal(normalized)
    except InvalidOperation as exc:  # pragma: no cover - regex guarantees digits
        raise ParseError(f"monto inválido: {raw}") from exc


def parse_expense(text: str, *, today: date, default_currency: str) -> ParsedExpense:
    working = text.strip()
    if not working:
        raise ParseError("mensaje vacío")
    if "?" in working or "¿" in working:
        raise ParseError("parece una pregunta")
    if _COMMAND_WORDS.intersection(_words(working)):
        raise ParseError("parece una instrucción, no un gasto")

    group: str | None = None
    groups = {g.lower() for g in _GROUP_RE.findall(working)}
    if len(groups) == 1:
        group = groups.pop()
        working = _GROUP_RE.sub(" ", working)

    # Date: explicit dd/mm[/yyyy] first, then relative words.
    when = today
    dm = _DATE_RE.search(working)
    if dm:
        year = int(dm["y"]) if dm["y"] else today.year
        if year < 100:
            year += 2000
        try:
            when = date(year, int(dm["m"]), int(dm["d"]))
        except ValueError as exc:
            raise ParseError("fecha inválida") from exc
        if not dm["y"] and when > today:
            when = when.replace(year=today.year - 1)
        working = working[: dm.start()] + " " + working[dm.end() :]
    else:
        for word, days in _RELATIVE_DAYS.items():
            pattern = re.compile(rf"\b{word}\b", re.IGNORECASE)
            if pattern.search(working):
                when = today - timedelta(days=days)
                working = pattern.sub(" ", working)
                break

    matches = list(_AMOUNT_RE.finditer(working))
    if not matches:
        raise ParseError("no encontré un monto")
    if len(matches) > 1:
        raise ParseError("encontré más de un monto")
    m = matches[0]
    after = _words(working[m.end() :])
    if not (m["prefix"] or m["suffix"]) and after and after[0] in _COUNT_NOUNS:
        raise ParseError("el número cuenta cosas, no es un monto")
    amount = _to_decimal(m["num"])
    if amount <= 0:
        raise ParseError("el monto debe ser mayor que cero")

    cur_token = (m["prefix"] or m["suffix"] or "").lower()
    currency = _CURRENCY_WORDS.get(cur_token, default_currency)

    rest = working[: m.start()] + " " + working[m.end() :]
    words = [w for w in re.split(r"\s+", rest) if w]
    # Drop filler at the edges only, so "pan de yema" keeps its "de".
    while words and words[0].lower().strip(",.") in _FILLER:
        words.pop(0)
    while words and words[-1].lower().strip(",.") in _FILLER:
        words.pop()
    description = " ".join(words).strip(" ,.-")
    if not description:
        raise ParseError("falta la descripción")
    if len(description.split()) > _MAX_DESCRIPTION_WORDS:
        raise ParseError("es muy largo para ser un gasto rápido")

    return ParsedExpense(
        amount=amount, currency=currency, description=description, date=when, group=group
    )


_QUESTION_STARTS = (
    "cuanto",
    "cuanta",
    "que ",
    "como ",
    "cual",
    "cuando",
    "donde",
    "por que",
    "porque",
    "me alcanza",
    "alcanza",
    "puedo",
    "podre",
    "dime",
    "muestrame",
    "ensename",
    "lista",
    "resume",
    "resumen",
    "compara",
    "en que",
    "hay ",
    "tengo",
    "debo",
    "quiero saber",
    "ayudame",
    "analiza",
)


def looks_like_question(text: str) -> bool:
    """Questions go to the agent even if they contain a number («¿cuánto gasté en 3 meses?»)."""
    folded = _fold(text).strip().lstrip("¿¡ ")
    return "?" in text or "¿" in text or folded.startswith(_QUESTION_STARTS)
