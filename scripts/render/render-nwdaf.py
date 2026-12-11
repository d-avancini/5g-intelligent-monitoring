#!/usr/bin/env python3
"""free5GC-facing OAI NWDAF (namespace nwdaf) + nwdaf-adapter + nwdaf-exporter.
Core rendering (mongo/engine/nbi-*/sbi/gateway) is shared with the isolated
nwdaf-oai instance via nwdaf_render_lib.render_nwdaf_core; this script only
adds what's specific to the free5GC pipeline (the adapter and exporter).
"""
import json
from pathlib import Path
from nwdaf_render_lib import render_nwdaf_core

R = Path(__file__).resolve().parents[2]
FREE5GC_AMF = 'free5gc-free5gc-amf-service.free5gc.svc.cluster.local'
FREE5GC_SMF = 'free5gc-free5gc-smf-service.free5gc.svc.cluster.local'
docs = render_nwdaf_core('nwdaf', FREE5GC_AMF, FREE5GC_SMF)

supis = ','.join('imsi-20893000000000' + str(i) for i in range(1, 4))


def pvc(name, size='1Gi'):
    return {'apiVersion': 'v1', 'kind': 'PersistentVolumeClaim', 'metadata': {'name': name, 'namespace': 'nwdaf'}, 'spec': {'accessModes': ['ReadWriteOnce'], 'resources': {'requests': {'storage': size}}}}


def workload(name, image, env, ports, state=False):
    c = {'name': name, 'image': image, 'imagePullPolicy': 'IfNotPresent', 'env': [{'name': k, 'value': str(v)} for k, v in env.items()], 'ports': [{'containerPort': p} for p in ports], 'readinessProbe': {'tcpSocket': {'port': (ports[0] if ports else 1)}, 'initialDelaySeconds': 5, 'periodSeconds': 5}, 'resources': {'requests': {'cpu': '50m', 'memory': '64Mi'}}}
    spec = {'containers': [c]}
    if state:
        docs.append(pvc(name + '-state', '1Gi'))
        spec['volumes'] = [{'name': 'data', 'persistentVolumeClaim': {'claimName': name + '-state'}}]
        c['volumeMounts'] = [{'name': 'data', 'mountPath': '/data'}]
    d = {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': name, 'namespace': 'nwdaf'}, 'spec': {'replicas': 1, 'strategy': {'type': 'Recreate'}, 'selector': {'matchLabels': {'app': name}}, 'template': {'metadata': {'labels': {'app': name}}, 'spec': spec}}}
    docs.append(d)
    docs.append({'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': name, 'namespace': 'nwdaf'}, 'spec': {'selector': {'app': name}, 'ports': [{'name': 'port-' + str(p), 'port': p, 'targetPort': p} for p in ports]}})
    return spec, c


# Built from nwdaf/adapter and nwdaf/exporter by scripts/build/build-nwdaf-components.sh
# into the local registry. CORE_PROVIDER/CORE_ID are plumbed through
# for future core modularity but not branched on yet -- free5GC remains the only
# provider and the integration semantics are unchanged.
CORE_ENV = {'CORE_PROVIDER': 'free5gc', 'CORE_ID': 'free5gc'}
# Adapter 1.1.0: periodic refresh of the observed registration state (REGISTRATION_REFRESH_SECONDS) so NUM_OF_UE does not
# age out for stably registered UEs.
# Adapter 1.1.7: METRICS_PORT serves the aggregate PFCP usage-report counters of the free5GC UPF (read-only
# GET /metrics, scraped by the ServiceMonitor of scripts/render/render-oai-metrics.py).
ADAPTER_METRICS_PORT = 9107
workload('nwdaf-adapter', 'ghcr.io/d-avancini/5g-intelligent-monitoring/nwdaf-adapter:1.1.7', {'AMF_URL': 'http://' + FREE5GC_AMF + ':8000', 'SMF_URL': 'http://' + FREE5GC_SMF + ':8000', 'NWDAF_SBI_URL': 'http://oai-nwdaf-sbi:8080', 'UE_SUPIS': supis, 'POLL_INTERVAL': '15', 'SMF_STATE_FILE': '/data/smf-forwarded.json', 'REGISTRATION_REFRESH_SECONDS': '3600', 'METRICS_PORT': str(ADAPTER_METRICS_PORT), **CORE_ENV}, [ADAPTER_METRICS_PORT], True)
# The adapter's only listening socket is the read-only metrics endpoint: no readiness gate on it (the polling loop is
# the adapter's job), Service labelled declaratively so the ServiceMonitor can select it.
for d in docs:
    if d['kind'] == 'Deployment' and d['metadata']['name'] == 'nwdaf-adapter':
        d['spec']['template']['spec']['containers'][0].pop('readinessProbe', None)
    if d['kind'] == 'Service' and d['metadata']['name'] == 'nwdaf-adapter':
        d['metadata']['labels'] = {'app': 'nwdaf-adapter'}
# Exporter 1.0.0: tolerates any 4xx from NBI-events' delete, not just 404 (nwdaf/exporter/events.py).
workload('nwdaf-exporter', 'ghcr.io/d-avancini/5g-intelligent-monitoring/nwdaf-exporter:1.0.0', {'NWDAF_URL': 'http://oai-nwdaf-nbi-gateway:8000', 'UE_SUPIS': supis, 'POLL_INTERVAL': '15', 'WINDOW_HOURS': '24', 'ENABLE_ABNORMAL_BEHAVIOUR': 'true', **CORE_ENV}, [9105, 19106], True)
docs = [d for d in docs if not (d['kind'] == 'Service' and not d['spec']['ports'])]
(R / 'manifests/nwdaf.json').write_text(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': docs}, indent=2))
