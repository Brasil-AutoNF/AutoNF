"""How the panel writes dates, documents, percentages and money for a person.

Display only. Nothing here feeds the database, the CSV exports or anything
sent to SEFIN: the CSVs keep `extrato._virgula` (no thousands separator, so
the accountant's SUM works) and ISO dates.
"""
from __future__ import annotations

import re


def data(iso: str | None) -> str:
    """`2026-12-09` (or a longer ISO timestamp) as `09/12/2026`. Anything that
    is not an ISO date is returned as it came."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(iso or ""))
    if not m:
        return str(iso or "")
    a, mes, d = m.groups()
    return f"{d}/{mes}/{a}"


def documento(digitos: str | None) -> str:
    """A CNPJ (14 digits) or CPF (11) with its punctuation; anything else as
    it came. Never used on a masked value: only on the company's own CNPJ."""
    d = re.sub(r"\D", "", str(digitos or ""))
    if len(d) == 14:
        return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"
    if len(d) == 11:
        return f"{d[:3]}.{d[3:6]}.{d[6:9]}-{d[9:]}"
    return str(digitos or "")


def percentual(valor: str | float | None) -> str:
    """`6.00` as `6,00%`."""
    texto = str(valor if valor is not None else "").strip()
    if not texto:
        return ""
    return texto.replace(".", ",") + "%"


def plural(n: int, um: str, varios: str) -> str:
    return f"{n} {um if n == 1 else varios}"
