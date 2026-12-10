"""Helpers of the calibration scripts of this folder: kubectl, API-server service proxy, Tempo and span trees.

Everything talks to the cluster through `kubectl` and the Kubernetes API service proxy: no port-forward,
no exposed port, no credential is read or printed.
"""
import base64
import json
import os
import re
import subprocess
import time
import urllib.parse
from pathlib import Path

R = Path(__file__).resolve().parents[3]
ENV = {**os.environ, 'KUBECONFIG': str(R / '.kube/config')}
NS = 'observability'
INGEST_TIMEOUT = 150   # Tempo 3 makes new traces searchable after ~20-30 s


def sh(args, timeout=120, **kw):
    # OAI NF logs contain raw binary bytes: never let a decoding error abort a validation run
    return subprocess.run(args, env=ENV, text=True, encoding='utf-8', errors='replace', capture_output=True, timeout=timeout, **kw)


def kc(*args, timeout=90):
    return sh(['kubectl', *args], timeout=timeout)


def kjson(*args, timeout=90):
    r = kc(*args, '-o', 'json', timeout=timeout)
    return json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {}


def proxy(svc, port, path, params=None, ns=NS, timeout=90):
    """GET through the Kubernetes API service proxy."""
    qs = ('?' + urllib.parse.urlencode(params)) if params else ''
    r = kc('get', '--raw', f'/api/v1/namespaces/{ns}/services/{svc}:{port}/proxy{path}{qs}', timeout=timeout)
    return r.returncode, r.stdout


def proxy_json(svc, port, path, params=None, ns=NS):
    code, body = proxy(svc, port, path, params, ns)
    try:
        return code, json.loads(body) if body.strip() else None
    except ValueError:
        return code, None


def http_status(svc, port, path, params=None, ns=NS):
    """(status, body): kubectl hides non-200 bodies, so map its error text back to a status code."""
    qs = ('?' + urllib.parse.urlencode(params)) if params else ''
    r = kc('get', '--raw', f'/api/v1/namespaces/{ns}/services/{svc}:{port}/proxy{path}{qs}')
    if r.returncode == 0:
        return 200, r.stdout
    if 'The request is invalid' in r.stderr:   # kubectl's text for a 422 answered by the proxied service
        return 422, r.stderr
    m = re.search(r'\(([A-Za-z ]+)\)', r.stderr)
    code = {'NotFound': 404, 'ServiceUnavailable': 503, 'BadRequest': 400, 'BadGateway': 502,
            'Unprocessable Entity': 422}.get((m.group(1) or '').strip() if m else '', 0)
    return code, r.stdout or r.stderr


# ---- spans ---------------------------------------------------------------------------------------
def hex_id(v):
    if not v:
        return ''
    if re.fullmatch(r'[0-9a-fA-F]{16}|[0-9a-fA-F]{32}', v):
        return v.lower()
    try:
        return base64.b64decode(v).hex()
    except ValueError:
        return v


def _val(v):
    for key in ('stringValue', 'intValue', 'doubleValue', 'boolValue'):
        if key in v:
            return int(v[key]) if key == 'intValue' else v[key]
    return None


def attrs_of(items):
    return {a['key']: _val(a.get('value', {})) for a in (items or [])}


def spans_of(payload):
    """Flat list of spans of a Tempo /api/traces payload (de-duplicated by span id)."""
    out, seen = [], set()
    for b in (payload or {}).get('batches') or (payload or {}).get('resourceSpans') or []:
        res = attrs_of((b.get('resource') or {}).get('attributes'))
        for sc in b.get('scopeSpans', b.get('instrumentationLibrarySpans', [])) or []:
            for s in sc.get('spans', []):
                sid = hex_id(s['spanId'])
                if sid in seen:
                    continue
                seen.add(sid)
                st = int(s['startTimeUnixNano'])
                out.append({'svc': res.get('service.name', '?'), 'res': res, 'name': s['name'],
                            'kind': str(s.get('kind', '')), 'id': sid, 'parent': hex_id(s.get('parentSpanId')),
                            'attrs': attrs_of(s.get('attributes')), 'start': st,
                            'end': int(s.get('endTimeUnixNano', st)),
                            'error': (s.get('status') or {}).get('code') in ('STATUS_CODE_ERROR', 2)})
    return out


def is_kind(span, kind):
    return span['kind'].endswith(kind.upper()) or span['kind'] == {'SERVER': '2', 'CLIENT': '3'}.get(kind.upper())


def ancestors(span, by_id):
    seen, cur = [], by_id.get(span['parent'])
    while cur and cur['id'] not in seen:
        seen.append(cur['id'])
        cur = by_id.get(cur['parent'])
    return seen


def status_of(span):
    v = span['attrs'].get('http.status_code', span['attrs'].get('http.response.status_code'))
    return int(v) if v is not None else None


def canon(tid):
    tid = tid.lower()
    return tid.zfill(32) if len(tid) not in (16, 32) else tid


# ---- Tempo ---------------------------------------------------------------------------------------
def tempo_search(q, start, end, limit=20):
    return proxy_json('tempo', 3200, '/api/search', {'q': q, 'start': int(start), 'end': int(end), 'limit': limit})[1] or {}


PAYLOADS = {}   # trace id -> raw Tempo payload of every trace fetched during the run


def tempo_trace(tid):
    payload = proxy_json('tempo', 3200, f'/api/traces/{canon(tid)}')[1]
    if payload:
        PAYLOADS[canon(tid)] = payload
    return payload


def wait_traces(query, t0, predicate, timeout=INGEST_TIMEOUT, limit=30):
    """Poll Tempo until a trace started after t0 satisfies predicate(trace_id, spans)."""
    deadline = time.time() + timeout
    tried = set()
    while time.time() < deadline:
        res = tempo_search(query, t0 - 5, time.time() + 60, limit)
        for h in sorted(res.get('traces', []), key=lambda x: int(x.get('startTimeUnixNano', 0)), reverse=True):
            tid = canon(h['traceID'])
            if int(h.get('startTimeUnixNano', 0)) / 1e9 < t0 - 2 or tid in tried:
                continue
            payload = tempo_trace(tid)
            if not payload:
                continue
            spans = spans_of(payload)
            if predicate(tid, spans):
                return tid, payload, spans
            tried.add(tid)
        time.sleep(6)
    return None, None, None


def recent_traces(query, t0, limit=30):
    """[(trace_id, spans)] of the traces matching `query` that started after t0."""
    out = []
    for h in tempo_search(query, t0 - 5, time.time() + 60, limit).get('traces', []):
        if int(h.get('startTimeUnixNano', 0)) / 1e9 < t0 - 2:
            continue
        payload = tempo_trace(h['traceID'])
        if payload:
            out.append((canon(h['traceID']), spans_of(payload)))
    return out


def metric_sum(text, name):
    return sum(float(l.rsplit(' ', 1)[1]) for l in text.splitlines() if l.startswith(name) and not l.startswith('#'))


# ---- UERANSIM ------------------------------------------------------------------------------------
def ue_status(ns, deploy, imsi):
    st = kc('exec', '-n', ns, f'deploy/{deploy}', '--', './nr-cli', imsi, '-e', 'status').stdout
    ps = kc('exec', '-n', ns, f'deploy/{deploy}', '--', './nr-cli', imsi, '-e', 'ps-list').stdout
    return 'RM-REGISTERED' in st, ps.count('PS-ACTIVE'), ps


def wait_ue(ns, deploy, imsi, sessions, timeout=180):
    end = time.time() + timeout
    reg, n, ps = False, 0, ''
    while time.time() < end:
        try:
            reg, n, ps = ue_status(ns, deploy, imsi)
        except subprocess.TimeoutExpired:
            reg, n, ps = False, 0, ''
        if reg and n == sessions:
            return True, ps
        time.sleep(5)
    return False, ps


OAI_UE_DEPLOY, OAI_UE_SUPI = 'ue001-oai', 'imsi-208930000000001'


def restart_oai_ue(timeout=180):
    """Controlled re-registration of the OAI UERANSIM UE, the documented procedure (scripts/README.md, "OAI UE"):
    `deregister normal` first, then `rollout restart` (the Deployment is `Recreate`: two UEs with one SUPI never coexist).

    A restart WITHOUT deregistration leaves a stale UE context in the OAI AMF; after a few close restarts (the regression
    chain makes 7) its implicit deregistration releases the CURRENT PDU session: the UE stays PS-ACTIVE but the ping is
    100 % lost and the OAI gNB logs GTP-U Error Indication (scripts/README.md, "OAI UE"). Returns the result of the
    rollout (returncode/stdout/stderr), so callers check it exactly as they checked `kubectl rollout restart`."""
    ns, ue = 'ran-oai', 'deploy/' + OAI_UE_DEPLOY
    kc('exec', '-n', ns, ue, '--', './nr-cli', OAI_UE_SUPI, '-e', 'deregister normal', timeout=30)
    end = time.time() + 20   # a UE that is not registered has nothing to deregister: go on after the wait
    while time.time() < end:
        if 'RM-DEREGISTERED' in kc('exec', '-n', ns, ue, '--', './nr-cli', OAI_UE_SUPI, '-e', 'status', timeout=15).stdout:
            break
        time.sleep(1)
    r = kc('rollout', 'restart', 'deployment/' + OAI_UE_DEPLOY, '-n', ns)
    if r.returncode != 0:
        return r
    return kc('rollout', 'status', 'deployment/' + OAI_UE_DEPLOY, '-n', ns, '--timeout=%ds' % timeout, timeout=timeout + 30)


def tree_text(spans):
    """Indented parent/child tree of a trace (one line per span, oldest first)."""
    by = {s['id']: s for s in spans}
    lines = []
    for s in sorted(spans, key=lambda x: (x['start'], x['id'])):
        depth = len(ancestors(s, by))
        a = s['attrs']
        what = a.get('http.route') or a.get('http.url') or a.get('pfcp.message.type') or ''
        code = status_of(s)
        extra = ' outcome=%s' % a['pfcp.outcome'] if 'pfcp.outcome' in a else (' status=%s' % code if code is not None else '')
        dur = (s['end'] - s['start']) / 1e6
        lines.append('%s%s %s [%s]%s %s (%.2f ms)%s' % ('  ' * depth, s['svc'], s['name'], s['kind'].replace('SPAN_KIND_', '').lower(),
                                                        extra, what if what != s['name'] else '', dur, ' ERROR' if s['error'] else ''))
    return '\n'.join(lines) + '\n'
