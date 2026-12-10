#!/usr/bin/env bash
# Builds services/analytics-service (services/README.md) and pushes it to the local registry (scripts/build/common.sh:
# PUSH=0 builds without pushing). ':latest' and tags already in the registry are refused.
#   ./scripts/build/build-analytics-service.sh [tag]      default 2.10.3 (in use)
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
TAG=${1:-2.10.3}
IMG=$REGISTRY/lab/analytics-service:$TAG
check_tag lab/analytics-service "$TAG"
docker build -q -t "$IMG" "$ROOT/services/analytics-service" >/dev/null
publish "$IMG"
