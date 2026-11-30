# propwash web app.
#
# The image holds code and one compiled tool. The upstream sources and the index are built
# into the /data volume on first start (a few minutes; see docs/deploy.md), so the image
# stays small, redistributes nothing, and never contains an API key: those arrive as
# environment variables at run time.
#
# Two stages: compilers exist only in the build stage, which produces the virtualenv and
# blackbox_decode (from a pinned commit, see scripts/build-blackbox-decode.sh). The runtime
# stage gets the results, owned by root, and nothing that can build code.
# Base images are pinned by digest; Dependabot (.github/dependabot.yml) proposes updates.

FROM ghcr.io/astral-sh/uv:0.12.13@sha256:b485bd65cc2cf1c9a93b3554012c9c3778cf7b1b5fd3d3096ce9e1226c97e1e6 AS uv

FROM python:3.15-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c AS build

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential ca-certificates git \
    && rm -rf /var/lib/apt/lists/*

COPY scripts/build-blackbox-decode.sh /tmp/
RUN sh /tmp/build-blackbox-decode.sh /usr/local/bin/blackbox_decode

COPY --from=uv /uv /usr/local/bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

# Dependencies in their own layer, so code changes don't reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY README.md LICENSE ./
COPY src ./src
# /app stays root-owned and read-only to the app, so everything is precompiled here.
RUN uv sync --frozen --no-dev \
    && .venv/bin/python -m compileall -q src


FROM python:3.15-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c

# git fetches the sources on first start; tini forwards signals to the setup/server
# process group and reaps what it leaves behind.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git tini \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin propwash \
    && mkdir -p /data \
    && chown propwash:propwash /data

COPY --from=build /usr/local/bin/blackbox_decode /usr/local/bin/blackbox_decode
# Same base image and path as the build stage, so the venv's interpreter links still resolve.
COPY --from=build /app /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PROPWASH_DATA=/data \
    PORT=8000

WORKDIR /app

COPY --chmod=0755 docker/entrypoint.sh /usr/local/bin/propwash-entrypoint

VOLUME ["/data"]
EXPOSE 8000

# During first-start setup the status page answers here too, so the container reads as
# healthy (index_ready: false) rather than as dead.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import os, urllib.request as u; u.urlopen('http://127.0.0.1:%s/api/health' % os.environ.get('PORT', '8000'), timeout=4)"

ENTRYPOINT ["tini", "-g", "--", "/usr/local/bin/propwash-entrypoint"]
