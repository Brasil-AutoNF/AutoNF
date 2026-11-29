"""SERPRO Consulta CPF — the legal name behind a CPF.

Why this exists: `xNome` is mandatory in the DPS schema (omitting it inside
`toma` is rejected with E1235) and SEFIN never looks the name up — it copies
whatever we send straight onto the authorized NFS-e. The names we hold come
from VendPago self-registration ("Wilson", "Aline lobo"), which are not legal
names, so an invoice built from them states the wrong Nome/Razão Social.

This is the only official automated CPF → Nome source (gov.br API store,
contracted, billed per query). It is therefore *optional* infrastructure: with
no credentials, or on any failure, the lookup returns None and the invoice goes
out **sem tomador informado** — never with a guessed name (CONTRACT §4.4).

API: OAuth2 client_credentials against /token, then
GET /consulta-cpf-df/v1/cpf/{cpf} → {"ni", "nome", "situacao": {...}}.
"""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger("washfiscal.serpro")


class SerproCpf:
    def __init__(self, base_url: str, key: str, secret: str, timeout: float = 10.0):
        self.base_url = base_url.rstrip("/")
        self.key = key
        self.secret = secret
        self.timeout = timeout
        self.session = requests.Session()
        self._token: str | None = None
        self._token_expires_at = 0.0

    def _access_token(self) -> str | None:
        if self._token and time.time() < self._token_expires_at:
            return self._token
        resp = self.session.post(
            f"{self.base_url}/token",
            auth=(self.key, self.secret),
            data={"grant_type": "client_credentials"},
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            log.error("SERPRO token request failed: HTTP %s %s",
                      resp.status_code, resp.text[:200])
            return None
        body = resp.json()
        self._token = body.get("access_token")
        # Renew a minute early rather than racing the expiry mid-emission.
        self._token_expires_at = time.time() + max(int(body.get("expires_in", 3600)) - 60, 0)
        return self._token

    def nome(self, cpf: str) -> str | None:
        """The Receita-registered name for a CPF, or None if it cannot be
        established. None is a normal outcome (no contract, outage, CPF not
        found) and the caller must degrade to sem tomador informado."""
        token = self._access_token()
        if token is None:
            return None
        resp = self.session.get(
            f"{self.base_url}/consulta-cpf-df/v1/cpf/{cpf}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            log.warning("SERPRO CPF lookup failed: HTTP %s %s",
                        resp.status_code, resp.text[:200])
            return None
        body = resp.json()
        nome = (body.get("nome") or "").strip()
        situacao = (body.get("situacao") or {}).get("descricao", "?")
        if not nome:
            log.warning("SERPRO returned no name for a CPF (situação %s)", situacao)
            return None
        if situacao.casefold() != "regular":
            # Still usable — SEFIN validates the document, not our opinion of it
            # — but worth knowing when an invoice is later rejected (E0207).
            log.warning("CPF situação is %r, not Regular", situacao)
        return nome


def from_config(cfg) -> SerproCpf | None:
    if not (cfg.serpro_key and cfg.serpro_secret):
        return None
    return SerproCpf(cfg.serpro_base_url, cfg.serpro_key, cfg.serpro_secret)
