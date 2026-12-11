#!/usr/bin/env python3
"""Isolated OAI NWDAF instance (namespace nwdaf-oai): reuses the
same core rendering as the free5GC-facing pipeline (nwdaf_render_lib), pointed at OAI
Core's AMF/SMF instead. Its own mongo/gateway/ConfigMaps -- fully independent
of the "nwdaf" namespace, which this script never touches.
nwdaf-exporter-oai: the same nwdaf-exporter image as the free5GC pipeline's
nwdaf-exporter (namespace nwdaf), pointed at this namespace's own NBI
gateway instead, with ENABLE_ABNORMAL_BEHAVIOUR enabled (OAI SMF v2.2.1 does not
natively emit the QOS_MON data oai-nwdaf-engine-ads needs: nwdaf-adapter-oai's usage
bridge closes that gap -- purely a config change, never a code branch).

nwdaf-adapter-oai: the same nwdaf-adapter image as the free5GC pipeline's
nwdaf-adapter, running OAIProvider
(CORE_PROVIDER=oai) instead of Free5GCProvider. OAIProvider is a
complementary usage bridge ONLY (no NUM_OF_UE/UE_MOBILITY/SESS_SUCC_RATIO
duplication -- those stay fully native via oai-nwdaf-sbi): it polls the real
per-UE GTP-U byte/packet counters captured by the UPF's own usage-capture
sidecar (nwdaf/oai-upf-usage, wired in via core/oai/postrender.py)
and forwards them as QOS_MON samples through oai-nwdaf-sbi's own /test/smf
route, closing the one real gap of the OAI pipeline: OAI UPF v2.2.1 never
implements PFCP volume measurement, so SMF's own native QOS_MON code never
fires on its own. See nwdaf/README.md for the full assessment.
"""
import json
from pathlib import Path
from nwdaf_render_lib import render_nwdaf_core, render_exporter

R = Path(__file__).resolve().parents[2]
OAI_AMF = 'oai-amf.oai5gc.svc.cluster.local'
OAI_SMF = 'oai-smf.oai5gc.svc.cluster.local'
# OAI Core's SBI listens on port 80 for every NF (config.yaml sbi.port), not
# free5GC's 8000; the base library only swaps the hostname, so the ":8000"
# baked into the upstream AMF_IP_ADDR/SMF_IP_ADDR strings needs fixing too.
PORT_FIX = {OAI_AMF + ':8000': OAI_AMF + ':80', OAI_SMF + ':8000': OAI_SMF + ':80'}
# The upstream compose file bakes EVENT_NOTIFY_URI as the bare service name
# "oai-nwdaf-sbi" (valid on a flat docker-compose network). In k8s, AMF/SMF
# (namespace oai5gc) need to call back into oai-nwdaf-sbi (namespace
# nwdaf-oai) -- a bare short name only resolves within the caller's own
# namespace, so the callback silently fails ("Cannot get response") unless
# the FQDN is used instead. Confirmed via live AMF/SMF logs (M3.6.3): both
# NFs natively detect the subscribed event and attempt the POST, but resolve
# nothing until this FQDN is used -- this is a k8s DNS-topology fix, not a
# behavior change to the notification protocol/payload itself.
NOTIFY_FIX = {'http://oai-nwdaf-sbi:8080': 'http://oai-nwdaf-sbi.nwdaf-oai.svc.cluster.local:8080'}
PORT_FIX.update(NOTIFY_FIX)
docs = render_nwdaf_core('nwdaf-oai', OAI_AMF, OAI_SMF, extra_replace=PORT_FIX)

docs += render_exporter(
    'nwdaf-oai', 'nwdaf-exporter-oai', 'ghcr.io/d-avancini/5g-intelligent-monitoring/nwdaf-exporter:1.0.0',
    {
        'NWDAF_URL': 'http://oai-nwdaf-nbi-gateway:8000',
        'UE_SUPIS': 'imsi-208930000000001',
        'POLL_INTERVAL': '15',
        'WINDOW_HOURS': '24',
        'CORE_PROVIDER': 'oai',
        'CORE_ID': 'oai',
        'NWDAF_PROVIDER': 'oai',
        # nwdaf-adapter-oai's OAIUsageCollector bridges real
        # per-UE usage into qosmonlist, and
        # oai-nwdaf-engine-ads was confirmed processing real samples
        # end-to-end (no more KeyError: 'qosmonlist') -- capability flipped
        # on, still purely config-driven, no exporter code changed.
        'ENABLE_ABNORMAL_BEHAVIOUR': 'true',
        # events.py's ABNORMAL_BEHAVIOUR callback URI defaults to the
        # free5GC pipeline's own Service name; this pipeline runs under a
        # different name (nwdaf-exporter-oai) in a different namespace
        # (nwdaf-oai, same cross-namespace-DNS reasoning as the SBI/AMF
        # notify-URI fix above), so it must be told its own real address.
        'EVENTS_NOTIFICATION_URI': 'http://nwdaf-exporter-oai.nwdaf-oai.svc.cluster.local:19106/notification',
    },
    [9105, 19106], True,
)
# readinessProbe already targets ports[0]=9105 (the metrics port, always
# listening) by default -- correct as-is even with ENABLE_ABNORMAL_BEHAVIOUR=
# false, since events.py's run() then returns immediately and never opens
# the 19106 callback socket at all.

docs += render_exporter(
    'nwdaf-oai', 'nwdaf-adapter-oai', 'ghcr.io/d-avancini/5g-intelligent-monitoring/nwdaf-adapter:1.1.7',
    {
        'CORE_PROVIDER': 'oai',
        'CORE_ID': 'oai',
        'POLL_INTERVAL': '15',
        'OAI_UPF_USAGE_URL': 'http://oai-upf-usage.oai5gc.svc.cluster.local:9999',
        'NWDAF_SBI_URL': 'http://oai-nwdaf-sbi:8080',
        'OAI_MONGO_URI': 'mongodb://oai-nwdaf-database:27017',
        'OAI_MONGO_DB': 'testing',
        'OAI_MONGO_SMF_COLLECTION': 'smf',
        'OAI_USAGE_STATE_FILE': '/data/oai-usage-forwarded.json',
        # session-aware usage bridge (adapter >= 1.1.4): a session with no newer event, no traffic and older than this is treated as concluded
        'OAI_SESSION_EXPIRY_HOURS': '336',
    },
    [], True,
)
# Adapter has no listening socket (same as the free5GC pipeline's own
# nwdaf-adapter in render-nwdaf.py).
for d in docs:
    if d['kind'] == 'Deployment' and d['metadata']['name'] == 'nwdaf-adapter-oai':
        d['spec']['template']['spec']['containers'][0].pop('readinessProbe', None)

# A Service with an empty ports list (the adapter has no listening socket)
# is rejected outright by the API server -- same final filter render-nwdaf.py
# applies for its own nwdaf-adapter Service.
docs = [d for d in docs if not (d['kind'] == 'Service' and not d['spec']['ports'])]

(R / 'manifests').mkdir(parents=True, exist_ok=True)
(R / 'manifests/nwdaf-oai.json').write_text(json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': docs}, indent=2))
