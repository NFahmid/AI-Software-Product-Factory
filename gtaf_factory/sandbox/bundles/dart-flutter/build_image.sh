#!/usr/bin/env bash
# GENERATED with dart-flutter/Dockerfile. Builds ai-factory-flutter:0.2.0, using ONLY this
# folder as the build context. Needs network (to fetch the toolchain) and the default
# sandbox image (sandbox/build_image.sh) to exist already. Run it from anywhere:
#   bash sandbox/bundles/dart-flutter/build_image.sh
set -euo pipefail

TAG="ai-factory-flutter:${SANDBOX_VERSION:-0.2.0}"
CONTEXT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

docker build \
  --tag "${TAG}" \
  --file "${CONTEXT_DIR}/Dockerfile" \
  "${CONTEXT_DIR}"

echo "Built ${TAG}"
echo "Image ID: $(docker image inspect --format '{{.Id}}' "${TAG}")"
