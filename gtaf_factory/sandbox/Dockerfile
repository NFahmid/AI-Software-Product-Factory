# Sandbox image for running untrusted commands (see docs/architecture.md, Docker sandbox).
#
# Pinned to an exact tag, never "latest". For full reproducibility pin the digests:
#   docker buildx imagetools inspect python:3.12.13-slim-bookworm
#   FROM python:3.12.13-slim-bookworm@sha256:<digest>
# Stage 1 only fetches the OpenCode binary (the npm package ships a self-contained
# executable per platform). The same stage supplies the `node` binary (no npm, no registry access
# in the sandbox) so repositories can run `node --test`; the runtime image carries no npm.
FROM node:22-slim AS opencode

ARG OPENCODE_VERSION=1.19.0
RUN npm install --global --no-audit --no-fund "opencode-ai@${OPENCODE_VERSION}"     && binary="$(find /usr/local/lib/node_modules/opencode-ai/node_modules          -path '*/opencode-linux-*/bin/opencode' ! -path '*musl*' ! -path '*baseline*' | head -n 1)"     && test -n "${binary}"     && cp "${binary}" /opencode     && /opencode --version

FROM python:3.12.13-slim-bookworm

ARG SANDBOX_VERSION=0.6.0
ARG PYTEST_VERSION=8.3.5
ARG RUFF_VERSION=0.16.8
ARG MYPY_VERSION=2.3.1

LABEL ai-factory.sandbox.image="true" \
      ai-factory.sandbox.version="${SANDBOX_VERSION}"

ENV HOME=/home/sandbox \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    LANG=C.UTF-8 \
    OPENCODE_DISABLE_AUTOUPDATE=true

# ripgrep: OpenCode's search tool downloads it on first use otherwise, which the
# restricted network (and the noexec tmpfs home) would block.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates ripgrep \
    && rm -rf /var/lib/apt/lists/*

# Pre-installed so validation can run with --network none.
RUN pip install --no-cache-dir "pytest==${PYTEST_VERSION}" "ruff==${RUFF_VERSION}" "mypy==${MYPY_VERSION}"

# Repository content is untrusted: never run its hooks; the workspace is owned by
# whatever uid the runner chooses, so mark it safe system-wide.
RUN git config --system core.hooksPath /dev/null \
    && git config --system --add safe.directory /workspace

# Unprivileged default user. The runner overrides the uid with --user and mounts
# tmpfs over /home/sandbox and /tmp, so the image must not depend on either.
RUN groupadd --gid 10001 sandbox \
    && useradd --uid 10001 --gid 10001 --home-dir /home/sandbox --no-create-home \
       --shell /usr/sbin/nologin sandbox \
    && mkdir -p /home/sandbox /workspace \
    && chown 10001:10001 /home/sandbox /workspace \
    && chmod 0755 /workspace

# The coding agent. It runs only through the sandbox runner (no secrets baked in; the
# model API key is passed at run time through the container environment).
COPY --from=opencode --chmod=0755 /opencode /usr/local/bin/opencode
# Node.js runtime only, for `node --test` and `node --check` on JavaScript repositories.
COPY --from=opencode --chmod=0755 /usr/local/bin/node /usr/local/bin/node

# A project's packages (pip for Python, npm for Node) are cached in one Docker volume the runner
# mounts at /cache/packages: writable for the install step (through the install proxy), read-only
# for everything else. Every run and every repository reuses what was already downloaded, instead
# of fetching hundreds of megabytes again on every engineering iteration. pip and npm keep separate
# sub-folders in it (http and wheels; _cacache). The folder is owned by the sandbox user so a new
# volume starts writable for the install run.
LABEL ai-factory.sandbox.cache="packages:/cache/packages:PIP_CACHE_DIR+NPM_CONFIG_CACHE"
RUN mkdir -p /cache/packages && chown 10001:10001 /cache/packages

USER 10001:10001
WORKDIR /workspace
CMD ["sh", "-c", "echo 'ai-factory sandbox: pass a command'"]
