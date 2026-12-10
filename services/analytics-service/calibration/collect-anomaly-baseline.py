#!/usr/bin/env python3
"""Collects a REAL, reproducible baseline for anomaly-detection calibration (services/README.md, "Anomaly calibration").

  ./services/analytics-service/calibration/collect-anomaly-baseline.sh [--warmup 5m] [--idle 15m] [--steady 17m] [--procedure 23m]

Runs for real wall-clock time (default ~60 minutes total): a warm-up excluded from stats, then three
profiles (idle, steady_traffic, procedure_activity) polled at a fixed interval against the exact same
PromQL queries catalog.py uses at runtime (imported directly, never re-derived), plus real procedure
traces pulled from the live analytics-service `/v1/procedures` API. No synthetic/fake samples: every
value is either a real Prometheus/analytics-service response or explicitly recorded as missing.

Evidence: baselines/anomaly-baseline/<UTC>/{REPORT.md,result.json,metadata.json,free5gc/,oai/,metrics/,
procedures/,traces/,samples/}. Raw per-poll samples live under samples/ (baselines/ is git-ignored).
"""
import argparse
import json
import math
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

R = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from tracelib import kc, kjson, proxy_json, restart_oai_ue, sh, ue_status, wait_ue  # noqa: E402
sys.path.insert(0, str(R / 'services/analytics-service'))
import catalog  # noqa: E402
import baseline  # noqa: E402

NS = 'observability'
PROM = ('monitoring-kube-prometheus-prometheus', 9090)
SVC = ('analytics-service', 8080)
POLL_INTERVAL_S = 20
METRICS_WINDOW = '5m'   # window used for rate()/increase()-based catalog.py queries during polling

# Documented, not measured live (Milestone 0 finding): free5GC native metrics are scraped every 15s
# (observability/service-monitors.yaml); OAI's fiveg_nf_* recording rule and UPF sidecar are evaluated/scraped
# every 30s (scripts/render/render-oai-metrics.py). Recorded in metadata.json for the record.
SCRAPE_INTERVAL_S = {'free5gc': 15, 'oai': 30}

OUT = None
samples = {}   # (core, nf_or_None, signal, phase) -> [ {t, value_or_None} ]
metadata = {'restarts': [], 'warnings': []}


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def save(rel, content):
    p = OUT / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content if isinstance(content, str) else json.dumps(content, indent=2, default=str))
    return p


def log(msg):
    print(f'[{now_iso()}] {msg}', flush=True)


def prom_instant(q):
    """One real Prometheus value, or None (absent series / non-finite / backend error) -- never a fake 0."""
    try:
        code, body = proxy_json(*PROM, '/api/v1/query', {'query': q})
    except subprocess.TimeoutExpired:
        return None
    if code != 0 or not body or body.get('status') != 'success':
        return None
    result = body.get('data', {}).get('result') or []
    if not result:
        return None
    try:
        v = float(result[0]['value'][1])
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    if math.isnan(v) or math.isinf(v):
        return None
    return v


def v1_get(path, params=None):
    try:
        code, body = proxy_json(*SVC, path, params)
    except subprocess.TimeoutExpired:
        return None
    return body if code == 0 else None


def record(core, nf, signal, phase, value):
    key = (core, nf, signal, phase)
    samples.setdefault(key, []).append({'t': now_iso(), 'value': value})


def poll_once(phase):
    """One real round of every signal, every core, every relevant NF."""
    for core, nfs in (('free5gc', catalog.FREE5GC_NFS), ('oai', catalog.OAI_NFS)):
        for nf in nfs:
            up_q = catalog.q_up(core, nf) if core == 'free5gc' else catalog.q_oai_nf_up(nf)
            record(core, nf, 'availability', phase, prom_instant(up_q))
            restarts_q = catalog.q_restarts(core, nf, METRICS_WINDOW) if core == 'free5gc' else catalog.q_oai_nf_restarts(nf, METRICS_WINDOW)
            record(core, nf, 'restarts', phase, prom_instant(restarts_q))
            if core == 'free5gc':
                ts = prom_instant(catalog.q_up_timestamp(core, nf))
                record(core, nf, 'freshness_age_s', phase, (time.time() - ts) if ts is not None else None)
            # oai has no freshness-equivalent query in catalog.py today (Milestone 0 finding #4) -- not polled.
        sbi_nfs = catalog.FREE5GC_SBI_NFS if core == 'free5gc' else catalog.OAI_SBI_NFS
        for nf in sbi_nfs:
            if core == 'free5gc':
                rate_q, err_q, lat_q = (catalog.q_sbi_inbound_rate(core, nf, METRICS_WINDOW),
                                        catalog.q_sbi_inbound_error_rate(core, nf, METRICS_WINDOW),
                                        catalog.q_sbi_inbound_latency_p95(core, nf, METRICS_WINDOW))
                lat_unit_convert = 1000.0   # seconds -> ms, matching metrics_analyzer.py's own conversion
            else:
                rate_q, err_q, lat_q = (catalog.q_oai_sbi_inbound_rate(nf, METRICS_WINDOW),
                                        catalog.q_oai_sbi_inbound_error_rate(nf, METRICS_WINDOW),
                                        catalog.q_oai_sbi_inbound_latency_p95_ms(nf, METRICS_WINDOW))
                lat_unit_convert = 1.0
            rate = prom_instant(rate_q)
            err = prom_instant(err_q)
            record(core, nf, 'sbi_request_rate', phase, rate)
            # error rate as a fraction of rate, exactly as metrics_analyzer.py computes it; only when rate>0
            # (rate==0 means no traffic in the window -- not a 0% error rate, genuinely no signal).
            record(core, nf, 'sbi_error_rate', phase, (err / rate) if (rate is not None and rate > 0 and err is not None) else None)
            lat = prom_instant(lat_q)
            record(core, nf, 'sbi_latency_p95_ms', phase, (lat * lat_unit_convert) if lat is not None else None)
    record('free5gc', None, 'registered_ues', phase, prom_instant(catalog.q_registered_ues('free5gc')))
    record('free5gc', None, 'active_pdu_sessions', phase, prom_instant(catalog.q_active_pdu_sessions('free5gc')))
    record('oai', None, 'upf_uplink_bytes_rate', phase, prom_instant(catalog.q_oai_upf_uplink_bytes_rate(METRICS_WINDOW)))
    record('oai', None, 'upf_downlink_bytes_rate', phase, prom_instant(catalog.q_oai_upf_downlink_bytes_rate(METRICS_WINDOW)))


def run_phase(name, duration_s, extra_action=None):
    log(f'--- phase {name}: {duration_s}s ---')
    t_start = time.time()
    t_end = t_start + duration_s
    iterations = 0
    action_done = set()   # keyed by list INDEX -- trigger_frac alone collides when two actions share a fraction
    while time.time() < t_end:
        t_iter = time.time()
        poll_once(name)
        iterations += 1
        if extra_action:
            frac = (time.time() - t_start) / duration_s
            for idx, (trigger_frac, fn, label) in enumerate(extra_action):
                if idx not in action_done and frac >= trigger_frac:
                    action_done.add(idx)
                    log(f'  triggering {label} at {frac:.0%} of phase {name}')
                    fn()
        elapsed_iter = time.time() - t_iter
        remaining = t_end - time.time()
        if remaining <= 0:
            break
        time.sleep(min(POLL_INTERVAL_S, max(0.0, remaining)) if elapsed_iter < POLL_INTERVAL_S else 0.5)
    log(f'--- phase {name} done: {iterations} poll iterations in {time.time() - t_start:.0f}s ---')
    return {'name': name, 'duration_s': duration_s, 'iterations': iterations,
            'started_at': datetime.fromtimestamp(t_start, tz=timezone.utc).isoformat(),
            'ended_at': now_iso()}


# ---- steady_traffic: real user-plane ping on the already-connected UE of each core, no restart ---------
def ping_steady():
    for ns, deploy, imsi in (('ran', 'ue001', 'imsi-208930000000001'), ('ran-oai', 'ue001-oai', 'imsi-208930000000001')):
        r = kc('exec', '-n', ns, f'deploy/{deploy}', '--', 'ping', '-I', 'uesimtun0', '-c', '3', '-W', '3', '1.1.1.1')
        ok = 'received' in r.stdout
        metadata.setdefault('steady_pings', []).append({'t': now_iso(), 'ns': ns, 'deploy': deploy, 'ok': ok,
                                                          'detail': r.stdout[-150:] if ok else (r.stdout + r.stderr)[-150:]})
        if not ok:
            metadata['warnings'].append(f'steady_traffic ping on {ns}/{deploy} did not report received packets')


# ---- procedure_activity: controlled, real UE restarts (registration + auth + PDU session establishment) -
def restart_ue(ns, deploy, imsi, sessions=1):
    t0 = now_iso()
    if ns == 'ran-oai':
        restart_ok = restart_oai_ue().returncode == 0     # deregister normal + rollout restart (scripts/README.md, "OAI UE")
    else:
        r = kc('rollout', 'restart', f'deployment/{deploy}', '-n', ns)
        restart_ok = r.returncode == 0
        kc('rollout', 'status', f'deployment/{deploy}', '-n', ns, '--timeout=120s')
    ok, ps = wait_ue(ns, deploy, imsi, sessions, timeout=150)
    metadata['restarts'].append({'t': t0, 'ns': ns, 'deploy': deploy, 'imsi': imsi,
                                  'rollout_restart_ok': restart_ok, 'registered_with_pdu_session': ok})
    if not ok:
        metadata['warnings'].append(f'restart_ue({ns}/{deploy}) did not confirm RM-REGISTERED+PS-ACTIVE within timeout')


def procedure_action_free5gc():
    restart_ue('ran', 'ue002', 'imsi-208930000000002', sessions=1)


def procedure_action_oai():
    restart_ue('ran-oai', 'ue001-oai', 'imsi-208930000000001', sessions=1)


# ---- statistics --------------------------------------------------------------------------------------
# Canonical implementation lives in services/analytics-service/baseline.py, imported (not duplicated) so
# the collector and the runtime service always compute median/MAD/IQR/percentiles the same way.
stats_of = baseline.distribution_stats
MIN_SAMPLES = baseline.MIN_SAMPLES_FOR_CALIBRATION   # below this, the corresponding rule is UNCALIBRATED


def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument('--warmup', default='5m')
    ap.add_argument('--idle', default='15m')
    ap.add_argument('--steady', default='17m')
    ap.add_argument('--procedure', default='23m')
    args = ap.parse_args()

    def secs(v):
        m = re.fullmatch(r'(\d+)([sm])', v)
        if not m:
            sys.exit(f'bad duration {v!r}, expected e.g. 5m or 300s')
        n, u = int(m.group(1)), m.group(2)
        return n * (60 if u == 'm' else 1)

    warmup_s, idle_s, steady_s, procedure_s = secs(args.warmup), secs(args.idle), secs(args.steady), secs(args.procedure)

    ts = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    OUT = R / 'baselines/anomaly-baseline' / ts
    OUT.mkdir(parents=True)
    log(f'Evidence: {OUT}')

    commit = subprocess.run(['git', '-C', str(R), 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    metadata['commit'] = commit
    metadata['started_at_utc'] = now_iso()
    metadata['scrape_interval_s'] = SCRAPE_INTERVAL_S
    metadata['poll_interval_s'] = POLL_INTERVAL_S
    metadata['metrics_window'] = METRICS_WINDOW
    metadata['warmup_excluded'] = True

    images = {}
    for ns, label in (('free5gc', 'free5gc'), ('oai5gc', 'oai'), ('observability', 'analytics-service')):
        pods = kjson('get', 'pods', '-n', ns, '-o', 'json').get('items', [])
        images[label] = [{'pod': p['metadata']['name'],
                          'containers': [{'name': cs.get('name'), 'image': cs.get('image'), 'imageID': cs.get('imageID')}
                                        for cs in p['status'].get('containerStatuses', [])]}
                         for p in pods]
    save('metadata-images.json', images)
    metadata['images_recorded_in'] = 'metadata-images.json'

    ue_before = {}
    for ns, deploy, imsi in (('ran', 'ue001', 'imsi-208930000000001'), ('ran', 'ue002', 'imsi-208930000000002'),
                             ('ran', 'ue003', 'imsi-208930000000003'), ('ran-oai', 'ue001-oai', 'imsi-208930000000001')):
        try:
            reg, n, _ = ue_status(ns, deploy, imsi)
        except Exception as exc:  # noqa: BLE001
            reg, n = None, None
            metadata['warnings'].append(f'could not read UE status {ns}/{deploy}: {exc}')
        ue_before[f'{ns}/{deploy}'] = {'registered': reg, 'active_pdu_sessions': n}
    metadata['ue_state_before'] = ue_before

    log(f'warm-up: {warmup_s}s (excluded from stats)')
    time.sleep(warmup_s)

    def checkpoint(tag):
        # Resilience: a 60-minute unattended run can be interrupted -- persist raw samples + metadata
        # after every phase so nothing already collected is lost, instead of only writing at the very end.
        metadata['phases'] = phases_meta
        metadata['checkpoint'] = tag
        metadata['checkpoint_at_utc'] = now_iso()
        save('metadata.json', metadata)
        raw = {f'{c}|{n or "network"}|{s}|{p}': pts for (c, n, s, p), pts in samples.items()}
        save('samples/_checkpoint_raw.json', raw)
        log(f'checkpoint saved after phase {tag} ({sum(len(v) for v in samples.values())} samples so far)')

    phases_meta = []
    phases_meta.append(run_phase('idle', idle_s))
    checkpoint('idle')
    phases_meta.append(run_phase('steady_traffic', steady_s,
                                  extra_action=[(f, ping_steady, 'steady-traffic ping') for f in (0.0, 0.33, 0.66)]))
    checkpoint('steady_traffic')
    phases_meta.append(run_phase('procedure_activity', procedure_s,
                                  extra_action=[(0.05, procedure_action_free5gc, 'free5gc UE restart (ue002)'),
                                                (0.05, procedure_action_oai, 'oai UE restart (ue001-oai)'),
                                                (0.55, procedure_action_free5gc, 'free5gc UE restart (ue002) #2'),
                                                (0.55, procedure_action_oai, 'oai UE restart (ue001-oai) #2')]))
    checkpoint('procedure_activity')
    metadata['phases'] = phases_meta

    ue_after = {}
    for ns, deploy, imsi in (('ran', 'ue001', 'imsi-208930000000001'), ('ran', 'ue002', 'imsi-208930000000002'),
                             ('ran', 'ue003', 'imsi-208930000000003'), ('ran-oai', 'ue001-oai', 'imsi-208930000000001')):
        try:
            reg, n, _ = ue_status(ns, deploy, imsi)
        except Exception as exc:  # noqa: BLE001
            reg, n = None, None
            metadata['warnings'].append(f'could not read UE status {ns}/{deploy}: {exc}')
        ue_after[f'{ns}/{deploy}'] = {'registered': reg, 'active_pdu_sessions': n}
    metadata['ue_state_after'] = ue_after

    log('collecting real procedure traces from the live analytics-service (/v1/procedures)')
    procedure_window = f'{int(idle_s + steady_s + procedure_s + warmup_s) // 60 + 5}m'
    procedures = {}
    for core in ('free5gc', 'oai'):
        procedures[core] = {}
        for kind in ('authentication', 'pdu-session-establishment'):
            body = v1_get('/v1/procedures', {'core': core, 'window': procedure_window, 'kind': kind, 'limit': 200})
            procedures[core][kind] = body
        # registration: no trace-classification rule exists (Milestone 0 finding) -- recorded for
        # transparency but never used to derive a duration threshold (0 trace-based samples by design).
        procedures[core]['registration'] = v1_get('/v1/procedures', {'core': core, 'window': procedure_window,
                                                                      'kind': 'registration', 'limit': 200})
    save('procedures/raw.json', procedures)

    log('computing statistics per (core, nf, signal, phase)')
    metrics_stats = {}
    for (core, nf, signal, phase), pts in samples.items():
        values = [p['value'] for p in pts]
        st = stats_of(values)
        st['uncalibrated'] = st['sample_count'] < MIN_SAMPLES
        metrics_stats.setdefault(core, {}).setdefault(nf or '_network', {}).setdefault(signal, {})[phase] = st
        save(f'samples/{core}__{nf or "network"}__{signal}__{phase}.json', pts)

    proc_stats = {}
    for core in ('free5gc', 'oai'):
        proc_stats[core] = {}
        for kind in ('authentication', 'pdu-session-establishment'):
            body = procedures[core][kind] or {}
            data = (body.get('data') or {})
            procs = data.get('procedures') or (data.get('traces') or {}).get('procedures') or []
            for outcome in ('success', 'failure'):
                durations = [p['duration_ms'] for p in procs if p.get('status') == outcome and isinstance(p.get('duration_ms'), (int, float))]
                st = stats_of(durations)
                st['uncalibrated'] = st['sample_count'] < MIN_SAMPLES
                proc_stats[core].setdefault(kind, {})[outcome] = st
        proc_stats[core]['registration'] = {'note': 'no trace-classification rule exists for REGISTRATION '
                                            '(semantics.py has rules only for AUTHENTICATION and '
                                            'PDU_SESSION_ESTABLISHMENT) -- 0 trace-based duration samples by '
                                            'design, not by data insufficiency. UNCALIBRATED.',
                                            'sample_count': 0, 'uncalibrated': True}
    save('procedures/stats.json', proc_stats)

    for core in ('free5gc', 'oai'):
        save(f'{core}/stats.json', metrics_stats.get(core, {}))

    metadata['ended_at_utc'] = now_iso()
    save('metadata.json', metadata)
    result = {'timestamp_utc': ts, 'commit': commit, 'metadata': metadata,
              'metrics_stats': metrics_stats, 'procedure_stats': proc_stats,
              'min_samples_for_calibration': MIN_SAMPLES}
    save('result.json', result)

    lines = [f'# Baseline anomaly detection — {ts}', '', f'Commit: `{commit}`', '',
             f'Warm-up: {warmup_s}s (escluso). Idle: {idle_s}s. Steady traffic: {steady_s}s. '
             f'Procedure activity: {procedure_s}s. Intervallo di polling: {POLL_INTERVAL_S}s. '
             f'Finestra query rate/increase: {METRICS_WINDOW}.', '',
             '## Segnali metrici (per core/NF/segnale/profilo)', '',
             '| Core | NF | Segnale | Profilo | Campioni | Mancanti | Copertura | Mediana | MAD | IQR | p95 | p99 | UNCALIBRATED |',
             '|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|']
    for core, nfs in sorted(metrics_stats.items()):
        for nf, signals in sorted(nfs.items()):
            for signal, phases in sorted(signals.items()):
                for phase, st in sorted(phases.items()):
                    lines.append('| %s | %s | %s | %s | %d | %d | %.2f | %s | %s | %s | %s | %s | %s |' % (
                        core, nf, signal, phase, st['sample_count'], st['missing_count'], st['coverage'],
                        f"{st['median']:.3f}" if st['median'] is not None else '—',
                        f"{st['mad']:.3f}" if st['mad'] is not None else '—',
                        f"{st['iqr']:.3f}" if st['iqr'] is not None else '—',
                        f"{st['p95']:.3f}" if st['p95'] is not None else '—',
                        f"{st['p99']:.3f}" if st['p99'] is not None else '—',
                        'sì' if st['uncalibrated'] else 'no'))
    lines += ['', '## Durata procedure (trace reali, ms)', '',
             '| Core | Procedura | Esito | Campioni | Mediana | MAD | p95 | p99 | UNCALIBRATED |',
             '|---|---|---|---:|---:|---:|---:|---:|---|']
    for core, kinds in sorted(proc_stats.items()):
        for kind, outcomes in sorted(kinds.items()):
            if kind == 'registration':
                lines.append(f'| {core} | REGISTRATION | — | 0 | — | — | — | — | sì (nessuna regola di classificazione da traccia) |')
                continue
            for outcome, st in sorted(outcomes.items()):
                lines.append('| %s | %s | %s | %d | %s | %s | %s | %s | %s |' % (
                    core, kind, outcome, st['sample_count'],
                    f"{st['median']:.1f}" if st['median'] is not None else '—',
                    f"{st['mad']:.1f}" if st['mad'] is not None else '—',
                    f"{st['p95']:.1f}" if st['p95'] is not None else '—',
                    f"{st['p99']:.1f}" if st['p99'] is not None else '—',
                    'sì' if st['uncalibrated'] else 'no'))
    if metadata['warnings']:
        lines += ['', '## Warning raccolti durante la corsa', ''] + [f'- {w}' for w in metadata['warnings']]
    lines += ['', f'Evidenza completa: `{OUT}`.']
    save('REPORT.md', '\n'.join(lines))
    log(f'REPORT: {OUT / "REPORT.md"}')


if __name__ == '__main__':
    main()
