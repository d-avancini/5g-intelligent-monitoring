# Shared by the build scripts of scripts/build/ (sourced, never run on its own).
#   PUSH=1 (default)  push the image to the local registry localhost:5000 and append its digest to build/images-digests.txt
#   PUSH=0            build only: the image stays in Docker under the given tag (test builds); nothing is pushed or recorded
# build/ is git-ignored. The registry is the lab-registry container (scripts/README.md, "Images").
# shellcheck shell=bash disable=SC2034  # variables used by the scripts that source this file
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)
PUSH=${PUSH:-1}
[[ $PUSH == 0 || $PUSH == 1 ]] || { echo 'PUSH must be 0 or 1' >&2; exit 1; }
REGISTRY=localhost:5000
GO_IMAGE=golang:1.26.2
DIGESTS="$ROOT/build/images-digests.txt"

# The free5GC v4.2.3 NF commits (submodules of the free5gc superproject 3b34a08) and the lab base patches.
declare -A FREE5GC_COMMIT=(
  [amf]=2962b9fdbdff1fb04de906063438e7acce761ce4 [smf]=796a2de8cfedc208e6b709da9e8fe5a93026434e
  [ausf]=b74ee7dafec5975e3440ae95125994565cfb0496 [udm]=bdcc8bc316bb4e2a525233289d30f9945c844ea5
  [udr]=b649f90d39a99007dcbf081fcb3479477e28b6eb [pcf]=90d88f15fe18780bb6c4b2cf3bbd59d636dd130d
  [nef]=6e27bc78a4696835da6d99d065696690701ba995 [upf]=0012cebc4c3758882a89f6485d1d0d95ec3659c7 )
declare -A FREE5GC_REPO=([amf]=amf [smf]=smf [ausf]=ausf [udm]=udm [udr]=udr [pcf]=pcf [nef]=nef [upf]=go-upf)
declare -A FREE5GC_BASE_PATCH=([amf]=amf-metricsfix.patch [smf]=smf-nwdaf-oam.patch)

check_tag() {  # check_tag <repository path, e.g. lab/mcp-server> <tag>: refuse :latest and, when pushing, an existing tag
  [[ $2 != latest ]] || { echo 'refusing the latest tag' >&2; exit 1; }
  if [[ $PUSH == 1 ]] && curl -fsS "http://$REGISTRY/v2/$1/tags/list" 2>/dev/null | grep -q "\"$2\""; then
    echo "refusing to overwrite existing tag $REGISTRY/$1:$2" >&2; exit 1
  fi
}

ensure_registry() {  # the local registry container (created on first use, restarted if stopped)
  if docker inspect lab-registry >/dev/null 2>&1; then
    docker start lab-registry >/dev/null
  else
    docker run -d --name lab-registry --restart unless-stopped -p 127.0.0.1:5000:5000 \
      -v lab-registry-data:/var/lib/registry registry:2 >/dev/null
  fi
}

publish() {  # publish <image> [details]: push and record the digest (PUSH=1), or report the local build (PUSH=0)
  local img=$1 details=${2:-}
  if [[ $PUSH == 1 ]]; then
    ensure_registry
    docker push -q "$img" >/dev/null
    mkdir -p "$ROOT/build"
    echo "$img $(docker inspect --format '{{index .RepoDigests 0}}' "$img") built=$(date -u +%Y-%m-%dT%H:%M:%SZ) $details" \
      | tee -a "$DIGESTS"
  else
    echo "$img built, not pushed (PUSH=0) id=$(docker image inspect --format '{{.Id}}' "$img") $details"
  fi
}

fetch_free5gc() {  # fetch_free5gc <nf> <dir>: git work tree of the upstream NF at its v4.2.3 commit
  local nf=$1 d=$2
  rm -rf "$d"; mkdir -p "$d"
  git -C "$d" init -q
  git -C "$d" remote add origin "https://github.com/free5gc/${FREE5GC_REPO[$nf]}.git"
  git -C "$d" fetch -q --depth 1 origin "${FREE5GC_COMMIT[$nf]}"
  git -C "$d" -c advice.detachedHead=false checkout -q FETCH_HEAD
  [[ $(git -C "$d" rev-parse HEAD) == "${FREE5GC_COMMIT[$nf]}" ]] || { echo "fetched $nf differs from ${FREE5GC_COMMIT[$nf]}" >&2; exit 1; }
}

prepare_tracing_context() {  # prepare_tracing_context <context dir> <nf>: the build context of core/free5gc/images/nf-otel.Dockerfile
  # <context>/otelbootstrap = core/free5gc/otelbootstrap; <context>/<nf> = upstream at its commit + the base patch (AMF, SMF)
  # + core/free5gc/patches/<nf>-tracing.patch, without .git (as the sources the deployed images were built from).
  local ctx=$1 nf=$2 g="$1/.git-$2"
  mkdir -p "$ctx"
  [[ -d $ctx/otelbootstrap ]] || cp -a "$ROOT/core/free5gc/otelbootstrap" "$ctx/otelbootstrap"
  fetch_free5gc "$nf" "$g"
  if [[ -n ${FREE5GC_BASE_PATCH[$nf]:-} ]]; then git -C "$g" apply "$ROOT/core/free5gc/patches/${FREE5GC_BASE_PATCH[$nf]}"; fi
  git -C "$g" apply "$ROOT/core/free5gc/patches/$nf-tracing.patch"
  rm -rf "${ctx:?}/$nf"; mkdir -p "$ctx/$nf"
  tar -C "$g" --exclude=./.git -cf - . | tar -C "$ctx/$nf" -xf -
  rm -rf "$g"
}
