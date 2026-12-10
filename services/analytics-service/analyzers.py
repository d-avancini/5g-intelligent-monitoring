"""Procedure analytics. Two separate semantics are kept apart on purpose:
 * traces      -> strong, per-procedure correlation through the trace id;
 * metrics/log -> shared context by time window only (never per-UE/per-trace)."""
import re
import time
from concurrent.futures import ThreadPoolExecutor

import registration
from catalog import q_registration_lines
from clients import BackendError, TraceNotFound, canonical_search_id
from semantics import CORES, procedures_in_trace, rules_for
from traces import normalize_trace

WINDOW_RE = re.compile(r'^(\d+)([smhd])$')
_UNITS = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}
MAX_WINDOW_S = 7 * 86400


def parse_window(window):
    m = WINDOW_RE.match(window or '')
    if not m:
        raise ValueError('window must look like 30s, 5m, 2h or 1d')
    seconds = int(m.group(1)) * _UNITS[m.group(2)]
    if not 0 < seconds <= MAX_WINDOW_S:
        raise ValueError('window must be between 1s and 7d')
    return seconds


def traceql_for(rule):
    return ('{ resource.service.name = "%s" && span:kind = server && span.http.method = "%s" '
            '&& span.http.route = "%s" } with (most_recent=true)') % (rule['to'], rule['method'], rule['route'])


_RE2_METACHARS = re.compile(r'([.^$*+?()\[\]{}|\\])')


def _traceql_regex_literal(s):
    """Escapes only the characters that are actually RE2 metacharacters. Deliberately NOT `re.escape()`:
    that also escapes `-` (not a metacharacter outside a character class) as `\\-`, which Tempo's TraceQL
    parser rejects as an invalid string-literal escape (Go string-literal escaping, checked before the
    regex engine ever sees it) -- real bug, found live while validating the "unknown" (incomplete
    attempt) classification path: every route configured in catalog.py/semantics.py contains a hyphen, so traceql_for_incomplete()
    failed with HTTP 400 ("invalid char escape") on every real call, not just a corner case."""
    return _RE2_METACHARS.sub(r'\\\1', s)


def traceql_for_incomplete(rule):
    """A second, separate search for attempts whose server side was
    never observed -- the client (AMF) span never gets a `http.route` attribute (that is set by SERVER-side
    instrumentation only), so this matches on the client's own `http.url` instead, anchored at the end so
    the sibling `.../sm-contexts/:smContextRef/modify` route is never matched (same exclusion the
    server-side query gets for free from an exact `span.http.route` match)."""
    return ('{ resource.service.name = "%s" && span:kind = client && span.http.method = "%s" '
            '&& span.http.url =~ ".*%s$" } with (most_recent=true)') % (
        rule['from'], rule['method'], _traceql_regex_literal(rule['route']))


def _start_ns(t):
    return int(t.get('startTimeUnixNano', 0))


def find_procedures(tempo, rule, procedure, window_s, limit, workers=4, core=None):
    """Two TraceQL searches (complete, server-observed calls; and incomplete, client-only attempts)
    -> merge -> de-duplicate by trace id -> bounded-concurrency detail fetch -> newest first.
    A trace found by either search is fetched and classified once; procedures_in_trace() itself decides
    the real outcome (success/failure/unknown) from whatever the trace actually contains."""
    now = int(time.time())
    hits = list(tempo.search(traceql_for(rule), now - window_s, now + 60, limit))
    hits += list(tempo.search(traceql_for_incomplete(rule), now - window_s, now + 60, limit))
    unique = {}
    for h in hits:
        tid = canonical_search_id(h.get('traceID'))
        if tid and tid not in unique:
            unique[tid] = {**h, 'traceID': tid}
    ordered = sorted(unique.values(), key=_start_ns, reverse=True)[:limit]
    errors = []

    def fetch(hit):
        tid = hit['traceID'].lower()
        try:
            return procedures_in_trace(normalize_trace(tempo.get_trace(tid), tid), procedure, core)
        except TraceNotFound:
            errors.append({'trace_id': tid, 'error': 'trace_not_found_yet'})
        except (BackendError, ValueError) as exc:
            errors.append({'trace_id': tid, 'error': str(exc)})
        return []

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        results = list(pool.map(fetch, ordered))
    procs = [p for group in results for p in group]
    procs.sort(key=lambda p: p['start_ns'], reverse=True)   # numeric, not lexicographic
    return procs, errors


def pdu_session_establishment(tempo, window, limit=20, workers=4, core='free5gc'):
    window_s = parse_window(window)
    rule = rules_for(core)['PDU_SESSION_ESTABLISHMENT']
    procs, errors = find_procedures(tempo, rule, 'PDU_SESSION_ESTABLISHMENT', window_s, limit, workers, core)
    return {'window': window, 'core': core, 'count': len(procs), 'procedures': procs, 'errors': errors,
            'correlation': 'trace-id'}


def _safe(fn, errors, label, default=None):
    try:
        return fn()
    except BackendError as exc:
        errors.append({'source': label, 'error': str(exc)})
        return default


def _loki_count(loki, core, service, pattern, window):
    q = ('sum(count_over_time({core="%s", service_name="%s"} |~ "%s" [%s]))' % (core, service, pattern, window))
    return loki.scalar(q)


def _metrics_logs_context(prom, loki, window, kind, core, ns):
    """Time-window context only: says what happened in the cluster during the window."""
    errors, data = [], {}
    if core == 'oai':
        return _oai_logs_context(loki, window, kind, core)
    if kind == 'registration':
        data['gmm_transitions'] = _safe(lambda: prom.scalar(
            'sum(increase(free5gc_amf_business_ue_gmm_transitions_total{namespace="%s"}[%s]))' % (ns, window)), errors, 'prometheus')
        data['registered_ues'] = _safe(lambda: prom.scalar(
            'sum(free5gc_amf_business_ue_gmm_state_count{namespace="%s"})' % ns), errors, 'prometheus')
        data['amf_registration_log_lines'] = _safe(lambda: _loki_count(loki, core, 'amf', 'Handle Registration Request', window), errors, 'loki')
    elif kind == 'authentication':
        data['amf_authentication_log_lines'] = _safe(lambda: _loki_count(loki, core, 'amf', 'Handle Authentication|Authentication', window), errors, 'loki')
        data['ausf_authentication_log_lines'] = _safe(lambda: _loki_count(loki, core, 'ausf', 'Auth', window), errors, 'loki')
    elif kind == 'pdu-session':
        data['pdu_session_events'] = _safe(lambda: prom.scalar(
            'sum(increase(free5gc_amf_business_pdu_session_events_total{namespace="%s"}[%s]))' % (ns, window)), errors, 'prometheus')
        data['active_pdu_sessions'] = _safe(lambda: prom.scalar(
            'sum(free5gc_amf_business_active_pdu_session_current_count{namespace="%s"})' % ns), errors, 'prometheus')
        data['smf_pdu_log_lines'] = _safe(lambda: _loki_count(loki, core, 'smf', 'PDU', window), errors, 'loki')
    return {'semantics': 'time-window-only', 'core': core, 'data': data, 'errors': errors}


# OAI CN5G exposes no native Prometheus business metrics: its window context is made of Loki log counts.
_OAI_LOG_PATTERNS = {
    'registration': [('amf_registration_log_lines', 'amf', 'Registration')],
    'authentication': [('amf_authentication_log_lines', 'amf', 'Authentication'),
                       ('ausf_authentication_log_lines', 'ausf', 'Auth')],
    'pdu-session': [('smf_pdu_log_lines', 'smf', 'PDU')],
}


def _oai_logs_context(loki, window, kind, core):
    errors, data = [], {}
    for key, service, pattern in _OAI_LOG_PATTERNS.get(kind, []):
        data[key] = _safe(lambda s=service, p=pattern: _loki_count(loki, core, s, p, window), errors, 'loki')
    return {'semantics': 'time-window-only', 'core': core, 'data': data, 'errors': errors,
            'note': 'OAI CN5G has no native Prometheus business metrics; only Loki log counts are available'}


REGISTRATION_LOOKBACK_S = 120   # a registration that started just before the window still has its request read


def registration_procedures(tempo, loki, window_s, core, limit, workers, errors):
    """REGISTRATION procedures from the AMF's own NAS/GMM log lines (registration.py), never from a single SBI
    call. free5GC registrations are also linked (never merged) to the AUTHENTICATION trace that ran while they
    were the only one in progress. Returns (procedures, truncated) or (None, False) if Loki failed."""
    now = time.time()
    got = _safe(lambda: loki.query_range(q_registration_lines(core), now - window_s - REGISTRATION_LOOKBACK_S, now + 5,
                                         direction='backward'), errors, 'loki')
    if got is None:
        return None, False
    auth = None
    if core == 'free5gc':
        # Tempo rejects a search range above 168h (= MAX_WINDOW_S): the lookback never pushes a 7d window past it
        auth_s = min(window_s + REGISTRATION_LOOKBACK_S, MAX_WINDOW_S)
        found = _safe(lambda: find_procedures(tempo, rules_for(core)['AUTHENTICATION'], 'AUTHENTICATION',
                                              auth_s, max(limit, 20), workers, core), errors, 'tempo')
        auth = found[0] if found else None
    procs = registration.reconstruct(core, got['result'], window_s, int(now * 1e9), auth)
    return procs, bool(got.get('truncated'))


def procedure_summary(kind, tempo, prom, loki, window, core='free5gc', ns='free5gc', limit=20, workers=4):
    window_s = parse_window(window)
    errors = []
    trace_part = None
    if kind == 'registration':
        procs, truncated = registration_procedures(tempo, loki, window_s, core, limit, workers, errors)
        out = {'procedure': kind, 'window': window, 'core': core, 'traces': None,
               'metrics_and_logs': _metrics_logs_context(prom, loki, window, kind, core, ns), 'errors': errors}
        if procs is not None:
            out.update({
                'semantics': 'nas-log-evidence', 'correlation': 'amf_ue_ngap_id' if core == 'free5gc' else 'sequential',
                'count': len(procs), 'success': sum(1 for p in procs if p['status'] == 'success'),
                'failure': sum(1 for p in procs if p['status'] == 'failure'),
                'unknown': sum(1 for p in procs if p['status'] == 'unknown'),
                'procedures': procs[:limit], 'truncated': truncated or len(procs) > limit,
                'support': 'supported' if core == 'free5gc' else 'partial',
            })
        return out
    rules = rules_for(core)
    rule, name = {'authentication': (rules['AUTHENTICATION'], 'AUTHENTICATION'),
                  'pdu-session': (rules['PDU_SESSION_ESTABLISHMENT'], 'PDU_SESSION_ESTABLISHMENT')}.get(kind, (None, None))
    if rule:
        got = _safe(lambda: find_procedures(tempo, rule, name, window_s, limit, workers, core), errors, 'tempo')
        if got is not None:
            procs, terr = got
            trace_part = {'semantics': 'trace-id', 'count': len(procs),
                          'success': sum(1 for p in procs if p['status'] == 'success'),
                          'failure': sum(1 for p in procs if p['status'] == 'failure'),
                          'procedures': procs, 'errors': terr}
    return {'procedure': kind, 'window': window, 'core': core, 'traces': trace_part,
            'metrics_and_logs': _metrics_logs_context(prom, loki, window, kind, core, ns), 'errors': errors}


def network_summary(tempo, prom, loki, window, core='free5gc', ns='free5gc'):
    parse_window(window)
    errors = []
    if core == 'oai':
        summary = {
            'error_log_lines': _safe(lambda: loki.scalar('sum(count_over_time({core="%s"} |~ "(?i)error|fail" [%s]))' % (core, window)),
                                     errors, 'loki'),
            'tempo_ready': tempo.ready(),
            'note': 'OAI CN5G has no native Prometheus business metrics (registered UEs, PDU sessions, SBI counters)',
        }
        return {'window': window, 'core': core, 'semantics': 'time-window-only', 'summary': summary, 'errors': errors}
    summary = {
        'registered_ues': _safe(lambda: prom.scalar('sum(free5gc_amf_business_ue_gmm_state_count{namespace="%s"})' % ns), errors, 'prometheus'),
        'active_pdu_sessions': _safe(lambda: prom.scalar('sum(free5gc_amf_business_active_pdu_session_current_count{namespace="%s"})' % ns), errors, 'prometheus'),
        'sbi_inbound_requests': _safe(lambda: prom.scalar('sum(increase(free5gc_sbi_inbound_request_total{namespace="%s"}[%s]))' % (ns, window)), errors, 'prometheus'),
        'error_log_lines': _safe(lambda: loki.scalar('sum(count_over_time({core="%s"} |~ "(?i)error|fail" [%s]))' % (core, window)), errors, 'loki'),
        'tempo_ready': tempo.ready(),
    }
    return {'window': window, 'core': core, 'semantics': 'time-window-only', 'summary': summary, 'errors': errors}
