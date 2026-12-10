#!/usr/bin/env bash
# Builds steering/lab (DN test server, UE RTT probe and fault injector of the traffic steering, steering/README.md)
# and pushes it to the local registry (scripts/build/common.sh: PUSH=0 builds without pushing). Refuses ':latest', a
# tag different from VERSION in steering/lab/labnet.py and a tag already in the registry.
#   ./scripts/build/build-steering-lab.sh <tag>      in use: 1.4.0
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
TAG=${1:?usage: build-steering-lab.sh <tag>}
IMG=$REGISTRY/lab/steering-lab:$TAG
CODE_VERSION=$(sed -n "s/^VERSION = '\\(.*\\)'$/\\1/p" "$ROOT/steering/lab/labnet.py")
[[ $CODE_VERSION == "$TAG" ]] || { echo "tag $TAG differs from VERSION=$CODE_VERSION in steering/lab/labnet.py" >&2; exit 1; }
check_tag lab/steering-lab "$TAG"
docker build -q -t "$IMG" "$ROOT/steering/lab" >/dev/null
publish "$IMG" "packages=$(docker run --rm --entrypoint cat "$IMG" /app-packages.txt | tr '\n' ',')"
