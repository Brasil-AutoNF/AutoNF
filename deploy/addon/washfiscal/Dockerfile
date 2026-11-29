# Hardcoded base (not the BUILD_FROM convention): this box's Supervisor
# ignores build.yaml and would substitute its Alpine base, which lacks
# apt-get and Python. Docker resolves the right arch at pull time.
FROM python:3.13-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    TZ=America/Sao_Paulo

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl tzdata \
 && rm -rf /var/lib/apt/lists/*

# cloudflared — our own tunnel for the client portal
# (independent of the IT-managed cloudflared add-on on this box). The
# Supervisor builds this image on the box, so dpkg --print-architecture
# picks the right binary (amd64/arm64).
#
# Pinned with checksums, not `latest`: a cached build layer could keep an old
# binary while looking current, and this one must be >= 2026.10.2 (Cloudflare's
# eMudhra/emSign advisory, 2026-10-20). Checksums are from the release notes.
ARG CLOUDFLARED_VERSION=2026.10.5
RUN arch="$(dpkg --print-architecture)" \
 && case "$arch" in \
      amd64) sum=e1bc0cf084fd9e590554fe769a86b1db46701c3f847a43d902f7b974a4e16298 ;; \
      arm64) sum=72e0d05a67e09da87cf495e409a28c3cc5994dd23fc66a982eebea6a55923b7d ;; \
      *) echo "no cloudflared checksum for $arch" >&2; exit 1 ;; \
    esac \
 && curl -fsSL -o /usr/local/bin/cloudflared \
    "https://github.com/cloudflare/cloudflared/releases/download/${CLOUDFLARED_VERSION}/cloudflared-linux-${arch}" \
 && echo "$sum  /usr/local/bin/cloudflared" | sha256sum -c - \
 && chmod +x /usr/local/bin/cloudflared

WORKDIR /app
COPY app/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/washfiscal ./washfiscal
COPY run.sh /run.sh
# The app loads PROJECT_ROOT/.env; point it at the Samba-reachable copy.
RUN chmod +x /run.sh && ln -s /share/washfiscal/.env /app/.env

CMD ["/run.sh"]
