#!/usr/bin/env bash
# Build the pinned preview gateway image using ONLY sandbox/preview_gateway/ as context.
#   ./sandbox/preview_gateway/build_image.sh            -> ai-factory-preview-gateway:0.1.0
#   GATEWAY_VERSION=0.1.1 ./sandbox/preview_gateway/build_image.sh
set -euo pipefail

VERSION="${GATEWAY_VERSION:-0.1.0}"
TAG="ai-factory-preview-gateway:${VERSION}"
CONTEXT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

docker build \
  --build-arg "GATEWAY_VERSION=${VERSION}" \
  --tag "${TAG}" \
  --file "${CONTEXT_DIR}/Dockerfile" \
  "${CONTEXT_DIR}"

echo "Built ${TAG}"
echo "Image ID: $(docker image inspect --format '{{.Id}}' "${TAG}")"
