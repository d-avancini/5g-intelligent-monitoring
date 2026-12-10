#!/usr/bin/env bash
# Builds services/llm-agent (services/README.md, "LLM agent") and pushes it to the local registry
# (scripts/build/common.sh: PUSH=0 builds without pushing). Refuses ':latest', a tag different from VERSION in
# services/llm-agent/config.py and a tag already in the registry.
#   ./scripts/build/build-llm-agent.sh <tag>      in use: 1.9.7
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
TAG=${1:?usage: build-llm-agent.sh <tag>}
IMG=$REGISTRY/lab/llm-agent:$TAG
CODE_VERSION=$(sed -n "s/^VERSION = '\\(.*\\)'$/\\1/p" "$ROOT/services/llm-agent/config.py")
[[ $CODE_VERSION == "$TAG" ]] || { echo "tag $TAG differs from VERSION=$CODE_VERSION in services/llm-agent/config.py" >&2; exit 1; }
check_tag lab/llm-agent "$TAG"
docker build -q -t "$IMG" "$ROOT/services/llm-agent" >/dev/null
publish "$IMG"
