# Preview gateway: the only container of a preview session that publishes a port.
#
# The running app of a local copy lives in an app container on an internal network with no route
# out. This image is started next to it (sandbox/gateway.py builds the exact `docker create`):
# it joins that internal network and one ordinary network, the host publishes 127.0.0.1:<port> to
# its port 8080, and it forwards TCP to the app container and to nothing else. No mounts, a
# read-only root, every capability dropped, a non-root user of its own. It holds no secret.
#
# Pinned base. Build: sandbox/preview_gateway/build_image.sh
FROM python:3.12.8-slim-bookworm

ARG GATEWAY_VERSION=0.1.0

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN groupadd --gid 10002 gateway \
    && useradd --uid 10002 --gid 10002 --no-create-home --shell /usr/sbin/nologin gateway \
    && mkdir -p /opt/gateway

COPY gateway.py /opt/gateway/gateway.py

USER 10002:10002
EXPOSE 8080
ENTRYPOINT ["python3", "/opt/gateway/gateway.py"]

# Keep this label last. The runner refuses a gateway image without it.
LABEL ai-factory.preview-gateway.image="true" \
      ai-factory.preview-gateway.version="${GATEWAY_VERSION}"
