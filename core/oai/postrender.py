#!/usr/bin/env python3
"""Helm post-renderer of the OAI release: adapts the oai-cn5g-fed chart output to k3s (no LoadBalancer
controller, no Multus); the chart templates are used unmodified.
"""
import re
import sys
import yaml

docs = [d for d in yaml.safe_load_all(sys.stdin.read()) if d]

for d in docs:
    if d.get('kind') != 'Service':
        continue
    spec = d['spec']
    # k3s ServiceLB is disabled (see setup/README.md); the
    # upstream chart's NRF Service uses type: LoadBalancer with an
    # OpenShift-network loadBalancerIP that has no meaning here.
    if spec.get('type') == 'LoadBalancer':
        spec['type'] = 'ClusterIP'
        spec.pop('loadBalancerIP', None)
    name = d['metadata']['name']
    # Without Multus, N2 (AMF) and N3 (UPF) run on the pod's only interface
    # (eth0, see the local config.yaml edit) instead of a dedicated macvlan
    # interface, so they need a normal ClusterIP port like every other
    # Service here -- the upstream Service template only exposes SBI/PFCP.
    if name == 'oai-amf' and not any(p.get('name') == 'n2' for p in spec['ports']):
        spec['ports'].append({'name': 'n2', 'port': 38412, 'targetPort': 38412, 'protocol': 'SCTP'})
    if name == 'oai-upf' and not any(p.get('name') == 'n3' for p in spec['ports']):
        spec['ports'].append({'name': 'n3', 'port': 2152, 'targetPort': 2152, 'protocol': 'UDP'})

# M3.6.5: repurpose the UPF's own idle tcpdump sidecar (start.tcpdump: false
# -> upstream template already just runs `sleep infinity`; privileged:
# true is the chart's own existing default, unchanged here) into the real-
# usage capture sidecar (nwdaf/oai-upf-usage), instead of forking the
# chart's Deployment template. It shares the UPF pod's netns exactly like
# tcpdump would have, so it can passively see real N3 GTP-U traffic.
for d in docs:
    if d.get('kind') == 'Deployment' and d['metadata']['name'] == 'oai-upf':
        for c in d['spec']['template']['spec']['containers']:
            if c['name'] == 'tcpdump':
                # 1.1.0 adds a read-only GET /metrics (aggregate UL/DL bytes, observability/README.md);
                # /counters (used by the NWDAF usage bridge) is unchanged. Versioned tag, published on GHCR.
                c['image'] = 'ghcr.io/d-avancini/5g-intelligent-monitoring/oai-upf-usage:1.1.0'
                c['imagePullPolicy'] = 'IfNotPresent'
                c.pop('command', None)
                c['ports'] = [{'containerPort': 9999}]
                c['readinessProbe'] = {'httpGet': {'path': '/metrics', 'port': 9999}, 'initialDelaySeconds': 5, 'periodSeconds': 5}

# OpenTelemetry tracing (observability/README.md): NFs running one of the instrumented images
# ghcr.io/d-avancini/5g-intelligent-monitoring/oai-<nf>:v2.2.1-otelN get the OTEL_* environment read by liboai_otel.so. Same
# alloy-traces Service (OTLP/HTTP) and Tempo backend as the free5GC traces; core=oai marks the core.
OTEL_ENDPOINT = 'http://alloy-traces.observability.svc.cluster.local:4318'
for d in docs:
    if d.get('kind') != 'Deployment':
        continue
    for c in d['spec']['template']['spec']['containers']:
        m = re.match(r'^ghcr\.io/d-avancini/5g-intelligent-monitoring/oai-(\w+):v[0-9.]+-otel\d+$', c.get('image', ''))
        if not m or c['name'] != m.group(1):
            continue
        otel = {
            'OTEL_SERVICE_NAME': 'oai-' + m.group(1),
            'OTEL_RESOURCE_ATTRIBUTES': 'core=oai',
            'OTEL_EXPORTER_OTLP_ENDPOINT': OTEL_ENDPOINT,
            'OTEL_EXPORTER_OTLP_PROTOCOL': 'http/protobuf',
            'OTEL_TRACES_EXPORTER': 'otlp',
            'OTEL_TRACES_SAMPLER': 'always_on',
            'OTEL_PROPAGATORS': 'tracecontext,baggage',
        }
        env = c.setdefault('env', [])
        for k, v in otel.items():
            if not any(e.get('name') == k for e in env):
                env.append({'name': k, 'value': v})

docs.append({
    'apiVersion': 'v1', 'kind': 'Service',
    # `app: oai-upf-usage` on the SERVICE itself (not just its selector) is what the ServiceMonitor in
    # scripts/render/render-oai-metrics.py matches -- a ServiceMonitor selects on the Service's own labels, not
    # its spec.selector (the same convention already applies to nwdaf-exporter, nwdaf/README.md).
    'metadata': {'name': 'oai-upf-usage', 'namespace': 'oai5gc', 'labels': {'app': 'oai-upf-usage'}},
    'spec': {
        'selector': {'app.kubernetes.io/name': 'oai-upf', 'app.kubernetes.io/instance': 'oai5gc'},
        'ports': [{'name': 'port-9999', 'port': 9999, 'targetPort': 9999}],
    },
})

print(yaml.safe_dump_all(docs, sort_keys=False))
