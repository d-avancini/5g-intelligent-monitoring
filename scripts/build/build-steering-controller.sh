#!/usr/bin/env bash
# Builds steering/controller (the AF of the traffic steering, steering/README.md) and pushes it to the local registry
# (scripts/build/common.sh: PUSH=0 builds without pushing). Refuses ':latest', a tag different from VERSION in
# steering/controller/config.py and a tag already in the registry.
#   ./scripts/build/build-steering-controller.sh <tag>      in use: 2.0.9
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
TAG=${1:?usage: build-steering-controller.sh <tag>}
IMG=$REGISTRY/lab/steering-controller:$TAG
CODE_VERSION=$(sed -n "s/^VERSION = '\\(.*\\)'$/\\1/p" "$ROOT/steering/controller/config.py")
[[ $CODE_VERSION == "$TAG" ]] || { echo "tag $TAG differs from VERSION=$CODE_VERSION in steering/controller/config.py" >&2; exit 1; }
check_tag lab/steering-controller "$TAG"
docker build -q -t "$IMG" "$ROOT/steering/controller" >/dev/null
publish "$IMG"
