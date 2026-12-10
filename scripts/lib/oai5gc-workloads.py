#!/usr/bin/env python3
"""Pause/resume the OAI groups. Never removes PVCs, namespaces or the Helm release.

  oai5gc-workloads.py stop|resume [--group oai5gc|nwdaf-oai] [--plan]

Groups (same reversible scale-to-0/back pattern as scripts/lib/workloads.py):
  oai5gc     namespaces oai5gc and ran-oai (Deployments), state in .state/oai5gc/stopped-workloads.json.
             Resume order: MySQL (oai5gc-mysql) -> NRF -> UDR -> UDM -> AUSF -> SMF -> UPF -> AMF -> gNB -> UE.
  nwdaf-oai  namespace nwdaf-oai (Deployments and the StatefulSet oai-nwdaf-database), state in
             .state/nwdaf-oai/stopped-workloads.json. Resume order: the database first, then the other workloads.

The state folders are created when needed and are git-ignored. scripts/stop.sh pauses nwdaf-oai before oai5gc;
scripts/start.sh resumes oai5gc before nwdaf-oai (oai-nwdaf-sbi subscribes to the OAI AMF and SMF at start-up).
"""
import json
import subprocess
import sys
from pathlib import Path

R = Path(__file__).resolve().parents[2]
K = str(R / 'scripts/kubectl.sh')
GROUPS = {
    'oai5gc': {'ns': ['oai5gc', 'ran-oai'], 'kinds': 'deployments',
               'state': R / '.state/oai5gc/stopped-workloads.json',
               'order': ['oai5gc-mysql', 'oai-nrf', 'oai-udr', 'oai-udm', 'oai-ausf', 'oai-smf', 'oai-upf', 'oai-amf',
                         'gnb-oai', 'ue001-oai']},
    'nwdaf-oai': {'ns': ['nwdaf-oai'], 'kinds': 'deployments,statefulsets',
                  'state': R / '.state/nwdaf-oai/stopped-workloads.json',
                  'order': ['oai-nwdaf-database']},
}


def k(*a):
    return subprocess.check_output([K, *a], text=True)


def scale(item, n):
    k('scale', item['kind'] + '/' + item['name'], '-n', item['ns'], '--replicas=' + str(n))


args = sys.argv[1:]
mode = args[0] if args else ''
dry = '--plan' in args
group = args[args.index('--group') + 1] if '--group' in args and args.index('--group') + 1 < len(args) else 'oai5gc'
if group not in GROUPS:
    raise SystemExit('Expected --group oai5gc or --group nwdaf-oai')
G = GROUPS[group]
STATE = G['state']

if mode == 'stop':
    if STATE.exists():
        raise SystemExit('Already paused (%s); resume before another stop' % group)
    items = []
    for ns in G['ns']:
        for d in json.loads(k('get', G['kinds'], '-n', ns, '-o', 'json'))['items']:
            items.append({'ns': ns, 'kind': d['kind'], 'name': d['metadata']['name'], 'replicas': d['spec'].get('replicas', 1)})
    if dry:
        for i in items:
            print('pause', i['ns'], i['kind'], i['name'])
        raise SystemExit(0)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(items, indent=2))
    for i in items:
        scale(i, 0)
    print('Paused (%s). PVCs, namespaces, Helm release preserved.' % ', '.join(G['ns']))
elif mode == 'resume':
    items = json.loads(STATE.read_text())
    order = G['order']
    items.sort(key=lambda i: order.index(i['name']) if i['name'] in order else len(order))
    if dry:
        for i in items:
            print('resume', i['ns'], i['kind'], i['name'])
        raise SystemExit(0)
    for i in items:
        scale(i, i['replicas'])
        if i['replicas'] > 0:
            k('rollout', 'status', i['kind'] + '/' + i['name'], '-n', i['ns'], '--timeout=180s')
    STATE.rename(STATE.with_name('last-resumed-workloads.json'))
    print('Resumed (%s). Run scripts/smoke-test.sh to check the platform.' % ', '.join(G['ns']))
else:
    raise SystemExit('Expected stop or resume')
