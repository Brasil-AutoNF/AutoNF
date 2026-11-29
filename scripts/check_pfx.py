"""Validate an A1 .pfx before installing it (used by the washfiscal-cert alias).

Usage: WF_PFX_PW=<senha> python scripts/check_pfx.py <caminho.pfx>
Exits non-zero if the file can't be opened with the password, lacks a
key/certificate pair, or is already expired.
"""
import datetime
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives.serialization import pkcs12

raw = Path(sys.argv[1]).read_bytes()
pw = os.environ["WF_PFX_PW"].encode()
try:
    key, cert, _ = pkcs12.load_key_and_certificates(raw, pw or None)
except Exception as exc:
    sys.exit(f"ERRO: nao consegui abrir o .pfx (senha errada?): {exc}")
if key is None or cert is None:
    sys.exit("ERRO: .pfx nao contem chave + certificado")
exp = cert.not_valid_after_utc
left = (exp - datetime.datetime.now(datetime.timezone.utc)).days
print(f"    titular : {cert.subject.rfc4514_string()}")
print(f"    validade: ate {exp:%d/%m/%Y} ({left} dias)")
if left < 0:
    sys.exit("ERRO: certificado JA VENCIDO — nao instalado")
if left < 30:
    print(f"    AVISO: vence em {left} dias", file=sys.stderr)
