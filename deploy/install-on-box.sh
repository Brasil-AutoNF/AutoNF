#!/bin/sh
# Install/update the WashFiscal add-on from a terminal on the Home Assistant
# box. Run it from the bundle directory (pendrive mount or scp'd folder):
#
#     sh install-on-box.sh
#
# Works from either shell:
#   - HAOS host shell (physical console: type 'login' at the ha> prompt);
#     a pendrive appears under /dev/sd?1 — mount it first:
#         mkdir -p /mnt/usb && mount /dev/sda1 /mnt/usb && cd /mnt/usb/*
#   - Terminal/SSH add-on shell (has /addons and /share mounted directly).
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)

# HAOS host shell: newer Supervisors use apps/, older ones addons/.
ADDONS=""
for d in /mnt/data/supervisor/apps/local /mnt/data/supervisor/addons/local; do
    [ -d "$d" ] && ADDONS="$d" && SHARE=/mnt/data/supervisor/share && break
done
if [ -z "$ADDONS" ] && [ -d /addons ] && [ -d /share ]; then  # SSH add-on shell
    ADDONS=/addons
    SHARE=/share
fi
if [ -z "$ADDONS" ]; then
    echo "Cannot find the local add-ons directory — run this ON the HA box" >&2
    exit 1
fi

# Since 2026-11-29 the packaged portal identity is a placeholder that names
# nobody (CONTRACT §4.7). An existing install whose .env never set its own
# identity was relying on the old defaults, and this deploy would switch its
# client-facing pages to "Razão social não informada". Refuse before touching
# anything; the panel (/configuracao) or the .env fixes it.
if [ -f "$SHARE/washfiscal/.env" ] \
   && ! grep -q '^WASHFISCAL_EMPRESA_NOME=..*' "$SHARE/washfiscal/.env" \
   && [ "${WASHFISCAL_PERMITIR_MARCA_PADRAO:-}" != "1" ]; then
    echo "REFUSED: $SHARE/washfiscal/.env sets no WASHFISCAL_EMPRESA_NOME." >&2
    echo "  This version no longer defaults the portal to any real company." >&2
    echo "  Set the identity first (WASHFISCAL_EMPRESA_* / WHATSAPP /" >&2
    echo "  AVALIACAO_URL / LOGO_PATH), or, if it is set on the panel," >&2
    echo "  rerun with WASHFISCAL_PERMITIR_MARCA_PADRAO=1. Nothing was changed." >&2
    exit 1
fi

echo "==> Add-on files -> $ADDONS/washfiscal"
rm -rf "$ADDONS/washfiscal"
cp -r "$HERE/addons/washfiscal" "$ADDONS/washfiscal"

echo "==> Config files -> $SHARE/washfiscal"
mkdir -p "$SHARE/washfiscal"
# The box's certificate wins, exactly like its .env. This used to be an
# unconditional copy, which was survivable only because `washfiscal-cert` syncs
# the repo copy as it installs. The admin page (CONTRACT 4.9) cannot do that —
# it renews the certificate on the box, from a browser, with no repo in reach —
# so an unconditional copy would silently revert a renewal on the next deploy
# and put the expired file back, with emission stopping days later for no
# visible reason. Re-push the bundle's copy deliberately with `washfiscal-cert`.
#
# Every copy below is chmod 600 immediately. `cp` gives the destination the
# *bundle's* mode (0644 off a dev checkout), so the sidecar copies landed
# world-readable in /share beside the 0600 files they shadow — an A1 private
# key in .pfx.new and, next to it, the WASHFISCAL_PFX_PASSWORD that opens it
# in .env.new. /share is reachable from every add-on that mounts it, and rides
# in the weekly backup. 0600 is not the whole boundary, but a sidecar must
# never be laxer than the file it stands in for.
if [ -f "$SHARE/washfiscal/certificado.pfx" ]; then
    echo "    certificado.pfx already on the box — keeping it (bundle copy saved as .pfx.new)"
    cp "$HERE/share/washfiscal/certificado.pfx" "$SHARE/washfiscal/certificado.pfx.new"
    chmod 600 "$SHARE/washfiscal/certificado.pfx.new"
else
    cp "$HERE/share/washfiscal/certificado.pfx" "$SHARE/washfiscal/certificado.pfx"
    chmod 600 "$SHARE/washfiscal/certificado.pfx"
fi
if [ -f "$SHARE/washfiscal/.env" ]; then
    echo "    .env already exists on the box — keeping it (bundle copy saved as .env.new)"
    cp "$HERE/share/washfiscal/.env" "$SHARE/washfiscal/.env.new"
    chmod 600 "$SHARE/washfiscal/.env.new"
else
    cp "$HERE/share/washfiscal/.env" "$SHARE/washfiscal/.env"
    chmod 600 "$SHARE/washfiscal/.env"
fi
if [ ! -f "$SHARE/washfiscal/washfiscal.db" ]; then
    cp "$HERE/share/washfiscal/washfiscal.db" "$SHARE/washfiscal/washfiscal.db"
fi

# Supervisor CLI noun. `apps` is the current spelling and the only one `ha
# --help` documents; `addons` survives as a registered alias. The same
# migration renamed every container `addon_*` -> `app_*` on 2026-07-30 and
# broke every tool holding the old name in one go, this script's siblings
# included — so ask the CLI rather than assuming either spelling. Trying
# `apps` first also means a Supervisor from before the rename still works,
# which the franchise installs are not all going to share (§ VPS plan).
#
# Probed with `--help`: it exists for any valid noun and exits non-zero for an
# invalid one (verified on the box). `info` would conflate an unknown noun with
# an add-on that simply is not installed yet — which is the first-install path
# below — and `list` is undocumented.
HA=""
for noun in apps addons; do
    if ha "$noun" --help >/dev/null 2>&1; then
        HA="$noun"
        break
    fi
done
if [ -z "$HA" ]; then
    echo "The Supervisor CLI answers to neither 'ha apps' nor 'ha addons'." >&2
    echo "Run 'ha --help' on the box and teach this script the new noun." >&2
    exit 1
fi

echo "==> Registering local add-on with the Supervisor (ha $HA)"
ha "$HA" reload

if ha "$HA" info local_washfiscal >/dev/null 2>&1; then
    echo "==> Already installed; rebuilding image (takes a few minutes)"
    ha "$HA" rebuild local_washfiscal
    ha "$HA" restart local_washfiscal
else
    echo "==> Installing (first image build takes a few minutes)"
    ha "$HA" install local_washfiscal
    ha "$HA" start local_washfiscal
fi

echo
echo "Done. Follow the logs with:  ha $HA logs local_washfiscal"
echo "REMINDER: keep the dev-machine daemon service stopped —"
echo "two daemons would emit duplicate invoices."
