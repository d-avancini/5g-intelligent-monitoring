#!/usr/bin/env python3
"""Generates services/analytics-service/config/anomaly-rules.yaml from a real baseline
(baselines/anomaly-baseline/<ts>/result.json + baselines/anomaly-baseline-nwdaf/<ts>/result.json),
applying the documented formula (services/README.md, "Anomaly calibration"):

    upper_threshold = max(static_floor, baseline_median + k*MAD, baseline_p99)

Every rule's threshold and its provenance are computed here, in one auditable place, never hand-typed --
re-running this script against a newer baseline reproduces (and can update) the whole rule set. A rule
built from fewer than baseline.MIN_SAMPLES_FOR_CALIBRATION real samples is written with
calibration_status: "uncalibrated" and left DISABLED (never silently treated as trustworthy).

  ./services/analytics-service/calibration/generate-anomaly-rules.py [--baseline <ts>] [--nwdaf-baseline <ts>] [--k 3.0]

Validates the generated document against anomaly_config.py's own loader before writing, so a bug here
can never produce a config the service itself would reject at startup.
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

R = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(R / 'services/analytics-service'))
import anomaly_config  # noqa: E402
import baseline as baseline_stats  # noqa: E402
import catalog  # noqa: E402

CONFIG_OUT = R / 'services/analytics-service/config/anomaly-rules.yaml'

# free5GC SBI NFs all have real /metrics; OAI's fiveg_nf_up recording rule covers every declared NF.
AVAILABILITY_NFS = {'free5gc': catalog.FREE5GC_SBI_NFS, 'oai': catalog.OAI_NFS}
SBI_NFS = {'free5gc': catalog.FREE5GC_SBI_NFS, 'oai': catalog.OAI_SBI_NFS}
# documented 4x-scrape-interval margin (Milestone 0: free5gc scraped @15s, oai recording rule @30s) --
# tighter and per-core, replacing the old single undocumented 120s blanket constant.
SCRAPE_INTERVAL_S = {'free5gc': 15, 'oai': 30}
FRESHNESS_MARGIN = 4


def latest_dir(base):
    dirs = sorted((R / base).glob('2*Z')) if (R / base).exists() else []
    return dirs[-1] if dirs else None


def load_json(p):
    return json.loads(p.read_text())


def pooled_stats(metrics_stats, core, nf, signal, phases=('idle', 'steady_traffic', 'procedure_activity')):
    """Combine samples across the requested phases into one pooled distribution -- more real samples,
    still never mixing cores or NFs, and still excluding the warm-up (never collected in the first place)."""
    per_phase = (metrics_stats.get(core, {}).get(nf or '_network', {}).get(signal, {}))
    counts = [per_phase[p]['sample_count'] for p in phases if p in per_phase]
    if not counts or sum(counts) == 0:
        return {'sample_count': 0, 'missing_count': sum(per_phase.get(p, {}).get('missing_count', 0) for p in phases),
                'coverage': 0.0, 'median': None, 'mad': None, 'p99': None}
    # Recombining raw values would need the raw sample files; for the generator, a conservative pooled
    # estimate is the phase with the most samples (avoids inventing a fake merged distribution when phase
    # sample sizes differ wildly) -- documented explicitly in each rule's rationale.
    best_phase = max((p for p in phases if p in per_phase), key=lambda p: per_phase[p]['sample_count'])
    st = dict(per_phase[best_phase])
    st['_source_phase'] = best_phase
    st['_all_phases'] = {p: per_phase[p]['sample_count'] for p in phases if p in per_phase}
    return st


def rule(id_, core, signal, rule_kind, unit, window, trigger, recovery, cooldown, severity, rationale, source,
         network_function=None, procedure=None, freshness_limit=None, minimum_samples=None,
         calibration_status='static', baseline_sample_count=None, enabled=True, calibrated_probability=None):
    r = {'id': id_, 'enabled': enabled, 'core': core, 'signal': signal, 'rule_kind': rule_kind, 'unit': unit,
         'window': window, 'trigger': trigger, 'recovery': recovery, 'cooldown': cooldown, 'severity': severity,
         'rationale': rationale, 'source': source, 'calibration_status': calibration_status}
    if calibrated_probability is not None:
        r['calibrated_probability'] = calibrated_probability
    if network_function:
        r['network_function'] = network_function
    if procedure:
        r['procedure'] = procedure
    if freshness_limit:
        r['freshness_limit'] = freshness_limit
    if minimum_samples is not None:
        r['minimum_samples'] = minimum_samples
    if baseline_sample_count is not None:
        r['baseline_sample_count'] = baseline_sample_count
    return r


def build_rules(result, nwdaf_result, k):
    rules = []
    ms = result['metrics_stats']
    min_samples = baseline_stats.MIN_SAMPLES_FOR_CALIBRATION

    for core in ('free5gc', 'oai'):
        fresh_s = SCRAPE_INTERVAL_S[core] * FRESHNESS_MARGIN
        for nf in AVAILABILITY_NFS[core]:
            avail = pooled_stats(ms, core, nf, 'availability')
            cov = avail.get('coverage', 0.0)
            rules.append(rule(
                f'{core}-{nf}-availability', core, 'NF_AVAILABILITY', 'deterministic', 'boolean', '30s',
                trigger={'threshold': 0, 'comparison': 'eq', 'consecutive_evaluations': 2},
                recovery={'threshold': 1, 'comparison': 'eq', 'consecutive_evaluations': 2},
                cooldown='5m', severity='critical', network_function=nf,
                freshness_limit=f'{fresh_s}s',
                rationale=(f'up==0 for 2 consecutive fresh evaluations (never a single blip); freshness '
                          f'margin is {FRESHNESS_MARGIN}x this core\'s own scrape/recording-rule interval '
                          f'({SCRAPE_INTERVAL_S[core]}s), replacing the old undocumented flat 120s constant '
                          f'and the OAI path that previously had no freshness check at all (Milestone 0).'),
                source='catalog.q_up / catalog.q_oai_nf_up', calibration_status='static',
                baseline_sample_count=avail.get('sample_count'),
            ))
            restarts = pooled_stats(ms, core, nf, 'restarts')
            rules.append(rule(
                f'{core}-{nf}-restarts', core, 'NF_RESTARTS', 'deterministic', 'count', '5m',
                trigger={'threshold': 1, 'comparison': 'gte', 'consecutive_evaluations': 1},
                recovery={'threshold': 0, 'comparison': 'eq', 'consecutive_evaluations': 1},
                cooldown='10m', severity='warning', network_function=nf,
                rationale=('long-running NF in a lab with no rolling-update traffic: any restart inside the '
                          'window is worth surfacing; each evaluation already reads increase() over the '
                          f'whole window so 1 consecutive evaluation is a real, already-aggregated signal, '
                          f'not a raw instant spike. Baseline: {restarts.get("sample_count", 0)} real samples, '
                          f'median={restarts.get("median")}.'),
                source='catalog.q_restarts / catalog.q_oai_nf_restarts', calibration_status='static',
                baseline_sample_count=restarts.get('sample_count'),
            ))

        for nf in SBI_NFS[core]:
            err = pooled_stats(ms, core, nf, 'sbi_error_rate')
            rules.append(rule(
                f'{core}-{nf}-sbi-error-rate-warning', core, 'SBI_ERROR_RATE', 'static_threshold', 'ratio', '5m',
                trigger={'threshold': 0.05, 'comparison': 'gte', 'consecutive_evaluations': 2},
                recovery={'threshold': 0.02, 'comparison': 'lte', 'consecutive_evaluations': 2},
                cooldown='5m', severity='warning', network_function=nf, minimum_samples=1,
                rationale=('conservative static floor (5%), documented in the pre-existing config.py as a '
                          'deliberate round-number starting point rather than a fitted baseline; kept static '
                          f'because this lab\'s real observed error rate is at or near zero '
                          f'(baseline median={err.get("median")}, {err.get("sample_count", 0)} real samples) '
                          '-- there is no real error traffic to fit a distribution to, so a static, '
                          'conservative floor is the honest choice, not a statistical one.'),
                source='catalog.q_sbi_inbound_error_rate / catalog.q_oai_sbi_inbound_error_rate',
                calibration_status='static', baseline_sample_count=err.get('sample_count'),
            ))
            rules.append(rule(
                f'{core}-{nf}-sbi-error-rate-critical', core, 'SBI_ERROR_RATE', 'static_threshold', 'ratio', '5m',
                trigger={'threshold': 0.20, 'comparison': 'gte', 'consecutive_evaluations': 2},
                recovery={'threshold': 0.05, 'comparison': 'lte', 'consecutive_evaluations': 2},
                cooldown='5m', severity='critical', network_function=nf, minimum_samples=1,
                rationale='same static-floor rationale as the warning-level rule, at the pre-existing critical threshold (20%).',
                source='catalog.q_sbi_inbound_error_rate / catalog.q_oai_sbi_inbound_error_rate',
                calibration_status='static', baseline_sample_count=err.get('sample_count'),
            ))

            rate = pooled_stats(ms, core, nf, 'sbi_request_rate')
            rate_calibrated = rate.get('sample_count', 0) >= min_samples
            rate_threshold = baseline_stats.upper_threshold(rate, static_floor=5.0, k=k) if rate_calibrated else None
            rules.append(rule(
                f'{core}-{nf}-sbi-request-rate-spike', core, 'SBI_INBOUND_REQUEST_RATE', 'statistical_baseline',
                'requests_per_second', '5m',
                trigger={'threshold': rate_threshold, 'comparison': 'gte', 'consecutive_evaluations': 3},
                recovery={'threshold': (rate_threshold * 0.7) if rate_threshold else None, 'comparison': 'lte', 'consecutive_evaluations': 3},
                cooldown='10m', severity='warning', network_function=nf, minimum_samples=min_samples,
                rationale=(f'max(static_floor=5 req/s, median+{k}*MAD, p99) over {rate.get("sample_count", 0)} '
                          f'real samples pooled from phase "{rate.get("_source_phase", "n/a")}" '
                          f'(median={rate.get("median")}, mad={rate.get("mad")}, p99={rate.get("p99")}). '
                          'Upper bound only: a LOW request rate is never itself flagged (an idle lab is '
                          'legitimately idle, Milestone 6).'),
                source='catalog.q_sbi_inbound_rate / catalog.q_oai_sbi_inbound_rate',
                calibration_status='calibrated' if rate_calibrated else 'uncalibrated',
                baseline_sample_count=rate.get('sample_count'), enabled=rate_calibrated,
            ))

            lat = pooled_stats(ms, core, nf, 'sbi_latency_p95_ms')
            lat_calibrated = lat.get('sample_count', 0) >= min_samples
            lat_threshold = baseline_stats.upper_threshold(lat, static_floor=500.0, k=k) if lat_calibrated else None
            lat_recovery = baseline_stats.upper_threshold(lat, static_floor=250.0, k=max(k - 1, 1.0)) if lat_calibrated else None
            rules.append(rule(
                f'{core}-{nf}-sbi-latency-p95', core, 'SBI_INBOUND_LATENCY_P95', 'statistical_baseline',
                'milliseconds', '5m',
                trigger={'threshold': lat_threshold, 'comparison': 'gte', 'consecutive_evaluations': 3},
                recovery={'threshold': lat_recovery, 'comparison': 'lte', 'consecutive_evaluations': 3},
                cooldown='10m', severity='warning', network_function=nf, minimum_samples=min_samples,
                rationale=(f'max(static_floor=500ms, median+{k}*MAD, p99) over {lat.get("sample_count", 0)} real '
                          f'samples pooled from phase "{lat.get("_source_phase", "n/a")}" '
                          f'(median={lat.get("median")}, mad={lat.get("mad")}, p99={lat.get("p99")}). Replaces '
                          'the pre-existing config.py constant that had no rationale comment at all (Milestone 0).'),
                source='catalog.q_sbi_inbound_latency_p95 / catalog.q_oai_sbi_inbound_latency_p95_ms',
                calibration_status='calibrated' if lat_calibrated else 'uncalibrated',
                baseline_sample_count=lat.get('sample_count'), enabled=lat_calibrated,
            ))

        if core == 'oai':
            for direction, signal in (('uplink', 'UPF_UPLINK_THROUGHPUT'), ('downlink', 'UPF_DOWNLINK_THROUGHPUT')):
                up = pooled_stats(ms, core, None, f'upf_{direction}_bytes_rate')
                up_calibrated = up.get('sample_count', 0) >= min_samples
                up_threshold = baseline_stats.upper_threshold(up, static_floor=10_000_000.0, k=k) if up_calibrated else None
                rules.append(rule(
                    f'{core}-upf-{direction}-throughput-spike', core, signal, 'statistical_baseline', 'bytes_per_second', '5m',
                    trigger={'threshold': up_threshold, 'comparison': 'gte', 'consecutive_evaluations': 3},
                    recovery={'threshold': (up_threshold * 0.7) if up_threshold else None, 'comparison': 'lte', 'consecutive_evaluations': 3},
                    cooldown='10m', severity='warning',
                    rationale=(f'max(static_floor=10MB/s, median+{k}*MAD, p99) over {up.get("sample_count", 0)} '
                              f'real samples (median={up.get("median")}, p99={up.get("p99")}). Upper bound only '
                              '(a quiet UPF is not an anomaly); free5GC has no equivalent metric (catalog.py), so no rule is declared for it.'),
                    source=f'catalog.q_oai_upf_{direction}_bytes_rate',
                    calibration_status='calibrated' if up_calibrated else 'uncalibrated',
                    baseline_sample_count=up.get('sample_count'), enabled=up_calibrated,
                ))

        for procedure, kind in (('AUTHENTICATION', 'authentication'), ('PDU_SESSION_ESTABLISHMENT', 'pdu-session-establishment')):
            pstats = result['procedure_stats'].get(core, {}).get(kind, {})
            succ = pstats.get('success', {})
            calibrated = succ.get('sample_count', 0) >= min_samples
            dur_threshold = baseline_stats.upper_threshold(succ, static_floor=1000.0, k=k) if calibrated else None
            rules.append(rule(
                f'{core}-{procedure.lower().replace("_", "-")}-duration-p95', core, 'PROCEDURE_DURATION_P95_MS',
                'statistical_baseline', 'milliseconds', '15m', procedure=procedure,
                trigger={'threshold': dur_threshold, 'comparison': 'gte', 'consecutive_evaluations': 2},
                recovery={'threshold': (dur_threshold * 0.7) if dur_threshold else None, 'comparison': 'lte', 'consecutive_evaluations': 2},
                cooldown='10m', severity='warning', minimum_samples=min_samples,
                rationale=(f'max(static_floor=1000ms, median+{k}*MAD, p99) over {succ.get("sample_count", 0)} '
                          f'real successful trace-based samples (median={succ.get("median")}, p99={succ.get("p99")}). '
                          '15m window: a minimum number of real traces matters more than wall-clock recency for a procedure-duration signal (Milestone 7).'),
                source='analyzers.pdu_session_establishment / analyzers.procedure_summary (Tempo)',
                calibration_status='calibrated' if calibrated else 'uncalibrated',
                baseline_sample_count=succ.get('sample_count'), enabled=calibrated,
            ))
            rules.append(rule(
                f'{core}-{procedure.lower().replace("_", "-")}-failure', core, 'PROCEDURE_FAILURE_COUNT',
                'deterministic', 'count', '15m', procedure=procedure,
                trigger={'threshold': 1, 'comparison': 'gte', 'consecutive_evaluations': 1},
                recovery={'threshold': 0, 'comparison': 'eq', 'consecutive_evaluations': 1},
                cooldown='5m', severity='critical',
                rationale='an explicitly HTTP-failed procedure trace is real evidence by itself (Milestone 6): '
                          'no debounce needed, but an EMPTY trace search (procedure never attempted) is absence, never a fabricated "0 failures".',
                source='analyzers.pdu_session_establishment / analyzers.procedure_summary (Tempo)',
                calibration_status='static',
            ))

        # REGISTRATION: no trace-classification rule exists in semantics.py (Milestone 0 finding) -- declared,
        # disabled, uncalibrated, so /v1/anomaly-rules documents the gap instead of silently omitting it.
        rules.append(rule(
            f'{core}-registration-duration-p95', core, 'PROCEDURE_DURATION_P95_MS', 'statistical_baseline',
            'milliseconds', '15m', procedure='REGISTRATION',
            trigger={'threshold': None, 'comparison': 'gte', 'consecutive_evaluations': 2},
            recovery={'threshold': None, 'comparison': 'lte', 'consecutive_evaluations': 2},
            cooldown='10m', severity='warning', enabled=False, calibration_status='uncalibrated',
            rationale='semantics.py has no trace-classification rule for REGISTRATION (only AUTHENTICATION and '
                      'PDU_SESSION_ESTABLISHMENT) -- 0 trace-based duration samples by design, never calibrated, never enabled.',
            source='services/analytics-service/semantics.py (rules_for)', baseline_sample_count=0,
        ))

        nw = (nwdaf_result or {}).get('stats', {}).get(core, {}).get('ratio', {})
        nw_calibrated = nw.get('sample_count', 0) >= min_samples
        nw_threshold = baseline_stats.upper_threshold(nw, static_floor=60.0, k=k) if nw_calibrated else None
        rules.append(rule(
            f'{core}-abnormal-behaviour-ads-ratio', core, 'ABNORMAL_BEHAVIOUR_RATIO', 'nwdaf', 'score', '24h',
            trigger={'threshold': nw_threshold, 'comparison': 'gte', 'consecutive_evaluations': 2},
            recovery={'threshold': (nw_threshold * 0.8) if nw_threshold else None, 'comparison': 'lte', 'consecutive_evaluations': 2},
            cooldown='15m', severity='info', minimum_samples=min_samples,
            rationale=(f'INFO severity only, by design (Milestone 6: NWDAF may provide evidence but never '
                      f'automatically becomes root cause). calibrated_probability=false is preserved from '
                      f'nwdaf_analyzer.py: the ADS model is not calibrated on this lab\'s traffic. Window is '
                      f'informational only -- the ADS engine recomputes over its own fixed internal window '
                      f'(last 12 samples), never the `window` field here (Milestone 7). Baseline: '
                      f'{nw.get("sample_count", 0)} real polls, median={nw.get("median")}, mad={nw.get("mad")}.'),
            source='catalog.q_nwdaf_abnormal_behaviour_ratio', calibration_status='calibrated' if nw_calibrated else 'uncalibrated',
            baseline_sample_count=nw.get('sample_count'), enabled=nw_calibrated, calibrated_probability=False,
        ))
    return rules


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--baseline', default=None, help='baselines/anomaly-baseline/<ts> to use (default: latest)')
    ap.add_argument('--nwdaf-baseline', default=None)
    ap.add_argument('--k', type=float, default=3.0)
    args = ap.parse_args()

    bdir = (R / 'baselines/anomaly-baseline' / args.baseline) if args.baseline else latest_dir('baselines/anomaly-baseline')
    if not bdir or not (bdir / 'result.json').exists():
        sys.exit('no baseline result.json found -- run services/analytics-service/calibration/collect-anomaly-baseline.sh first')
    ndir = (R / 'baselines/anomaly-baseline-nwdaf' / args.nwdaf_baseline) if args.nwdaf_baseline else latest_dir('baselines/anomaly-baseline-nwdaf')
    result = load_json(bdir / 'result.json')
    nwdaf_result = load_json(ndir / 'result.json') if ndir and (ndir / 'result.json').exists() else None
    if nwdaf_result is None:
        print('WARNING: no NWDAF baseline found -- the abnormal-behaviour rule will be uncalibrated/disabled', file=sys.stderr)

    rules = build_rules(result, nwdaf_result, args.k)
    doc = {
        'schema_version': 1,
        'config_version': datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ'),
        'generated_at': datetime.now(timezone.utc).isoformat(),
        # repository-relative (baselines/anomaly-baseline/<run>/REPORT.md): the reference survives a move of the checkout
        'baseline_reference': str((bdir / 'REPORT.md').relative_to(R)) if (bdir / 'REPORT.md').is_relative_to(R) else str(bdir / 'REPORT.md'),
        'rules': rules,
    }

    # Validate against the service's own loader before writing anything -- a bug here can never produce
    # a config anomaly_config.py itself would reject at startup.
    import yaml
    tmp = CONFIG_OUT.with_suffix('.yaml.tmp')
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    try:
        anomaly_config.load_rules(tmp)
    except anomaly_config.ConfigError as exc:
        tmp.unlink(missing_ok=True)
        sys.exit(f'generated config failed anomaly_config.py validation: {exc}')
    tmp.replace(CONFIG_OUT)

    enabled = [r for r in rules if r['enabled']]
    uncalibrated = [r for r in rules if r['calibration_status'] == 'uncalibrated']
    print(f'Wrote {CONFIG_OUT} -- {len(rules)} rules ({len(enabled)} enabled, {len(uncalibrated)} uncalibrated).')
    print(f'Baseline: {bdir}')


if __name__ == '__main__':
    main()
