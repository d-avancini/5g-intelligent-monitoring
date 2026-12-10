#!/usr/bin/env bash
# Builds the OpenTelemetry-instrumented free5GC NF images (observability/README.md, "Distributed tracing") and pushes
# them to the local registry localhost:5000 (scripts/build/common.sh: PUSH=0 builds without pushing).
#   ./scripts/build/build-tracing-images.sh [nf ...]      default: amf smf ausf udm udr pcf
# Tag: localhost:5000/free5gc/<nf>:<base tag>-$OTEL_IMAGE_REV (default otel1). The images in use are
#   OTEL_IMAGE_REV=otel5 ./scripts/build/build-tracing-images.sh amf              -> free5gc/amf:v4.2.3-metricsfix-otel5
#   OTEL_IMAGE_REV=otel2 ./scripts/build/build-tracing-images.sh ausf udm udr     -> free5gc/<nf>:v4.2.3-otel2
# (the SMF and PCF in use carry the steering patches too: scripts/build/build-steering-nfs.sh).
# Sources: upstream free5GC v4.2.3 NF at its commit + core/free5gc/patches/<base>.patch (AMF, SMF) +
# core/free5gc/patches/<nf>-tracing.patch, with core/free5gc/otelbootstrap; the binary replaces the one of the base image
# (core/free5gc/images/nf-otel.Dockerfile). The AMF and SMF bases are the local images of build-free5gc-local-images.sh.
# Work tree: build/tracing (git-ignored, recreated at every run). Needs network access to GitHub and the Go proxy.
set -euo pipefail
# shellcheck source-path=SCRIPTDIR source=common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"
declare -A BASE=(
  [amf]=free5gc/amf:v4.2.3-metricsfix [smf]=free5gc/smf:v4.2.3-nwdaf-oam
  [ausf]=free5gc/ausf:v4.2.3 [udm]=free5gc/udm:v4.2.3 [udr]=free5gc/udr:v4.2.3 [pcf]=free5gc/pcf:v4.2.3 )
REV=${OTEL_IMAGE_REV:-otel1}
NFS=("$@"); [[ ${#NFS[@]} -gt 0 ]] || NFS=(amf smf ausf udm udr pcf)
for nf in "${NFS[@]}"; do [[ -n ${BASE[$nf]:-} ]] || { echo "unknown NF $nf (amf smf ausf udm udr pcf)" >&2; exit 1; }; done
W="$ROOT/build/tracing"
rm -rf "$W"
for nf in "${NFS[@]}"; do
  base=${BASE[$nf]}; tag="$REGISTRY/free5gc/$nf:${base##*:}-$REV"
  check_tag "free5gc/$nf" "${base##*:}-$REV"
  prepare_tracing_context "$W" "$nf"
  docker build -q -f "$ROOT/core/free5gc/images/nf-otel.Dockerfile" --build-arg NF="$nf" --build-arg BASE_IMAGE="$base" \
    -t "$tag" "$W" >/dev/null
  publish "$tag" "base=$base ${FREE5GC_REPO[$nf]}=${FREE5GC_COMMIT[$nf]}"
done
