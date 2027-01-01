# Subsonic ListenBrainz adapter image.
#
# Configuration lookup uses /data/config.toml by default; mount /data to persist both
# config.toml and slb.sqlite3 (state_dir = "data" resolves inside /data via /app/data).
#
# Default: with no command, `slb` runs serve (HTTP ingress emulating ListenBrainz/Maloja).
# Pass doctor, run, sync, report, etc. to override.
#
# Examples:
#   podman build -t giof71/subsonic-listenbrainz-adapter:latest .
#   podman run --rm -p 9078:9078 -v ./data:/data:Z \
#     -v ./config.toml:/data/config.toml:ro,Z \
#     giof71/subsonic-listenbrainz-adapter:latest
#
# Common environment variables are documented in README.md and .env.example.

FROM python:3.12-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

WORKDIR /build

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install .


FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    PATH="/opt/venv/bin:$PATH" \
    STATE_DIR=/data

RUN groupadd --gid 10001 slb \
    && useradd --uid 10001 --gid 10001 --create-home slb \
    && mkdir -p /app /data \
    && ln -s /data /app/data \
    && chown 10001:10001 /data

COPY --from=builder /opt/venv /opt/venv

WORKDIR /app
USER 10001:10001
VOLUME ["/data"]
EXPOSE 9078

ENTRYPOINT ["slb"]
