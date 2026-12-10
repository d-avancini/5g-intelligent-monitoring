"""Deterministic reading of a traffic-steering request (steering/README.md, "API and tools").

The model interprets the user's request and calls the typed tools start_traffic_steering / stop_traffic_steering; before
the agent's code issues the authorisation of the request (grant.py) the arguments of that call are checked here against
the user's own text: every parameter must be stated in the question, not invented or completed by the model.

  * the request must express the intent (route/steer ... for a start, stop/cancel/end ... steering for a stop);
  * scope: "slice 1" (or slice-1, slice one, the first slice, SD 010203) -> the catalogued alias slice-1, and the core is
    free5GC (OAI: unsupported);
  * server: an IPv4 address written in the question;
  * primary / fallback: DNAI names written in the question; the fallback is the one named in the switch clause ("switch
    to", "fail over to", "fall back to", "evaluate switching to" ...), the primary the other one; the two differ;
  * threshold: a number of milliseconds written in the question, in a latency clause.

Any normal English phrasing that states these values is accepted; a request that omits one of them is not completed by
the model: the check fails and the answer asks for the missing value. Nothing here calls anything.
"""
import re

IPV4 = re.compile(r'(?<![\d.])((?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3})(?![\d.])')
PATH = re.compile(r'\b(edge[- ]?(\d{1,2})|central)\b', re.I)
MS = re.compile(r'(?<![\w.])(\d{1,4}(?:\.\d{1,3})?)\s*(?:ms|msec|millisecond|milliseconds)\b', re.I)
SLICE = re.compile(r'\b(?:slice[\s-]*(1|one)\b|(first) slice\b|sd\s*[:=]?\s*(010203)\b)', re.I)
OTHER_SLICE = re.compile(r'\bslice[\s-]*([02-9]|\d{2,}|two|three)\b|\bsd\s*[:=]?\s*(?!010203)[0-9a-f]{6}\b', re.I)
OAI = re.compile(r'\boai\b|open\s*air\s*interface', re.I)

START_VERB = re.compile(r'\b(route|routing|reroute|steer\w*|send|direct|forward|move|serve|carry)\b', re.I)
# a stop names the steering within a few words of the verb ("Stop the traffic steering for slice 1", "cancel control ctl_...")
_STOP_WORDS = r'(stop|cancel|end(?!\s+of\b)|terminate|disable|deactivate|remove|release|turn\s+off|switch\s+off|halt)'
_STEERING_NOUN = r'(steering|traffic\s+influence|control|routing|ctl_[0-9a-f]{16})'
STOP_VERB_ANY = re.compile(r'\b' + _STOP_WORDS + r'\b', re.I)
STOP_REQUEST = re.compile(r'\b' + _STOP_WORDS + r'\W+(?:[\w-]+\W+){0,4}?' + _STEERING_NOUN + r'\b', re.I)
# words that open the clause of the automatic switch: the DNAI named right after them is the fallback
SWITCH_CUE = re.compile(r'(switch\w*|fail\s*over|failover|fall\s*back|fallback|move\w*|migrat\w*|otherwise|instead|alternative|'
                        r'backup|change\w*)\W+(?:\w+\W+){0,4}$', re.I)
LATENCY = re.compile(r'\b(latency|rtt|round[- ]trip|delay)\b', re.I)
CONTROL_ID = re.compile(r'\bctl_[0-9a-f]{16}\b')


def norm_path(text):
    m = PATH.fullmatch(text.strip()) if text else None
    if not m:
        return None
    return 'central' if m.group(1).lower() == 'central' else 'edge-%d' % int(m.group(2))


def scope_alias(question):
    """'slice-1' when the question names slice 1, None when it names no slice, 'other' when it names another slice."""
    q = question or ''
    if OTHER_SLICE.search(q):
        return 'other'
    return 'slice-1' if SLICE.search(q) else None


def paths(question):
    """[(normalised path, is_switch_target)] in order of appearance (each path once, first mention wins)."""
    out, seen = [], set()
    for m in PATH.finditer(question or ''):
        p = norm_path(m.group(0))
        if p in seen:
            continue
        seen.add(p)
        before = question[max(0, m.start() - 60):m.start()]
        before = re.split(r'[.;!?]', before)[-1]          # within the same sentence
        out.append((p, bool(SWITCH_CUE.search(before + ' '))))
    return out


def intent(question):
    """'start' | 'stop' | None. A stop names the steering; a start names a route verb and a DNAI path."""
    q = question or ''
    if STOP_REQUEST.search(q):
        return 'stop'
    if START_VERB.search(q) and PATH.search(q):
        return 'start'
    return None


def parse_start(question):
    """The parameters a start request states, each None when the text does not state it unambiguously."""
    q = question or ''
    ips = list(dict.fromkeys(IPV4.findall(q)))
    ps = paths(q)
    switch = [p for p, sw in ps if sw]
    plain = [p for p, sw in ps if not sw]
    primary = plain[0] if len(plain) == 1 else (None if plain else None)
    fallback = switch[0] if len(switch) == 1 else None
    if primary is None and fallback is None and len(ps) == 2:
        primary, fallback = ps[0][0], ps[1][0]          # no cue at all: order of the request
    ms = [float(x) for x in MS.findall(q)] if LATENCY.search(q) else []
    ms = list(dict.fromkeys(ms))
    return {'core': None if OAI.search(q) else 'free5gc', 'scope': scope_alias(q), 'server_ipv4': ips[0] if len(ips) == 1 else None,
            'primary_path': primary, 'fallback_path': fallback, 'latency_threshold_ms': ms[0] if len(ms) == 1 else None}


START_FIELDS = ('core', 'scope', 'server_ipv4', 'primary_path', 'fallback_path', 'latency_threshold_ms')
MISSING_TEXT = {'core': 'traffic steering exists only for the free5GC core', 'scope': 'the slice (slice 1)',
                'server_ipv4': 'the IPv4 address of the application server', 'primary_path': 'the DNAI to route through',
                'fallback_path': 'the DNAI to switch to', 'latency_threshold_ms': 'the latency threshold in milliseconds'}


def check_start(question, args):
    """(params, None) when every argument of the model's start call is exactly what the request states; (None, problem)
    otherwise, problem = {'code', 'fields', 'message'}."""
    if intent(question) != 'start':
        return None, {'code': 'not_requested', 'fields': [], 'message': 'the user did not request to start a traffic steering'}
    stated = parse_start(question)
    if stated['scope'] == 'other':
        return None, {'code': 'scope_not_supported', 'fields': ['scope'],
                      'message': 'only slice 1 (SST 1, SD 010203) is steerable'}
    missing = [f for f in START_FIELDS if stated[f] is None]
    if missing:
        return None, {'code': 'request_incomplete', 'fields': missing,
                      'message': 'the request does not state: ' + '; '.join(MISSING_TEXT[f] for f in missing)}
    a = dict(args or {})
    a.setdefault('core', 'free5gc')
    a.setdefault('scope', 'slice-1')
    differ = []
    for f in START_FIELDS:
        if f == 'latency_threshold_ms':
            try:
                same = abs(float(a.get(f)) - stated[f]) < 1e-9
            except (TypeError, ValueError):
                same = False
        elif f in ('primary_path', 'fallback_path'):
            same = norm_path(str(a.get(f) or '')) == stated[f] and a.get(f) == stated[f]
        else:
            same = a.get(f) == stated[f]
        if not same:
            differ.append(f)
    if stated['primary_path'] == stated['fallback_path']:
        differ.append('fallback_path')
    if differ:
        return None, {'code': 'arguments_not_in_request', 'fields': differ,
                      'message': 'these arguments differ from what the user stated: ' + ', '.join(differ)}
    return {f: stated[f] for f in START_FIELDS}, None


def check_stop(question, args):
    """(params, None) when the model's stop call targets what the request names; (None, problem) otherwise."""
    if intent(question) != 'stop':
        return None, {'code': 'not_requested', 'fields': [], 'message': 'the user did not request to stop a traffic steering'}
    q = question or ''
    a = dict(args or {})
    scope = scope_alias(q)
    ids = set(CONTROL_ID.findall(q))
    if scope == 'other':
        return None, {'code': 'scope_not_supported', 'fields': ['scope'], 'message': 'only slice 1 (SST 1, SD 010203) is steerable'}
    if scope is None and not ids:
        return None, {'code': 'request_incomplete', 'fields': ['scope'], 'message': 'the request does not state: the slice (slice 1)'}
    if OAI.search(q) or a.get('core', 'free5gc') != 'free5gc':
        return None, {'code': 'arguments_not_in_request', 'fields': ['core'], 'message': 'traffic steering exists only for free5GC'}
    if a.get('scope', 'slice-1') != 'slice-1':
        return None, {'code': 'arguments_not_in_request', 'fields': ['scope'], 'message': 'the scope differs from the request'}
    cid = a.get('control_id')
    if cid is not None and cid not in ids:
        return None, {'code': 'arguments_not_in_request', 'fields': ['control_id'],
                      'message': 'the control_id is not the one the user named'}
    return {'core': 'free5gc', 'scope': 'slice-1', 'control_id': cid}, None
