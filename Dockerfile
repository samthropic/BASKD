# Multi-stage build following the uv Docker guide: dependencies are installed from the lockfile
# in a builder image, and only the resulting virtualenv is copied into a slim runtime image.
#
#   docker build -t baskd .
#   docker run --rm -p 8000:8000 -e BASKD_PROVIDER=memory baskd
#   docker run --rm -p 8000:8000 --env-file .env -v "$PWD/secrets:/run/secrets/baskd:ro" \
#       -e BASKD_GOOGLE_CREDENTIALS_FILE=/run/secrets/baskd/service-account.json baskd

FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0

WORKDIR /app

# calendar-contract (the package Teams 2, 5 and 7 share) is a git dependency, and uv needs
# the git command to fetch it. Only the builder installs git; the runtime image stays without it.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

# Dependencies first (cached unless pyproject.toml / uv.lock change) ...
# The prepd client (clients/prepd) is a member of the uv workspace, so uv reads its
# pyproject.toml to check the lockfile. It is a development dependency: `--no-dev` leaves it,
# and its sources, out of the image.
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=clients/prepd/pyproject.toml,target=clients/prepd/pyproject.toml \
    uv sync --locked --no-install-project --no-dev

# ... then the project itself, installed as a regular (non-editable) package.
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY clients/prepd/pyproject.toml ./clients/prepd/pyproject.toml
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-editable


FROM python:3.12-slim-bookworm AS runtime

RUN groupadd --system app && useradd --system --gid app --create-home app

WORKDIR /app
COPY --from=builder --chown=app:app /app/.venv /app/.venv

# The commit this image was built from; logs and traces report it as part of the release.
# deploy.yml passes it; a local build says "unknown".
ARG BASKD_COMMIT=unknown

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PORT=8000 \
    BASKD_COMMIT=$BASKD_COMMIT

USER app
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
    CMD python -c "import sys, urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:' + __import__('os').environ.get('PORT', '8000') + '/health', timeout=2).status == 200 else 1)"

# Shell form so platforms that inject $PORT (Cloud Run, Render, ...) are honoured. No access
# log: the app writes one structured line per request (api/request_log.py).
CMD ["sh", "-c", "exec uvicorn baskd.app:create_app --factory --host 0.0.0.0 --port ${PORT:-8000} --no-access-log"]
