# WashFiscal add-on

Runs the full Phase 2 stack in one Supervisor-managed container:

- `washfiscal daemon` — VendPago ingestion, NFS-e emission, daily Stone reconciliation
- `washfiscal portal-serve` — client invoice portal (CPF/CNPJ → 7-day NFS-e
  history + DANFSe PDFs) on 127.0.0.1:8392
- `cloudflared` — our own tunnel publishing the portal as
  nfse.example.com.br (requires `WASHFISCAL_CLOUDFLARED_TOKEN` in
  `.env`; independent of the IT-managed cloudflared add-on, which must never
  be touched). The api.example.com.br hostname fronted the Stone Pix
  webhook and is dead since 2026-08-14 — the tunnel route and the Stone-side
  registration can both be deleted.

## Files it expects in `/share/washfiscal/` (placed by `install-on-box.sh`)

| File | Purpose |
|---|---|
| `.env` | All `WASHFISCAL_*` settings, including `WASHFISCAL_CLOUDFLARED_TOKEN` |
| `certificado.pfx` | A1 certificate for DPS signing |
| `washfiscal.db` | Optional one-time seed: copied to `/data` on first start so invoice numbering continues |

The live database lives in `/data` (persists across updates, included in
Home Assistant backups). The seed copy in `/share` is only read when
`/data/washfiscal.db` does not exist yet.

## Install (terminal only — no web UI needed)

On the dev machine: `deploy/make-addon-bundle.sh /path/to/pendrive` (or scp
`deploy/dist/` to the box). **First make sure the dev-machine services are
stopped** — two daemons would emit duplicate invoices:

```
systemctl --user disable --now washfiscal-daemon.service
```

On the box, from the physical console (type `login` at the `ha >` prompt to
get a root shell) or an SSH-add-on shell:

```
mkdir -p /mnt/usb && mount /dev/sda1 /mnt/usb     # console/pendrive only
cd /mnt/usb/washfiscal-phase2
sh install-on-box.sh
```

The script copies the files, registers the local add-on, builds the image
(first time takes a few minutes) and starts it. `boot: auto` makes it start
on every boot, and the container restarts its own processes if one crashes.

Useful `ha` commands afterwards:

```
ha addons logs local_washfiscal        # follow the daemon/portal/tunnel logs
ha addons restart local_washfiscal     # e.g. after editing .env
ha addons info local_washfiscal
```

## Persistent SSH (fixes the reset-keys problem)

The bundle contains an `authorized_keys` file. Put it in the root of a FAT32
pendrive whose partition is **labeled `CONFIG`**, plug it into the box and run
`ha os import` (or reboot). This enables root SSH on **port 22222**, managed
by HAOS itself — the Supervisor never resets it:

```
ssh -p 22222 root@<box address>
```

## Switching to produção later

Edit `WASHFISCAL_AMBIENTE=producao` in `/share/washfiscal/.env`, then
`ha addons restart local_washfiscal`.
