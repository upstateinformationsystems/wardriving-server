# syntax=docker/dockerfile:1
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Container image for the wardriving server. Runs the same process as the
# systemd path: `python -m wardriving`. Config is entirely via WARD_* env vars
# (see docs/DEPLOYMENT.md). Defaults to SIM ingest so it starts with no radio.
FROM python:3.11-slim

LABEL org.opencontainers.image.title="wardriving" \
      org.opencontainers.image.description="Self-hosted Meshtastic wardriving / coverage server" \
      org.opencontainers.image.licenses="GPL-3.0-or-later"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH= \
    WARD_INGEST_MODE=sim \
    WARD_INGEST_PORT=/dev/ttyUSB0 \
    WARD_PORT=8000 \
    WARD_WS_PORT=8001 \
    WARD_DB=/data/wardriving.db

WORKDIR /app

# deps first for layer cache; pinned lock for reproducibility
COPY requirements.lock requirements.txt ./
RUN pip install --no-cache-dir -r requirements.lock

# application package (includes wardriving/static/ served to the PWA client)
COPY wardriving ./wardriving
# backup.py: volume-aware SQLite snapshot (docker run … python /app/backup.py
# --db /data/wardriving.db --dest /backup). Stdlib-only; no server deps.
COPY backup.py ./backup.py

# run unprivileged; /data holds the SQLite DB + WAL
RUN useradd --create-home --uid 10001 ward && mkdir -p /data && chown ward:ward /data
USER ward

EXPOSE 8000 8001
VOLUME ["/data"]

# stdlib health probe (slim image has no curl)
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status==200 else 1)"

ENTRYPOINT ["python", "-m", "wardriving"]
