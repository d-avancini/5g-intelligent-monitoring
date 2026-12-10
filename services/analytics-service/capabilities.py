"""Machine-readable capability matrix (services/README.md).

Two separate questions, never conflated:
  * `support` -- STATIC contract: is there a real source for this information on this core?
        supported   -- a real source exists and its semantics were validated;
        partial     -- a real source exists but with a declared limitation (`reason` says which);
        unsupported -- no real source: `reason` says why. Never a value of 0.
  * `availability` -- LIVE state of a supported/partial capability right now:
        present             -- the underlying series exists and is fresh;
        no_sample           -- supported, but no current sample (series absent or stale);
        incomplete          -- a sample exists but is known to be incomplete (e.g. lost usage reports);
        backend_unavailable -- the observability backend could not be queried (not a network failure);
        event_based         -- procedure data exists only when the procedure happens; the backend answers;
        not_applicable      -- unsupported capability.
Every entry carries: id, core, support, source, origin, scope, freshness, reason (null only when
supported), plus kind, unit/observation_point where meaningful. No entry ever carries a value.

Per-NF contract (services/README.md): an entry that concerns specific network functions
also carries `applies_to` (the NFs the capability is meaningful for -- the same concept on both cores, e.g. SBI
KPIs only for SBI producers) and, where a core has no source for some of them, `unsupported_for` ({nf: reason}).
`nf_support` overrides the core-level support for the other NFs when the core-level 'partial' comes only from
`unsupported_for`. `support_for(core, id, nf)` is the one reader of that contract: it answers supported/partial/
unsupported, or not_applicable for an NF outside `applies_to` -- "no source" and "does not concern this NF" are
never confused.
"""
from catalog import NATIVE_METRICS_NFS, NFS_BY_CORE, SBI_PRODUCER_NFS, q_capability_presence
from clients import BackendError

VERSION = '1'
SUPPORT = ('supported', 'partial', 'unsupported')
AVAILABILITY = ('present', 'no_sample', 'incomplete', 'backend_unavailable', 'event_based', 'not_applicable')
SCOPES = ('per-nf', 'aggregate', 'per-procedure', 'per-ue', 'per-session', 'core', 'none')


def _e(cid, core, support, source, origin, scope, freshness, reason=None, kind='kpi', **extra):
    return {'id': cid, 'core': core, 'support': support, 'source': source, 'origin': origin, 'scope': scope,
            'freshness': freshness, 'reason': reason, 'kind': kind, **extra}


_NO_HANDOVER = {
    'free5gc': ('one gNB in this lab (UERANSIM gnb): no Xn/N2 handover can happen. The AMF exports native handover metrics '
                '(free5gc_amf_business_handover_current_count, handovers in progress, sampled every scrape; '
                'handover_events_total, exported only after a first handover) but they cannot be validated without a '
                'second gNB. NWDAF UE_MOBILITY is a last-known location, never evidence of a handover'),
    'oai': ('one gNB in this lab (UERANSIM gnb-oai): no Xn/N2 handover can happen, and no metric is collected from the OAI '
            'AMF (it exposes no metrics endpoint here). NWDAF UE_MOBILITY is a last-known location, never evidence of a handover'),
}
_NO_QOS = {
    'free5gc': ('no source exposes QoS flows: the SMF OAM session view carries only the session-rule id (no 5QI, QFI, ARP, '
                'GBR, MBR), the UPF/gtp5g QER state is readable only through privileged netlink/procfs, and no QoS metric or '
                'log line is emitted'),
    'oai': ('no structured QoS source: the OAI SMF logs only debug lines about QoS-rule creation and AMBR ("Default QFI: '
            'No QFI available"), no per-flow 5QI/QFI/GBR/MBR metric; the OAI UPF exposes none'),
}
_NO_LOSS = ('no passive per-flow loss counter: gtp5g per-PDR drop counters are readable only through privileged procfs '
            'writes, the OAI capture counts forwarded packets only; loss would need active probing, not available')
_NO_JITTER = 'no packet timing source: jitter needs active measurement or per-packet timestamps, none is collected'
_NO_UP_LATENCY = 'no user-plane latency source: only SBI (control-plane) latency is measured; no active UP probe exists'
# Traffic steering on the free5GC core (steering/README.md): scope-limited sources of slice 1/010203.
_STEER_RTT = ('slice 1/010203 of free5GC only: ICMP echo RTT UE -> lab server 10.10.10.10 of the RAN UE simulators (probe sidecar '
              'bound to the PDU-session interface of the slice, never the CNI); windows, p95 and the slice-level aggregate computed '
              'by this service; other sessions and destinations have no user-plane latency source (USER_PLANE_LATENCY)')
_STEER_PATH = ('slice 1/010203 of free5GC only: uplink/downlink branch (central, edge-1, edge-2) of each UE flow towards the lab '
               'server, from per-second counters of the DN server taps on the N6 link of each branch')
_STEER_OAI = ('traffic steering exists only for the free5GC core of this lab (NEF Traffic Influence on slice 1/010203); '
              'OAI has no steering')
_NO_NATIVE_METRICS = {
    'nrf': 'the free5GC NRF exposes no Prometheus /metrics endpoint: no scrape target, no native metric',
    'upf': 'the free5GC UPF exposes no Prometheus /metrics endpoint: no scrape target, no native metric',
    'webui': 'the free5GC WebUI exposes no Prometheus /metrics endpoint: no scrape target, no native metric',
}
_NO_SBI_METRICS = {'nrf': 'the free5GC NRF serves SBI requests but exposes no /metrics endpoint: no SBI request, error or '
                          'latency series exists for it'}

# NFs each per-NF capability concerns -- a property of the concept, identical on both cores (only the NF list of
# the core differs): a capability outside this set is not_applicable for that NF, never unsupported.
_APPLIES_TO = {
    'NF_HEALTH': lambda core: NFS_BY_CORE[core], 'NF_PLATFORM_STATE': lambda core: NFS_BY_CORE[core],
    'NF_NATIVE_TELEMETRY': lambda core: NFS_BY_CORE[core], 'NF_RESTART_COUNT': lambda core: NFS_BY_CORE[core],
    'LOG_EVENTS': lambda core: NFS_BY_CORE[core],
    'SBI_REQUEST_RATE': lambda core: SBI_PRODUCER_NFS[core], 'SBI_ERROR_RATE': lambda core: SBI_PRODUCER_NFS[core],
    'SBI_LATENCY_P95': lambda core: SBI_PRODUCER_NFS[core],
    'UPF_UPLINK_THROUGHPUT': lambda core: ('upf',), 'UPF_DOWNLINK_THROUGHPUT': lambda core: ('upf',),
    'REGISTERED_UE_COUNT': lambda core: ('amf',), 'ACTIVE_PDU_SESSION_COUNT': lambda core: ('amf',),
    'UE_REGISTRATION': lambda core: ('amf',), 'AUTHENTICATION': lambda core: ('amf', 'ausf'),
    'PDU_SESSION_ESTABLISHMENT': lambda core: ('amf', 'smf'),
}


def _per_nf(entries):
    """Adds `applies_to`/`unsupported_for` to the entries that concern specific NFs (see the module docstring)."""
    for e in entries:
        if e['id'] in _APPLIES_TO:
            e['applies_to'] = list(_APPLIES_TO[e['id']](e['core']))
        if e['core'] == 'free5gc' and e['id'] in ('SBI_REQUEST_RATE', 'SBI_ERROR_RATE', 'SBI_LATENCY_P95'):
            e['unsupported_for'] = dict(_NO_SBI_METRICS)
        if e['core'] == 'free5gc' and e['id'] == 'NF_NATIVE_TELEMETRY':
            e['unsupported_for'] = {nf: r for nf, r in _NO_NATIVE_METRICS.items() if nf not in NATIVE_METRICS_NFS['free5gc']}
            e['nf_support'] = 'supported'      # 'partial' only because of the NFs above: fully supported for every other NF
    return entries


def static_matrix():
    m = []
    for core in ('free5gc', 'oai'):
        free5gc = core == 'free5gc'
        m += [
            _e('NF_HEALTH', core, 'supported', 'prometheus', 'native+kube-state' if free5gc else 'kube-state', 'per-nf', '30s'),
            _e('UE_REGISTRATION', core, 'supported' if free5gc else 'partial', 'loki', 'amf-nas-log', 'per-procedure', '15s',
               None if free5gc else ('OAI 5GMM transition lines carry no UE identifier: registrations are paired in order and '
                                     'overlapping ones are reported unknown; no root trace exists for the NAS procedure'),
               kind='procedure', note='no root trace: NAS registration starts from NGAP without traceparent; '
                                      'trace_id is null, related AUTHENTICATION traces are linked only when unambiguous'
                                      if free5gc else None),
            _e('AUTHENTICATION', core, 'supported', 'tempo', 'spans', 'per-procedure', '30s', kind='procedure'),
            _e('PDU_SESSION_ESTABLISHMENT', core, 'supported', 'tempo', 'spans', 'per-procedure', '30s', kind='procedure'),
            _e('SBI_REQUEST_RATE', core, 'supported', 'prometheus', 'native' if free5gc else 'spanmetrics', 'per-nf', '30s',
               unit='requests_per_second'),
            _e('SBI_ERROR_RATE', core, 'supported', 'prometheus', 'native' if free5gc else 'spanmetrics', 'per-nf', '30s', unit='ratio'),
            _e('SBI_LATENCY_P95', core, 'supported', 'prometheus', 'native' if free5gc else 'spanmetrics', 'per-nf', '30s',
               unit='milliseconds'),
        ]
        if free5gc:
            m += [
                _e('UPF_UPLINK_THROUGHPUT', core, 'supported', 'prometheus', 'kernel-netdev', 'aggregate', '120s', unit='bytes_per_second',
                   observation_point='free5GC UPF gtp5g device upfgtp, rx bytes: inner IP packets (IP header included) the UPF '
                                     'decapsulated from N3 towards N6; via kubelet/cAdvisor'),
                _e('UPF_DOWNLINK_THROUGHPUT', core, 'partial', 'prometheus', 'pfcp-usage-report', 'aggregate', '75s',
                   'PFCP usage reports measured by the UPF (exact), but the SMF OAM keeps only 256 reports per session and the '
                   'nwdaf-adapter polls every 15s: above ~17 packets/s sustained per session reports are lost and the value is '
                   'reported unknown, never lower', unit='bytes_per_second',
                   observation_point='free5GC UPF URR volume, downlink: inner payload bytes (inner IP header excluded), summed over '
                                     'the PDU sessions of the monitored UEs'),
                _e('REGISTERED_UE_COUNT', core, 'supported', 'prometheus', 'native', 'core', '30s', unit='count'),
                _e('ACTIVE_PDU_SESSION_COUNT', core, 'supported', 'prometheus', 'native', 'core', '30s', unit='count'),
            ]
        else:
            m += [
                _e('UPF_UPLINK_THROUGHPUT', core, 'supported', 'prometheus', 'runtime-exporter', 'aggregate', '30s', unit='bytes_per_second',
                   observation_point='OAI UPF N3 interface, GTP-U capture sidecar: inner IP packet total length, uplink'),
                _e('UPF_DOWNLINK_THROUGHPUT', core, 'supported', 'prometheus', 'runtime-exporter', 'aggregate', '30s',
                   unit='bytes_per_second',
                   observation_point='OAI UPF N3 interface, GTP-U capture sidecar: inner IP packet total length, downlink'),
                _e('REGISTERED_UE_COUNT', core, 'unsupported', None, None, 'none', None,
                   'OAI AMF exposes no metric of registered UEs; NWDAF NUM_OF_UE is a 24h analytics, not the current count'),
                _e('ACTIVE_PDU_SESSION_COUNT', core, 'unsupported', None, None, 'none', None,
                   'OAI exposes no metric of active PDU sessions; NWDAF SESS_SUCC_RATIO counts SUPIs with an establishment in 24h'),
            ]
        m += [
            _e('MOBILITY_INFORMATION', core, 'partial', 'prometheus', 'nwdaf-exporter', 'per-ue', '30s',
               'NWDAF UE_MOBILITY gives only the last known location (TAI/cell) per UE, pseudonymised; one gNB per core, so no '
               'movement history exists', kind='analytics'),
            _e('HANDOVER', core, 'unsupported', None, None, 'none', None, _NO_HANDOVER[core], kind='procedure'),
        ]
        for cid in ('QOS_5QI', 'QOS_QFI', 'QOS_FLOW', 'QOS_GBR', 'QOS_MBR'):
            m.append(_e(cid, core, 'unsupported', None, None, 'none', None, _NO_QOS[core]))
        m += [
            _e('PACKET_LOSS', core, 'unsupported', None, None, 'none', None, _NO_LOSS),
            _e('JITTER', core, 'unsupported', None, None, 'none', None, _NO_JITTER),
            _e('USER_PLANE_LATENCY', core, 'unsupported', None, None, 'none', None, _NO_UP_LATENCY),
            _e('STEERING_UE_RTT', core, 'partial', 'steering', 'ue-probe', 'per-ue', '20s', _STEER_RTT, unit='milliseconds')
            if free5gc else _e('STEERING_UE_RTT', core, 'unsupported', None, None, 'none', None, _STEER_OAI),
            _e('STEERING_UP_PATH', core, 'partial', 'steering', 'dn-taps', 'per-session', '1s', _STEER_PATH, kind='state')
            if free5gc else _e('STEERING_UP_PATH', core, 'unsupported', None, None, 'none', None, _STEER_OAI, kind='state'),
            _e('INCIDENT_CURRENT_STATE', core, 'supported', 'analytics-service', 'in-memory', 'core', 'per-request', kind='state',
               note='recomputed on every request from live data; its lifecycle state comes from the persistent incident store'),
            _e('INCIDENT_HISTORY', core, 'supported', 'analytics-service', 'incident-store', 'core', 'evaluation-interval', kind='state',
               note='persisted occurrences with lifecycle pending/active/recovering/resolved/unknown and timeline (SQLite on the '
                    "service's PVC, configurable retention); docs/llm-anomaly-diagnosis.md"),
            _e('INCIDENT_RESTART_PERSISTENCE', core, 'supported', 'analytics-service', 'incident-store', 'core', 'evaluation-interval',
               kind='state', note='incidents, their evidence snapshot and timeline survive an analytics-service restart; the anomaly '
                                  'rules\' hysteresis (anomaly_state_persistent=false) still restarts from unknown'),
        ]
        # services/README.md: the per-NF signals the core-agnostic contract reports
        m += [
            _e('NF_PLATFORM_STATE', core, 'supported', 'prometheus', 'kube-state', 'per-nf', '30s', kind='state',
               note='Kubernetes container readiness (kube_pod_container_status_ready)' + (
                   '' if free5gc else ', read through the fiveg_nf_up recording rule (same series)')),
            _e('NF_NATIVE_TELEMETRY', core, 'partial', 'prometheus', 'native', 'per-nf', '30s',
               'nrf, upf and webui expose no Prometheus /metrics endpoint: their native telemetry is unsupported; every other '
               'NF is scraped (up, free5gc_* series)', kind='state')
            if free5gc else
            _e('NF_NATIVE_TELEMETRY', core, 'unsupported', None, None, 'none', None,
               'OAI CN5G NFs expose no Prometheus metrics endpoint in this lab: platform state comes from kube-state-metrics '
               'and SBI KPIs from OpenTelemetry spans (spanmetrics)', kind='state'),
            _e('NF_RESTART_COUNT', core, 'supported', 'prometheus', 'kube-state', 'per-nf', '30s', unit='count'),
            _e('LOG_EVENTS', core, 'supported', 'loki', 'container-logs', 'per-nf', 'event-based', kind='events',
               note='container log lines of the NFs, grouped by fingerprint and redacted'),
        ]
    m = _per_nf(m)
    return [{k: v for k, v in e.items() if v is not None or k in ('reason', 'source', 'origin', 'freshness')} for e in m]


_INDEX = {}


def entry(core, capability_id):
    """The static entry of one capability on one core (a copy: callers never alter the contract)."""
    if not _INDEX:
        _INDEX.update({(e['core'], e['id']): e for e in static_matrix()})
    return dict(_INDEX[(core, capability_id)])


def support_for(core, capability_id, nf=None):
    """(support, reason) of one capability on one core, optionally for one NF: 'supported' | 'partial' |
    'unsupported' (reason says why) | 'not_applicable' (the capability does not concern that NF). The static
    contract only -- live availability stays matrix()'s job. Raises KeyError for an undeclared capability."""
    e = entry(core, capability_id)
    if nf is not None and 'applies_to' in e and nf not in e['applies_to']:
        return 'not_applicable', '%s does not concern the %s' % (capability_id, nf.upper())
    if e['support'] == 'unsupported':
        return 'unsupported', e['reason']
    if nf is not None and nf in (e.get('unsupported_for') or {}):
        return 'unsupported', e['unsupported_for'][nf]
    if nf is not None and e.get('nf_support') == 'supported':
        return 'supported', None
    return e['support'], e['reason']


STEERING_DISABLED = ('no_sample', 'traffic-steering observations disabled (STEERING_ENABLED=0)')


def availability(entry, prom_rows, backends, upf_states, store_ok=True, steering_states=None):
    """LIVE availability of one entry. `prom_rows[(core, id)]` = rows | None (query failed) for presence probes,
    `backends` = {name: reachable}, `upf_states[(core, id)]` = 'present'|'no_series'|'stale'|'incomplete',
    `steering_states[(core, id)]` = (availability, detail) of the steering sources (absent when disabled)."""
    if entry['support'] == 'unsupported':
        return 'not_applicable', None
    if entry.get('source') == 'steering':
        return (steering_states or {}).get((entry['core'], entry['id']), STEERING_DISABLED)
    key = (entry['core'], entry['id'])
    if key in upf_states:
        state = upf_states[key]
        if state == 'backend_unavailable':
            return 'backend_unavailable', 'prometheus could not be queried'
        return {'present': 'present', 'incomplete': 'incomplete'}.get(state, 'no_sample'), None if state == 'present' else state
    if key in prom_rows:
        rows = prom_rows[key]
        if rows is None:
            return 'backend_unavailable', 'prometheus could not be queried'
        return ('present', None) if rows and float(rows[0]['value'][1]) > 0 else ('no_sample', 'series absent')
    src = entry['source']
    if src in ('loki', 'tempo'):
        return ('event_based', None) if backends.get(src) else ('backend_unavailable', '%s not reachable' % src)
    if entry.get('origin') == 'incident-store':
        return ('present', None) if store_ok else ('backend_unavailable', 'incident store not configured or not readable')
    if src == 'analytics-service':
        return 'present', None
    return 'event_based', None


STEERING_IDS = ('STEERING_UE_RTT', 'STEERING_UP_PATH')


def matrix(prom, backends, upf_states, errors, store_ok=True, steering_states=None):
    """The full matrix with live availability. Prometheus probes are fixed-text `count()` queries.

    The traffic-steering capabilities are declared only while STEERING_ENABLED=1 (`steering_states` given): with the flag
    off (default) the matrix is exactly the one before the experiment, so core-agnostic consumers keep one code path for
    both cores (a 'partial'/no-sample free5GC entry would make a consumer explain an absence on free5GC only)."""
    entries = [e for e in static_matrix() if steering_states is not None or e['id'] not in STEERING_IDS]
    rows = {}
    for e in entries:
        q = q_capability_presence(e['core'], e['id']) if e['support'] != 'unsupported' else None
        if q is None or (e['core'], e['id']) in upf_states:
            continue
        try:
            rows[(e['core'], e['id'])] = prom.query(q)
        except BackendError as exc:   # a backend failure is reported as such, never as absence
            errors.append({'source': 'prometheus', 'error': str(exc)})
            rows[(e['core'], e['id'])] = None
    for e in entries:
        e['availability'], detail = availability(e, rows, backends, upf_states, store_ok, steering_states)
        if detail:
            e['availability_detail'] = detail
    return {'version': VERSION, 'support_values': list(SUPPORT), 'availability_values': list(AVAILABILITY),
            'entries': entries}
