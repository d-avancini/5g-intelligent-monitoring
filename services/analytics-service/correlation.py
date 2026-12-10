"""Correlation engine: turns KPIs, log events and trace-derived procedures into evidence, and
evidence into anomalies/incidents. Deterministic and explainable on purpose -- no ML model, no arbitrary
confidence score: no ML model is introduced without a dataset, a baseline and an adequate validation.

Two kinds of correlation are kept explicitly apart everywhere in this module's output:
  * strong      -- same `trace_id` (the validated procedure classification). confidence='high'.
  * temporal    -- same core/NF within `correlation_context_seconds` of each other, no shared trace_id.
                   confidence is 'medium' when >=2 independent sources (metric, log, trace) agree on the
                   same NF/core in that window, 'low' when only one source is involved.
This mapping (documented here, not scattered) is the whole confidence rule set; nothing computes a score.
"""
import hashlib

from models import anomaly_of, epoch_of, evidence_of, incident_of, utc_ts

CONFIDENCE_STRONG = 'high'          # same trace_id
CONFIDENCE_MULTI_SOURCE = 'medium'  # >=2 independent sources agree, same NF/core, within the context window
CONFIDENCE_SINGLE_SOURCE = 'low'    # exactly one source

# log_analyzer.CATEGORIES that can plausibly corroborate an NF being down/degraded. UE-procedure
# activity (REGISTRATION/AUTHENTICATION/PDU_SESSION/PFCP) is normal traffic noise with respect to an
# NF-health incident, not evidence of it; UNKNOWN_EVENT is, by construction, not classified at all.
_RELEVANT_LOG_CATEGORIES = frozenset({'NF_UNAVAILABLE', 'NF_STARTUP', 'SBI_ERROR', 'DATABASE_ERROR', 'TELEMETRY_ERROR'})


def _id(*parts):
    return hashlib.sha256('|'.join(str(p) for p in parts).encode()).hexdigest()[:16]


def fingerprint_of(kind, core, *parts):
    """Logical identity of an incident (services/README.md): kind, core and what it is
    about (network function, NWDAF analytic or trace) -- never the query window, so the same condition seen
    through different windows and across restarts is the same incident. Each occurrence of it gets its own
    id in the persistent store (incident_store.py)."""
    return _id('fingerprint', kind, core, *parts)


def _relevant_log_evidence(log_evidence, core, nf, checked_at, cfg):
    """Real bug, now fixed: nf_incident_from_health() used to count ANY non-empty `log_evidence` as a
    second independent source, with no check that the log was actually about this incident -- a log of
    the wrong NF, the wrong core, days outside the correlation window, or an unrelated category (even a
    benign startup banner, UNKNOWN_EVENT) inflated confidence from low to medium exactly as a genuinely
    corroborating one would. A log now counts only if it is: the same core, the same NF, inside
    `cfg.correlation_context_seconds` of this incident's own `checked_at` (never the caller's possibly
    much wider log-fetch window), a semantically compatible category, not itself `severity=unknown`, and
    de-duplicated by fingerprint (the same real log group is never counted twice)."""
    checked_epoch = epoch_of(checked_at)
    seen_fingerprints = set()
    out = []
    for ev in log_evidence or []:
        if ev.get('core') != core or ev.get('network_function') != nf:
            continue
        if ev.get('severity') == 'unknown':
            continue
        if (ev.get('attributes') or {}).get('category') not in _RELEVANT_LOG_CATEGORIES:
            continue
        try:
            age = abs(checked_epoch - epoch_of(ev['timestamp']))
        except (KeyError, ValueError):
            continue
        if age > cfg.correlation_context_seconds:
            continue
        fp = (ev.get('references') or {}).get('fingerprint')
        if fp is not None:
            if fp in seen_fingerprints:
                continue
            seen_fingerprints.add(fp)
        out.append(ev)
    return out


def evidence_from_kpi(kpi):
    sev = 'critical' if kpi.get('status') == 'critical' else ('warning' if kpi.get('status') == 'warning' else 'info')
    return evidence_of('prometheus', kpi['core'], 'metric', kpi['observed_at'],
                       '%s = %s %s (%s)' % (kpi['name'], kpi['value'], kpi.get('unit', ''), kpi.get('status', 'unknown')),
                       network_function=kpi.get('network_function'), severity=sev,
                       attributes={'window': kpi.get('window'), 'name': kpi['name']})


def evidence_from_log_group(group):
    sev = group['severity'] if group['severity'] in ('info', 'warning', 'error', 'critical') else 'unknown'
    return evidence_of('loki', group['core'], 'log', utc_ts(group['last_seen']),
                       '%s (%dx, %s..%s)' % (group['category'], group['occurrences'], utc_ts(group['first_seen']), utc_ts(group['last_seen'])),
                       network_function=group.get('network_function'), severity=sev,
                       attributes={'category': group['category'], 'occurrences': group['occurrences'], 'example': group['example']},
                       references={'fingerprint': group['fingerprint']})


def evidence_from_nwdaf_analytic(analytic):
    """NWDAF evidence, transport-tagged `source='prometheus'` (Prometheus stays the only backend)
    but distinguishable via `source_type='nwdaf'` (services/README.md) --
    never a stand-in for an operational KPI, never mixed into evidence_from_kpi's summaries."""
    sev = 'unknown' if analytic['status'] != 'available' else 'info'
    summary = '%s (%s)' % (analytic['analytic_id'], analytic['status'])
    if analytic.get('value') is not None:
        summary = '%s = %s (%s)' % (analytic['analytic_id'], analytic['value'], analytic['status'])
    return evidence_of('prometheus', analytic['core'], 'metric', analytic['observed_at'], summary,
                       severity=sev, source_type='nwdaf',
                       attributes={'analytic_id': analytic['analytic_id'], 'status': analytic['status'],
                                  'fresh': analytic.get('fresh', False)},
                       references={'metric': analytic['source']['metric']})


def evidence_from_procedure(proc):
    sev = 'error' if proc.get('status') == 'failure' else 'info'
    nfs = proc.get('network_functions') or ([proc['from']] if 'from' in proc else [])
    return evidence_of('tempo', proc.get('core'), 'trace', proc.get('started_at') or utc_ts(proc.get('start_ns', 0) / 1e9),
                       '%s %s' % (proc.get('procedure', 'procedure'), proc.get('status', 'unknown')),
                       network_function=nfs[0] if nfs else None, severity=sev,
                       attributes={'http_status_code': proc.get('http_status_code'), 'duration_ms': proc.get('duration_ms')},
                       references={'trace_id': proc.get('trace_id')})


def nf_incident_from_health(core, nf, health, kpi_evidence, log_evidence, cfg, window, nwdaf_evidence=None):
    """One incident candidate for an NF whose aggregate status is 'down' or 'degraded'; None if the NF is
    healthy/unknown. Contextual (never strong: metrics/logs carry no trace_id) -- confidence follows the
    module-level rule: >=2 sources (metrics + logs[+ nwdaf]) -> medium, one source alone -> low.
    `log_evidence` is filtered through `_relevant_log_evidence()` before it can count as a source or
    appear in the returned `evidence.logs`: only a log of the SAME core and NF, inside the correlation
    window, with a semantically compatible category and not itself `unknown`, ever counts -- a log that
    merely happens to be non-empty never inflates confidence on its own.
    `nwdaf_evidence` (services/README.md) is optional, same-core NWDAF context
    -- e.g. the NUM_OF_UE reading alongside an AMF incident ("riduzione NUM_OF_UE + registrazione fallita")
    -- and counts as one more independent source, never itself a cause."""
    if health['status'] not in ('down', 'degraded'):
        return None
    nwdaf_evidence = nwdaf_evidence or []
    # An NWDAF analytic that could not actually be read (status != 'available' -- evidence_from_nwdaf_
    # analytic() marks these severity='unknown') is not a second
    # independent CONFIRMATION of anything: it is itself absent information, and must never inflate
    # confidence the way a real second source would. Only genuinely informative NWDAF evidence counts.
    informative_nwdaf = [e for e in nwdaf_evidence if e.get('severity') != 'unknown']
    started_at = health.get('checked_at', utc_ts(0))
    relevant_logs = _relevant_log_evidence(log_evidence, core, nf, started_at, cfg)
    sources = []
    if kpi_evidence:
        sources.append('prometheus')
    if relevant_logs:
        sources.append('loki')
    if informative_nwdaf:
        sources.append('nwdaf')
    confidence = CONFIDENCE_MULTI_SOURCE if len(sources) >= 2 else CONFIDENCE_SINGLE_SOURCE
    severity = 'critical' if health['status'] == 'down' else 'warning'
    kind = 'NF_UNAVAILABLE' if health['status'] == 'down' else 'NF_DEGRADATION'
    return _with_fingerprint(fingerprint_of(kind, core, nf), incident_of(
        incident_id=_id('nf', core, nf, kind, window), core=core, kind=kind, status='active', severity=severity,
        started_at=started_at, affected_network_functions=[nf],
        summary='%s/%s is %s: %s' % (core, nf, health['status'], '; '.join(health['reasons'])),
        correlation={'type': 'temporal', 'confidence': confidence, 'basis': sources,
                    'context_window_seconds': cfg.correlation_context_seconds},
        evidence={'metrics': kpi_evidence, 'logs': relevant_logs, 'traces': [], 'nwdaf': nwdaf_evidence},
    ))


def nwdaf_pipeline_incident(core, analytic, cfg, window):
    """A degraded NWDAF pipeline is its own incident, distinct from any NF incident: the exporter's own
    gate (nwdaf_query_success and friends) says the ANALYTICS pipeline itself is not currently succeeding
    or has gone stale, independent of whether the 5G core NFs are healthy ("SESS_SUCC_RATIO non aggiornato
    + errori adapter/exporter -> possibile problema della pipeline analytics"). Single-source by
    construction (the gate is the only signal): confidence is always 'low', never escalated without a
    second independent source."""
    if analytic['status'] not in ('unavailable', 'stale'):
        return None
    core_ = analytic['core']
    return _with_fingerprint(fingerprint_of('NWDAF_PIPELINE_DEGRADED', core_, analytic['analytic_id']), incident_of(
        incident_id=_id('nwdaf-pipeline', core_, analytic['analytic_id'], window), core=core_,
        kind='NWDAF_PIPELINE_DEGRADED', status='active', severity='warning',
        started_at=analytic['observed_at'], affected_network_functions=[],
        summary='NWDAF %s pipeline for %s is %s (%s)' % (analytic['analytic_id'], core_, analytic['status'],
                                                          analytic['source']['metric']),
        correlation={'type': 'temporal', 'confidence': CONFIDENCE_SINGLE_SOURCE, 'basis': ['nwdaf'],
                    'context_window_seconds': cfg.correlation_context_seconds},
        evidence={'metrics': [], 'logs': [], 'traces': [], 'nwdaf': [evidence_from_nwdaf_analytic(analytic)]},
    ))


def telemetry_incident_from_health(core, nf, health, kpi_evidence, cfg, window):
    """When metrics_analyzer.nf_status()/oai_nf_status() reports
    status='unknown' with telemetry_state='unavailable' (a confirmed scrape/telemetry problem that platform
    evidence did NOT corroborate as an actual NF failure -- see nf_status()'s own docstring), that is
    still worth surfacing as an OBSERVABILITY problem, distinct from a 5G network fault: never
    NF_UNAVAILABLE, never implying the network function itself is down. Single-source by construction
    (only the scrape-target metric itself is evidence of a scrape problem) -- confidence is always 'low'."""
    if health.get('status') != 'unknown' or health.get('telemetry_state') != 'unavailable':
        return None
    return _with_fingerprint(fingerprint_of('TELEMETRY_UNAVAILABLE', core, nf), incident_of(
        incident_id=_id('telemetry', core, nf, 'TELEMETRY_UNAVAILABLE', window), core=core,
        kind='TELEMETRY_UNAVAILABLE', status='active', severity='warning',
        started_at=health.get('checked_at', utc_ts(0)), affected_network_functions=[nf],
        summary='%s/%s: telemetry unavailable (%s) -- not a confirmed network function fault' % (
            core, nf, '; '.join(health.get('reasons', []))),
        correlation={'type': 'temporal', 'confidence': CONFIDENCE_SINGLE_SOURCE, 'basis': ['prometheus'],
                    'context_window_seconds': cfg.correlation_context_seconds},
        evidence={'metrics': kpi_evidence, 'logs': [], 'traces': [], 'nwdaf': []},
    ))


def procedure_incident(proc, cfg, window):
    """A failed procedure is STRONG correlation by construction: every piece of evidence for it comes from
    the same `trace_id` (the validated per-trace classification), so confidence is fixed at
    'high', never computed."""
    if proc.get('status') != 'failure':
        return None
    core = proc.get('core')
    nfs = sorted({x for x in (proc.get('from'), proc.get('to')) if x})
    return _with_fingerprint(fingerprint_of('PROCEDURE_FAILURE', core, proc.get('trace_id')), incident_of(
        incident_id=_id('procedure', core, proc.get('trace_id'), window), core=core, kind='PROCEDURE_FAILURE',
        status='active', severity='warning', started_at=utc_ts(proc.get('start_ns', 0) / 1e9),
        affected_network_functions=nfs,
        summary='%s failed (HTTP %s) on trace %s' % (proc.get('procedure'), proc.get('http_status_code'), proc.get('trace_id')),
        correlation={'type': 'strong', 'confidence': CONFIDENCE_STRONG, 'basis': ['tempo'], 'trace_id': proc.get('trace_id')},
        evidence={'metrics': [], 'logs': [], 'traces': [evidence_from_procedure(proc)], 'nwdaf': []},
    ))


def procedure_unknown_incident(proc, cfg, window):
    """A PDU Session Establishment whose outcome was never observed (e.g. only the AMF client span, no answer
    seen): NOT a failure -- has_error or a missing answer never makes one -- but an attempted procedure worth
    surfacing (services/README.md, playbook pdu-session-unknown). The evidence shares
    one trace (correlation 'strong'), yet the OUTCOME is unknown, so confidence is 'low', never 'high'."""
    if proc.get('status') != 'unknown' or not proc.get('trace_id'):
        return None
    core = proc.get('core')
    nfs = sorted({x for x in (proc.get('from'), proc.get('to')) if x})
    return _with_fingerprint(fingerprint_of('PROCEDURE_UNKNOWN', core, proc.get('trace_id')), incident_of(
        incident_id=_id('procedure-unknown', core, proc.get('trace_id'), window), core=core, kind='PROCEDURE_UNKNOWN',
        status='active', severity='info', started_at=utc_ts(proc.get('start_ns', 0) / 1e9),
        affected_network_functions=nfs,
        summary='%s outcome not observed (no answer seen) on trace %s' % (proc.get('procedure'), proc.get('trace_id')),
        correlation={'type': 'strong', 'confidence': CONFIDENCE_SINGLE_SOURCE, 'basis': ['tempo'], 'trace_id': proc.get('trace_id'),
                     'note': 'same trace; the outcome itself was not observed'},
        evidence={'metrics': [], 'logs': [], 'traces': [evidence_from_procedure(proc)], 'nwdaf': []},
    ))


def steering_rtt_incident(core, alias, target, slice_result, branches, cfg_window, window):
    """Traffic steering of the core (steering/README.md): the slice-level RTT criterion of the steered flow is met (RTT
    p95 pooled over the valid UE windows of the scope above the threshold in N consecutive VALID slice windows). One incident
    per scope and server, whatever the branch, so that a path change that cures the RTT resolves it. Single source (the
    probes): confidence 'low'. The observed uplink branches (DN taps) are context, never a cause."""
    ev = slice_result['evaluation']
    if ev['trigger'] != 'triggered':
        return None
    tail = [w for w in slice_result['windows'] if w['window_start'] in ev['trigger_windows']]
    threshold = slice_result['criteria']['trigger']['rtt_p95_ms_above']
    evidence = [evidence_of('steering', core, 'metric', utc_ts(w['window_end']),
                            'slice RTT p95 %.1f ms (%d/%d UEs valid, %d samples, window %ds)' % (
                                w['rtt_p95_ms'], w['ues_valid'], w['ues_expected'], w['samples'], cfg_window),
                            severity='warning', source_type='ue-probe',
                            attributes={'scope': alias, 'server': target, 'window_start': w['window_start'], 'rtt_p95_ms': w['rtt_p95_ms'],
                                        'ues_valid': w['ues_valid'], 'ues_expected': w['ues_expected']}) for w in tail]
    if branches:
        evidence.append(evidence_of('steering', core, 'metric', utc_ts(slice_result['observed_at']),
                                    'uplink of the scope -> %s observed on branch(es) %s' % (target, ', '.join(sorted(set(branches.values())))),
                                    severity='info', source_type='dn-taps',
                                    attributes={'scope': alias, 'server': target, 'branches': branches}))
    return _with_fingerprint(fingerprint_of('USER_PLANE_RTT_DEGRADED', core, alias, target), incident_of(
        incident_id=_id('steering-rtt', core, alias, target, window), core=core, kind='USER_PLANE_RTT_DEGRADED',
        status='active', severity='warning', started_at=utc_ts(tail[0]['window_start']) if tail else utc_ts(0),
        affected_network_functions=[],
        summary='%s -> %s: slice RTT p95 %s ms above %g ms in %d consecutive valid windows (uplink branch(es) %s)' % (
            alias, target, '/'.join('%.1f' % w['rtt_p95_ms'] for w in tail), threshold, len(tail),
            ', '.join(sorted(set((branches or {}).values()))) or 'unknown'),
        correlation={'type': 'temporal', 'confidence': CONFIDENCE_SINGLE_SOURCE, 'basis': ['steering'],
                     'context_window_seconds': cfg_window * len(tail)},
        evidence={'metrics': evidence, 'logs': [], 'traces': [], 'nwdaf': []},
    ))


def _with_fingerprint(fingerprint, incident):
    incident['fingerprint'] = fingerprint
    return incident


def anomalies_from_kpis(kpis):
    """A KPI in 'warning'/'critical' state that did NOT produce an NF-level incident (e.g. the NF's overall
    status is still 'up') is still reported, as a lower-severity anomaly -- single source, never escalated
    to an incident on its own."""
    out = []
    for kpi in kpis:
        if kpi.get('status') not in ('warning', 'critical'):
            continue
        severity = 'critical' if kpi['status'] == 'critical' else 'warning'
        out.append(anomaly_of(
            anomaly_id=_id('kpi', kpi['core'], kpi.get('network_function'), kpi['name'], kpi['window']),
            core=kpi['core'], kind='KPI_THRESHOLD', severity=severity,
            summary='%s = %s %s is %s (window %s)' % (kpi['name'], kpi['value'], kpi.get('unit', ''), kpi['status'], kpi['window']),
            detected_at=kpi['observed_at'], network_function=kpi.get('network_function'),
            evidence={'metrics': [evidence_from_kpi(kpi)], 'logs': [], 'traces': []},
        ))
    return out
