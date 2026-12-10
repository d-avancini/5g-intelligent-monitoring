#!/bin/bash
set -euo pipefail
# Runs collect-anomaly-baseline.py (same options); see services/README.md, "Anomaly calibration".
exec python3 "$(dirname -- "${BASH_SOURCE[0]}")/collect-anomaly-baseline.py" "$@"
