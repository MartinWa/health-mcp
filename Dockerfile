# syntax=docker/dockerfile:1
ARG PYTHON_IMAGE=python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490

FROM ${UV_IMAGE} AS uv
FROM ${PYTHON_IMAGE} AS python-base

# Apply Debian point-release fixes to the inherited packages before building.
#
# The epoch is here and not in the workflow because this is the one layer whose contents
# depend on the wall clock: trivy's database is fetched fresh on every run, so a patch layer
# reused from the build cache fails the audit - and ships in a release - the day Debian
# publishes a security update. Keying the layer on the week rebuilds it, and only it, at
# least that often. Every build passes the current week; the default is a cold build.
ARG APT_EPOCH=0
RUN echo "debian patch epoch ${APT_EPOCH}" \
    && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

# The working copy is bind mounted over /app, so the venv lives at /opt/venv and
# the project is installed editable: the mounted src/ is what runs. git and
# ripgrep are here because scripts/check.sh and the PII audit tests need them,
# and pyright runs on the system node rather than downloading its own.
FROM python-base AS development

COPY --from=uv /uv /uvx /bin/

RUN apt-get update \
    && apt-get install -y --no-install-recommends bash git nodejs ripgrep tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory /app \
    && useradd --uid 1000 --create-home developer

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    FASTMCP_CHECK_FOR_UPDATES=off \
    FASTMCP_SHOW_SERVER_BANNER=false \
    FASTMCP_ENABLE_RICH_LOGGING=false \
    PATH="/opt/venv/bin:$PATH"

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project
COPY src ./src
RUN uv sync --frozen \
    && chown -R 1000:100 /opt/venv

USER 1000:100
CMD ["python", "-m", "health_mcp.server"]

FROM python-base AS runtime

# The release workflow passes the Git tag, so the image reports exactly what was tagged.
# No default: `.git` is not in the build context, so the image has no repository to read a
# tag from either, and a build given none reports `0.0.0+unknown` rather than a version
# nothing was released under.
ARG HEALTH_MCP_VERSION=

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    HEALTH_MCP_VERSION=${HEALTH_MCP_VERSION} \
    FASTMCP_CHECK_FOR_UPDATES=off \
    FASTMCP_SHOW_SERVER_BANNER=false \
    FASTMCP_ENABLE_RICH_LOGGING=false \
    PATH="/app/.venv/bin:$PATH"

COPY --from=uv /uv /uvx /bin/

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-editable

COPY src ./src
RUN uv sync --frozen --no-dev --no-editable \
    && mkdir -p /app/data/cache \
    && chown -R 1000:100 /app

# The server installs and runs through uv only, so pip and the ensurepip bundled
# wheels are dropped rather than shipped with their vendored dependencies.
RUN /usr/local/bin/python -m pip uninstall --yes pip \
    && /usr/local/bin/python -c "import ensurepip, pathlib, shutil; shutil.rmtree(pathlib.Path(ensurepip.__file__).parent / '_bundled')"

# No secret is baked into the image: HEALTH_MCP_SECRET_KEY and
# HEALTH_MCP_ENCRYPTION_KEYS are supplied per run, and the server refuses to start
# without either. The database lives in /app/data, created above.
USER 1000:100
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"

CMD ["python", "-m", "health_mcp.server"]
