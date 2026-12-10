"""Shared helpers of the traffic-steering LAB components (steering/README.md).

These components measure and exercise the traffic steering of slice 1 on the lab's free5GC core: the DN test server with its
per-branch taps (dn_agent.py, Deployment lab-dn), the controlled fault injector (fault.py) and the UE-side RTT probe
(ue_probe.py, sidecar of the UE simulators). None of them is reachable by the LLM agent, the MCP Server or the steering
controller as a command surface: their HTTP APIs are read-only and the fault injector is a CLI run by the operator's runner.
"""
import ipaddress
import json
import socket
import struct
import subprocess
import sys
import time

VERSION = '1.4.0'
PROTO_NAMES = {1: 'icmp', 6: 'tcp', 17: 'udp'}


def log(component, event, **fields):
    """One structured JSON line on stdout (never payloads)."""
    rec = {'ts': time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime()) + 'Z', 'logger': component, 'event': event}
    rec.update(fields)
    sys.stdout.write(json.dumps(rec, sort_keys=True, default=str) + '\n')
    sys.stdout.flush()


def run(argv, check=True, timeout=10):
    """Run a fixed argv (never through a shell) and return the CompletedProcess."""
    if not isinstance(argv, (list, tuple)) or not all(isinstance(a, str) for a in argv):
        raise TypeError('argv must be a list of strings')
    proc = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout)
    if check and proc.returncode != 0:
        raise RuntimeError('%s failed (%d): %s' % (' '.join(argv), proc.returncode, proc.stderr.strip()[:300]))
    return proc


def resolve_ipv4(host):
    """First IPv4 address of a DNS name, or None."""
    try:
        infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        return None
    for info in infos:
        return info[4][0]
    return None


def iface_in_network(network, prefix='uesimtun'):
    """(interface, IPv4) of the first interface named prefix* whose address is in `network`, or (None, None). A UE simulator
    names its PDU-session interfaces in establishment order, so the slice of uesimtun0 is not fixed: the address decides."""
    proc = run(['ip', '-4', '-j', 'addr', 'show'], check=False)
    if proc.returncode != 0:
        return None, None
    try:
        data = json.loads(proc.stdout or '[]')
    except ValueError:
        return None, None
    for link in sorted(data, key=lambda x: x.get('ifname') or ''):
        name = link.get('ifname') or ''
        if not name.startswith(prefix):
            continue
        for addr in link.get('addr_info', []):
            if addr.get('family') == 'inet' and addr.get('local') and in_network(addr['local'], network):
                return name, addr['local']
    return None, None


def iface_ipv4(name):
    """IPv4 address assigned to an interface, or None (iface missing or without address)."""
    proc = run(['ip', '-4', '-j', 'addr', 'show', 'dev', name], check=False)
    if proc.returncode != 0:
        return None
    try:
        data = json.loads(proc.stdout or '[]')
    except ValueError:
        return None
    for link in data:
        for addr in link.get('addr_info', []):
            if addr.get('family') == 'inet' and addr.get('local'):
                return addr['local']
    return None


def parse_ipv4(packet):
    """(src, dst, proto, total_length) of a raw IPv4 packet, or None if it is not IPv4."""
    if len(packet) < 20:
        return None
    version_ihl = packet[0]
    if version_ihl >> 4 != 4 or (version_ihl & 0x0F) < 5:
        return None
    total_length = struct.unpack('!H', packet[2:4])[0]
    proto = packet[9]
    src = socket.inet_ntoa(packet[12:16])
    dst = socket.inet_ntoa(packet[16:20])
    return src, dst, proto, total_length


def proto_name(proto):
    return PROTO_NAMES.get(proto, 'other')


def in_network(address, network):
    try:
        return ipaddress.ip_address(address) in ipaddress.ip_network(network)
    except ValueError:
        return False


def is_ipv4(text):
    try:
        return isinstance(ipaddress.ip_address(text), ipaddress.IPv4Address)
    except ValueError:
        return False


def parse_epoch(text, default=None):
    """A query-string epoch in seconds (int or float), bounded to a sane range, else ValueError."""
    if text is None or text == '':
        return default
    value = float(text)
    if not (1.5e9 <= value <= 4.5e9):
        raise ValueError('epoch out of range')
    return value
