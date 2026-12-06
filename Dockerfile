# archbot service image: the orchestrator (webhooks, queue, engine, API) and
# the built dashboard. Agent and verify runs happen in the SEPARATE sandbox
# image (deploy/Dockerfile.sandbox), started as sibling containers through
# the host's Docker socket.
#
# REGISTRY: mirror prefix for the base images (e.g. registry.example.com/mirror/);
# empty = public registries. UV_IMAGE: the uv image (mirror path differs).
ARG REGISTRY=
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.0

FROM ${REGISTRY}node:20 AS ui
WORKDIR /ui
COPY ui/package.json ui/package-lock.json ./
RUN npm ci --no-audit --no-fund --loglevel=error
COPY ui/ ./
RUN npm run build

FROM ${UV_IMAGE} AS uv

FROM ${REGISTRY}debian:12-slim
ARG TARGETARCH
ARG DOCKER_CLI_VERSION=27.3.1

# git + gh for the host-side version control the orchestrator owns; python3
# for the service; the static Docker CLI to start sandbox containers on the
# host daemon (the socket is mounted at run time — no daemon in here).
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git gh python3 python3-venv fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/* \
    && arch="$([ "$TARGETARCH" = "arm64" ] && echo aarch64 || echo x86_64)" \
    && curl -fsSL "https://download.docker.com/linux/static/stable/${arch}/docker-${DOCKER_CLI_VERSION}.tgz" \
       | tar -xz -C /usr/local/bin --strip-components=1 docker/docker \
    && docker --version
COPY --from=uv /uv /usr/local/bin/uv

WORKDIR /opt/archbot
# The dependencies exactly as uv.lock pins them (hashes checked), then the
# package itself without resolving anything: a library release never changes
# the image unnoticed. Update deliberately with `uv lock --upgrade`.
COPY pyproject.toml uv.lock README.md ./
COPY archbot ./archbot
RUN uv venv /opt/venv -p /usr/bin/python3 \
    && uv export --frozen --no-dev --no-emit-project -q -o /tmp/requirements.txt \
    && uv pip install --python /opt/venv/bin/python --no-cache --require-hashes -r /tmp/requirements.txt \
    && uv pip install --python /opt/venv/bin/python --no-cache --no-deps . \
    && rm -rf /root/.cache /tmp/requirements.txt
# The Compose file (deploy/compose/) travels with the image, so it can be copied out of it.
COPY deploy /app/deploy
COPY --from=ui /ui/out ./ui

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ARCHBOT_UI_DIR=/opt/archbot/ui

EXPOSE 8787
CMD ["python", "-m", "archbot.cli", "serve"]
