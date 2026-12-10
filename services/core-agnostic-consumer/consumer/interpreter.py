"""Deterministic interpretation of one observation: a fixed, ordered table of rules over contract fields only.

Every rule registered for an observation type is evaluated for every observation of that type, in the same
order, whatever the core: `rules_evaluated` is therefore identical for the same command on any core, and only
`findings` depend on the data. Rules branch on contract enumerations (availability, status, reason codes),
never on the core, an NF name, a metric or a backend. No text comes from a model: every sentence is a template
filled with contract values (log example text, which is untrusted, is never repeated).
"""
from dataclasses import asdict, dataclass

from .models import OBSERVED

SOURCE_LABELS = {'prometheus': 'Prometheus', 'loki': 'Loki', 'tempo': 'Tempo', 'analytics-service': 'the analytics service',
                 'incident-store': 'the incident store', 'nf-telemetry': 'the NF telemetry endpoint'}
OUTCOMES = ('ok', 'partial_response', 'unsupported_capability', 'source_unavailable')
_OUTCOME_OF_STATUS = {'complete': 'ok', 'partial': 'partial_response', 'unsupported': 'unsupported_capability',
                      'unavailable': 'source_unavailable'}
DEGRADATION_CODES = ('RESTARTS_ABOVE_THRESHOLD', 'SBI_ERROR_RATIO_WARNING', 'SBI_ERROR_RATIO_CRITICAL')
MAX_LISTED = 5


@dataclass(frozen=True)
class Finding:
    rule: str
    level: str          # info | notice | warning
    message: str


RULES = []              # [(rule id, observation types, function)], evaluated in this order


def rule(rule_id, *types):
    def register(fn):
        RULES.append((rule_id, types, fn))
        return fn
    return register


def outcome_of(obs):
    return _OUTCOME_OF_STATUS[obs.status]


def interpret(obs, select=None):
    """{'outcome', 'rules_evaluated', 'findings'} for one Observation.

    `select` is an optional, core-agnostic display filter over procedure items ({'trace_id': hex} or
    {'outcome': success|failure|unknown}); it only narrows which per-item rows the item-level procedure
    rules list, never which rules run (`rules_evaluated` is identical for a command on either core)."""
    evaluated, findings = [], []
    for rule_id, types, fn in RULES:
        if '*' in types or obs.observation_type in types:
            evaluated.append(rule_id)
            findings.extend(Finding(rule_id, level, message) for level, message in _call(fn, obs, select))
    return {'outcome': outcome_of(obs), 'rules_evaluated': evaluated, 'findings': [asdict(f) for f in findings]}


def _call(fn, obs, select):
    try:
        return fn(obs, select)
    except TypeError:
        return fn(obs)


def selected_items(obs, select):
    """Procedure items kept by the display filter (all of them when there is no filter)."""
    items = obs.data.get('items') or []
    if not select:
        return items
    if 'trace_id' in select:
        return [p for p in items if p.get('trace_id') == select['trace_id']]
    if 'outcome' in select:
        return [p for p in items if p['outcome']['status'] == select['outcome']]
    return items


# ------------------------------------------------------------------------------------------------ formatting
def num(value):
    return '{:g}'.format(value)


def label(source):
    return SOURCE_LABELS.get(source, source)


def subject(obs):
    return obs.subject_name.upper() if obs.subject_kind == 'network_function' else obs.subject_name


def _why(signal):
    r = signal.get('reason')
    return '%s: %s' % (r['code'], r['message']) if r else 'no reason given'


def _first_reason(value):
    """First reason object found in the data (depth-first, key order): explains an unsupported subject."""
    if isinstance(value, dict):
        if set(value) == {'code', 'message'}:
            return value
        for v in value.values():
            found = _first_reason(v)
            if found:
                return found
    elif isinstance(value, list):
        for v in value:
            found = _first_reason(v)
            if found:
                return found
    return None


def _count(items, key):
    out = {}
    for it in items:
        out[key(it)] = out.get(key(it), 0) + 1
    return out


def _counts_text(counts, order):
    return ', '.join('%s %d' % (k, counts.get(k, 0)) for k in order)


# ------------------------------------------------------------------------------------------------ envelope
@rule('E-UNSUPPORTED', '*')
def _unsupported(obs):
    if obs.status != 'unsupported':
        return []
    r = _first_reason(obs.data)
    return [('notice', 'The %s observation of %s is not supported on this core (%s). No conclusion is inferred from the '
             'missing data.' % (obs.observation_type, subject(obs), r['message'] if r else 'no source'))]


@rule('E-SOURCES', '*')
def _sources(obs):
    out = []
    for s in obs.unavailable_sources:
        if s == 'nf-telemetry':
            continue                         # explained by the NF health rules
        if obs.status == 'unavailable':
            out.append(('warning', '%s is unavailable, so this observation cannot be produced now. This is a loss of the data '
                                   'source, not evidence of a network fault.' % label(s).capitalize()))
        else:
            out.append(('warning', '%s is unavailable: the observations that depend on it are missing from this answer. '
                                   'Other available observations remain usable.' % label(s).capitalize()))
    return out


@rule('E-PARTIAL', '*')
def _partial(obs):
    return [('notice', 'The answer is partial: usable but incomplete (see the unavailable sources and limitations).')] if obs.partial else []


# ------------------------------------------------------------------------------------------------ NF health
@rule('H-VERDICT', 'nf_health')
def _verdict(obs):
    d = obs.data
    if obs.status == 'unsupported':
        return []
    nf = d['network_function'].upper()
    basis = ', '.join(d['assessment_basis']) or 'no observed signal'
    if d['overall_status'] == 'unknown':
        return [('warning', 'The status of the %s is unknown: the evidence is insufficient (observed: %s). Unknown is neither '
                            'up nor down.' % (nf, basis))]
    level = 'info' if d['overall_status'] == 'up' else 'warning'
    return [(level, 'The %s is %s (assessed from: %s).' % (nf, d['overall_status'], basis))]


@rule('H-PLATFORM', 'nf_health')
def _platform(obs):
    d = obs.data
    p, t, nf = d['platform_state'], d['telemetry_state'], d['network_function'].upper()
    if obs.status == 'unsupported':
        return []
    if p['state'] == 'ready' and t['availability'] == 'unavailable':
        return [('warning', 'The %s is reported as ready by the platform, but the telemetry required for the assessment is '
                            'unavailable.' % nf)]
    if p['availability'] == 'unsupported':
        return [('notice', 'Platform readiness is not supported for this core; no conclusion is inferred from the missing value.')]
    if p['availability'] == 'unavailable':
        return [('warning', 'Platform readiness of the %s cannot be read now (%s); this is not evidence of an NF fault.' % (nf, _why(p)))]
    if p['availability'] == 'insufficient_evidence':
        return [('notice', 'No platform readiness sample exists for the %s (%s); nothing is inferred from its absence.' % (nf, _why(p)))]
    if p['state'] == 'not_ready':
        return [('warning', 'The platform reports the %s as not ready.' % nf)]
    return [('info', 'The platform reports the %s as ready.' % nf)]


@rule('H-TELEMETRY', 'nf_health')
def _telemetry(obs):
    d = obs.data
    t, nf = d['telemetry_state'], d['network_function'].upper()
    templates = {
        'available': ('info', 'The native telemetry of the {nf} is available and fresh.'),
        'stale': ('warning', 'The native telemetry of the {nf} is stale: the newest sample is older than its freshness bound.'),
        'unavailable': ('warning', 'The native telemetry of the {nf} is unavailable ({why}).'),
        'insufficient_evidence': ('notice', 'No native telemetry sample exists for the {nf} in the window: insufficient evidence, '
                                            'not a failure.'),
        'unsupported': ('notice', 'Native telemetry is not supported for the {nf} on this core; the status relies on platform '
                                  'readiness and the other available signals, and nothing is inferred from the missing telemetry.'),
        'not_applicable': ('info', 'Native telemetry does not apply to the {nf}.'),
    }
    if obs.status == 'unsupported':
        return []
    level, text = templates[t['availability']]
    return [(level, text.format(nf=nf, why=_why(t)))]


@rule('H-DEGRADATION', 'nf_health')
def _degradation(obs):
    return [('warning', 'Degradation signal %s: %s.' % (r['code'], r['message'])) for r in obs.data['reasons']
            if r['code'] in DEGRADATION_CODES]


# ------------------------------------------------------------------------------------------------ KPIs
_KPI_TEXT = {
    'stale': ('warning', '{name} is stale ({why}); its value is not used as current.'),
    'insufficient_evidence': ('notice', '{name} has no usable sample ({why}); no value is reported, never 0.'),
    'unavailable': ('warning', '{name} is temporarily unavailable ({why}); this is neither a measured 0 nor an NF fault.'),
    'unsupported': ('notice', '{name} is not supported on this core ({why}); no value is reported, never 0.'),
    'not_applicable': ('info', '{name} does not apply here ({why}).'),
}


@rule('K-SIGNALS', 'nf_health', 'nf_kpis')
def _kpis(obs):
    if obs.status == 'unsupported':
        return []
    out = []
    for k in obs.data['kpis']:
        if k['availability'] == 'available':
            out.append(('info' if k['status'] in ('normal', 'unknown') else 'warning',
                        '%s = %s %s over %s (status %s, origin %s, freshness %s).' % (
                            k['name'], num(k['value']), k['unit'], k['window'], k['status'], k['origin'], k['freshness']['state'])))
        else:
            level, text = _KPI_TEXT[k['availability']]
            out.append((level, text.format(name=k['name'], why=_why(k))))
    return out


# ------------------------------------------------------------------------------------------------ capabilities
@rule('C-SUMMARY', 'capabilities')
def _cap_summary(obs):
    entries = obs.data['entries']
    support = _count(entries, lambda e: e['support'])
    avail = _count(entries, lambda e: e['availability'])
    return [('info', '%d capabilities declared for this core: %s; availability now: %s.' % (
        len(entries), _counts_text(support, ('supported', 'partial', 'unsupported')),
        _counts_text(avail, ('available', 'insufficient_evidence', 'unavailable', 'unsupported'))))]


@rule('C-UNSUPPORTED', 'capabilities')
def _cap_unsupported(obs):
    return [('notice', '%s is not supported on this core: %s.' % (e['id'], e['support_reason'].rstrip('.')))
            for e in obs.data['entries'] if e['support'] == 'unsupported']


@rule('C-PARTIAL', 'capabilities')
def _cap_partial(obs):
    return [('notice', '%s is partially supported: %s.' % (e['id'], e['support_reason'].rstrip('.')))
            for e in obs.data['entries'] if e['support'] == 'partial']


@rule('C-AVAILABILITY', 'capabilities')
def _cap_availability(obs):
    texts = {'unavailable': ('warning', '%s is supported but temporarily unavailable (%s).'),
             'insufficient_evidence': ('notice', '%s is supported but has no current sample (%s).')}
    return [(texts[e['availability']][0], texts[e['availability']][1] % (e['id'], _why(e)))
            for e in obs.data['entries'] if e['availability'] in texts]


@rule('C-PER-NF', 'capabilities')
def _cap_per_nf(obs):
    out = []
    for nf in obs.data['per_network_function']:
        missing = [c['id'] for c in nf['capabilities'] if c['support'] == 'unsupported']
        out.append(('info', '%s: %d NF capabilities apply, unsupported: %s.' % (
            nf['network_function'].upper(), sum(1 for c in nf['capabilities'] if c['support'] != 'not_applicable'),
            ', '.join(missing) or 'none')))
    return out


# ------------------------------------------------------------------------------------------------ log events
@rule('L-SOURCE', 'log_events')
def _log_source(obs):
    s = obs.data['log_source']
    if s['availability'] == 'unavailable':
        return [('warning', 'Log data cannot be queried because %s is unavailable. Other available observations remain usable.'
                 % label(s['source']))]
    return []


@rule('L-EVENTS', 'log_events')
def _log_events(obs):
    d = obs.data
    if d['events'] is None:
        return []
    scope = ' of the %s' % d['network_function'].upper() if d['network_function'] else ''
    if not d['events']:
        return [('info', 'No log events%s in the last %s (%s answered: this is a real absence of events).' % (
            scope, obs.window, label(d['log_source']['source']).capitalize()))]
    sev = _count(d['events'], lambda e: e['severity'])
    cat = sorted(_count(d['events'], lambda e: e['category']).items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_LISTED]
    return [('info', '%d log event group(s), %d line(s)%s in the last %s; groups by severity: %s; by category: %s.' % (
        d['group_count'], d['occurrence_total'], scope, obs.window, _counts_text(sev, ('critical', 'error', 'warning', 'info', 'unknown')),
        ', '.join('%s %d' % kv for kv in cat)))]


@rule('L-ERRORS', 'log_events')
def _log_errors(obs):
    events = [e for e in obs.data['events'] or [] if e['severity'] in ('error', 'critical')]
    events.sort(key=lambda e: (-e['occurrences'], e['last_seen'], e['fingerprint']))
    return [('warning', '%s %s on %s, %d line(s), last seen %s (fingerprint %s).' % (
        e['severity'], e['category'], (e['network_function'] or 'an unlabelled stream').upper(), e['occurrences'], e['last_seen'],
        e['fingerprint'])) for e in events[:MAX_LISTED]]


@rule('L-TRUNCATED', 'log_events')
def _log_truncated(obs):
    return [('notice', 'The log result is truncated: older lines in the window were not read.')] if obs.data['truncated'] else []


# ------------------------------------------------------------------------------------------------ procedures
@rule('P-SOURCE', 'procedures')
def _proc_source(obs):
    s = obs.data['procedure_source']
    if s['availability'] == 'unavailable':
        return [('warning', '%s data cannot be read because %s is unavailable. Other available observations remain usable.'
                 % (obs.data['procedure'], label(s['source'])))]
    return []


@rule('P-SUMMARY', 'procedures')
def _proc_summary(obs):
    d = obs.data
    if d['items'] is None:
        return []
    if not d['items']:
        return [('info', 'No %s procedure observed in the last %s.' % (d['procedure'], obs.window))]
    outcome = _count(d['items'], lambda p: p['outcome']['status'])
    complete = _count(d['items'], lambda p: p['evidence_completeness'])
    return [('info', '%d %s procedure(s) in the last %s: procedure outcome %s; evidence %s.' % (
        d['count'], d['procedure'], obs.window, _counts_text(outcome, ('success', 'failure', 'unknown')),
        _counts_text(complete, ('complete', 'incomplete'))))]


@rule('P-EXCHANGE', 'procedures')
def _proc_exchange(obs):
    items = [p for p in obs.data['items'] or [] if p['exchange']['availability'] == 'available']
    if not items:
        return []
    exchange = _count(items, lambda p: p['exchange']['outcome'])
    client_only = sum(1 for p in items if p['exchange']['status_source'] == 'client_span')
    return [('info', 'SBI exchanges observed: %s. The procedure outcome follows only the HTTP status really observed on the '
                     'exchange (2xx success, 4xx/5xx failure, no code unknown); the completeness of the distributed evidence '
                     '(server span present or absent) is reported separately, and %d exchange(s) were observed on the client '
                     'span only.' % (_counts_text(exchange, ('success', 'failure', 'unknown')), client_only))]


@rule('P-FAILURES', 'procedures')
def _proc_failures(obs, select=None):
    items = sorted((p for p in selected_items(obs, select) if p['outcome']['status'] == 'failure'),
                   key=lambda p: p['started_at'], reverse=True)
    return [('warning', 'Failure started at %s (HTTP %s, %s): %s.' % (
        p['started_at'], p['exchange']['http_status_code'], p['exchange']['status_source'],
        p['outcome']['reason']['message'].rstrip('.'))) for p in items[:MAX_LISTED]]


@rule('P-INCOMPLETE', 'procedures')
def _proc_incomplete(obs):
    items = obs.data['items'] or []
    n = sum(1 for p in items if p['evidence_completeness'] == 'incomplete')
    if not n:
        return []
    unknown = sum(1 for p in items if p['evidence_completeness'] == 'incomplete' and p['outcome']['status'] == 'unknown')
    return [('notice', '%d item(s) have incomplete evidence (server span absent): their outcome still follows any HTTP code '
                       'observed on the client span, and is unknown only when no code was observed (%d of them).' % (n, unknown))]


@rule('P-ITEMS', 'procedures')
def _proc_items(obs, select=None):
    """One compact, screenshot-ready line per selected procedure, from contract fields only."""
    out = []
    for p in sorted(selected_items(obs, select), key=lambda p: p['started_at'], reverse=True)[:MAX_LISTED]:
        ex = p['exchange']
        code = 'null' if ex['http_status_code'] is None else ex['http_status_code']
        out.append(('info', 'core=%s procedure=%s outcome=%s %s %s http_status_code=%s status_source=%s completeness=%s '
                            'trace_id=%s started_at=%s' % (
                                obs.core, p['procedure'], p['outcome']['status'], ex['http_method'] or '-',
                                ex['http_route'] or '-', code, ex['status_source'], p['evidence_completeness'],
                                p['trace_id'], p['started_at'])))
    return out


@rule('P-NEWEST', 'procedures')
def _proc_newest(obs, select=None):
    items = sorted(selected_items(obs, select), key=lambda p: p['started_at'], reverse=True)
    if not items:
        return []
    p = items[0]
    ex = p['exchange']
    exchange = ('; exchange %s->%s HTTP %s (%s, %s)' % ((ex['client'] or '?').upper(), (ex['server'] or 'unobserved').upper(),
                                                        ex['http_status_code'], ex['outcome'], ex['status_source'])
                if ex['availability'] == 'available' else '')
    return [('info', 'Newest: started %s, procedure outcome %s (%s), evidence %s%s.' % (
        p['started_at'], p['outcome']['status'], p['outcome']['reason']['code'], p['evidence_completeness'], exchange))]


@rule('P-LIMIT', 'procedures')
def _proc_limit(obs):
    return [('notice', 'The result reached the limit of %d item(s); older procedures were not listed.' % obs.data['limit'])] \
        if obs.data['limit_reached'] else []


# ------------------------------------------------------------------------------------------------ last: limitations
@rule('E-LIMITATIONS', '*')
def _limitations(obs):
    return [('info', 'Limitation %s: %s.' % (code, message.rstrip('.'))) for code, message in obs.limitations]
