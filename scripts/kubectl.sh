#!/usr/bin/env bash
set -euo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
export KUBECONFIG="$ROOT/.kube/config"
export K3S_CONFIG_FILE=/dev/null
exec kubectl "$@"
