#!/usr/bin/env bash
# GENERATED with node-npm/Dockerfile. Builds ai-factory-node-npm:0.3.0, using ONLY this
# folder as the build context. Needs network (to fetch the toolchain) and the default
# sandbox image (sandbox/build_image.sh) to exist already. Run it from anywhere:
#   bash sandbox/bundles/node-npm/build_image.sh
set -euo pipefail

TAG="ai-factory-node-npm:${SANDBOX_VERSION:-0.3.0}"
CONTEXT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

docker build \
  --tag "${TAG}" \
  --file "${CONTEXT_DIR}/Dockerfile" \
  "${CONTEXT_DIR}"

echo "Built ${TAG}"
echo "Image ID: $(docker image inspect --format '{{.Id}}' "${TAG}")"
