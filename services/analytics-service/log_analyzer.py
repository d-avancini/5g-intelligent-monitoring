"""Turns raw Loki log lines into semantic log_events.

Classification is pattern-based against lines this lab's own NFs are known to emit
(scripts/README.md, nwdaf/README.md). A line that does not match a known, reasonably unambiguous
pattern becomes UNKNOWN_EVENT rather than being forced into a category by a weak textual guess (when
the parser is not reliable enough, the line is UNKNOWN_EVENT). Every example line is redacted
before being returned.
"""
import hashlib
import re
import time

from redact import redact_text

CATEGORIES = ('REGISTRATION_EVENT', 'AUTHENTICATION_EVENT', 'PDU_SESSION_EVENT', 'PFCP_EVENT', 'SBI_ERROR',
             'NF_STARTUP', 'NF_UNAVAILABLE', 'DATABASE_ERROR', 'TELEMETRY_ERROR', 'UNKNOWN_EVENT')

# Ordered: the first matching pattern wins. Patterns look for a specific, known phrase from this project's
# own NF logs (free5GC Go NFs, UERANSIM, OAI C++ NFs, MongoDB, Alloy) -- not a bare generic keyword.
_PATTERNS = [
    ('REGISTRATION_EVENT', re.compile(r'Initial Registration is successful|Handle Registration Request|Registration Reject'
                                      r'|RegistrationAccept|5GMM-REGISTERED|Deregistration', re.I)),
    ('AUTHENTICATION_EVENT', re.compile(r'Handle Authentication|Authentication (Request|Response|Failure|Reject)'
                                        r'|5g-aka-confirmation|generate-auth-data|Security Mode', re.I)),
    ('PDU_SESSION_EVENT', re.compile(r'PDU Session [Ee]stablishment|sm-contexts|PDU Session [Rr]elease'
                                     r'|PduSessionEstablishment|PS-ACTIVE', re.I)),
    ('PFCP_EVENT', re.compile(r'\bPFCP\b|pfcp\.session_establishment|SX HEARTBEAT|Session Establishment Request'
                              r'|Session Establishment Response', re.I)),
    ('SBI_ERROR', re.compile(r'\bHTTP (4\d\d|5\d\d)\b|status[_ ]?code[=: ]*(4\d\d|5\d\d)|response 400'
                             r'|error in updating|BSONObjectTooLarge', re.I)),
    ('NF_STARTUP', re.compile(r'Server started|listening on|tracing enabled|NG Setup procedure is successful'
                              r'|SCTP connection established', re.I)),
    ('NF_UNAVAILABLE', re.compile(r'connection refused|context deadline exceeded|no route to host|dial tcp.*refused'
                                  r'|CrashLoopBackOff|Cannot get response when calling', re.I)),
    ('DATABASE_ERROR', re.compile(r'\bmongo(db)?\b.*(error|fail|timeout)|MongoNetworkError|failed to connect to mongo', re.I)),
    ('TELEMETRY_ERROR', re.compile(r'fsnotify|OTLP export failed|tracing disabled|otel.*(error|fail)', re.I)),
]

_SEVERITY_MAP = {'debug': 'info', 'info': 'info', 'warn': 'warning', 'warning': 'warning', 'error': 'error',
                 'critical': 'critical', 'fatal': 'critical'}
_LINE_SEVERITY = [
    ('critical', re.compile(r'\b(panic|fatal|critical)\b', re.I)),
    ('error', re.compile(r'\berror\b', re.I)),
    ('warning', re.compile(r'\bwarn(ing)?\b', re.I)),
    ('info', re.compile(r'\binfo\b', re.I)),
]

# Strips the volatile parts of a line (hex ids, digits, IPs, quoted strings) so repeated events with
# different SUPIs/IDs/timestamps still fold into one fingerprint.
_NORMALIZE = [
    (re.compile(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}[.,]?\d*'), '<ts>'),
    (re.compile(r'\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b'), '<ip>'),
    (re.compile(r'\b0x[0-9a-fA-F]+\b'), '<hex>'),
    (re.compile(r'\b[0-9a-fA-F]{16,}\b'), '<id>'),
    (re.compile(r'\b\d+\b'), '<n>'),
]


def classify(line):
    for category, pattern in _PATTERNS:
        if pattern.search(line):
            return category
    return 'UNKNOWN_EVENT'


def severity_of(detected_level, line):
    if detected_level:
        mapped = _SEVERITY_MAP.get(detected_level.lower())
        if mapped:
            return mapped
    for sev, pattern in _LINE_SEVERITY:
        if pattern.search(line):
            return sev
    return 'unknown'


def _normalize(line):
    out = line
    for pattern, repl in _NORMALIZE:
        out = pattern.sub(repl, out)
    return out


def fingerprint_of(core, namespace, nf, category, severity, line):
    basis = '|'.join((core or '', namespace or '', nf or '', category, severity, _normalize(line)))
    return hashlib.sha256(basis.encode('utf-8', 'replace')).hexdigest()[:16]


def event_of(core, namespace, nf, pod, container, line, epoch_seconds, detected_level=None):
    """One raw log line turned into its (fingerprint, category, severity, redacted line) shape, before grouping."""
    category = classify(line)
    severity = severity_of(detected_level, line)
    fp = fingerprint_of(core, namespace, nf, category, severity, line)
    return {'fingerprint': fp, 'core': core, 'namespace': namespace, 'network_function': nf, 'pod': pod,
            'container': container, 'category': category, 'severity': severity, 'timestamp': epoch_seconds,
            'line': redact_text(line)}


def group(events, group_window_seconds):
    """Folds same-fingerprint events into groups: first_seen/last_seen/occurrences/one redacted example.
    A same-fingerprint event arriving more than `group_window_seconds` after the group's current
    `last_seen` starts a NEW group (so `occurrences` never silently spans unrelated bursts)."""
    open_groups = {}   # fingerprint -> group dict (most recent one for that fingerprint)
    out = []
    for ev in sorted(events, key=lambda e: e['timestamp']):
        fp = ev['fingerprint']
        g = open_groups.get(fp)
        if g is not None and ev['timestamp'] - g['last_seen'] <= group_window_seconds:
            g['last_seen'] = ev['timestamp']
            g['occurrences'] += 1
        else:
            g = {'fingerprint': fp, 'core': ev['core'], 'namespace': ev['namespace'],
                'network_function': ev['network_function'], 'pod': ev['pod'], 'container': ev['container'],
                'category': ev['category'], 'severity': ev['severity'], 'first_seen': ev['timestamp'],
                'last_seen': ev['timestamp'], 'occurrences': 1, 'example': ev['line']}
            open_groups[fp] = g
            out.append(g)
    return out


def events_from_loki_streams(streams, core, window_seconds=None):
    """Flattens a Loki query_range `result` (list of {stream, values}) into raw per-line events, ready for
    `group()`. `service_name` is read from the stream labels (Loki's own label, set by Alloy); a stream
    with no `service_name` still yields events with `network_function=None` (missing labels)."""
    out = []
    for stream in streams or []:
        labels = stream.get('stream') or {}
        nf = labels.get('service_name')
        namespace = labels.get('namespace')
        pod = labels.get('pod')
        container = labels.get('container')
        level = labels.get('detected_level')
        for value in stream.get('values') or []:
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                continue
            ts_ns, line = value
            try:
                epoch = int(ts_ns) / 1e9
            except (TypeError, ValueError):
                continue
            out.append(event_of(core, namespace, nf, pod, container, str(line), epoch, level))
    return out
