"""CLI entrypoint.

  python -m washfiscal daemon              # ingest loop + emission
  python -m washfiscal ingest [--date D]   # one ingest cycle (+emission if policy on)
  python -m washfiscal resolve             # settle pending/unknown invoices via /dps
  python -m washfiscal status              # ledger/invoice/wallet summary
  python -m washfiscal audit [--days N]    # per-day sales vs invoices progress
  python -m washfiscal portal-serve        # client invoice portal (CPF/CNPJ lookup)
  python -m washfiscal ambiente [producao] # show or switch the SEFIN ambiente
  python -m washfiscal dr-rebuild [--apply]       # rebuild state from SEFIN/VendPago
  python -m washfiscal dr-takeover [--end]        # declare/end standby DR takeover
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from . import logs
from .config import Config
from .core import db, ledger, solicitacoes
from .core.runner import Runner


def switch_ambiente(value: str | None) -> int:
    """Show or flip WASHFISCAL_AMBIENTE in .env — the one-command go-live.

    Everything else is already ambiente-aware: SEFIN URL/tpAmb come from the
    config maps and the DPS number sequence is keyed by (ambiente, serie), so
    homologação and produção never share numbering. The daemon reads .env at
    startup, so it is restarted (systemd) or must be restarted manually."""
    import re
    import subprocess
    from .config import PROJECT_ROOT
    env_path = PROJECT_ROOT / ".env"
    text = env_path.read_text(encoding="utf-8")
    m = re.search(r"^WASHFISCAL_AMBIENTE=(\S*)", text, re.M)
    current = m.group(1) if m else "homologacao (default)"
    if value is None:
        print(current)
        return 0
    if m:
        text = text[:m.start()] + f"WASHFISCAL_AMBIENTE={value}" + text[m.end():]
    else:
        text += f"\nWASHFISCAL_AMBIENTE={value}\n"
    env_path.write_text(text, encoding="utf-8")
    print(f"ambiente: {current} -> {value}")
    if value == "producao":
        print("ATENCAO: NFS-e reais serao emitidas a partir do proximo ciclo.")
    try:
        restarted = subprocess.run(
            ["systemctl", "--user", "try-restart", "washfiscal-daemon.service"],
            capture_output=True,
        ).returncode == 0
    except FileNotFoundError:  # no systemd (e.g. inside the HA add-on)
        restarted = False
    print("daemon service restarted" if restarted
          else "restart the daemon to apply")
    return 0


def _serve_audit(cfg: Config, args) -> int:
    """Serve the operator panel, unless this ambiente refuses the login it has.

    Read-only against the live database, so it is safe beside the daemon and
    needs no role guard — it can never write anything (§4.9).

    The refusal stops **the panel and nothing else**. Gating emission on a
    login would be a new way for a deployment to stop declaring tax silently,
    which is the exact failure the onboarding work exists to prevent, so the
    daemon is untouched and the message says so — an operator who reads a dead
    panel as a dead deployment starts pulling on the emission path.

    `--sem-login` is exempt because it serves no login at all and binds to
    loopback; there is no second factor to demand of a surface that has no
    first one.
    """
    from .admin import audit_view, auth
    creds = auth.Credentials.load(cfg.data_dir)
    if (auth.exige_segundo_fator(cfg.ambiente) and creds.configured
            and not creds.dois_fatores and not args.sem_login):
        print(
            "audit-serve recusado: em produção o painel exige o segundo "
            "fator.\n"
            "Este deployment tem senha mas nenhum autenticador "
            "(WASHFISCAL_ADMIN_TOTP_SECRET vazio).\n"
            "O painel alcança o certificado A1, a alíquota de todas as notas "
            "futuras, o CPF que vai na nota de um cliente e o que é "
            "descontado do extrato — e responde pela internet.\n"
            "Rode `washfiscal admin-senha` e cole as duas linhas no .env.\n"
            "A emissão NÃO foi afetada: o daemon segue declarando "
            "normalmente.", file=sys.stderr)
        return 2
    audit_view.serve(cfg, args.host, args.port, args.sem_login)
    return 0


def _login_health(cfg: Config) -> dict:
    """The operator login, and whether it is strong enough for this ambiente.

    `bloqueia_painel` is the one worth alerting on: it means the panel will
    refuse to start here. It is deliberately not called "unhealthy" — a
    homologação tenant on a password alone is doing nothing wrong.
    """
    from .admin import auth
    creds = auth.Credentials.load(cfg.data_dir)
    exige = auth.exige_segundo_fator(cfg.ambiente)
    return {
        "configurado": creds.configured,
        "dois_fatores": creds.dois_fatores,
        "exige_dois_fatores": exige,
        "bloqueia_painel": bool(creds.configured and not creds.dois_fatores
                                and exige),
    }


def _admin_senha(args) -> int:
    """Mint the operator login and print the .env lines — never write them.

    Deliberately hands the operator two lines to paste rather than editing
    .env itself. That file also holds `EMIT_SINCE`, `AMBIENTE` and `CNPJ`
    (§4.9), and a command that rewrites it in place is one bad regex away from
    deleting the cutover guard while changing a password.
    """
    import getpass
    from .admin import auth

    senha = getpass.getpass("nova senha do operador: ")
    if len(senha) < 12:
        print("Senha curta demais (mínimo 12 caracteres).")
        return 1
    if senha != getpass.getpass("repita: "):
        print("As senhas não conferem.")
        return 1

    print("\n# --- cole estas linhas no .env (e reinicie o audit-serve) ---")
    print(f"WASHFISCAL_ADMIN_USER={args.user}")
    print(f"WASHFISCAL_ADMIN_PASSWORD_HASH={auth.hash_password(senha)}")
    if args.manter_2fa:
        print("# WASHFISCAL_ADMIN_TOTP_SECRET: mantido, não mexa nele")
        return 0
    if args.sem_2fa:
        # The whole point of the flag: onboarding a tenant should not begin
        # with passing a base32 seed from this terminal to somebody's phone.
        print("WASHFISCAL_ADMIN_TOTP_SECRET=")
        print("\n# SEM segundo fator — só a senha acima abre o painel.")
        print("# Isto serve para HOMOLOGAÇÃO, enquanto o sistema é montado.")
        print("# EM PRODUÇÃO o audit-serve RECUSA subir assim (a emissão "
              "segue normal, você é que fica sem o painel).")
        print("# Antes do corte, rode de novo sem --sem-2fa e cadastre o "
              "autenticador.")
        return 0
    secret = auth.new_totp_secret()
    print(f"WASHFISCAL_ADMIN_TOTP_SECRET={secret}")
    print("\n# Cadastre o segundo fator no aplicativo autenticador:")
    print(f"#   {auth.otpauth_uri(args.user, secret)}")
    print(f"#   ou digite o código à mão: {secret}")
    print("# Não tem um aplicativo? Qualquer um de código de verificação "
          "serve; por exemplo:")
    for nome, url in auth.APLICATIVOS:
        print(f"#   {nome} — {url}")
    print("# Confira antes de sair: o código de agora é",
          auth.totp_now(secret))
    print("# Sem as DUAS linhas o audit-serve continua recusando --host "
          "público.")
    return 0


def main() -> int:
    # stdout first, so a config error is still visible; the rotating file is
    # added once the data dir is known (logs.configure, below).
    logs.configure_stdout()
    parser = argparse.ArgumentParser(prog="washfiscal")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("daemon")
    p_ingest = sub.add_parser("ingest")
    p_ingest.add_argument("--date", help="poll a single day YYYY-MM-DD")
    sub.add_parser("resolve")
    sub.add_parser("clients-sync")
    p_bind = sub.add_parser("bind", help="bind a wallet account to a CPF/CNPJ")
    p_bind.add_argument("--cpf")
    p_bind.add_argument("--cnpj", help="company client (PJ)")
    p_bind.add_argument("--email", help="PayBlu wallet account email")
    p_bind.add_argument("--wallet-user-id", help="portal user id (upid)")
    p_bind.add_argument("--name", help="client display name")
    p_bind.add_argument("--exclude", action="store_true",
                        help="admin/self-use: never invoice this identity")
    p_bind.add_argument("--no-exclude", action="store_true",
                        help="undo --exclude: invoice this identity normally "
                             "again (wallet washes stay uninvoiced regardless)")
    p_nome = sub.add_parser(
        "nome", help="show/fetch/set the LEGAL name used as xNome for a CPF/CNPJ "
                     "(no legal name → invoices go sem tomador informado)")
    p_nome.add_argument("--cpf")
    p_nome.add_argument("--cnpj", help="company client (PJ): razão social")
    p_nome.add_argument("--fetch", action="store_true",
                        help="CPF: query SERPRO (billed per call). CNPJ: query the "
                             "Receita's public base (free)")
    p_nome.add_argument("--set", dest="nome",
                        help="record the Receita name by hand (e.g. copied from "
                             "the Emissor Nacional portal)")
    p_nome.add_argument("--pending", action="store_true",
                        help="list bound CPFs/CNPJs that are transacting with no "
                             "legal name — the clients whose invoices go anonymous")
    p_nome.add_argument("--days", type=int, default=30,
                        help="--pending window in days (default 30)")
    p_status = sub.add_parser("status")
    p_status.add_argument("--day", help="day to summarize (default today)")
    p_vigia = sub.add_parser(
        "vigia", help="read-only probe for the external monitor: one JSON "
                      "document, database opened mode=ro, never emits")
    p_vigia.add_argument("--desde", help="log cursor (YYYY-MM-DDTHH:MM:SS[,mmm], "
                                         "the log's own local time; default: "
                                         "the last hour)")
    p_audit = sub.add_parser("audit",
                             help="per-day sales vs invoices progress table")
    p_audit.add_argument("--days", type=int, default=7,
                         help="how many days back (default 7)")
    p_view = sub.add_parser("audit-serve",
                            help="run the operator audit view (requires the "
                                 "login; see admin-senha)")
    p_view.add_argument("--host", default="127.0.0.1")
    p_view.add_argument("--port", type=int, default=8393)
    p_view.add_argument("--sem-login", action="store_true",
                        help="serve with NO authentication at all (loopback "
                             "only; for reading it over ssh -L)")
    p_mcp = sub.add_parser(
        "mcp-serve",
        help="owner audit over MCP for an AI chat: read-only, masked, behind "
             "a bearer token (see mcp-token)")
    p_mcp.add_argument("--host", default="127.0.0.1")
    p_mcp.add_argument("--port", type=int, default=8394)
    sub.add_parser(
        "mcp-token",
        help="mint the MCP bearer token; prints the token and the .env line, "
             "never writes them")
    p_senha = sub.add_parser(
        "admin-senha",
        help="mint the operator login (password + 2FA) for the admin surface; "
             "prints the .env lines, never writes them")
    p_senha.add_argument("--user", default="operador")
    p_senha.add_argument("--manter-2fa", action="store_true",
                         help="keep the TOTP secret already in the .env "
                              "(change the password without re-enrolling the "
                              "authenticator app)")
    p_senha.add_argument("--sem-2fa", action="store_true",
                         help="mint a password with NO second factor — for "
                              "homologação onboarding only; produção refuses "
                              "to serve the panel without one")
    p_canc = sub.add_parser(
        "cancelada",
        help="record a nota cancelled or substituted BY HAND at the Emissor "
             "Nacional — SEFIN never reports these back, so the audit view "
             "only knows what is recorded here")
    p_canc.add_argument("--chave", help="50-character chave de acesso")
    p_canc.add_argument("--tipo", default="cancelamento",
                        choices=list(ledger.EVENTO_TIPOS))
    p_canc.add_argument("--em", help="date it was done (YYYY-MM-DD)")
    p_canc.add_argument("--motivo")
    p_canc.add_argument("--substituta", help="chave of the replacement nota")
    p_canc.add_argument("--from-file", metavar="PATH",
                        help="read every 50-character chave found in a file "
                             "(the duplicates worklist in data/ is one)")
    p_canc.add_argument("--corrigir", action="store_true",
                        help="replace the recorded tipo of a nota already "
                             "registered under the other one (a cancelamento "
                             "the contador reclassified as substituição, say). "
                             "Without this, a conflicting tipo is refused, "
                             "because the two move different money")
    p_canc.add_argument("--list", action="store_true",
                        help="show what is already recorded")
    p_reab = sub.add_parser(
        "reabrir",
        help="put a REJECTED nota back in the retry queue (same signed XML, "
             "same número) — only when every code it was rejected with is "
             "transient today (§4.2). Never for a nota re-issued by hand")
    p_reab.add_argument("--dps", nargs="+", required=True,
                        help="DPS números, e.g. 2270 2271 or 2270-2275")
    p_saldo = sub.add_parser(
        "saldo",
        help="wallet credit we cannot account for — recharges no feed "
             "reported. A worklist only: this NEVER emits a nota")
    p_saldo.add_argument("--todos", action="store_true",
                         help="include the findings already resolved")
    p_saldo.add_argument("--resolver", type=int, metavar="ID",
                         help="record that this finding was dealt with")
    p_saldo.add_argument("--nota", help="what was done about it — required "
                                        "with --resolver, and kept verbatim")
    p_saldo.add_argument("--explicar", action="store_true",
                         help="ask the portal's per-wallet extrato whether the "
                              "open findings are hand-added credits (read-only)")
    p_conf = sub.add_parser(
        "conferencia",
        help="daily takings as the acquirer's portal should report them, to "
             "diff against it by hand. Finds money the ERP never recorded — "
             "the one gap no other check can see. NEVER emits")
    p_conf.add_argument("--mes", help="month YYYY-MM (default: current)")
    p_conf.add_argument("--de", help="window start YYYY-MM-DD (overrides --mes)")
    p_conf.add_argument("--ate", help="window end YYYY-MM-DD (overrides --mes)")
    p_conf.add_argument("--csv", action="store_true",
                        help="machine-readable, same columns")
    p_portal = sub.add_parser("portal-serve",
                              help="run the client invoice portal")
    p_portal.add_argument("--host", default="127.0.0.1")
    p_portal.add_argument("--port", type=int, default=8392)
    p_amb = sub.add_parser("ambiente",
                           help="show or switch homologacao/producao "
                                "(the one-command go-live)")
    p_amb.add_argument("value", nargs="?", choices=["homologacao", "producao"])
    p_dr = sub.add_parser(
        "dr-rebuild",
        help="disaster recovery: rebuild local state from SEFIN (invoices), "
             "and VendPago (money), then link them so nothing re-emits. "
             "Default is a rehearsal against a snapshot copy; --apply writes. "
             "NEVER emits: the residual gap is emitted afterwards by the "
             "daemon (see docs/box-operations.md)")
    p_dr.add_argument("--apply", action="store_true",
                      help="write to the live database (default: rehearse "
                           "against a discarded snapshot copy)")
    p_dr.add_argument("--since", help="window start YYYY-MM-DD "
                                      "(default: WASHFISCAL_EMIT_SINCE)")
    p_dr.add_argument("--until", help="window end YYYY-MM-DD (default: today)")
    p_dr.add_argument("--start-dps", type=int, default=1,
                      help="first DPS número to probe (default 1)")
    p_take = sub.add_parser(
        "dr-takeover",
        help="declare (or --end) the disaster-recovery takeover that lets a "
             "WASHFISCAL_ROLE=standby machine run the guarded services; "
             "refused while the production box still answers")
    p_take.add_argument("--end", action="store_true",
                        help="production is back: hand emission back to it")
    p_take.add_argument("--force", action="store_true",
                        help="skip the production-reachability check")
    p_take.add_argument("--reason", default="",
                        help="why (recorded in the takeover marker)")
    args = parser.parse_args()

    if args.command == "ambiente":
        return switch_ambiente(args.value)

    # Before Config: minting a login needs no fiscal configuration, and the
    # operator may well be setting this up on a machine that has none.
    if args.command == "admin-senha":
        return _admin_senha(args)
    if args.command == "mcp-token":
        from .admin import mcp
        token, linha = mcp.novo_token()
        print("# Token para o cliente MCP (cabeçalho Authorization: Bearer). "
              "Aparece só agora:")
        print(token)
        print("\n# --- cole esta linha no .env (e reinicie o add-on) ---")
        print(linha)
        print("# Trocar o token = rodar de novo e substituir a linha; o antigo "
              "para de valer no reinício.")
        return 0

    cfg = Config.from_env()
    # Before logs.configure, deliberately: the monitor runs this every five
    # minutes, and every one-shot command shares the `cli` stream. Filing 288
    # probes a day there would rotate the record of what an operator actually
    # ran out of the log budget within days (§7). It prints, it never logs.
    if args.command == "vigia":
        from .vigia import sonda
        return sonda.main(cfg, args.desde)
    # Keep a bounded copy on disk from here on: stdout dies with the container,
    # and a deploy is exactly when the previous logs are worth reading (logs.py).
    logs.configure(cfg, args.command)

    from .core import role as role_mod
    role_mod.require_allowed(cfg, args.command)
    role_mod.require_cutover(cfg, args.command)

    if args.command == "dr-takeover":
        if args.end:
            was = role_mod.end_takeover(cfg)
            print("takeover ended — this machine is standby again" if was
                  else "no takeover was active")
            return 0
        info = role_mod.start_takeover(cfg, args.reason, force=args.force)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        print("This machine may now run the guarded services. Follow the "
              "restore runbook: docs/box-operations.md")
        return 0
    if args.command == "dr-rebuild":
        from .core import dr
        report = dr.run(cfg, apply=args.apply, since=args.since,
                        until=args.until,
                        start_dps=args.start_dps)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["ok"] else 1

    if args.command == "conferencia":
        from .admin import extrato as extrato_mod
        conn = db.connect(cfg.data_dir / "washfiscal.db", cfg.ambiente)
        if args.de or args.ate:
            if not (args.de and args.ate):
                print("--de e --ate andam juntos", file=sys.stderr)
                return 2
            inicio, fim = args.de, args.ate
        else:
            try:
                inicio, fim = ledger._mes_bounds(args.mes or
                                                 extrato_mod.mes_atual())
            except ValueError as e:
                print(e, file=sys.stderr)
                return 2
        dias = ledger.conferencia_diaria(conn, cfg.ambiente, inicio, fim)
        if args.csv:
            import csv as _csv
            w = _csv.writer(sys.stdout)
            w.writerow(["dia", "lavagens_n", "lavagens_cents", "recargas_n",
                        "recargas_cents", "adquirente_cents", "carteira_cents",
                        "declarado_cents", "confere"])
            for d in dias:
                w.writerow([d["dia"], d["lavagens_n"], d["lavagens_cents"],
                            d["recargas_n"], d["recargas_cents"],
                            d["adquirente_cents"], d["carteira_cents"],
                            d["declarado_cents"],
                            "sim" if d["confere"] else "NAO"])
            return 0

        def _r(cents: int) -> str:
            return f"{cents / 100:>10,.2f}".replace(",", "@") \
                                           .replace(".", ",").replace("@", ".")

        if not dias:
            print(f"Nenhum movimento entre {inicio} e {fim}.")
            return 0
        print(f"Conferência {inicio} → {fim} ({cfg.ambiente})\n")
        print(f"{'dia':<12}{'lavagens':>12}{'recargas':>12}"
              f"{'NO ADQUIRENTE':>15}{'carteira':>12}{'declarado':>12}")
        soma_adq = soma_car = soma_dec = 0
        for d in dias:
            marca = "" if d["confere"] else "  <-- ver"
            print(f"{d['dia']:<12}{_r(d['lavagens_cents']):>12}"
                  f"{_r(d['recargas_cents']):>12}"
                  f"{_r(d['adquirente_cents']):>15}"
                  f"{_r(d['carteira_cents']):>12}"
                  f"{_r(d['declarado_cents']):>12}{marca}")
            soma_adq += d["adquirente_cents"]
            soma_car += d["carteira_cents"]
            soma_dec += d["declarado_cents"]
        print(f"{'TOTAL':<12}{'':>12}{'':>12}{_r(soma_adq):>15}"
              f"{_r(soma_car):>12}{_r(soma_dec):>12}")
        print("\nCompare a coluna NO ADQUIRENTE com o total do portal da "
              "adquirente, dia a dia.\n"
              "A coluna carteira NÃO entra nessa soma: esse dinheiro chegou à "
              "adquirente antes, como recarga.\n"
              "Um dia que não bate é uma pergunta para uma pessoa (venda? "
              "estorno? máquina que não liberou?) —\n"
              "nada aqui emite nota, nem vai emitir.")
        return 0

    if args.command == "portal-serve":
        from .admin import portal
        portal.serve(cfg, args.host, args.port)
        return 0
    if args.command == "audit-serve":
        return _serve_audit(cfg, args)
    if args.command == "mcp-serve":
        # Read-only like audit-serve (it opens the database mode=ro and holds
        # no Runner), so it needs no role guard (§4.1, §4.9b).
        from .admin import mcp
        mcp.serve(cfg, args.host, args.port)
        return 0
    if args.command == "saldo":
        from .core import saldo as saldo_mod
        conn = db.connect(cfg.data_dir / "washfiscal.db", cfg.ambiente)
        if args.resolver is not None:
            if not (args.nota or "").strip():
                print("--resolver exige --nota dizendo o que foi feito "
                      "(emitida à mão nº X / crédito manual do proprietário)",
                      file=sys.stderr)
                return 2
            with conn:
                if not saldo_mod.resolver(conn, args.resolver, args.nota):
                    print(f"alerta {args.resolver} não existe ou já foi "
                          "resolvido", file=sys.stderr)
                    return 2
            print(f"alerta {args.resolver} resolvido.")
            return 0
        if args.explicar:
            from .ingest import erp
            cliente = erp.cliente(cfg)
            cliente.ensure_authenticated()
            with conn:
                r = saldo_mod.explicar(conn, cliente.fetch_extrato)
            print(f"{r['consultados']} extrato(s) consultado(s): "
                  f"{r['explicados']} explicado(s) por adição manual de saldo, "
                  f"{r['parciais']} parcial(is), {r['sem_credito']} sem crédito "
                  f"manual, {r['sem_upid']} sem upid, {r['falhas']} falha(s).")
            if r["parciais"]:
                print("Os parciais continuam abertos de propósito: o extrato "
                      "explica parte do valor, e a parte restante é a que "
                      "pode ser imposto.")
            return 0
        saude = saldo_mod.health(conn)
        if saude["ultima_varredura"] is None:
            print("Nenhuma varredura de saldo registrada ainda — o detector "
                  "só enxerga a partir da segunda leitura do cadastro.")
            return 0
        lista = saldo_mod.alertas(conn, abertos=not args.todos)
        if not lista:
            print(f"Nada sem explicação. Última leitura: "
                  f"{saude['ultima_varredura']} "
                  f"({saude['carteiras_lidas']} carteiras).")
            return 0
        print(f"Última leitura: {saude['ultima_varredura']} "
              f"({saude['carteiras_lidas']} carteiras)\n")
        for a in lista:
            if a["resolvido_em"]:
                marca = f"  RESOLVIDO {a['resolvido_em']}: {a['resolucao']}"
            elif a["explicado_em"]:
                # Named as a machine's answer, not a person's: the operator must
                # be able to tell which findings a human actually looked at.
                # The explicacao says which tier (extrato or cashback).
                marca = (f"  EXPLICADO AUTOMATICAMENTE {a['explicado_em']}: "
                         f"{a['explicacao']}"
                         + (f" (por {a['explicado_por']})"
                            if a["explicado_por"] else ""))
            else:
                marca = ""
            print(f"[{a['id']:>4}] {a['classificacao']:<22} "
                  f"R$ {a['nao_explicado_cents'] / 100:>9.2f}  {a['nome']}")
            print(f"       janela {a['janela_inicio']} → {a['janela_fim']}")
            print(f"       saldo {a['saldo_antes_cents'] / 100:.2f} → "
                  f"{a['saldo_depois_cents'] / 100:.2f}; "
                  f"consumo {a['consumo_cents'] / 100:.2f}; "
                  f"recargas vistas {a['recargas_vistas_cents'] / 100:.2f}; "
                  f"cashback sem origem "
                  f"{a['cashback_nao_explicado_cents'] / 100:.2f}")
            if marca:
                print(marca)
        # Said whenever something is still open, because the one thing an
        # operator might reasonably assume about a fiscal tool is that it acted.
        if any(a["resolvido_em"] is None and a["explicado_em"] is None
               for a in lista):
            print("\nNada aqui foi emitido nem será. Para declarar, emita à mão "
                  "no Emissor Nacional e registre com "
                  "`washfiscal saldo --resolver ID --nota \"...\"`.")
        return 0

    if args.command == "reabrir":
        from .core import emission
        numeros: list[int] = []
        for item in args.dps:
            ini, _, fim = item.partition("-")
            if not ini.isdigit() or (fim and not fim.isdigit()):
                print(f"número inválido: {item}", file=sys.stderr)
                return 2
            numeros.extend(range(int(ini), int(fim or ini) + 1))
        conn = db.connect(cfg.data_dir / "washfiscal.db", cfg.ambiente)
        recusadas = 0
        for n in numeros:
            try:
                dps_id = emission.reabrir_rejeitada(conn, cfg, n)
            except emission.ReaberturaRecusada as exc:
                print(f"  RECUSADA: {exc}", file=sys.stderr)
                recusadas += 1
                continue
            print(f"  reaberta: nº {n} ({dps_id})")
        print(f"{len(numeros) - recusadas} reaberta(s), {recusadas} recusada(s). "
              f"O daemon retransmite no próximo resolve.")
        return 1 if recusadas else 0
    if args.command == "cancelada":
        import sqlite3

        from .fiscal import chave_acesso
        conn = db.connect(cfg.data_dir / "washfiscal.db", cfg.ambiente)
        if args.list:
            rows = ledger.nota_eventos(conn, cfg.ambiente)
            if not rows:
                print(f"Nenhum evento registrado em {cfg.ambiente}.")
            for e in rows:
                nota = f"nº {e['n_dps']}" if e["n_dps"] else "(nota desconhecida)"
                print(f"{e['tipo']:<13} {nota:<22} {e['ocorrido_em'] or '-':<11} "
                      f"{e['motivo'] or ''}")
            return 0
        chaves = [args.chave] if args.chave else []
        if args.from_file:
            chaves = chave_acesso.encontrar(
                Path(args.from_file).read_text(encoding="utf-8"))
            print(f"{len(chaves)} chave(s) encontrada(s) em {args.from_file}")
        if not chaves:
            print("informe --chave ou --from-file", file=sys.stderr)
            return 2
        known = {r[0] for r in conn.execute(
            "SELECT chave_acesso FROM invoices WHERE ambiente = ? "
            "AND chave_acesso IS NOT NULL", (cfg.ambiente,))}
        novos = desconhecidas = conflitos = 0
        with conn:
            for chave in chaves:
                if chave not in known:
                    # Refuse rather than record: a mistyped chave would subtract
                    # money from the audit view that no nota ever declared.
                    print(f"  IGNORADA (não é nota nossa em {cfg.ambiente}): "
                          f"{chave}", file=sys.stderr)
                    desconhecidas += 1
                    continue
                try:
                    novos += ledger.record_nota_evento(
                        conn, cfg.ambiente, chave, args.tipo, ocorrido_em=args.em,
                        motivo=args.motivo, substituta=args.substituta,
                        registrado_por="cli", corrigir=args.corrigir)
                except ledger.EventoConflitante as exc:
                    # The two tipos move different money, and only the operator
                    # knows which happened. Say so and leave the record alone.
                    print(f"  CONFLITO: {exc}", file=sys.stderr)
                    conflitos += 1
        t = ledger.declared_totals(conn, cfg.ambiente)
        repetidas = len(chaves) - novos - desconhecidas - conflitos
        print(f"{novos} gravada(s), {repetidas} já registrada(s), "
              f"{desconhecidas} ignorada(s), {conflitos} em conflito")
        print(f"{cfg.ambiente}: R$ {t['autorizadas'] / 100:.2f} autorizadas "
              f"− R$ {t['canceladas'] / 100:.2f} canceladas "
              f"= R$ {t['liquidas'] / 100:.2f} declaradas")
        if t["substituidas"]:
            print(f"{' ' * len(cfg.ambiente)}  (R$ {t['substituidas'] / 100:.2f} "
                  f"substituídas — declaradas na nota de substituição, "
                  f"não subtraídas)")
        # A conflict left money unrecorded, so the exit code has to say so:
        # this runs from a shell script often enough to matter.
        return 1 if conflitos else 0
    runner = Runner(cfg)

    if args.command == "daemon":
        runner.loop()
    elif args.command == "ingest":
        days = [args.date] if args.date else None
        new = runner.ingest_cycle(days)
        emitted = runner.emit_pending()
        print(f"new transactions: {new}, invoices emitted: {emitted}")
    elif args.command == "resolve":
        runner.emitter.resolve_pending()
    elif args.command == "clients-sync":
        print(json.dumps(runner.sync_registry()))
    elif args.command == "bind":
        from .core import wallet
        from .ingest.clients import cnpj_is_valid, cpf_is_valid
        if not (args.cpf or args.cnpj):
            print("bind: pass --cpf or --cnpj", file=sys.stderr)
            return 2
        raw = args.cpf or args.cnpj
        documento = "".join(c for c in raw if c.isdigit())
        valid = cnpj_is_valid(documento) if args.cnpj else cpf_is_valid(documento)
        if not valid:
            print(f"invalid {'CNPJ' if args.cnpj else 'CPF'}: {raw}", file=sys.stderr)
            return 2
        if args.exclude and args.no_exclude:
            print("bind: --exclude and --no-exclude are contradictory",
                  file=sys.stderr)
            return 2
        if not (args.email or args.wallet_user_id or args.exclude
                or args.no_exclude):
            print("provide --email and/or --wallet-user-id", file=sys.stderr)
            return 2
        # `excluded=None` means "leave as it is" — so the flag has to resolve to
        # an explicit False, or clearing an exclusion is unexpressible and the
        # only way back is editing the database by hand.
        excluir = True if args.exclude else (False if args.no_exclude else None)
        row = wallet.bind_wallet(runner.conn, documento, email=args.email,
                                 wallet_user_id=args.wallet_user_id, name=args.name,
                                 excluded=excluir)
        runner.conn.commit()
        print(json.dumps(dict(row), ensure_ascii=False, indent=2))
    elif args.command == "nome":
        from .core import wallet
        from .ingest.clients import cnpj_is_valid, cpf_is_valid
        if args.pending:
            since = (date.today() - timedelta(days=args.days)).isoformat()
            rows = wallet.pending_legal_names(runner.conn, since,
                                              ambiente=runner.cfg.ambiente)
            if not rows:
                print(f"no bound CPF/CNPJ is transacting without a legal name "
                      f"(since {since})")
                return 0
            print(f"{'DOCUMENTO':<15} {'tipo':<5} {'nome (VendPago, NAO e legal)':<30} "
                  f"{'lavagens':>8} {'recargas':>8} {'sem tomador':>11}  ultima")
            for r in rows:
                print(f"{r['documento']:<15} {r['tipo']:<5} {r['name'][:30]:<30} "
                      f"{r['washes']:>8} {r['recargas']:>8} {r['sem_tomador']:>11}  "
                      f"{r['last']}")
            flag = "--cnpj" if rows[0]["tipo"] == "CNPJ" else "--cpf"
            print(f"\n{len(rows)} clients whose invoices go out sem tomador informado. "
                  f"Look each name up on the Emissor Nacional portal, then:\n"
                  f"  washfiscal nome {flag} {rows[0]['documento']} "
                  f"--set \"NOME COMO ESTA NA RECEITA\"\n"
                  f"CNPJs can be resolved for free instead: washfiscal nome --cnpj … --fetch")
            return 0
        if not (args.cpf or args.cnpj):
            print("nome: pass --cpf/--cnpj, or --pending to list who needs one",
                  file=sys.stderr)
            return 2
        raw = args.cpf or args.cnpj
        documento = "".join(c for c in raw if c.isdigit())
        is_cnpj = bool(args.cnpj)
        if is_cnpj and not cnpj_is_valid(documento):
            print(f"invalid CNPJ: {raw}", file=sys.stderr)
            return 2
        if not is_cnpj and not cpf_is_valid(documento):
            print(f"invalid CPF: {raw}", file=sys.stderr)
            return 2
        if args.nome:
            wallet.set_legal_name(runner.conn, documento, args.nome.strip(), "manual")
            runner.conn.commit()
        elif args.fetch:
            if is_cnpj:
                # Razão social is public: no contract, no billing.
                nome = runner.emitter.receita.nome(documento)
                fonte = "receita"
            else:
                if runner.emitter.serpro is None:
                    print("SERPRO is not configured (WASHFISCAL_SERPRO_KEY/_SECRET)",
                          file=sys.stderr)
                    return 2
                nome = runner.emitter.serpro.nome(documento)
                fonte = "serpro"
            if not nome:
                print("no name returned — see the log", file=sys.stderr)
                return 1
            wallet.set_legal_name(runner.conn, documento, nome, fonte)
            runner.conn.commit()
        col = wallet.doc_column(documento)
        rows = [dict(r) for r in runner.conn.execute(
            "SELECT name, nome_legal, nome_legal_fonte, source, excluded "
            f"FROM clients WHERE {col} = ?", (documento,))]
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        if not any(r["nome_legal"] for r in rows):
            print("no legal name → invoices for this client go sem tomador informado",
                  file=sys.stderr)
    elif args.command == "audit":
        def brl(cents: int) -> str:
            return f"{cents / 100:.2f}"

        print(f"{'dia':<11} | {'lavagens (vendas / nota ok / pend)':>35} | "
              f"{'recargas (vendas / nota ok / pend)':>35}")
        problems: list[str] = []
        for i in range(args.days):
            d = (date.today() - timedelta(days=i)).isoformat()
            a = ledger.audit_day(runner.conn, d)
            w, r = a["washes"], a["recharges"]
            w_pend = w["problema"] + w["sem_nota"]
            r_pend = r["problema"] + r["sem_nota"]
            print(f"{d:<11} | {w['n']:>3}  R$ {brl(w['cents']):>9}  "
                  f"{w['ok']:>3} ok  {w_pend:>3} pend | "
                  f"{r['n']:>3}  R$ {brl(r['cents']):>9}  "
                  f"{r['ok']:>3} ok  {r_pend:>3} pend")
            if w_pend:
                for row in runner.conn.execute(
                        "SELECT t.dedup_key, t.amount_cents, i.status FROM "
                        "transactions t LEFT JOIN invoices i ON i.id = t.invoice_id "
                        "WHERE t.day = ? AND t.excluded = 0 AND t.adopted = 0 "
                        "AND t.payment_brand IS NOT 'Private Label' "
                        "AND (i.id IS NULL OR i.status != 'emitted')", (d,)):
                    problems.append(f"  lavagem {row['dedup_key']} "
                                    f"R$ {brl(row['amount_cents'])} "
                                    f"({row['status'] or 'sem nota'})")
            if r_pend:
                for row in runner.conn.execute(
                        "SELECT e.dedup_key, e.amount_cents, i.status FROM "
                        "recharge_events e LEFT JOIN invoices i ON i.id = e.invoice_id "
                        "WHERE e.day = ? AND e.excluded = 0 "
                        "AND (i.id IS NULL OR i.status != 'emitted')", (d,)):
                    problems.append(f"  recarga {row['dedup_key']} "
                                    f"R$ {brl(row['amount_cents'])} "
                                    f"({row['status'] or 'sem nota'})")
        if problems:
            print("\npendências (emitir/verificar):")
            print("\n".join(problems))
    elif args.command == "status":
        import platform

        from .admin import portal as portal_mod
        from .admin import pronto as pronto_mod
        from .core import saldo as saldo_mod
        day = args.day or date.today().isoformat()
        print(json.dumps({
            "day": day,
            # "Am I correctly set up?" — the onboarding question, which every
            # other block here answers a different one to. They watch a working
            # deployment for signs it has stopped; a tenant three minutes into
            # their install has nothing running, and reads every one of them as
            # the healthy absence of work (docs/onboarding.md §3).
            "pronto": pronto_mod.checklist(cfg, runner.conn),
            # Which machine is this, and may it emit? (CONTRACT §4.1)
            "machine": {
                "hostname": platform.node(),
                "role": cfg.role,
                "dr_takeover": role_mod.takeover_info(cfg),
            },
            # How long since we could last LOOK at the portals. A clean ledger
            # means nothing if it stopped being filled — see Runner.ingest_health.
            "ingest": runner.ingest_health(),
            "totals": ledger.day_totals(runner.conn, day),
            "pending_emission": len(ledger.pending_emission(runner.conn, day)),
            "invoices": {
                r["status"]: r["n"] for r in runner.conn.execute(
                    "SELECT status, COUNT(*) AS n FROM invoices GROUP BY status")
            },
            # Money whose nota exists but was never authorized. `invoices`
            # above counts the same rows and hid nº 405 for two days as
            # "rejected: 1" — see Runner.undeclared_health.
            "nao_declarado": runner.undeclared_health(),
            # Can a client actually download their nota? The ledger being clean
            # says nothing about that — see Runner.danfse_health.
            "danfse": runner.danfse_health(),
            # Panel requests the daemon could not apply, and ones still waiting
            # (§4.9). `recusadas` is the one that needs a human: the page told
            # the tenant it was registered, and then the drain disagreed with
            # something they typed. A non-zero `pendentes` on a healthy box
            # simply means the cycle has not come round yet; a growing one
            # means the daemon is not running at all.
            "solicitacoes": {
                estado: len(solicitacoes.listar(cfg.data_dir, estado, 500))
                for estado in (solicitacoes.PENDENTES, solicitacoes.RECUSADAS)
            },
            # Which tenants are still a password away from their panel. The
            # fleet operator needs this per deployment, because the tenant who
            # has not enrolled is exactly the one not reading their own banner.
            "login": _login_health(cfg),
            # The one outage whose date is known in advance: when the A1 lapses,
            # emission stops dead at the TLS handshake — see Runner.cert_health.
            "certificado": runner.cert_health(),
            # The disclosed tax rate, and how long since anyone confirmed it.
            # It moves with the Simples bracket and has no failure symptom —
            # a stale one is wrong on every nota that still authorizes fine
            # (§4.4c).
            "aliquota": runner.aliquota_health(),
            # Which DPS layout goes out and when it flips to NT 009. No
            # document is valid under both, so a wrong or missing date rejects
            # every sale with E1235 (§6, two layouts).
            "leiaute": runner.leiaute_health(),
            # Everything else the tenant sets on their own panel, and — the
            # part worth reading — whether any stored field is being ignored
            # because it no longer validates (§4.4d).
            "configuracao": runner.perfil_health(),
            # Whether SEFIN agrees the next número is ours to mint. `ok: false`
            # here means emission is BLOCKED — the one state in which this
            # system deliberately stops declaring money, so it must never be
            # inferable only from a flat sales count (§4.2, core/ancora.py).
            "ancora": runner.ancora_health(),
            # Wallet credit no feed accounts for: recharges the today-only
            # recargas report missed (§4.6c).
            # `nao_declarado` cannot see these — it reports money whose nota
            # failed, not money nothing ever reported. Read `ultima_varredura`
            # too: zero findings from a detector that stopped looking reads
            # exactly like zero from a healthy one.
            "saldo": saldo_mod.health(runner.conn),
            # What the persisted log costs on disk, against its hard ceiling —
            # "bounded" must be checkable, not taken on faith (see logs.py).
            "logs": logs.usage(cfg),
            # The DANFSe PDF cache, against its ceiling — same reason as `logs`:
            # it is unbounded growth in /data unless something checks it.
            "danfse_cache": portal_mod.cache_usage(cfg),
            "wallet_balances": [
                dict(r) for r in runner.conn.execute(
                    "SELECT c.name, w.balance_cents FROM wallet_credits w "
                    "JOIN clients c ON c.id = w.client_id WHERE w.balance_cents > 0")
            ],
        }, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
