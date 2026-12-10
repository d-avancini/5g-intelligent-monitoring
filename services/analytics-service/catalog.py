"""Internal catalog of PromQL/LogQL queries. Every query text is built by a function here from
validated, allow-listed parameters -- no endpoint accepts a query string from a caller (no
arbitrary PromQL or LogQL is accepted). Adding a new query means adding a function here, not exposing a
free-text field.

Only free5GC exposes the free5gc_* business metrics used in the first Prometheus section below; OAI CN5G
has none (observability/README.md), so its own section further down reads DERIVED series instead
(kube-state-metrics, span metrics) -- see observability/README.md. NWDAF exporter series (`nwdaf_*`) are a
third, separate section (services/README.md): a real analytics domain, never mixed into
the operational NF metrics above it or exposed to a caller as anything but `nwdaf_analyzer.py` output.
"""
from semantics import CORES

# NF -> the `container`/`service_name` label value each core's workloads use. Anything not listed here
# is rejected by nf_of() before it can reach a query string.
FREE5GC_NFS = ('amf', 'ausf', 'chf', 'nrf', 'nssf', 'pcf', 'smf', 'udm', 'udr', 'upf', 'webui')
OAI_NFS = ('amf', 'ausf', 'nrf', 'smf', 'udm', 'udr', 'upf')
NFS_BY_CORE = {'free5gc': FREE5GC_NFS, 'oai': OAI_NFS}
# free5GC NFs that actually expose a Prometheus /metrics endpoint (verified against the live cluster;
# NRF, UPF and WebUI do not: their KPIs/status fall back to `up`/restarts only, never business metrics).
FREE5GC_SBI_NFS = ('amf', 'ausf', 'chf', 'nssf', 'pcf', 'smf', 'udm', 'udr')
# OAI NFs that speak SBI over HTTP (real spans exist for these, confirmed live); UPF speaks PFCP, not SBI.
OAI_SBI_NFS = ('amf', 'ausf', 'nrf', 'smf', 'udm', 'udr')
# Per-NF facts the capability matrix declares (capabilities.py, services/README.md):
#  * SBI producers -- NFs that serve 3GPP SBI requests at all (UPF speaks PFCP/GTP-U; WebUI is not a 3GPP NF), so
#    SBI KPIs are "not applicable" elsewhere, never "unsupported";
#  * native metrics -- NFs whose own Prometheus /metrics endpoint is scraped (`up`, free5gc_* series).
SBI_PRODUCER_NFS = {'free5gc': ('amf', 'ausf', 'chf', 'nrf', 'nssf', 'pcf', 'smf', 'udm', 'udr'), 'oai': OAI_SBI_NFS}
NATIVE_METRICS_NFS = {'free5gc': FREE5GC_SBI_NFS, 'oai': ()}

NAMESPACE_BY_CORE = {'free5gc': 'free5gc', 'oai': 'oai5gc'}


def core_of(core):
    if core not in CORES:
        raise ValueError('unknown core %r' % (core,))
    return core


def nf_of(core, nf):
    nfs = NFS_BY_CORE[core_of(core)]
    if nf not in nfs:
        raise ValueError('unknown network function %r for core %r (expected one of %s)' % (nf, core, nfs))
    return nf


def _lbl(**labels):
    return '{' + ','.join('%s="%s"' % (k, v) for k, v in labels.items() if v is not None) + '}'


# ---- Prometheus (free5GC only) -----------------------------------------------------------------------

def q_up(core, nf):
    ns = NAMESPACE_BY_CORE[core]
    return 'max(up{namespace="%s",container="%s"})' % (ns, nf_of(core, nf))


def q_pod_ready(core, nf):
    """Kubernetes' OWN readiness signal (kube-state-metrics),
    independent of whether Prometheus can reach this NF's own /metrics scrape target -- the two can
    genuinely disagree (a pod can be fully Ready while only its ServiceMonitor target is unreachable).
    Not available as an independent signal for OAI: `fiveg_nf_up` (catalog.q_oai_nf_up) IS this same
    metric there (see the recording rule of scripts/render/render-oai-metrics.py), so OAI has no separate
    telemetry-vs-platform distinction to query -- documented limitation, not an oversight."""
    ns = NAMESPACE_BY_CORE[core]
    return 'max(kube_pod_container_status_ready{namespace="%s",container="%s"})' % (ns, nf_of(core, nf))


def q_up_timestamp(core, nf):
    """Epoch seconds of the target's OWN last scrape sample (Prometheus `timestamp()`), for freshness --
    not the query evaluation time an instant query otherwise returns."""
    ns = NAMESPACE_BY_CORE[core]
    return 'timestamp(up{namespace="%s",container="%s"})' % (ns, nf_of(core, nf))


def q_restarts(core, nf, window):
    ns = NAMESPACE_BY_CORE[core]
    return 'sum(increase(kube_pod_container_status_restarts_total{namespace="%s",container="%s"}[%s]))' % (ns, nf_of(core, nf), window)


def q_sbi_inbound_rate(core, nf, window):
    ns = NAMESPACE_BY_CORE[core]
    return 'sum(rate(free5gc_sbi_inbound_request_total{namespace="%s",container="%s"}[%s]))' % (ns, nf_of(core, nf), window)


def q_sbi_inbound_error_rate(core, nf, window):
    ns = NAMESPACE_BY_CORE[core]
    return ('sum(rate(free5gc_sbi_inbound_request_total{namespace="%s",container="%s",status_code=~"^[45].*"}[%s]))'
            % (ns, nf_of(core, nf), window))


def q_sbi_inbound_latency_p95(core, nf, window):
    ns = NAMESPACE_BY_CORE[core]
    return ('histogram_quantile(0.95, sum(rate(free5gc_sbi_inbound_request_duration_seconds_bucket'
            '{namespace="%s",container="%s"}[%s])) by (le))' % (ns, nf_of(core, nf), window))


def q_registered_ues(core):
    ns = NAMESPACE_BY_CORE[core]
    return 'sum(free5gc_amf_business_ue_gmm_state_count{namespace="%s"})' % ns


def q_active_pdu_sessions(core):
    ns = NAMESPACE_BY_CORE[core]
    return 'sum(free5gc_amf_business_active_pdu_session_current_count{namespace="%s"})' % ns


def q_gmm_transitions(core, window):
    ns = NAMESPACE_BY_CORE[core]
    return 'sum(increase(free5gc_amf_business_ue_gmm_transitions_total{namespace="%s"}[%s]))' % (ns, window)


def q_pdu_session_events(core, window):
    ns = NAMESPACE_BY_CORE[core]
    return 'sum(increase(free5gc_amf_business_pdu_session_events_total{namespace="%s"}[%s]))' % (ns, window)


PROMETHEUS_QUERIES = {
    'nf_up': q_up, 'nf_up_timestamp': q_up_timestamp, 'nf_restarts': q_restarts,
    'nf_sbi_inbound_rate': q_sbi_inbound_rate, 'nf_sbi_inbound_error_rate': q_sbi_inbound_error_rate,
    'nf_sbi_inbound_latency_p95': q_sbi_inbound_latency_p95,
}


# ---- OAI CN5G: platform (kube-state, via the fiveg_nf_* recording rules, scripts/render-oai-metrics.py)
#      and SBI RED metrics (span metrics, real OTel spans, observability/alloy-traces.alloy) ------------
# OAI exposes no native Prometheus business metrics (observability/README.md): every query below
# reads a DERIVED series (kube-state-metrics or the spanmetrics connector), never a metric the NF itself
# emits -- `origin` on the resulting KPI (metrics_analyzer.py) always says so.

def q_oai_nf_up(nf):
    return 'fiveg_nf_up{core="oai",network_function="%s"}' % nf_of('oai', nf)


def q_oai_nf_up_timestamp(nf):
    """Epoch seconds of `fiveg_nf_up`'s own last recording-rule evaluation (mirrors q_up_timestamp for
    free5GC). Added for the anomaly-detection calibration work (services/README.md
    finding: oai_nf_status() had no freshness/staleness check at all, unlike its free5GC counterpart) --
    read only by anomaly_engine.py, metrics_analyzer.py's existing OAI path is unchanged."""
    return 'timestamp(fiveg_nf_up{core="oai",network_function="%s"})' % nf_of('oai', nf)


def q_oai_nf_restarts(nf, window):
    return 'sum(increase(fiveg_nf_restarts_total{core="oai",network_function="%s"}[%s]))' % (nf_of('oai', nf), window)


def _oai_span_selector(nf, extra=''):
    return '{core="oai",service_name="oai-%s",span_kind="SPAN_KIND_SERVER"%s}' % (nf_of('oai', nf), extra)


def q_oai_sbi_inbound_rate(nf, window):
    return 'sum(rate(traces_spanmetrics_calls_total%s[%s]))' % (_oai_span_selector(nf), window)


def q_oai_sbi_inbound_error_rate(nf, window):
    return 'sum(rate(traces_spanmetrics_calls_total%s[%s]))' % (
        _oai_span_selector(nf, ',http_response_status_code=~"4..|5.."'), window)


def q_oai_sbi_inbound_latency_p95_ms(nf, window):
    # traces_spanmetrics_duration_milliseconds_bucket is already in milliseconds (the connector's own
    # histogram unit); unlike free5gc_sbi_inbound_request_duration_seconds_bucket, no unit conversion is
    # needed downstream (metrics_analyzer.py uses this value as-is).
    return 'histogram_quantile(0.95, sum(rate(traces_spanmetrics_duration_milliseconds_bucket%s[%s])) by (le))' % (
        _oai_span_selector(nf), window)


def q_oai_upf_uplink_bytes_rate(window):
    return 'sum(rate(fiveg_upf_uplink_bytes_total{core="oai"}[%s]))' % window


def q_oai_upf_downlink_bytes_rate(window):
    return 'sum(rate(fiveg_upf_downlink_bytes_total{core="oai"}[%s]))' % window


# ---- free5GC UPF traffic (services/README.md) ---------------------------------
# Two real, attributable, unprivileged sources (never the UE count, logs or NWDAF analytics):
#  * uplink   -- the gtp5g `upfgtp` device's kernel rx_bytes (inner IP packets decapsulated by the UPF towards
#                N6), collected by kubelet/cAdvisor and normalised by the recording rule of
#                scripts/render-oai-metrics.py into fiveg_upf_uplink_bytes_total{core="free5gc"} (origin
#                kernel-netdev). gtp5g v0.9.5 never accounts tx bytes on that device: no downlink there.
#  * downlink -- PFCP Usage Reports measured by the UPF (URR) and kept by the SMF OAM, counted once each by the
#                free5GC nwdaf-adapter (fiveg_upf_downlink_bytes_total{core="free5gc"}, origin pfcp-usage-report).
#                Exact, but the SMF keeps only 256 reports per session: lost reports are counted
#                (fiveg_upf_usage_report_gaps_total) and make the KPI unknown, never a lower value.
UPF_UPLINK_MAX_AGE_S = 120        # cAdvisor scrape (30s) + recording rule (30s), with margin
UPF_USAGE_REPORT_MAX_AGE_S = 75   # one report per session every 10s + adapter poll 15s + scrape 30s, with margin


def q_free5gc_upf_uplink_bytes_rate(window):
    return 'sum(rate(fiveg_upf_uplink_bytes_total{core="free5gc"}[%s]))' % window


def q_free5gc_upf_downlink_bytes_rate(window):
    return 'sum(rate(fiveg_upf_downlink_bytes_total{core="free5gc"}[%s]))' % window


def q_free5gc_upf_uplink_source_age():
    """Seconds since kubelet/cAdvisor last sampled the upfgtp counter (the recorded series' own timestamp is
    only the rule evaluation time, so freshness is read from the source)."""
    return 'time() - max(timestamp(container_network_receive_bytes_total{namespace="free5gc",interface="upfgtp"}))'


def q_free5gc_upf_usage_report_age():
    return 'time() - max(fiveg_upf_usage_report_last_end_timestamp_seconds{core="free5gc"})'


def q_free5gc_upf_usage_report_gaps(window):
    return 'sum(increase(fiveg_upf_usage_report_gaps_total{core="free5gc"}[%s]))' % window


def q_free5gc_upf_usage_report_sessions():
    return 'sum(fiveg_upf_usage_report_sessions{core="free5gc"})'


# ---- Capability presence probes (services/README.md) -------------------------
# One cheap `count()` per capability: says whether the underlying series exists right now (data present vs
# supported-but-no-sample). Fixed text, no parameter at all.
CAPABILITY_PRESENCE = {
    ('free5gc', 'NF_HEALTH'): 'count(up{namespace="free5gc"})',
    ('oai', 'NF_HEALTH'): 'count(fiveg_nf_up{core="oai"})',
    ('free5gc', 'SBI_REQUEST_RATE'): 'count(free5gc_sbi_inbound_request_total{namespace="free5gc"})',
    ('oai', 'SBI_REQUEST_RATE'): 'count(traces_spanmetrics_calls_total{core="oai",span_kind="SPAN_KIND_SERVER"})',
    ('free5gc', 'SBI_ERROR_RATE'): 'count(free5gc_sbi_inbound_request_total{namespace="free5gc"})',
    ('oai', 'SBI_ERROR_RATE'): 'count(traces_spanmetrics_calls_total{core="oai",span_kind="SPAN_KIND_SERVER"})',
    ('free5gc', 'SBI_LATENCY_P95'): 'count(free5gc_sbi_inbound_request_duration_seconds_bucket{namespace="free5gc"})',
    ('oai', 'SBI_LATENCY_P95'): 'count(traces_spanmetrics_duration_milliseconds_bucket{core="oai",span_kind="SPAN_KIND_SERVER"})',
    ('free5gc', 'UPF_UPLINK_THROUGHPUT'): 'count(fiveg_upf_uplink_bytes_total{core="free5gc"})',
    ('oai', 'UPF_UPLINK_THROUGHPUT'): 'count(fiveg_upf_uplink_bytes_total{core="oai"})',
    ('free5gc', 'UPF_DOWNLINK_THROUGHPUT'): 'count(fiveg_upf_downlink_bytes_total{core="free5gc"})',
    ('oai', 'UPF_DOWNLINK_THROUGHPUT'): 'count(fiveg_upf_downlink_bytes_total{core="oai"})',
    ('free5gc', 'REGISTERED_UE_COUNT'): 'count(free5gc_amf_business_ue_gmm_state_count{namespace="free5gc"})',
    ('free5gc', 'ACTIVE_PDU_SESSION_COUNT'): 'count(free5gc_amf_business_active_pdu_session_current_count{namespace="free5gc"})',
    ('free5gc', 'MOBILITY_INFORMATION'): 'count(nwdaf_ue_mobility_location_info{core="free5gc"})',
    ('oai', 'MOBILITY_INFORMATION'): 'count(nwdaf_ue_mobility_location_info{core="oai"})',
    ('free5gc', 'NF_PLATFORM_STATE'): 'count(kube_pod_container_status_ready{namespace="free5gc"})',
    ('oai', 'NF_PLATFORM_STATE'): 'count(fiveg_nf_up{core="oai"})',
    ('free5gc', 'NF_NATIVE_TELEMETRY'): 'count(up{namespace="free5gc"})',
    ('free5gc', 'NF_RESTART_COUNT'): 'count(kube_pod_container_status_restarts_total{namespace="free5gc"})',
    ('oai', 'NF_RESTART_COUNT'): 'count(fiveg_nf_restarts_total{core="oai"})',
}


def q_capability_presence(core, capability_id):
    return CAPABILITY_PRESENCE.get((core_of(core), capability_id))


# ---- NWDAF analytics (both cores) ---------------------------------------------------------------------
# The two nwdaf-exporter instances (nwdaf/README.md) already normalise both OAI-NWDAF pipelines into
# `nwdaf_*{core="free5gc"|"oai"}` series in Prometheus -- this catalog only reads them, never MongoDB or
# the OAI-NWDAF SBI/engine APIs directly (those are read-only diagnostic tools during validation, never a
# runtime path). Every metric name and label here was confirmed live before writing these functions
# (services/README.md). `core` is validated the same way as everywhere else.

NWDAF_ANALYTIC_IDS = ('NUM_OF_UE', 'SESS_SUCC_RATIO', 'UE_MOBILITY', 'UE_COMMUNICATION', 'ABNORMAL_BEHAVIOUR')
# The ADS engine only ever notifies this one exception category in this lab (verified live); kept as an
# explicit, allow-listed filter value -- never a label a caller can widen.
NWDAF_ADS_EXCEPTION = 'UNEXPECTED_LARGE_RATE_FLOW'


def q_nwdaf_num_of_ue(core):
    return 'nwdaf_network_performance_num_ue{core="%s"}' % core_of(core)


def q_nwdaf_num_of_ue_gate(core):
    return 'nwdaf_query_success{core="%s"}' % core_of(core)


def q_nwdaf_sess_succ_ratio(core):
    return 'nwdaf_network_performance_session_absolute_num{core="%s"}' % core_of(core)


def q_nwdaf_sess_succ_ratio_gate(core):
    return 'nwdaf_smf_query_success{core="%s"}' % core_of(core)


def q_nwdaf_ue_mobility_gate(core):
    return 'nwdaf_ue_mobility_query_success{core="%s"}' % core_of(core)


def q_nwdaf_ue_mobility_locations(core):
    """Vector query (one row per SUPI, not a scalar): the exporter carries the raw SUPI as a label
    (verified live), so nwdaf_analyzer.py pseudonymizes it before anything leaves the service."""
    return 'nwdaf_ue_mobility_location_info{core="%s"}' % core_of(core)


def q_nwdaf_ue_mobility_timestamps(core):
    return 'nwdaf_ue_mobility_location_timestamp_seconds{core="%s"}' % core_of(core)


def q_nwdaf_ue_communication_gate(core):
    return 'nwdaf_ue_communication_query_success{core="%s"}' % core_of(core)


def q_nwdaf_ue_communication_uplink_bytes(core):
    return 'nwdaf_ue_communication_uplink_bytes{core="%s"}' % core_of(core)


def q_nwdaf_ue_communication_downlink_bytes(core):
    return 'nwdaf_ue_communication_downlink_bytes{core="%s"}' % core_of(core)


def q_nwdaf_ue_communication_duration_seconds(core):
    return 'nwdaf_ue_communication_duration_seconds{core="%s"}' % core_of(core)


def q_nwdaf_ue_communication_uplink_stddev(core):
    return 'nwdaf_ue_communication_uplink_standard_deviation_bytes{core="%s"}' % core_of(core)


def q_nwdaf_ue_communication_downlink_stddev(core):
    return 'nwdaf_ue_communication_downlink_standard_deviation_bytes{core="%s"}' % core_of(core)


def q_nwdaf_abnormal_behaviour_gate(core):
    return 'nwdaf_abnormal_behaviour_subscription_up{core="%s"}' % core_of(core)


def q_nwdaf_abnormal_behaviour_ratio(core):
    return 'nwdaf_abnormal_behaviour_ratio{core="%s",exception="%s"}' % (core_of(core), NWDAF_ADS_EXCEPTION)


def q_nwdaf_abnormal_behaviour_notification_timestamp(core):
    return 'nwdaf_abnormal_behaviour_notification_timestamp_seconds{core="%s",exception="%s"}' % (core_of(core), NWDAF_ADS_EXCEPTION)


def q_nwdaf_exporter_info(core):
    return 'nwdaf_exporter_info{core="%s"}' % core_of(core)


def q_nwdaf_upf_traffic_recent(core, window):
    """UPF throughput (observability/README.md), used only to build cross-signal evidence for an
    ABNORMAL_BEHAVIOUR correlation -- never mixed into the NWDAF analytic value itself."""
    if core != 'oai':
        raise ValueError('UPF traffic throughput is only available for core=oai (docs/oai-metrics.md)')
    return 'sum(rate(fiveg_upf_uplink_bytes_total{core="oai"}[%s])) + sum(rate(fiveg_upf_downlink_bytes_total{core="oai"}[%s]))' % (window, window)


# ---- Loki (both cores) --------------------------------------------------------------------------------

# AMF NAS/GMM lines a REGISTRATION classification uses (registration.py), nothing else.
REGISTRATION_LOG_QUERY = {
    'free5gc': '{core="free5gc", service_name="amf"} |~ "Registration|Authentication Reject|T3550 Expires|UE Context released, abort"',
    'oai': '{core="oai", service_name="amf"} |= "5GMM state transition:" |~ "REGISTRATION_|AUTHENTICATION_REJECT_SENT"',
}


def q_registration_lines(core):
    return REGISTRATION_LOG_QUERY[core_of(core)]


SEVERITY_LEVELS = {
    'info': ('info',), 'warning': ('warn', 'warning'), 'error': ('error',), 'critical': ('critical', 'fatal'),
}


def loki_selector(core, nf=None, severity=None):
    labels = _lbl(core=core, service_name=nf_of(core, nf) if nf else None)
    if labels == '{}':
        labels = '{core="%s"}' % core
    filt = ''
    if severity:
        if severity not in SEVERITY_LEVELS:
            raise ValueError('unknown severity %r' % (severity,))
        levels = SEVERITY_LEVELS[severity]
        filt = ' | detected_level=~"%s"' % '|'.join(levels)
    return labels + filt


def q_log_count(core, window, nf=None, severity=None):
    return 'sum(count_over_time(%s[%s]))' % (loki_selector(core, nf, severity), window)


def q_error_log_count(core, window, nf=None):
    return 'sum(count_over_time(%s | detected_level=~"error|critical|fatal" [%s]))' % (loki_selector(core, nf), window)
