#!/usr/bin/env bash
# Builds the usage-capture sidecar of the OAI UPF (nwdaf/README.md, "OAI UPF usage") from nwdaf/oai-upf-usage and pushes
# it to the local registry (scripts/build/common.sh: PUSH=0 builds without pushing):
#   ./scripts/build/build-oai-upf-usage.sh [tag]      default 1.1.0 (in use) -> localhost:5000/lab/oai-upf-usage:<tag>
# ':latest' and tags already in the registry are refused.
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
TAG=${1:-1.1.0}
check_tag lab/oai-upf-usage "$TAG"
docker build -q -t "$REGISTRY/lab/oai-upf-usage:$TAG" "$ROOT/nwdaf/oai-upf-usage" >/dev/null
publish "$REGISTRY/lab/oai-upf-usage:$TAG"
