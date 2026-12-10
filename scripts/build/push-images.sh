#!/usr/bin/env bash
# Publishes the platform images built by scripts/build/ (local Docker image store) to the GitHub Container Registry
# (GHCR), for a later distribution of ready-made images; the platform itself pulls them from localhost:5000:
#   ghcr.io/<GHCR_OWNER>/<GHCR_REPO>/<name>:<tag>
#
# Usage:
#   scripts/build/push-images.sh [--dry-run] [--list] [--only NAME[:TAG]]... [SRC[=NAME:TAG]]...
#
#   --dry-run       show what would be pushed (no login needed, nothing is tagged or pushed)
#   --list          print the default source -> target mapping and exit
#   --only NAME     restrict the default list to the targets NAME or NAME:TAG (repeatable)
#   SRC=NAME:TAG    push only the given local image(s) under an explicit GHCR name and tag
#   SRC             push only the given local image(s) with the automatic name:
#                     localhost:5000/free5gc/X:T -> free5gc-X:T
#                     localhost:5000/oai/X:T     -> oai-X:T
#                     localhost:5000/lab/X:T     -> X:T
#
# Environment:
#   GHCR_OWNER  GitHub user or organisation that owns the packages (default: d-avancini; lowercase)
#   GHCR_REPO   package path prefix (default: 5g-intelligent-monitoring)
#   PLATFORM    platform published for multi-platform images (default: linux/amd64)
#
# Requirements: Docker with buildx (for `docker buildx imagetools inspect`), python3, and a prior
# `docker login ghcr.io -u <GHCR_OWNER>` with a token that has the write:packages scope.
# A multi-platform source (an image index) is published as its single PLATFORM manifest
# (`docker push --platform`), so the pushed manifest is byte-identical to the local one for that platform.
# After each push the registry manifest is read back and compared with the local image; any
# mismatch stops the script. New GHCR packages are private: make them public in the GitHub
# package settings so that the platform can pull them without credentials.
set -euo pipefail

GHCR_OWNER=${GHCR_OWNER:-d-avancini}
GHCR_REPO=${GHCR_REPO:-5g-intelligent-monitoring}
PLATFORM=${PLATFORM:-linux/amd64}
PREFIX="ghcr.io/${GHCR_OWNER}/${GHCR_REPO}"

# Default list: local source image -> GHCR name:tag.
DEFAULT_IMAGES=$(cat <<'EOF'
localhost:5000/free5gc/amf:v4.2.3-metricsfix-otel5        free5gc-amf:v4.2.3-metricsfix-otel5
localhost:5000/free5gc/ausf:v4.2.3-otel2                  free5gc-ausf:v4.2.3-otel2
localhost:5000/free5gc/udm:v4.2.3-otel2                   free5gc-udm:v4.2.3-otel2
localhost:5000/free5gc/udr:v4.2.3-otel2                   free5gc-udr:v4.2.3-otel2
localhost:5000/free5gc/pcf:v4.2.3-otel2-steer1            free5gc-pcf:v4.2.3-otel2-steer1
localhost:5000/free5gc/smf:v4.2.3-nwdaf-oam-otel2-steer5  free5gc-smf:v4.2.3-nwdaf-oam-otel2-steer5
localhost:5000/free5gc/nef:v4.2.3-steer4                  free5gc-nef:v4.2.3-steer4
localhost:5000/free5gc/upf:v4.2.3-nwdaf-urr-units-steer1  free5gc-upf:v4.2.3-nwdaf-urr-units-steer1
localhost:5000/free5gc/upf:v4.2.3-nwdaf-urr-units         free5gc-upf:v4.2.3-nwdaf-urr-units
localhost:5000/oai/amf:v2.2.1-otel1                       oai-amf:v2.2.1-otel1
localhost:5000/oai/ausf:v2.2.1-otel1                      oai-ausf:v2.2.1-otel1
localhost:5000/oai/nrf:v2.2.1-otel1                       oai-nrf:v2.2.1-otel1
localhost:5000/oai/smf:v2.2.1-otel1                       oai-smf:v2.2.1-otel1
localhost:5000/oai/udm:v2.2.1-otel1                       oai-udm:v2.2.1-otel1
localhost:5000/oai/udr:v2.2.1-otel1                       oai-udr:v2.2.1-otel1
localhost:5000/lab/analytics-service:2.10.3               analytics-service:2.10.3
localhost:5000/lab/mcp-server:1.5.1                       mcp-server:1.5.1
localhost:5000/lab/llm-agent:1.9.7                        llm-agent:1.9.7
localhost:5000/lab/steering-controller:2.0.9              steering-controller:2.0.9
localhost:5000/lab/steering-lab:1.4.0                     steering-lab:1.4.0
localhost:5000/lab/nwdaf-adapter:1.1.7                    nwdaf-adapter:1.1.7
localhost:5000/lab/oai-upf-usage:1.1.0                    oai-upf-usage:1.1.0
localhost:5000/lab/core-agnostic-consumer:1.1.0           core-agnostic-consumer:1.1.0
localhost:5000/lab/nwdaf-exporter:1.0.0                   nwdaf-exporter:1.0.0
localhost:5000/lab/oai-nwdaf-sbi:48ffc68                  oai-nwdaf-sbi:48ffc68
localhost:5000/lab/oai-nwdaf-engine:48ffc68               oai-nwdaf-engine:48ffc68
localhost:5000/lab/oai-nwdaf-engine-ads:48ffc68           oai-nwdaf-engine-ads:48ffc68
localhost:5000/lab/oai-nwdaf-nbi-analytics:48ffc68        oai-nwdaf-nbi-analytics:48ffc68
localhost:5000/lab/oai-nwdaf-nbi-events:48ffc68           oai-nwdaf-nbi-events:48ffc68
localhost:5000/lab/oai-nwdaf-nbi-ml:48ffc68               oai-nwdaf-nbi-ml:48ffc68
EOF
)

die() { echo "push-images: $*" >&2; exit 1; }

auto_name() {
  local src=$1 path tag
  [[ ${src##*/} == *:* ]] || die "source '$src' has no tag"
  path=${src%:*} tag=${src##*:}
  case $path in
    localhost:5000/free5gc/*) echo "free5gc-${path#localhost:5000/free5gc/}:$tag" ;;
    localhost:5000/oai/*)     echo "oai-${path#localhost:5000/oai/}:$tag" ;;
    localhost:5000/lab/*)     echo "${path#localhost:5000/lab/}:$tag" ;;
    *) die "no automatic name for '$src': use SRC=NAME:TAG" ;;
  esac
}

DRY_RUN=0 LIST=0
ONLY=() EXPLICIT=()
while (($#)); do
  case $1 in
    --dry-run) DRY_RUN=1 ;;
    --list) LIST=1 ;;
    --only) [[ $# -ge 2 ]] || die "--only needs a value"; ONLY+=("$2"); shift ;;
    -h|--help) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit 0 ;;
    -*) die "unknown option $1" ;;
    *=*) EXPLICIT+=("${1%%=*} ${1#*=}") ;;
    *) EXPLICIT+=("$1 $(auto_name "$1")") ;;
  esac
  shift
done

[[ $GHCR_OWNER =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?$ ]] || die "GHCR_OWNER must be a lowercase GitHub name"

PLAN=()
if ((${#EXPLICIT[@]})); then
  ((${#ONLY[@]} == 0)) || die "--only applies to the default list, not to explicit SRC arguments"
  PLAN=("${EXPLICIT[@]}")
else
  while read -r src dst; do
    [[ -n $src ]] || continue
    if ((${#ONLY[@]})); then
      keep=0
      for o in "${ONLY[@]}"; do [[ $dst == "$o" || ${dst%:*} == "$o" ]] && keep=1; done
      ((keep)) || continue
    fi
    PLAN+=("$src $dst")
  done <<<"$DEFAULT_IMAGES"
  ((${#PLAN[@]})) || die "--only matched no image of the default list"
fi

if ((LIST)); then
  for p in "${PLAN[@]}"; do read -r src dst <<<"$p"; printf '%-56s -> %s/%s\n' "$src" "$PREFIX" "$dst"; done
  exit 0
fi

command -v docker >/dev/null || die "docker not found"
command -v python3 >/dev/null || die "python3 not found"
docker buildx version >/dev/null 2>&1 || die "docker buildx is required"

# Prints "<platform manifest digest> <media type of the local top-level descriptor>" for a local image.
local_digest() {
  local src=$1 mt id
  mt=$(docker image inspect -f '{{if .Descriptor}}{{.Descriptor.MediaType}}{{end}}' "$src" 2>/dev/null || true)
  if [[ $mt == *index* || $mt == *manifest.list* ]]; then
    id=$(docker image inspect --platform "$PLATFORM" -f '{{.Id}}' "$src")
  else
    id=$(docker image inspect -f '{{.Id}}' "$src")
  fi
  echo "$id ${mt:-classic}"
}

# Prints "<manifest digest> <config digest>" of PLATFORM for a registry reference.
remote_digest() {
  python3 - "$1" "$PLATFORM" <<'PY'
import json, subprocess, sys
ref, plat = sys.argv[1], sys.argv[2].split("/")
def raw(r):
    return subprocess.run(["docker", "buildx", "imagetools", "inspect", "--raw", r],
                          check=True, capture_output=True, text=True).stdout
top = raw(ref)
doc = json.loads(top)
digest = subprocess.run(["docker", "buildx", "imagetools", "inspect", "--format", "{{json .Manifest}}", ref],
                        check=True, capture_output=True, text=True).stdout
digest = json.loads(digest)["digest"]
if "manifests" in doc:
    m = [x for x in doc["manifests"] if x.get("platform", {}).get("os") == plat[0]
         and x.get("platform", {}).get("architecture") == plat[1]]
    if not m:
        sys.exit(f"no {'/'.join(plat)} manifest in {ref}")
    digest = m[0]["digest"]
    doc = json.loads(raw(ref.rsplit(":", 1)[0] + "@" + digest))
print(digest, doc["config"]["digest"])
PY
}

missing=0
for p in "${PLAN[@]}"; do
  read -r src _ <<<"$p"
  docker image inspect "$src" >/dev/null 2>&1 || { echo "missing local image: $src" >&2; missing=1; }
done
((missing == 0)) || die "build or pull the missing images first"

if ((DRY_RUN == 0)); then
  cfg="${DOCKER_CONFIG:-$HOME/.docker}/config.json"
  python3 - "$cfg" <<'PY' || die "no credentials for ghcr.io: run 'docker login ghcr.io -u $GHCR_OWNER' first"
import json, sys
try:
    c = json.load(open(sys.argv[1]))
except OSError:
    sys.exit(1)
ok = "ghcr.io" in c.get("auths", {}) or "ghcr.io" in c.get("credHelpers", {})
sys.exit(0 if ok else 1)
PY
fi

echo "Target: $PREFIX  platform: $PLATFORM  images: ${#PLAN[@]}$( ((DRY_RUN)) && echo '  (dry run)')"
fail=0
for p in "${PLAN[@]}"; do
  read -r src name <<<"$p"
  dst="$PREFIX/$name"
  read -r want mt <<<"$(local_digest "$src")"
  if ((DRY_RUN)); then
    kind=manifest; [[ $mt == *index* || $mt == *manifest.list* ]] && kind="$PLATFORM of index"
    printf 'would push %-56s -> %s  (%s %s)\n' "$src" "$dst" "$kind" "${want:7:12}"
    continue
  fi
  echo "== $src -> $dst"
  docker tag "$src" "$dst"
  if [[ $mt == *index* || $mt == *manifest.list* ]]; then
    docker push --quiet --platform "$PLATFORM" "$dst"
  else
    docker push --quiet "$dst"
  fi
  read -r got cfgd <<<"$(remote_digest "$dst")"
  docker image rm "$dst" >/dev/null   # drop the temporary GHCR tag; the source tag keeps the image
  if [[ $got == "$want" ]]; then
    echo "   OK manifest $got config $cfgd"
  elif [[ $mt == classic && $cfgd == "$want" ]]; then
    echo "   OK config $cfgd (classic image store)"
  else
    echo "   MISMATCH local $want remote manifest $got config $cfgd" >&2
    fail=1
    break
  fi
done
((fail == 0)) || die "verification failed"
((DRY_RUN)) || echo "All ${#PLAN[@]} images pushed and verified. New GHCR packages are private: make them public in the package settings."
