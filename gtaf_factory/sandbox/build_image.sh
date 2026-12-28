#!/usr/bin/env bash
# Build the pinned sandbox image using ONLY the sandbox/ directory as context.
#   ./sandbox/build_image.sh            -> ai-factory-sandbox:0.6.0
#   SANDBOX_VERSION=0.1.1 ./sandbox/build_image.sh
set -euo pipefail

VERSION="${SANDBOX_VERSION:-0.6.0}"
TAG="ai-factory-sandbox:${VERSION}"
CONTEXT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

docker build \
  --build-arg "SANDBOX_VERSION=${VERSION}" \
  --tag "${TAG}" \
  --file "${CONTEXT_DIR}/Dockerfile" \
  "${CONTEXT_DIR}"

echo "Built ${TAG}"
echo "Image ID: $(docker image inspect --format '{{.Id}}' "${TAG}")"
