# GeoDjango's native libraries for `task test:docker`; the same packages CI installs.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends binutils gdal-bin libgeos-dev libproj-dev \
    && rm -rf /var/lib/apt/lists/*
