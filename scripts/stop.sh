#!/usr/bin/env bash
# Reversible pause of the whole platform (scripts/README.md): scales the workloads to zero and saves the replica counts
# in .state/ (git-ignored), from which scripts/start.sh resumes. Never runs helm uninstall and never deletes
# namespaces, PVCs or PVs. Order: OAI NWDAF (nwdaf-oai), OAI group (oai5gc, ran-oai), free5GC group (ran, nwdaf,
# free5gc, observability). A group that is already paused is skipped.
#
#   ./scripts/stop.sh [--plan]
set -euo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
export KUBECONFIG="$ROOT/.kube/config"
STATE="$ROOT/.state"
LIB="$ROOT/scripts/lib"

if [[ -f "$STATE/nwdaf-oai/stopped-workloads.json" ]]; then echo 'nwdaf-oai already paused'
else python3 "$LIB/oai5gc-workloads.py" stop --group nwdaf-oai "$@"; fi
if [[ -f "$STATE/oai5gc/stopped-workloads.json" ]]; then echo 'oai5gc + ran-oai already paused'
else python3 "$LIB/oai5gc-workloads.py" stop --group oai5gc "$@"; fi
if [[ -f "$STATE/stopped-workloads.json" ]]; then echo 'free5GC group already paused'
else python3 "$LIB/workloads.py" stop "$@"; fi
