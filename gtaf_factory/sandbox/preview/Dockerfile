# Preview image: renders a target project's pages for the visual UI check (see
# orchestrator/ui_check/preview.py and docs/validation-engine.md, "Visual check") and for the
# before/after screenshots of local copies (orchestrator/local_copies/shots).
#
# Separate from the coding sandbox (ai-factory-sandbox), which stays lean and has no npm and no
# browser. This image has Node.js with npm (to install the project's dependencies through the
# preview proxy, registry only) and Chromium driven by Playwright (to screenshot pages with no
# network at all). It runs under the same runner and hardening as every sandbox container:
# non-root uid, read-only .git, tmpfs home and /tmp, no capabilities, resource limits.
#
# 0.2.0 adds compare.py and Pillow (before/after screenshots) and optional stable-capture fields in
# capture.py; the visual check sends none of them and behaves as in 0.1.0.
#
# Pinned to exact tags. Build: sandbox/preview/build_image.sh
FROM node:22.12.0-bookworm-slim

ARG PLAYWRIGHT_VERSION=1.48.0
ARG PILLOW_VERSION=11.0.0

ENV HOME=/home/sandbox \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_BREAK_SYSTEM_PACKAGES=1 \
    LANG=C.UTF-8 \
    NEXT_TELEMETRY_DISABLED=1 \
    npm_config_update_notifier=false \
    npm_config_fund=false \
    npm_config_audit=false \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-pip git ca-certificates \
    && pip3 install --no-cache-dir "playwright==${PLAYWRIGHT_VERSION}" \
    && python3 -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* /root/.cache

# Untrusted screenshots are decoded here (compare.py), never on the host.
RUN pip3 install --no-cache-dir "pillow==${PILLOW_VERSION}"

# Repository content is untrusted: never run its hooks.
RUN git config --system core.hooksPath /dev/null \
    && git config --system --add safe.directory /workspace

RUN groupadd --gid 10001 sandbox \
    && useradd --uid 10001 --gid 10001 --home-dir /home/sandbox --no-create-home \
       --shell /usr/sbin/nologin sandbox \
    && mkdir -p /home/sandbox /workspace /opt/ai-factory \
    && chown 10001:10001 /home/sandbox /workspace \
    && chmod 0755 /workspace /ms-playwright

COPY --chmod=0644 capture.py /opt/ai-factory/capture.py
COPY --chmod=0644 compare.py /opt/ai-factory/compare.py

# Last, so a version bump re-uses every layer above.
ARG PREVIEW_VERSION=0.2.0
LABEL ai-factory.sandbox.image="true" \
      ai-factory.preview.version="${PREVIEW_VERSION}"

USER 10001:10001
WORKDIR /workspace
CMD ["python3", "/opt/ai-factory/capture.py", "--help"]
