# syntax=docker/dockerfile:1
#
# Shelf2Server container image.
#   docker build -t shelf2server .
#   docker build -t shelf2server:tools --build-arg WITH_TOOLS=1 .   # + ffmpeg, mkvtoolnix
#
# Runs as uid/gid 1000 and works with a read-only root filesystem: only /data
# (persistent state) and /tmp (scratch, mount a tmpfs) need to be writable.

ARG PYTHON_IMAGE=python:3.12-slim

# ---------------------------------------------------------------- build a wheel
FROM ${PYTHON_IMAGE} AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml README.md ./
COPY shelf2server ./shelf2server
RUN pip wheel --no-deps --wheel-dir /wheels .

# ---------------------------------------------------------------- runtime image
FROM ${PYTHON_IMAGE}

# Set WITH_TOOLS=1 to bundle FFmpeg (audio normalisation, subtitles) and MKVToolNix.
ARG WITH_TOOLS=0
ARG VERSION=dev
ARG REVISION=unknown

LABEL org.opencontainers.image.title="Shelf2Server" \
      org.opencontainers.image.description="Scan DVD barcodes and get Jellyfin-ready metadata, folders and NFO files." \
      org.opencontainers.image.source="https://github.com/Jafhke01345/Shelf2Server" \
      org.opencontainers.image.url="https://github.com/Jafhke01345/Shelf2Server" \
      org.opencontainers.image.documentation="https://github.com/Jafhke01345/Shelf2Server#readme" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${REVISION}" \
      org.opencontainers.image.base.name="docker.io/library/python:3.12-slim"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    TMPDIR=/tmp \
    UPC_DATA_DIR=/data \
    UPC_HOST=0.0.0.0 \
    UPC_PORT=8000

# Debian security updates arrive via the base image; pinning apt versions would break rebuilds.
# hadolint ignore=DL3008
RUN if [ "$WITH_TOOLS" = "1" ]; then \
        apt-get update \
     && apt-get install -y --no-install-recommends ffmpeg mkvtoolnix \
     && rm -rf /var/lib/apt/lists/*; \
    fi \
 && groupadd --system --gid 1000 upc \
 && useradd --system --uid 1000 --gid 1000 --no-create-home --home-dir /tmp --shell /usr/sbin/nologin upc \
 && mkdir -p /data \
 && chown 1000:1000 /data \
 && chmod 0750 /data

# Bytecode is compiled at install time, so nothing needs to be written under site-packages at runtime.
# Installs the wheel built above from a local directory (no index), so there is nothing to pin.
# hadolint ignore=DL3013
RUN --mount=type=bind,from=build,source=/wheels,target=/wheels \
    pip install --no-index --find-links=/wheels shelf2server

WORKDIR /data
USER 1000:1000
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os,urllib.request as u;u.urlopen('http://127.0.0.1:%s/api/health' % os.environ.get('UPC_PORT','8000'), timeout=4)"]

# Listening on the network requires a password: set UPC_PASSWORD (or pass --no-auth on a trusted LAN).
CMD ["python", "-m", "shelf2server"]
