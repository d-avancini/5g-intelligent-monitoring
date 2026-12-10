"""Evidence extraction and grounding checks (services/README.md, "Grounding, confidence and limitations").

`summarize()` turns one MCP tool result into a compact, deterministic evidence record (no log text, no
payload dump). `grounding()` checks the final answer against everything the tools actually returned:
every number, trace id, incident id and network function the answer states must appear in the tool
results (numbers with a small tolerance and the usual unit conversions); anything else is reported as
unverified and lowers the confidence. It cannot prove an answer right, only catch invented specifics.

Time quantities ("15 minuti", "15m", "60 minutes", "24 ore") are durations, not network values: they are
taken out of the generic number check and verified only against durations -- the scope window, the windows
the tools actually used and the durations stated in the tool results -- never against an unrelated number
(a KPI equal to 16 does not verify "16 minuti"). Request parameters echoed by the MCP envelope (`limit`,
`evidence[].request`) are not network data: they verify a number only when the text names them as a limit.
"""
import json
import re

NF_NAMES = ('amf', 'ausf', 'chf', 'nrf', 'nssf', 'pcf', 'smf', 'udm', 'udr', 'upf', 'webui')
_NUM = re.compile(r'(?<![\w.])-?\d+(?:[.,]\d+)?(?![\w])')
_HEX_ID = re.compile(r'\b(?:[0-9a-f]{32}|[0-9a-f]{16})\b')
_NF = re.compile(r'\b(%s)\b' % '|'.join(NF_NAMES), re.I)
_ISO = re.compile(r'\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?')
# a colon right after the time is punctuation ("alle 18:11:01Z: il log..."), unless a digit follows (12:34:56:78 is not a time)
_CLOCK = re.compile(r'(?<![\w.:])\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|\s?UTC)?(?!\w)(?!:\d)')
_DATE = re.compile(r'(?<![\w.-])\d{4}-\d{2}-\d{2}(?![\w-])')
# a calendar date written in words is a timestamp too ("dell'8 ottobre 2026", "October 8, 2026"): not checked, like the ISO forms
_MONTHS = (r'(?:gennaio|febbraio|marzo|aprile|maggio|giugno|luglio|agosto|settembre|ottobre|novembre|dicembre|january|february|march|'
           r'april|may|june|july|august|september|october|november|december)')
_WORD_DATE = re.compile(r'\b\d{1,2}\s+%s(?:\s+\d{4})?\b|\b%s\s+\d{1,2}(?:st|nd|rd|th)?(?:,?\s+\d{4})?\b' % (_MONTHS, _MONTHS), re.I)

# Duration units (Italian and English) -> seconds. Milliseconds are not listed: "120 ms" is a measured latency
# and stays in the generic number check, exactly as before.
_UNIT_SECONDS = {
    's': 1, 'sec': 1, 'secs': 1, 'secondo': 1, 'secondi': 1, 'second': 1, 'seconds': 1,
    'm': 60, 'min': 60, 'mins': 60, 'minuto': 60, 'minuti': 60, 'minute': 60, 'minutes': 60,
    'h': 3600, 'hr': 3600, 'hrs': 3600, 'ora': 3600, 'ore': 3600, 'hour': 3600, 'hours': 3600,
    'd': 86400, 'giorno': 86400, 'giorni': 86400, 'day': 86400, 'days': 86400,
    'settimana': 604800, 'settimane': 604800, 'week': 604800, 'weeks': 604800,
}
# also the English compound adjective ("the 15-minute window", "a 24-hour window")
_DURATION = re.compile(r'(?<![\w.])(\d+(?:[.,]\d+)?)(?:\s*|-)(%s)\b' % '|'.join(sorted(_UNIT_SECONDS, key=len, reverse=True)), re.I)
# Durations written without digits ("un'ora", "one hour"): recognised as durations, never as numeric claims.
_DURATION_WORDS = [
    (re.compile(r"\b(un['’ ]\s?ora|una ora|an hour|one hour)\b", re.I), 3600),
    (re.compile(r"\b(un minuto|one minute|a minute)\b", re.I), 60),
    (re.compile(r"\b(un giorno|one day|a day)\b", re.I), 86400),
    (re.compile(r"\b(una settimana|one week|a week)\b", re.I), 604800),
]
_WINDOW_VALUE = re.compile(r'^([1-9]\d{0,3})([smhd])$')
_COMPACT_SPAN = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}
# Keys whose values are request parameters echoed back by the MCP envelope, not observed data.
_PARAM_KEYS = ('request', 'arguments', 'limit')
_LIMIT_WORDS = re.compile(r"(limit[ei]?|limit=|massimo|max|al più|at most|top|primi|prime|first)\W{0,3}(di\s+|of\s+)?$", re.I)


def window_seconds(window):
    """Seconds of a window in the API notation ("15m", "1h", "7d"), or None."""
    m = _WINDOW_VALUE.match((window or '').strip())
    return int(m.group(1)) * _COMPACT_SPAN[m.group(2)] if m else None


def durations_in_text(text):
    """[(value, unit_seconds, start, end)] for every time quantity written with digits in `text`."""
    return [(float(m.group(1).replace(',', '.')), _UNIT_SECONDS[m.group(2).lower()], m.start(), m.end())
            for m in _DURATION.finditer(text or '')]


def word_durations(text):
    """Seconds of the durations written without digits ("un'ora", "one day")."""
    return [secs for rx, secs in _DURATION_WORDS for _ in rx.finditer(text or '')]


def _kpi_rows(kpis, limit=40):
    return [{k: v for k, v in {'name': x.get('name'), 'network_function': x.get('network_function'), 'value': x.get('value'),
                               'unit': x.get('unit'), 'status': x.get('status'), 'origin': x.get('origin')}.items() if v is not None}
            for x in (kpis or [])[:limit]]


def _scalar(v):
    if isinstance(v, (int, float, str, bool)) or v is None:
        return v
    return '(%s)' % type(v).__name__


def summarize(tool, sc):
    """Compact key values of a successful structured tool result."""
    d = sc.get('data')
    if d is None:
        return {}
    if tool == 'get_nf_health':
        return {k: d.get(k) for k in ('network_function', 'status', 'platform_state', 'telemetry_state') if d.get(k) is not None} | {
            'reasons': (d.get('reasons') or [])[:3], 'kpis': _kpi_rows(d.get('kpis'))}
    if tool in ('get_kpis', 'get_network_summary'):
        out = {'kpis': _kpi_rows(d.get('kpis'))}
        cov = d.get('kpi_coverage') or {}
        out['unsupported'] = sorted({'%s%s' % (g['name'], '@' + g['network_function'] if g.get('network_function') else '')
                                     for g in cov.get('unsupported') or []})[:20]
        out['not_returned'] = sorted({'%s%s' % (g['name'], '@' + g['network_function'] if g.get('network_function') else '')
                                      for g in cov.get('not_returned') or []})[:20]
        if tool == 'get_network_summary':
            out['backends'] = [{'name': b.get('name'), 'reachable': b.get('reachable')} for b in d.get('backends') or []]
        return out
    if tool == 'get_nwdaf_analytics':
        return {'analytics': [{'core': a.get('core'), 'analytic_id': a.get('analytic_id'), 'status': a.get('status'),
                               'value': _scalar(a.get('value')), 'unit': a.get('unit')} for a in d.get('analytics') or []],
                'summaries': [{'core': s.get('core'), 'source_available': s.get('source_available'),
                               'missing_analytics': s.get('missing_analytics')} for s in d.get('summaries') or []]}
    if tool == 'get_procedures':
        if d.get('procedures') is not None:
            out = {'kind': d.get('kind'), 'count': d.get('count'),
                   'procedures': [{k: p.get(k) for k in ('trace_id', 'procedure', 'status', 'start_time_utc', 'started_at', 'completed_at',
                                                         'duration_ms', 'http_status_code', 'registration_type', 'reason')
                                   if p.get(k) is not None} for p in d['procedures'][:10]]}
            if d.get('summary'):
                out['summary'] = {k: v for k, v in d['summary'].items() if v is not None}
            return out
        return {'kind': d.get('kind'), 'summary_keys': sorted((d.get('summary') or {}).keys())}
    if tool == 'get_trace':
        return {k: d.get(k) for k in ('trace_id', 'core', 'duration_ms', 'span_count', 'has_error', 'services', 'calls_total') if k in d}
    if tool == 'get_incidents':
        return {'total': d.get('total'), 'incidents': [{'incident_id': i.get('incident_id'), 'type': i.get('type'), 'severity': i.get('severity'),
                                                        'state': i.get('state', i.get('status')),
                                                        'affected': i.get('affected_network_functions'),
                                                        'correlation': (i.get('correlation') or {}).get('type'),
                                                        'confidence': (i.get('correlation') or {}).get('confidence')}
                                                       for i in d.get('incidents') or []]}
    if tool == 'get_anomalies':
        return {'total': d.get('total'), 'status_counts': d.get('status_counts'),
                'not_normal': [{'rule_id': a.get('rule_id'), 'status': a.get('status'), 'network_function': a.get('network_function'),
                                'signal': a.get('signal'), 'observed_value': a.get('observed_value')}
                               for a in d.get('anomalies') or [] if a.get('status') != 'normal'][:15]}
    if tool == 'get_log_events':
        return {'count': d.get('count'), 'backend_truncated': d.get('backend_truncated'),
                'events': [{k: e.get(k) for k in ('category', 'severity', 'network_function', 'occurrences', 'last_seen')}
                           for e in d.get('events') or []][:15]}
    if tool == 'get_capabilities':
        a = d.get('analytics') or {}
        out = {k: a.get(k) for k in ('traces', 'metrics', 'logs', 'nwdaf', 'correlation', 'actions', 'anomaly_detection', 'anomaly_calibrated')}
        entries = (a.get('capability_matrix') or {}).get('entries') or []
        if entries:
            out['capability_matrix'] = ['%s %s: %s/%s' % (e.get('core'), e.get('id'), e.get('support'), e.get('availability'))
                                        for e in entries]
        return out
    if tool == 'get_network_functions':
        return {'network_functions': d.get('network_functions')}
    if tool == 'get_incident_evidence':
        return {'incident_id': d.get('incident_id'), 'counts': d.get('counts')}
    if tool == 'get_operational_guidance':
        item = lambda i: {k: i.get(k) for k in ('playbook_id', 'playbook_version', 'item_id', 'kind', 'priority', 'risk')}  # noqa: E731
        return {'mode': d.get('mode'), 'incident_id': d.get('incident_id'), 'incident_type': d.get('incident_type'), 'state': d.get('state'),
                'core': d.get('core'), 'network_function': d.get('network_function'), 'catalog_version': d.get('catalog_version'),
                'situations': d.get('situations'), 'open_incidents': [i.get('incident_id') for i in d.get('open_incidents') or []],
                'playbooks': [{'playbook_id': x.get('playbook_id'), 'playbook_version': x.get('playbook_version')} for x in d.get('playbooks') or []],
                'checks': [item(i) for i in (d.get('recommended_checks') or [])[:12]],
                'actions': [item(i) for i in (d.get('recommended_actions') or [])[:12]],
                'withheld': [{k: w.get(k) for k in ('playbook_id', 'item_id', 'reason')} for w in (d.get('withheld_actions') or [])[:12]],
                'automatic_execution': d.get('automatic_execution')}
    if tool in ('start_traffic_steering', 'stop_traffic_steering', 'get_steering_control'):
        init, mon, fo = d.get('initial') or {}, d.get('monitoring') or {}, d.get('failover') or {}
        return {k: d.get(k) for k in ('control_id', 'state', 'phase', 'primary_path', 'fallback_path', 'desired_path', 'replayed')} | {
            'initial': {k: init.get(k) for k in ('result', 'on_path', 'members')} if init else None,
            'members': [{k: m.get(k) for k in ('ue_ref', 'ue_ipv4', 'state', 'observed_path')} for m in d.get('members') or [] if m.get('current')],
            'trigger': mon.get('trigger'), 'rtt_p95_ms': [w.get('rtt_p95_ms') for w in mon.get('windows') or []],
            'failover': {k: fo.get(k) for k in ('result', 'on_path', 'members')} if fo else None,
            'stop': {k: (d.get('stop') or {}).get(k) for k in ('released', 'members')} if d.get('stop') else None}
    if tool == 'list_steering_controls':
        return {'controls': [{k: c.get(k) for k in ('control_id', 'state', 'phase')} for c in d.get('controls') or []]}
    if tool == 'get_steering_state':
        active = d.get('active_control') or {}
        return {'sessions': [{k: x.get(k) for k in ('ue_ref', 'ue_ipv4', 'compatible')} for x in d.get('sessions') or []],
                'paths': [{k: x.get(k) for k in ('path', 'n6_link', 'node_in_live_smf_topology')} for x in d.get('paths') or []],
                'active_control': {k: active.get(k) for k in ('control_id', 'state', 'phase', 'desired_path')} if active else None}
    if tool == 'get_steering_capabilities':
        return {k: _scalar(d.get(k)) for k in ('support', 'actions_enabled', 'max_failovers') if k in d} | (
            {'requestable_paths': d.get('requestable_paths')} if isinstance(d.get('requestable_paths'), list) else {})
    return {'keys': sorted(d.keys())[:20]} if isinstance(d, dict) else {}


# Fields of one procedure the model needs to judge its outcome and follow its trace (services/README.md, "Agent loop").
DIGEST_KEYS = ('procedure', 'status', 'http_status_code', 'trace_id', 'start_time_utc', 'duration_ms')


def add_procedure_digest(structured):
    """Adds data.agent_digest to a get_procedures result: totals by status and every procedure that is not a success,
    with its trace_id. Deterministic, derived only from the result: a long list compacted for the model can never
    hide a failure or an unknown outcome."""
    d = (structured or {}).get('data')
    procs = d.get('procedures') if isinstance(d, dict) else None
    if not isinstance(procs, list):
        return
    by_status = {}
    for p in procs:
        by_status[str(p.get('status'))] = by_status.get(str(p.get('status')), 0) + 1
    d['agent_digest'] = {'procedures_listed': len(procs), 'by_status': by_status,
                         'not_success': [{k: p.get(k) for k in DIGEST_KEYS} for p in procs if p.get('status') != 'success'][:30]}


# ---------------------------------------------------------------------------------------- grounding
def _numbers_in(value, out, params=None):
    """Numbers of the observed data into `out`; numbers of echoed request parameters into `params`."""
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        out.add(float(value))
    elif isinstance(value, str):
        # the digits of a timestamp are not observed values: '...T10:42:13Z' must not verify a claimed '42'
        for m in _NUM.finditer(_clean(value)):
            out.add(float(m.group(0).replace(',', '.')))
    elif isinstance(value, dict):
        for k, v in value.items():
            if k in _PARAM_KEYS:
                if params is not None:
                    _numbers_in(v, params, params)
                continue
            _numbers_in(v, out, params)
    elif isinstance(value, list):
        for v in value:
            _numbers_in(v, out, params)


# A numeric field named after its time unit states a duration in that unit: `retention_days: 30` is 30 days (2026-10-13:
# "a retention of 30 days" was reported unverified because only *_seconds/*_ms fields were read). Suffix, or the whole key,
# -> seconds per unit. A rate (`requests_per_second`, `samples_per_day`) is never a duration.
_FIELD_UNITS = ((('_ms', '_millis', '_milliseconds'), 0.001), (('_sec', '_second', '_seconds'), 1), (('_minute', '_minutes'), 60),
                (('_hour', '_hours'), 3600), (('_day', '_days'), 86400))
_KEY_UNITS = {'milliseconds': 0.001, 'seconds': 1, 'minutes': 60, 'hours': 3600, 'days': 86400}
_VALUE_UNITS = {'milliseconds': 0.001, 'ms': 0.001, 'seconds': 1, 's': 1, 'minutes': 60, 'min': 60, 'hours': 3600, 'h': 3600,
                'days': 86400, 'd': 86400}


def field_unit_seconds(key):
    """Seconds per unit of a numeric field named after its time unit, or None (counters, ids, rates, generic values)."""
    k = (key or '').lower()
    if '_per_' in k:
        return None
    if k in _KEY_UNITS:
        return _KEY_UNITS[k]
    for suffixes, seconds in _FIELD_UNITS:
        if k.endswith(suffixes):
            return seconds
    return None


def _durations_in(value, out, key=''):
    """Durations (seconds) stated by the tool results: window values ("15m", "24h (fisso lato NWDAF)"), time
    quantities in text, numeric fields named after their unit (`*_ms`, `*_seconds`, `*_minutes`, `*_hours`, `*_days`,
    singular or plural) and values whose unit is a time unit."""
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        seconds = field_unit_seconds(key)
        if seconds is not None:      # milliseconds divided, as before: exactly the same values for *_ms fields
            out.add(float(value) / 1000 if seconds == 0.001 else float(value) * seconds)
    elif isinstance(value, str):
        for m in re.finditer(r'(?<![\w.])([1-9]\d{0,3})([smhd])\b', value):
            out.add(float(int(m.group(1)) * _COMPACT_SPAN[m.group(2)]))
        for v, unit, _, _ in durations_in_text(value):
            out.add(v * unit)
    elif isinstance(value, dict):
        unit = str(value.get('unit') or '').lower()
        if isinstance(value.get('value'), (int, float)) and not isinstance(value.get('value'), bool) and unit in _VALUE_UNITS:
            out.add(float(value['value']) / 1000 if _VALUE_UNITS[unit] == 0.001 else float(value['value']) * _VALUE_UNITS[unit])
        for k, v in value.items():
            _durations_in(v, out, str(k))
    elif isinstance(value, list):
        for v in value:
            _durations_in(v, out, key)


def _duration_matches(value, unit, known):
    """`value` expressed in `unit` seconds equals one of the known durations (as written, or rounded)."""
    for k in known:
        c = k / unit
        if _close(value, c) or _close(value, round(c, 0)) or _close(value, round(c, 1)) or _close(value, round(c, 2)):
            return True
    return False


def _strings_in(value, out):
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _strings_in(v, out)
    elif isinstance(value, list):
        for v in value:
            _strings_in(v, out)


def _close(a, b):
    return abs(a - b) <= max(0.006, 0.006 * abs(b))


def _grounded_number(x, known):
    for k in known:
        for candidate in (k, k * 100, k / 1000, k * 1000, k / 1e9, k / 60, k / 3600, k / 1024, k / (1024 * 1024)):
            if _close(x, candidate) or _close(x, round(candidate, 0)) or _close(x, round(candidate, 1)) or _close(x, round(candidate, 2)):
                return True
    return False


def _clean(text):
    text = _ISO.sub(' ', text or '')
    text = _CLOCK.sub(' ', text)      # a time of day is a timestamp, like the ISO timestamps above: not checked
    text = _DATE.sub(' ', text)       # so is a calendar date written apart from its time ("il 2026-10-06 alle 17:37")
    text = _WORD_DATE.sub(' ', text)  # and a date written in words ("l'8 ottobre 2026")
    return re.sub(r'\b5G\b|\b3GPP\b|\bNF\d?\b', ' ', text, flags=re.I)


def claimed_numbers(text):
    return [float(m.group(0).replace(',', '.')) for m in _NUM.finditer(_clean(text))]


def _claims(text):
    """(durations [(value, unit_seconds)], other numbers [(value, preceding_text)]) claimed by `text`."""
    text = _clean(text)
    durations, spans = [], []
    for v, unit, start, end in durations_in_text(text):
        durations.append((v, unit))
        spans.append((start, end))
    numbers = []
    for m in _NUM.finditer(text):
        if not any(s <= m.start() < e for s, e in spans):
            numbers.append((float(m.group(0).replace(',', '.')), text[max(0, m.start() - 16):m.start()]))
    return durations, numbers


# A bare number equal to the scope window (e.g. "finestra 15" for window=15m) is the window, not a network value,
# only when the text presents it as the window.
_WINDOW_WORDS = re.compile(r"(finestr[ae]|window|ultim[ie]|last|periodo|period)\W{0,12}(di\s+|of\s+)?$", re.I)


def grounding(final_texts, tool_payloads, context_texts, windows=(), payload_ids=None):
    """final_texts: answer + fact statements. tool_payloads: successful structured results (payload_ids: the
    tool_call_id of each, same order). context_texts: question and scope (numbers the user gave are not claims
    about the network). windows: the scope window and the windows the executed tool calls used ("15m", "7d").

    Every claim gets an origin (services/README.md, "Grounding, confidence and limitations"): 'tool' (the value is in a tool
    result; tool_call_ids say which), 'derived' (a documented deterministic conversion of a tool value: ratio to
    percent, ms to s, bytes to KiB/MiB, rounding), 'scope' (the request window, written as a duration or as the
    bare window number next to a window word), 'question' (stated by the user), 'request_parameter' (an echoed
    parameter presented as such, e.g. "limite di 20") or 'unverified'."""
    ids = list(payload_ids) if payload_ids is not None else [None] * len(tool_payloads)
    known, params, strings, durations = set(), set(), [], set()
    known_by, blob_by = [], []
    for cid, p in zip(ids, tool_payloads):
        mine, mine_strings = set(), []
        _numbers_in(p, mine, params)
        _strings_in(p, mine_strings)
        known |= mine
        strings += mine_strings
        _durations_in(p, durations)
        known_by.append((cid, mine))
        blob_by.append((cid, '\n'.join(mine_strings).lower()))
    allowed = set()
    scope_durations = set()
    for t in context_texts:
        allowed.update(claimed_numbers(t))
        scope_durations.update(v * unit for v, unit, _, _ in durations_in_text(t))
        scope_durations.update(word_durations(t))
    window_numbers = set()
    for w in windows:
        if window_seconds(w):
            scope_durations.add(float(window_seconds(w)))
            window_numbers.add(float(_WINDOW_VALUE.match(w.strip()).group(1)))
    blob = '\n'.join(strings).lower()
    checked, unverified = 0, []
    ids_unverified, nf_unverified = [], []
    claims = []

    def note(value, kind, origin, cids=()):
        if len(claims) < 40:
            claims.append({'value': value, 'kind': kind, 'origin': origin, 'tool_call_ids': sorted(c for c in cids if c)})

    for text in final_texts:
        claimed_durations, numbers = _claims(text)
        for v, unit in claimed_durations:
            checked += 1
            if _duration_matches(v, unit, scope_durations):
                note(v, 'duration', 'scope')
                continue
            if _duration_matches(v, unit, durations) or (unit == 1 and _grounded_number(v, known)):
                note(v, 'duration', 'tool', [cid for cid, k in known_by if _grounded_number(v, k) or _duration_matches(v, unit, k)])
                continue
            unverified.append(v)
            note(v, 'duration', 'unverified')
        for x, before in numbers:
            checked += 1
            if x in allowed:
                note(x, 'number', 'question')
                continue
            exact = [cid for cid, k in known_by if any(_close(x, n) for n in k)]
            if exact and (not (0 <= x <= 2 and float(x).is_integer()) or x in known):
                note(x, 'number', 'tool', exact)
                continue
            if _grounded_number(x, known) and not (0 <= x <= 2 and float(x).is_integer() and x not in known and not exact):
                note(x, 'number', 'derived', [cid for cid, k in known_by if _grounded_number(x, k)])
                continue
            if x in params and _LIMIT_WORDS.search(before):
                note(x, 'number', 'request_parameter')
                continue      # "limite di 20" names the request parameter, it is not a count of observed items
            if x in window_numbers and _WINDOW_WORDS.search(before):
                note(x, 'number', 'scope')
                continue      # "finestra 15" for window=15m: the scope window, not a network value
            if _grounded_number(x, known):
                note(x, 'number', 'derived', [cid for cid, k in known_by if _grounded_number(x, k)])
                continue
            unverified.append(x)
            note(x, 'number', 'unverified')
        for tid in _HEX_ID.findall((text or '').lower()):
            if tid not in blob and any(tid in (c or '').lower() for c in context_texts):
                note(tid, 'identifier', 'question')      # the user named it ("Spiegami l'incidente <id>")
            elif tid not in blob:
                ids_unverified.append(tid)
                note(tid, 'identifier', 'unverified')
            else:
                note(tid, 'identifier', 'tool', [cid for cid, b in blob_by if tid in b])
        for nf in _NF.findall(text or ''):
            if nf.lower() not in blob and not any(nf.lower() in c.lower() for c in context_texts):
                nf_unverified.append(nf.lower())
    origins = {}
    for c in claims:
        origins[c['origin']] = origins.get(c['origin'], 0) + 1
    return {'checked_numbers': checked, 'unverified_numbers': sorted(set(unverified))[:20],
            'unverified_identifiers': sorted(set(ids_unverified)), 'unverified_network_functions': sorted(set(nf_unverified)),
            'ok': not unverified and not ids_unverified and not nf_unverified, 'claims': claims, 'origins': origins}


def compact_json(value, limit):
    text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return text if len(text) <= limit else text[:limit]
