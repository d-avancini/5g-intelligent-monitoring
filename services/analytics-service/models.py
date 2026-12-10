"""Common semantic model shared by every analyzer and by the /v1 API.

Every dict-shaped object below is built by a `*_of(...)` factory instead of a class: the service is a
thin JSON transformer, not an ORM, and factories keep every field's meaning next to its construction.
Each factory drops fields that are genuinely absent instead of emitting `null` for them (Phase 1: "non
inserire campi nulli inutili"), except the handful of fields every object of that kind always carries.

Severity and status vocabularies are shared across sources so a caller never has to special-case
Prometheus vs. Loki vs. Tempo severities:
    severity: info | warning | error | critical | unknown
    nf_status: up | down | degraded | unknown
"""
import calendar
import time

CORES = ('free5gc', 'oai')
SEVERITIES = ('info', 'warning', 'error', 'critical', 'unknown')
NF_STATUSES = ('up', 'down', 'degraded', 'unknown')
EVIDENCE_TYPES = ('metric', 'log', 'trace')
# 'steering': evidence of the traffic-steering experiment (UE-side RTT probe, DN taps), only with STEERING_ENABLED=1
SOURCES = ('prometheus', 'loki', 'tempo', 'steering')
NWDAF_ANALYTIC_IDS = ('NUM_OF_UE', 'SESS_SUCC_RATIO', 'UE_MOBILITY', 'UE_COMMUNICATION', 'ABNORMAL_BEHAVIOUR')
# Deliberately NOT normal/degraded/anomalous (services/README.md): those imply a validated
# threshold rule, which the NWDAF domain does not have here. 'available' just means "a fresh value exists".
NWDAF_STATUSES = ('available', 'stale', 'unavailable', 'unknown')


def utc_now():
    return utc_ts(time.time())


def epoch_of(rfc3339_utc):
    """Inverse of utc_ts(): epoch seconds from one of this module's own RFC 3339 UTC timestamps. Raises
    on anything else -- callers that need to compare two of this module's timestamps (e.g. correlation.py
    checking a log evidence's age against an incident's own `checked_at`) go through this rather than
    parsing ad hoc, so every such comparison uses the exact same, single timestamp format."""
    return calendar.timegm(time.strptime(rfc3339_utc, '%Y-%m-%dT%H:%M:%SZ'))


def utc_ts(epoch_seconds):
    """RFC 3339 UTC timestamp, second precision -- the one timestamp format every object below uses."""
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(epoch_seconds))


def _drop_none(d):
    return {k: v for k, v in d.items() if v is not None}


def evidence_of(source, core, evidence_type, timestamp, summary, network_function=None, severity='unknown',
                attributes=None, references=None, source_type=None):
    """One normalised observation, whichever backend it came from (Phase 1's common evidence shape).
    `source` stays the literal transport ('prometheus'/'loki'/'tempo' -- Prometheus, Loki
    and Tempo are never replaced as backends); `source_type` is an optional, more specific domain tag
    (services/README.md: NWDAF evidence sets `source_type='nwdaf'` while still reading
    Prometheus underneath) so a caller can tell operational-metric evidence apart from NWDAF-analytic
    evidence without guessing from `attributes`."""
    if source not in SOURCES:
        raise ValueError('unknown evidence source %r' % (source,))
    if evidence_type not in EVIDENCE_TYPES:
        raise ValueError('unknown evidence_type %r' % (evidence_type,))
    if severity not in SEVERITIES:
        raise ValueError('unknown severity %r' % (severity,))
    return _drop_none({
        'source': source, 'source_type': source_type, 'core': core, 'evidence_type': evidence_type,
        'timestamp': timestamp, 'network_function': network_function, 'severity': severity, 'summary': summary,
        'attributes': attributes or {}, 'references': references or {},
    })


def backend_status_of(name, configured, reachable, detail=None, latency_ms=None):
    return _drop_none({'name': name, 'configured': configured, 'reachable': reachable, 'detail': detail,
                       'latency_ms': latency_ms})


ORIGINS = ('native', 'kube-state', 'spanmetrics', 'runtime-exporter', 'nwdaf-exporter', 'kernel-netdev', 'pfcp-usage-report')


def kpi_of(name, core, value, unit, window, status, source, observed_at, network_function=None, fresh=True,
           threshold=None, origin=None, scope=None, freshness=None):
    """One measured indicator. `status` is 'normal' | 'warning' | 'critical' | 'unknown' -- distinct from
    nf_status, which describes a whole NF rather than one number. `origin` (observability/README.md)
    says WHERE the number came from -- 'native' (the NF's own /metrics), 'kube-state' (Kubernetes pod/
    container state), 'spanmetrics' (aggregated from real OpenTelemetry spans), 'runtime-exporter' (a
    small read-only sidecar reading a runtime interface) or 'nwdaf-exporter' (the NWDAF analytics domain,
    always kept distinct from operative NF metrics), 'kernel-netdev' (a kernel network-device counter of
    the NF's own device, e.g. the free5GC UPF's gtp5g `upfgtp` rx bytes via kubelet/cAdvisor) or
    'pfcp-usage-report' (volumes the UPF itself measured and reported over PFCP, read from the SMF OAM) --
    so a caller never has to guess or assume "native". `scope` ('aggregate', 'per-nf', ...: the capability-matrix
    vocabulary) and `freshness` ({'source_age_s', 'max_age_s', 'source'}: how old the underlying sample is, and the
    age beyond which the KPI is withheld) are set where the source has its own sampling age (UPF throughput)."""
    if origin is not None and origin not in ORIGINS:
        raise ValueError('unknown kpi origin %r' % (origin,))
    return _drop_none({
        'name': name, 'core': core, 'network_function': network_function, 'value': value, 'unit': unit,
        'window': window, 'status': status, 'source': source, 'origin': origin, 'observed_at': observed_at,
        'fresh': fresh, 'threshold': threshold, 'scope': scope, 'freshness': freshness,
    })


PLATFORM_STATES = ('ready', 'not_ready', 'unknown')
TELEMETRY_STATES = ('available', 'unavailable', 'stale', 'unknown')


def nf_health_of(core, network_function, status, reasons, kpis=None, checked_at=None, platform_state=None,
                 telemetry_state=None):
    """Aggregate status of one NF, built by metrics_analyzer.nf_status() from the KPIs/targets that fed it.
    `reasons` explains the verdict so a caller never has to reverse-engineer it from raw numbers.

    `status` (`NF_STATUSES`: up/down/degraded/unknown) is the prudent, PLATFORM-corroborated conclusion --
    it is never 'down' from a telemetry problem alone (an
    unreachable /metrics scrape target with no independent evidence the container itself is unhealthy).
    `platform_state`/`telemetry_state` (optional -- free5GC only, see catalog.q_pod_ready) expose the two
    underlying, genuinely independent signals that `status` was prudently combined from, so a caller can
    always see WHY (e.g. "platform ready, telemetry unavailable" -> status stays 'unknown', not 'down')."""
    if status not in NF_STATUSES:
        raise ValueError('unknown nf status %r' % (status,))
    if platform_state is not None and platform_state not in PLATFORM_STATES:
        raise ValueError('unknown platform_state %r' % (platform_state,))
    if telemetry_state is not None and telemetry_state not in TELEMETRY_STATES:
        raise ValueError('unknown telemetry_state %r' % (telemetry_state,))
    return _drop_none({'core': core, 'network_function': network_function, 'status': status,
                       'reasons': list(reasons), 'kpis': kpis or [], 'checked_at': checked_at or utc_now(),
                       'platform_state': platform_state, 'telemetry_state': telemetry_state})


def log_event_of(fingerprint, core, category, severity, network_function, namespace, first_seen, last_seen,
                  occurrences, example, pod=None, container=None, attributes=None):
    """A GROUP of Loki lines that log_analyzer folded together (same fingerprint), not one raw line --
    Phase 5 asks for first_seen/last_seen/occurrences, which only make sense for a group."""
    if severity not in SEVERITIES:
        raise ValueError('unknown severity %r' % (severity,))
    return _drop_none({
        'fingerprint': fingerprint, 'source': 'loki', 'core': core, 'category': category, 'severity': severity,
        'network_function': network_function, 'namespace': namespace, 'pod': pod, 'container': container,
        'first_seen': first_seen, 'last_seen': last_seen, 'occurrences': occurrences,
        'example': example, 'attributes': attributes or {},
    })


def procedure_of(procedure, core, status, correlation, trace_id=None, network_functions=None, duration_ms=None,
                  started_at=None, evidence=None):
    """A 5G procedure outcome as already computed by traces.py/semantics.py (Phase 6): this wraps that
    result in the common shape without touching the validated classification logic itself."""
    return _drop_none({
        'procedure': procedure, 'core': core, 'status': status, 'correlation': correlation,
        'trace_id': trace_id, 'network_functions': network_functions or [], 'duration_ms': duration_ms,
        'started_at': started_at, 'evidence': evidence or {},
    })


def anomaly_of(anomaly_id, core, kind, severity, summary, detected_at, network_function=None, evidence=None):
    if severity not in SEVERITIES:
        raise ValueError('unknown severity %r' % (severity,))
    return _drop_none({'anomaly_id': anomaly_id, 'core': core, 'type': kind, 'severity': severity,
                       'network_function': network_function, 'summary': summary, 'detected_at': detected_at,
                       'evidence': evidence or {}})


def incident_of(incident_id, core, kind, status, severity, started_at, affected_network_functions, summary,
                correlation, evidence, ended_at=None):
    """`correlation` is {'type': 'strong'|'temporal', 'confidence': 'high'|'medium'|'low', 'basis': [...]},
    always present and always explaining itself -- never a bare label (Phase 7: "non presentare una
    coincidenza temporale come causa dimostrata")."""
    if severity not in SEVERITIES:
        raise ValueError('unknown severity %r' % (severity,))
    return _drop_none({
        'incident_id': incident_id, 'core': core, 'type': kind, 'status': status, 'severity': severity,
        'started_at': started_at, 'ended_at': ended_at, 'affected_network_functions': affected_network_functions,
        'summary': summary, 'correlation': correlation, 'evidence': evidence,
    })


def nwdaf_analytic_of(analytic_id, core, value, unit, semantic_type, status, window, observed_at, metric,
                      interpretation, limitations=None, fresh=False, calibrated_probability=None, extra=None):
    """One NWDAF analytic value (services/README.md), transport-independent of
    the PromQL metric name it was read from. `status` uses NWDAF_STATUSES, never nf_status's up/down/
    degraded/unknown vocabulary and never normal/warning/critical -- there is no validated threshold rule
    for any of these five analytics, so nothing here invents one. `value` is None whenever `status` is not
    'available' (an unavailable/stale/unknown analytic never carries a number a caller could mistake for a
    real reading). `calibrated_probability` is only set for analytics where that distinction matters
    (ABNORMAL_BEHAVIOUR); its absence elsewhere is not itself a claim."""
    if analytic_id not in NWDAF_ANALYTIC_IDS:
        raise ValueError('unknown nwdaf analytic_id %r' % (analytic_id,))
    if status not in NWDAF_STATUSES:
        raise ValueError('unknown nwdaf analytic status %r' % (status,))
    if status != 'available':
        value = None
    out = _drop_none({
        'analytic_id': analytic_id, 'core': core, 'value': value, 'unit': unit, 'semantic_type': semantic_type,
        'status': status, 'window': window, 'observed_at': observed_at, 'fresh': fresh,
        'source': {'type': 'oai-nwdaf', 'instance': core, 'transport': 'prometheus', 'metric': metric},
        'interpretation': interpretation, 'limitations': list(limitations or []),
    })
    if calibrated_probability is not None:
        out['calibrated_probability'] = calibrated_probability
    if extra:
        out.update(extra)
    return out


def nwdaf_summary_of(core, source_available, available_analytics, missing_analytics, limitations, checked_at=None):
    """Per-core NWDAF summary (services/README.md): what the pipeline
    currently provides, what it doesn't, and why -- never a single opaque "ok" flag."""
    return _drop_none({
        'core': core, 'source_available': source_available, 'available_analytics': list(available_analytics),
        'missing_analytics': list(missing_analytics), 'limitations': list(limitations),
        'checked_at': checked_at or utc_now(),
    })


ANOMALY_RULE_KINDS = ('deterministic', 'static_threshold', 'statistical_baseline', 'nwdaf', 'telemetry_health')
ANOMALY_STATUSES = ('normal', 'pending', 'active', 'recovering', 'unknown')


def anomaly_result_of(rule_id, rule_version, rule_kind, core, signal, status, observed_value, unit,
                      trigger_threshold, recovery_threshold, window, sample_count, fresh, observed_at,
                      severity, source, explanation, network_function=None, calibrated_probability=None):
    """The anomaly-evaluation shape (services/README.md), one object per rule
    per evaluation -- distinct from the legacy `anomaly_of()` above, which only repackages a KPI's
    warning/critical status and carries none of this rule's own calibration/hysteresis context."""
    if rule_kind not in ANOMALY_RULE_KINDS:
        raise ValueError('unknown anomaly rule_kind %r' % (rule_kind,))
    if status not in ANOMALY_STATUSES:
        raise ValueError('unknown anomaly status %r' % (status,))
    if severity not in SEVERITIES:
        raise ValueError('unknown anomaly severity %r' % (severity,))
    out = _drop_none({
        'rule_id': rule_id, 'rule_version': rule_version, 'rule_kind': rule_kind, 'core': core,
        'network_function': network_function, 'signal': signal, 'status': status,
        'observed_value': observed_value, 'unit': unit, 'trigger_threshold': trigger_threshold,
        'recovery_threshold': recovery_threshold, 'window': window, 'sample_count': sample_count,
        'fresh': fresh, 'observed_at': observed_at, 'severity': severity, 'source': source,
        'explanation': explanation,
    })
    if calibrated_probability is not None:
        out['calibrated_probability'] = calibrated_probability
    return out


def partial_result(data, unavailable_sources):
    """Wraps a payload that is missing one or more backends. `partial` is
    always present (True/False) so a caller never has to infer completeness from a missing key."""
    unavailable = sorted(set(unavailable_sources))
    return {'partial': bool(unavailable), 'unavailable_sources': unavailable, 'data': data}
