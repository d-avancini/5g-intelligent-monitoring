#!/usr/bin/env python3
"""UERANSIM gNB + UE(s) for the OAI 5G Core (namespace ran-oai), kept fully
separate from the free5GC-facing ran namespace/manifest (render-ran.py).
Same UERANSIM v3.3.0 image (protocol-generic), pinned by digest.
"""
import json
from pathlib import Path
R = Path(__file__).resolve().parents[2]
UERANSIM_IMAGE = 'free5gc/ueransim@sha256:9590ceca5410934093028dbae23bee6f21a34d1e0e729f2d6903f020747605df'
docs = []
for name in ['gnb-oai', 'ue001-oai']:
    src = 'gnbcfg.yaml' if name == 'gnb-oai' else 'ue001.yaml'
    text = (R / 'core/ueransim/oai' / src).read_text()
    docs.append({'apiVersion': 'v1', 'kind': 'Secret', 'metadata': {'name': name + '-config', 'namespace': 'ran-oai'}, 'stringData': {'config.yaml': text}})
    command = 'sed "s/POD_IP_ADDR/$POD_IP/g" /config/config.yaml > /tmp/config.yaml; '
    if name != 'gnb-oai':
        command += 'mkdir -p /dev/net; test -e /dev/net/tun || mknod /dev/net/tun c 10 200; '
    command += 'exec ./nr-' + ('gnb' if name == 'gnb-oai' else 'ue') + ' -c /tmp/config.yaml'
    c = {
        'name': name, 'image': UERANSIM_IMAGE, 'imagePullPolicy': 'IfNotPresent',
        'command': ['/bin/sh', '-ec'], 'args': [command],
        'env': [{'name': 'POD_IP', 'valueFrom': {'fieldRef': {'fieldPath': 'status.podIP'}}}],
        'volumeMounts': [{'name': 'config', 'mountPath': '/config', 'readOnly': True}],
        'resources': {'requests': {'cpu': '50m', 'memory': '64Mi'}},
    }
    if name != 'gnb-oai':
        c['securityContext'] = {'capabilities': {'add': ['NET_ADMIN']}}
    docs.append({
        'apiVersion': 'apps/v1', 'kind': 'Deployment',
        'metadata': {'name': name, 'namespace': 'ran-oai'},
        'spec': {
            'replicas': 1, 'strategy': {'type': 'Recreate'},
            'selector': {'matchLabels': {'app': name}},
            'template': {'metadata': {'labels': {'app': name}}, 'spec': {'containers': [c], 'volumes': [{'name': 'config', 'secret': {'secretName': name + '-config'}}]}},
        },
    })
# Headless Service: UE resolves gnbSearchList entries to the gNB Pod's real IP.
docs.append({'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': 'gnb-oai', 'namespace': 'ran-oai'}, 'spec': {'clusterIP': 'None', 'selector': {'app': 'gnb-oai'}, 'ports': [{'name': 'radio', 'port': 4997, 'protocol': 'UDP'}]}})
out = R / 'manifests/ran-oai.json'
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': docs}, indent=2))
out.chmod(0o600)
