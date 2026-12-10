"""DN test server of the traffic-steering experiment (steering/README.md, "Topology").

One server, one address (10.10.10.10, configurable), reachable through three N6 links, one per
anchor UPF of the experimental chain (central = default path without DNAI, edge-1, edge-2). Each N6
link is a point-to-point IP-in-IP tunnel over the cluster network between this pod and the PSA pod,
so every branch has its own interface here. This pod's network namespace is owned by the test.

What the agent does:

  * configuration (static, idempotent): server addresses on a dummy interface, one ipip link per
    branch, the UE pool routed via the default branch, plus ingress-symmetric return routing: every
    packet arriving on n6-<branch> sets the connection mark of that branch and locally generated
    replies follow it (CONNMARK restore + fwmark policy tables). The return path therefore follows the
    uplink branch chosen by the Core, instead of hiding the steering behind a fixed return route;
  * peer maintenance: the PSA pod IPs are re-resolved every few seconds and the tunnel remote updated;
  * path observer: AF_PACKET taps on the n6 links count, per second, packets to/from UE-pool
    addresses per branch, direction (ul = towards the server, dl = towards the UE), server address
    and protocol. This is the user-plane evidence attributable to one UE and one flow;
  * branch probes: one ICMP echo every 2 s from this server to the PSA end of each N6 link, through that link only
    (SO_BINDTODEVICE). It measures the reachability/RTT of the N6 LINK of a branch, never the end-to-end RTT of a UE;
  * fault guard: enforces the expiry of the lab fault (fault.py) even if the runner died;
  * iperf3 server bound to the first server address.

HTTP (read-only): /health, /v1/status, /v1/path/series, /v1/fault.
"""
import json
import os
import socket
import subprocess
import threading
import time
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import fault
from labnet import in_network, is_ipv4, log, parse_epoch, parse_ipv4, proto_name, resolve_ipv4, run
from ue_probe import echo_request, parse_echo_reply

COMPONENT = 'steering-dn'
ETH_P_ALL = 0x0003
PACKET_OUTGOING = 4
SERIES_MAX_RANGE_S = 1800
SO_BINDTODEVICE = 25
BRANCH_PROBE_INTERVAL_S = 2.0
BRANCH_PROBE_TIMEOUT_S = 1.0
BRANCH_PROBE_KEEP = 60


def load_config(env=None):
    env = os.environ if env is None else env
    branches = json.loads(env.get('STEER_BRANCHES', '[]'))
    names = [b['name'] for b in branches]
    if len(set(names)) != len(names) or not branches:
        raise ValueError('STEER_BRANCHES must list distinct branches')
    for b in branches:
        for key in ('name', 'iface', 'peer', 'addr', 'mark', 'table'):
            if key not in b:
                raise ValueError('branch %s misses %s' % (b.get('name'), key))
    default = env.get('STEER_DEFAULT_BRANCH', branches[0]['name'])
    if default not in names:
        raise ValueError('default branch not configured')
    servers = [a.strip() for a in env.get('STEER_DN_SERVER_ADDRS', '10.10.10.10').split(',') if a.strip()]
    if not servers or not all(is_ipv4(a) for a in servers):
        raise ValueError('STEER_DN_SERVER_ADDRS must be IPv4 addresses')
    return {
        'branches': branches,
        'default_branch': default,
        'servers': servers,
        'ue_pool': env.get('STEER_UE_POOL', '10.66.0.0/16'),
        'http_port': int(env.get('STEER_HTTP_PORT', '9120')),
        'iperf_port': int(env.get('STEER_IPERF_PORT', '5201')),
        'retention_s': int(env.get('STEER_RETENTION_S', '7200')),
    }


class Observer:
    """Per-second packet counters per (branch, direction, ue_ip, server, proto)."""

    def __init__(self, ue_pool, retention_s):
        self.ue_pool = ue_pool
        self.retention_s = retention_s
        self.lock = threading.Lock()
        self.buckets = defaultdict(lambda: defaultdict(lambda: [0, 0]))  # second -> key -> [pkts, bytes]
        self.running = {}

    def account(self, branch, outgoing, packet, now=None):
        parsed = parse_ipv4(packet)
        if parsed is None:
            return False
        src, dst, proto, length = parsed
        if outgoing:
            direction, ue_ip, server = 'dl', dst, src
        else:
            direction, ue_ip, server = 'ul', src, dst
        if not in_network(ue_ip, self.ue_pool):
            return False
        second = int(time.time() if now is None else now)
        with self.lock:
            cell = self.buckets[second][(branch, direction, ue_ip, server, proto_name(proto))]
            cell[0] += 1
            cell[1] += length
            if len(self.buckets) > self.retention_s + 60:
                cutoff = second - self.retention_s
                for old in [s for s in self.buckets if s < cutoff]:
                    del self.buckets[old]
        return True

    def series(self, ue_ip, since, until):
        out = []
        with self.lock:
            for second in sorted(s for s in self.buckets if since <= s <= until):
                branches = {}
                for (branch, direction, ip, server, proto), (pkts, nbytes) in self.buckets[second].items():
                    if ip != ue_ip:
                        continue
                    slot = branches.setdefault(branch, {}).setdefault(direction, {}).setdefault(server, {})
                    cur = slot.setdefault(proto, {'packets': 0, 'bytes': 0})
                    cur['packets'] += pkts
                    cur['bytes'] += nbytes
                if branches:
                    out.append({'t': second, 'branches': branches})
        return out

    def tap(self, branch, iface, stop):
        """Blocking AF_PACKET reader for one tunnel interface (raw IPv4, no link header)."""
        while not stop.is_set():
            try:
                sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
                sock.bind((iface, 0))
                sock.settimeout(1.0)
            except OSError as exc:
                self.running[branch] = False
                log(COMPONENT, 'tap_unavailable', branch=branch, iface=iface, error=str(exc)[:120])
                stop.wait(3)
                continue
            self.running[branch] = True
            log(COMPONENT, 'tap_started', branch=branch, iface=iface)
            try:
                while not stop.is_set():
                    try:
                        data, addr = sock.recvfrom(65535)
                    except socket.timeout:
                        continue
                    self.account(branch, addr[2] == PACKET_OUTGOING, data)
            except OSError as exc:
                log(COMPONENT, 'tap_error', branch=branch, error=str(exc)[:120])
            finally:
                self.running[branch] = False
                sock.close()
            stop.wait(1)


class BranchProber:
    """N6 link reachability per branch: echo to the PSA address of the link, sent through the link interface."""

    def __init__(self, branches):
        self.branches = branches
        self.results = {b['name']: [] for b in branches}
        self.lock = threading.Lock()
        self.ident = os.getpid() & 0xFFFF
        self.seq = 0

    @staticmethod
    def peer_addr(branch):
        net = branch['addr'].split('/')[0]
        a, b, c, d = (int(x) for x in net.split('.'))
        return '%d.%d.%d.%d' % (a, b, c, d - 1)          # PSA side is .1 / .5 / .9, DN side the next address

    def probe_once(self, branch):
        self.seq += 1
        sent = time.time()
        rtt = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
            sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, branch['iface'].encode())
            sock.settimeout(BRANCH_PROBE_TIMEOUT_S)
            t0 = time.monotonic()
            sock.sendto(echo_request(self.ident, self.seq, b'5gim-n6-link'), (self.peer_addr(branch), 0))
            while True:
                data, addr = sock.recvfrom(2048)
                got = parse_echo_reply(data)
                if got and got[0] == self.ident and got[1] == self.seq & 0xFFFF and addr[0] == self.peer_addr(branch):
                    rtt = round((time.monotonic() - t0) * 1000.0, 3)
                    break
        except (OSError, socket.timeout):
            rtt = None
        finally:
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass
        with self.lock:
            res = self.results[branch['name']]
            res.append({'t': round(sent, 3), 'rtt_ms': rtt})
            del res[:-BRANCH_PROBE_KEEP]

    def loop(self, stop):
        while not stop.wait(BRANCH_PROBE_INTERVAL_S):
            for b in self.branches:
                self.probe_once(b)

    def summary(self, name):
        with self.lock:
            res = list(self.results.get(name, []))
        ok = [r for r in res if r['rtt_ms'] is not None]
        last_ok = ok[-1]['t'] if ok else None
        return {'metric': 'N6 link echo RTT (DN server <-> PSA), not a UE end-to-end RTT', 'unit': 'ms',
                'samples': len(res), 'replies': len(ok), 'last_sample_at': res[-1]['t'] if res else None,
                'last_reply_at': last_ok, 'last_rtt_ms': ok[-1]['rtt_ms'] if ok else None,
                'recent': res[-10:]}


class Agent:
    def __init__(self, config):
        self.cfg = config
        self.started_at = time.time()
        self.observer = Observer(config['ue_pool'], config['retention_s'])
        self.peers = {b['name']: {'host': b['peer'], 'ip': None, 'changes': 0, 'resolved_at': None} for b in config['branches']}
        self.setup_ok = False
        self.setup_error = None
        self.stop = threading.Event()
        self.pod_ip = None
        self.prober = BranchProber(config['branches'])

    # ---- static configuration -------------------------------------------------------------------
    def setup(self):
        cfg = self.cfg
        self.pod_ip = run(['hostname', '-i']).stdout.split()[0]
        if run(['ip', 'link', 'show', 'dn0'], check=False).returncode != 0:
            run(['ip', 'link', 'add', 'dn0', 'type', 'dummy'])
        run(['ip', 'link', 'set', 'dn0', 'up'])
        for addr in cfg['servers']:
            run(['ip', 'addr', 'replace', addr + '/32', 'dev', 'dn0'])
        for b in cfg['branches']:
            peer_ip = self._wait_peer(b)
            if run(['ip', 'link', 'show', b['iface']], check=False).returncode == 0:
                run(['ip', 'link', 'set', b['iface'], 'type', 'ipip', 'local', self.pod_ip, 'remote', peer_ip])
            else:
                run(['ip', 'link', 'add', b['iface'], 'type', 'ipip', 'local', self.pod_ip, 'remote', peer_ip])
            run(['ip', 'addr', 'replace', b['addr'], 'dev', b['iface']])
            run(['ip', 'link', 'set', b['iface'], 'up'])
            run(['ip', 'route', 'replace', cfg['ue_pool'], 'dev', b['iface'], 'table', str(b['table'])])
            prio = str(100 + int(b['mark']))
            while run(['ip', 'rule', 'del', 'priority', prio], check=False).returncode == 0:
                pass
            run(['ip', 'rule', 'add', 'priority', prio, 'fwmark', str(b['mark']), 'table', str(b['table'])])
        default_iface = next(b['iface'] for b in cfg['branches'] if b['name'] == cfg['default_branch'])
        run(['ip', 'route', 'replace', cfg['ue_pool'], 'dev', default_iface])
        self._mangle()
        self.setup_ok = True
        log(COMPONENT, 'setup_done', pod_ip=self.pod_ip, branches=[b['name'] for b in cfg['branches']],
            servers=cfg['servers'], ue_pool=cfg['ue_pool'], default_branch=cfg['default_branch'])

    def _mangle(self):
        for chain, hook in (('STEERDN_PRE', 'PREROUTING'), ('STEERDN_OUT', 'OUTPUT')):
            if run(['iptables', '-t', 'mangle', '-L', chain, '-n'], check=False).returncode != 0:
                run(['iptables', '-t', 'mangle', '-N', chain])
            run(['iptables', '-t', 'mangle', '-F', chain])
            while run(['iptables', '-t', 'mangle', '-D', hook, '-j', chain], check=False).returncode == 0:
                pass
            run(['iptables', '-t', 'mangle', '-A', hook, '-j', chain])
        for b in self.cfg['branches']:
            run(['iptables', '-t', 'mangle', '-A', 'STEERDN_PRE', '-i', b['iface'], '-j', 'MARK', '--set-mark', str(b['mark'])])
            run(['iptables', '-t', 'mangle', '-A', 'STEERDN_PRE', '-i', b['iface'], '-j', 'CONNMARK', '--save-mark'])
        run(['iptables', '-t', 'mangle', '-A', 'STEERDN_OUT', '-j', 'CONNMARK', '--restore-mark'])

    def _wait_peer(self, branch):
        while not self.stop.is_set():
            ip = resolve_ipv4(branch['peer'])
            if ip:
                peer = self.peers[branch['name']]
                peer.update(ip=ip, resolved_at=time.time())
                return ip
            log(COMPONENT, 'peer_unresolved', branch=branch['name'], host=branch['peer'])
            self.stop.wait(3)
        raise RuntimeError('stopped')

    # ---- loops ------------------------------------------------------------------------------------
    def maintain(self):
        while not self.stop.wait(5):
            for b in self.cfg['branches']:
                ip = resolve_ipv4(b['peer'])
                peer = self.peers[b['name']]
                if ip and ip != peer['ip']:
                    try:
                        run(['ip', 'link', 'set', b['iface'], 'type', 'ipip', 'local', self.pod_ip, 'remote', ip])
                        log(COMPONENT, 'peer_changed', branch=b['name'], old=peer['ip'], new=ip)
                        peer.update(ip=ip, changes=peer['changes'] + 1, resolved_at=time.time())
                    except RuntimeError as exc:
                        log(COMPONENT, 'peer_update_failed', branch=b['name'], error=str(exc)[:160])
            fault.guard_once()

    def iperf(self):
        while not self.stop.is_set():
            proc = None
            try:
                proc = subprocess.Popen(['iperf3', '-s', '-B', self.cfg['servers'][0], '-p', str(self.cfg['iperf_port']), '--forceflush'],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                log(COMPONENT, 'iperf3_started', bind=self.cfg['servers'][0], port=self.cfg['iperf_port'])
                while proc.poll() is None and not self.stop.is_set():
                    self.stop.wait(1)
            finally:
                if proc and proc.poll() is None:
                    proc.terminate()
            self.stop.wait(2)

    def status(self):
        return {
            'component': COMPONENT,
            'started_at': self.started_at,
            'now': time.time(),
            'setup_ok': self.setup_ok,
            'setup_error': self.setup_error,
            'pod_ip': self.pod_ip,
            'servers': self.cfg['servers'],
            'ue_pool': self.cfg['ue_pool'],
            'default_branch': self.cfg['default_branch'],
            'return_routing': 'ingress-symmetric (CONNMARK per branch, fwmark policy tables)',
            'branches': [{'name': b['name'], 'dnai': b.get('dnai'), 'iface': b['iface'], 'peer_host': b['peer'],
                          'peer_ip': self.peers[b['name']]['ip'], 'peer_changes': self.peers[b['name']]['changes'],
                          'tap_running': bool(self.observer.running.get(b['name'])),
                          'n6_link_probe': self.prober.summary(b['name'])} for b in self.cfg['branches']],
        }

    def start(self):
        fault.guard_once()
        while not self.stop.is_set():
            try:
                self.setup()
                break
            except Exception as exc:
                self.setup_error = str(exc)[:300]
                log(COMPONENT, 'setup_failed', error=self.setup_error)
                self.stop.wait(5)
        self.setup_error = None
        for b in self.cfg['branches']:
            threading.Thread(target=self.observer.tap, args=(b['name'], b['iface'], self.stop), daemon=True).start()
        threading.Thread(target=self.maintain, daemon=True).start()
        threading.Thread(target=self.iperf, daemon=True).start()
        threading.Thread(target=self.prober.loop, args=(self.stop,), daemon=True).start()


def make_handler(agent):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'steering-dn'

        def log_message(self, *args):
            return

        def _json(self, code, body):
            data = json.dumps(body, sort_keys=True, default=str).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            url = urlparse(self.path)
            query = parse_qs(url.query)
            if url.path == '/health':
                return self._json(200 if agent.setup_ok else 503, {'status': 'ok' if agent.setup_ok else 'not_ready'})
            if url.path == '/v1/status':
                return self._json(200, agent.status())
            if url.path == '/v1/fault':
                return self._json(200, fault.status())
            if url.path == '/v1/path/series':
                return self._series(query)
            return self._json(404, {'error': 'not_found'})

        def _series(self, query):
            ue_ip = (query.get('ue_ip') or [''])[0]
            if not is_ipv4(ue_ip) or not in_network(ue_ip, agent.cfg['ue_pool']):
                return self._json(400, {'error': 'ue_ip must be an IPv4 address of the experimental UE pool'})
            now = time.time()
            try:
                until = parse_epoch((query.get('until') or [None])[0], now)
                since = parse_epoch((query.get('since') or [None])[0], until - 60)
            except ValueError:
                return self._json(400, {'error': 'since/until must be epoch seconds'})
            if until < since or until - since > SERIES_MAX_RANGE_S:
                return self._json(400, {'error': 'range must be 0..%d s' % SERIES_MAX_RANGE_S})
            return self._json(200, {'ue_ip': ue_ip, 'since': since, 'until': until, 'now': now, 'servers': agent.cfg['servers'],
                                    'branches': [b['name'] for b in agent.cfg['branches']],
                                    'tap_running': {b['name']: bool(agent.observer.running.get(b['name'])) for b in agent.cfg['branches']},
                                    'seconds': agent.observer.series(ue_ip, int(since), int(until))})

        def do_POST(self):
            self._json(405, {'error': 'read_only'})

        do_PUT = do_DELETE = do_PATCH = do_POST

    return Handler


def main():
    agent = Agent(load_config())
    server = ThreadingHTTPServer(('0.0.0.0', agent.cfg['http_port']), make_handler(agent))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(COMPONENT, 'http_listening', port=agent.cfg['http_port'])
    agent.start()
    agent.stop.wait()


if __name__ == '__main__':
    main()
