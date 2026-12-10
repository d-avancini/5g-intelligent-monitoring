#!/usr/bin/env bash
# Builds services/mcp-server (services/README.md, "MCP server") and pushes it to the local registry
# (scripts/build/common.sh: PUSH=0 builds without pushing). Refuses ':latest', a tag different from VERSION in
# services/mcp-server/config.py and a tag already in the registry.
#   ./scripts/build/build-mcp-server.sh <tag>      in use: 1.5.1
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
TAG=${1:?usage: build-mcp-server.sh <tag>}
IMG=$REGISTRY/lab/mcp-server:$TAG
CODE_VERSION=$(sed -n "s/^VERSION = '\\(.*\\)'$/\\1/p" "$ROOT/services/mcp-server/config.py")
[[ $CODE_VERSION == "$TAG" ]] || { echo "tag $TAG differs from VERSION=$CODE_VERSION in services/mcp-server/config.py" >&2; exit 1; }
check_tag lab/mcp-server "$TAG"
docker build -q -t "$IMG" "$ROOT/services/mcp-server" >/dev/null
publish "$IMG"
