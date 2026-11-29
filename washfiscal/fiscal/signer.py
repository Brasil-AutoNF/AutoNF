"""XMLDSIG enveloped signature over infDPS, as required by the national NFS-e.

The national standard (like NF-e) uses RSA-SHA1 with exclusive-less C14N
and the enveloped-signature transform, referencing the infDPS Id.
"""

from lxml import etree
from signxml import CanonicalizationMethod, DigestAlgorithm, SignatureMethod, XMLSigner, methods

from .certificate import Certificate

class _LegacySha1Signer(XMLSigner):
    """The NFS-e national standard still mandates RSA-SHA1; allow it."""

    def check_deprecated_methods(self) -> None:
        pass


_SIGNER = _LegacySha1Signer(
    method=methods.enveloped,  # signature appended inside the signed document
    signature_algorithm=SignatureMethod.RSA_SHA1,
    digest_algorithm=DigestAlgorithm.SHA1,
    c14n_algorithm=CanonicalizationMethod.CANONICAL_XML_1_0,
)
# The NFS-e schema expects a bare <Signature> without namespace prefix
_SIGNER.namespaces = {None: "http://www.w3.org/2000/09/xmldsig#"}


def sign_dps(dps_root: etree._Element, cert: Certificate) -> etree._Element:
    inf = dps_root[0]
    reference_uri = "#" + inf.get("Id")
    return _SIGNER.sign(
        dps_root,
        key=cert.key_pem,
        cert=cert.cert_pem.decode(),
        reference_uri=reference_uri,
    )


def to_xml_bytes(element: etree._Element) -> bytes:
    return etree.tostring(element, xml_declaration=True, encoding="UTF-8")
