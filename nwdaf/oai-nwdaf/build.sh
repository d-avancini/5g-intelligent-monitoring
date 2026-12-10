#!/usr/bin/env bash
# Builds the six OAI-NWDAF images used by both NWDAF pipelines (nwdaf/README.md, "OAI-NWDAF images") and pushes them
# to the local registry (scripts/build/common.sh: PUSH=0 builds without pushing):
#   localhost:5000/lab/oai-nwdaf-{sbi,engine,engine-ads,nbi-analytics,nbi-events,nbi-ml}:<tag>   default 48ffc68 (in use)
# Sources: https://gitlab.eurecom.fr/oai/cn5g/oai-cn5g-nwdaf at commit 48ffc680e531d5346167281abf27646b3db3091f
#   + nwdaf/oai-nwdaf/oai-nwdaf-sbi-local-fixes.patch (multi-UE AMF subscription, every RmInfoList entry kept)
#   + nwdaf/oai-nwdaf/docker-compose-nwdaf-free5gc.yaml copied into docker-compose/ (the tree the pipelines describe).
# Before building, scripts/render/render-nwdaf-housekeeping.py --verify-sources checks that the arrays the SBI component
# grows with $push are exactly the ones the MongoDB housekeeping trims (no array without a retention).
# Each image is built with the Dockerfile of the OAI-NWDAF project, the component folder being the build context.
#   ./nwdaf/oai-nwdaf/build.sh [tag]
# Work tree: build/oai-nwdaf (git-ignored, recreated at every run). Needs network access to gitlab.eurecom.fr, the Go
# proxy and PyPI.
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=../../scripts/build/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/../../scripts/build/common.sh"
HERE="$ROOT/nwdaf/oai-nwdaf"
URL=https://gitlab.eurecom.fr/oai/cn5g/oai-cn5g-nwdaf.git
COMMIT=48ffc680e531d5346167281abf27646b3db3091f
TAG=${1:-48ffc68}
COMPONENTS=(sbi engine engine-ads nbi-analytics nbi-events nbi-ml)
for c in "${COMPONENTS[@]}"; do check_tag "lab/oai-nwdaf-$c" "$TAG"; done

W="$ROOT/build/oai-nwdaf"
T="$W/oai-cn5g-nwdaf"
rm -rf "$W"; mkdir -p "$T"
git -C "$T" init -q
git -C "$T" remote add origin "$URL"
git -C "$T" fetch -q --depth 1 origin "$COMMIT"
git -C "$T" -c advice.detachedHead=false checkout -q FETCH_HEAD
[[ $(git -C "$T" rev-parse HEAD) == "$COMMIT" ]] || { echo "fetched commit differs from $COMMIT" >&2; exit 1; }
git -C "$T" apply "$HERE/oai-nwdaf-sbi-local-fixes.patch"
cp "$HERE/docker-compose-nwdaf-free5gc.yaml" "$T/docker-compose/docker-compose-nwdaf-free5gc.yaml"
python3 "$ROOT/scripts/render/render-nwdaf-housekeeping.py" --verify-sources "$T"

for c in "${COMPONENTS[@]}"; do
  img="$REGISTRY/lab/oai-nwdaf-$c:$TAG"
  docker build -q --target "oai-nwdaf-$c" -f "$T/components/oai-nwdaf-$c/docker/Dockerfile.$c" -t "$img" \
    "$T/components/oai-nwdaf-$c" >/dev/null
  publish "$img" "oai-cn5g-nwdaf=$COMMIT patch=$(sha256sum < "$HERE/oai-nwdaf-sbi-local-fixes.patch" | cut -c1-12)"
done
