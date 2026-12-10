"""Normalisation of Tempo/OTLP trace payloads into service-to-service calls."""
import base64
import re

from semantics import core_of_service

TECHNICAL_SPANS = {'http.getconn', 'http.dns', 'http.connect', 'http.headers', 'http.send',
                   'http.tls', 'http.tcp', 'http.wait', 'http.first_byte'}
_HEX = re.compile(r'^[0-9a-fA-F]+$')
_KINDS = {'SPAN_KIND_UNSPECIFIED': 'internal', 'SPAN_KIND_INTERNAL': 'internal', 'SPAN_KIND_SERVER': 'server',
          'SPAN_KIND_CLIENT': 'client', 'SPAN_KIND_PRODUCER': 'producer', 'SPAN_KIND_CONSUMER': 'consumer',
          0: 'internal', 1: 'internal', 2: 'server', 3: 'client', 4: 'producer', 5: 'consumer'}


class MalformedTrace(ValueError):
    pass


def _id(value, size):
    if not value:
        return ''
    if len(value) == size * 2 and _HEX.match(value):
        return value.lower()
    try:
        raw = base64.b64decode(value, validate=True)
        if len(raw) == size:
            return raw.hex()
    except Exception:  # noqa: BLE001
        pass
    return value.lower()


def _attr_value(v):
    for key in ('stringValue', 'intValue', 'doubleValue', 'boolValue'):
        if key in v:
            val = v[key]
            if key == 'intValue':
                return int(val)
            return val
    return None


def _attrs(items):
    return {a['key']: _attr_value(a.get('value', {})) for a in (items or []) if 'key' in a}


def extract_spans(payload):
    """Flatten a Tempo payload (v1 `batches` or OTLP `resourceSpans`) into span dicts,
    de-duplicating copies of the same span id."""
    if not isinstance(payload, dict):
        raise MalformedTrace('trace payload is not an object')
    batches = payload.get('batches')
    if batches is None:
        batches = payload.get('resourceSpans')
    if batches is None and isinstance(payload.get('trace'), dict):
        batches = payload['trace'].get('resourceSpans')
    if not isinstance(batches, list):
        raise MalformedTrace('trace payload has no batches/resourceSpans')
    spans, seen = [], set()
    for batch in batches:
        res = _attrs((batch.get('resource') or {}).get('attributes'))
        service = res.get('service.name') or 'unknown'
        scopes = batch.get('scopeSpans')
        if scopes is None:
            scopes = batch.get('instrumentationLibrarySpans') or []
        for scope in scopes:
            for s in scope.get('spans') or []:
                sid = _id(s.get('spanId'), 8)
                if not sid:
                    raise MalformedTrace('span without spanId')
                if sid in seen:
                    continue
                seen.add(sid)
                try:
                    start = int(s.get('startTimeUnixNano', 0))
                    end = int(s.get('endTimeUnixNano', start))
                except (TypeError, ValueError) as exc:
                    raise MalformedTrace('span timestamps are not numeric') from exc
                status = (s.get('status') or {}).get('code')
                spans.append({
                    'trace_id': _id(s.get('traceId'), 16), 'span_id': sid,
                    'parent_id': _id(s.get('parentSpanId'), 8), 'service': service,
                    'name': s.get('name', ''), 'kind': _KINDS.get(s.get('kind'), 'internal'),
                    'start_ns': start, 'end_ns': end, 'attributes': _attrs(s.get('attributes')),
                    'error': status in ('STATUS_CODE_ERROR', 2),
                })
    return spans


def _method(a):
    return a.get('http.method') or a.get('http.request.method')


def _status(a):
    v = a.get('http.status_code', a.get('http.response.status_code'))
    return int(v) if v is not None else None


def _path_of(url):
    if not url:
        return None
    m = re.match(r'^[a-z]+://[^/]+(/[^?]*)', url)
    return m.group(1) if m else None


def normalize_trace(payload, trace_id=None):
    """Return the normalised trace: summary + de-duplicated service calls."""
    all_spans = extract_spans(payload)
    if not all_spans:
        raise MalformedTrace('trace contains no spans')
    spans = [s for s in all_spans if s['name'] not in TECHNICAL_SPANS]
    by_id = {s['span_id']: s for s in spans}
    servers_by_parent = {}
    for s in spans:
        if s['kind'] == 'server' and s['parent_id']:
            servers_by_parent.setdefault(s['parent_id'], []).append(s)

    calls, matched_servers = [], set()
    for c in spans:
        a = c['attributes']
        if c['kind'] != 'client' or not (_method(a) or a.get('http.url')):
            continue
        srv = None
        for cand in servers_by_parent.get(c['span_id'], []):
            srv = cand
            matched_servers.add(cand['span_id'])
            break
        sa = srv['attributes'] if srv else {}
        route = sa.get('http.route') or _path_of(a.get('http.url') or a.get('url.full'))
        # With no server span, `route`/`status_code` are inferred
        # from the CLIENT's own view (its requested URL, its own http.status_code if a response was ever
        # actually received) rather than observed server-side -- `server_observed` says explicitly which
        # case this is, so a caller never has to guess whether `to`/`route`/`status_code` were confirmed by
        # the callee or merely inferred from the caller's side of an incomplete exchange.
        calls.append({
            'from': c['service'], 'to': srv['service'] if srv else None,
            'method': _method(sa) or _method(a), 'route': route,
            'status_code': _status(sa) if srv and _status(sa) is not None else _status(a),
            'span_id': c['span_id'], 'server_span_id': srv['span_id'] if srv else None,
            'start_ns': c['start_ns'], 'duration_ms': round((c['end_ns'] - c['start_ns']) / 1e6, 3),
            'url': a.get('http.url') or a.get('url.full'), 'server_observed': srv is not None,
            'net_peer_name': a.get('net.peer.name'),
        })
    # server spans whose parent is not a client span of this trace (e.g. a root server)
    for s in spans:
        if s['kind'] == 'server' and s['span_id'] not in matched_servers:
            parent = by_id.get(s['parent_id'])
            if parent is not None and parent['kind'] == 'client':
                continue
            sa = s['attributes']
            calls.append({
                'from': parent['service'] if parent else None, 'to': s['service'], 'method': _method(sa),
                'route': sa.get('http.route'), 'status_code': _status(sa), 'span_id': None,
                'server_span_id': s['span_id'], 'start_ns': s['start_ns'], 'server_observed': True, 'net_peer_name': None,
                'duration_ms': round((s['end_ns'] - s['start_ns']) / 1e6, 3), 'url': None,
            })
    calls.sort(key=lambda c: c['start_ns'])

    pfcp = [{
        'service': s['service'], 'span_id': s['span_id'], 'parent_id': s['parent_id'],
        'outcome': s['attributes'].get('pfcp.outcome'), 'error': s['error'],
        'protocol': s['attributes'].get('network.protocol.name'),
        'transport': s['attributes'].get('network.transport'),
        'message_type': s['attributes'].get('pfcp.message.type'), 'start_ns': s['start_ns'],
        'duration_ms': round((s['end_ns'] - s['start_ns']) / 1e6, 3),
    } for s in spans if s['name'] == 'pfcp.session_establishment']

    start = min(s['start_ns'] for s in all_spans)
    end = max(s['end_ns'] for s in all_spans)
    services = sorted({s['service'] for s in spans})
    cores = sorted({c for c in (core_of_service(sv) for sv in services) if c})
    return {
        'trace_id': trace_id or all_spans[0]['trace_id'],
        'core': cores[0] if len(cores) == 1 else ('mixed' if cores else None), 'cores': cores,
        'start_ns': start, 'duration_ms': round((end - start) / 1e6, 3),
        'service_count': len(services), 'services': services,
        'span_count': len(spans), 'raw_span_count': len(all_spans),
        'has_error': any(s['error'] for s in spans) or any(p['outcome'] not in (None, 'accepted') for p in pfcp),
        'calls': calls, 'pfcp': pfcp,
    }
