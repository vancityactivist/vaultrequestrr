FROM python:3.13-slim

LABEL org.opencontainers.image.source="https://github.com/vancityactivist/vaultrequestrr" \
      org.opencontainers.image.description="Discord bot that requests media via Seerr with self-service Plex account linking" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app

COPY requirements.txt .
# Hash-locked: every package version and file is pinned (see requirements.in).
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

COPY vaultrequestrr ./vaultrequestrr

# Persisted SQLite link store lives here; mount a volume to keep it.
ENV DATABASE_PATH=/data/vaultrequestrr.sqlite3
VOLUME ["/data"]

# Admin dashboard (only active when WEB_PASSWORD is set).
EXPOSE 5056

CMD ["python", "-m", "vaultrequestrr"]
