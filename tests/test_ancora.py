"""The SEFIN anchor: never mint a número SEFIN has already authorized.

`dps_sequence` is local state with no external witness, so a restored volume
and two installations sharing one `(CNPJ, série)` both end with this
installation re-minting ids that already exist (CONTRACT §4.2, §4.3, and
`core/ancora.py`). These tests hold both directions: the emit case, and the
must-NOT-emit case that is the whole point of the guard.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

from washfiscal.core import ancora, db, ledger
from washfiscal.core.emission import Emitter
from washfiscal.core.runner import Runner

from .conftest import codigo_sem_texto
from .test_core import FakeSefin, make_cfg, wash


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "test.db")


class SefinSaysTaken:
    """Every número already exists at SEFIN — the collision case."""

    def __init__(self, ate: int | None = None):
        self.ate = ate          # None = every número taken
        self.asked: list[str] = []

    def get_dps(self, dps_id: str):
        self.asked.append(dps_id)
        numero = int(dps_id[-15:])
        if self.ate is None or numero <= self.ate:
            return 200, {"chaveAcesso": f"CHAVE{numero:044d}"}
        return 404, {"erro": "nao encontrado"}


class SefinUnreachable:
    def __init__(self):
        self.asked: list[str] = []

    def get_dps(self, dps_id: str):
        self.asked.append(dps_id)
        raise OSError("connection reset by peer")


class SefinConfused:
    """Answers, but with neither «exists» nor «does not exist»."""

    def get_dps(self, dps_id: str):
        return 500, "<html>Internal Server Error</html>"


# --- verificar ---------------------------------------------------------------

def test_a_free_number_anchors_the_sequence(tmp_path, conn):
    cfg = make_cfg(tmp_path, ambiente="producao")
    a = ancora.verificar(cfg, conn, FakeSefin())          # FakeSefin 404s
    assert a.estado == ancora.LIVRE
    assert a.pode_emitir is True
    assert a.numero == 1                                   # fresh install


def test_a_taken_number_blocks(tmp_path, conn):
    cfg = make_cfg(tmp_path, ambiente="producao")
    a = ancora.verificar(cfg, conn, SefinSaysTaken())
    assert a.estado == ancora.TOMADO
    assert a.pode_emitir is False
    assert a.numero == 1
    assert a.chave == "CHAVE" + "0" * 43 + "1"


def test_it_probes_the_number_after_the_local_high_water_mark(tmp_path, conn):
    """A stale restored volume sits behind SEFIN; the probe is what notices."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    conn.execute("INSERT INTO dps_sequence (ambiente, serie, last_number) "
                 "VALUES (?, ?, ?)", (cfg.ambiente, cfg.serie_dps, 100))
    conn.commit()
    sefin = SefinSaysTaken(ate=150)                        # SEFIN is at 150
    a = ancora.verificar(cfg, conn, sefin)
    assert a.numero == 101 and a.estado == ancora.TOMADO


def test_a_gap_does_not_read_as_free(tmp_path, conn):
    """A rejected número leaves a legal hole; the look-ahead steps over it."""
    cfg = make_cfg(tmp_path, ambiente="producao")

    class HoleAt1:
        def get_dps(self, dps_id):
            numero = int(dps_id[-15:])
            if numero == 1:
                return 404, {}
            return 200, {"chaveAcesso": f"CHAVE{numero:044d}"}

    a = ancora.verificar(cfg, conn, HoleAt1())
    assert a.estado == ancora.TOMADO and a.numero == 2


def test_free_takes_several_confirmations(tmp_path, conn):
    cfg = make_cfg(tmp_path, ambiente="producao")
    sefin = SefinSaysTaken(ate=0)                          # nothing taken
    a = ancora.verificar(cfg, conn, sefin)
    assert a.estado == ancora.LIVRE
    assert len(sefin.asked) == ancora.CONFIRMACOES


def test_an_unreachable_sefin_is_indeterminate_not_free(tmp_path, conn):
    cfg = make_cfg(tmp_path, ambiente="producao")
    a = ancora.verificar(cfg, conn, SefinUnreachable())
    assert a.estado == ancora.INDETERMINADO
    assert a.pode_emitir is False


def test_an_unreadable_answer_is_indeterminate_not_free(tmp_path, conn):
    cfg = make_cfg(tmp_path, ambiente="producao")
    a = ancora.verificar(cfg, conn, SefinConfused())
    assert a.estado == ancora.INDETERMINADO
    assert a.pode_emitir is False


def test_verificar_never_reserves_a_numero(tmp_path, conn):
    """Looking must not advance the counter — only `_emit` may (§4.2)."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    conn.execute("INSERT INTO dps_sequence (ambiente, serie, last_number) "
                 "VALUES (?, ?, ?)", (cfg.ambiente, cfg.serie_dps, 42))
    conn.commit()
    for sefin in (FakeSefin(), SefinSaysTaken(), SefinUnreachable(), SefinConfused()):
        ancora.verificar(cfg, conn, sefin)
    assert db.last_dps_number(conn, cfg.ambiente, cfg.serie_dps) == 42


def test_the_probe_is_scoped_to_this_ambiente_and_serie(tmp_path, conn):
    """The two ambientes mint the same ids (§4.3); the probe must not cross."""
    # Homologação on purpose, against a produção sequence: `ancora.verificar`
    # only reads, so §4.2c does not reach it, and the crossing is the subject.
    cfg = make_cfg(tmp_path)
    conn.execute("INSERT INTO dps_sequence (ambiente, serie, last_number) "
                 "VALUES (?, ?, ?)", ("producao", cfg.serie_dps, 500))
    conn.commit()
    a = ancora.verificar(cfg, conn, FakeSefin())           # cfg is homologacao
    assert a.numero == 1

    outra_serie = replace(cfg, serie_dps="2")
    sefin = SefinSaysTaken(ate=0)
    ancora.verificar(outra_serie, conn, sefin)
    assert sefin.asked[0][-20:-15] == "00002"


def test_the_module_holds_no_emission_path():
    """Structural, like `saldo.py` and `recon.py`, and for the same reason: the
    tests above prove today's code cannot mint, this one is aimed at the change
    that would let it. A guard that decides whether emission may proceed is
    exactly the module somebody would later reach for to *make* it proceed."""
    corpo = codigo_sem_texto(ancora.__file__)
    for proibido in ("Emitter", "next_dps_number", "emit_dps",
                     "INSERT INTO invoices", "dps_sequence"):
        assert proibido not in corpo, f"ancora.py must not reach {proibido}"


# --- the Runner gate ---------------------------------------------------------

class _Runner(Runner):
    """A real Runner's methods over a hand-built state.

    `Runner.__init__` loads a .pfx, opens a VendPago session and builds an
    Emitter; none of that is what these tests are about, and the anchor methods
    call each other, so a duck-typed stub would only be a second implementation
    of the object under test.
    """

    def __init__(self, cfg, conn, sefin, cert=None):
        self.cfg = cfg
        self.conn = conn
        self.emitter = Emitter(cfg, conn, cert, sefin)
        self._ancora_sefin = sefin        # the probe's own client (ANCORA_TIMEOUT)
        self._ancora = None
        self._ancora_probe_at = None
        self._ancora_logged_at = None
        self._t = 0.0
        self._clock = lambda: self._t


def _runner(cfg, conn, sefin, cert):
    return _Runner(cfg, conn, sefin, cert)


def test_emission_proceeds_when_the_anchor_is_free(tmp_path, conn, throwaway_cert):
    cfg = make_cfg(tmp_path, ambiente="producao")
    sefin = FakeSefin()
    r = _runner(cfg, conn, sefin, throwaway_cert)
    ledger.record(conn, wash(id_=1), excluded=False)

    assert Runner.emit_pending(r) == 1
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 1


def test_emission_is_blocked_when_sefin_already_holds_the_number(
        tmp_path, conn, throwaway_cert):
    """The must-NOT-emit case: no invoice row, no número spent, nothing sent."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    sefin = SefinSaysTaken()
    r = _runner(cfg, conn, sefin, throwaway_cert)
    ledger.record(conn, wash(id_=1), excluded=False)

    assert Runner.emit_pending(r) == 0
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0
    assert db.last_dps_number(conn, cfg.ambiente, cfg.serie_dps) == 0
    # and the sale is still owed, not silently discharged (§4.2)
    assert len(ledger.pending_emission(conn)) == 1


def test_emission_is_blocked_while_sefin_cannot_be_asked(
        tmp_path, conn, throwaway_cert):
    cfg = make_cfg(tmp_path, ambiente="producao")
    r = _runner(cfg, conn, SefinUnreachable(), throwaway_cert)
    ledger.record(conn, wash(id_=1), excluded=False)

    assert Runner.emit_pending(r) == 0
    assert len(ledger.pending_emission(conn)) == 1


def test_a_block_clears_on_its_own_when_sefin_comes_back(
        tmp_path, conn, throwaway_cert):
    """No restart, no human: the guard must not latch (§4.2)."""
    from washfiscal.core import runner as runner_mod

    cfg = make_cfg(tmp_path, ambiente="producao")
    caido = SefinUnreachable()
    r = _runner(cfg, conn, caido, throwaway_cert)
    ledger.record(conn, wash(id_=1), excluded=False)
    assert Runner.emit_pending(r) == 0

    # SEFIN returns; the throttle has to expire before the next probe.
    voltou = FakeSefin()
    r.emitter = Emitter(cfg, conn, throwaway_cert, voltou)
    r._ancora_sefin = voltou
    assert Runner.emit_pending(r) == 0                     # still throttled
    r._t += runner_mod.ANCORA_RETRY_INTERVAL + 1
    assert Runner.emit_pending(r) == 1


def test_recharges_are_gated_by_the_same_anchor(tmp_path, conn, throwaway_cert):
    """Recharges mint from the same sequence — one guard, both doors."""
    cfg = make_cfg(tmp_path, ambiente="producao")
    r = _runner(cfg, conn, SefinSaysTaken(), throwaway_cert)
    r.vendpago = None                                      # poll fails, that is fine
    conn.execute(
        "INSERT INTO recharge_events (dedup_key, day, paid_at, terminal, "
        "customer, amount_cents, cashback_cents, excluded, raw) "
        "VALUES (?,?,?,?,?,?,?,0,'{}')",
        ("k1", "2026-08-16", "2026-08-16 10:00:00", "t", "Alguem", 5000, 0))
    conn.commit()
    assert len(ledger.pending_recharge_invoices(conn)) == 1

    Runner.recharge_cycle(r)
    assert conn.execute("SELECT COUNT(*) FROM invoices").fetchone()[0] == 0


def test_the_daemon_stamps_a_block_for_status_to_read(
        tmp_path, conn, throwaway_cert):
    cfg = make_cfg(tmp_path, ambiente="producao")
    r = _runner(cfg, conn, SefinSaysTaken(), throwaway_cert)
    Runner.maybe_check_ancora(r)

    desde, _ = db.state_age_seconds(conn, db.ANCORA_BLOQUEADA_KEY)
    assert desde is not None

    # A second process (status) sees the block without probing anything.
    outro = _Runner(cfg, conn, None)  # a second process: never probed
    saude = Runner.ancora_health(outro)
    assert saude["ok"] is False and "tomado" in saude["detalhe"]


def test_the_stamp_is_cleared_once_the_sequence_is_ours(
        tmp_path, conn, throwaway_cert):
    from washfiscal.core import runner as runner_mod

    cfg = make_cfg(tmp_path, ambiente="producao")
    r = _runner(cfg, conn, SefinUnreachable(), throwaway_cert)
    Runner.maybe_check_ancora(r)
    assert db.state_age_seconds(conn, db.ANCORA_BLOQUEADA_KEY)[0] is not None

    voltou = FakeSefin()
    r.emitter = Emitter(cfg, conn, throwaway_cert, voltou)
    r._ancora_sefin = voltou
    r._t += runner_mod.ANCORA_RETRY_INTERVAL + 1
    Runner.maybe_check_ancora(r)
    assert db.state_age_seconds(conn, db.ANCORA_BLOQUEADA_KEY)[0] is None

    outro = _Runner(cfg, conn, None)  # a second process: never probed
    assert Runner.ancora_health(outro)["ok"] is True


def test_a_settled_anchor_stops_probing(tmp_path, conn, throwaway_cert):
    """Once livre the sequence is ours; re-probing would only add SEFIN load."""
    from washfiscal.core import runner as runner_mod

    cfg = make_cfg(tmp_path, ambiente="producao")
    sefin = SefinSaysTaken(ate=0)
    r = _runner(cfg, conn, sefin, throwaway_cert)
    Runner.maybe_check_ancora(r)
    perguntas = len(sefin.asked)

    r._t += runner_mod.ANCORA_RETRY_INTERVAL * 10
    Runner.maybe_check_ancora(r)
    assert len(sefin.asked) == perguntas


def test_the_probe_does_not_share_the_emitter_s_timeout(tmp_path, throwaway_cert):
    """The probe runs inside `_phase("emit")`, where §7 forbids long waits.

    Emission keeps the long timeout — there the wait is the work, and giving up
    on a document mid-flight manufactures an `unknown`. So the two must not be
    the same client, and the probe's must be the short one.
    """
    from washfiscal.core import runner as runner_mod
    from washfiscal.fiscal.client import SefinClient

    cfg = make_cfg(tmp_path, ambiente="producao")
    emissao = SefinClient(cfg.sefin_base_url, throwaway_cert)
    sonda = SefinClient(cfg.sefin_base_url, throwaway_cert,
                        timeout=runner_mod.ANCORA_TIMEOUT)

    assert sonda.timeout == runner_mod.ANCORA_TIMEOUT
    assert sonda.timeout < emissao.timeout
    # Bounded hard enough that the whole look-ahead cannot outlast a cycle by
    # much: three probes at this timeout, once per ANCORA_RETRY_INTERVAL.
    assert runner_mod.ANCORA_TIMEOUT * ancora.CONFIRMACOES <= 30
