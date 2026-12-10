#!/usr/bin/env bash
# Builds the OpenTelemetry-instrumented OAI CN5G v2.2.1 images (core/oai/README.md, "Distributed tracing") and pushes
# them to the local registry (scripts/build/common.sh: PUSH=0 builds without pushing).
#
#   ./scripts/build/build-oai-tracing-images.sh [--prepare-only] [nf ...]        default: udr udm ausf nrf smf amf
#
# Per NF: pristine v2.2.1 sources -> core/oai/images/apply_oai_otel.py -> derived Dockerfile
# (core/oai/images/make_nf_dockerfile.py) -> docker build (target oai-<nf>) -> push. Tag localhost:5000/oai/<nf>:v2.2.1-<rev>
# (rev: OAI_OTEL_IMAGE_REV, default otel1, the images in use); the upstream images oaisoftwarealliance/oai-<nf>:v2.2.1 are
# untouched. The applied source diff is written to build/oai-tracing/<nf>.patch (regenerated at every run).
# --prepare-only stops after the build context, the patch and the Dockerfile: no registry, no docker build, no push.
# Paths (git-ignored; OAI_SRC_DIR / OAI_BUILD_DIR override them):
#   build/oai-src/oai-cn5g-<nf>         pristine clones at tag v2.2.1, cloned from gitlab.eurecom.fr if missing
#   build/oai-tracing/oai-cn5g-<nf>     patched copies used as docker build context, recreated at every run
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
VER=v2.2.1
REV=${OAI_OTEL_IMAGE_REV:-otel1}
SRC=${OAI_SRC_DIR:-$ROOT/build/oai-src}
WORK=${OAI_BUILD_DIR:-$ROOT/build/oai-tracing}
IMAGES="$ROOT/core/oai/images"
PREPARE_ONLY=0
if [[ ${1:-} == --prepare-only ]]; then PREPARE_ONLY=1; shift; fi
NFS=("$@"); [[ ${#NFS[@]} -gt 0 ]] || NFS=(udr udm ausf nrf smf amf)
mkdir -p "$WORK" "$SRC"

# 1. OpenTelemetry C++ SDK image + wrapper library (cached after the first build)
if (( ! PREPARE_ONLY )); then
  for nf in "${NFS[@]}"; do check_tag "oai/$nf" "$VER-$REV"; done
  docker image inspect oai-otel-sdk:1.16.1 >/dev/null 2>&1 || \
    docker build -f "$IMAGES/otel/Dockerfile.sdk" -t oai-otel-sdk:1.16.1 "$IMAGES/otel"
  docker build -q -f "$IMAGES/otel/Dockerfile.lib" -t oai-otel-lib:1.0.0 "$IMAGES/otel" >/dev/null
fi

for nf in "${NFS[@]}"; do
  src="$SRC/oai-cn5g-$nf"; work="$WORK/oai-cn5g-$nf"; tag="$REGISTRY/oai/$nf:$VER-$REV"
  if [[ ! -d "$src/.git" ]]; then
    git clone --quiet --branch "$VER" --depth 1 --recurse-submodules --shallow-submodules \
      "https://gitlab.eurecom.fr/oai/cn5g/oai-cn5g-$nf.git" "$src"
  fi
  [[ "$(git -C "$src" describe --tags --exact-match 2>/dev/null)" == "$VER" ]] || { echo "$src is not at tag $VER" >&2; exit 1; }
  [[ -z "$(git -C "$src" status --short)" ]] || { echo "$src has local modifications: refusing to build from it" >&2; exit 1; }
  rm -rf "$work"; cp -a "$src" "$work"
  python3 "$IMAGES/apply_oai_otel.py" --nf "$nf" --src "$work"
  git -C "$work" diff --submodule=diff > "$WORK/$nf.patch"
  python3 "$IMAGES/make_nf_dockerfile.py" "$nf" "$work/docker/Dockerfile.$nf.ubuntu" "$work/docker/Dockerfile.$nf.otel"
  if (( PREPARE_ONLY )); then echo "prepared $work (src $(git -C "$src" rev-parse --short HEAD))"; continue; fi
  docker build -f "$work/docker/Dockerfile.$nf.otel" --target "oai-$nf" \
    --build-arg GIT_COMMIT="$(git -C "$src" rev-parse --short HEAD)" -t "$tag" "$work"
  publish "$tag" "base=oaisoftwarealliance/oai-$nf:$VER src=$(git -C "$src" rev-parse --short HEAD)"
done
