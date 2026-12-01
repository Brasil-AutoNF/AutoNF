"""GET /dps/{id} takes the 42 digits, not the "DPS"-prefixed XML Id (§4.2b).

Homologação answered the prefixed form with 400 E2400 from the NT 009
releases on; a 400 is `indeterminado` to the âncora, which blocks emission.
"""
from washfiscal.fiscal.client import SefinClient
from washfiscal.fiscal.dps import make_dps_id


class _Resp:
    status_code = 404

    def json(self):
        return {"erro": {"codigo": "E2404"}}


class _Sessao:
    def __init__(self):
        self.urls = []

    def get(self, url, timeout=None):
        self.urls.append(url)
        return _Resp()


def _cliente():
    c = SefinClient.__new__(SefinClient)
    c.base_url, c.timeout, c.session = "https://sefin.example/SefinNacional", 5, _Sessao()
    return c


def test_the_consult_path_carries_the_42_digits_only():
    c = _cliente()
    dps_id = make_dps_id("3201506", "11222333000181", "1", 7)
    assert dps_id.startswith("DPS") and len(dps_id) == 45
    status, _ = c.get_dps(dps_id)
    assert status == 404
    ultimo = c.session.urls[-1].rsplit("/", 1)[1]
    assert ultimo == dps_id[3:] and len(ultimo) == 42 and ultimo.isdigit()


def test_an_id_already_without_the_prefix_is_sent_as_is():
    c = _cliente()
    c.get_dps("3" * 42)
    assert c.session.urls[-1].endswith("/dps/" + "3" * 42)
