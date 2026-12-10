#!/usr/bin/env python3
"""Renders the tracing backend (Grafana Tempo + alloy-traces) as plain Kubernetes
objects in the `observability` namespace -> manifests/tracing-backend.json.
Sources: observability/tempo.yaml and observability/alloy-traces.alloy."""
import json
from pathlib import Path

R = Path(__file__).resolve().parents[2]
NS = 'observability'
TEMPO_IMAGE = 'grafana/tempo:3.0.0'
ALLOY_IMAGE = 'grafana/alloy:v1.18.0'
sec = {'allowPrivilegeEscalation': False, 'capabilities': {'drop': ['ALL']}}


def meta(name, **labels):
    m = {'name': name, 'namespace': NS}
    if labels:
        m['labels'] = labels
    return m


items = []
items.append({'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': meta('tempo-config'),
              'data': {'tempo.yaml': (R / 'observability/tempo.yaml').read_text()}})
items.append({
    'apiVersion': 'apps/v1', 'kind': 'StatefulSet', 'metadata': meta('tempo'),
    'spec': {
        'serviceName': 'tempo', 'replicas': 1,
        'selector': {'matchLabels': {'app': 'tempo'}},
        'template': {
            'metadata': {'labels': {'app': 'tempo'}},
            'spec': {
                'securityContext': {'runAsUser': 10001, 'runAsGroup': 10001, 'fsGroup': 10001},
                'containers': [{
                    'name': 'tempo', 'image': TEMPO_IMAGE, 'imagePullPolicy': 'IfNotPresent',
                    'args': ['-config.file=/etc/tempo/tempo.yaml'],
                    'ports': [{'name': 'http', 'containerPort': 3200}, {'name': 'otlp-grpc', 'containerPort': 4317},
                              {'name': 'otlp-http', 'containerPort': 4318}],
                    'volumeMounts': [{'name': 'config', 'mountPath': '/etc/tempo', 'readOnly': True},
                                     {'name': 'data', 'mountPath': '/var/tempo'}],
                    'readinessProbe': {'httpGet': {'path': '/ready', 'port': 3200}, 'initialDelaySeconds': 10, 'periodSeconds': 10},
                    'livenessProbe': {'httpGet': {'path': '/ready', 'port': 3200}, 'initialDelaySeconds': 60, 'periodSeconds': 20, 'failureThreshold': 6},
                    # 1Gi was OOMKilled twice under TraceQL load with both cores traced (2026-09-24); 2Gi was OOMKilled in the
                    # lab on 2026-10-12 18:30Z, 2026-10-13 11:00Z and 13:10Z (validation chain: working set 1.5 -> 1.8 GB in a minute of
                    # multi-core searches over ~390 blocks). The Go GC did not know the cgroup limit: GOMEMLIMIT makes it collect
                    # before the heap overshoots, and 3Gi leaves room above it (observability/README.md).
                    'env': [{'name': 'GOMEMLIMIT', 'value': '2560MiB'}],
                    'resources': {'requests': {'cpu': '100m', 'memory': '512Mi'}, 'limits': {'memory': '3Gi'}},
                    'securityContext': sec,
                }],
                'volumes': [{'name': 'config', 'configMap': {'name': 'tempo-config'}}],
            },
        },
        'volumeClaimTemplates': [{
            'metadata': {'name': 'data'},
            'spec': {'accessModes': ['ReadWriteOnce'], 'storageClassName': 'local-path',
                     'resources': {'requests': {'storage': '5Gi'}}},
        }],
    },
})
items.append({'apiVersion': 'v1', 'kind': 'Service', 'metadata': meta('tempo', app='tempo'),
              'spec': {'selector': {'app': 'tempo'}, 'ports': [
                  {'name': 'http', 'port': 3200, 'targetPort': 3200},
                  {'name': 'otlp-grpc', 'port': 4317, 'targetPort': 4317},
                  {'name': 'otlp-http', 'port': 4318, 'targetPort': 4318}]}})

items.append({'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': meta('alloy-traces-config'),
              'data': {'config.alloy': (R / 'observability/alloy-traces.alloy').read_text()}})
items.append({
    'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': meta('alloy-traces'),
    'spec': {
        'replicas': 1, 'selector': {'matchLabels': {'app': 'alloy-traces'}},
        'template': {
            'metadata': {'labels': {'app': 'alloy-traces'}},
            'spec': {'containers': [{
                'name': 'alloy', 'image': ALLOY_IMAGE, 'imagePullPolicy': 'IfNotPresent',
                'args': ['run', '/etc/alloy/config.alloy', '--server.http.listen-addr=0.0.0.0:12345',
                         '--storage.path=/tmp/alloy', '--disable-reporting'],
                'ports': [{'name': 'otlp-http', 'containerPort': 4318}, {'name': 'http-metrics', 'containerPort': 12345}],
                'volumeMounts': [{'name': 'config', 'mountPath': '/etc/alloy', 'readOnly': True}],
                'readinessProbe': {'httpGet': {'path': '/-/ready', 'port': 12345}, 'initialDelaySeconds': 5, 'periodSeconds': 10},
                'livenessProbe': {'httpGet': {'path': '/-/ready', 'port': 12345}, 'initialDelaySeconds': 20, 'periodSeconds': 20},
                'resources': {'requests': {'cpu': '50m', 'memory': '128Mi'}, 'limits': {'memory': '512Mi'}},
                'securityContext': sec,
            }], 'volumes': [{'name': 'config', 'configMap': {'name': 'alloy-traces-config'}}]},
        },
    },
})
items.append({'apiVersion': 'v1', 'kind': 'Service', 'metadata': meta('alloy-traces', app='alloy-traces'),
              'spec': {'selector': {'app': 'alloy-traces'}, 'ports': [
                  {'name': 'otlp-http', 'port': 4318, 'targetPort': 4318},
                  {'name': 'http-metrics', 'port': 12345, 'targetPort': 12345}]}})
for app, port in (('tempo', 'http'), ('alloy-traces', 'http-metrics')):
    items.append({'apiVersion': 'monitoring.coreos.com/v1', 'kind': 'ServiceMonitor', 'metadata': meta(app),
                  'spec': {'namespaceSelector': {'matchNames': [NS]}, 'selector': {'matchLabels': {'app': app}},
                           'endpoints': [{'port': port, 'path': '/metrics', 'interval': '15s'}]}})
out = R / 'manifests/tracing-backend.json'
out.write_text(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': items}, indent=2))
print('wrote', out)
