# Tools and locked dependencies for the built-in agent-lab validation profile.
# Project code is not included. It is mounted read-only for each check.
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.12-slim
COPY --from=uv /uv /usr/local/bin/uv
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never
WORKDIR /build
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-install-project --no-cache
# Checks have no network, a read-only filesystem and only /tmp to write to.
ENV UV_NO_SYNC=1 UV_OFFLINE=1 UV_CACHE_DIR=/tmp/uv-cache HOME=/tmp \
    PATH=/opt/venv/bin:/usr/local/bin:/usr/bin:/bin \
    PYTHONPATH=/project/src PYTHONDONTWRITEBYTECODE=1 RUFF_NO_CACHE=true
WORKDIR /project
