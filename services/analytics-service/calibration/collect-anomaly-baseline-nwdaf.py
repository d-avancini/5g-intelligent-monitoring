#!/usr/bin/env python3
"""Small supplement to collect-anomaly-baseline.py: polls the NWDAF ABNORMAL_BEHAVIOUR (ADS) ratio and its
gate for both cores. Run separately because the ADS engine recomputes over its own fixed internal window
(the last 12 samples, per nwdaf_analyzer.py) -- unlike the metrics/procedure baseline, a long external
polling window does not add resolution here, only more instances of that same internal cycle. Polled in
parallel with the main baseline run (read-only, negligible load) rather than serialized after it.

  ./services/analytics-service/calibration/collect-anomaly-baseline-nwdaf.py [--duration 15m]

Output: baselines/anomaly-baseline-nwdaf/<UTC>/{result.json, samples.json} (git-ignored).
"""
import argparse
import json
import math
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

R = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from tracelib import proxy_json  # noqa: E402
sys.path.insert(0, str(R / 'services/analytics-service'))
import catalog  # noqa: E402
import baseline  # noqa: E402

PROM = ('monitoring-kube-prometheus-prometheus', 9090)
POLL_INTERVAL_S = 20


def prom_instant(q):
    code, body = proxy_json(*PROM, '/api/v1/query', {'query': q})
    if code != 0 or not body or body.get('status') != 'success':
        return None
    result = body.get('data', {}).get('result') or []
    if not result:
        return None
    try:
        v = float(result[0]['value'][1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    return None if (math.isnan(v) or math.isinf(v)) else v


# Canonical implementation lives in services/analytics-service/baseline.py, imported (not duplicated).
stats_of = baseline.distribution_stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--duration', default='15m')
    args = ap.parse_args()
    m = re.fullmatch(r'(\d+)([sm])', args.duration)
    duration_s = int(m.group(1)) * (60 if m.group(2) == 'm' else 1)

    ts = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    out = R / 'baselines/anomaly-baseline-nwdaf' / ts
    out.mkdir(parents=True)
    print(f'Evidence: {out}', flush=True)

    samples = {core: {'ratio': [], 'gate': []} for core in ('free5gc', 'oai')}
    t_end = time.time() + duration_s
    n = 0
    while time.time() < t_end:
        for core in ('free5gc', 'oai'):
            ratio = prom_instant(catalog.q_nwdaf_abnormal_behaviour_ratio(core))
            gate = prom_instant(catalog.q_nwdaf_abnormal_behaviour_gate(core))
            samples[core]['ratio'].append(ratio)
            samples[core]['gate'].append(gate)
        n += 1
        remaining = t_end - time.time()
        if remaining > 0:
            time.sleep(min(POLL_INTERVAL_S, remaining))
    print(f'{n} poll iterations done', flush=True)

    result = {'timestamp_utc': ts, 'duration_s': duration_s, 'poll_interval_s': POLL_INTERVAL_S,
              'note': 'ADS ratio recomputes over its own fixed internal window (last 12 samples per '
                      'nwdaf_analyzer.py); this polls that same recomputing value repeatedly rather than '
                      'deriving a new external windowing scheme.',
              'stats': {core: {'ratio': stats_of(v['ratio']), 'gate_available_fraction':
                               (sum(1 for g in v['gate'] if g == 1) / len(v['gate'])) if v['gate'] else 0.0}
                        for core, v in samples.items()},
              'raw_samples': samples}
    (out / 'result.json').write_text(json.dumps(result, indent=2, default=str))
    print(f'REPORT: {out / "result.json"}', flush=True)


if __name__ == '__main__':
    main()
