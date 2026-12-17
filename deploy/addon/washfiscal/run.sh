#!/usr/bin/env bash
# WashFiscal add-on launcher: client portal + cloudflared
# tunnel + daemon in one container. Each process is supervised here (restarted on exit), so the
# add-on needs no Supervisor watchdog toggle — boot:auto alone keeps it alive.
set -u

ENV_FILE=/share/washfiscal/.env

if [ ! -f "$ENV_FILE" ]; then
    echo "FATAL: $ENV_FILE not found — copy your .env to /share/washfiscal" >&2
    exit 1
fi

# Seed the database on first run so DPS numbering continues from the dev
# machine. /data persists across add-on updates and is in HA backups.
if [ ! -f /data/washfiscal.db ] && [ -f /share/washfiscal/washfiscal.db ]; then
    echo "Seeding database from /share/washfiscal/washfiscal.db"
    cp /share/washfiscal/washfiscal.db /data/washfiscal.db
fi

export WASHFISCAL_DATA_DIR=/data
export WASHFISCAL_PFX_PATH=/share/washfiscal/certificado.pfx

# The app reads .env itself; only cloudflared's token must be extracted here.
envval() { sed -n "s/^$1=//p" "$ENV_FILE" | head -n1 | tr -d '"' | sed 's/[[:space:]]*#.*//'; }

supervise() {
    local name=$1; shift
    while true; do
        "$@"
        echo "[$name] exited ($?); restarting in 15s" >&2
        sleep 15
    done
}

# The Stone Pix webhook receiver was supervised here until 2026-08-14. The
# whole Pix half is gone (§4.6): the feed had been 403-ing since 13/08 on a deny
# inside Stone's own IAM policy, it was the one whose broken key mapping caused
# the 2026-07-28 double-declaration, and it existed to feed a recharge fallback
# that is also gone. Removing it takes a publicly-reachable HTTP receiver and a
# shared secret out of every deployment.

supervise portal python -m washfiscal portal-serve --host 127.0.0.1 --port 8392 &

# The operator audit view. It refuses to start without a password, so this loop
# would spin every 15s; start it only once one is set. That check is here rather
# than in the app because a laundromat with no admin login should still emit
# invoices.
#
# Only the PASSWORD is tested here. The second factor is optional in
# homologação and REQUIRED in produção, where `audit-serve` refuses on its own
# (auth.exige_segundo_fator) — the ambiente is the app's to know, not this
# script's. This box runs produção, so in practice both are needed here; the
# note exists for the homologação case and to keep the two run.sh identical in
# reasoning.
if [ -n "$(envval WASHFISCAL_ADMIN_PASSWORD_HASH)" ]; then
    if [ -z "$(envval WASHFISCAL_ADMIN_TOTP_SECRET)" ]; then
        echo "NOTE: operator login has NO second factor. Fine in homologação;" \
             "in produção audit-serve will refuse to start (the daemon keeps" \
             "emitting). Enrol it with: washfiscal admin-senha" >&2
    fi
fi
# Started unconditionally since 2026-08-18, in step with the tenant launcher.
# `audit-serve` decides for itself what to serve: the panel behind the login
# when there is one, and `/inscrever` plus 503s when there is not. Gating it
# here made first-run enrolment unreachable on the deployments that need it.
#
# Nothing changes on THIS box, which has had a login since day one — but the
# two launchers are kept identical in reasoning, and a box that ever lost its
# .env should offer enrolment on loopback rather than serve nothing at all.
supervise audit python -m washfiscal audit-serve --host 127.0.0.1 --port 8393 &

# Owner audit over MCP (§4.9b): read-only, masked, bearer token. Started
# unconditionally for audit-serve's reason: without WASHFISCAL_MCP_TOKEN_SHA256
# it answers 503 to everything, and it is only public once a tunnel route
# points a hostname at 127.0.0.1:8394.
supervise mcp python -m washfiscal mcp-serve --host 127.0.0.1 --port 8394 &

CLOUDFLARED_TOKEN="$(envval WASHFISCAL_CLOUDFLARED_TOKEN)"
if [ -n "$CLOUDFLARED_TOKEN" ]; then
    # --protocol http2: the laundromat's network drops outbound UDP/7844, so
    # the default QUIC transport dies a few hours in (connections time out and
    # never recover). HTTP/2 rides TCP/443, which the site does allow.
    supervise cloudflared cloudflared tunnel --no-autoupdate --protocol http2 run \
        --token "$CLOUDFLARED_TOKEN" &
else
    echo "WARNING: WASHFISCAL_CLOUDFLARED_TOKEN missing from .env;" \
         "the client portal will not be publicly reachable" >&2
fi

supervise daemon python -m washfiscal daemon &

wait
