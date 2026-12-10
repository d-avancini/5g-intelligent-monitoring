"""UE-side RTT probe of the traffic-steering experiment (steering/README.md, "Measurements and criterion").

Runs as a sidecar of a UE simulator pod, i.e. in the UE's network namespace, and measures the ICMP echo
round-trip time UE -> application server THROUGH THE PDU SESSION: the raw socket is bound to the
PDU-session interface (SO_BINDTODEVICE) and to the PDU address, so a sample never travels on the pod's
CNI interface. It is not the CNI RTT, not an SBI/HTTP latency and not iperf3 latency. With PROBE_UE_POOL
the interface is the uesimtun* one whose address is in that pool (the PDU session of the steered slice,
followed when the session is re-established); otherwise PROBE_IFACE.

  * one echo request per second, sent at epoch-aligned instants (x.500 s), so a 20 s window
    aligned on the epoch holds exactly 20 sends unless the probe was not running;
  * a sample is (seq, ue_ip, sent_at, rtt_ms) with rtt_ms = null when no reply arrived within
    PROBE_TIMEOUT_MS (a late reply is counted apart and never turned into a sample);
  * the probe stores raw samples only; windows, percentiles and validity are computed by the
    semantic layer (analytics-service), which never receives a summary it cannot recompute;
  * with PROBE_ON_DEMAND=1 it sends only while a demand lease is held: the steering controller renews it while a control
    is active on the slice, so with no control the slice carries no probe traffic (the echoes are real user-plane traffic:
    always on, they would weigh on the UPF throughput and on the NWDAF samples of the slice).

HTTP: /health, /v1/status, /v1/samples?since=&until= (read-only); PUT /v1/demand {"ttl_s": 0..PROBE_DEMAND_MAX_TTL_S}
with the bearer token of the Secret steering-probe-demand: send for the next ttl_s seconds (0 stops at once). The lease is
the only write and it can only start or stop the echoes of this probe.
"""
import hmac
import json
import os
import random
import socket
import struct
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from labnet import iface_in_network, iface_ipv4, is_ipv4, log, parse_epoch

COMPONENT = 'steering-ue-probe'
SO_BINDTODEVICE = 25
SAMPLES_MAX_RANGE_S = 3600


def checksum(data):
    if len(data) % 2:
        data += b'\0'
    total = sum(struct.unpack('!%dH' % (len(data) // 2), data))
    total = (total >> 16) + (total & 0xFFFF)
    total += total >> 16
    return (~total) & 0xFFFF


def echo_request(ident, seq, payload):
    header = struct.pack('!BBHHH', 8, 0, 0, ident, seq & 0xFFFF)
    csum = checksum(header + payload)
    return struct.pack('!BBHHH', 8, 0, csum, ident, seq & 0xFFFF) + payload


def parse_echo_reply(packet):
    """(ident, seq16) of an ICMP echo reply carried in a raw IPv4 packet, else None."""
    if len(packet) < 20:
        return None
    ihl = (packet[0] & 0x0F) * 4
    icmp = packet[ihl:ihl + 8]
    if len(icmp) < 8:
        return None
    icmp_type, code, _, ident, seq = struct.unpack('!BBHHH', icmp)
    if icmp_type != 0 or code != 0:
        return None
    return ident, seq


class Probe:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.target = env.get('PROBE_TARGET', '10.10.10.10')
        if not is_ipv4(self.target):
            raise ValueError('PROBE_TARGET must be IPv4')
        self.iface = env.get('PROBE_IFACE', 'uesimtun0')
        self.ue_pool = env.get('PROBE_UE_POOL') or None
        self.interval_s = float(env.get('PROBE_INTERVAL_S', '1'))
        self.timeout_ms = int(env.get('PROBE_TIMEOUT_MS', '1000'))
        self.retention_s = int(env.get('PROBE_RETENTION_S', '21600'))
        self.http_port = int(env.get('PROBE_HTTP_PORT', '9110'))
        self.on_demand = str(env.get('PROBE_ON_DEMAND', '0')).strip() == '1'
        self.demand_max_ttl_s = int(env.get('PROBE_DEMAND_MAX_TTL_S', '120'))
        self.demand_token = _read_secret(env.get('PROBE_DEMAND_TOKEN_FILE', '/app/demand/token'))
        self.demand_until = 0.0
        self.ident = random.randint(1, 0xFFFE)
        self.samples = deque()
        self.pending = {}
        self.lock = threading.Lock()
        self.seq = 0
        self.ue_ip = None
        self.started_at = time.time()
        self.late_replies = 0
        self.send_errors = 0
        self.ip_changes = 0
        self.sock = None
        self.stop = threading.Event()

    # ---- demand lease -----------------------------------------------------------------------------
    def sending(self, now=None):
        return not self.on_demand or (now if now is not None else time.time()) < self.demand_until

    def lease(self, authorization, ttl_s, now=None):
        """(http status, body). Constant-time token check; a probe without a token refuses every lease."""
        if not self.on_demand:
            return 409, {'error': 'not_on_demand'}
        given = authorization[7:] if isinstance(authorization, str) and authorization.startswith('Bearer ') else ''
        if not self.demand_token or not hmac.compare_digest(given.encode(), self.demand_token.encode()):
            return 401, {'error': 'unauthorized'}
        if type(ttl_s) is not int or not 0 <= ttl_s <= self.demand_max_ttl_s:
            return 400, {'error': 'ttl_s must be an integer 0..%d' % self.demand_max_ttl_s}
        now = time.time() if now is None else now
        was = self.sending(now)
        self.demand_until = now + ttl_s
        if was != self.sending(now):
            log(COMPONENT, 'demand', sending=self.sending(now), ttl_s=ttl_s)
        return 200, {'sending': self.sending(now), 'demand_until': self.demand_until}

    # ---- socket ---------------------------------------------------------------------------------
    def _open(self, ue_ip):
        sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
        sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, self.iface.encode())
        sock.bind((ue_ip, 0))
        sock.settimeout(0.2)
        return sock

    def _ensure_socket(self):
        if self.ue_pool:
            iface, ip = iface_in_network(self.ue_pool)
            if iface is None:
                return False
            if iface != self.iface:
                log(COMPONENT, 'ue_interface', iface=iface, previous=self.iface)
                if self.sock:
                    self.sock.close()
                    self.sock = None
                self.iface = iface
                self.ue_ip = None
        else:
            ip = iface_ipv4(self.iface)
        if ip is None:
            return False
        if ip != self.ue_ip:
            if self.sock:
                self.sock.close()
            if self.ue_ip is not None:
                self.ip_changes += 1
            log(COMPONENT, 'ue_address', iface=self.iface, ue_ip=ip, previous=self.ue_ip)
            self.ue_ip = ip
            self.sock = self._open(ip)
        return True

    # ---- loops ----------------------------------------------------------------------------------
    def sender(self):
        while not self.stop.is_set():
            now = time.time()
            next_at = int(now) + 0.5 if now - int(now) < 0.5 else int(now) + 1.5
            self.stop.wait(max(0.0, next_at - time.time()))
            self._expire(time.monotonic())
            if not self.sending():
                continue
            try:
                if not self._ensure_socket():
                    continue
            except OSError as exc:
                log(COMPONENT, 'socket_error', error=str(exc)[:160])
                self.sock = None
                self.ue_ip = None
                continue
            self.seq += 1
            seq = self.seq
            sent_wall = time.time()
            sent_mono = time.monotonic()
            try:
                self.sock.sendto(echo_request(self.ident, seq, struct.pack('!Q', seq) + b'5gim-steer' * 2), (self.target, 0))
            except OSError:
                self.send_errors += 1
                self._record(seq, sent_wall, None, 'send_error')
                continue
            with self.lock:
                self.pending[seq & 0xFFFF] = (seq, sent_wall, sent_mono, self.ue_ip)

    def receiver(self):
        while not self.stop.is_set():
            sock = self.sock
            if sock is None:
                self.stop.wait(0.2)
                continue
            try:
                data, addr = sock.recvfrom(2048)
            except (socket.timeout, OSError):
                continue
            recv_mono = time.monotonic()
            parsed = parse_echo_reply(data)
            if parsed is None or parsed[0] != self.ident or addr[0] != self.target:
                continue
            with self.lock:
                entry = self.pending.pop(parsed[1], None)
            if entry is None:
                self.late_replies += 1
                continue
            seq, sent_wall, sent_mono, ue_ip = entry
            rtt_ms = (recv_mono - sent_mono) * 1000.0
            if rtt_ms > self.timeout_ms:
                self.late_replies += 1
                self._record(seq, sent_wall, None, 'timeout', ue_ip)
            else:
                self._record(seq, sent_wall, round(rtt_ms, 3), 'ok', ue_ip)

    def _expire(self, now_mono):
        expired = []
        with self.lock:
            for key, (seq, sent_wall, sent_mono, ue_ip) in list(self.pending.items()):
                if (now_mono - sent_mono) * 1000.0 > self.timeout_ms:
                    expired.append((seq, sent_wall, ue_ip))
                    del self.pending[key]
        for seq, sent_wall, ue_ip in expired:
            self._record(seq, sent_wall, None, 'timeout', ue_ip)

    def _record(self, seq, sent_wall, rtt_ms, status, ue_ip=None):
        sample = {'seq': seq, 'ue_ip': ue_ip or self.ue_ip, 'sent_at': round(sent_wall, 6), 'rtt_ms': rtt_ms, 'status': status}
        with self.lock:
            self.samples.append(sample)
            cutoff = time.time() - self.retention_s
            while self.samples and self.samples[0]['sent_at'] < cutoff:
                self.samples.popleft()

    def samples_between(self, since, until):
        with self.lock:
            return sorted((s for s in self.samples if since <= s['sent_at'] < until), key=lambda s: s['seq'])

    def status(self):
        with self.lock:
            last = self.samples[-1]['sent_at'] if self.samples else None
            total = len(self.samples)
        return {'component': COMPONENT, 'method': 'icmp-echo, raw socket bound to %s and to the PDU address' % self.iface,
                'metric': 'rtt (round trip) UE -> server through the PDU session', 'unit': 'ms', 'target': self.target,
                'iface': self.iface, 'ue_pool': self.ue_pool, 'ue_ip': self.ue_ip, 'interval_s': self.interval_s, 'timeout_ms': self.timeout_ms,
                'mode': 'on-demand' if self.on_demand else 'continuous', 'sending': self.sending(),
                'demand_until': self.demand_until if self.on_demand else None,
                'send_schedule': 'epoch-aligned, x.500 s', 'started_at': self.started_at, 'now': time.time(),
                'samples_retained': total, 'last_sample_sent_at': last, 'late_replies': self.late_replies,
                'send_errors': self.send_errors, 'ue_ip_changes': self.ip_changes}

    def start(self):
        threading.Thread(target=self.sender, daemon=True).start()
        threading.Thread(target=self.receiver, daemon=True).start()


def make_handler(probe):
    class Handler(BaseHTTPRequestHandler):
        server_version = 'steering-ue-probe'

        def log_message(self, *args):
            return

        def _json(self, code, body):
            data = json.dumps(body, sort_keys=True).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            url = urlparse(self.path)
            query = parse_qs(url.query)
            if url.path == '/health':
                return self._json(200, {'status': 'ok'})
            if url.path == '/v1/status':
                return self._json(200, probe.status())
            if url.path == '/v1/samples':
                now = time.time()
                try:
                    until = parse_epoch((query.get('until') or [None])[0], now)
                    since = parse_epoch((query.get('since') or [None])[0], until - 300)
                except ValueError:
                    return self._json(400, {'error': 'since/until must be epoch seconds'})
                if until < since or until - since > SAMPLES_MAX_RANGE_S:
                    return self._json(400, {'error': 'range must be 0..%d s' % SAMPLES_MAX_RANGE_S})
                return self._json(200, {'since': since, 'until': until, 'now': now, 'target': probe.target, 'iface': probe.iface,
                                        'ue_ip': probe.ue_ip, 'timeout_ms': probe.timeout_ms, 'interval_s': probe.interval_s,
                                        'samples': probe.samples_between(since, until)})
            return self._json(404, {'error': 'not_found'})

        def do_PUT(self):
            if urlparse(self.path).path != '/v1/demand':
                return self._json(405, {'error': 'read_only'})
            try:
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(min(length, 1024)) or b'{}') if 0 < length <= 1024 else None
            except ValueError:
                body = None
            if not isinstance(body, dict):
                return self._json(400, {'error': 'JSON body {"ttl_s": n} required'})
            return self._json(*probe.lease(self.headers.get('Authorization'), body.get('ttl_s')))

        def do_POST(self):
            self._json(405, {'error': 'read_only'})

        do_DELETE = do_PATCH = do_POST

    return Handler


def _read_secret(path):
    try:
        with open(path) as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def main():
    probe = Probe()
    if probe.on_demand and not probe.demand_token:
        log(COMPONENT, 'demand_token_missing', path=os.environ.get('PROBE_DEMAND_TOKEN_FILE', '/app/demand/token'))
    probe.start()
    server = ThreadingHTTPServer(('0.0.0.0', probe.http_port), make_handler(probe))
    log(COMPONENT, 'http_listening', port=probe.http_port, target=probe.target, iface=probe.iface,
        mode='on-demand' if probe.on_demand else 'continuous')
    server.serve_forever()


if __name__ == '__main__':
    main()
