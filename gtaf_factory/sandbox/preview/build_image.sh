#!/usr/bin/env bash
# Build the pinned preview image (visual UI check) using ONLY sandbox/preview/ as context.
#   ./sandbox/preview/build_image.sh            -> ai-factory-preview:0.2.0
#   PREVIEW_VERSION=0.2.1 ./sandbox/preview/build_image.sh
set -euo pipefail

VERSION="${PREVIEW_VERSION:-0.2.0}"
TAG="ai-factory-preview:${VERSION}"
CONTEXT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

docker build \
  --build-arg "PREVIEW_VERSION=${VERSION}" \
  --tag "${TAG}" \
  --file "${CONTEXT_DIR}/Dockerfile" \
  "${CONTEXT_DIR}"

echo "Built ${TAG}"
echo "Image ID: $(docker image inspect --format '{{.Id}}' "${TAG}")"
