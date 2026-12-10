"""LAB fault injector of the traffic-steering experiment (steering/README.md, "Laboratory fault injection").

Deterministic and deliberately narrow:

  * two targets only, each with one effect, on the N6 links as seen from the DN test server (interfaces inside the network
    namespace of the lab-dn pod, never a Core NF, the N3 segment, the host network or the control plane):
      - edge-1 (n6-edge1): a fixed netem delay, the latency degradation that the steering control's criterion detects;
      - edge-2 (n6-edge2): netem loss 100 %, the fallback branch made unavailable (negative test: no switch to a dead path);
    both on the EGRESS of the interface, i.e. the DOWNLINK direction (server -> PSA -> UE). A delay of D ms in one direction
    adds about D ms to the RTT, not 2*D;
  * bounded parameters (delay 1..150 ms, loss exactly 100 %, TTL 30..3600 s), at most one fault per branch (an edge-1 delay
    and an edge-2 outage may coexist: the criterion holds while the fallback is down), each with a mandatory expiry
    enforced by the in-pod guard of dn_agent.py even if the runner that applied the fault dies;
  * ownership: the qdisc is installed with the fixed handle 5e57: and is applied only if the
    interface carries no other root qdisc; remove deletes only a root qdisc with that handle.

It is a CLI run by the operator's E2E runner through `kubectl exec` into the DN test pod. The LLM agent,
the MCP Server and the steering controller have no way to invoke it.

    python fault.py apply --branch edge-1 --delay-ms 40 --ttl-s 900 [--run-id ID]
    python fault.py apply --branch edge-2 --loss-pct 100 --ttl-s 300 [--run-id ID]
    python fault.py remove [--branch edge-2] [--reason manual]
    python fault.py status
"""
import argparse
import json
import os
import sys
import tempfile
import time

from labnet import log, run

HANDLE = '5e57:'
ALLOWED_BRANCHES = {'edge-1': 'n6-edge1', 'edge-2': 'n6-edge2'}
EFFECT = {'edge-1': 'delay', 'edge-2': 'loss'}
DELAY_MS_RANGE = (1, 150)
TTL_S_RANGE = (30, 3600)
STATE_PATH = os.environ.get('STEER_FAULT_STATE', '/run/steering-fault/state.json')
# Root qdiscs that the kernel installs by itself on a fresh tunnel interface: replacing them is safe.
DEFAULT_ROOT_KINDS = {'noqueue', 'pfifo_fast', 'fq_codel', 'mq'}


class FaultError(Exception):
    pass


def read_state(path=None):
    """{'faults': {branch: fault}} (a state file of 1.3.1, one fault at the top level, is read as such)."""
    path = path or STATE_PATH
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {'faults': {}}
    if not isinstance(data, dict):
        return {'faults': {}}
    if 'faults' not in data:
        data = {'faults': {data['branch']: data} if data.get('active') and data.get('branch') else {}}
    return data


def write_state(state, path=None):
    path = path or STATE_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.state.')
    with os.fdopen(fd, 'w') as fh:
        json.dump(state, fh, sort_keys=True)
    os.replace(tmp, path)


def qdiscs(iface):
    proc = run(['tc', '-j', 'qdisc', 'show', 'dev', iface], check=False)
    if proc.returncode != 0:
        raise FaultError('interface %s not found' % iface)
    try:
        return json.loads(proc.stdout or '[]')
    except ValueError:
        raise FaultError('unreadable tc output for %s' % iface)


def root_qdisc(entries):
    for q in entries:
        if q.get('root'):
            return q
    return None


def owned(entry):
    return bool(entry) and entry.get('kind') == 'netem' and entry.get('handle') == HANDLE


def classify_root(entry):
    """'owned' | 'default' | 'foreign' for the current root qdisc of the target interface."""
    if entry is None:
        return 'default'
    if owned(entry):
        return 'owned'
    if entry.get('kind') in DEFAULT_ROOT_KINDS and entry.get('handle') in (None, '0:'):
        return 'default'
    return 'foreign'


def validate(branch, delay_ms, ttl_s, loss_pct=None):
    if branch not in ALLOWED_BRANCHES:
        raise FaultError('branch %r is not an allowed fault target (allowed: %s)' % (branch, sorted(ALLOWED_BRANCHES)))
    if EFFECT[branch] == 'delay':
        if loss_pct is not None or delay_ms is None or not (DELAY_MS_RANGE[0] <= delay_ms <= DELAY_MS_RANGE[1]):
            raise FaultError('%s accepts only a delay in %s ms' % (branch, DELAY_MS_RANGE,))
    elif delay_ms is not None or loss_pct != 100:
        raise FaultError('%s accepts only loss 100 %%' % branch)
    if not (TTL_S_RANGE[0] <= ttl_s <= TTL_S_RANGE[1]):
        raise FaultError('ttl_s out of range %s' % (TTL_S_RANGE,))
    return ALLOWED_BRANCHES[branch]


def apply(branch, delay_ms, ttl_s, run_id='', now=None, loss_pct=None):
    iface = validate(branch, delay_ms, ttl_s, loss_pct)
    now = time.time() if now is None else now
    state = read_state()
    current = classify_root(root_qdisc(qdiscs(iface)))
    if current == 'owned' or (state['faults'].get(branch) or {}).get('active'):
        raise FaultError('a fault is already active on %s; remove it first' % branch)
    if current == 'foreign':
        raise FaultError('interface %s carries a root qdisc not owned by the test: refusing to replace it' % iface)
    effect = ['delay', '%dms' % delay_ms] if EFFECT[branch] == 'delay' else ['loss', '100%']
    run(['tc', 'qdisc', 'add', 'dev', iface, 'root', 'handle', HANDLE, 'netem'] + effect)
    entry = root_qdisc(qdiscs(iface))
    if not owned(entry):
        raise FaultError('netem qdisc not observed after apply')
    f = {'active': True, 'branch': branch, 'iface': iface, 'direction': 'downlink (DN server egress towards the branch)',
         'delay_ms': delay_ms, 'loss_pct': loss_pct, 'handle': HANDLE, 'applied_at': now, 'expires_at': now + ttl_s, 'run_id': run_id,
         'removed_at': None, 'removed_reason': None}
    state['faults'][branch] = f
    write_state(state)
    log('steering-fault', 'fault_applied', branch=branch, iface=iface, delay_ms=delay_ms, loss_pct=loss_pct, ttl_s=ttl_s, run_id=run_id)
    return f


def remove(reason='manual', now=None, branch=None):
    """Remove the owned qdisc (if any) of `branch`, or of every allowed interface; idempotent."""
    now = time.time() if now is None else now
    removed = []
    state = read_state()
    for b, iface in ALLOWED_BRANCHES.items():
        if branch is not None and b != branch:
            continue
        try:
            entry = root_qdisc(qdiscs(iface))
        except FaultError:
            entry = None
        if owned(entry):
            run(['tc', 'qdisc', 'del', 'dev', iface, 'root', 'handle', HANDLE])
            if owned(root_qdisc(qdiscs(iface))):
                raise FaultError('owned qdisc still present on %s after delete' % iface)
            removed.append(b)
        f = state['faults'].get(b)
        if f and (f.get('active') or b in removed):
            f.update(active=False, removed_at=now, removed_reason=reason)
    if removed or any(f.get('removed_at') == now for f in state['faults'].values()):
        write_state(state)
        log('steering-fault', 'fault_removed', branches=removed, reason=reason)
    return {'removed': removed, 'state': state}


def status(now=None):
    now = time.time() if now is None else now
    live = {}
    for branch, iface in ALLOWED_BRANCHES.items():
        try:
            entry = root_qdisc(qdiscs(iface))
            live[branch] = {'iface': iface, 'root_kind': entry.get('kind') if entry else None,
                            'root_handle': entry.get('handle') if entry else None, 'owned': owned(entry),
                            'delay': (entry or {}).get('options', {}).get('delay') if owned(entry) else None,
                            'loss': (entry or {}).get('options', {}).get('loss-random') if owned(entry) else None}
        except FaultError as exc:
            live[branch] = {'iface': iface, 'error': str(exc)}
    state = read_state()
    remaining = {b: max(0.0, f['expires_at'] - now) for b, f in state['faults'].items() if f.get('active') and f.get('expires_at')}
    return {'state': state, 'live': live, 'remaining_s': remaining, 'now': now}


def guard_once(now=None):
    """Enforce the expiry of each fault and remove orphans. Called periodically by dn_agent.py; never raises."""
    now = time.time() if now is None else now
    out = None
    try:
        state = read_state()
        for branch, iface in ALLOWED_BRANCHES.items():
            f = state['faults'].get(branch) or {}
            if f.get('active') and now >= float(f.get('expires_at') or 0):
                out = remove('expired', now, branch)
                continue
            if not f.get('active'):
                try:
                    if owned(root_qdisc(qdiscs(iface))):
                        out = remove('orphan', now, branch)
                except FaultError:
                    continue
    except Exception as exc:  # the guard must keep running
        log('steering-fault', 'guard_error', error=str(exc)[:200])
    return out


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest='cmd', required=True)
    p_apply = sub.add_parser('apply')
    p_apply.add_argument('--branch', required=True)
    p_apply.add_argument('--delay-ms', type=int)
    p_apply.add_argument('--loss-pct', type=int)
    p_apply.add_argument('--ttl-s', type=int, required=True)
    p_apply.add_argument('--run-id', default='')
    p_remove = sub.add_parser('remove')
    p_remove.add_argument('--reason', default='manual', choices=['manual', 'runner-cleanup', 'runner-finished'])
    p_remove.add_argument('--branch', choices=sorted(ALLOWED_BRANCHES))
    sub.add_parser('status')
    args = parser.parse_args(argv)
    try:
        if args.cmd == 'apply':
            out = apply(args.branch, args.delay_ms, args.ttl_s, args.run_id, loss_pct=args.loss_pct)
        elif args.cmd == 'remove':
            out = remove(args.reason, branch=args.branch)
        else:
            out = status()
    except FaultError as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}))
        return 2
    print(json.dumps({'ok': True, 'result': out}, sort_keys=True, default=str))
    return 0


if __name__ == '__main__':
    sys.exit(main())
