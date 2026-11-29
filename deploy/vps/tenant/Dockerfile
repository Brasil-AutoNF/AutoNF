# One laundromat, one container. Built once, run once per tenant.
#
# Build context is the REPO ROOT, not this directory:
#
#   docker compose -f deploy/vps/tenant/docker-compose.yml build
#
# so the app source is copied straight out of the working tree. The add-on
# takes the opposite route — make-addon-bundle.sh assembles a folder the HA
# Supervisor then builds on the box — because there the build happens on a
# machine that does not have the repo. Here it does.
#
# Differences from deploy/addon/washfiscal/Dockerfile, all deliberate:
#
#   - No cloudflared. The fleet runs ONE connector, in the ingress compose
#     (docs/vps-traefik.md §1). A second one per tenant would be a second
#     tunnel competing for the same hostnames.
#   - .env comes from /config, not /share. There is no Samba share on a VPS,
#     and /config is mounted read-only per tenant.
#   - Runs as a non-root user. On the box the Supervisor owns that decision;
#     here the host also holds every OTHER tenant's certificate and database,
#     so a process that never needs root must not have it (§5.1).

FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    TZ=America/Sao_Paulo

# Image-level rather than exported by run.sh, so `docker exec <c> python -m
# washfiscal status` works: the health-check runbook is a documented procedure
# and must not depend on which process is asking. Baked in rather than left to
# the tenant .env because /data is the only writable per-tenant location, and
# pointing either of these elsewhere has no good outcome.
ENV WASHFISCAL_DATA_DIR=/data \
    WASHFISCAL_PFX_PATH=/data/certificado.pfx

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*

# Fixed uid/gid: the tenant's /data is a named volume, and Docker seeds a
# fresh volume with the ownership of the image directory it shadows. Creating
# and chowning /data HERE is what makes the volume land writable — do it in
# run.sh instead and the container would need root to fix its own volume.
RUN groupadd --gid 10001 washfiscal \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin washfiscal

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY washfiscal ./washfiscal
COPY deploy/vps/tenant/run.sh /run.sh

# config.py resolves PROJECT_ROOT as the package's parent — /app — and reads
# PROJECT_ROOT/.env. The symlink is how a read-only /config mount satisfies
# that without the app learning a VPS-specific path.
RUN chmod +x /run.sh \
 && ln -s /config/.env /app/.env \
 && mkdir -p /data \
 && chown -R washfiscal:washfiscal /data /app

USER washfiscal

CMD ["/run.sh"]
