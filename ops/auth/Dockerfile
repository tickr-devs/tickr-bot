# tickr-auth on a Linux server: its own image, its own user, none of the bot.
# Build from the repo root: docker build -f ops/auth/Dockerfile -t tickr-auth:<tag> .
# (ops/auth/Dockerfile.dockerignore is the allowlist of this build). It holds only the hashed
# pins of ops/auth/requirements.txt, src/tickr/auth with the two shared modules it
# imports (tickr.api.authlimit, tickr.api.useragent, tickr.localsocket) and config/auth.toml: no broker SDK, no bot code, no secret. The env
# file with the service's secrets is mounted read-only at run time and loaded by the entrypoint;
# the store lives in the volume /app/data-auth ([store] store_dir, relative to /app).
FROM python:3.12-slim-bookworm

# The server builds it with the uid and gid of its tickr-auth account (tickr-infra variable
# auth_uid); never the bot's tickr account, so neither can read the other's files.
ARG TICKR_AUTH_UID=1001
ARG TICKR_AUTH_GID=1001
RUN groupadd --gid "$TICKR_AUTH_GID" tickr-auth \
    && useradd --uid "$TICKR_AUTH_UID" --gid "$TICKR_AUTH_GID" --no-create-home \
       --home-dir /app/data-auth --shell /usr/sbin/nologin tickr-auth

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app/src

WORKDIR /app
COPY ops/auth/requirements.txt ./ops/auth/requirements.txt
RUN pip install --require-hashes --no-deps -r ops/auth/requirements.txt
COPY src/tickr/__init__.py src/tickr/localsocket.py ./src/tickr/
COPY src/tickr/auth ./src/tickr/auth
COPY src/tickr/api/__init__.py src/tickr/api/authlimit.py src/tickr/api/useragent.py ./src/tickr/api/
COPY config/auth.toml ./config/auth.toml
COPY --chmod=0755 ops/docker/entrypoint.sh /usr/local/bin/tickr-entrypoint

# Only the store folder is writable by the service user; code and config stay root-owned.
RUN mkdir -p /app/data-auth && chown tickr-auth:tickr-auth /app/data-auth && chmod 0700 /app/data-auth
VOLUME ["/app/data-auth"]
WORKDIR /app/data-auth
USER tickr-auth

ENTRYPOINT ["/usr/local/bin/tickr-entrypoint"]
CMD ["python", "-m", "tickr.auth", "--config", "/app/config/auth.toml", "serve"]
