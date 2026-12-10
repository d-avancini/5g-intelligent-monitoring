#!/usr/bin/env python3
"""M3.6.5 real-usage capture sidecar for OAI UPF v2.2.1.

WHY THIS EXISTS: OAI SMF v2.2.1 has fully native, working PFCP Usage
Reporting Rule (URR) code (smf_procedure.cpp creates a CREATE_URR IE when
`enable_usage_reporting: yes`; smf_context.cpp parses an incoming Session
Report Request's volume_measurement and forwards it as a QOS_MON
EventExposure notification) -- but OAI UPF v2.2.1's dataplane (both the
simpleswitch build used here, enable_bpf_datapath: no, and the BPF/XDP one)
never actually implements volume measurement: `grep -r volume_measurement`
across the whole UPF source tree (this exact vendored commit) returns
nothing. Empirically confirmed too: with enable_usage_reporting: yes and a
real 40-packet/1200-byte ping burst through uesimtun0, neither SMF nor UPF
ever logged a Usage Report or Session Report Request. So there is no native
per-UE usage source anywhere in OAI Core v2.2.1 (Category A and Category B
both ruled out -- see nwdaf/README.md).

This is Category C: real usage, observed the only way it's actually
available -- passively capturing real GTP-U traffic on the UPF's own
network interface (the UPF pod's netns; this sidecar shares it, same as the
upstream tcpdump sidecar it replaces) and decapsulating each G-PDU packet
to read the INNER IP packet's real length and the UE's real IP address (the
inner source address for uplink, inner destination for downlink). No
counter is invented: every byte/packet counted here corresponds to a real
captured packet that actually crossed the UPF's N3 interface.

This process does only two things: capture+count, and serve the counters
over plain HTTP. It has no SUPI/Mongo/QOS_MON knowledge at all -- that
correlation and mapping lives in nwdaf/adapter/collectors/
oai_usage.py (OAIUsageCollector), which polls this sidecar's /counters
endpoint from across namespaces. Kept deliberately dumb and stateless data-relative-to-its-own-start (counters reset to 0 whenever this
process restarts) so the one place that needs to reason about delta/reset
safety is the collector, matching the project's usual pattern of one
component owning that responsibility.
"""
import ipaddress
import json
import os
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# The DNN pool configured for this lab (core/oai/values.yaml + the chart config.yaml);
# used only to tell "this inner IP belongs to a UE on this UPF" apart from
# any other inner IP that might theoretically appear (e.g. malformed/other
# traffic) -- not to invent an identity, just to filter to real UE traffic.
UE_POOL = ipaddress.ip_network(os.getenv("UE_POOL_CIDR", "10.70.0.0/16"))
GTPU_PORT = 2152
PORT = int(os.getenv("CAPTURE_PORT", "9999"))

lock = threading.Lock()
counters = {}  # ip -> {"ul_bytes":int, "ul_packets":int, "dl_bytes":int, "dl_packets":int}
started_at = time.time()


def bump(ip, direction, nbytes):
    with lock:
        entry = counters.setdefault(ip, {"ul_bytes": 0, "ul_packets": 0, "dl_bytes": 0, "dl_packets": 0})
        entry[direction + "_bytes"] += nbytes
        entry[direction + "_packets"] += 1


def parse_gtpu_inner_ip(payload):
    """payload is the UDP payload starting at the GTP-U header. Returns
    (inner_src, inner_dst, inner_total_len) or None if not a parseable
    IPv4-in-GTP-U G-PDU packet."""
    if len(payload) < 8:
        return None
    flags, msg_type = payload[0], payload[1]
    if msg_type != 0xFF:  # G-PDU only; control-plane GTP-U messages carry no user data
        return None
    header_len = 8
    if flags & 0x07:  # any of E/S/PN set -> 4 extra bytes (seq, npdu, next-ext-type)
        header_len += 4
        if len(payload) < header_len:
            return None
        next_ext = payload[11]
        # Walk any chained extension headers (each: 1 length-word (4-octet units) + data + next-type byte).
        while next_ext != 0:
            if len(payload) < header_len + 1:
                return None
            ext_len_words = payload[header_len]
            ext_total = max(ext_len_words * 4, 4)
            if len(payload) < header_len + ext_total:
                return None
            next_ext = payload[header_len + ext_total - 1]
            header_len += ext_total
    # The inner IP header's own Total Length field (below) is the real,
    # authoritative packet size -- no need to also trust the GTP-U Length
    # field to slice the buffer; just make sure enough bytes were captured
    # to read the header.
    inner = payload[header_len:]
    if len(inner) < 20:
        return None
    version = inner[0] >> 4
    if version != 4:
        return None  # IPv6-inner not handled; this lab's DNN pool is IPv4-only
    total_len = struct.unpack("!H", inner[2:4])[0]
    src = socket.inet_ntoa(inner[12:16])
    dst = socket.inet_ntoa(inner[16:20])
    return src, dst, (total_len if total_len else len(inner))


def capture_loop():
    # AF_PACKET/SOCK_RAW with ETH_P_ALL (0x0003) captures every interface in
    # this netns (the UPF pod's N3-facing interface included) without
    # needing to name one -- same "-i any" scope the upstream tcpdump
    # sidecar it replaces used, same pre-existing privileged securityContext
    # (chart default, unchanged by this milestone) that already made that
    # capture possible.
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
    while True:
        try:
            frame, _ = sock.recvfrom(65535)
        except OSError:
            continue
        if len(frame) < 14 + 20 + 8:
            continue
        eth_type = struct.unpack("!H", frame[12:14])[0]
        if eth_type != 0x0800:  # IPv4 only
            continue
        ip_hdr = frame[14:]
        ihl = (ip_hdr[0] & 0x0F) * 4
        if len(ip_hdr) < ihl + 8 or ip_hdr[9] != 17:  # UDP only
            continue
        udp_hdr = ip_hdr[ihl:ihl + 8]
        sport, dport = struct.unpack("!HH", udp_hdr[0:4])
        if GTPU_PORT not in (sport, dport):
            continue
        parsed = parse_gtpu_inner_ip(ip_hdr[ihl + 8:])
        if not parsed:
            continue
        src, dst, total_len = parsed
        try:
            src_ip, dst_ip = ipaddress.ip_address(src), ipaddress.ip_address(dst)
        except ValueError:
            continue
        if src_ip in UE_POOL:
            bump(src, "ul", total_len)
        elif dst_ip in UE_POOL:
            bump(dst, "dl", total_len)


def render_prometheus():
    """Aggregate (sum across every UE) UL/DL byte/packet counters, in Prometheus text exposition format.
    Only an aggregate is exposed -- never one series per UE IP -- because a per-UE label here would be
    exactly the high-cardinality, UE-identifying label observability/README.md's Milestone 2 forbids. These are
    the same real, cumulative (monotonic since `started_at`, reset only if this pod restarts) counters
    /counters already serves in JSON to the NWDAF usage bridge; this is a second, read-only view of the
    same in-memory state, not a new measurement."""
    with lock:
        ul_bytes = sum(c["ul_bytes"] for c in counters.values())
        dl_bytes = sum(c["dl_bytes"] for c in counters.values())
        ul_packets = sum(c["ul_packets"] for c in counters.values())
        dl_packets = sum(c["dl_packets"] for c in counters.values())
        ue_count = len(counters)
    lines = [
        '# HELP fiveg_upf_uplink_bytes_total Real GTP-U uplink bytes captured on the UPF N3 interface, summed across every UE (core="oai").',
        '# TYPE fiveg_upf_uplink_bytes_total counter',
        'fiveg_upf_uplink_bytes_total{core="oai"} %d' % ul_bytes,
        '# HELP fiveg_upf_downlink_bytes_total Real GTP-U downlink bytes captured on the UPF N3 interface, summed across every UE (core="oai").',
        '# TYPE fiveg_upf_downlink_bytes_total counter',
        'fiveg_upf_downlink_bytes_total{core="oai"} %d' % dl_bytes,
        '# HELP fiveg_upf_uplink_packets_total Real GTP-U uplink packets captured, summed across every UE (core="oai").',
        '# TYPE fiveg_upf_uplink_packets_total counter',
        'fiveg_upf_uplink_packets_total{core="oai"} %d' % ul_packets,
        '# HELP fiveg_upf_downlink_packets_total Real GTP-U downlink packets captured, summed across every UE (core="oai").',
        '# TYPE fiveg_upf_downlink_packets_total counter',
        'fiveg_upf_downlink_packets_total{core="oai"} %d' % dl_packets,
        '# HELP fiveg_upf_capture_ue_count Number of distinct UE IPs this sidecar has counted traffic for since it started (not a registration count).',
        '# TYPE fiveg_upf_capture_ue_count gauge',
        'fiveg_upf_capture_ue_count{core="oai"} %d' % ue_count,
    ]
    return ('\n'.join(lines) + '\n').encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/counters":
            with lock:
                body = json.dumps({"since": started_at, "counters": counters}).encode()
            content_type = "application/json"
        elif self.path == "/metrics":
            body = render_prometheus()
            content_type = "text/plain; version=0.0.4"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    threading.Thread(target=capture_loop, daemon=True).start()
    print(f"[capture] listening on :{PORT}/counters, UE pool {UE_POOL}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
