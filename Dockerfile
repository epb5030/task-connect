# syntax=docker/dockerfile:1
#
# task-connect as a container: runs `task-connect watch` on your own server.
#
#   docker build -t task-connect .              # standard image
#   docker build -t task-connect:op --target op .   # with the 1Password CLI
#
# No settings or secrets are baked in: they come from environment variables at run time.
# Base images are pinned by digest; Dependabot keeps the digests current.

FROM docker.io/astral/uv:0.11@sha256:77280f2f771df71f90786c314fe1bbc1e023feac652969bbf139c280babf2eb7 AS uv
FROM docker.io/1password/op:2@sha256:c10e5bcacebcfe076103a1346db6844b40951ddefb6c9c74b0f54ef7c0892a53 AS op-cli

# ---------------------------------------------------------------- build
FROM docker.io/library/python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS build
COPY --from=uv /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src
# Dependencies first (from uv.lock, as in CI), so code changes don't reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY README.md ./
COPY task_connect ./task_connect
RUN uv sync --locked --no-dev --no-editable

# ---------------------------------------------------------------- runtime
FROM docker.io/library/python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS base
RUN groupadd --system --gid 10001 taskconnect \
 && useradd --system --uid 10001 --gid taskconnect --create-home --home-dir /home/taskconnect taskconnect \
 && mkdir /data && chown taskconnect:taskconnect /data
COPY --from=build /app/.venv /app/.venv
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    TASK_CONNECT_HEALTH_FILE=/tmp/task-connect-health.json
USER taskconnect
# /data is reserved for the sync database (issue #4); mount a volume there.
WORKDIR /data
# Healthy while `watch` keeps finishing syncs without errors (see `task-connect health`).
HEALTHCHECK --interval=1m --timeout=10s --start-period=5m --retries=2 \
  CMD ["task-connect", "health"]
ENTRYPOINT ["task-connect"]
CMD ["watch", "--interval", "300"]

# ---------------------------------------------------------------- 1Password variant
# Pass OP_SERVICE_ACCOUNT_TOKEN plus op:// references as environment variables
# (e.g. --env-file .env.op); `op run` resolves them when the container starts.
FROM base AS op
COPY --from=op-cli /usr/local/bin/op /usr/local/bin/op
ENTRYPOINT ["op", "run", "--", "task-connect"]

# ---------------------------------------------------------------- default target
FROM base AS standard
