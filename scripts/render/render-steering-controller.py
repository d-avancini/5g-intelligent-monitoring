#!/usr/bin/env python3
"""Renders the steering controller, the AF of the traffic steering on slice 1 of the free5GC core (namespace
observability) -> manifests/steering-controller.json (steering/README.md): ServiceAccount (no token,
no RBAC), ConfigMap steering-controller-config, ConfigMap traffic-steering-catalog (from steering/catalog.yaml,
also mounted by analytics-service), PVC (SQLite: controls, members, events, consumed authorisations, audit), Deployment,
ClusterIP Service, NetworkPolicy.

  [STEERING_ACTIONS_ENABLED=0] python3 scripts/render/render-steering-controller.py ghcr.io/d-avancini/5g-intelligent-monitoring/steering-controller:<tag>

STEERING_ACTIONS_ENABLED defaults to 1: a chat request authorised by the llm-agent (grant.py) starts the control without
any further step. 0 is the administrative switch-off: every start answers 409 actions_disabled, stop and status still work.
The secrets live only in the Secrets created by scripts/create-secrets.sh, never rendered or versioned:
steering-controller-auth (key mcp-token, also mounted by mcp-server) and steering-chat-grant (key hmac-key, also mounted by
llm-agent); steering-probe-demand (key token, also in the namespace ran for the UE RTT probes). The controller holds no
Kubernetes credential and reaches only the free5GC NEF, analytics-service, the demand
lease of the UE RTT probes and DNS.
"""
import json
import os
import sys
from pathlib import Path

import yaml

R = Path(__file__).resolve().parents[2]
NS = 'observability'
APP = 'steering-controller'
CORE_NS = 'free5gc'
if len(sys.argv) < 2 or ':' not in sys.argv[1].rsplit('/', 1)[-1] or sys.argv[1].endswith(':latest'):
    sys.exit('usage: render-steering-controller.py <registry/repo:tag>  (full reference, never :latest)')
IMAGE = sys.argv[1]
ACTIONS = os.environ.get('STEERING_ACTIONS_ENABLED', '1')
if ACTIONS not in ('0', '1'):
    sys.exit('STEERING_ACTIONS_ENABLED must be 0 or 1')

CATALOG = R / 'steering/catalog.yaml'
# UE simulators whose RTT probe the controller leases (egress to their port 9110 only)
PROBED = sorted(u['ue_ref'] for u in yaml.safe_load(CATALOG.read_text())['ue_simulators'] if u.get('probe'))
DATA_DIR = '/data'

cfg = {
    'STEERING_ACTIONS_ENABLED': ACTIONS,
    'STEERING_CATALOG_PATH': '/app/steering/catalog.yaml', 'STEERING_DB_PATH': DATA_DIR + '/steering-controller.db',
    'STEERING_NEF_URL': 'http://free5gc-nef.%s.svc.cluster.local:8000' % CORE_NS,
    'STEERING_ANALYTICS_URL': 'http://analytics-service.observability.svc.cluster.local:8080',
    'STEERING_CALLBACK_URL': 'http://steering-controller.observability.svc.cluster.local:8080/v1/callbacks/nef',
    'STEERING_MCP_TOKEN_FILE': '/app/secrets/mcp-token', 'STEERING_GRANT_KEY_FILE': '/app/grant/hmac-key',
    # every value below is the default config.py falls back to, spelled out so the running config is visible
    'STEERING_NEF_TIMEOUT_SECONDS': '10', 'STEERING_ANALYTICS_TIMEOUT_SECONDS': '10',
    'STEERING_CONVERGENCE_TIMEOUT_SECONDS': '30', 'STEERING_CONVERGENCE_STABLE_SECONDS': '3',
    'STEERING_POST_CHANGE_WINDOWS': '2', 'STEERING_WORKER_POLL_SECONDS': '1', 'STEERING_GRANT_MAX_AGE_SECONDS': '300',
}
labels = {'app': APP, 'app.kubernetes.io/name': APP, 'app.kubernetes.io/part-of': 'traffic-steering'}
container_sc = {'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True, 'runAsNonRoot': True,
                'capabilities': {'drop': ['ALL']}}
dns = {'to': [{'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'kube-system'}},
               'podSelector': {'matchLabels': {'k8s-app': 'kube-dns'}}}],
       'ports': [{'protocol': 'UDP', 'port': 53}, {'protocol': 'TCP', 'port': 53}]}
nef = {'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': CORE_NS}}, 'podSelector': {'matchLabels': {'app': 'free5gc-nef'}}}
items = [
    {'apiVersion': 'v1', 'kind': 'ServiceAccount', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'automountServiceAccountToken': False},
    {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': 'steering-controller-config', 'namespace': NS, 'labels': labels},
     'data': cfg},
    {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': 'traffic-steering-catalog', 'namespace': NS, 'labels': labels},
     'data': {'catalog.yaml': CATALOG.read_text()}},
    {'apiVersion': 'v1', 'kind': 'PersistentVolumeClaim', 'metadata': {'name': 'steering-controller-data', 'namespace': NS, 'labels': labels},
     'spec': {'accessModes': ['ReadWriteOnce'], 'storageClassName': 'local-path', 'resources': {'requests': {'storage': '256Mi'}}}},
    {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     # one replica, Recreate: a single writer of the store and a single owner of the per-scope control
     'spec': {'replicas': 1, 'revisionHistoryLimit': 5, 'strategy': {'type': 'Recreate'}, 'selector': {'matchLabels': {'app': APP}},
              'template': {'metadata': {'labels': labels},
                           'spec': {
                               'serviceAccountName': APP, 'automountServiceAccountToken': False, 'enableServiceLinks': False,
                               'securityContext': {'runAsNonRoot': True, 'runAsUser': 10001, 'runAsGroup': 10001, 'fsGroup': 10001,
                                                   'seccompProfile': {'type': 'RuntimeDefault'}},
                               'containers': [{
                                   'name': APP, 'image': IMAGE, 'imagePullPolicy': 'IfNotPresent',
                                   'envFrom': [{'configMapRef': {'name': 'steering-controller-config'}}],
                                   'ports': [{'name': 'http', 'containerPort': 8080}],
                                   'readinessProbe': {'httpGet': {'path': '/ready', 'port': 8080}, 'initialDelaySeconds': 3, 'periodSeconds': 10,
                                                      'timeoutSeconds': 3},
                                   'livenessProbe': {'httpGet': {'path': '/health', 'port': 8080}, 'initialDelaySeconds': 10, 'periodSeconds': 20,
                                                     'timeoutSeconds': 3},
                                   'resources': {'requests': {'cpu': '20m', 'memory': '64Mi'}, 'limits': {'cpu': '500m', 'memory': '256Mi'}},
                                   'securityContext': container_sc,
                                   'volumeMounts': [{'name': 'tmp', 'mountPath': '/tmp'},
                                                    {'name': 'data', 'mountPath': DATA_DIR},
                                                    {'name': 'catalog', 'mountPath': '/app/steering', 'readOnly': True},
                                                    {'name': 'auth', 'mountPath': '/app/secrets', 'readOnly': True},
                                                    {'name': 'grant', 'mountPath': '/app/grant', 'readOnly': True},
                                                    {'name': 'probe', 'mountPath': '/app/probe', 'readOnly': True}],
                               }],
                               'volumes': [{'name': 'tmp', 'emptyDir': {'sizeLimit': '16Mi'}},
                                           {'name': 'data', 'persistentVolumeClaim': {'claimName': 'steering-controller-data'}},
                                           {'name': 'catalog', 'configMap': {'name': 'traffic-steering-catalog', 'defaultMode': 0o444}},
                                           # optional: without them the controller starts but is not ready and refuses every call
                                           {'name': 'auth', 'secret': {'secretName': 'steering-controller-auth', 'optional': True,
                                                                       'items': [{'key': 'mcp-token', 'path': 'mcp-token'}],
                                                                       'defaultMode': 0o440}},
                                           {'name': 'grant', 'secret': {'secretName': 'steering-chat-grant', 'optional': True,
                                                                        'items': [{'key': 'hmac-key', 'path': 'hmac-key'}],
                                                                        'defaultMode': 0o440}},
                                           # demand lease of the UE RTT probes: without it the probes never send (no measures)
                                           {'name': 'probe', 'secret': {'secretName': 'steering-probe-demand', 'optional': True,
                                                                        'items': [{'key': 'token', 'path': 'token'}],
                                                                        'defaultMode': 0o440}}],
                           }}}},
    {'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'spec': {'type': 'ClusterIP', 'selector': {'app': APP}, 'ports': [{'name': 'http', 'port': 8080, 'targetPort': 8080}]}},
    # Ingress: mcp-server (the only caller of /v1/steering/*) and the free5GC NEF (UP-path-change callbacks).
    # Egress: the free5GC NEF, analytics-service, the UE RTT probes (demand lease, port 9110 in the RAN namespace) and DNS
    # only -- never PCF, SMF, UDR, MongoDB, the Kubernetes API or the observability backends.
    {'apiVersion': 'networking.k8s.io/v1', 'kind': 'NetworkPolicy', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'spec': {'podSelector': {'matchLabels': {'app': APP}}, 'policyTypes': ['Ingress', 'Egress'],
              'ingress': [
                  {'from': [{'podSelector': {'matchLabels': {'app': 'mcp-server'}}}, nef],
                   'ports': [{'protocol': 'TCP', 'port': 8080}]},
              ],
              'egress': [
                  {'to': [nef], 'ports': [{'protocol': 'TCP', 'port': 8000}]},
                  {'to': [{'podSelector': {'matchLabels': {'app': 'analytics-service'}}}], 'ports': [{'protocol': 'TCP', 'port': 8080}]},
                  {'to': [{'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'ran'}},
                           'podSelector': {'matchExpressions': [{'key': 'app', 'operator': 'In', 'values': PROBED}]}}],
                   'ports': [{'protocol': 'TCP', 'port': 9110}]},
                  dns,
              ]}},
]
out = R / 'manifests/steering-controller.json'
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': items}, indent=2) + '\n')
print(out)
