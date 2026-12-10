#!/usr/bin/env bash
# Fetches the Helm charts of the two 5G cores into charts/ (git-ignored), used by scripts/start.sh (setup/README.md):
#   charts/free5gc-helm   https://github.com/free5gc/free5gc-helm            commit 6f67ec11512e8c6b4eb6b3237f46e71fec5bdda2
#   charts/oai-cn5g-fed   https://github.com/OPENAIRINTERFACE/oai-cn5g-fed   tag v2.2.1 (3beb7e3582ada946f230bf4271673733eb1c4818)
#                         + core/oai/chart.patch (oai-5g-basic/config.yaml, mysql/initialization/oai_db-basic.sql),
#                         then `helm dependency update` of ci-scripts/charts/oai-5g-basic (local file:// subcharts).
# A tree already at the expected commit with no local change is kept; any other tree is fetched again.
#   ./setup/fetch-charts.sh          (needs git, helm 3 on the PATH or HELM=<path>, and network access to GitHub)
set -euo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
H=${HELM:-helm}
D="$ROOT/charts"
F5_URL=https://github.com/free5gc/free5gc-helm.git
F5_COMMIT=6f67ec11512e8c6b4eb6b3237f46e71fec5bdda2
OAI_URL=https://github.com/OPENAIRINTERFACE/oai-cn5g-fed.git
OAI_TAG=v2.2.1
OAI_COMMIT=3beb7e3582ada946f230bf4271673733eb1c4818
OAI_BASIC=ci-scripts/charts/oai-5g-basic
command -v "$H" >/dev/null || { echo "helm not found on the PATH (set HELM=/path/to/helm)" >&2; exit 1; }
mkdir -p "$D"

# free5GC: clean tree at the commit
T="$D/free5gc-helm"
if [[ -d $T/.git && $(git -C "$T" rev-parse HEAD) == "$F5_COMMIT" && -z $(git -C "$T" status --porcelain) ]]; then
  echo "charts/free5gc-helm already at $F5_COMMIT"
else
  rm -rf "$T"
  git clone -q "$F5_URL" "$T"
  git -C "$T" -c advice.detachedHead=false checkout -q "$F5_COMMIT"
  echo "charts/free5gc-helm fetched at $F5_COMMIT"
fi

# OAI CN5G: the tag, the local chart changes, the packaged subcharts (the SQL change lands in mysql-*.tgz)
T="$D/oai-cn5g-fed"
expected_status=$(printf ' M ci-scripts/charts/mysql/initialization/oai_db-basic.sql\n M %s/config.yaml\n?? %s/Chart.lock\n?? %s/charts/' \
  "$OAI_BASIC" "$OAI_BASIC" "$OAI_BASIC")
if [[ -d $T/.git && $(git -C "$T" rev-parse HEAD) == "$OAI_COMMIT" && "$(git -C "$T" status --porcelain)" == "$expected_status" ]] \
   && git -C "$T" apply --reverse --check "$ROOT/core/oai/chart.patch" 2>/dev/null; then
  echo "charts/oai-cn5g-fed already at $OAI_TAG with core/oai/chart.patch"
else
  rm -rf "$T"
  git -c advice.detachedHead=false clone -q --depth 1 --branch "$OAI_TAG" "$OAI_URL" "$T"
  [[ $(git -C "$T" rev-parse HEAD) == "$OAI_COMMIT" ]] || { echo "tag $OAI_TAG is not commit $OAI_COMMIT" >&2; exit 1; }
  git -C "$T" apply "$ROOT/core/oai/chart.patch"
  "$H" dependency update "$T/$OAI_BASIC" >/dev/null
  echo "charts/oai-cn5g-fed fetched at $OAI_TAG, core/oai/chart.patch applied, subcharts packaged"
fi
