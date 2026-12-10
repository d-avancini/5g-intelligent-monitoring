#!/usr/bin/env bash
# Rebuilds the free5GC v4.2.3 NF images that carry the maintained changes of this platform (core/free5gc/README.md,
# "Images"), from the upstream commits and the patches of this repository:
#   amf  free5gc/amf:v4.2.3-metricsfix       github.com/free5gc/amf    2962b9fd + core/free5gc/patches/amf-metricsfix.patch
#   smf  free5gc/smf:v4.2.3-nwdaf-oam        github.com/free5gc/smf    796a2de8 + core/free5gc/patches/smf-nwdaf-oam.patch
#   upf  localhost:5000/free5gc/upf:v4.2.3-nwdaf-urr-units
#                                            github.com/free5gc/go-upf 0012cebc + steering/patches/upf-urr-units.patch
#                                                                      + core/free5gc/patches/upf-urr-units-test.patch
# (the NF commits are the submodules of free5gc v4.2.3, superproject 3b34a08). The UPF image is the central UPF in use,
# pushed to the local registry (scripts/build/common.sh: PUSH=0 builds without pushing). The AMF and SMF images stay in
# Docker: they are only the BASE of the -otelN/-steerN images in use, whose binary is rebuilt from the tracing sources
# (scripts/build/build-tracing-images.sh, scripts/build/build-steering-nfs.sh).
#
#   ./scripts/build/build-free5gc-local-images.sh <amf|smf|upf> --verify
#       rebuilds the binary the way the existing image was built (Go 1.26.2, same build path and flags; the AMF -ldflags,
#       BUILD_TIME included, are read from the existing binary) and compares it byte for byte with /free5gc/<nf> of the
#       existing image. No image is created or changed.
#   ./scripts/build/build-free5gc-local-images.sh <amf|smf|upf> <tag>
#       builds the image = upstream free5gc/<nf>:v4.2.3 + the binary (:latest and existing tags are refused).
#       The tags in use: amf v4.2.3-metricsfix, smf v4.2.3-nwdaf-oam, upf v4.2.3-nwdaf-urr-units.
# Work tree: build/free5gc-local/<nf> (git-ignored, recreated at every run). Needs network access to GitHub and the Go proxy.
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
USAGE='usage: build-free5gc-local-images.sh <amf|smf|upf> <--verify|tag>'
NF=${1:?$USAGE}
MODE=${2:?$USAGE}
GO=$GO_IMAGE
case $NF in
  amf) REPO=amf; COMMIT=2962b9fdbdff1fb04de906063438e7acce761ce4; CURRENT=free5gc/amf:v4.2.3-metricsfix
       BASE=free5gc/amf:v4.2.3@sha256:1b0a89000cd88bc1bc9fbf6ee610c3e2fe92028e2276b25a716f1de9a39d2654
       PATCHES=(core/free5gc/patches/amf-metricsfix.patch); IMG_REPO=free5gc/amf
       # built like `make amf` of the free5GC Makefile in /go/src/free5gc (the path is embedded in the binary)
       SRCDIR=/go/src/free5gc/NFs/amf; TEST=true ;;
  smf) REPO=smf; COMMIT=796a2de8cfedc208e6b709da9e8fe5a93026434e; CURRENT=free5gc/smf:v4.2.3-nwdaf-oam
       BASE=free5gc/smf:v4.2.3@sha256:d3143f9956a58ab0699715fd5108d9a1de6af0d4df7e06e298dabee6f6903542
       PATCHES=(core/free5gc/patches/smf-nwdaf-oam.patch); IMG_REPO=free5gc/smf
       SRCDIR=/work; TEST='go test ./internal/sbi/processor' ;;
  upf) REPO=go-upf; COMMIT=0012cebc4c3758882a89f6485d1d0d95ec3659c7; CURRENT=$REGISTRY/free5gc/upf:v4.2.3-nwdaf-urr-units
       BASE=free5gc/upf:v4.2.3@sha256:94d0bc51a12e8760e2c68ffda3664211fb7600038a5f51effe024e5761fa3175
       PATCHES=(steering/patches/upf-urr-units.patch core/free5gc/patches/upf-urr-units-test.patch); IMG_REPO=$REGISTRY/free5gc/upf
       # device-free test only: the rest of the forwarder suite creates real gtp5g devices on the shared host kernel
       SRCDIR=/work; TEST='go test ./internal/forwarder -run TestMeasurementPeriodSeconds' ;;
  *) echo "$USAGE" >&2; exit 1 ;;
esac
if [[ $MODE != --verify ]]; then
  [[ $MODE != latest ]] || { echo 'refusing the latest tag' >&2; exit 1; }
  if docker image inspect "$IMG_REPO:$MODE" >/dev/null 2>&1; then
    echo "refusing to overwrite existing tag $IMG_REPO:$MODE" >&2; exit 1
  fi
  if [[ $NF == upf ]]; then check_tag free5gc/upf "$MODE"; fi
fi

W="$ROOT/build/free5gc-local/$NF"
rm -rf "$W"
mkdir -p "$W/git" "$W/src" "$W/out"
git -C "$W/git" init -q
git -C "$W/git" remote add origin "https://github.com/free5gc/$REPO.git"
git -C "$W/git" fetch -q --depth 1 origin "$COMMIT"
git -C "$W/git" -c advice.detachedHead=false checkout -q FETCH_HEAD
[[ $(git -C "$W/git" rev-parse HEAD) == "$COMMIT" ]] || { echo "fetched commit differs from $COMMIT" >&2; exit 1; }
# a tree without .git, as in the original builds (the NF was a git submodule, whose .git file Go does not stamp)
git -C "$W/git" archive HEAD | tar -x -C "$W/src"
for P in "${PATCHES[@]}"; do
  patch -s -p1 -d "$W/src" --no-backup-if-mismatch < "$ROOT/$P"
done

LDFLAGS=''
if [[ $MODE == --verify ]]; then
  docker run --rm --entrypoint cat "$CURRENT" "/free5gc/$NF" > "$W/out/$NF.current"
fi
if [[ $NF == amf ]]; then
  if [[ $MODE == --verify ]]; then
    LDFLAGS=$(docker run --rm --network none -v "$W/out:/b:ro" "$GO" go version -m "/b/$NF.current" \
      | sed -n 's/^[[:space:]]*build[[:space:]]*-ldflags=//p' | sed 's/^"//; s/"$//')
    [[ $LDFLAGS == *"COMMIT_HASH=${COMMIT:0:8} "* ]] || { echo "unexpected -ldflags in $CURRENT: $LDFLAGS" >&2; exit 1; }
  else
    CT=$(date -u -d "@$(git -C "$W/git" log -1 --format=%at)" +%Y-%m-%dT%H:%M:%SZ)
    LDFLAGS="-X github.com/free5gc/util/version.VERSION=v4.2.3"
    LDFLAGS+=" -X github.com/free5gc/util/version.BUILD_TIME=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    LDFLAGS+=" -X github.com/free5gc/util/version.COMMIT_HASH=${COMMIT:0:8}"
    LDFLAGS+=" -X github.com/free5gc/util/version.COMMIT_TIME=$CT"
  fi
fi

docker run --rm -v "$W/src:$SRCDIR" -v "$W/out:/out" -w "$SRCDIR" -e CGO_ENABLED=0 -e "LDFLAGS=$LDFLAGS" "$GO" sh -ec "
  $TEST > /tmp/test.log 2>&1 || { tail -40 /tmp/test.log; exit 1; }
  if [ -n \"\$LDFLAGS\" ]; then cd cmd && go build -gcflags '' -ldflags \"\$LDFLAGS\" -o /out/$NF main.go
  else go build -o /out/$NF ./cmd; fi
  chown $(id -u):$(id -g) /out/$NF"

NEW=$(sha256sum < "$W/out/$NF" | cut -d' ' -f1)
if [[ $MODE == --verify ]]; then
  OLD=$(sha256sum < "$W/out/$NF.current" | cut -d' ' -f1)
  echo "rebuilt  $NF sha256=$NEW"
  echo "$CURRENT /free5gc/$NF sha256=$OLD"
  if [[ $NEW == "$OLD" ]]; then echo "PASS: $NF rebuilt byte for byte from upstream $REPO@${COMMIT:0:8} + ${PATCHES[*]}"; exit 0; fi
  if [[ $NF == smf && $OLD == e78ec476512d8dc649ec0325e7ae51b0baa811591f3c565817cd719ba9d35ed5 ]]; then
    # Known and expected (verified 2026-11-12): the binary of v4.2.3-nwdaf-oam was compiled at 2026-09-09 11:39, before
    # the last edit of internal/context/oam_usage.go (12:21, same symbols, different body). That intermediate source was
    # never kept anywhere; the patch is the final nwdaf-oam source, the one of the tracing SMF sources and of the deployed
    # SMF, which replaces this binary anyway (the base image only provides its runtime layers).
    echo "KNOWN DIFFERENCE: $CURRENT carries an intermediate nwdaf-oam binary (built before the final oam_usage.go);"
    echo "the rebuilt binary is the final nwdaf-oam source (core/free5gc/README.md, \"Images\")"
    exit 2
  fi
  echo "FAIL: the rebuilt $NF differs from the one in $CURRENT" >&2; exit 1
fi

IMG=$IMG_REPO:$MODE
printf 'FROM %s\nCOPY %s /free5gc/%s\n' "$BASE" "$NF" "$NF" > "$W/out/Dockerfile"
docker build -q -t "$IMG" -f "$W/out/Dockerfile" "$W/out" >/dev/null
SUMS=$(for P in "${PATCHES[@]}"; do printf '%s:%s,' "${P##*/}" "$(sha256sum "$ROOT/$P" | cut -c1-12)"; done)
if [[ $NF == upf ]]; then
  publish "$IMG" "$REPO=$COMMIT binary=$NEW patches=${SUMS%,}"
else
  # a base image: it stays in Docker (never pushed)
  mkdir -p "$ROOT/build"
  echo "$IMG $(docker image inspect --format '{{.Id}}' "$IMG") built=$(date -u +%Y-%m-%dT%H:%M:%SZ) $REPO=$COMMIT binary=$NEW patches=${SUMS%,}" \
    | tee -a "$DIGESTS"
fi
