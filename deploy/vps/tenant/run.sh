#!/usr/bin/env bash
# WashFiscal tenant launcher (VPS shape): client portal +
# audit view + daemon in one container, each supervised here.
#
# Sibling of deploy/addon/washfiscal/run.sh, which is the Home Assistant shape.
# Three differences, all forced by the fleet topology (docs/vps-traefik.md §6):
#
#   1. Processes bind 0.0.0.0, because Traefik is a DIFFERENT container and
#      reaches them across the Docker network. On the box cloudflared sits in
#      this same container, so loopback was right there and is wrong here.
#   2. No cloudflared, and a token in .env is an ERROR rather than the absence
#      of one being a warning — see below.
#   3. The daemon waits for a usable certificate instead of crash-looping
#      without one.
#
# Keep the two launchers in step: a fix to one is usually a fix to both.
set -u

ENV_FILE=${WASHFISCAL_ENV_FILE:-/config/.env}

if [ ! -f "$ENV_FILE" ]; then
    echo "FATAL: $ENV_FILE not found — mount this tenant's .env read-only at /config/.env" >&2
    exit 1
fi

# WASHFISCAL_DATA_DIR and WASHFISCAL_PFX_PATH are set in the Dockerfile, not
# here, so that `docker exec` inherits them too. /data is the one writable
# per-tenant location, which is what makes the /certificado admin page able to
# install a renewal (§4.9); /config is mounted read-only on purpose — it holds
# EMIT_SINCE, and no web form may reach that file.

envval() { sed -n "s/^$1=//p" "$ENV_FILE" | head -n1 | tr -d '"' | sed 's/[[:space:]]*#.*//'; }

# Checked BEFORE anything starts, so a misconfigured tenant fails at once
# instead of half-serving. This is the third case docs/vps-traefik.md §6 asked
# for. On the box, a missing token is a real problem worth warning about. Here
# the connector is the fleet's, one per VPS, so a missing token is CORRECT and
# silence is the right response — a warning nobody should act on teaches
# operators to ignore warnings. A token that IS set is the actual mistake: it
# would open a second tunnel for the same hostnames, and the two would fight
# over which one Cloudflare routes to.
if [ -n "$(envval WASHFISCAL_CLOUDFLARED_TOKEN)" ]; then
    echo "FATAL: WASHFISCAL_CLOUDFLARED_TOKEN is set in $ENV_FILE, but this image" \
         "runs no connector — the fleet has one cloudflared, in the ingress compose." \
         "A second tunnel would compete for the same hostnames. Remove the line." >&2
    exit 1
fi

supervise() {
    local name=$1; shift
    while true; do
        "$@"
        echo "[$name] exited ($?); restarting in 15s" >&2
        sleep 15
    done
}

# Can the A1 be opened with the password in this tenant's .env? Asked with the
# app's own loader rather than `test -f`, because the failure that matters is
# not a missing file — it is a file whose password does not match, which looks
# identical from the outside and is exactly what Runner dies of.
cert_ready() {
    python - <<'PY' >/dev/null 2>&1
import sys
try:
    from washfiscal.config import Config
    from washfiscal.fiscal.certificate import load_pfx
    cfg = Config.from_env()
    load_pfx(cfg.pfx_path, cfg.pfx_password)
except Exception:
    sys.exit(1)
PY
}

# The daemon is the only process here that needs the certificate — it signs the
# DPS and opens the mTLS connection with it. The HTTP surfaces do not, so they
# come up either way and the operator gets a working /certificado page to
# provision through.
#
# Without this gate a tenant with no certificate is a 15-second crash loop
# forever (Runner loads the .pfx in __init__), which fills the log with
# tracebacks and looks like a broken build rather than an unfinished setup.
# With it, uploading the .pfx through the admin page starts emission on its own
# within the poll interval — no second visit to this host.
supervise_daemon() {
    local told=0
    while true; do
        if cert_ready; then
            told=0
            python -m washfiscal daemon
            echo "[daemon] exited ($?); restarting in 15s" >&2
            sleep 15
        else
            if [ "$told" = 0 ]; then
                echo "NOT PROVISIONED: no usable A1 certificate at $WASHFISCAL_PFX_PATH." \
                     "The portal and the operator login are up; emission is NOT running." \
                     "Install the .pfx on the /certificado page and the daemon starts by itself." >&2
                told=1
            fi
            sleep 30
        fi
    done
}

# The Stone Pix webhook receiver was supervised here until 2026-08-14. The
# whole Pix half is gone (§4.6): the feed had been 403-ing since 13/08 on a deny
# inside Stone's own IAM policy, it was the one whose broken key mapping caused
# the 2026-07-28 double-declaration, and it existed to feed a recharge fallback
# that is also gone. Removing it takes a publicly-reachable HTTP receiver and a
# shared secret out of every deployment.

supervise portal python -m washfiscal portal-serve --host 0.0.0.0 --port 8392 &

# The operator audit view. It refuses to start without a password, so this loop
# would spin every 15s; start it only once one is set. That check is here rather
# than in the app because a laundromat with no admin login should still emit
# invoices.
#
# Only the PASSWORD is tested here. The second factor is optional in
# homologação — enrolling an authenticator is the hardest step of onboarding
# and it used to come first, on a deployment holding nothing — and it is
# REQUIRED in produção, where `audit-serve` refuses on its own
# (auth.exige_segundo_fator). Refusing there is the app's call, not this
# script's, because only the app knows the ambiente; the note below is so the
# operator sees the reason without reading a restart storm.
if [ -n "$(envval WASHFISCAL_ADMIN_PASSWORD_HASH)" ]; then
    if [ -z "$(envval WASHFISCAL_ADMIN_TOTP_SECRET)" ]; then
        echo "NOTE: operator login has NO second factor. Fine in homologação;" \
             "in produção audit-serve will refuse to start (the daemon keeps" \
             "emitting). Enrol it with: washfiscal admin-senha" >&2
    fi
fi
# Started unconditionally since 2026-08-18. It used to be gated on the password
# line being present, which was correct while the only way to get a login was a
# shell on this host — and became the bug that made `/inscrever` unreachable on
# exactly the deployment that needs it: with no login the process never started,
# so the tenant's enrolment page 502'd and read as a broken deploy.
#
# It is not a loosening. `audit-serve` decides for itself what to serve: with a
# login it serves the panel behind it, with none it serves `/inscrever` and
# answers 503 to everything else, and the bootstrap token it prints below gates
# even that. The ledger is not reachable in either state without credentials.
#
# The env line stays the source of truth for a deployment provisioned over SSH;
# the marker `/inscrever` writes is the source for one the tenant set up itself
# (auth.Credentials.load).
supervise audit python -m washfiscal audit-serve --host 0.0.0.0 --port 8393 &

supervise_daemon &

wait
