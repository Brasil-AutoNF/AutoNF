"""The shape of an NFS-e chave de acesso: one definition for every reader.

Fifty characters, and **not fifty digits**. From NT 009 release 3 (produção
07/12/2026) the last nine before the check digit become the série plus four
*alphanumeric* characters, and the official NT 009 schema already admits letters
where the CNPJ sits. The old `\\d{50}` lived in five modules and would have
404ed the client's own nota.

Only the shape is checked here, and loosely on purpose: the field layout is
SEFIN's, and the real authorization is always that the chave is one of ours in
`invoices` (§4.7). What the shape does guarantee is that a chave taken from a
URL can be used as a file name under `/data`: ASCII, no separator, no dot.
"""
from __future__ import annotations

import re

TAMANHO = 50

# It opens with the IBGE code of the município, which is always digits. That is
# also what lets `encontrar` tell "NFS3205…" (the XML's Id) from the chave.
_FORMA = r"[0-9]{6}[0-9A-Z]{44}"
_RE = re.compile(_FORMA)


def valida(chave: str) -> bool:
    """Whether this is exactly a chave, as SEFIN writes it (upper case)."""
    return _RE.fullmatch(chave or "") is not None


def limpar(bruto: str) -> str:
    """What a person typed or pasted, reduced to the chave's characters.

    Spaces, dots and case go, and so does a label or the "NFS" prefix in front.
    The result still has to pass `valida`.
    """
    return re.sub(r"[^0-9A-Z]", "", (bruto or "").upper()).lstrip(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZ")


def encontrar(texto: str) -> list[str]:
    """Every chave in a free-text file."""
    return _RE.findall(texto)
