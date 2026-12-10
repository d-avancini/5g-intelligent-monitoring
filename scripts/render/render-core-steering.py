#!/usr/bin/env python3
"""Renders the traffic-steering components of the free5GC core (steering/README.md, "Topology")
-> manifests/core-steering.json, applied by scripts/start.sh after the free5GC Helm release.

Everything comes from steering/catalog.yaml (namespace free5gc):

  * NEF (free5GC v4.2.3 + steering/patches/nef-*.patch), configuration from core/free5gc/config/nefcfg.yaml, stable
    NF instance ID, NetworkPolicy: only the steering controller (namespace observability) and the core's NFs reach it;
  * I-UPF (slice 1/010203 only, branching point) and the PSAs of DNAI edge-1 and edge-2: go-upf with the N9 downlink compat
    change for gtp5g 0.9.5, no NAT (the UE address reaches the DN unchanged), each PSA with a point-to-point IP-in-IP N6
    link to the DN test server; the central PSA is the core's Helm UPF (its N6 link: core/free5gc/postrender.py);
  * the DN test server (10.10.10.10 and the never-steered control address 10.10.10.11) with one tap per branch.

The SMF topology that uses these UPFs is core/free5gc/config/smfcfg.yaml (+ uerouting.yaml for the PFD). After any UPF pod is
recreated the SMF must be restarted (UPF node IDs are resolved at SMF start-up).
"""
import json
import uuid
from pathlib import Path

import yaml

R = Path(__file__).resolve().parents[2]
CAT = yaml.safe_load((R / 'steering/catalog.yaml').read_text())
TOPO = CAT['topology']
NS = TOPO['namespace']
IMG = CAT['images']
LABELS = {'lab.feature': 'core-steering'}
# stable NRF profile of the NEF across restarts (free5GC v4.2.3 NEF does not complete its deregistration on SIGTERM)
# deterministic but in UUID version-4 format: the free5GC v4.2.3 NRF answers 400 to a version-5 UUID (seen live, 2026-10-27)
NEF_INSTANCE_ID = str(uuid.UUID(bytes=uuid.uuid5(uuid.NAMESPACE_URL, 'lab:free5gc:nef').bytes, version=4))
SMALL = {'requests': {'cpu': '25m', 'memory': '48Mi'}, 'limits': {'cpu': '500m', 'memory': '256Mi'}}


def fqdn(name, ns=NS):
    return '%s.%s.svc.cluster.local' % (name, ns)


def meta(name, extra=None, component=None):
    labels = dict(LABELS)
    labels.update(extra or {})
    # every object of one component carries its name: scripts/start.sh applies the UPFs one at a time with -l
    labels['lab.component'] = component or name
    return {'name': name, 'namespace': NS, 'labels': labels}


def nef_config():
    text = (R / 'core/free5gc/config/nefcfg.yaml').read_text()
    return (text.replace('registerIPv4: nef.free5gc.org', 'registerIPv4: %s' % TOPO['nef']['name'])
            .replace('bindingIPv4: nef.free5gc.org', 'bindingIPv4: 0.0.0.0')
            .replace('http://nrf.free5gc.org:8000', 'http://nrf-nnrf:8000'))


def upf_config(role):
    u = TOPO['upfs'][role]
    lines = ['version: 1.0.3', 'description: traffic-steering UPF %s of slice 1/010203 (docs/traffic-steering.md)' % u['node'],
             'pfcp:', '  addr: POD_IP_ADDR', '  nodeID: POD_IP_ADDR', '  retransTimeout: 1s', '  maxRetrans: 3',
             'gtpu:', '  forwarder: gtp5g', '  ifList:']
    for itype in u['interfaces']:
        lines += ['    - addr: POD_IP_ADDR', '      type: %s' % itype]
    scope = CAT['scopes']['slice-1']
    lines += ['dnnList:', '  - dnn: %s' % scope['dnn'], '    cidr: %s' % scope['ue_pool'],
              'logger:', '  enable: true', '  level: info', '  reportCaller: false', '']
    return '\n'.join(lines)


def upf_wrapper(role):
    u = TOPO['upfs'][role]
    lines = ['#!/bin/sh', '# traffic-steering UPF wrapper (docs/traffic-steering.md): no NAT, the UE address reaches the DN unchanged.',
             'set -e', "POD_IP=$(hostname -i | awk '{print $1}')",
             'sed "s/POD_IP_ADDR/$POD_IP/g" /free5gc/config/upfcfg.yaml > /tmp/upfcfg.yaml',
             'iptables -A FORWARD -j ACCEPT']
    if u['path']:
        link = TOPO['n6_links'][u['path']]
        lines += [
            '# N6 of this PSA: point-to-point IP-in-IP link to the DN test server, remote re-resolved every 5 s',
            'n6_loop() {', '  CUR=""', '  while true; do',
            "    PEER=$(getent ahostsv4 %s | awk 'NR==1{print $1}')" % fqdn(TOPO['dn']['name']),
            '    if [ -n "$PEER" ] && [ "$PEER" != "$CUR" ]; then',
            '      if ip link show n6 >/dev/null 2>&1; then ip link set n6 type ipip local "$POD_IP" remote "$PEER";',
            '      else ip link add n6 type ipip local "$POD_IP" remote "$PEER"; fi',
            '      ip addr replace %s dev n6 && ip link set n6 up && ip route replace %s dev n6' % (link['psa_addr'], TOPO['dn']['route']),
            '      echo "[wrapper] n6 -> DN $PEER"; CUR="$PEER"', '    fi', '    sleep 5', '  done', '}', 'n6_loop &']
    lines += ['exec /free5gc/upf -c /tmp/upfcfg.yaml', '']
    return '\n'.join(lines)


def dn_branches():
    out = []
    for path, entry in CAT['paths'].items():
        link = TOPO['n6_links'][path]
        if entry['dnai'] is None:
            peer = fqdn(TOPO['central_upf']['service'])
        else:
            peer = fqdn(next(u['name'] for u in TOPO['upfs'].values() if u['path'] == path))
        out.append({'name': path, 'dnai': entry['dnai'], 'iface': 'n6-' + path.replace('-', ''), 'peer': peer,
                    'addr': link['dn_addr'], 'mark': link['mark'], 'table': link['table']})
    return out


def manifests():
    docs = []
    nef = TOPO['nef']['name']
    # NEF
    docs.append({'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': meta(nef + '-config', component=nef), 'data': {'nefcfg.yaml': nef_config()}})
    docs.append({'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': meta(nef, {'app': nef}),
                 'spec': {'replicas': 1, 'strategy': {'type': 'Recreate'}, 'selector': {'matchLabels': {'app': nef}},
                          'template': {'metadata': {'labels': dict(LABELS, app=nef, nf='nef')}, 'spec': {
                              'automountServiceAccountToken': False,
                              'containers': [{'name': 'nef', 'image': IMG['nef'], 'imagePullPolicy': 'IfNotPresent',
                                              'command': ['/sbin/tini', '--', './nef'], 'args': ['-c', './config/nefcfg.yaml'],
                                              'env': [{'name': 'GIN_MODE', 'value': 'release'},
                                                      {'name': 'NEF_NF_INSTANCE_ID', 'value': NEF_INSTANCE_ID}],
                                              'ports': [{'containerPort': TOPO['nef']['port'], 'name': 'sbi'}],
                                              'readinessProbe': {'tcpSocket': {'port': TOPO['nef']['port']}, 'periodSeconds': 2},
                                              'securityContext': {'allowPrivilegeEscalation': False},
                                              'resources': SMALL,
                                              'volumeMounts': [{'name': 'config', 'mountPath': '/free5gc/config/'},
                                                               {'name': 'nrf-cert', 'mountPath': '/free5gc/cert/nrf.pem', 'subPath': 'nrf.pem'}]}],
                              'volumes': [{'name': 'config', 'configMap': {'name': nef + '-config'}},
                                          {'name': 'nrf-cert', 'configMap': {'name': 'free5gc-public-certs',
                                                                             'items': [{'key': 'nrf.pem', 'path': 'nrf.pem'}]}}]}}}})
    docs.append({'apiVersion': 'v1', 'kind': 'Service', 'metadata': meta(nef),
                 'spec': {'selector': {'app': nef}, 'ports': [{'name': 'sbi', 'port': TOPO['nef']['port'], 'targetPort': TOPO['nef']['port']}]}})
    # Who may call the NEF: the steering controller (the only AF) and the core's NFs (NRF, PCF, SMF notifications).
    docs.append({'apiVersion': 'networking.k8s.io/v1', 'kind': 'NetworkPolicy', 'metadata': meta(nef),
                 'spec': {'podSelector': {'matchLabels': {'app': nef}}, 'policyTypes': ['Ingress'],
                          'ingress': [{'from': [{'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'observability'}},
                                                 'podSelector': {'matchLabels': {'app': 'steering-controller'}}},
                                                {'podSelector': {}}],
                                       'ports': [{'protocol': 'TCP', 'port': TOPO['nef']['port']}]}]}})
    # steering UPFs (created one at a time by scripts/start.sh: each gtp5g device needs 8 contiguous 1 MiB allocations)
    for role, u in TOPO['upfs'].items():
        name = u['name']
        docs.append({'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': meta(name + '-config', component=name),
                     'data': {'upfcfg.yaml': upf_config(role), 'wrapper.sh': upf_wrapper(role)}})
        docs.append({'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': meta(name, {'app': name}),
                     'spec': {'replicas': 1, 'strategy': {'type': 'Recreate'}, 'selector': {'matchLabels': {'app': name}},
                              'template': {'metadata': {'labels': dict(LABELS, app=name, role='steering-upf')}, 'spec': {
                                  'automountServiceAccountToken': False,
                                  'nodeSelector': {'5g-upf': 'true'},
                                  'securityContext': {'sysctls': [{'name': 'net.ipv4.ip_forward', 'value': '1'}]},
                                  'containers': [{'name': 'upf', 'image': IMG['upf'], 'imagePullPolicy': 'IfNotPresent',
                                                  'command': ['/bin/sh', '/free5gc/config/wrapper.sh'],
                                                  'ports': [{'containerPort': 8805, 'protocol': 'UDP', 'name': 'n4'}],
                                                  # PFCP socket bound (8805 = 0x2265, state 07 = UDP listen)
                                                  'readinessProbe': {'exec': {'command': ['/bin/sh', '-c', "grep -q ':2265 .* 07 ' /proc/net/udp"]},
                                                                     'periodSeconds': 2, 'failureThreshold': 60},
                                                  'securityContext': {'allowPrivilegeEscalation': False, 'capabilities': {'add': ['NET_ADMIN']}},
                                                  'resources': SMALL,
                                                  'volumeMounts': [{'name': 'config', 'mountPath': '/free5gc/config/'}]}],
                                  'volumes': [{'name': 'config', 'configMap': {'name': name + '-config', 'defaultMode': 0o555}}]}}}})
        docs.append({'apiVersion': 'v1', 'kind': 'Service', 'metadata': meta(name),
                     'spec': {'clusterIP': 'None', 'selector': {'app': name}, 'ports': [{'name': 'n4', 'port': 8805, 'protocol': 'UDP'}]}})
    # DN test server: one tap per branch, return path following the uplink branch (CONNMARK)
    dn = TOPO['dn']
    env = [{'name': 'STEER_BRANCHES', 'value': json.dumps(dn_branches())},
           {'name': 'STEER_DEFAULT_BRANCH', 'value': next(p for p, e in CAT['paths'].items() if e['dnai'] is None)},
           {'name': 'STEER_DN_SERVER_ADDRS', 'value': ','.join(dn['server_addrs'])},
           {'name': 'STEER_UE_POOL', 'value': CAT['scopes']['slice-1']['ue_pool']},
           {'name': 'STEER_HTTP_PORT', 'value': str(dn['port'])}]
    docs.append({'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': meta(dn['name'], {'app': dn['name']}),
                 'spec': {'replicas': 1, 'strategy': {'type': 'Recreate'}, 'selector': {'matchLabels': {'app': dn['name']}},
                          'template': {'metadata': {'labels': dict(LABELS, app=dn['name'])}, 'spec': {
                              'automountServiceAccountToken': False,
                              'containers': [{'name': 'dn', 'image': IMG['lab'], 'imagePullPolicy': 'IfNotPresent',
                                              'command': ['python', 'dn_agent.py'], 'env': env,
                                              'ports': [{'containerPort': dn['port'], 'name': 'api'}, {'containerPort': 5201, 'name': 'iperf3'}],
                                              'readinessProbe': {'httpGet': {'path': '/health', 'port': dn['port']}, 'periodSeconds': 2},
                                              'securityContext': {'allowPrivilegeEscalation': False,
                                                                  'capabilities': {'drop': ['ALL'], 'add': ['NET_ADMIN', 'NET_RAW']}},
                                              'resources': SMALL,
                                              'volumeMounts': [{'name': 'fault-state', 'mountPath': '/run/steering-fault'}]}],
                              'volumes': [{'name': 'fault-state', 'emptyDir': {}}]}}}})
    docs.append({'apiVersion': 'v1', 'kind': 'Service', 'metadata': meta(dn['name']),
                 'spec': {'clusterIP': 'None', 'selector': {'app': dn['name']}, 'ports': [{'name': 'api', 'port': dn['port']}]}})
    return docs


def main():
    out = R / 'manifests/core-steering.json'
    out.parent.mkdir(parents=True, exist_ok=True)
    docs = manifests()
    out.write_text(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': docs}, indent=2) + '\n')
    print('%s: %d objects' % (out.relative_to(R), len(docs)))


if __name__ == '__main__':
    main()
