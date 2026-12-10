"""REGISTRATION procedure reconstructed from REAL AMF NAS/GMM log evidence (services/README.md).

Why logs and not a trace: a NAS Registration starts from NGAP/SCTP, which carries no `traceparent`, so no
single trace covers it -- every SBI chain it triggers (authentication, 5G-AKA confirmation, UECM/SDM,
policy) is a trace of its own (observability/README.md, "Limitations"). The AMF, however, logs every step of the
5GMM procedure with a per-UE key and a timestamp. This module turns those lines into procedures:

  free5GC  -- GMM lines carry `[amf_ue_ngap_id:RU:<ran>,AU:<amf>(3GPP)]`: steps are grouped by
              (AMF pod, AMF UE NGAP ID), so concurrent registrations never mix.
  OAI      -- 5GMM state-transition lines carry NO UE identifier: steps are paired in order; a start
              seen while another registration is still open makes BOTH `unknown` (ambiguous), never a
              guess. Hence `partial` support for OAI.

Outcome rules (from the AMF sources, never from a single SBI call):
  success  -- Registration Complete observed after Registration Accept (OAI: also Accept sent without
              T3550, which ends the procedure on the AMF side);
  failure  -- a deterministic reject observed: Registration Reject or Authentication Reject;
  unknown  -- anything else: T3550 exhausted (the AMF registers the UE without confirmation), UE context
              released, no terminal step observed yet, or ambiguous pairing. Incomplete is never failure.
`duration_ms` exists only when both the start and a terminal step were observed. No SUPI, SUCI or log text
leaves this module: only event names, timestamps and the NGAP id (an ephemeral protocol id).
"""
import re

ANSI = re.compile(r'\x1b\[[0-9;]*m')
FREE5GC_KEY = re.compile(r'amf_ue_ngap_id:RU:(\d+),AU:(\d+)')
FREE5GC_EVENTS = [
    (re.compile(r'Handle Registration Request\s*$'), 'request'),
    (re.compile(r'RegistrationType: (Initial Registration|Mobility Registration Updating|Periodic Registration Updating|Reserved)'), 'type'),
    (re.compile(r'Send Registration Accept\s*$'), 'accept'),
    (re.compile(r'Handle Registration Complete\s*$'), 'complete'),
    (re.compile(r'Send Registration Reject\s*$'), 'reject'),
    (re.compile(r'Send Authentication Reject\s*$'), 'authentication_reject'),
    (re.compile(r'T3550 Expires \d+ times, abort retransmission of Registration Accept'), 't3550_exhausted'),
    (re.compile(r'UE Context released, abort retransmission of Registration Accept'), 'context_released'),
]
OAI_TRANSITION = re.compile(r'\[info\] 5GMM state transition: (\S+) -> (\S+) \(event: \[([A-Z0-9_]+)\]\)')
OAI_EVENTS = {
    'REGISTRATION_REQUEST_RECEIVED': 'request',
    'REGISTRATION_ACCEPT_SENT_WITH_T3550': 'accept',
    'REGISTRATION_ACCEPT_SENT_NO_T3550': 'accept_final',
    'REGISTRATION_COMPLETE_RECEIVED': 'complete',
    'REGISTRATION_REJECT_SENT': 'reject',
    'AUTHENTICATION_REJECT_SENT': 'authentication_reject',
}
REG_TYPES = {'Initial Registration': 'initial', 'Mobility Registration Updating': 'mobility_update',
             'Periodic Registration Updating': 'periodic_update', 'Reserved': 'reserved'}
TERMINAL = {'complete': 'success', 'accept_final': 'success', 'reject': 'failure', 'authentication_reject': 'failure',
            't3550_exhausted': 'unknown', 'context_released': 'unknown'}
REASONS = {
    'complete': 'Registration Complete observed after Registration Accept',
    'accept_final': 'Registration Accept sent without T3550 (procedure ends at the AMF)',
    'reject': 'Registration Reject sent by the AMF',
    'authentication_reject': 'Authentication Reject sent by the AMF during the registration',
    't3550_exhausted': 'T3550 exhausted: Registration Accept never confirmed by a Registration Complete',
    'context_released': 'UE context released before Registration Complete',
}
AMBIGUOUS_REASON = 'overlapping registrations: the OAI transition lines carry no UE identifier'
SUPERSEDED_REASON = 'a new Registration Request arrived for the same UE before any terminal step'
IN_PROGRESS_REASON = 'in progress: no terminal step yet'
NO_TERMINAL_REASON = 'no terminal step (Complete, Reject) observed after the request'
IN_PROGRESS_S = 30


def _iso(ns):
    import datetime
    return datetime.datetime.fromtimestamp(ns / 1e9, tz=datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.%fZ')[:-4] + 'Z'


def lines_from_loki(result):
    """[(ts_ns, stream_id, line)] from a Loki query_range result, oldest first."""
    out = []
    for stream in result or []:
        labels = stream.get('stream') or {}
        sid = labels.get('pod') or labels.get('instance') or ''
        for ts, line in stream.get('values') or []:
            out.append((int(ts), sid, ANSI.sub('', line)))
    out.sort(key=lambda r: r[0])
    return out


def _event_free5gc(line):
    for rx, name in FREE5GC_EVENTS:
        m = rx.search(line)
        if m:
            return name, (REG_TYPES.get(m.group(1)) if name == 'type' else None)
    return None, None


def _new(core, start_ns, key=None):
    return {'procedure': 'REGISTRATION', 'core': core, 'status': 'unknown', 'registration_type': None,
            'started_ns': start_ns, 'accept_ns': None, 'completed_ns': None, 'terminal': None, 'key': key, 'steps': [],
            'ambiguous': False}


def _close(proc, event, ts):
    proc['terminal'] = event
    proc['completed_ns'] = ts
    proc['status'] = TERMINAL[event]


def classify_free5gc(lines):
    """Procedures from free5GC AMF GMM lines, grouped by (AMF pod, AMF UE NGAP ID)."""
    open_by_key, done = {}, []
    for ts, sid, line in lines:
        name, rtype = _event_free5gc(line)
        if name is None:
            continue
        m = FREE5GC_KEY.search(line)
        if not m:
            continue                      # a step without its UE key cannot be attributed: ignored, never guessed
        key = (sid, int(m.group(2)))
        proc = open_by_key.get(key)
        if name == 'request':
            if proc is not None:          # a new request on the same UE key before a terminal step: the old one stays unknown
                proc['superseded'] = True
                done.append(proc)
            proc = open_by_key[key] = _new('free5gc', ts, key)
            proc['steps'].append(('request', ts))
            continue
        if proc is None:
            continue                      # step of a registration whose request is outside the read interval
        proc['steps'].append((name, ts))
        if name == 'type':
            proc['registration_type'] = rtype
        elif name == 'accept':
            proc['accept_ns'] = proc['accept_ns'] or ts
        elif name in TERMINAL:
            if name == 'complete' and proc['accept_ns'] is None:
                continue                  # a Complete without an observed Accept is not taken as success
            _close(proc, name, ts)
            done.append(proc)
            del open_by_key[key]
    return done + list(open_by_key.values())


def classify_oai(lines):
    """Procedures from OAI AMF 5GMM transitions (no UE key on the line): paired in order, overlaps -> unknown."""
    done, current = [], None
    for ts, sid, line in lines:
        m = OAI_TRANSITION.search(line)
        if not m or m.group(3) not in OAI_EVENTS:
            continue
        name = OAI_EVENTS[m.group(3)]
        if name == 'request':
            if current is not None:       # overlap: the transition lines cannot tell which UE each step belongs to
                current['ambiguous'] = True
                done.append(current)
                current = _new('oai', ts)
                current['ambiguous'] = True
            else:
                current = _new('oai', ts)
            current['steps'].append(('request', ts))
            continue
        if current is None:
            continue
        current['steps'].append((name, ts))
        if name == 'accept':
            current['accept_ns'] = current['accept_ns'] or ts
        elif name in TERMINAL:
            if name == 'complete' and current['accept_ns'] is None:
                continue
            _close(current, name, ts)
            done.append(current)
            current = None
    if current is not None:
        done.append(current)
    return done


def public(proc, now_ns):
    """The API view of one procedure (no stream ids, no raw lines)."""
    status, reason = proc['status'], REASONS.get(proc['terminal'])
    if proc['ambiguous']:
        status, reason = 'unknown', AMBIGUOUS_REASON
    elif proc.get('superseded'):
        status, reason = 'unknown', SUPERSEDED_REASON
    elif proc['terminal'] is None:
        age = (now_ns - proc['started_ns']) / 1e9
        reason = IN_PROGRESS_REASON if age < IN_PROGRESS_S else NO_TERMINAL_REASON
    duration = None
    if proc['completed_ns'] is not None and status in ('success', 'failure'):
        duration = round((proc['completed_ns'] - proc['started_ns']) / 1e6, 3)
    out = {
        'procedure': 'REGISTRATION', 'core': proc['core'], 'status': status, 'reason': reason,
        'registration_type': proc['registration_type'], 'started_at': _iso(proc['started_ns']),
        'completed_at': _iso(proc['completed_ns']) if proc['completed_ns'] is not None and status in ('success', 'failure') else None,
        'duration_ms': duration, 'start_ns': proc['started_ns'],
        'trace_id': None,
        'trace_id_reason': 'no root trace exists: a NAS registration starts from NGAP without traceparent (distributed-tracing.md, Limitations)',
        'services': ['%s-amf' % proc['core']],
        'evidence': {'source': 'loki', 'origin': 'amf-nas-log', 'correlation': 'amf_ue_ngap_id' if proc['core'] == 'free5gc' else 'sequential',
                     'steps': [{'event': e, 'at': _iso(t)} for e, t in proc['steps']]},
        'related_traces': [],
    }
    if proc['core'] == 'free5gc' and proc['key'] is not None:
        out['amf_ue_ngap_id'] = proc['key'][1]
    return out


def correlate_authentication(procs, auth_procs):
    """Attaches an AUTHENTICATION trace to a registration only when its start falls inside that registration's
    request->accept interval and NO other registration was in progress then. Authentication stays its own
    procedure: this only records `related_traces`, it never merges the two."""
    def interval(p):
        end = p.get('_accept_ns') or p.get('_end_ns')
        return p['start_ns'], end
    for a in auth_procs or []:
        t = a.get('start_ns')
        if t is None:
            continue
        hits = [p for p in procs if p['start_ns'] <= t <= (interval(p)[1] or p['start_ns'] + 10 * 10**9)]
        if len(hits) == 1:
            hits[0]['related_traces'].append({'trace_id': a['trace_id'], 'procedure': 'AUTHENTICATION', 'status': a['status'],
                                              'correlation': 'temporal: only registration in progress at the authentication start'})
    return procs


def reconstruct(core, loki_result, window_s, now_ns, auth_procs=None):
    """Classified registrations whose start or terminal step falls inside the window (newest first)."""
    lines = lines_from_loki(loki_result)
    raw = classify_free5gc(lines) if core == 'free5gc' else classify_oai(lines)
    lo = now_ns - window_s * 10**9
    procs = []
    for p in raw:
        if p['started_ns'] < lo and (p['completed_ns'] or 0) < lo:
            continue
        pub = public(p, now_ns)
        pub['_accept_ns'] = p['accept_ns']
        pub['_end_ns'] = p['completed_ns']
        procs.append(pub)
    if core == 'free5gc':
        correlate_authentication(procs, auth_procs)
    for p in procs:
        p.pop('_accept_ns', None)
        p.pop('_end_ns', None)
    procs.sort(key=lambda p: p['start_ns'], reverse=True)
    return procs
