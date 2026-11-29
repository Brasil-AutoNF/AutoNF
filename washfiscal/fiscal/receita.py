"""Razão social behind a CNPJ — the legal name of a company tomador.

Same rule as a person's name (CONTRACT §4.4b): `xNome` is mandatory and SEFIN
prints it verbatim, and the registry names are self-typed ("Obras Construcoe"
is a real row), so only a Receita name may be sent.

Unlike a CPF, a company's razão social is **public data**: the Receita
publishes the whole CNPJ base, so this needs no contract, no credentials and no
per-query billing — which is why company names resolve automatically from day
one while people's names wait on SERPRO.

The public mirrors are free and therefore unreliable — measured 2026-07-14:
BrasilAPI answered 429 (shared-IP rate limit) and minhareceita 503, while
cnpj.ws answered. So we try them in order and take the first that answers; a
name is fetched once per company and cached forever, so this runs rarely.
Every failure path returns None and the invoice degrades to **sem tomador
informado** — never a guessed name.
"""
from __future__ import annotations

import logging

import requests

log = logging.getLogger("washfiscal.receita")

# All three expose the legal name as `razao_social`.
DEFAULT_SOURCES = (
    "https://brasilapi.com.br/api/cnpj/v1/{cnpj}",
    "https://publica.cnpj.ws/cnpj/{cnpj}",
    "https://minhareceita.org/{cnpj}",
)


class ReceitaCnpj:
    def __init__(self, sources: tuple[str, ...] = DEFAULT_SOURCES,
                 timeout: float = 10.0):
        self.sources = sources
        self.timeout = timeout
        self.session = requests.Session()

    def nome(self, cnpj: str) -> str | None:
        """The razão social for a CNPJ, or None if no source could establish it.
        None is a normal outcome (offline box, unknown CNPJ, every mirror down)
        and the caller must degrade to sem tomador informado."""
        for template in self.sources:
            nome = self._query(template, cnpj)
            if nome:
                return nome
        log.warning("No source could resolve the razão social of CNPJ %s", cnpj)
        return None

    def _query(self, template: str, cnpj: str) -> str | None:
        url = template.format(cnpj=cnpj)
        try:
            resp = self.session.get(url, timeout=self.timeout)
        except requests.RequestException as exc:
            log.warning("CNPJ lookup failed (%s): %s", url, exc)
            return None
        if resp.status_code != 200:
            log.warning("CNPJ lookup failed (%s): HTTP %s", url, resp.status_code)
            return None
        try:
            body = resp.json()
        except ValueError:
            log.warning("CNPJ lookup returned no JSON (%s)", url)
            return None
        # razao_social is the legal name; nome_fantasia is the trade name and is
        # NOT what the NFS-e asks for.
        nome = (body.get("razao_social") or "").strip()
        if not nome:
            log.warning("CNPJ %s: no razão social in the reply from %s", cnpj, url)
            return None
        return nome


def from_config(cfg) -> ReceitaCnpj:
    """Always available: public data, no credentials to configure."""
    sources = getattr(cfg, "cnpj_sources", None) or DEFAULT_SOURCES
    return ReceitaCnpj(tuple(sources))
