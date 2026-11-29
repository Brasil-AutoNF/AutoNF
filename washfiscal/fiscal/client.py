"""HTTP client for the SEFIN Nacional NFS-e API (mTLS with the A1 certificate)."""

import base64
import gzip
from dataclasses import dataclass
from typing import Any

import requests

from .certificate import Certificate


@dataclass
class EmissionResult:
    ok: bool
    status_code: int
    chave_acesso: str | None
    nfse_xml: bytes | None
    raw: dict[str, Any] | str


class SefinClient:
    def __init__(self, base_url: str, cert: Certificate, timeout: int = 60):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session = requests.Session()
        self.session.cert = (cert.cert_file, cert.key_file)
        self.session.headers.update({"Content-Type": "application/json"})

    def emit_dps(self, signed_dps_xml: bytes) -> EmissionResult:
        payload = {"dpsXmlGZipB64": base64.b64encode(gzip.compress(signed_dps_xml)).decode()}
        resp = self.session.post(f"{self.base_url}/nfse", json=payload, timeout=self.timeout)
        body = _json_or_text(resp)

        chave = None
        nfse_xml = None
        if isinstance(body, dict):
            chave = body.get("chaveAcesso")
            b64 = body.get("nfseXmlGZipB64")
            if b64:
                nfse_xml = gzip.decompress(base64.b64decode(b64))

        return EmissionResult(
            ok=resp.status_code in (200, 201),
            status_code=resp.status_code,
            chave_acesso=chave,
            nfse_xml=nfse_xml,
            raw=body,
        )

    def get_nfse(self, chave_acesso: str) -> tuple[int, dict[str, Any] | str]:
        resp = self.session.get(f"{self.base_url}/nfse/{chave_acesso}", timeout=self.timeout)
        return resp.status_code, _json_or_text(resp)

    def get_dps(self, dps_id: str) -> tuple[int, dict[str, Any] | str]:
        """Consult by DPS id — used for idempotency after a timeout."""
        resp = self.session.get(f"{self.base_url}/dps/{dps_id}", timeout=self.timeout)
        return resp.status_code, _json_or_text(resp)

    def get_danfse(self, chave_acesso: str) -> tuple[int, bytes]:
        """DANFSe PDF for an authorized NFS-e (served by the client portal).

        Build this client on `cfg.danfse_base_url` (the ADN), NOT on
        `cfg.sefin_base_url`: SefinNacional answers 501 to /danfse in both
        ambientes. Same certificate, different host.
        """
        resp = self.session.get(f"{self.base_url}/danfse/{chave_acesso}",
                                timeout=self.timeout)
        return resp.status_code, resp.content


def _json_or_text(resp: requests.Response) -> dict[str, Any] | str:
    try:
        return resp.json()
    except ValueError:
        return resp.text
