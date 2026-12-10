#!/usr/bin/env bash
# Builds the free5GC NF images with the traffic-steering patches of the core (steering/README.md) and pushes them to the
# local registry (scripts/build/common.sh: PUSH=0 builds without pushing):
#   nef  free5GC NEF v4.2.3 (6e27bc78) + steering/patches/nef-forward-gpsi.patch
#        + steering/patches/nef-context-lock-order.patch (no deadlock between a request and an SMF notification)
#        + steering/patches/nef-subscription-consistency.patch (a PUT keeps the self link; a DELETE whose PCF app session is
#          already gone removes the subscription instead of answering 404 forever)
#        + steering/patches/nef-af-create-race.patch (concurrent first requests of an AF share one AF: no lost subscriptions)
#                                                                                          -> localhost:5000/free5gc/nef:<tag>
#   pcf  the tracing PCF sources (upstream + core/free5gc/patches/pcf-tracing.patch, same Dockerfile as the core image)
#        + steering/patches/pcf-binding-newest-policy.patch (AF session bound to the most recent SM policy association)
#                                                                                          -> localhost:5000/free5gc/pcf:<tag>
#   smf  the tracing SMF sources (upstream + core/free5gc/patches/smf-nwdaf-oam.patch + smf-tracing.patch, same
#        Dockerfile as the production image)
#        + steering/patches/smf-appid-pcc-flow-level.patch (application-only PCC rules)
#        + steering/patches/smf-shared-qer-release.patch (session-level QERs freed only at session release)
#        + steering/patches/smf-oam-usage-anchor-urr.patch (the OAM usage view keeps the post-QoS URR of the PSA behind an
#          I-UPF: the free5GC UPF throughput counts the slice-1 traffic again)
#        + steering/patches/smf-policy-update-state.patch (an SM policy update notification gives the context back its state
#          instead of leaving it in ModificationPending)
#                                                                                          -> localhost:5000/free5gc/smf:<tag>
# The images in use: nef v4.2.3-steer4, pcf v4.2.3-otel2-steer1, smf v4.2.3-nwdaf-oam-otel2-steer5. The SMF base is the
# local image free5gc/smf:v4.2.3-nwdaf-oam (build-free5gc-local-images.sh). Unit tests run before every image build.
#   ./scripts/build/build-steering-nfs.sh <nef|pcf|smf> <tag>
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
NF=${1:?usage: build-steering-nfs.sh <nef|pcf|smf> <tag>}
TAG=${2:?usage: build-steering-nfs.sh <nef|pcf|smf> <tag>}
GO=$GO_IMAGE
IMG=$REGISTRY/free5gc/$NF:$TAG
check_tag "free5gc/$NF" "$TAG"
WORK=$(mktemp -d); trap 'rm -rf "$WORK"' EXIT
BT=$(date -u +%Y-%m-%dT%H:%M:%SZ)
case $NF in
  nef)
    COMMIT=${FREE5GC_COMMIT[nef]}
    BASE=free5gc/nef:v4.2.3@sha256:fb4d9afee1fcd57310590ac7242eec8c3e6e87d8a83d7a794e2a7b7cb41c255c
    git init -q "$WORK/nef" && git -C "$WORK/nef" remote add origin https://github.com/free5gc/nef.git
    git -C "$WORK/nef" fetch -q --depth 1 origin "$COMMIT" && git -C "$WORK/nef" -c advice.detachedHead=false checkout -q FETCH_HEAD
    for P in nef-forward-gpsi.patch nef-context-lock-order.patch nef-subscription-consistency.patch nef-af-create-race.patch; do
      git -C "$WORK/nef" apply "$ROOT/steering/patches/$P"
    done
    docker run --rm -v "$WORK/nef:/src" -w /src -e CGO_ENABLED=0 "$GO" sh -ec "
      go test -buildvcs=false ./internal/sbi/processor/ ./internal/context/ > /tmp/t.log 2>&1 || { tail -40 /tmp/t.log; exit 1; }
      go build -buildvcs=false -trimpath -ldflags '-X github.com/free5gc/util/version.VERSION=$TAG -X github.com/free5gc/util/version.BUILD_TIME=$BT -X github.com/free5gc/util/version.COMMIT_HASH=${COMMIT:0:8}+steer-patches' -o nef ./cmd
      chown $(id -u):$(id -g) nef"
    printf 'FROM %s\nCOPY nef /free5gc/nef\n' "$BASE" > "$WORK/nef/Dockerfile.steer"
    docker build -q -t "$IMG" -f "$WORK/nef/Dockerfile.steer" "$WORK/nef" >/dev/null
    PATCHES="nef-forward-gpsi.patch nef-context-lock-order.patch nef-subscription-consistency.patch nef-af-create-race.patch" ;;
  smf)
    BASE=free5gc/smf:v4.2.3-nwdaf-oam
    prepare_tracing_context "$WORK" smf
    PATCHES="smf-appid-pcc-flow-level.patch smf-shared-qer-release.patch smf-oam-usage-anchor-urr.patch smf-policy-update-state.patch"
    for P in $PATCHES; do (cd "$WORK" && patch -s -p1 < "$ROOT/steering/patches/$P"); done
    docker run --rm -v "$WORK:/src" -w /src/smf "$GO" sh -ec "
      go test -buildvcs=false ./internal/context/ ./internal/sbi/processor/ > /tmp/t.log 2>&1 || { tail -40 /tmp/t.log; exit 1; }"
    docker build -q -f "$ROOT/core/free5gc/images/nf-otel.Dockerfile" --build-arg NF=smf --build-arg BASE_IMAGE="$BASE" -t "$IMG" "$WORK" >/dev/null ;;
  pcf)
    BASE=free5gc/pcf:v4.2.3
    prepare_tracing_context "$WORK" pcf
    PATCHES="pcf-binding-newest-policy.patch"
    for P in $PATCHES; do (cd "$WORK" && patch -s -p1 < "$ROOT/steering/patches/$P"); done
    docker run --rm -v "$WORK:/src" -w /src/pcf "$GO" sh -ec "
      go test -buildvcs=false ./internal/context/ > /tmp/t.log 2>&1 || { tail -40 /tmp/t.log; exit 1; }"
    docker build -q -f "$ROOT/core/free5gc/images/nf-otel.Dockerfile" --build-arg NF=pcf --build-arg BASE_IMAGE="$BASE" -t "$IMG" "$WORK" >/dev/null ;;
  *) echo "unknown NF $NF" >&2; exit 1 ;;
esac
SUMS=$(for P in $PATCHES; do printf '%s:%s,' "$P" "$(sha256sum "$ROOT/steering/patches/$P" | cut -c1-12)"; done)
publish "$IMG" "base=$BASE patches=${SUMS%,}"
