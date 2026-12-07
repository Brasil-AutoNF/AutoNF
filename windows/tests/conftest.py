"""Shared test helpers. Nothing here talks to a real service."""

from __future__ import annotations

import datetime
import os
from pathlib import Path

import pytest

CNPJ = "11222333000181"          # checksum-valid, belongs to nobody we know
MUNICIPIO = "3205309"
CHAVE = "3" * 50


@pytest.fixture(autouse=True)
def raiz(tmp_path, monkeypatch):
    """Every test gets its own %ProgramData%, and no stray WASHFISCAL_*."""
    monkeypatch.setenv("AUTONF_RAIZ", str(tmp_path / "pc"))
    for k in [k for k in os.environ if k.startswith("WASHFISCAL_")]:
        monkeypatch.delenv(k)
    from washfiscal import segredo
    monkeypatch.setattr(segredo, "_sid_atual", None)
    return tmp_path / "pc"


def pfx(cnpj: str = CNPJ, senha: str = "export-pw", dias: int = 300) -> bytes:
    """A throwaway A1 whose CN carries the CNPJ the way ICP-Brasil writes it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import NameOID

    chave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    nome = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,
                                         f"LAVANDERIA TESTE LTDA:{cnpj}")])
    agora = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(nome).issuer_name(nome)
            .public_key(chave.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(agora - datetime.timedelta(days=1))
            .not_valid_after(agora + datetime.timedelta(days=dias))
            .sign(chave, hashes.SHA256()))
    return pkcs12.serialize_key_and_certificates(
        b"a1", chave, cert, None,
        serialization.BestAvailableEncryption(senha.encode()))


def nota_xml(*, cnpj=CNPJ, municipio=MUNICIPIO, aliquota="6.00", serie="900",
             regime="1") -> bytes:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<NFSe xmlns="http://www.sped.fazenda.gov.br/nfse">
  <infNFSe Id="NFS{CHAVE}">
    <dhProc>2026-11-10T10:26:00-03:00</dhProc>
    <DPS><infDPS Id="DPS123">
      <tpAmb>1</tpAmb><dhEmi>2026-11-10T10:20:00-03:00</dhEmi>
      <serie>{serie}</serie><nDPS>12</nDPS><dCompet>2026-11-10</dCompet>
      <cLocEmi>{municipio}</cLocEmi>
      <prest><CNPJ>{cnpj}</CNPJ></prest>
      <regTrib><regApTribSN>{regime}</regApTribSN></regTrib>
      <serv>
        <locPrest><cLocPrestacao>{municipio}</cLocPrestacao></locPrest>
        <cServ><cTribNac>141001</cTribNac><cNBS>126019000</cNBS></cServ>
        <xDescServ>Lavagem</xDescServ>
      </serv>
      <valores><vServPrest><vServ>17.90</vServ></vServPrest>
        <trib><totTrib><pTotTribSN>{aliquota}</pTotTribSN></totTrib></trib>
      </valores>
    </infDPS></DPS>
  </infNFSe>
</NFSe>""".encode("utf-8")


class FakeSefin:
    def __init__(self, xml: bytes | None = None, status: int = 200):
        self.xml, self.status, self.pedidos = xml or nota_xml(), status, []

    def get_nfse(self, chave):
        self.pedidos.append(chave)
        return self.status, self.xml.decode("utf-8")


def venda(n: int, centavos: int = 1790) -> dict:
    """A synthetic VendTEF consumos[] row (no real customer)."""
    return {"tid": 1, "nserial": "X", "mac_address": "00:00:00:00:00:00",
            "cod_produto": "1 - LAVAR - 1", "preco": centavos,
            "produto": "Lavagem", "data": "28/11/2026", "hora": "10:30:00",
            "idTransacao": 1000 + n, "nsu": "", "autorizacao": f"A{n}",
            "numero_logico": "000", "rede": "Stone", "bandeira": "Pix",
            "tipo_cartao": "Pix", "usuario": "Cliente Teste",
            "cliente": "Loja Teste"}


class FakeERP:
    def __init__(self, cfg, unidades=None, vendas_por_dia=1):
        from washfiscal.ingest.client import Unidade
        self.cfg = cfg
        self.unidades = unidades if unidades is not None else [
            Unidade("Loja Centro", "op_teste__centro", "11"),
            Unidade("Loja Praia", "op_teste__praia", "12")]
        self.vendas_por_dia = vendas_por_dia
        self.dias = []

    def listar_unidades(self):
        return self.unidades

    def login(self):
        assert self.cfg.banco, "login() sem loja escolhida"

    def fetch_day(self, portal, day):
        self.dias.append((portal, day))
        if portal != "vendtef":
            return []
        return [venda(i) for i in range(self.vendas_por_dia)]


VOLTAR = object()      # an answer that presses "Voltar"


class Roteiro:
    """A scripted console: answers in order, everything said recorded.

    An answer of `VOLTAR` goes back one step, as the window's button does.
    """
    pode_voltar = False

    def __init__(self, respostas, arquivo: Path | None = None,
                 logos: list[Path] | None = None):
        self.respostas = list(respostas)
        self._logos = list(logos or [])
        self.dito: list[str] = []
        self.perguntas: list[str] = []
        self.explicacoes: list[str] = []
        self._arquivo = arquivo

    def _proxima(self, rotulo):
        self.perguntas.append(rotulo)
        if not self.respostas:
            raise AssertionError(f"roteiro acabou em: {rotulo!r}")
        r = self.respostas.pop(0)
        if r is VOLTAR:
            from autonf.assistente import Voltar
            assert self.pode_voltar, f"Voltar oferecido onde não pode: {rotulo!r}"
            raise Voltar()
        return r

    def mostrar(self, texto=""):
        self.dito.append(texto)

    def tabela(self, linhas):
        self.dito.append("\n".join(f"{k}: {v}" for k, v in linhas))

    def perguntar(self, rotulo, padrao="", explicacao=""):
        if explicacao:
            self.explicacoes.append(rotulo)
        r = self._proxima(rotulo)
        return padrao if r is None else r

    def senha(self, rotulo):
        return self._proxima(rotulo)

    def confirmar(self, pergunta, padrao=False):
        r = self._proxima(pergunta)
        return padrao if r is None else r

    def qr(self, uri):
        self.dito.append(f"[QR {uri}]")

    def escolher(self, rotulo, opcoes, padrao=None, explicacao=""):
        self.dito.append(" | ".join(opcoes))
        if explicacao:
            self.explicacoes.append(rotulo)
        r = self._proxima(rotulo)
        return padrao if r is None else r

    def arquivo(self, rotulo, tipos=None):
        self.perguntas.append(rotulo)
        if "logotipo" in rotulo:
            return self._logos.pop(0)
        return self._arquivo

    @property
    def texto(self) -> str:
        return "\n".join(self.dito)
