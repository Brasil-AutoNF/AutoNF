"""The published egress list (spec §8.3): every host this program contacts.

He can check it with the Windows firewall. `tests/test_egresso.py` reads every
URL in AutoNF's code **and in the pinned washfiscal package**, and fails on a
host that is not here, so a new host cannot arrive without this list (and the
spec) changing in the same commit.
"""

from __future__ import annotations

HOSTS = {
    # Emission and consulta (CONTRACT §6). produçãorestrita only in
    # homologação, where nothing is ever transmitted (§4.2c): the âncora probe
    # and the DANFSe fallback still read it.
    "sefin.nfse.gov.br": "emissão e consulta de notas",
    "sefin.producaorestrita.nfse.gov.br": "consulta em homologação",
    "adn.nfse.gov.br": "DANFSe de notas antigas (reserva)",
    "adn.producaorestrita.nfse.gov.br": "DANFSe em homologação (reserva)",
    # The ERP (VendPago).
    "www.erpvending.com.br": "login VendPago",
    "www.portalvendtef.com.br": "vendas VendTEF",
    "www.portalpayblu.com.br": "vendas PayBlu",
    # Public CNPJ data only.
    "brasilapi.com.br": "consulta pública de CNPJ",
    "minhareceita.org": "consulta pública de CNPJ",
    "publica.cnpj.ws": "consulta pública de CNPJ",
    # The Muse connection (engine CONTRACT §4.9c), only while he turns it on:
    # cloudflared opens the quick tunnel through these, and "Testar conexão"
    # reads the tunnel's own address back.
    "api.trycloudflare.com": "túnel do Muse (só se ligado)",
    "region1.v2.argotunnel.com": "túnel do Muse (só se ligado)",
    "region2.v2.argotunnel.com": "túnel do Muse (só se ligado)",
}

# Present in the code, never contacted by AutoNF, each for a stated reason.
NAO_CONTATADOS = {
    # Printed on notas and pages as the place a client verifies a nota; a link
    # the client follows, never a request this program makes.
    "www.nfse.gov.br": "link de consulta pública impresso nas notas",
    # SERPRO Consulta CPF: contacted only if he contracts it and sets a key
    # on the Credenciais page. Off by default, and anonymous notas are correct
    # without it (CONTRACT §4.4b).
    "gateway.apiserpro.serpro.gov.br": "SERPRO, só se contratado",
    # Links a person follows from a page: the portal's WhatsApp contact and
    # review button (whatever address the operator set; none by default),
    # and the panel's "which authenticator app" help.
    "wa.me": "link de WhatsApp na página do cliente",
    "support.google.com": "ajuda do Google Authenticator",
    "www.microsoft.com": "ajuda do Microsoft Authenticator",
    # OAuth return addresses for "Conectar ao Muse": the owner's browser is
    # sent there after he types the connection password. Accepted, never
    # contacted by this program.
    "agent.meta.ai": "retorno do login do Muse (navegador)",
    "muse.ai": "retorno do login do Muse (navegador)",
    "claude.ai": "retorno do login do Claude (navegador)",
    "claude.com": "retorno do login do Claude (navegador)",
    # XML namespaces, not network addresses.
    "www.sped.fazenda.gov.br": "namespace XML",
    "www.w3.org": "namespace XML",
    # This PC: the panel and the portal preview, never published (spec §7).
    "127.0.0.1": "este computador",
}
