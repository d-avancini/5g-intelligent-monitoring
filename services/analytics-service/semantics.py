"""Conservative classification of service calls into 5G procedures, per core.

The two cores implement the same 3GPP SBI APIs, so the exact routes coincide today; the service names
(`free5gc-*` / `oai-*`) and the way each core reports the route differ. The rules are therefore kept
per core and were checked against the routes actually observed in the traces of each core
(observability/README.md)."""
import re

CORES = ('free5gc', 'oai')
PDU_ROUTE = '/nsmf-pdusession/v1/sm-contexts'
AUTH_ROUTE = '/nausf-auth/v1/ue-authentications'


def rules_for(core):
    """{procedure: rule} of one core. Service names carry the core as prefix."""
    if core not in CORES:
        raise ValueError('unknown core %r' % (core,))
    return {'PDU_SESSION_ESTABLISHMENT': {'from': core + '-amf', 'to': core + '-smf', 'method': 'POST', 'route': PDU_ROUTE},
            'AUTHENTICATION': {'from': core + '-amf', 'to': core + '-ausf', 'method': 'POST', 'route': AUTH_ROUTE}}


# historical names (free5GC), kept for compatibility with existing callers/tests
PDU_ESTABLISHMENT = rules_for('free5gc')['PDU_SESSION_ESTABLISHMENT']
AUTHENTICATION = rules_for('free5gc')['AUTHENTICATION']


def core_of_service(service):
    prefix = (service or '').split('-', 1)[0]
    return prefix if prefix in CORES else None


def outcome_of(status_code):
    if status_code is None:
        return 'unknown'
    if 200 <= status_code < 300:
        return 'success'
    if 400 <= status_code < 600:
        return 'failure'
    return 'unknown'


def _matches(call, rule):
    # exact route match: ".../sm-contexts/:smContextRef/modify" is NOT an establishment
    return all(call.get(k) == v for k, v in rule.items())


def _inferred_peer(call):
    """Best-effort destination hint for a client-only call: prefer the client span's own net.peer.name
    attribute (present on every real trace observed in this lab); fall back to the URL's host component
    when that attribute is absent, rather than treating "no peer info at all" as a free pass."""
    peer = call.get('net_peer_name')
    if peer:
        return peer.lower()
    url = call.get('url') or ''
    m = re.match(r'^[a-z]+://([^/:]+)', url)
    return m.group(1).lower() if m else ''


def _is_ip_literal(host):
    """True when the destination hint is a bare IP address rather than a hostname. OAI NFs resolve each
    other through NRF discovery and connect to the peer's ipv4Addresses, so a client-only span's
    net.peer.name is the SMF/AUSF POD IP (e.g. 10.240.0.145), never the NF name -- unlike free5GC, which
    reaches the SMF through its Service DNS name. An IP peer therefore cannot be matched against the NF
    name and must be accepted on the strength of the exact (NF-specific) SBI route instead."""
    return bool(re.match(r'^\d{1,3}(?:\.\d{1,3}){3}$', host)) or (':' in host and all(c in '0123456789abcdef:.' for c in host))


def _matches_incomplete(call, rule):
    """A call whose server side was never observed (`to` is None,
    no server span at all) can still be recognised as an ATTEMPTED procedure if everything the CLIENT
    itself observed matches: same `from`, method and exact route, and the client's own view of the
    destination (net.peer.name, or the request URL's host as a fallback) is consistent with the rule's
    expected target NF -- guards against a stray POST to an unrelated destination that happens to reuse
    the same route text. A call with NO destination hint at all (neither attribute present) is NOT
    matched: an unverifiable destination is never silently accepted. This never claims the server was
    actually reached: `to` is left exactly as traces.py produced it (None), never substituted with the
    rule's expected value -- see procedures_in_trace()'s separate `inferred_to` field for that."""
    if call.get('to') is not None or call.get('server_observed', True):
        return False
    if call.get('from') != rule['from'] or call.get('method') != rule['method'] or call.get('route') != rule['route']:
        return False
    peer = _inferred_peer(call)
    if not peer:
        return False
    expected_nf = rule['to'].rsplit('-', 1)[-1]   # e.g. 'free5gc-smf' -> 'smf'
    # A NAMED destination must still carry the expected NF (guards a stray POST to an unrelated host that
    # reuses the route text). A bare IP destination cannot be checked against the NF name, so it is accepted
    # on the strength of the exact, NF-specific SBI route already matched above (OAI reaches the SMF by pod
    # IP via NRF discovery, so its client-only attempts would otherwise never be recognised).
    return (expected_nf in peer) or _is_ip_literal(peer)


def classify_call(call):
    """Procedure of a call, whichever core it belongs to (the service names decide; cores are never mixed).
    Recognises both a fully-observed call (server span present) and an incomplete one (client-only)
    -- the latter is never treated as a confirmed success/failure, see outcome_of()/procedures_in_trace()."""
    for core in CORES:
        for procedure, rule in rules_for(core).items():
            if _matches(call, rule) or _matches_incomplete(call, rule):
                return procedure
    return None


def procedures_in_trace(trace, procedure, core=None):
    """All classified calls of `procedure` in a normalised trace, each with its outcome.
    With `core` only calls of that core count, so a stray trace of the other core is never reported."""
    out = []
    for call in trace['calls']:
        if classify_call(call) != procedure:
            continue
        rule = rules_for(core)[procedure] if core is not None else None
        if rule is not None and not (_matches(call, rule) or _matches_incomplete(call, rule)):
            continue
        incomplete = call.get('to') is None and not call.get('server_observed', True)
        observed_core = core_of_service(call['from']) if incomplete else core_of_service(call['to'])
        inferred_to = (call.get('net_peer_name') or (rule['to'] if rule is not None else None)) if incomplete else None
        out.append({
            'trace_id': trace['trace_id'], 'procedure': procedure, 'status': outcome_of(call['status_code']),
            'core': observed_core,
            'from': call['from'], 'to': call['to'], 'http_method': call['method'], 'http_route': call['route'],
            'http_status_code': call['status_code'], 'start_ns': call['start_ns'], 'duration_ms': call['duration_ms'],
            'services': trace['services'], 'pfcp': trace['pfcp'], 'span_id': call['span_id'],
            'server_observed': call.get('server_observed', True), 'inferred_to': inferred_to,
        })
    return out
