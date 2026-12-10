#!/usr/bin/env bash
# Builds the UPF image used ONLY by the steering UPFs of the core (upf-iupf, upf-edge1, upf-edge2; steering/README.md):
# go-upf at the free5GC v4.2.3 pin + the URR-units change + the N9 downlink compat change for gtp5g 0.9.5
# (steering/patches/). The central UPF (free5gc/upf:v4.2.3-nwdaf-urr-units), the SMF and the gtp5g module are not
# touched. Unit tests run before the image is built; ':latest' and existing tags are refused. The image in use:
#   ./scripts/build/build-steering-upf.sh v4.2.3-nwdaf-urr-units-steer1
# Pushed to the local registry (scripts/build/common.sh: PUSH=0 builds without pushing).
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
TAG=${1:?usage: build-steering-upf.sh <tag, e.g. v4.2.3-nwdaf-urr-units-steer1>}
IMG=$REGISTRY/free5gc/upf:$TAG
UPF_COMMIT=${FREE5GC_COMMIT[upf]}      # NFs/upf of free5gc v4.2.3 (3b34a08)
BASE=free5gc/upf:v4.2.3@sha256:94d0bc51a12e8760e2c68ffda3664211fb7600038a5f51effe024e5761fa3175
GO=$GO_IMAGE
check_tag free5gc/upf "$TAG"
WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT
git clone -q https://github.com/free5gc/go-upf.git "$WORK/go-upf"
git -C "$WORK/go-upf" -c advice.detachedHead=false checkout -q "$UPF_COMMIT"
git -C "$WORK/go-upf" apply "$ROOT/steering/patches/upf-urr-units.patch"
git -C "$WORK/go-upf" apply "$ROOT/steering/patches/upf-n9-downlink-ue-addr.patch"
BT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
# Only the device-free unit test runs here: the rest of the forwarder suite creates real gtp5g devices on the SHARED host
# kernel, each needing eight contiguous 1 MiB hash tables (go-upf hash size 131072); on a fragmented host that fails with
# ENOMEM and competes with the running UPFs (steering/README.md, "Troubleshooting").
docker run --rm -v "$WORK/go-upf:/src" -w /src -e CGO_ENABLED=0 "$GO" sh -ec "
  go vet ./internal/forwarder/ > /tmp/test.log 2>&1 || { tail -40 /tmp/test.log; exit 1; }
  go test -buildvcs=false -run TestNewPdiUEAddrCompat ./internal/forwarder/ > /tmp/test.log 2>&1 || { tail -40 /tmp/test.log; exit 1; }
  go build -buildvcs=false -ldflags '-X github.com/free5gc/util/version.VERSION=$TAG -X github.com/free5gc/util/version.BUILD_TIME=$BT -X github.com/free5gc/util/version.COMMIT_HASH=${UPF_COMMIT:0:8}+steering-patches' -o upf-steer ./cmd
  chown $(id -u):$(id -g) upf-steer"
printf 'FROM %s\nCOPY upf-steer /free5gc/upf\n' "$BASE" > "$WORK/go-upf/Dockerfile.steer"
docker build -q -t "$IMG" -f "$WORK/go-upf/Dockerfile.steer" "$WORK/go-upf" >/dev/null
publish "$IMG" "go-upf=$UPF_COMMIT patches=$(cd "$ROOT/steering/patches" && sha256sum upf-*.patch | awk '{printf "%s:%s,", $2, substr($1,1,12)}')"
