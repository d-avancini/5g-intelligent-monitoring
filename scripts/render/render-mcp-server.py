#!/usr/bin/env python3
"""Renders the read-only MCP Server (namespace observability) -> manifests/mcp-server.json
(services/README.md): ServiceAccount (no token, no RBAC), ConfigMap, Deployment, ClusterIP Service,
ServiceMonitor, NetworkPolicy.

  [STEERING_ENABLED=0] python3 scripts/render/render-mcp-server.py ghcr.io/d-avancini/5g-intelligent-monitoring/mcp-server:<tag>

The image must be a full reference (registry/repo:tag). No Secret is rendered: optional bearer
authentication uses a Secret `mcp-server-auth` (key `token`) created by scripts/create-secrets.sh, never versioned.
STEERING_ENABLED (default 1, steering/README.md) registers the steering tools of slice 1 (start/stop of the steering
control with the authorisation of the user's chat request, read tools): it sets the fixed in-cluster URL of the steering
controller, mounts only the key `mcp-token` of the Secret steering-controller-auth (never the chat-grant key) and opens
egress to steering-controller:8080. With 0 the rendered manifest is the read-only one.
"""
import json
import os
import sys
from pathlib import Path

R = Path(__file__).resolve().parents[2]
NS = 'observability'
APP = 'mcp-server'
if len(sys.argv) < 2 or ':' not in sys.argv[1].rsplit('/', 1)[-1] or sys.argv[1].endswith(':latest'):
    sys.exit('usage: render-mcp-server.py <registry/repo:tag>  (full reference, never :latest)')
IMAGE = sys.argv[1]
STEERING = os.environ.get('STEERING_ENABLED', '1')
if STEERING not in ('0', '1'):
    sys.exit('STEERING_ENABLED must be 0 or 1')
STEERING = STEERING == '1'

cfg = {
    'ANALYTICS_SERVICE_URL': 'http://analytics-service.observability.svc.cluster.local:8080',
    'ANALYTICS_CONNECT_TIMEOUT_SECONDS': '2', 'ANALYTICS_REQUEST_TIMEOUT_SECONDS': '25', 'ANALYTICS_TOTAL_TIMEOUT_SECONDS': '45',
    'ANALYTICS_MAX_RETRIES': '2', 'ANALYTICS_RETRY_BACKOFF_SECONDS': '0.2', 'ANALYTICS_RETRY_BACKOFF_MAX_SECONDS': '1.0',
    'ANALYTICS_MAX_RESPONSE_BYTES': str(2 * 1024 * 1024), 'ANALYTICS_BREAKER_FAILURE_THRESHOLD': '3', 'ANALYTICS_BREAKER_RESET_SECONDS': '15',
    'MCP_DEFAULT_LIMIT': '20', 'MCP_MAX_LIMIT': '100', 'MCP_MAX_LOG_EXAMPLE_CHARS': '300', 'MCP_MAX_TRACE_CALLS': '50',
    'MCP_HOST': '0.0.0.0', 'MCP_PORT': '8080', 'METRICS_PORT': '9464', 'MCP_MAX_REQUEST_BODY_BYTES': str(256 * 1024),
    'MCP_ALLOWED_HOSTS': 'mcp-server:*,mcp-server.observability:*,mcp-server.observability.svc:*,'
                         'mcp-server.observability.svc.cluster.local:*,127.0.0.1:*,localhost:*',
    'MCP_AUTH_TOKEN_FILE': '/etc/mcp-auth/token',
    # No OTEL_EXPORTER_OTLP_ENDPOINT on purpose: exporting these spans to Tempo would add `mcp-server` to the
    # service list of the 5G traces (a `^$core-.*` service regex accepts any hyphenated name when $core=All).
    # The instrumentation stays in the code.
    'LOG_LEVEL': 'INFO',
    # Event journal resources (read from analytics-service /v1/events only) and
    # subscriptions/listen. One small journal check per interval, only while a subscription is open.
    'MCP_EVENTS_POLL_SECONDS': '10', 'MCP_EVENTS_POLL_MAX_BACKOFF_SECONDS': '60', 'MCP_MAX_SUBSCRIPTIONS': '16',
    'MCP_EVENTS_PAGE_LIMIT': '50', 'MCP_EVENTS_HEAD_LIMIT': '20',
}
if STEERING:
    cfg.update({'STEERING_CONTROLLER_URL': 'http://steering-controller.observability.svc.cluster.local:8080',
                'STEERING_CONTROLLER_TOKEN_FILE': '/app/steering-secrets/mcp-token', 'STEERING_REQUEST_TIMEOUT_SECONDS': '20'})
steering_mounts = [{'name': 'steering-auth', 'mountPath': '/app/steering-secrets', 'readOnly': True}] if STEERING else []
steering_volumes = [{'name': 'steering-auth', 'secret': {'secretName': 'steering-controller-auth', 'optional': True, 'defaultMode': 0o440,
                                                          'items': [{'key': 'mcp-token', 'path': 'mcp-token'}]}}] if STEERING else []
steering_egress = [{'to': [{'podSelector': {'matchLabels': {'app': 'steering-controller'}}}],
                    'ports': [{'protocol': 'TCP', 'port': 8080}]}] if STEERING else []
labels = {'app': APP, 'app.kubernetes.io/name': APP, 'app.kubernetes.io/part-of': 'phase4-readonly'}
container_sc = {'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True, 'runAsNonRoot': True,
                'capabilities': {'drop': ['ALL']}}
items = [
    {'apiVersion': 'v1', 'kind': 'ServiceAccount', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'automountServiceAccountToken': False},
    {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': 'mcp-server-config', 'namespace': NS, 'labels': labels}, 'data': cfg},
    {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'spec': {'replicas': 1, 'revisionHistoryLimit': 5, 'selector': {'matchLabels': {'app': APP}},
              'template': {'metadata': {'labels': labels},
                           'spec': {
                               'serviceAccountName': APP, 'automountServiceAccountToken': False, 'enableServiceLinks': False,
                               # fsGroup only with steering: the mode-0440 Secret volume must be readable by the non-root user
                               'securityContext': {'runAsNonRoot': True, 'runAsUser': 10001, 'runAsGroup': 10001,
                                                   **({'fsGroup': 10001} if STEERING else {}),
                                                   'seccompProfile': {'type': 'RuntimeDefault'}},
                               'containers': [{
                                   'name': APP, 'image': IMAGE, 'imagePullPolicy': 'IfNotPresent',
                                   'envFrom': [{'configMapRef': {'name': 'mcp-server-config'}}],
                                   'ports': [{'name': 'http', 'containerPort': 8080}, {'name': 'metrics', 'containerPort': 9464}],
                                   'readinessProbe': {'httpGet': {'path': '/ready', 'port': 8080}, 'initialDelaySeconds': 3, 'periodSeconds': 10,
                                                      'timeoutSeconds': 3},
                                   'livenessProbe': {'httpGet': {'path': '/health', 'port': 8080}, 'initialDelaySeconds': 10, 'periodSeconds': 20,
                                                     'timeoutSeconds': 3},
                                   'resources': {'requests': {'cpu': '20m', 'memory': '96Mi'}, 'limits': {'cpu': '500m', 'memory': '256Mi'}},
                                   'securityContext': container_sc,
                                   'volumeMounts': [{'name': 'tmp', 'mountPath': '/tmp'},
                                                    {'name': 'mcp-auth', 'mountPath': '/etc/mcp-auth', 'readOnly': True}] + steering_mounts,
                               }],
                               'volumes': [{'name': 'tmp', 'emptyDir': {'sizeLimit': '16Mi'}},
                                           {'name': 'mcp-auth', 'secret': {'secretName': 'mcp-server-auth', 'optional': True,
                                                                           'defaultMode': 0o440}}] + steering_volumes,
                           }}}},
    {'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'spec': {'type': 'ClusterIP', 'selector': {'app': APP},
              'ports': [{'name': 'http', 'port': 8080, 'targetPort': 8080}, {'name': 'metrics', 'port': 9464, 'targetPort': 9464}]}},
    {'apiVersion': 'monitoring.coreos.com/v1', 'kind': 'ServiceMonitor', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'spec': {'namespaceSelector': {'matchNames': [NS]}, 'selector': {'matchLabels': {'app': APP}},
              'endpoints': [{'port': 'metrics', 'path': '/metrics', 'interval': '30s'}]}},
    # Only: llm-agent -> 8080 (MCP), Prometheus -> 9464 (metrics); egress only to analytics-service:8080 and
    # DNS (+ steering-controller:8080 with STEERING_ENABLED=1). No rule reaches Prometheus/Loki/Tempo/MongoDB, the NEF or
    # any other Core NF, the OTLP collector or the Kubernetes API.
    {'apiVersion': 'networking.k8s.io/v1', 'kind': 'NetworkPolicy', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'spec': {'podSelector': {'matchLabels': {'app': APP}}, 'policyTypes': ['Ingress', 'Egress'],
              'ingress': [
                  {'from': [{'podSelector': {'matchLabels': {'app': 'llm-agent'}}}], 'ports': [{'protocol': 'TCP', 'port': 8080}]},
                  {'from': [{'podSelector': {'matchLabels': {'app.kubernetes.io/name': 'prometheus'}}}],
                   'ports': [{'protocol': 'TCP', 'port': 9464}]},
              ],
              'egress': [
                  {'to': [{'podSelector': {'matchLabels': {'app': 'analytics-service'}}}], 'ports': [{'protocol': 'TCP', 'port': 8080}]},
                  {'to': [{'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'kube-system'}},
                           'podSelector': {'matchLabels': {'k8s-app': 'kube-dns'}}}],
                   'ports': [{'protocol': 'UDP', 'port': 53}, {'protocol': 'TCP', 'port': 53}]},
              ] + steering_egress}},
]
out = R / 'manifests/mcp-server.json'
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': items}, indent=2) + '\n')
print(out)
