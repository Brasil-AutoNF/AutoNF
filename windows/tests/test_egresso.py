"""Spec §8.3: the program contacts only the published hosts.

Read off the code that actually ships: AutoNF's own package and the installed
`washfiscal` (the vendored wheel), not the WashFiscal source tree. A new host
anywhere in either fails here until `egresso.py`, and therefore the list he
can check with his firewall, names it.
"""

import re
from pathlib import Path

import washfiscal

import autonf
from autonf import egresso

URL = re.compile(r"https?://([A-Za-z0-9.-]+)")


def _hosts_no_codigo() -> dict[str, set[str]]:
    achados: dict[str, set[str]] = {}
    for pacote in (Path(autonf.__file__).parent, Path(washfiscal.__file__).parent):
        for arquivo in pacote.rglob("*.py"):
            for host in URL.findall(arquivo.read_text(encoding="utf-8")):
                achados.setdefault(host.lower().rstrip("."), set()).add(
                    f"{pacote.name}/{arquivo.relative_to(pacote)}")
    return achados


def test_every_host_in_the_code_is_on_the_published_list():
    conhecidos = set(egresso.HOSTS) | set(egresso.NAO_CONTATADOS)
    novos = {h: sorted(onde) for h, onde in _hosts_no_codigo().items()
             if h not in conhecidos}
    assert novos == {}, (
        "host(s) no código fora da lista publicada (autonf/egresso.py, "
        f"spec §8.3): {novos}")


def test_the_two_lists_do_not_overlap():
    assert not set(egresso.HOSTS) & set(egresso.NAO_CONTATADOS)


def test_the_published_list_has_no_dead_entries():
    """A host we no longer contact must leave the list too: a firewall rule
    he keeps open for nothing is a hole nobody remembers the reason for."""
    no_codigo = set(_hosts_no_codigo())
    assert set(egresso.HOSTS) - no_codigo == set()
    assert set(egresso.NAO_CONTATADOS) - no_codigo == set()
