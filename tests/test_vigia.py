"""The external monitor (CONTRACT §7, "vigia").

Two halves, tested apart and then together. `sonda` must read the money through
the emitter's own selectors (both directions: what is owed is counted, what is
never owed is not) and must be unable to write. `avaliar` must speak only on
transitions, at the thresholds the box's measured behaviour justifies, and must
never let a log-line suppression swallow a money condition. The end-to-end test
feeds a real probe into the evaluator, so a key renamed on one side and not the
other fails here rather than going silent on the laptop.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import io
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import (BestAvailableEncryption,
                                                          pkcs12)
from cryptography.x509.oid import NameOID

from washfiscal.core import db, saldo
from washfiscal.fiscal.certificate import expira_no_arquivo
from washfiscal.vigia import avaliar, monitor, sonda

from .conftest import codigo_sem_texto
from .test_core import make_cfg

CORTE = "2026-07-13"


# --- fixtures ---------------------------------------------------------------

def _pfx(caminho: Path, dias: int, senha: str = "senha") -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    nome = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "TESTE:12345678000195")])
    agora = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(nome).issuer_name(nome)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(agora - dt.timedelta(days=1))
            .not_valid_after(agora + dt.timedelta(days=dias))
            .sign(key, hashes.SHA256()))
    caminho.write_bytes(pkcs12.serialize_key_and_certificates(
        b"t", key, cert, None, BestAvailableEncryption(senha.encode())))


@pytest.fixture
def cfg(tmp_path):
    _pfx(tmp_path / "certificado.pfx", dias=300)
    return replace(make_cfg(tmp_path, "producao"), emit_since=CORTE,
                   pfx_path=tmp_path / "certificado.pfx", pfx_password="senha")


@pytest.fixture
def conn(cfg):
    c = db.connect(cfg.db_path, cfg.ambiente)
    yield c
    c.close()


def nota(conn, n, cents=1790, *, status="emitted", ambiente="producao", chave=None):
    cur = conn.execute(
        "INSERT INTO invoices (ambiente, serie, n_dps, dps_id, kind, descricao, "
        "total_cents, status, chave_acesso) VALUES (?, '1', ?, ?, 'wash', 'x', ?, ?, ?)",
        (ambiente, n, f"{ambiente}-{n}", cents, status, chave))
    conn.execute(
        "INSERT INTO dps_sequence (ambiente, serie, last_number) VALUES (?, '1', ?) "
        "ON CONFLICT(ambiente, serie) DO UPDATE SET last_number = "
        "MAX(last_number, excluded.last_number)", (ambiente, n))
    conn.commit()
    return cur.lastrowid


def venda(conn, key, cents=1790, day="2026-09-20", *, brand="Pix", excluded=0,
          adopted=0, ambiente="producao", invoice_id=None, ha_min=0):
    conn.execute(
        "INSERT INTO transactions (dedup_key, system, id_transacao, day, "
        "amount_cents, raw, payment_brand, excluded, adopted, ambiente, "
        "invoice_id, ingested_at) VALUES (?, 'vendtef', ?, ?, ?, '{}', ?, ?, ?, ?, ?, "
        "datetime('now', ?))",
        (key, abs(hash(key)) % 10**6, day, cents, brand, excluded, adopted,
         ambiente, invoice_id, f"-{ha_min} minutes"))
    conn.commit()


def recarga(conn, key, cents=5000, day="2026-09-20", *, ambiente="producao",
            invoice_id=None, ha_min=0):
    conn.execute(
        "INSERT INTO recharge_events (dedup_key, day, amount_cents, customer, raw, "
        "excluded, ambiente, invoice_id, ingested_at) "
        "VALUES (?, ?, ?, 'quem', '{}', 0, ?, ?, datetime('now', ?))",
        (key, day, cents, ambiente, invoice_id, f"-{ha_min} minutes"))
    conn.commit()


def saudavel(conn, cfg):
    """What the box looks like on a good day: fresh ingest, a recent sweep,
    notas contiguous and every sale declared."""
    db.mark_state(conn, db.INGEST_OK_KEY)
    conn.execute("INSERT INTO wallet_sweeps (observed_at, wallets) VALUES (?, 800)",
                 (saldo.agora(cfg.timezone),))
    for n in (1, 2, 3):
        venda(conn, f"vendtef:{n}", invoice_id=nota(conn, n))
    conn.commit()


def ler(cfg, tmp_path, desde="2026-01-01 00:00:00,000"):
    proc = tmp_path / "proc"
    proc.mkdir(exist_ok=True)
    return sonda.coletar(cfg, desde, proc=proc)


HOST = {"estado": "running", "boot_id": "b1", "iniciado_em": "t1",
        "container": "app_local_washfiscal", "uptime_s": 3600.0}
MANHA = dt.datetime(2026, 9, 22, 7, 0)


def rodada(estado, sonda_doc, agora=MANHA, host=None):
    return avaliar.avaliar(estado, {"ok": True, "host": host or HOST,
                                    "sonda": sonda_doc}, agora)


def niveis(msgs, nivel):
    return [m.chave for m in msgs if m.nivel == nivel]


# --- sonda: the money, both directions --------------------------------------

def test_the_wash_backlog_is_the_emitters_own_selector(cfg, conn, tmp_path):
    """Owed: a Pix wash after the cutover. Never owed, and so never counted: a
    wallet wash, an excluded identity, the adopted backlog, a sale read in
    homologação, and anything before EMIT_SINCE. The 2026-08-28 false alarm was
    a two-predicate query counting the second class."""
    venda(conn, "vendtef:owed", ha_min=20)
    venda(conn, "vendtef:pl", brand="Private Label")
    venda(conn, "vendtef:exc", excluded=1)
    venda(conn, "vendtef:adp", adopted=1)
    venda(conn, "vendtef:hom", ambiente="homologacao")
    venda(conn, "vendtef:old", day="2026-07-12")
    fila = ler(cfg, tmp_path)["dinheiro"]["backlog_lavagens"]
    assert fila["n"] == 1 and fila["cents"] == 1790
    assert 19 * 60 <= fila["mais_antiga_ha_s"] <= 21 * 60


def test_the_recharge_backlog_carries_the_ambiente_predicate(cfg, conn, tmp_path):
    """The pilot trap (2026-09-22): four homologação recharges read as a
    R$550,00 backlog by a query without `ambiente IS NOT 'homologacao'`."""
    recarga(conn, "r-hom", ambiente="homologacao")
    assert ler(cfg, tmp_path)["dinheiro"]["backlog_recargas"]["n"] == 0
    recarga(conn, "r-owed")
    assert ler(cfg, tmp_path)["dinheiro"]["backlog_recargas"]["n"] == 1


def test_an_empty_backlog_has_no_age(cfg, conn, tmp_path):
    fila = ler(cfg, tmp_path)["dinheiro"]["backlog_lavagens"]
    assert fila == {"n": 0, "cents": 0, "mais_antiga_ha_s": None}


def test_a_rejected_nota_is_reported_as_money(cfg, conn, tmp_path):
    venda(conn, "vendtef:405", invoice_id=nota(conn, 1, status="rejected"))
    d = ler(cfg, tmp_path)["dinheiro"]
    assert d["nao_declarado"]["cents"] == 1790
    assert d["notas"]["rejected"]["n"] == 1


def test_a_hole_in_the_series_is_seen(cfg, conn, tmp_path):
    for n in (1, 2, 4):
        nota(conn, n)
    seq = ler(cfg, tmp_path)["dinheiro"]["sequencia"]
    assert seq["lacunas"] == 1 and seq["reservado"] == seq["ultimo"] == 4


def test_a_contiguous_series_has_no_hole(cfg, conn, tmp_path):
    for n in (1, 2, 3):
        nota(conn, n)
    nota(conn, 7, ambiente="homologacao")  # the other ambiente is not ours
    seq = ler(cfg, tmp_path)["dinheiro"]["sequencia"]
    assert (seq["lacunas"], seq["linhas"], seq["distintos"]) == (0, 3, 3)


def test_one_nota_claimed_by_two_sales_is_seen(cfg, conn, tmp_path):
    i = nota(conn, 1)
    venda(conn, "vendtef:a", invoice_id=i)
    assert ler(cfg, tmp_path)["dinheiro"]["nota_com_duas_vendas"] == 0
    recarga(conn, "r-a", invoice_id=i)
    assert ler(cfg, tmp_path)["dinheiro"]["nota_com_duas_vendas"] == 1


def test_a_wallet_wash_with_a_nota_is_seen_only_after_the_cutover(cfg, conn, tmp_path):
    """The box's two pre-cutover PayBlu mockups must not alarm forever."""
    venda(conn, "payblu:552", brand="Private Label", day="2026-07-07",
          invoice_id=nota(conn, 1))
    assert ler(cfg, tmp_path)["dinheiro"]["carteira_com_nota"] == 0
    venda(conn, "vendtef:pl", brand="Private Label", invoice_id=nota(conn, 2))
    assert ler(cfg, tmp_path)["dinheiro"]["carteira_com_nota"] == 1


def test_a_null_brand_is_seen_even_once_it_has_a_nota(cfg, conn, tmp_path):
    """NULL passes `IS NOT 'Private Label'`, so the emitter takes such a row
    within a cycle; counting only unlinked ones would almost never fire."""
    venda(conn, "vendtef:x", brand=None, invoice_id=nota(conn, 1))
    assert ler(cfg, tmp_path)["dinheiro"]["marca_nula"] == 1


def test_no_ingest_stamp_is_unknown_not_healthy(cfg, conn, tmp_path):
    ing = ler(cfg, tmp_path)["sinais"]["ingest"]
    assert ing["stale"] is None and ing["idade_s"] is None
    db.mark_state(conn, db.INGEST_OK_KEY)
    assert ler(cfg, tmp_path)["sinais"]["ingest"]["stale"] is False


# --- sonda: it cannot write -------------------------------------------------

def _arquivos(raiz: Path) -> dict:
    # `-shm` is SQLite's shared-memory index, which any reader of a WAL database
    # (mode=ro included) creates when the writer has closed; it holds no data.
    return {p: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in raiz.rglob("*") if p.is_file() and not p.name.endswith("-shm")
            and not p.name.endswith("-wal")}


def test_the_probe_writes_nothing(cfg, conn, tmp_path):
    saudavel(conn, cfg)
    conn.close()
    antes = _arquivos(tmp_path)
    temporarios = set(Path(tempfile.gettempdir()).glob("govapi-*"))
    ler(cfg, tmp_path)
    assert _arquivos(tmp_path) == antes
    wal = cfg.db_path.with_name(cfg.db_path.name + "-wal")
    assert not wal.exists() or wal.stat().st_size == 0
    # load_pfx would have dropped the decrypted key here.
    assert set(Path(tempfile.gettempdir()).glob("govapi-*")) == temporarios


def test_the_probe_holds_no_write_path():
    """Structural, like saldo.py's: a change that needs one of these needs this
    test deleted first, and that is the conversation to have."""
    corpo = codigo_sem_texto(sonda.__file__)
    for proibido in ("Emitter", "next_dps_number", "INSERT", "UPDATE ", "DELETE",
                     "mark_state", "clear_state", "db.connect(", "load_pfx",
                     "Runner"):
        assert proibido not in corpo, f"sonda.py must not reach {proibido}"


def test_vigia_is_dispatched_before_the_log_file_is_opened():
    """288 probes a day into the shared `cli` stream would rotate the record of
    what an operator ran out of its budget (§7)."""
    fonte = Path(sonda.__file__).parent.parent.joinpath("__main__.py").read_text(encoding="utf-8")
    assert fonte.index('args.command == "vigia"') < fonte.index("logs.configure(cfg")


def test_the_certificate_date_is_read_without_writing_the_key(tmp_path):
    _pfx(tmp_path / "a.pfx", dias=100)
    fim = expira_no_arquivo(tmp_path / "a.pfx", "senha")
    assert 99 <= (fim - dt.datetime.now(dt.timezone.utc)).days <= 100
    assert expira_no_arquivo(tmp_path / "a.pfx", "errada") is None
    assert expira_no_arquivo(tmp_path / "nada.pfx", "senha") is None


# --- sonda: logs, cursor, processes -----------------------------------------

def test_the_log_is_read_past_the_cursor(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "daemon.log.1").write_text(
        "2026-09-22 01:00:00,000 ERROR washfiscal.runner: velho\n")
    (logs / "daemon.log").write_text(
        "2026-09-22 02:00:00,000 WARNING washfiscal.runner: ingest: portal "
        "unreachable (timeout)\n"
        "2026-09-22 02:01:00,000 ERROR washfiscal.runner: Recharge poll failed\n"
        "Traceback (most recent call last):\n"
        "2026-09-22 02:05:00,000 INFO washfiscal.runner: quiet\n")
    (logs / "audit.log").write_text(
        "2026-09-22 02:03:00,000 WARNING washfiscal.audit_view: Failed admin "
        "login from 1.2.3.4\n")
    r = sonda.ler_logs(logs, "2026-09-22 01:30:00,000")
    assert [(l["fluxo"], l["msg"][:15]) for l in r["linhas"]] == [
        ("daemon", "Recharge poll f"), ("audit", "Failed admin lo")]
    assert r["portal_inalcancavel"] == 1
    # The cursor moves over the quiet INFO line too.
    assert r["ultimo"] == "2026-09-22 02:05:00,000"
    assert sonda.ler_logs(logs, r["ultimo"])["linhas"] == []


@pytest.mark.parametrize("bruto", ["; rm -rf /", "2026-09-22 02:00", "$(id)",
                                   "2026-09-22T02:00:00;id"])
def test_the_cursor_refuses_anything_but_a_timestamp(bruto):
    with pytest.raises(ValueError):
        sonda.desde_do_argumento(bruto)


def test_the_cursor_accepts_both_spellings():
    assert sonda.desde_do_argumento("2026-09-22T02:00:00") == "2026-09-22 02:00:00,000"
    assert (sonda.desde_do_argumento("2026-09-22T02:00:00,123")
            == "2026-09-22 02:00:00,123")


def test_processes_are_counted_from_proc(tmp_path):
    for pid, args in (("10", [b"python", b"-m", b"washfiscal", b"daemon"]),
                      ("11", [b"python", b"-m", b"washfiscal", b"portal-serve"]),
                      ("12", [b"/usr/bin/cloudflared", b"tunnel", b"run"]),
                      ("13", [b"python", b"-m", b"washfiscal", b"vigia"]),
                      ("self", [b"x"])):
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "cmdline").write_bytes(b"\0".join(args) + b"\0")
    assert sonda.processos(tmp_path) == {"daemon": 1, "portal-serve": 1,
                                         "audit-serve": 0, "cloudflared": 1}


# --- end to end: a healthy box is silent ------------------------------------

def test_a_healthy_box_raises_nothing(cfg, conn, tmp_path):
    saudavel(conn, cfg)
    estado, msgs = rodada(None, ler(cfg, tmp_path))
    assert niveis(msgs, avaliar.ALERTA) == []
    assert estado["condicoes"] == {}


def test_a_stale_backlog_alerts_on_the_first_probe(cfg, conn, tmp_path):
    saudavel(conn, cfg)
    venda(conn, "vendtef:stuck", ha_min=15)
    _, msgs = rodada(None, ler(cfg, tmp_path))
    assert niveis(msgs, avaliar.ALERTA) == ["backlog_lavagens"]


def test_a_fresh_sale_is_not_a_backlog(cfg, conn, tmp_path):
    """Emission takes 1-2 min; a sale ingested a minute ago is on its way."""
    saudavel(conn, cfg)
    venda(conn, "vendtef:new", ha_min=1)
    _, msgs = rodada(None, ler(cfg, tmp_path))
    assert niveis(msgs, avaliar.ALERTA) == []


def test_undeclared_money_alerts_after_two_resolve_passes(cfg, conn, tmp_path):
    saudavel(conn, cfg)
    venda(conn, "vendtef:u", invoice_id=nota(conn, 4, status="unknown"))
    doc = ler(cfg, tmp_path)
    estado = None
    for _ in range(3):
        estado, msgs = rodada(estado, doc)
        assert niveis(msgs, avaliar.ALERTA) == []
    estado, msgs = rodada(estado, doc)
    assert niveis(msgs, avaliar.ALERTA) == ["nao_declarado"]
    estado, msgs = rodada(estado, doc)
    assert msgs == []  # said once, not every five minutes


def test_an_expiring_certificate_alerts(cfg, conn, tmp_path):
    saudavel(conn, cfg)
    _pfx(cfg.pfx_path, dias=5)
    _, msgs = rodada(None, ler(cfg, tmp_path))
    assert niveis(msgs, avaliar.ALERTA) == ["certificado"]


def test_a_detector_that_stopped_sweeping_alerts(cfg, conn, tmp_path):
    db.mark_state(conn, db.INGEST_OK_KEY)
    _, msgs = rodada(None, ler(cfg, tmp_path))
    assert niveis(msgs, avaliar.ALERTA) == ["varredura"]


# --- avaliar: transitions ---------------------------------------------------

def base():
    """A healthy probe, hand-built, for the machine-level tests."""
    return {"hora_local": 10, "processos": {"daemon": 1},
            "sinais": {"ingest": {"stale": False, "idade_s": 20},
                       "ancora": {"aplicavel": True, "desde": None},
                       "danfse_falhando": {"idade_s": None},
                       "danfse_render": {"ok": True}},
            "dinheiro": {"notas": {"emitted": {"n": 10}, "rejected": {"n": 1}},
                         "sequencia": {"linhas": 10, "distintos": 10,
                                       "reservado": 10, "ultimo": 10,
                                       "lacunas": 0}},
            "certificado": {"dias": 300},
            "saldo": {"ok": True, "ultima_varredura": "x", "varredura_ha_horas": 3},
            "solicitacoes": {}, "integridade": "ok", "log": {"linhas": []}}


FALHA = {"ok": False, "etapa": "ssh", "erro": "Connection timed out"}


def test_an_unreachable_box_waits_three_probes_then_says_so_once():
    estado, _ = rodada(None, base())
    for _ in range(2):
        estado, msgs = avaliar.avaliar(estado, FALHA, MANHA)
        assert msgs == []
    estado, msgs = avaliar.avaliar(estado, FALHA, MANHA)
    assert niveis(msgs, avaliar.ALERTA) == ["inalcancavel"]
    estado, msgs = avaliar.avaliar(estado, FALHA, MANHA)
    assert msgs == []
    estado, msgs = rodada(estado, base())
    assert niveis(msgs, avaliar.NORMALIZADO) == ["inalcancavel"]


def test_a_blip_shorter_than_the_threshold_is_silent_both_ways():
    estado, _ = rodada(None, base())
    estado, _ = avaliar.avaliar(estado, FALHA, MANHA)
    estado, msgs = rodada(estado, base())
    assert msgs == []


def test_an_unreachable_box_does_not_clear_what_was_wrong():
    """No reading is not a good reading: an alert raised before the outage must
    still stand after it, not get a NORMALIZADO from silence."""
    ruim = base()
    ruim["sinais"]["ancora"]["desde"] = "2026-09-22 10:00:00"
    estado, msgs = rodada(None, ruim)
    assert niveis(msgs, avaliar.ALERTA) == ["ancora"]
    for _ in range(4):
        estado, msgs = avaliar.avaliar(estado, FALHA, MANHA)
        assert avaliar.NORMALIZADO not in {m.nivel for m in msgs}
    assert estado["condicoes"]["ancora"]["alertado"]


def test_a_reboot_and_a_restart_are_events():
    estado, _ = rodada(None, base())
    _, msgs = rodada(estado, base(), host={**HOST, "boot_id": "b2",
                                           "iniciado_em": "t2"})
    assert sorted(niveis(msgs, avaliar.EVENTO)) == ["container", "reboot"]


def test_the_first_rejection_count_is_a_baseline_and_a_rise_is_an_alert():
    """nº 405 is history (§4.2): the first reading records it silently."""
    estado, msgs = rodada(None, base())
    assert msgs == []
    mais = base()
    mais["dinheiro"]["notas"]["rejected"]["n"] = 2
    _, msgs = rodada(estado, mais)
    assert niveis(msgs, avaliar.ALERTA) == ["rejeitada"]


def test_a_vanished_daemon_alerts_but_a_never_seen_process_does_not():
    estado, _ = rodada(None, base())
    sem = base()
    sem["processos"] = {"daemon": 0}
    estado, msgs = rodada(estado, sem)
    assert msgs == []
    estado, msgs = rodada(estado, sem)
    assert niveis(msgs, avaliar.ALERTA) == ["processo:daemon"]


def _com_linhas(*msgs, fluxo="daemon"):
    doc = base()
    doc["log"] = {"linhas": [{"ts": "2026-09-22 10:00:00,000", "fluxo": fluxo,
                              "nivel": "ERROR", "origem": "x", "msg": m}
                             for m in msgs],
                  "ultimo": "2026-09-22 10:00:00,000"}
    return doc


def test_log_lines_a_structured_signal_already_watches_are_not_repeated():
    _, msgs = rodada(None, _com_linhas(
        "SEFIN transmit failed for DPS1: Read timed out (read timeout=60)",
        "ingest: portal unreachable (timed out)",
        "ingest failed; other phases continue this cycle"))
    assert msgs == []


def test_an_unclassified_error_and_a_rejection_are_shown():
    estado, msgs = rodada(None, _com_linhas("something new broke",
                                            "SEFIN rejected DPS DPS1: E1235"))
    assert niveis(msgs, avaliar.AVISO) == ["log"]
    assert "something new broke" in msgs[0].texto
    assert estado["cursor"] == "2026-09-22 10:00:00,000"


def test_security_lines_are_shown():
    _, msgs = rodada(None, _com_linhas("Failed admin login from 1.2.3.4",
                                       fluxo="audit"))
    assert "segurança" in msgs[0].texto


def test_recharge_poll_failures_alert_only_when_sustained():
    """The nightly 02:00 blip fails a poll or two and recovers."""
    estado = None
    for _ in range(2):
        estado, msgs = rodada(estado, _com_linhas("Recharge poll failed"))
        assert msgs == []
    estado, msgs = rodada(estado, _com_linhas("Recharge poll failed"))
    assert niveis(msgs, avaliar.ALERTA) == ["recarga_cega"]
    estado, msgs = rodada(estado, base())
    assert niveis(msgs, avaliar.NORMALIZADO) == ["recarga_cega"]


def test_a_recharge_poll_failure_at_23h_alerts_at_once():
    """The recargas report serves today only: blind past midnight loses it."""
    doc = _com_linhas("Recharge poll failed")
    doc["hora_local"] = 23
    _, msgs = rodada(None, doc)
    assert niveis(msgs, avaliar.ALERTA) == ["recarga_cega"]


def test_the_daily_line_is_sent_once_after_eight():
    estado, msgs = rodada(None, base(), agora=MANHA)
    assert niveis(msgs, avaliar.DIARIO) == []
    oito = MANHA.replace(hour=8, minute=2)
    estado, msgs = rodada(estado, base(), agora=oito)
    assert niveis(msgs, avaliar.DIARIO) == ["diario"]
    _, msgs = rodada(estado, base(), agora=oito.replace(hour=12))
    assert niveis(msgs, avaliar.DIARIO) == []


# --- monitor: the wrapper's output ------------------------------------------

def test_the_wrapper_output_is_parsed():
    r = monitor.interpretar(
        "boot_id=b1\nuptime_s=120.5\ncontainer=app_local_washfiscal\n"
        "iniciado_em=2026-09-07T10:00:00Z\nreinicios=0\nestado=running\n"
        '@@sonda\n{"versao": 1, "processos": {}}\n')
    assert r["ok"] and r["host"]["estado"] == "running"
    assert r["host"]["uptime_s"] == 120.5 and r["sonda"]["versao"] == 1


@pytest.mark.parametrize("saida", ["", "boot_id=b1\n@@sonda\nusage: washfiscal ...",
                                   '@@sonda\n{"erro": "cursor recusado"}'])
def test_a_probe_that_did_not_answer_is_a_probe_failure(saida):
    r = monitor.interpretar(saida)
    assert not r["ok"] and r["etapa"] == "sonda"


# --- monitor: delivery ------------------------------------------------------

def _um_alerta(monkeypatch, tmp_path):
    """One probe that raises the saldo alert, whose text carries an em dash."""
    ruim = base()
    ruim["saldo"].update(ok=False, nao_explicado_cents=60,
                         abertos={"credito_nao_explicado": 1})
    monkeypatch.setattr(monitor, "sondar", lambda alvo, cursor: {
        "ok": True, "host": HOST, "sonda": ruim})
    return ["--estado", str(tmp_path), "--sem-notificar"]


def test_an_alert_reaches_a_latin1_journal(tmp_path, monkeypatch):
    """The user unit inherits LANG=pt_BR, which Python reads as Latin-1. On
    2026-09-25 the first real alert raised on print instead of being shown."""
    argv = _um_alerta(monkeypatch, tmp_path)
    jornal = io.TextIOWrapper(io.BytesIO(), encoding="latin-1")
    monkeypatch.setattr(sys, "stdout", jornal)
    assert monitor.main(argv) == 0
    jornal.flush()
    assert "— `washfiscal saldo`" in jornal.buffer.getvalue().decode("utf-8")
    assert "ALERTA saldo" in (tmp_path / "eventos.log").read_text(encoding="utf-8")


def test_a_notification_does_not_depend_on_the_locale(monkeypatch):
    """argv is encoded with the locale's codec, and Latin-1 has no em dash:
    on 2026-09-29 the container-restart event raised inside notify-send's
    arguments on every run, so the state was never saved."""
    chamadas = []
    monkeypatch.setattr(monitor.subprocess, "run",
                        lambda args, **kw: chamadas.append((args, kw)))
    monitor.notificar(avaliar.Mensagem(
        avaliar.EVENTO, "container", "deploy ou queda — veja o daemon.log"))
    (args, kw), = chamadas
    assert all(isinstance(a, bytes) for a in args)
    assert "queda — veja".encode("utf-8") in args[-1]
    assert kw["env"]["LC_ALL"] == "C.UTF-8"


def test_a_failed_delivery_is_retried_not_recorded_as_sent(tmp_path, monkeypatch):
    """The state marks a condition as announced; saved before the messages
    were out, one crash while delivering lost that alert for good."""
    argv = _um_alerta(monkeypatch, tmp_path)

    def quebra(*_a, **_k):
        raise OSError("journal gone")

    monkeypatch.setattr(monitor, "print", quebra, raising=False)
    with pytest.raises(OSError):
        monitor.main(argv)
    monkeypatch.delattr(monitor, "print")
    assert monitor.main(argv) == 0
    registro = (tmp_path / "eventos.log").read_text(encoding="utf-8")
    assert registro.count("ALERTA saldo") == 2
    assert monitor.main(argv) == 0  # announced now, so not a third time
    assert (tmp_path / "eventos.log").read_text(encoding="utf-8") == registro
