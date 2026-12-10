#!/usr/bin/env python3
"""Operator runner of the LAB fault injector of the traffic steering of slice 1 (steering/README.md,
"Laboratory fault injection"). Separate from the agent: the LLM agent, the MCP Server and the steering controller cannot reach it.

    steering/steering-fault.py apply  --delay-ms 40 --ttl-s 600 [--run-id ID] [--hold]      # edge-1 slower (criterion)
    steering/steering-fault.py apply  --edge2-unavailable --ttl-s 300 [--run-id ID] [--hold] # edge-2 down (negative test)
    steering/steering-fault.py remove [--branch edge-1|edge-2] [--reason manual|runner-cleanup|runner-finished]
    steering/steering-fault.py status

It only runs services/steering-lab/fault.py inside the DN test pod lab-dn (namespace free5gc) with fixed arguments: branch
edge-1 with a bounded delay (interface n6-edge1) or branch edge-2 with loss 100 % (interface n6-edge2), downlink
direction, a mandatory TTL, one fault at a time. The in-pod guard of dn_agent.py removes the qdisc at expiry even if this
runner dies. With --hold the runner stays in the foreground until the TTL and removes the fault on exit, Ctrl-C or SIGTERM.

Manual recovery if both this runner and the guard fail (the qdisc lives in the lab-dn pod's network namespace only):
    scripts/kubectl.sh -n free5gc exec deploy/lab-dn -- tc qdisc del dev n6-edge1 root handle 5e57:   (n6-edge2 likewise)
or delete the DN pod (scripts/kubectl.sh -n free5gc delete pod -l app=lab-dn): its network namespace and the qdisc
disappear with it, and the Deployment recreates the DN server without any fault.
"""
import argparse
import json
import signal
import subprocess
import sys
import time
from pathlib import Path

R = Path(__file__).resolve().parents[1]
KUBECTL = str(R / 'scripts/kubectl.sh')
NS = 'free5gc'


def dn_pod():
    r = subprocess.run([KUBECTL, '-n', NS, 'get', 'pods', '-l', 'app=lab-dn', '--field-selector', 'status.phase=Running',
                        '-o', 'jsonpath={.items[*].metadata.name}'], capture_output=True, text=True, timeout=30)
    pods = r.stdout.split()
    if r.returncode != 0 or len(pods) != 1:
        raise RuntimeError('expected exactly one running DN test pod in %s, found %r' % (NS, pods))
    return pods[0]


def fault(*args, timeout=30):
    """Runs fault.py in the DN pod; returns its JSON output (fault.py prints one JSON object)."""
    r = subprocess.run([KUBECTL, '-n', NS, 'exec', dn_pod(), '-c', 'dn', '--', 'python', 'fault.py', *args],
                       capture_output=True, text=True, timeout=timeout)
    out = r.stdout.strip().splitlines()
    try:
        data = json.loads(out[-1]) if out else {}
    except ValueError:
        data = {'raw': r.stdout[-400:]}
    if r.returncode != 0:
        raise RuntimeError('fault.py %s failed (rc=%d): %s %s' % (args[0], r.returncode, r.stderr.strip()[-400:], data))
    return data


def apply(delay_ms, ttl_s, run_id=''):
    return fault('apply', '--branch', 'edge-1', '--delay-ms', str(int(delay_ms)), '--ttl-s', str(int(ttl_s)), '--run-id', run_id)


def edge2_unavailable(ttl_s, run_id=''):
    return fault('apply', '--branch', 'edge-2', '--loss-pct', '100', '--ttl-s', str(int(ttl_s)), '--run-id', run_id)


def remove(reason='manual', branch=None):
    return fault('remove', '--reason', reason, *(['--branch', branch] if branch else []))


def status():
    return fault('status')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest='cmd', required=True)
    a = sub.add_parser('apply')
    kind = a.add_mutually_exclusive_group(required=True)
    kind.add_argument('--delay-ms', type=int)
    kind.add_argument('--edge2-unavailable', action='store_true')
    a.add_argument('--ttl-s', type=int, required=True)
    a.add_argument('--run-id', default='')
    a.add_argument('--hold', action='store_true', help='stay in the foreground until the TTL and remove the fault on exit')
    r = sub.add_parser('remove')
    r.add_argument('--reason', default='manual', choices=['manual', 'runner-cleanup', 'runner-finished'])
    r.add_argument('--branch', choices=['edge-1', 'edge-2'], help='remove only the fault of this branch (default: every fault)')
    sub.add_parser('status')
    args = ap.parse_args(argv)
    if args.cmd == 'status':
        print(json.dumps(status(), indent=2))
        return 0
    if args.cmd == 'remove':
        print(json.dumps(remove(args.reason, args.branch), indent=2))
        return 0
    out = edge2_unavailable(args.ttl_s, args.run_id) if args.edge2_unavailable else apply(args.delay_ms, args.ttl_s, args.run_id)
    print(json.dumps(out, indent=2))
    if not args.hold:
        return 0

    def stop(_sig, _frm):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, stop)
    try:
        time.sleep(args.ttl_s)
    except KeyboardInterrupt:
        pass
    finally:
        print(json.dumps(remove('runner-finished'), indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
