"""Turns raw Prometheus series into NF health and KPIs (extended for OAI by observability/README.md).

OAI CN5G exposes no NATIVE Prometheus business metrics: `oai_nf_status`/`oai_nf_kpis`/`oai_network_kpis`
read DERIVED series instead -- kube-state-metrics (`fiveg_nf_up`/`fiveg_nf_restarts_total`, recorded by
`scripts/render-oai-metrics.py`'s PrometheusRule) for platform state, real OpenTelemetry spans
(`traces_spanmetrics_*`, `observability/alloy-traces.alloy`) for SBI RED metrics, and the UPF's own
read-only capture sidecar (`fiveg_upf_*`, `nwdaf/oai-upf-usage`) for traffic. Every KPI these
functions return carries `origin` so a caller never has to guess where a number came from. Registered-UE
and active-PDU-session counts have no reliable non-NWDAF source for OAI and are never invented (Milestone
5): they are simply absent from `oai_network_kpis()`'s output. NWDAF exporter series (`nwdaf_*`) are out
of scope for this whole module either way: nothing here reads them.

Every public function takes an optional `errors` list (services/README.md): a backend
failure is still absorbed here -- the anomaly engine relies on that to mark each rule 'unknown' on its own
-- but a /v1 caller that passes the list can now tell "Prometheus was unreachable" apart from "the series
is absent" and answer `partial: true` instead of a complete-looking empty result.
"""
import math
import time

from catalog import (FREE5GC_SBI_NFS, NFS_BY_CORE, OAI_SBI_NFS, UPF_UPLINK_MAX_AGE_S, UPF_USAGE_REPORT_MAX_AGE_S,
                    q_active_pdu_sessions, q_free5gc_upf_downlink_bytes_rate, q_free5gc_upf_uplink_bytes_rate,
                    q_free5gc_upf_uplink_source_age, q_free5gc_upf_usage_report_age, q_free5gc_upf_usage_report_gaps,
                    q_gmm_transitions, q_oai_nf_restarts, q_oai_nf_up, q_oai_sbi_inbound_error_rate, q_oai_sbi_inbound_latency_p95_ms,
                    q_oai_sbi_inbound_rate, q_oai_upf_downlink_bytes_rate, q_oai_upf_uplink_bytes_rate,
                    q_pod_ready, q_registered_ues, q_restarts, q_sbi_inbound_error_rate, q_sbi_inbound_latency_p95,
                    q_sbi_inbound_rate, q_up, q_up_timestamp)
from clients import BackendError
from models import backend_status_of, kpi_of, nf_health_of, utc_now

def _finite(value):
    """None for NaN/Infinity -- PromQL functions like histogram_quantile() over an empty bucket, or a
    0/0 ratio, legitimately return NaN, and JSON (Starlette's encoder in particular) rejects it outright.
    Treated the same as "no data" everywhere a scalar is consumed below, never surfaced as a value."""
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _present_scalar(prom, query, errors):
    """Like prom.scalar(query), but None (never a fake 0.0) when the series is genuinely absent --
    `rate()`/`sum()` over a series that was never recorded return an EMPTY vector, not a zero one, so this
    distinguishes "no traffic" (a real 0) from "this metric doesn't exist yet" (absent, omit the KPI)."""
    rows = _try(lambda: prom.query(query), errors, 'prometheus')
    if not rows:
        return None
    return _finite(rows[0]['value'][1])


_RESTARTS_UNAVAILABLE = 'restart count unavailable: no kube-state restart series in the window (not assumed to be 0)'


def _try(fn, errors, label):
    try:
        return fn()
    except BackendError as exc:
        errors.append({'source': label, 'error': str(exc)})
        return None


def freshness(prom, core, nf, cfg, errors):
    """(age_seconds, fresh) of the NF's own last Prometheus scrape, using `timestamp()` (the sample's real
    time), not the instant-query evaluation time. None if the series is absent (unknown, not stale)."""
    rows = _try(lambda: prom.query(q_up_timestamp(core, nf)), errors, 'prometheus')
    if not rows:
        return None, None
    ts = float(rows[0]['value'][1])
    age = max(0.0, time.time() - ts)
    return age, age <= cfg.freshness_stale_after_seconds


def _platform_state(prom, core, nf, errors):
    """Kubernetes' OWN readiness signal, queried independently of
    the NF's /metrics scrape (`up`). free5GC only -- OAI's fiveg_nf_up already IS this same signal
    (catalog.q_pod_ready's docstring), so oai_nf_status() has nothing independent to cross-check against."""
    rows = _try(lambda: prom.query(q_pod_ready(core, nf)), errors, 'prometheus')
    if not rows:
        return 'unknown'
    v = _finite(rows[0]['value'][1])
    if v is None:
        return 'unknown'
    return 'ready' if v == 1 else 'not_ready'


def nf_status(prom, core, nf, window, cfg, errors=None):
    """One NF's aggregate health. `status` is the prudent, PLATFORM-corroborated conclusion (never
    'down' from a telemetry problem alone):
      - `up` series absent                              -> telemetry_state 'unknown'
      - `up` == 0, Kubernetes confirms NOT Ready         -> status 'down' (real platform corroboration)
      - `up` == 0, Kubernetes says Ready (or unknown)    -> status 'unknown', telemetry_state 'unavailable'
                                                            (a telemetry/observability problem, never a
                                                            fabricated NF failure -- platform_state/
                                                            telemetry_state say exactly why)
      - `up` == 1, stale sample                          -> status 'degraded', telemetry_state 'stale'
      - `up` == 1, restarted in window >= threshold, or SBI error rate over threshold -> 'degraded'
      - `up` == 1, none of the above                     -> 'up', telemetry_state 'available'
    A restart series that is absent is reported as unavailable, never as "0 restarts".
    """
    reasons, kpis = [], []
    errors = [] if errors is None else errors
    if core == 'oai':
        return oai_nf_status(prom, nf, window, cfg, errors)
    platform_state = _platform_state(prom, core, nf, errors)
    up_rows = _try(lambda: prom.query(q_up(core, nf)), errors, 'prometheus')
    if not up_rows:
        functional = 'down' if platform_state == 'not_ready' else 'unknown'
        reasons = ['no "up" series for this network function: never scraped or not yet up']
        if platform_state == 'not_ready':
            reasons = ['Kubernetes reports the container as not Ready'] + reasons
        return nf_health_of(core, nf, functional, reasons, kpis=[], checked_at=utc_now(),
                            platform_state=platform_state, telemetry_state='unknown')
    up_value = _finite(up_rows[0]['value'][1])
    if up_value is None:
        functional = 'down' if platform_state == 'not_ready' else 'unknown'
        return nf_health_of(core, nf, functional, ['"up" sample is not a finite number'], kpis=[], checked_at=utc_now(),
                            platform_state=platform_state, telemetry_state='unknown')
    age_s, fresh = freshness(prom, core, nf, cfg, errors)
    kpis.append(kpi_of('NF_AVAILABILITY', core, up_value, 'boolean', window, 'normal' if up_value == 1 else 'critical',
                       'prometheus', utc_now(), nf, fresh if fresh is not None else True, origin='native'))
    if up_value == 0:
        telemetry_state = 'unavailable'
        if platform_state == 'not_ready':
            # real, independent platform evidence corroborates the telemetry signal: genuinely down.
            reasons.append('Kubernetes reports the container as not Ready')
            reasons.append('Prometheus scrape target also reports up=0')
            return nf_health_of(core, nf, 'down', reasons, kpis, platform_state=platform_state, telemetry_state=telemetry_state)
        # platform says Ready (or we could not confirm either way): a telemetry/observability problem,
        # never reported as a functional NF failure -- a scrape-only signal must never alone produce
        # NF_UNAVAILABLE.
        if platform_state == 'ready':
            reasons.append('Kubernetes reports the container as Ready, but the Prometheus scrape target '
                          'reports up=0: a telemetry/observability problem, not an observed NF failure')
        else:
            reasons.append('Prometheus scrape target reports up=0, and Kubernetes readiness could not be '
                          'confirmed either way: not enough evidence to conclude the NF itself is down')
        return nf_health_of(core, nf, 'unknown', reasons, kpis, platform_state=platform_state, telemetry_state=telemetry_state)
    telemetry_state = 'available'
    status = 'up'
    if fresh is False:
        telemetry_state = 'stale'
        status = 'degraded'
        reasons.append('last scrape sample is %.0fs old (> %.0fs threshold)' % (age_s, cfg.freshness_stale_after_seconds))
    restarts = _present_scalar(prom, q_restarts(core, nf, window), errors)
    if restarts is not None:
        kpis.append(kpi_of('NF_RESTARTS', core, restarts, 'count', window,
                           'normal' if restarts < cfg.restart_degraded_threshold else 'warning', 'prometheus', utc_now(), nf,
                           origin='kube-state'))
        if restarts >= cfg.restart_degraded_threshold:
            status = 'degraded'
            reasons.append('%d container restart(s) in the last %s (>= threshold %d)' % (restarts, window, cfg.restart_degraded_threshold))
    if nf in FREE5GC_SBI_NFS:
        rate = _present_scalar(prom, q_sbi_inbound_rate(core, nf, window), errors)
        err_rate = _finite(_try(lambda: prom.scalar(q_sbi_inbound_error_rate(core, nf, window)), errors, 'prometheus'))
        if rate is not None and err_rate is not None and rate > 0:
            ratio = err_rate / rate
            kpi_status = 'normal'
            if ratio >= cfg.sbi_error_rate_critical:
                kpi_status, status = 'critical', 'degraded'
            elif ratio >= cfg.sbi_error_rate_warning:
                kpi_status = 'warning'
                status = 'degraded' if status == 'up' else status
            kpis.append(kpi_of('SBI_ERROR_RATE', core, round(ratio, 4), 'ratio', window, kpi_status, 'prometheus', utc_now(), nf,
                               origin='native'))
            if kpi_status != 'normal':
                reasons.append('SBI inbound error ratio %.1f%% over the last %s (>= %.0f%% threshold)'
                              % (ratio * 100, window, cfg.sbi_error_rate_warning * 100))
    if status == 'up' and not reasons:
        reasons.append('up=1, fresh sample, no restarts and no elevated SBI error rate in the window' if restarts is not None
                       else 'up=1, fresh sample and no elevated SBI error rate in the window')
    if restarts is None:
        reasons.append(_RESTARTS_UNAVAILABLE)
    return nf_health_of(core, nf, status, reasons, kpis, platform_state=platform_state, telemetry_state=telemetry_state)


def nf_kpis(prom, core, nf, window, cfg, errors=None):
    """The full KPI set for one NF (catalog.py), independent of the aggregate status verdict.

    Restart count, request rate and p95 latency go through `_present_scalar()`: an absent series omits the
    KPI, never a fabricated 0 (services/README.md). The error-rate numerator keeps
    `prom.scalar()` on purpose -- it is read only when the total-request series is present and > 0, where a
    never-created 4xx/5xx series is a real "0 errors". Every KPI declares `origin`, like OAI's already do."""
    if core == 'oai':
        return oai_nf_kpis(prom, nf, window, cfg, errors)
    errors = [] if errors is None else errors
    out = []
    rows = _try(lambda: prom.query(q_up(core, nf)), errors, 'prometheus')
    up_value = _finite(rows[0]['value'][1]) if rows else None
    if up_value is not None:
        out.append(kpi_of('NF_AVAILABILITY', core, up_value, 'boolean', window, 'normal', 'prometheus', utc_now(), nf,
                          origin='native'))
    restarts = _present_scalar(prom, q_restarts(core, nf, window), errors)
    if restarts is not None:
        out.append(kpi_of('NF_RESTARTS', core, restarts, 'count', window,
                          'normal' if restarts < cfg.restart_degraded_threshold else 'warning', 'prometheus', utc_now(), nf,
                          origin='kube-state'))
    if nf in FREE5GC_SBI_NFS:
        rate = _present_scalar(prom, q_sbi_inbound_rate(core, nf, window), errors)
        if rate is not None:
            out.append(kpi_of('SBI_INBOUND_REQUEST_RATE', core, round(rate, 4), 'requests_per_second', window, 'normal',
                              'prometheus', utc_now(), nf, origin='native'))
        err_rate = _finite(_try(lambda: prom.scalar(q_sbi_inbound_error_rate(core, nf, window)), errors, 'prometheus'))
        if err_rate is not None and rate:
            ratio = err_rate / rate if rate else 0.0
            kpi_status = 'critical' if ratio >= cfg.sbi_error_rate_critical else ('warning' if ratio >= cfg.sbi_error_rate_warning else 'normal')
            out.append(kpi_of('SBI_ERROR_RATE', core, round(ratio, 4), 'ratio', window, kpi_status, 'prometheus', utc_now(), nf,
                              origin='native'))
        p95 = _present_scalar(prom, q_sbi_inbound_latency_p95(core, nf, window), errors)
        if p95 is not None:
            p95_ms = p95 * 1000
            kpi_status = ('critical' if p95_ms >= cfg.sbi_latency_p95_critical_ms
                         else 'warning' if p95_ms >= cfg.sbi_latency_p95_warning_ms else 'normal')
            out.append(kpi_of('SBI_INBOUND_LATENCY_P95', core, round(p95_ms, 2), 'milliseconds', window, kpi_status,
                              'prometheus', utc_now(), nf, origin='native'))
    return out


def network_kpis(prom, core, window, cfg, errors=None, unavailable=None):
    """Core-wide KPIs that are not per-NF.

    Real, now-fixed bug: these three reads used to go through `prom.scalar()`, which returns a fake
    `0.0` for a genuinely ABSENT series (clients.py's own docstring on `query()` already warned of this:
    "callers that need to tell absent apart from present-but-zero check `len(result) == 0` themselves") --
    a real `0` UE count (legitimately nobody registered) was therefore indistinguishable from "this
    series does not exist in Prometheus at all" (e.g. before the exporter's first scrape, or if the
    recording rule was never loaded). Switched to `_present_scalar()` (the same helper
    `oai_network_kpis()` already uses for UPF throughput below): it returns `None` -- the KPI is then
    omitted entirely, never fabricated -- only when the series is truly absent, and a real `0.0` sample
    still produces a KPI with `value=0.0`, `status='normal'`."""
    if core == 'oai':
        return oai_network_kpis(prom, window, cfg, errors)
    errors = [] if errors is None else errors
    out = []
    out.extend(free5gc_upf_kpis(prom, window, errors, unavailable))
    ues = _present_scalar(prom, q_registered_ues(core), errors)
    if ues is not None:
        out.append(kpi_of('REGISTERED_UES', core, ues, 'count', window, 'normal', 'prometheus', utc_now(), origin='native'))
    sessions = _present_scalar(prom, q_active_pdu_sessions(core), errors)
    if sessions is not None:
        out.append(kpi_of('ACTIVE_PDU_SESSIONS', core, sessions, 'count', window, 'normal', 'prometheus', utc_now(), origin='native'))
    transitions = _present_scalar(prom, q_gmm_transitions(core, window), errors)
    if transitions is not None:
        out.append(kpi_of('GMM_TRANSITIONS', core, transitions, 'count', window, 'normal', 'prometheus', utc_now(), origin='native'))
    return out


def _unavailable_kpi(unavailable, name, state, reason):
    if unavailable is not None:
        unavailable.append({'name': name, 'core': 'free5gc', 'state': state, 'reason': reason})


def _freshness(age, max_age, source):
    return {'source_age_s': round(max(age, 0.0), 1), 'max_age_s': max_age, 'source': source}


def free5gc_upf_kpis(prom, window, errors=None, unavailable=None):
    """free5GC UPF throughput (services/README.md). Each KPI is emitted only when its
    real source is present, fresh and complete; otherwise it is omitted and `unavailable` (when given) says
    why -- a missing, stale or incomplete source is `unknown`, never 0 and never "UPF down".

    UPLINK  -- gtp5g `upfgtp` rx bytes (inner IP packets the UPF decapsulated towards N6, IP header
               included), via kubelet/cAdvisor and the recording rule; origin 'kernel-netdev'.
    DOWNLINK -- PFCP Usage Report volumes measured by the UPF (inner payload, inner IP header excluded),
               counted by the free5GC nwdaf-adapter; origin 'pfcp-usage-report'. Lost reports in the window
               (SMF OAM keeps 256 per session) make the value incomplete: omitted, never shown as a lower one."""
    errors = [] if errors is None else errors
    out = []
    before = len(errors)
    age = _present_scalar(prom, q_free5gc_upf_uplink_source_age(), errors)
    if age is None:
        if len(errors) == before:
            _unavailable_kpi(unavailable, 'UPF_UPLINK_THROUGHPUT', 'no_series',
                             'no kubelet/cAdvisor sample of the free5GC UPF upfgtp counter (UPF pod absent or not scraped)')
    elif age > UPF_UPLINK_MAX_AGE_S:
        _unavailable_kpi(unavailable, 'UPF_UPLINK_THROUGHPUT', 'stale',
                         'upfgtp counter not sampled for %ds (> %ds): source stale' % (age, UPF_UPLINK_MAX_AGE_S))
    else:
        ul = _present_scalar(prom, q_free5gc_upf_uplink_bytes_rate(window), errors)
        if ul is not None:
            out.append(kpi_of('UPF_UPLINK_THROUGHPUT', 'free5gc', round(ul, 2), 'bytes_per_second', window, 'normal',
                              'prometheus', utc_now(), origin='kernel-netdev', scope='aggregate',
                              freshness=_freshness(age, UPF_UPLINK_MAX_AGE_S, 'kubelet/cAdvisor sample of the upfgtp counter')))
        elif len(errors) == before:
            _unavailable_kpi(unavailable, 'UPF_UPLINK_THROUGHPUT', 'no_series',
                             'normalised series fiveg_upf_uplink_bytes_total{core="free5gc"} absent (recording rule not loaded yet)')
    before = len(errors)
    age = _present_scalar(prom, q_free5gc_upf_usage_report_age(), errors)
    if age is None:
        if len(errors) == before:
            _unavailable_kpi(unavailable, 'UPF_DOWNLINK_THROUGHPUT', 'no_series',
                             'no PFCP usage-report counter from the free5GC nwdaf-adapter (adapter metrics not scraped)')
        return out
    if age > UPF_USAGE_REPORT_MAX_AGE_S:
        _unavailable_kpi(unavailable, 'UPF_DOWNLINK_THROUGHPUT', 'stale',
                         'no PFCP usage report counted for %ds (> %ds): no active PDU session reporting, or adapter not polling'
                         % (age, UPF_USAGE_REPORT_MAX_AGE_S))
        return out
    gaps = _present_scalar(prom, q_free5gc_upf_usage_report_gaps(window), errors)
    if gaps is not None and gaps > 0:
        _unavailable_kpi(unavailable, 'UPF_DOWNLINK_THROUGHPUT', 'incomplete',
                         'PFCP usage reports lost in the window (SMF OAM buffer of 256 reports per session overflowed between '
                         'two adapter polls): downlink volume incomplete, not reported')
        return out
    dl = _present_scalar(prom, q_free5gc_upf_downlink_bytes_rate(window), errors)
    if dl is not None:
        out.append(kpi_of('UPF_DOWNLINK_THROUGHPUT', 'free5gc', round(dl, 2), 'bytes_per_second', window, 'normal',
                          'prometheus', utc_now(), origin='pfcp-usage-report', scope='aggregate',
                          freshness=_freshness(age, UPF_USAGE_REPORT_MAX_AGE_S, 'end of the newest PFCP usage report counted')))
    elif len(errors) == before:
        _unavailable_kpi(unavailable, 'UPF_DOWNLINK_THROUGHPUT', 'no_series',
                         'series fiveg_upf_downlink_bytes_total{core="free5gc"} absent')
    return out


def oai_nf_status(prom, nf, window, cfg, errors=None):
    """OAI equivalent of nf_status(): availability/restarts come from kube-state-metrics
    (fiveg_nf_up/fiveg_nf_restarts_total, origin='kube-state'), SBI error rate from real spans
    (origin='spanmetrics'). Same status vocabulary and the same "absence is never down" rule.
    """
    reasons, kpis = [], []
    errors = [] if errors is None else errors
    rows = _try(lambda: prom.query(q_oai_nf_up(nf)), errors, 'prometheus')
    if not rows:
        return nf_health_of('oai', nf, 'unknown',
                            ['no fiveg_nf_up series for this network function (kube-state-metrics has not reported it yet)'])
    up_value = _finite(rows[0]['value'][1])
    if up_value is None:
        return nf_health_of('oai', nf, 'unknown', ['fiveg_nf_up sample is not a finite number'])
    kpis.append(kpi_of('NF_AVAILABILITY', 'oai', up_value, 'boolean', window, 'normal' if up_value == 1 else 'critical',
                       'prometheus', utc_now(), nf, origin='kube-state'))
    if up_value == 0:
        return nf_health_of('oai', nf, 'down', ['pod container is not Ready (kube_pod_container_status_ready=0)'], kpis)
    status = 'up'
    restarts = _present_scalar(prom, q_oai_nf_restarts(nf, window), errors)
    if restarts is not None:
        kpis.append(kpi_of('NF_RESTARTS', 'oai', restarts, 'count', window,
                           'normal' if restarts < cfg.restart_degraded_threshold else 'warning', 'prometheus', utc_now(),
                           nf, origin='kube-state'))
        if restarts >= cfg.restart_degraded_threshold:
            status = 'degraded'
            reasons.append('%d container restart(s) in the last %s (>= threshold %d)' % (restarts, window, cfg.restart_degraded_threshold))
    if nf in OAI_SBI_NFS:
        rate = _present_scalar(prom, q_oai_sbi_inbound_rate(nf, window), errors)
        err_rate = _finite(_try(lambda: prom.scalar(q_oai_sbi_inbound_error_rate(nf, window)), errors, 'prometheus'))
        if rate is not None and err_rate is not None and rate > 0:
            ratio = err_rate / rate
            kpi_status = 'normal'
            if ratio >= cfg.sbi_error_rate_critical:
                kpi_status, status = 'critical', 'degraded'
            elif ratio >= cfg.sbi_error_rate_warning:
                kpi_status = 'warning'
                status = 'degraded' if status == 'up' else status
            kpis.append(kpi_of('SBI_ERROR_RATE', 'oai', round(ratio, 4), 'ratio', window, kpi_status, 'prometheus', utc_now(),
                               nf, origin='spanmetrics'))
            if kpi_status != 'normal':
                reasons.append('SBI inbound error ratio %.1f%% over the last %s (>= %.0f%% threshold)'
                              % (ratio * 100, window, cfg.sbi_error_rate_warning * 100))
    if status == 'up' and not reasons:
        reasons.append('kube_pod_container_status_ready=1, no restarts and no elevated SBI error rate in the window'
                       if restarts is not None else
                       'kube_pod_container_status_ready=1 and no elevated SBI error rate in the window')
    if restarts is None:
        reasons.append(_RESTARTS_UNAVAILABLE)
    return nf_health_of('oai', nf, status, reasons, kpis)


def oai_nf_kpis(prom, nf, window, cfg, errors=None):
    """The full OAI KPI set for one NF -- same names as free5GC's, different `origin`. Same absent-vs-zero
    rule as nf_kpis()."""
    errors = [] if errors is None else errors
    out = []
    rows = _try(lambda: prom.query(q_oai_nf_up(nf)), errors, 'prometheus')
    up_value = _finite(rows[0]['value'][1]) if rows else None
    if up_value is not None:
        out.append(kpi_of('NF_AVAILABILITY', 'oai', up_value, 'boolean', window, 'normal', 'prometheus', utc_now(), nf,
                          origin='kube-state'))
    restarts = _present_scalar(prom, q_oai_nf_restarts(nf, window), errors)
    if restarts is not None:
        out.append(kpi_of('NF_RESTARTS', 'oai', restarts, 'count', window,
                          'normal' if restarts < cfg.restart_degraded_threshold else 'warning', 'prometheus', utc_now(), nf,
                          origin='kube-state'))
    if nf in OAI_SBI_NFS:
        rate = _present_scalar(prom, q_oai_sbi_inbound_rate(nf, window), errors)
        if rate is not None:
            out.append(kpi_of('SBI_INBOUND_REQUEST_RATE', 'oai', round(rate, 4), 'requests_per_second', window, 'normal',
                              'prometheus', utc_now(), nf, origin='spanmetrics'))
        err_rate = _finite(_try(lambda: prom.scalar(q_oai_sbi_inbound_error_rate(nf, window)), errors, 'prometheus'))
        if err_rate is not None and rate:
            ratio = err_rate / rate if rate else 0.0
            kpi_status = 'critical' if ratio >= cfg.sbi_error_rate_critical else ('warning' if ratio >= cfg.sbi_error_rate_warning else 'normal')
            out.append(kpi_of('SBI_ERROR_RATE', 'oai', round(ratio, 4), 'ratio', window, kpi_status, 'prometheus', utc_now(),
                              nf, origin='spanmetrics'))
        p95_ms = _present_scalar(prom, q_oai_sbi_inbound_latency_p95_ms(nf, window), errors)
        if p95_ms is not None:
            kpi_status = ('critical' if p95_ms >= cfg.sbi_latency_p95_critical_ms
                         else 'warning' if p95_ms >= cfg.sbi_latency_p95_warning_ms else 'normal')
            out.append(kpi_of('SBI_INBOUND_LATENCY_P95', 'oai', round(p95_ms, 2), 'milliseconds', window, kpi_status,
                              'prometheus', utc_now(), nf, origin='spanmetrics'))
    return out


def oai_network_kpis(prom, window, cfg, errors=None):
    """Core-wide OAI KPIs. Registered-UE / active-PDU-session counts have no reliable non-NWDAF source
    (observability/README.md: MongoDB is never read directly from this service, and NWDAF's own
    analytics stay in their own domain, capabilities.nwdaf=false) -- omitted here, never invented as 0.
    UPF traffic is real (nwdaf/oai-upf-usage's own GTP-U capture, origin='runtime-exporter')."""
    errors = [] if errors is None else errors
    out = []
    ul = _present_scalar(prom, q_oai_upf_uplink_bytes_rate(window), errors)
    if ul is not None:
        out.append(kpi_of('UPF_UPLINK_THROUGHPUT', 'oai', round(ul, 2), 'bytes_per_second', window, 'normal',
                          'prometheus', utc_now(), origin='runtime-exporter', scope='aggregate'))
    dl = _present_scalar(prom, q_oai_upf_downlink_bytes_rate(window), errors)
    if dl is not None:
        out.append(kpi_of('UPF_DOWNLINK_THROUGHPUT', 'oai', round(dl, 2), 'bytes_per_second', window, 'normal',
                          'prometheus', utc_now(), origin='runtime-exporter', scope='aggregate'))
    return out


def all_nf_status(prom, core, window, cfg):
    return [nf_status(prom, core, nf, window, cfg) for nf in NFS_BY_CORE[core]]


def backend_reachability(prom, loki, tempo):
    """Cheap, real reachability probe of the three backends. Latency is measured around the
    probe call itself, not assumed."""
    out = []
    for name, configured, probe in (
        ('tempo', bool(tempo.base_url), tempo.ready),
        ('prometheus', bool(prom.base_url), lambda: bool(prom.query('vector(1)')) or True),
        ('loki', bool(loki.base_url), lambda: isinstance(loki.labels(), list)),
    ):
        if not configured:
            out.append(backend_status_of(name, False, False, detail='URL not configured'))
            continue
        t0 = time.monotonic()
        try:
            ok = bool(probe())
            out.append(backend_status_of(name, True, ok, latency_ms=round((time.monotonic() - t0) * 1000, 1)))
        except BackendError as exc:
            out.append(backend_status_of(name, True, False, detail=str(exc), latency_ms=round((time.monotonic() - t0) * 1000, 1)))
    return out
