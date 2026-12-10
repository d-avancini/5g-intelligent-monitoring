#!/usr/bin/env bash
# Builds services/core-agnostic-consumer (services/README.md, "Deterministic consumer") and pushes it to the local
# registry (scripts/build/common.sh: PUSH=0 builds without pushing). The consumer is a CLI run on demand
# (docker run ... --network host): no Kubernetes object uses this image. ':latest' and existing tags are refused.
#   ./scripts/build/build-core-agnostic-consumer.sh [tag]      default 1.1.0 (in use)
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
TAG=${1:-1.1.0}
IMG=$REGISTRY/lab/core-agnostic-consumer:$TAG
check_tag lab/core-agnostic-consumer "$TAG"
docker build -q -t "$IMG" "$ROOT/services/core-agnostic-consumer" >/dev/null
publish "$IMG"
