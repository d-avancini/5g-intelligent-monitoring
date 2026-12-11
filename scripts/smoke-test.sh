#!/usr/bin/env bash
# Read-only smoke test of the whole platform (both cores, NWDAF, observability, analysis services, agent, steering).
#
# It never changes the cluster. It only uses `kubectl get` (also `get --raw` through the API server proxy), `kubectl exec`
# of `nr-cli status`, `nr-cli ps-list` and `ping` in the UE pods, temporary `kubectl port-forward` processes, one
# `docker run` of the core-agnostic consumer per core, and one question to the agent (one real model call).
#
#   scripts/smoke-test.sh [--out DIR] [--skip-ping] [--skip-agent] [--only CHECK[,CHECK...]]
#
#   --out DIR      also write DIR/result.json (every check with its data) and DIR/summary.txt
#   --skip-ping    do not ping through the PDU sessions
#   --skip-agent   do not ask the agent a question (no model call; /ui and /ready are still checked)
#   --only         run only the named check groups: pods, ue, ping, analytics, prometheus, tempo, consumer, agent, steering
#
# Environment:
#   CONSUMER_IMAGE   image of the core-agnostic consumer
#   SMOKE_QUESTION   question sent to the agent; the numbers of its answer must appear in the evidence of the answer
#
# Exit code: 0 when no check FAILs (WARN is allowed), 1 otherwise, 2 for invalid arguments.
set -euo pipefail
ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
export SMOKE_ROOT="$ROOT"
export CONSUMER_IMAGE="${CONSUMER_IMAGE:-ghcr.io/d-avancini/5g-intelligent-monitoring/core-agnostic-consumer:1.1.0}"
export SMOKE_QUESTION="${SMOKE_QUESTION:-How many UEs are registered and how many PDU sessions are active on the free5GC core over the last 15 minutes?}"
exec python3 - "$@" <<'PY'
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.environ['SMOKE_ROOT']
KUBECTL = os.path.join(ROOT, 'scripts', 'kubectl.sh')
CONSUMER_IMAGE = os.environ['CONSUMER_IMAGE']
QUESTION = os.environ['SMOKE_QUESTION']

NAMESPACES = ['free5gc', 'ran', 'nwdaf', 'observability', 'oai5gc', 'ran-oai', 'nwdaf-oai']
CORES = ['free5gc', 'oai']
# RAN of each core: namespace of the UEs, PDU sessions per UE, pings (interface, destination) per UE
RAN = {
    'free5gc': {'ns': 'ran', 'sessions': 2,
                'pings': [('uesimtun0', '1.1.1.1'), ('uesimtun1', '1.1.1.1'), ('uesimtun0', '10.10.10.10')]},
    'oai': {'ns': 'ran-oai', 'sessions': 1, 'pings': [('uesimtun0', '1.1.1.1')]},
}
NWDAF_ANALYTICS = ['NUM_OF_UE', 'SESS_SUCC_RATIO', 'UE_MOBILITY', 'UE_COMMUNICATION', 'ABNORMAL_BEHAVIOUR']
STEERING_PATHS = ['central', 'edge-1', 'edge-2']
GROUPS = ['pods', 'ue', 'ping', 'analytics', 'prometheus', 'tempo', 'consumer', 'agent', 'steering']

PROXY = '/api/v1/namespaces/{ns}/services/{svc}/proxy'
ANALYTICS = PROXY.format(ns='observability', svc='analytics-service:8080')
PROMETHEUS = PROXY.format(ns='observability', svc='monitoring-kube-prometheus-prometheus:9090')
TEMPO = PROXY.format(ns='observability', svc='tempo:3200')
AGENT = PROXY.format(ns='observability', svc='llm-agent:8080')
MCP = PROXY.format(ns='observability', svc='mcp-server:8080')
CONTROLLER = PROXY.format(ns='observability', svc='steering-controller:8080')

RESULTS = []


def now():
    return dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def record(check, status, detail, data=None):
    RESULTS.append({'check': check, 'status': status, 'detail': detail, 'data': data})
    print(f'{status:<4} {check:<28} {detail}', flush=True)


def kubectl(*args, timeout=60):
    p = subprocess.run([KUBECTL, *args], capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or p.stdout).strip().splitlines()[-1] if (p.stderr or p.stdout).strip() else f'exit {p.returncode}')
    return p.stdout


def raw(path, timeout=60):
    return json.loads(kubectl('get', '--raw', path, timeout=timeout))


def q(params):
    return urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


class PortForward:
    """kubectl port-forward to a random local port; the process is always terminated on exit."""

    def __init__(self, ns, svc, port):
        self.args = [KUBECTL, '-n', ns, 'port-forward', f'svc/{svc}', f':{port}', '--address', '127.0.0.1']
        self.proc, self.port = None, None

    def __enter__(self):
        self.proc = subprocess.Popen(self.args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + 20
        while time.time() < deadline:
            line = self.proc.stdout.readline()
            m = re.search(r'127\.0\.0\.1:(\d+)', line or '')
            if m:
                self.port = int(m.group(1))
                return self
            if self.proc.poll() is not None:
                break
        self.__exit__()
        raise RuntimeError('port-forward did not start: ' + ' '.join(self.args[1:]))

    def __exit__(self, *exc):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def http(method, url, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={'Content-Type': 'application/json'} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.headers.get('Content-Type', ''), r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get('Content-Type', ''), e.read()


# ---------------------------------------------------------------------------------------------------------------- pods

def check_pods():
    for ns in NAMESPACES:
        try:
            pods = json.loads(kubectl('get', 'pods', '-n', ns, '-o', 'json'))['items']
        except Exception as e:
            record(f'pods/{ns}', 'FAIL', f'cannot list pods: {e}')
            continue
        bad, images, n = [], set(), 0
        for p in pods:
            owners = {o.get('kind') for o in p['metadata'].get('ownerReferences') or []}
            if 'Job' in owners or p['metadata'].get('deletionTimestamp'):
                continue          # CronJob runs are checked below; terminating pods are leaving
            n += 1
            cs = p['status'].get('containerStatuses') or []
            ready = sum(1 for c in cs if c.get('ready'))
            images.update(c['image'] for c in p['spec']['containers'])
            if p['status'].get('phase') != 'Running' or ready != len(p['spec']['containers']):
                why = [c.get('state', {}).get('waiting', {}).get('reason') for c in cs if not c.get('ready')]
                bad.append(f"{p['metadata']['name']} {p['status'].get('phase')} {ready}/{len(p['spec']['containers'])} {','.join(w for w in why if w)}".strip())
        data = {'pods': n, 'images': sorted(images)}
        if n == 0:
            record(f'pods/{ns}', 'FAIL', 'no running workload in the namespace', data)
        elif bad:
            record(f'pods/{ns}', 'FAIL', f'{len(bad)}/{n} pods not Running/Ready: ' + '; '.join(bad), data)
        else:
            record(f'pods/{ns}', 'PASS', f'{n} pods Running and Ready', data)
    # newest run of every CronJob (a run that failed while its database was paused is reported, not failed)
    for ns in NAMESPACES:
        try:
            jobs = json.loads(kubectl('get', 'jobs', '-n', ns, '-o', 'json'))['items']
        except Exception:
            continue
        newest = {}
        for j in jobs:
            owner = next((o['name'] for o in j['metadata'].get('ownerReferences') or [] if o.get('kind') == 'CronJob'), None)
            if owner and (owner not in newest or j['metadata']['creationTimestamp'] > newest[owner]['metadata']['creationTimestamp']):
                newest[owner] = j
        for cj, j in sorted(newest.items()):
            st = j.get('status', {})
            state = 'succeeded' if st.get('succeeded') else 'running' if st.get('active') else 'failed' if st.get('failed') else 'pending'
            detail = f"newest run {j['metadata']['name']} {state} (created {j['metadata']['creationTimestamp']})"
            record(f'cronjob/{ns}/{cj}', 'WARN' if state == 'failed' else 'PASS', detail, {'state': state})


# ------------------------------------------------------------------------------------------------------------- UEs

def ue_deployments(ns):
    deps = json.loads(kubectl('get', 'deployments', '-n', ns, '-o', 'json'))['items']
    out = []
    for d in deps:
        if re.match(r'^ue\d+', d['metadata']['name']):
            out.append((d['metadata']['name'], d['spec']['template']['spec']['containers'][0]['name']))
    return sorted(out)


def nr_cli(ns, dep, container, supi, cmd):
    return kubectl('exec', '-n', ns, f'deploy/{dep}', '-c', container, '--', './nr-cli', supi, '-e', cmd, timeout=30)


def check_ues():
    for core in CORES:
        ns, want = RAN[core]['ns'], RAN[core]['sessions']
        try:
            deps = ue_deployments(ns)
        except Exception as e:
            record(f'ue/{core}', 'FAIL', f'cannot list the UEs of {ns}: {e}')
            continue
        rows, bad = [], []
        for dep, container in deps:
            try:
                supis = [s.strip() for s in kubectl('exec', '-n', ns, f'deploy/{dep}', '-c', container, '--', './nr-cli', '--dump',
                                                    timeout=30).split() if s.strip()]
                for supi in supis:
                    status = nr_cli(ns, dep, container, supi, 'status')
                    rm = re.search(r'rm-state:\s*(\S+)', status)
                    ps = nr_cli(ns, dep, container, supi, 'ps-list')
                    sessions = [{'state': s, 'address': a} for s, a in
                                re.findall(r'state:\s*(PS-\S+).*?address:\s*(\S+)', ps, re.S)]
                    active = sum(1 for s in sessions if s['state'] == 'PS-ACTIVE')
                    row = {'ue': dep, 'supi': supi, 'rm_state': rm.group(1) if rm else None, 'sessions': sessions}
                    rows.append(row)
                    if row['rm_state'] != 'RM-REGISTERED' or active != want:
                        bad.append(f"{dep} {row['rm_state']} {active}/{want} PS-ACTIVE")
            except Exception as e:
                bad.append(f'{dep}: {e}')
        if not deps:
            record(f'ue/{core}', 'FAIL', f'no UE Deployment in {ns}')
        elif bad:
            record(f'ue/{core}', 'FAIL', '; '.join(bad), rows)
        else:
            record(f'ue/{core}', 'PASS', f'{len(rows)} UE RM-REGISTERED, {want} PDU session(s) PS-ACTIVE each', rows)


def check_ping():
    for core in CORES:
        ns = RAN[core]['ns']
        rows, worst = [], 'PASS'
        try:
            deps = ue_deployments(ns)
        except Exception as e:
            record(f'ping/{core}', 'FAIL', str(e))
            continue
        for dep, container in deps:
            for iface, dst in RAN[core]['pings']:
                try:
                    out = kubectl('exec', '-n', ns, f'deploy/{dep}', '-c', container, '--', 'ping', '-I', iface, '-c', '3', '-W', '2', dst,
                                  timeout=30)
                except Exception as e:
                    out = str(e)
                m = re.search(r'(\d+) packets transmitted, (\d+) received', out)
                sent, recv = (int(m.group(1)), int(m.group(2))) if m else (3, 0)
                rows.append({'ue': dep, 'interface': iface, 'destination': dst, 'sent': sent, 'received': recv})
                if recv == 0:
                    worst = 'FAIL'
                elif recv < sent and worst == 'PASS':
                    worst = 'WARN'
        lost = [f"{r['ue']} {r['interface']}->{r['destination']} {r['received']}/{r['sent']}" for r in rows if r['received'] < r['sent']]
        record(f'ping/{core}', worst if rows else 'FAIL',
               'all replies received' if worst == 'PASS' and rows else ('; '.join(lost) or 'no UE'), rows)


# ------------------------------------------------------------------------------------------------- analytics-service

def check_analytics():
    for core in CORES:
        # network functions and their status
        try:
            nfs = raw(f"{ANALYTICS}/v1/network-functions?{q({'core': core})}")['network_functions']
            statuses = {}
            for nf in nfs:
                h = raw(f"{ANALYTICS}/v1/network-functions/{nf}/health?{q({'core': core, 'window': '15m'})}")
                statuses[nf] = h['data']['status']
            down = [nf for nf, s in statuses.items() if s == 'down']
            text = ', '.join(f'{nf}={s}' for nf, s in statuses.items())
            if not nfs:
                record(f'analytics/nf-health/{core}', 'FAIL', 'no network function listed')
            else:
                record(f'analytics/nf-health/{core}', 'FAIL' if down else 'PASS', text, statuses)
        except Exception as e:
            record(f'analytics/nf-health/{core}', 'FAIL', f'request failed: {e}')
        # KPIs
        try:
            d = raw(f"{ANALYTICS}/v1/kpis?{q({'core': core, 'window': '15m'})}")['data']
            names = sorted({(k['name'], k.get('network_function')) for k in d['kpis']}, key=lambda x: (x[0], x[1] or ''))
            unavailable = [f"{u['name']}:{u['state']}" for u in d.get('unavailable_kpis') or []]
            network = {k['name']: k['value'] for k in d['kpis'] if not k.get('network_function')}
            data = {'kpi_count': len(names), 'network_kpis': network, 'unavailable_kpis': unavailable}
            if not names:
                record(f'analytics/kpis/{core}', 'FAIL', 'no KPI returned', data)
            else:
                record(f'analytics/kpis/{core}', 'WARN' if unavailable else 'PASS',
                       f"{len(names)} KPIs; network {json.dumps(network)}" + (f"; unavailable {unavailable}" if unavailable else ''), data)
        except Exception as e:
            record(f'analytics/kpis/{core}', 'FAIL', f'request failed: {e}')
        # procedures: registrations (AMF logs) and PDU session establishments (traces)
        try:
            reg = raw(f"{ANALYTICS}/v1/procedures?{q({'core': core, 'kind': 'registration', 'window': '24h', 'limit': 5})}")['data']
            pdu = raw(f"{ANALYTICS}/procedures/pdu-session-establishment?{q({'window': '24h', 'limit': 5, 'core': core})}")
            data = {'registration': {k: reg.get(k) for k in ('count', 'success', 'failure', 'unknown')},
                    'pdu_session_establishment': {'count': pdu.get('count')}}
            ok = (reg.get('success') or 0) >= 1 and (pdu.get('count') or 0) >= 1
            record(f'analytics/procedures/{core}', 'PASS' if ok else 'FAIL',
                   f"24h: registrations {reg.get('count')} (success {reg.get('success')}), PDU session establishments {pdu.get('count')}", data)
        except Exception as e:
            record(f'analytics/procedures/{core}', 'FAIL', f'request failed: {e}')
        # NWDAF analytics
        try:
            d = raw(f"{ANALYTICS}/v1/nwdaf/analytics?{q({'core': core})}")
            items = d.get('data', d)
            items = items if isinstance(items, list) else items.get('analytics') or items.get('items') or []
            got = {i['analytic_id']: i for i in items}
            summary = {}
            for a in NWDAF_ANALYTICS:
                i = got.get(a)
                if not i:
                    summary[a] = 'missing'
                    continue
                v = i.get('value')
                shown = len(v) if isinstance(v, list) else (v if not isinstance(v, dict) else 'object')
                summary[a] = f"{i['status']}{'' if i.get('fresh') else ' (not fresh)'} value={shown}"
            bad = [a for a in NWDAF_ANALYTICS if a not in got or got[a]['status'] != 'available']
            empty_num = got.get('NUM_OF_UE', {}).get('value') in (None, 0, 0.0)
            status = 'FAIL' if bad or empty_num else 'PASS'
            record(f'analytics/nwdaf/{core}', status, '; '.join(f'{a} {s}' for a, s in summary.items()), summary)
        except Exception as e:
            record(f'analytics/nwdaf/{core}', 'FAIL', f'request failed: {e}')


# ----------------------------------------------------------------------------------------------------------- Prometheus

def check_prometheus():
    try:
        series_query = q({'query': 'count by (core) ({__name__=~"nwdaf_.+"})'})
        series = raw(f'{PROMETHEUS}/api/v1/query?{series_query}')['data']['result']
        num_ue = raw(f"{PROMETHEUS}/api/v1/query?{q({'query': 'max by (core) (nwdaf_network_performance_num_ue)'})}")['data']['result']
        info = raw(f"{PROMETHEUS}/api/v1/query?{q({'query': 'nwdaf_exporter_info'})}")['data']['result']
    except Exception as e:
        record('prometheus/nwdaf', 'FAIL', f'query failed: {e}')
        return
    by_core = {r['metric'].get('core'): int(float(r['value'][1])) for r in series}
    ue_by_core = {r['metric'].get('core'): float(r['value'][1]) for r in num_ue}
    info_cores = sorted({r['metric'].get('core') for r in info})
    for core in CORES:
        data = {'nwdaf_series': by_core.get(core, 0), 'num_ue': ue_by_core.get(core), 'exporter_info': core in info_cores}
        ok = data['nwdaf_series'] > 0 and data['exporter_info'] and (data['num_ue'] or 0) >= 1
        record(f'prometheus/nwdaf/{core}', 'PASS' if ok else 'FAIL',
               f"{data['nwdaf_series']} nwdaf_* series, nwdaf_network_performance_num_ue={data['num_ue']}, "
               f"nwdaf_exporter_info {'present' if data['exporter_info'] else 'missing'}", data)


# ---------------------------------------------------------------------------------------------------------------- Tempo

def check_tempo():
    end = int(time.time())
    for core in CORES:
        try:
            search = q({'q': '{ resource.core = "%s" }' % core, 'start': end - 3600, 'end': end, 'limit': 20})
            d = raw(f'{TEMPO}/api/search?{search}')
            traces = d.get('traces') or []
            newest = max((int(t['startTimeUnixNano']) / 1e9 for t in traces), default=None)
            roots = sorted({t.get('rootServiceName') for t in traces if t.get('rootServiceName')})
            data = {'traces': len(traces), 'newest_age_s': round(end - newest) if newest else None, 'root_services': roots}
            record(f'tempo/{core}', 'PASS' if traces else 'FAIL',
                   f"{len(traces)} traces in the last hour (sample limit 20), newest {data['newest_age_s']} s ago, roots {roots}", data)
        except Exception as e:
            record(f'tempo/{core}', 'FAIL', f'search failed: {e}')


# --------------------------------------------------------------------------------------------------------- consumer

def check_consumer():
    try:
        with PortForward('observability', 'analytics-service', 8080) as pf:
            runs = {}
            for core in CORES:
                argv = ['docker', 'run', '--rm', '--network', 'host', CONSUMER_IMAGE, '--base-url', f'http://127.0.0.1:{pf.port}',
                        '--core', core, '--window', '15m', '--format', 'json', 'overview']
                p = subprocess.run(argv, capture_output=True, text=True, timeout=300)
                try:
                    out = json.loads(p.stdout)
                except ValueError:
                    out = {}
                runs[core] = {'exit': p.returncode, 'outcome': out.get('outcome'), 'requests': out.get('requests'),
                              'results': len(out.get('results') or []),
                              'error': (p.stderr.strip().splitlines() or [''])[-1] if p.returncode else None}
    except Exception as e:
        record('consumer', 'FAIL', f'{e}')
        return
    def templates(requests):        # overview walks the NFs listed by each core: compare the distinct templates, in order
        seen = []
        for r in requests or []:
            t = (r.get('endpoint'), tuple(r.get('parameters') or ()))
            if t not in seen:
                seen.append(t)
        return seen

    for r in runs.values():
        r['request_templates'] = [{'endpoint': e, 'parameters': list(p)} for e, p in templates(r['requests'])]
        r['request_count'] = len(r.pop('requests') or [])
    same = bool(runs['free5gc']['request_templates']) and runs['free5gc']['request_templates'] == runs['oai']['request_templates']
    ok = all(r['exit'] == 0 and r['outcome'] in ('ok', 'partial_response') for r in runs.values()) and same
    detail = '; '.join(f"{c}: exit {r['exit']} outcome {r['outcome']} requests {r['request_count']} observations {r['results']}"
                       + (f" error {r['error']}" if r['error'] else '')
                       for c, r in runs.items())
    record('consumer', 'PASS' if ok else 'FAIL',
           f"overview with the same command on both cores ({'same' if same else 'DIFFERENT'} request templates); {detail}",
           {'image': CONSUMER_IMAGE, 'runs': runs})


# ----------------------------------------------------------------------------------------------------------- agent

NUM = re.compile(r'(?<![\w.])-?\d+(?:\.\d+)?(?![\w])')
WORDS = ['zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten', 'eleven', 'twelve']
WORD = re.compile(r'\b(' + '|'.join(WORDS) + r')\b', re.I)


def numbers_in(text):
    """Numbers written with digits or as words (one..twelve); dates and times are not values."""
    text = re.sub(r'\d{4}-\d{2}-\d{2}(T[\d:.]+Z?)?', ' ', text or '')
    text = re.sub(r'\b\d{1,2}:\d{2}(:\d{2})?Z?\b', ' ', text)
    return [float(x) for x in NUM.findall(text)] + [float(WORDS.index(w.lower())) for w in WORD.findall(text)]


def values_in(obj, out):
    if isinstance(obj, bool):
        return out
    if isinstance(obj, (int, float)):
        out.add(float(obj))
    elif isinstance(obj, str):
        if re.fullmatch(r'-?\d+(\.\d+)?', obj.strip()):
            out.add(float(obj))
    elif isinstance(obj, dict):
        for v in obj.values():
            values_in(v, out)
    elif isinstance(obj, list):
        for v in obj:
            values_in(v, out)
    return out


def matches(x, values):
    for v in values:
        for conv in (v, v * 100, v * 1000, v / 1000, v / 1024, v / 1048576):
            if abs(conv - x) <= max(0.005, 0.005 * abs(conv)):
                return True
            if any(round(conv, d) == x for d in range(3)):
                return True
    return False


def check_agent(skip_question):
    try:
        ready = raw(f'{AGENT}/ready')
        info = {k: ready.get(k) for k in ('status', 'version', 'read_only', 'steering', 'provider', 'model', 'model_configured',
                                          'api_key_configured', 'mcp_auth')}
        info['response_policy'] = (ready.get('response_policy') or {}).get('version')
        ok = ready.get('status') == 'ready' and ready.get('model_configured') and ready.get('api_key_configured')
        record('agent/ready', 'PASS' if ok else 'FAIL',
               f"{info['status']} version {info['version']} provider {info['provider']} model {info['model']} policy {info['response_policy']}", info)
    except Exception as e:
        record('agent/ready', 'FAIL', f'request failed: {e}')
    try:
        with PortForward('observability', 'llm-agent', 8080) as pf:
            code, ctype, body = http('GET', f'http://127.0.0.1:{pf.port}/ui')
            record('agent/ui', 'PASS' if code == 200 and 'text/html' in ctype else 'FAIL', f'GET /ui -> {code} {ctype}')
            if skip_question:
                record('agent/question', 'SKIP', '--skip-agent')
                return
            t0 = time.time()
            code, _, body = http('POST', f'http://127.0.0.1:{pf.port}/v1/query', {'question': QUESTION}, timeout=300)
            elapsed = round(time.time() - t0, 1)
    except Exception as e:
        record('agent/question', 'FAIL', f'{e}')
        return
    try:
        r = json.loads(body)
    except ValueError:
        record('agent/question', 'FAIL', f'HTTP {code}, body is not JSON')
        return
    if code != 200 or r.get('status') != 'answered':
        err = r.get('error') or {}
        record('agent/question', 'FAIL', f"HTTP {code} status {r.get('status')} error {err.get('category')}: {err.get('message')}",
               {'http': code, 'status': r.get('status'), 'error': err, 'request_id': r.get('request_id')})
        return
    evidence_values = set()
    for e in r.get('evidence') or []:
        values_in(e.get('key_values'), evidence_values)
    asked = set(numbers_in(QUESTION))
    claimed = [x for x in numbers_in(r.get('answer')) if x not in asked]
    found = [x for x in claimed if matches(x, evidence_values)]
    missing = [x for x in claimed if not matches(x, evidence_values)]
    grounding = r.get('grounding') or {}
    data = {'http': code, 'status': r.get('status'), 'confidence': r.get('confidence'), 'seconds': elapsed,
            'tools': [t.get('name') for t in r.get('tools_used') or []], 'evidence_items': len(r.get('evidence') or []),
            'answer_numbers': claimed, 'numbers_in_evidence': found, 'numbers_not_in_evidence_summary': missing,
            'grounding_ok': grounding.get('ok'), 'grounding_origins': grounding.get('origins'),
            'unverified_numbers': grounding.get('unverified_numbers'), 'request_id': r.get('request_id'), 'answer': r.get('answer')}
    ok = bool(found) and grounding.get('ok') is True and data['evidence_items'] > 0
    record('agent/question', 'PASS' if ok else 'FAIL',
           f"answered in {elapsed} s, confidence {r.get('confidence')}, tools {data['tools']}; values {found} found in the evidence"
           + (f", {missing} only in the full tool results" if missing else '') + f"; agent grounding ok={grounding.get('ok')}", data)


# --------------------------------------------------------------------------------------------------------- steering

def check_steering():
    try:
        ready = raw(f'{CONTROLLER}/ready')
        ok = ready.get('status') == 'ready' and ready.get('actions_enabled') is True and not ready.get('missing')
        record('steering/controller', 'PASS' if ok else 'FAIL',
               f"{ready.get('status')} version {ready.get('version')} actions_enabled {ready.get('actions_enabled')} "
               f"catalog {ready.get('catalog_version')} active_controls {ready.get('active_controls')}", ready)
    except Exception as e:
        record('steering/controller', 'FAIL', f'request failed: {e}')
    try:
        d = raw(f"{AGENT}/v1/steering/controls?{q({'active': 1})}")
        controls = (d.get('data') or {}).get('controls')
        record('steering/state-via-agent', 'PASS' if isinstance(controls, list) else 'FAIL',
               f'agent -> mcp-server -> controller: {len(controls) if isinstance(controls, list) else "no"} active control(s)',
               {'active_controls': [c.get('control_id') or c.get('id') for c in controls or []]})
    except Exception as e:
        record('steering/state-via-agent', 'FAIL', f'request failed: {e}')
    try:
        mcp = raw(f'{MCP}/ready')
        record('steering/mcp', 'PASS' if mcp.get('status') == 'ready' and mcp.get('steering_tools') else 'FAIL',
               f"mcp-server {mcp.get('status')} tools {mcp.get('tools')} steering_tools {mcp.get('steering_tools')}",
               {k: mcp.get(k) for k in ('status', 'tools', 'steering_tools', 'auth_enabled')})
    except Exception as e:
        record('steering/mcp', 'FAIL', f'request failed: {e}')
    try:
        d = raw(f"{ANALYTICS}/v1/steering/topology?{q({'core': 'free5gc'})}")['data']
        paths = {p['path']: p for p in d.get('paths') or []}
        rows = {p: {'in_smf_topology': paths.get(p, {}).get('node_in_live_smf_topology'), 'n6_link': paths.get(p, {}).get('n6_link'),
                    'dn_tap_running': paths.get(p, {}).get('dn_tap_running')} for p in STEERING_PATHS}
        ok = all(r['in_smf_topology'] and r['n6_link'] == 'reachable' and r['dn_tap_running'] for r in rows.values())
        record('steering/topology', 'PASS' if ok else 'FAIL',
               '; '.join(f"{p}: smf={r['in_smf_topology']} n6={r['n6_link']} tap={r['dn_tap_running']}" for p, r in rows.items()), rows)
    except Exception as e:
        record('steering/topology', 'FAIL', f'request failed: {e}')


# ------------------------------------------------------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser(prog='smoke-test.sh')
    ap.add_argument('--out')
    ap.add_argument('--skip-ping', action='store_true')
    ap.add_argument('--skip-agent', action='store_true')
    ap.add_argument('--only')
    a = ap.parse_args(sys.argv[1:])
    groups = GROUPS if not a.only else [g.strip() for g in a.only.split(',') if g.strip()]
    unknown = [g for g in groups if g not in GROUPS]
    if unknown:
        print(f'unknown check group(s): {unknown}; valid: {GROUPS}', file=sys.stderr)
        return 2
    started = now()
    print(f'smoke test {started} (read-only)', flush=True)
    if 'pods' in groups:
        check_pods()
    if 'ue' in groups:
        check_ues()
    if 'ping' in groups:
        if a.skip_ping:
            record('ping', 'SKIP', '--skip-ping')
        else:
            check_ping()
    if 'analytics' in groups:
        check_analytics()
    if 'prometheus' in groups:
        check_prometheus()
    if 'tempo' in groups:
        check_tempo()
    if 'consumer' in groups:
        check_consumer()
    if 'agent' in groups:
        check_agent(a.skip_agent)
    if 'steering' in groups:
        check_steering()
    counts = {s: sum(1 for r in RESULTS if r['status'] == s) for s in ('PASS', 'WARN', 'FAIL', 'SKIP')}
    summary = f"{counts['PASS']} PASS, {counts['WARN']} WARN, {counts['FAIL']} FAIL, {counts['SKIP']} SKIP"
    print(f'result: {summary}', flush=True)
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        with open(os.path.join(a.out, 'result.json'), 'w') as f:
            json.dump({'started_at': started, 'finished_at': now(), 'consumer_image': CONSUMER_IMAGE, 'question': QUESTION,
                       'summary': counts, 'checks': RESULTS}, f, indent=2, sort_keys=True)
        with open(os.path.join(a.out, 'summary.txt'), 'w') as f:
            f.write(''.join(f"{r['status']:<4} {r['check']:<28} {r['detail']}\n" for r in RESULTS) + f'result: {summary}\n')
    return 1 if counts['FAIL'] else 0


sys.exit(main())
PY
