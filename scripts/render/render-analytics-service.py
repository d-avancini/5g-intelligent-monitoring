#!/usr/bin/env python3
"""Renders the analytics-service Deployment/Service/ConfigMap (namespace observability)
-> manifests/analytics-service.json. Independent of NWDAF, adapter and exporter.

STEERING_ENABLED (default 1, steering/README.md) enables the read-only traffic-steering measurements of slice 1
(SST 1/SD 010203) of the lab's free5GC core (/v1/steering/*: scope, sessions of the slice, per-UE and slice-level RTT
windows, observed user-plane branch, topology) and mounts the catalog ConfigMap traffic-steering-catalog (rendered by
scripts/render/render-steering-controller.py). With STEERING_ENABLED=0 the endpoints answer 503 steering_disabled."""
import json, os, sys
from pathlib import Path
R = Path(__file__).resolve().parents[2]
NS = 'observability'
IMAGE = sys.argv[1] if len(sys.argv) > 1 else 'ghcr.io/d-avancini/5g-intelligent-monitoring/analytics-service:2.10.3'
ANOMALY_RULES_PATH = R / 'services/analytics-service/config/anomaly-rules.yaml'
ANOMALY_RULES_MOUNT = '/etc/analytics-service/anomaly-rules.yaml'
# Versioned operational playbooks (own ConfigMap, read-only) and the persistent incident
# history (SQLite on the service's own PVC; one replica, strategy Recreate: a single writer).
PLAYBOOKS_PATH = R / 'services/analytics-service/config/operational-playbooks.yaml'
PLAYBOOKS_MOUNT_DIR = '/etc/analytics-playbooks'
INCIDENT_DIR = '/var/lib/analytics'
STEERING = os.environ.get('STEERING_ENABLED', '1')
if STEERING not in ('0', '1'):
    sys.exit('STEERING_ENABLED must be 0 or 1')
STEERING = STEERING == '1'
cfg = {
    'PROMETHEUS_URL': 'http://monitoring-kube-prometheus-prometheus.observability.svc.cluster.local:9090',
    'LOKI_URL': 'http://loki-gateway.observability.svc.cluster.local',
    'TEMPO_URL': 'http://tempo.observability.svc.cluster.local:3200',
    'CORE_LABEL': 'free5gc', 'CORE_NAMESPACE': 'free5gc', 'OAI_CORE_NAMESPACE': 'oai5gc', 'TEMPO_MAX_CONCURRENCY': '4',
    # Per-backend timeouts and result caps, window/result limits, cache TTL. See config.py
    # for the rationale of each default; every value below is the same default config.py falls back to
    # when a variable is absent, spelled out here so the running config is visible in `kubectl get cm -o yaml`.
    'PROMETHEUS_TIMEOUT_SECONDS': '8', 'LOKI_TIMEOUT_SECONDS': '8', 'TEMPO_TIMEOUT_SECONDS': '10',
    'PROMETHEUS_MAX_POINTS': '2000', 'LOKI_MAX_ENTRIES': '500',
    'DEFAULT_WINDOW': '5m', 'MAX_WINDOW': str(7 * 86400), 'MAX_RESULTS': '200', 'CACHE_TTL_SECONDS': '5',
    # Anomaly-detection calibration (services/README.md): the rule set is mounted read-only from its
    # own ConfigMap below, never baked only into the image, so it can be regenerated (services/analytics-service/
    # calibration/generate-anomaly-rules.py) and rolled out without a rebuild. The image still ships config/anomaly-rules.yaml
    # as a baked-in fallback of last resort, but this env var makes the mounted copy authoritative.
    'ANOMALY_RULES_PATH': ANOMALY_RULES_MOUNT,
    'PLAYBOOKS_PATH': PLAYBOOKS_MOUNT_DIR + '/operational-playbooks.yaml',
    'INCIDENT_DB_PATH': INCIDENT_DIR + '/incidents.db', 'INCIDENT_RETENTION_DAYS': '30', 'INCIDENT_EVALUATION_INTERVAL_SECONDS': '60',
    'INCIDENT_EVALUATION_WINDOW': '15m', 'INCIDENT_CONFIRM_EVALUATIONS': '2', 'INCIDENT_RESOLVE_EVALUATIONS': '2',
    'INCIDENT_MIN_SPACING_SECONDS': '20',
    # Background evaluation budget (no overlapping cycles) and event-journal retention
    'INCIDENT_EVALUATION_TIMEOUT_SECONDS': '45', 'INCIDENT_EVENT_RETENTION_DAYS': '30',
}
if STEERING:
    # steering.py: the defaults of the measurement contract (ICMP RTT p95 UE->server pooled over the UEs of the slice, 20 s
    # windows, >=20 sent and >=18 replies per UE, a window valid with >= half of the UEs, trigger >30 ms in 3 consecutive
    # valid windows, recovery <25 ms in 3) and the read-only sources of the slice census, spelled out here.
    cfg.update({'STEERING_ENABLED': '1', 'STEERING_CATALOG_PATH': '/app/steering/catalog.yaml',
                'STEERING_AMF_OAM_URL': 'http://free5gc-free5gc-amf-service.free5gc.svc.cluster.local:8000',
                'STEERING_SMF_URL': 'http://free5gc-free5gc-smf-service.free5gc.svc.cluster.local:8000',
                'STEERING_UDM_URL': 'http://free5gc-free5gc-udm-service.free5gc.svc.cluster.local:8000',
                'STEERING_DN_URL': 'http://lab-dn.free5gc.svc.cluster.local:9120',
                'STEERING_PLMN_MCC': '208', 'STEERING_PLMN_MNC': '93',
                'STEERING_RTT_WINDOW_SECONDS': '20', 'STEERING_RTT_MIN_SENT': '20', 'STEERING_RTT_MIN_REPLIES': '18',
                'STEERING_RTT_PERCENTILE': '95', 'STEERING_RTT_TRIGGER_MS': '30', 'STEERING_RTT_TRIGGER_WINDOWS': '3',
                'STEERING_RTT_RECOVERY_MS': '25', 'STEERING_RTT_RECOVERY_WINDOWS': '3', 'STEERING_RTT_MIN_MEMBER_COVERAGE': '0.5'})
steering_mounts = [{'name': 'steering-catalog', 'mountPath': '/app/steering', 'readOnly': True}] if STEERING else []
steering_volumes = [{'name': 'steering-catalog', 'configMap': {'name': 'traffic-steering-catalog', 'defaultMode': 0o444}}] if STEERING else []
if not ANOMALY_RULES_PATH.exists():
    sys.exit(f'{ANOMALY_RULES_PATH} does not exist -- run services/analytics-service/calibration/generate-anomaly-rules.py first')
items = [
    {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': 'analytics-service-config', 'namespace': NS}, 'data': cfg},
    {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': 'analytics-service-anomaly-rules', 'namespace': NS},
     'data': {'anomaly-rules.yaml': ANOMALY_RULES_PATH.read_text()}},
    {'apiVersion': 'v1', 'kind': 'ConfigMap', 'metadata': {'name': 'analytics-service-playbooks', 'namespace': NS},
     'data': {'operational-playbooks.yaml': PLAYBOOKS_PATH.read_text()}},
    {'apiVersion': 'v1', 'kind': 'PersistentVolumeClaim', 'metadata': {'name': 'analytics-service-incidents', 'namespace': NS,
                                                                    'labels': {'app': 'analytics-service'}},
     'spec': {'accessModes': ['ReadWriteOnce'], 'storageClassName': 'local-path', 'resources': {'requests': {'storage': '256Mi'}}}},
    {'apiVersion': 'apps/v1', 'kind': 'Deployment', 'metadata': {'name': 'analytics-service', 'namespace': NS},
     'spec': {'replicas': 1, 'strategy': {'type': 'Recreate'}, 'selector': {'matchLabels': {'app': 'analytics-service'}},
              'template': {'metadata': {'labels': {'app': 'analytics-service'}},
                           'spec': {'containers': [{
                               'name': 'analytics-service', 'image': IMAGE, 'imagePullPolicy': 'IfNotPresent',
                               'envFrom': [{'configMapRef': {'name': 'analytics-service-config'}}],
                               'ports': [{'name': 'http', 'containerPort': 8080}],
                               'volumeMounts': [{'name': 'anomaly-rules', 'mountPath': '/etc/analytics-service', 'readOnly': True},
                                                {'name': 'playbooks', 'mountPath': PLAYBOOKS_MOUNT_DIR, 'readOnly': True},
                                                {'name': 'incidents', 'mountPath': INCIDENT_DIR}] + steering_mounts,
                               # timeoutSeconds explicit (K8s default is 1s): /health makes one real synchronous
                               # call to Tempo's /ready (app.py health()) -- observed real liveness-probe
                               # failures ("context deadline exceeded") at the default 1s during this task's
                               # rollout, with Tempo itself answering normally right after; 5s gives real margin
                               # without masking an actually-down backend (Tempo's own client timeout is 10s).
                               'readinessProbe': {'httpGet': {'path': '/health', 'port': 8080}, 'initialDelaySeconds': 3, 'periodSeconds': 10, 'timeoutSeconds': 5},
                               'livenessProbe': {'httpGet': {'path': '/health', 'port': 8080}, 'initialDelaySeconds': 10, 'periodSeconds': 20, 'timeoutSeconds': 5},
                               'resources': {'requests': {'cpu': '25m', 'memory': '64Mi'}, 'limits': {'memory': '256Mi'}},
                               'securityContext': {'allowPrivilegeEscalation': False, 'runAsNonRoot': True, 'capabilities': {'drop': ['ALL']}},
                           }],
                           'volumes': [{'name': 'anomaly-rules', 'configMap': {'name': 'analytics-service-anomaly-rules'}},
                                       {'name': 'playbooks', 'configMap': {'name': 'analytics-service-playbooks'}},
                                       {'name': 'incidents', 'persistentVolumeClaim': {'claimName': 'analytics-service-incidents'}}] + steering_volumes}}}},
    {'apiVersion': 'v1', 'kind': 'Service', 'metadata': {'name': 'analytics-service', 'namespace': NS, 'labels': {'app': 'analytics-service'}},
     'spec': {'selector': {'app': 'analytics-service'}, 'ports': [{'name': 'http', 'port': 8080, 'targetPort': 8080}]}},
    # The service's own internal metrics (GET /metrics on the port named http).
    {'apiVersion': 'monitoring.coreos.com/v1', 'kind': 'ServiceMonitor', 'metadata': {'name': 'analytics-service', 'namespace': NS},
     'spec': {'namespaceSelector': {'matchNames': [NS]}, 'selector': {'matchLabels': {'app': 'analytics-service'}},
             'endpoints': [{'port': 'http', 'path': '/metrics', 'interval': '30s'}]}},
]
(R / 'manifests/analytics-service.json').write_text(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': items}, indent=2))
