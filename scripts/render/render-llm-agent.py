#!/usr/bin/env python3
"""Renders the read-only LLM Agent (namespace observability) -> manifests/llm-agent.json
(services/README.md): ServiceAccount (no token, no RBAC), ConfigMap, Deployment, ClusterIP Service,
ServiceMonitor, NetworkPolicy. The response policy (services/llm-agent/response-policy.md) is NOT rendered here: its
ConfigMap llm-agent-response-policy comes from scripts/render/render-agent-response-policy.py (one source, one manifest)
and is mounted read-only at /app/config; apply manifests/llm-agent-response-policy.json first.

  LLM_PROVIDER=openai-compatible|anthropic LLM_MODEL=<model> [LLM_BASE_URL=<url>] \
  [LLM_MAX_TOKENS_PARAM=max_tokens|max_completion_tokens] [LLM_REASONING_EFFORT=none|low|...] [LLM_TEMPERATURE=0] \
  [LLM_EGRESS_CIDR=0.0.0.0/0] [LLM_EGRESS_PORT=443] [LLM_DNS_UPSTREAM=<ip>] [NODE_IP=<ip>] \
  python3 scripts/render/render-llm-agent.py ghcr.io/d-avancini/5g-intelligent-monitoring/llm-agent:<tag>

Provider, model and base URL are non-secret and land in the ConfigMap; the API key is read ONLY from the
Kubernetes Secret `llm-agent-provider` (key `api-key`), created by scripts/create-secrets.sh and never versioned or
rendered here. Without provider/model/key the agent runs but answers 503 `model_not_configured`.

STEERING_ENABLED (default 1, steering/README.md) turns on the steering mode of slice 1: STEERING_TOOLS_ENABLED=1 and
the key `hmac-key` of the Secret steering-chat-grant mounted read-only at /app/grant. With it the agent's CODE issues the
authorisation of a user's chat request (never the model, which never sees it); it reaches the steering controller only
through mcp-server (no egress to the controller). With 0 the manifest is the read-only one.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

R = Path(__file__).resolve().parents[2]
NS = 'observability'
APP = 'llm-agent'
if len(sys.argv) < 2 or ':' not in sys.argv[1].rsplit('/', 1)[-1] or sys.argv[1].endswith(':latest'):
    sys.exit('usage: render-llm-agent.py <registry/repo:tag>  (full reference, never :latest)')
IMAGE = sys.argv[1]
PROVIDER = os.environ.get('LLM_PROVIDER', '')
if PROVIDER not in ('', 'openai-compatible', 'anthropic'):
    sys.exit('LLM_PROVIDER must be openai-compatible or anthropic')
EGRESS_PORT = int(os.environ.get('LLM_EGRESS_PORT', '443'))
STEERING = os.environ.get('STEERING_ENABLED', '1')
if STEERING not in ('0', '1'):
    sys.exit('STEERING_ENABLED must be 0 or 1')
STEERING = STEERING == '1'
# A NetworkPolicy cannot filter by DNS name. api.openai.com is served through Cloudflare (verified by DNS on
# 2026-10-06: 162.159.140.245 and 172.66.0.243), so for the OpenAI endpoint egress is limited to the IPv4
# ranges Cloudflare publishes at https://www.cloudflare.com/ips-v4 instead of the whole Internet. If OpenAI
# moves off these ranges the agent fails closed (503 model_unavailable) until this list is updated.
OPENAI_API_CIDRS = ['173.245.48.0/20', '103.21.244.0/22', '103.22.200.0/22', '103.31.4.0/22', '141.101.64.0/18',
                    '108.162.192.0/18', '190.93.240.0/20', '188.114.96.0/20', '197.234.240.0/22', '198.41.128.0/17',
                    '162.158.0.0/15', '104.16.0.0/13', '104.24.0.0/14', '172.64.0.0/13', '131.0.72.0/22']
# When the cluster DNS cannot resolve external names (k3s' resolv.conf pointing CoreDNS to an upstream that does
# not answer, see setup/fix-k3s-dns.sh), every external lookup times out cluster-wide. LLM_DNS_UPSTREAM then gives
# the agent pod alone a second resolver: CoreDNS stays first for cluster names, LLM_DNS_UPSTREAM (the host's own
# upstream) answers the external provider name, and egress DNS is opened only to that address.
CLUSTER_DNS = '10.241.0.10'   # setup/k3s-config.yaml: cluster-dns
ANALYSES_DIR = '/var/lib/llm-agent'   # PVC llm-agent-event-analyses (services/README.md)
DNS_UPSTREAM = os.environ.get('LLM_DNS_UPSTREAM', '')
if os.environ.get('LLM_EGRESS_CIDR'):
    EGRESS_CIDRS = [os.environ['LLM_EGRESS_CIDR']]
elif os.environ.get('LLM_BASE_URL', '').startswith('https://api.openai.com/'):
    EGRESS_CIDRS = OPENAI_API_CIDRS
else:
    EGRESS_CIDRS = ['0.0.0.0/0']


def node_ip():
    """The node's InternalIP: NODE_IP if set, otherwise read from the cluster (single-node k3s)."""
    if os.environ.get('NODE_IP'):
        return os.environ['NODE_IP']
    out = subprocess.run([str(R / 'scripts/kubectl.sh'), 'get', 'nodes', '-o',
                          'jsonpath={.items[0].status.addresses[?(@.type=="InternalIP")].address}'],
                         capture_output=True, text=True)
    if out.returncode or not out.stdout.strip():
        sys.exit('cannot read the node InternalIP: set NODE_IP')
    return out.stdout.strip()


# Never reachable as "the model provider": cluster pod/service CIDRs, the node itself (Kubernetes API,
# kubelet), link-local and loopback. A provider inside these ranges must be configured explicitly.
# Only used when egress is open to 0.0.0.0/0 (no LLM_EGRESS_CIDR and a provider other than api.openai.com).
EXCEPT = (['10.240.0.0/16', '10.241.0.0/16', node_ip() + '/32', '169.254.0.0/16', '127.0.0.0/8']
          if '0.0.0.0/0' in EGRESS_CIDRS else [])

cfg = {
    'MCP_SERVER_URL': 'http://mcp-server.observability.svc.cluster.local:8080/mcp',
    'MCP_TIMEOUT_SECONDS': '60', 'MCP_AUTH_TOKEN_FILE': '/etc/mcp-auth/token',
    'LLM_PROVIDER': PROVIDER, 'LLM_MODEL': os.environ.get('LLM_MODEL', ''), 'LLM_BASE_URL': os.environ.get('LLM_BASE_URL', ''),
    # The diagnostic plan uses up to 10 read-only tools (anomalies, incidents, health,
    # KPIs, evidence, procedures, trace, logs, NWDAF, guidance) and the structured answer carries hypotheses and recommendations
    'LLM_TIMEOUT_SECONDS': '60', 'LLM_MAX_TOOL_STEPS': os.environ.get('LLM_MAX_TOOL_STEPS', '10'),
    'LLM_MAX_OUTPUT_TOKENS': os.environ.get('LLM_MAX_OUTPUT_TOKENS', '2500'),
    'LLM_MAX_TOKENS_PARAM': os.environ.get('LLM_MAX_TOKENS_PARAM', 'max_tokens'), 'LLM_TEMPERATURE': os.environ.get('LLM_TEMPERATURE', '0'),
    'LLM_REASONING_EFFORT': os.environ.get('LLM_REASONING_EFFORT', ''),
    'AGENT_TOTAL_TIMEOUT_SECONDS': '150', 'AGENT_MAX_TOOL_RESULT_CHARS': '14000', 'AGENT_MAX_EVIDENCE_ITEMS': '12',
    'AGENT_HOST': '0.0.0.0', 'AGENT_PORT': '8080', 'METRICS_PORT': '9464',
    # Response policy (services/README.md): ConfigMap llm-agent-response-policy, read-only volume (never in the image)
    'AGENT_RESPONSE_POLICY_PATH': '/app/config/agent-response-policy.md',
    # No OTEL_EXPORTER_OTLP_ENDPOINT: see render-mcp-server.py (keeps the 5G tracing dashboard unchanged).
    'LOG_LEVEL': 'INFO',
    # MCP subscription to 5g://network/events and automatic analyses of incident.opened /
    # incident.resolved, stored in SQLite on the agent's own PVC (one replica, strategy Recreate: a single writer). Events
    # older than 24 h when read (e.g. after a long outage of the agent) are recorded as discarded, never analysed late.
    'SUBSCRIPTION_ENABLED': 'true', 'EVENT_ANALYSES_DB_PATH': ANALYSES_DIR + '/event-analyses.db', 'EVENT_ANALYSES_RETENTION_DAYS': '30',
    'SUBSCRIPTION_MAX_CONCURRENCY': '1', 'SUBSCRIPTION_QUEUE_SIZE': '100', 'SUBSCRIPTION_ANALYSIS_TIMEOUT_SECONDS': '180',
    'SUBSCRIPTION_MAX_RETRIES': '2', 'SUBSCRIPTION_RETRY_BACKOFF_SECONDS': '15', 'SUBSCRIPTION_RETRY_BACKOFF_MAX_SECONDS': '300',
    'SUBSCRIPTION_RECONNECT_MIN_SECONDS': '1', 'SUBSCRIPTION_RECONNECT_MAX_SECONDS': '60', 'SUBSCRIPTION_MAX_EVENT_AGE_SECONDS': '86400',
}
if STEERING:
    # the authorisation of a chat request is valid for STEERING_GRANT_TTL_SECONDS (the controller refuses one older than 300 s)
    cfg.update({'STEERING_TOOLS_ENABLED': '1', 'STEERING_GRANT_KEY_FILE': '/app/grant/hmac-key', 'STEERING_GRANT_TTL_SECONDS': '120',
                'STEERING_INITIAL_WAIT_SECONDS': '60'})
steering_mounts = [{'name': 'steering-grant', 'mountPath': '/app/grant', 'readOnly': True}] if STEERING else []
steering_volumes = [{'name': 'steering-grant', 'secret': {'secretName': 'steering-chat-grant', 'optional': True, 'defaultMode': 0o440,
                                                           'items': [{'key': 'hmac-key', 'path': 'hmac-key'}]}}] if STEERING else []
labels = {'app': APP, 'app.kubernetes.io/name': APP, 'app.kubernetes.io/part-of': 'phase4-readonly'}
container_sc = {'allowPrivilegeEscalation': False, 'readOnlyRootFilesystem': True, 'runAsNonRoot': True,
                'capabilities': {'drop': ['ALL']}}
items = [
    {'apiVersion': 'v1', 'kind': 'ServiceAccount', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'automountServiceAccountToken': False},
    {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': 'llm-agent-config', 'namespace': NS, 'labels': labels}, 'data': cfg},
    {'apiVersion': 'v1', 'kind': 'PersistentVolumeClaim', 'metadata': {'name': 'llm-agent-event-analyses', 'namespace': NS, 'labels': labels},
     'spec': {'accessModes': ['ReadWriteOnce'], 'storageClassName': 'local-path', 'resources': {'requests': {'storage': '256Mi'}}}},
    {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'spec': {'replicas': 1, 'revisionHistoryLimit': 5, 'strategy': {'type': 'Recreate'}, 'selector': {'matchLabels': {'app': APP}},
              'template': {'metadata': {'labels': labels},
                           'spec': {
                               'serviceAccountName': APP, 'automountServiceAccountToken': False, 'enableServiceLinks': False,
                               **({'dnsPolicy': 'None', 'dnsConfig': {
                                   'nameservers': [CLUSTER_DNS, DNS_UPSTREAM],
                                   'searches': ['observability.svc.cluster.local', 'svc.cluster.local', 'cluster.local'],
                                   'options': [{'name': 'ndots', 'value': '5'}, {'name': 'timeout', 'value': '2'},
                                               {'name': 'attempts', 'value': '2'}]}} if DNS_UPSTREAM else {}),
                               # fsGroup only with steering: the mode-0440 Secret volume must be readable by the non-root user
                               'securityContext': {'runAsNonRoot': True, 'runAsUser': 10001, 'runAsGroup': 10001,
                                                   **({'fsGroup': 10001} if STEERING else {}),
                                                   'seccompProfile': {'type': 'RuntimeDefault'}},
                               'containers': [{
                                   'name': APP, 'image': IMAGE, 'imagePullPolicy': 'IfNotPresent',
                                   'envFrom': [{'configMapRef': {'name': 'llm-agent-config'}}],
                                   'env': [{'name': 'LLM_API_KEY', 'valueFrom': {'secretKeyRef': {'name': 'llm-agent-provider', 'key': 'api-key',
                                                                                                  'optional': True}}}],
                                   'ports': [{'name': 'http', 'containerPort': 8080}, {'name': 'metrics', 'containerPort': 9464}],
                                   'readinessProbe': {'httpGet': {'path': '/ready', 'port': 8080}, 'initialDelaySeconds': 3, 'periodSeconds': 10,
                                                      'timeoutSeconds': 3},
                                   'livenessProbe': {'httpGet': {'path': '/health', 'port': 8080}, 'initialDelaySeconds': 10, 'periodSeconds': 20,
                                                     'timeoutSeconds': 3},
                                   'resources': {'requests': {'cpu': '20m', 'memory': '128Mi'}, 'limits': {'cpu': '500m', 'memory': '384Mi'}},
                                   'securityContext': container_sc,
                                   'volumeMounts': [{'name': 'tmp', 'mountPath': '/tmp'},
                                                    {'name': 'mcp-auth', 'mountPath': '/etc/mcp-auth', 'readOnly': True},
                                                    {'name': 'response-policy', 'mountPath': '/app/config', 'readOnly': True},
                                                    {'name': 'event-analyses', 'mountPath': ANALYSES_DIR}] + steering_mounts,
                               }],
                               'volumes': [{'name': 'tmp', 'emptyDir': {'sizeLimit': '16Mi'}},
                                           {'name': 'mcp-auth', 'secret': {'secretName': 'mcp-server-auth', 'optional': True,
                                                                           'defaultMode': 0o440}},
                                           # not optional: without the policy the pod does not start (and /ready would be 503)
                                           {'name': 'response-policy', 'configMap': {'name': 'llm-agent-response-policy', 'defaultMode': 0o444,
                                                                                     'items': [{'key': 'agent-response-policy.md',
                                                                                                'path': 'agent-response-policy.md'}]}},
                                           {'name': 'event-analyses', 'persistentVolumeClaim': {'claimName': 'llm-agent-event-analyses'}}]
                                           + steering_volumes,
                           }}}},
    {'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'spec': {'type': 'ClusterIP', 'selector': {'app': APP},
              'ports': [{'name': 'http', 'port': 8080, 'targetPort': 8080}, {'name': 'metrics', 'port': 9464, 'targetPort': 9464}]}},
    {'apiVersion': 'monitoring.coreos.com/v1', 'kind': 'ServiceMonitor', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'spec': {'namespaceSelector': {'matchNames': [NS]}, 'selector': {'matchLabels': {'app': APP}},
              'endpoints': [{'port': 'metrics', 'path': '/metrics', 'interval': '30s'}]}},
    # Ingress: only Prometheus on the metrics port (users reach /v1/query through kubectl port-forward).
    # Egress: mcp-server:8080, DNS and the model provider endpoint -- never the steering controller (reached only through
    # mcp-server), analytics-service, Prometheus, Loki, Tempo, MongoDB, the NEF or any other Core NF, the OTLP collector or
    # the Kubernetes API.
    {'apiVersion': 'networking.k8s.io/v1', 'kind': 'NetworkPolicy', 'metadata': {'name': APP, 'namespace': NS, 'labels': labels},
     'spec': {'podSelector': {'matchLabels': {'app': APP}}, 'policyTypes': ['Ingress', 'Egress'],
              'ingress': [{'from': [{'podSelector': {'matchLabels': {'app.kubernetes.io/name': 'prometheus'}}}],
                           'ports': [{'protocol': 'TCP', 'port': 9464}]}],
              'egress': [
                  {'to': [{'podSelector': {'matchLabels': {'app': 'mcp-server'}}}], 'ports': [{'protocol': 'TCP', 'port': 8080}]},
                  {'to': [{'namespaceSelector': {'matchLabels': {'kubernetes.io/metadata.name': 'kube-system'}},
                           'podSelector': {'matchLabels': {'k8s-app': 'kube-dns'}}}],
                   'ports': [{'protocol': 'UDP', 'port': 53}, {'protocol': 'TCP', 'port': 53}]},
                  {'to': [{'ipBlock': {'cidr': c, **({'except': EXCEPT} if c == '0.0.0.0/0' else {})}} for c in EGRESS_CIDRS],
                   'ports': [{'protocol': 'TCP', 'port': EGRESS_PORT}]},
              ] + ([{'to': [{'ipBlock': {'cidr': DNS_UPSTREAM + '/32'}}],
                     'ports': [{'protocol': 'UDP', 'port': 53}, {'protocol': 'TCP', 'port': 53}]}] if DNS_UPSTREAM else [])}},
]
out = R / 'manifests/llm-agent.json'
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': items}, indent=2) + '\n')
print(out)
