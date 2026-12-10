#!/usr/bin/env python3
"""Renders the multi-core platform-metrics PrometheusRule and the oai-upf-usage ServiceMonitor
(namespace observability) -> manifests/oai-metrics.json.

Two recording rules turn kube-state-metrics (ALREADY covering every namespace, no ServiceMonitor change
needed) into the same `core`/`network_function` contract for BOTH cores:
  fiveg_nf_up{core="oai"|"free5gc",network_function=<nf>}
  fiveg_nf_restarts_total{core="oai"|"free5gc",network_function=<nf>}

A second rule group normalises the free5GC UPF uplink traffic into
the same `fiveg_upf_uplink_bytes_total{core=...}` name the OAI capture sidecar already uses, from the gtp5g `upfgtp`
device's kernel rx counter that kubelet/cAdvisor ALREADY exports (no new exporter, no privilege). A ServiceMonitor
scrapes the free5GC nwdaf-adapter's aggregate PFCP usage-report counters (downlink).

This is purely ADDITIVE (observability/README.md): free5GC's own already-validated KPI path in
analytics-service (native `up{namespace="free5gc"}`/`free5gc_sbi_*`) is untouched and stays the source of
truth there; `fiveg_nf_up`/`fiveg_nf_restarts_total` give a single, uniform NF-availability/restarts query
across both cores without mixing two differently-named metrics in one PromQL query. The `tcpdump` sidecar and `oai5gc-mysql`/
`mongodb` (dependencies, not 5G NFs) are excluded so `network_function` only ever takes a real NF name.
"""
import json
from pathlib import Path

R = Path(__file__).resolve().parents[2]
NS = 'observability'

OAI_NFS = 'amf|ausf|nrf|smf|udm|udr|upf'
FREE5GC_NFS = 'amf|ausf|chf|nrf|nssf|pcf|smf|udm|udr|upf|webui'


def _rule(metric, agg):
    def one(core, namespace, nfs):
        return ('label_replace(label_replace(%s by (container) (%s{namespace="%s", container=~"%s"}), '
                '"network_function", "$1", "container", "(.*)"), "core", "%s", "", "")'
                % (agg, metric, namespace, nfs, core))
    return one('oai', 'oai5gc', OAI_NFS) + '\n  or\n' + one('free5gc', 'free5gc', FREE5GC_NFS)


NF_UP = _rule('kube_pod_container_status_ready', 'max')
NF_RESTARTS = _rule('kube_pod_container_status_restarts_total', 'sum')

rule = {
    'apiVersion': 'monitoring.coreos.com/v1', 'kind': 'PrometheusRule',
    'metadata': {'name': 'fiveg-oai-platform-metrics', 'namespace': NS, 'labels': {'release': 'monitoring'}},
    'spec': {'groups': [{
        'name': 'fiveg-oai-platform-metrics', 'interval': '30s',
        'rules': [
            {'record': 'fiveg_nf_up', 'expr': NF_UP},
            {'record': 'fiveg_nf_restarts_total', 'expr': NF_RESTARTS},
        ],
    }]},
}
# free5GC UPF uplink: inner IP packets the UPFs decapsulated towards N6 (gtp5g counts rx on `upfgtp`, never tx). Every UPF of
# the core: the central one (Helm) and, since the traffic steering on the core (steering/README.md), the PSAs
# upf-edge1/upf-edge2 behind the I-UPF. Only the N6 anchor of a path decapsulates (the I-UPF relays N3 -> N9 without
# touching `upfgtp`), so each packet is counted once whichever branch it takes.
UPF_UL_FREE5GC = ('label_replace(label_replace(label_replace('
                  'sum(container_network_receive_bytes_total{namespace="free5gc",pod=~"free5gc-free5gc-upf-upf-.*|upf-iupf-.*|upf-edge1-.*|upf-edge2-.*",interface="upfgtp"}), '
                  '"core", "free5gc", "", ""), "origin", "kernel-netdev", "", ""), "scope", "aggregate", "", "")')
upf_rule = {
    'apiVersion': 'monitoring.coreos.com/v1', 'kind': 'PrometheusRule',
    'metadata': {'name': 'fiveg-upf-traffic', 'namespace': NS, 'labels': {'release': 'monitoring'}},
    'spec': {'groups': [{
        'name': 'fiveg-upf-traffic', 'interval': '30s',
        'rules': [{'record': 'fiveg_upf_uplink_bytes_total', 'expr': UPF_UL_FREE5GC}],
    }]},
}
# free5GC UPF downlink: aggregate PFCP usage-report counters of the free5GC nwdaf-adapter (namespace nwdaf, :9107).
adapter_usage_sm = {
    'apiVersion': 'monitoring.coreos.com/v1', 'kind': 'ServiceMonitor',
    'metadata': {'name': 'nwdaf-adapter-usage', 'namespace': NS},
    'spec': {'namespaceSelector': {'matchNames': ['nwdaf']}, 'selector': {'matchLabels': {'app': 'nwdaf-adapter'}},
             'endpoints': [{'port': 'port-9107', 'path': '/metrics', 'interval': '30s'}]},
}
# Scrapes the real, aggregate UPF traffic counters (nwdaf/oai-upf-usage) -- a normal pull
# target, unlike the span-metrics path above which is pushed via remote-write.
upf_usage_sm = {
    'apiVersion': 'monitoring.coreos.com/v1', 'kind': 'ServiceMonitor',
    'metadata': {'name': 'oai-upf-usage', 'namespace': NS},
    'spec': {'namespaceSelector': {'matchNames': ['oai5gc']}, 'selector': {'matchLabels': {'app': 'oai-upf-usage'}},
             'endpoints': [{'port': 'port-9999', 'path': '/metrics', 'interval': '30s'}]},
}
(R / 'manifests/oai-metrics.json').write_text(
    json.dumps({'apiVersion': 'v1', 'kind': 'List', 'items': [rule, upf_usage_sm, upf_rule, adapter_usage_sm]}, indent=2))
print('wrote', R / 'manifests/oai-metrics.json')
