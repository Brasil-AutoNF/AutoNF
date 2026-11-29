"""Shared fixtures: throwaway signing certificate + in-memory config/db."""

import datetime
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from washfiscal.fiscal.certificate import Certificate


@pytest.fixture(scope="session")
def throwaway_cert() -> Certificate:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TESTE:00000000000000")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return Certificate(
        key_pem=key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        ),
        cert_pem=cert.public_bytes(serialization.Encoding.PEM),
        ca_pems=[],
        cert_file="",
        key_file="",
    )


def codigo_sem_texto(caminho) -> str:
    """A module's executable code with every docstring removed.

    The structural "this module cannot emit" tests grep source for the names of
    the emission machinery. They must read the *code*, not the prose: both
    `saldo.py` and `recon.py` explain at length why they do not emit, and
    naming `emit_recharge` in order to say it is gone would otherwise trip the
    very test that is meant to catch it coming back.
    """
    import ast
    from pathlib import Path

    tree = ast.parse(Path(caminho).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
            continue
        corpo = getattr(node, "body", [])
        if (corpo and isinstance(corpo[0], ast.Expr)
                and isinstance(corpo[0].value, ast.Constant)
                and isinstance(corpo[0].value.value, str)):
            corpo.pop(0)
            if not corpo:  # a body that was nothing but its docstring
                corpo.append(ast.Pass())
    return ast.unparse(ast.fix_missing_locations(tree))


# --- the official DPS schemas (tests/fixtures/xsd-LEIAME.txt) ---------------

_XSD_DIR = Path(__file__).parent / "fixtures"


def _dps_schema(pasta: str, destino: Path):
    """Compile an official XSD set with its `^...$` patterns de-anchored.

    In XSD regex `^` and `$` are literal characters (patterns are implicitly
    anchored), so libxml2 would refuse every `serie`; SEFIN reads them as
    anchors. Stripping them in a temp copy gives libxml2 SEFIN's reading
    without touching the official files."""
    from lxml import etree

    destino.mkdir(parents=True, exist_ok=True)
    for f in (_XSD_DIR / pasta).glob("*.xsd"):
        arvore = etree.parse(str(f))
        for p in arvore.iter("{http://www.w3.org/2001/XMLSchema}pattern"):
            v = p.get("value")
            if v.startswith("^") and v.endswith("$"):
                p.set("value", v[1:-1])
        arvore.write(str(destino / f.name))
    return etree.XMLSchema(etree.parse(str(destino / "DPS_v1.01.xsd")))


@pytest.fixture(scope="session")
def xsd_20260209(tmp_path_factory):
    """The layout produção accepts until the NT 009 switch."""
    return _dps_schema("xsd-20260209", tmp_path_factory.mktemp("xsd-20260209"))


@pytest.fixture(scope="session")
def xsd_nt009(tmp_path_factory):
    """NT SE/CGNFS-e 009, produção restrita's schema since 20/10/2026."""
    return _dps_schema("xsd-nt009", tmp_path_factory.mktemp("xsd-nt009"))
