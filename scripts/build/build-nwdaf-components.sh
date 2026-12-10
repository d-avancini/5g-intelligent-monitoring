#!/usr/bin/env bash
# Builds the NWDAF adapter and exporter images of both NWDAF pipelines (nwdaf/README.md) from nwdaf/adapter and
# nwdaf/exporter and pushes them to the local registry (scripts/build/common.sh: PUSH=0 builds without pushing):
#   localhost:5000/lab/nwdaf-adapter:<adapter tag>    default 1.1.7 (in use)
#   localhost:5000/lab/nwdaf-exporter:<exporter tag>  default 1.0.0 (in use)
#   ./scripts/build/build-nwdaf-components.sh [adapter tag] [exporter tag]
# ':latest' and tags already in the registry are refused.
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
ADAPTER_TAG=${1:-1.1.7}
EXPORTER_TAG=${2:-1.0.0}
check_tag lab/nwdaf-adapter "$ADAPTER_TAG"
check_tag lab/nwdaf-exporter "$EXPORTER_TAG"
docker build -q -t "$REGISTRY/lab/nwdaf-adapter:$ADAPTER_TAG" "$ROOT/nwdaf/adapter" >/dev/null
docker build -q -t "$REGISTRY/lab/nwdaf-exporter:$EXPORTER_TAG" "$ROOT/nwdaf/exporter" >/dev/null
publish "$REGISTRY/lab/nwdaf-adapter:$ADAPTER_TAG"
publish "$REGISTRY/lab/nwdaf-exporter:$EXPORTER_TAG"
