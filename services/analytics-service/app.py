"""analytics-service: the semantic layer over Tempo, Prometheus and Loki.

Two API generations coexist on purpose:
  * the pre-existing endpoints (`/health`, `/traces/{id}`, `/procedures/*`, `/network-summary`) are kept
    byte-for-byte in behaviour (the existing trace APIs are preserved) -- they are what
    services/README.md already documents and what scripts/validate-*.sh already exercise;
  * `/v1/*` is the new, versioned surface this task adds: the one a future MCP Server is meant to call.
    It never accepts a raw PromQL/LogQL query (catalog.py is the only source of query text) and
    never lets Kubernetes/actions through (`capabilities.actions` is always false).

NWDAF analytics (services/README.md) are the one exception: `/v1/nwdaf/*` reads the two
nwdaf-exporter Prometheus series through `nwdaf_analyzer.py` and `capabilities.nwdaf` reflects whether at
least one of the two pipelines is currently reachable. Every other endpoint above is untouched by this.
"""
import contextlib
import json
import logging
import sys
import threading
import time
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

import analyzers
import capabilities
import anomaly_config
import anomaly_engine
import anomaly_state
import correlation
import incident_store
import internal_metrics
import log_analyzer
import metrics_analyzer
import nwdaf_analyzer
import observations
import playbooks
import steering
from cache import CircuitBreaker, TTLCache
from catalog import NFS_BY_CORE, loki_selector, nf_of
from clients import (BackendFailure, BackendUnreachable, InvalidTraceId, LokiClient, MalformedResponse,
                     PrometheusClient, TempoClient, TraceNotFound, validate_trace_id)
from config import Config
from models import NWDAF_ANALYTIC_IDS, utc_now, utc_ts
from semantics import CORES
from traces import MalformedTrace, normalize_trace


class _JsonLogFormatter(logging.Formatter):
    # One JSON object per line on stdout (structured logging). Never includes request bodies or
    # raw query-parameter values, so it cannot leak a core/window value that itself embedded something else.
    def format(self, record):
        out = {'ts': utc_now(), 'level': record.levelname, 'logger': record.name, 'message': record.getMessage()}
        fields = getattr(record, 'fields', None)
        if isinstance(fields, dict):       # bounded, closed-vocabulary context passed with extra={'fields': {...}}
            out.update({k: v for k, v in fields.items() if k not in out})
        return json.dumps(out)


logger = logging.getLogger('analytics-service')
if not logger.handlers:
    _h = logging.StreamHandler(sys.stdout)
    _h.setFormatter(_JsonLogFormatter())
    logger.addHandler(_h)
    logger.setLevel(logging.INFO)

@contextlib.asynccontextmanager
async def _lifespan(_app):
    _start_incident_evaluator()      # defined below; opens the incident store and starts the background evaluation
    yield
    _stop_incident_evaluator()       # clean stop: no cycle is started after shutdown begins


app = FastAPI(title='analytics-service', version='2.0.0', lifespan=_lifespan)

MAX_INCIDENT_STORE = 500


@app.middleware('http')
async def _observe(request: Request, call_next):
    response = await call_next(request)
    # the route TEMPLATE (e.g. /v1/events/{event_id}), never the concrete path: an id in a label would make the
    # series cardinality grow with every incident, trace or event looked up
    route = request.scope.get('route')
    internal_metrics.record_request(getattr(route, 'path', None) or 'unmatched', response.status_code)
    return response


@app.get('/metrics')
def metrics_endpoint():
    return PlainTextResponse(internal_metrics.render(), media_type='text/plain; version=0.0.4')


class Clients:
    def __init__(self, cfg=None):
        self.cfg = cfg or Config()
        c = self.cfg
        self.prom = PrometheusClient(c.prometheus_url, timeout=c.prometheus_timeout_seconds, max_points=c.prometheus_max_points)
        self.loki = LokiClient(c.loki_url, timeout=c.loki_timeout_seconds, max_entries=c.loki_max_entries)
        self.tempo = TempoClient(c.tempo_url, timeout=c.tempo_timeout_seconds)
        self.core = c.core_label                 # default core when ?core= is omitted (legacy endpoints only)
        self.namespace = c.core_namespace
        self.namespaces = {'free5gc': c.core_namespace, 'oai': c.oai_core_namespace}
        self.workers = c.tempo_max_concurrency
        self.cache = TTLCache(c.cache_ttl_seconds)
        self.breakers = {'prometheus': CircuitBreaker(), 'loki': CircuitBreaker(), 'tempo': CircuitBreaker()}
        self.incidents = {}                       # incident_id -> incident dict (bounded, process-local)
        # Persistent incident history (services/README.md): SQLite in the service's own PVC;
        # None when INCIDENT_DB_PATH is empty. Every lifecycle write goes through incident_lock (one writer).
        self.store = (incident_store.IncidentStore(c.incident_db_path, c.incident_retention_days, c.incident_confirm_evaluations,
                                                   c.incident_resolve_evaluations, c.incident_min_spacing_seconds,
                                                   event_retention_days=c.incident_event_retention_days)
                      if c.incident_db_path else None)
        self.incident_lock = threading.Lock()
        self.last_purge = 0.0
        self.playbook_catalog = None              # loaded on first guidance request (playbooks.load, validated)
        # Traffic-steering observations (steering/README.md): off unless STEERING_ENABLED=1 (only while the
        # experimental overlay is up). Read-only; the catalog is the ConfigMap shared with the actuation controller.
        self.steering_cfg = steering.SteeringConfig()
        self.steering = steering.Client(self.steering_cfg) if self.steering_cfg.enabled else None
        self.steering_catalog = None


_clients = None


def get_clients():
    global _clients
    if _clients is None:
        _clients = Clients()
    return _clients


def set_clients(c):
    global _clients
    _clients = c


_engine = None


def get_engine():
    """Loads config/anomaly-rules.yaml (validated) and builds the Engine on first use. An invalid config
    raises anomaly_config.ConfigError here, uncaught -- FastAPI turns it into an explicit 500, never a
    silent fallback to some default rule set (services/README.md, mandatory requirement)."""
    global _engine
    if _engine is None:
        ruleset = anomaly_config.load()
        _engine = anomaly_engine.Engine(ruleset, anomaly_state.StateStore())
        internal_metrics.record_anomaly_config_info(ruleset.config_version)
    return _engine


def set_engine(e):
    global _engine
    _engine = e


# ---------------------------------------------------------------------------------------------- legacy
def _core(core):
    """Requested core, defaulting to the configured one (legacy endpoints only). Cores are never mixed
    in one answer."""
    c = get_clients()
    core = core or c.core
    if core not in CORES:
        raise HTTPException(422, {'error': 'invalid_core', 'detail': 'core must be one of %s' % list(CORES)})
    return core


def _namespace(core):
    c = get_clients()
    return c.namespace if core == c.core else getattr(c, 'namespaces', {}).get(core, core)


def _window(window):
    try:
        analyzers.parse_window(window)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


def _backend_http(exc):
    if isinstance(exc, TraceNotFound):
        return HTTPException(404, {'error': 'trace_not_found', 'trace_id': str(exc)})
    if isinstance(exc, BackendUnreachable):
        return HTTPException(503, {'error': 'backend_unreachable', 'detail': str(exc)})
    if isinstance(exc, MalformedResponse) or isinstance(exc, MalformedTrace):
        return HTTPException(502, {'error': 'malformed_backend_response', 'detail': str(exc)})
    if isinstance(exc, BackendFailure):
        return HTTPException(502, {'error': 'backend_error', 'detail': str(exc)})
    return HTTPException(500, {'error': 'internal_error'})


@app.get('/health')
def health():
    """Liveness/readiness of the service itself. Backend reachability is reported, not required."""
    c = get_clients()
    return {'status': 'ok', 'backends': {'tempo': c.tempo.ready(), 'prometheus_configured': bool(c.prom.base_url),
                                          'loki_configured': bool(c.loki.base_url)}}


@app.get('/traces/{trace_id}')
def trace(trace_id: str):
    c = get_clients()
    try:
        trace_id = validate_trace_id(trace_id)
        return normalize_trace(c.tempo.get_trace(trace_id), trace_id)
    except InvalidTraceId as exc:
        raise HTTPException(422, {'error': 'invalid_trace_id', 'detail': str(exc)}) from exc
    except (TraceNotFound, BackendUnreachable, BackendFailure, MalformedResponse, MalformedTrace) as exc:
        raise _backend_http(exc) from exc


@app.get('/procedures/pdu-session-establishment')
def pdu_session_establishment(window: str = '5m', limit: int = Query(20, ge=1, le=200), core: Optional[str] = None):
    _window(window)
    core = _core(core)
    c = get_clients()
    try:
        return analyzers.pdu_session_establishment(c.tempo, window, limit, c.workers, core)
    except (BackendUnreachable, BackendFailure, MalformedResponse) as exc:
        raise _backend_http(exc) from exc


def _summary(kind, window, core):
    _window(window)
    core = _core(core)
    c = get_clients()
    return analyzers.procedure_summary(kind, c.tempo, c.prom, c.loki, window, core, _namespace(core), workers=c.workers)


@app.get('/procedures/registration')
def registration(window: str = '5m', core: Optional[str] = None):
    return _summary('registration', window, core)


@app.get('/procedures/authentication')
def authentication(window: str = '5m', core: Optional[str] = None):
    return _summary('authentication', window, core)


@app.get('/procedures/pdu-session')
def pdu_session(window: str = '5m', core: Optional[str] = None):
    return _summary('pdu-session', window, core)


@app.get('/network-summary')
def network_summary(window: str = '5m', core: Optional[str] = None):
    _window(window)
    core = _core(core)
    c = get_clients()
    return analyzers.network_summary(c.tempo, c.prom, c.loki, window, core, _namespace(core))


# ------------------------------------------------------------------------------------------------- /v1
def _v1_core(core):
    """Unlike the legacy `_core`, /v1 never defaults: an endpoint whose answer could mix the two cores
    requires `core` explicitly."""
    if core is None:
        raise HTTPException(422, {'error': 'core_required', 'detail': 'core is required and must be one of %s' % list(CORES)})
    if core not in CORES:
        raise HTTPException(422, {'error': 'invalid_core', 'detail': 'core must be one of %s' % list(CORES)})
    return core


def _v1_window(window, cfg):
    try:
        seconds = analyzers.parse_window(window)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if seconds > cfg.max_window_seconds:
        raise HTTPException(422, {'error': 'window_too_large', 'detail': 'window exceeds MAX_WINDOW (%ds)' % cfg.max_window_seconds})
    return seconds


def _v1_nf(core, nf):
    if nf is None:
        return None
    try:
        return nf_of(core, nf)
    except ValueError as exc:
        raise HTTPException(422, {'error': 'invalid_network_function', 'detail': str(exc)}) from exc


def _v1_limit(limit, cfg):
    n = cfg.max_results if limit is None else limit
    if n < 1 or n > cfg.max_results:
        raise HTTPException(422, {'error': 'invalid_limit', 'detail': 'limit must be between 1 and %d' % cfg.max_results})
    return n


def _guarded(name, breaker, cache, cache_key, fn, unavailable):
    """Runs `fn()` behind a circuit breaker and a short TTL cache; appends `name` to `unavailable` and
    returns `default` (None) instead of raising, so one broken backend never blocks the others."""
    if not breaker.allow():
        unavailable.append(name)
        internal_metrics.record_backend_call(name, 'circuit_open')
        logger.warning('%s circuit open; skipping call', name)
        return None
    # A stale entry still sits in cache._store (TTLCache never evicts, only overwrites), so presence alone
    # does not mean the value is still valid -- checking that would misreport every post-expiry miss as a
    # 'hit' once a key had been computed at least once (real bug, found live: /v1/log-events requeried
    # Loki correctly after TTL expiry, proven by response time and
    # content freshness, yet analytics_service_cache_events_total kept reporting 'hit'). Mirror
    # TTLCache.get_or_compute's own freshness check (time.monotonic() against the stored expires_at).
    before = cache._store.get(cache_key)
    fresh_before = before is not None and before[0] > time.monotonic()
    try:
        value = cache.get_or_compute(cache_key, fn)
        internal_metrics.record_cache('hit' if fresh_before else 'miss')
        breaker.record_success()
        internal_metrics.record_backend_call(name, 'ok')
        return value
    except (BackendUnreachable, BackendFailure, MalformedResponse) as exc:
        breaker.record_failure()
        unavailable.append(name)
        internal_metrics.record_backend_call(name, 'error')
        logger.warning('%s call failed: %s', name, exc)
        return None


def _with_errors(fn, *args):
    """Calls a metrics_analyzer function with a fresh `errors` list and returns (result, errors), so the
    backend failures that module absorbs (by design, for the anomaly engine) are cached together with the
    result and can still make a /v1 answer `partial` (services/README.md)."""
    errors = []
    return fn(*args, errors=errors), errors


def _absorbed(got, default, unavailable):
    """Unpacks a (result, errors) pair from _guarded(); an absorbed Prometheus failure marks the answer
    partial instead of letting an empty/unknown result look complete."""
    if got is None:
        return default
    result, errors = got
    if any(e.get('source') == 'prometheus' for e in errors):
        unavailable.append('prometheus')
    return result


@app.get('/v1/health')
def v1_health():
    c = get_clients()
    statuses = metrics_analyzer.backend_reachability(c.prom, c.loki, c.tempo)
    ok = all(s['reachable'] for s in statuses if s['configured'])
    return {'status': 'ok' if ok else 'degraded', 'checked_at': utc_now(), 'backends': statuses}


@app.get('/v1/capabilities')
def v1_capabilities():
    c = get_clients()
    unavailable = []
    cap = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-nwdaf-cap',),
                   lambda: nwdaf_analyzer.capability(c.prom, c.cfg), unavailable)
    cap = cap or {'nwdaf': False, 'free5gc': False, 'oai': False, 'both': False}
    try:
        engine = get_engine()
        calibrated_count = sum(1 for r in engine.ruleset.rules if r['calibration_status'] == 'calibrated')
        anomaly_detection = True
        anomaly_calibrated = calibrated_count > 0
        anomaly_details = {'config_version': engine.ruleset.config_version, 'rule_count': len(engine.ruleset.rules),
                           'calibrated_rule_count': calibrated_count, 'baseline_reference': engine.ruleset.baseline_reference}
    except anomaly_config.ConfigError as exc:
        anomaly_detection, anomaly_calibrated = False, False
        anomaly_details = {'error': str(exc)}
    matrix = c.cache.get_or_compute(('v1-cap-matrix',), lambda: _capability_matrix(c))
    store = _store_status(c)
    return {
        'traces': True, 'metrics': True, 'logs': True, 'nwdaf': cap['nwdaf'], 'correlation': True, 'actions': False,
        'anomaly_detection': anomaly_detection, 'anomaly_calibrated': anomaly_calibrated, 'anomaly_state_persistent': False,
        'incident_history_persistent': bool(store.get('available')), 'operational_guidance': True, 'automatic_execution': False,
        'details': {
            'cores': list(CORES), 'default_window': c.cfg.default_window, 'max_window_seconds': c.cfg.max_window_seconds,
            'max_results': c.cfg.max_results, 'kubernetes_access': False, 'arbitrary_queries': False,
            'network_functions': {core: list(nfs) for core, nfs in NFS_BY_CORE.items()},
            'nwdaf': {'free5gc': cap['free5gc'], 'oai': cap['oai'], 'both': cap['both'],
                     'analytic_ids': list(NWDAF_ANALYTIC_IDS)},
            'anomaly': anomaly_details,
            'incident_store': store,
        },
        'capability_matrix': matrix,
    }


def _capability_matrix(c):
    """Static support contract + live availability (capabilities.py). The free5GC UPF throughput state comes
    from the very same freshness/completeness checks /v1/kpis applies, so the two never disagree."""
    errors, gaps = [], []
    kpis = metrics_analyzer.free5gc_upf_kpis(c.prom, c.cfg.default_window, errors, gaps)
    returned = {k['name'] for k in kpis}
    upf_states = {}
    for name in ('UPF_UPLINK_THROUGHPUT', 'UPF_DOWNLINK_THROUGHPUT'):
        gap = next((g for g in gaps if g['name'] == name), None)
        if name in returned:
            upf_states[('free5gc', name)] = 'present'
        elif gap is not None:
            upf_states[('free5gc', name)] = gap['state']
        elif errors:
            upf_states[('free5gc', name)] = 'backend_unavailable'
    backends = {b['name']: b['reachable'] for b in metrics_analyzer.backend_reachability(c.prom, c.loki, c.tempo)}
    return capabilities.matrix(c.prom, backends, upf_states, errors, store_ok=bool(_store_status(c).get('available')),
                               steering_states=_steering_states(c))


def _steering_states(c):
    """Live availability of the two steering capabilities (None when STEERING_ENABLED=0)."""
    client = getattr(c, 'steering', None)
    if client is None:
        return None
    now = time.time()
    out = {}
    try:
        cat = c.steering_catalog or steering.load_catalog(c.steering_cfg.catalog_path)
        c.steering_catalog = cat
        fresh, errors = [], []
        for ue in cat.get('ue_simulators', []):
            try:
                st = client.get('ue-probe', steering.probe_url(cat, ue['ue_ref']) + '/v1/status')
                last = st.get('last_sample_sent_at')
                fresh.append(bool(last and now - last <= 2 * client.cfg.window_s))
            except steering.SteeringUnavailable as exc:
                errors.append(str(exc))
        if fresh and any(fresh):
            out[('free5gc', 'STEERING_UE_RTT')] = ('present', None if all(fresh) and not errors else
                                                   '%d of %d probes fresh' % (sum(fresh), len(fresh) + len(errors)))
        elif fresh:
            out[('free5gc', 'STEERING_UE_RTT')] = ('no_sample', 'probes answer but have no fresh sample')
        else:
            out[('free5gc', 'STEERING_UE_RTT')] = ('backend_unavailable', '; '.join(errors)[:200] or 'no probe configured')
    except (OSError, ValueError) as exc:
        out[('free5gc', 'STEERING_UE_RTT')] = ('backend_unavailable', 'catalog: %s' % type(exc).__name__)
    try:
        st = client.get('dn-taps', client.cfg.dn_url + '/v1/status')
        taps = [b.get('tap_running') for b in st.get('branches', [])]
        out[('free5gc', 'STEERING_UP_PATH')] = (('present', None) if taps and all(taps) else ('no_sample', 'a DN tap is not running'))
    except steering.SteeringUnavailable as exc:
        out[('free5gc', 'STEERING_UP_PATH')] = ('backend_unavailable', str(exc))
    return out


def _v1_analytic_id(raw):
    up = (raw or '').upper()
    if up not in NWDAF_ANALYTIC_IDS:
        raise HTTPException(422, {'error': 'invalid_analytic_id', 'detail': 'analytic_id must be one of %s' % list(NWDAF_ANALYTIC_IDS)})
    return up


def _v1_nwdaf_core(core):
    """Unlike every other /v1 endpoint, the NWDAF ones also accept core=all (both pipelines side by
    side, never merged into one value) alongside the usual free5gc/oai."""
    if core is None:
        raise HTTPException(422, {'error': 'core_required', 'detail': "core is required and must be one of ['free5gc', 'oai', 'all']"})
    if core == 'all':
        return list(CORES)
    if core not in CORES:
        raise HTTPException(422, {'error': 'invalid_core', 'detail': "core must be one of ['free5gc', 'oai', 'all']"})
    return [core]


@app.get('/v1/nwdaf/analytics')
def v1_nwdaf_analytics(core: str = None, window: str = None, analytic_id: str = None):
    c = get_clients()
    cores = _v1_nwdaf_core(core)
    if window is not None:
        _v1_window(window, c.cfg)
    aid = _v1_analytic_id(analytic_id) if analytic_id is not None else None
    unavailable = []

    def compute():
        errors = []
        out = []
        for one_core in cores:
            if aid:
                out.append(nwdaf_analyzer.analytic(c.prom, aid, one_core, c.cfg, window, errors))
            else:
                out.extend(nwdaf_analyzer.all_analytics(c.prom, one_core, c.cfg, window, errors))
        return out, errors

    result = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-nwdaf-analytics', tuple(cores), window, aid),
                      compute, unavailable)
    analytics, errors = result if result is not None else ([], [])
    for a in analytics:
        internal_metrics.record_nwdaf_query(a['core'], a['analytic_id'], error=a['status'] == 'unknown' and bool(errors))
    partial = bool(unavailable) or bool(errors)
    if partial:
        for one_core in cores:
            internal_metrics.record_nwdaf_partial(one_core)
    return {'partial': partial, 'unavailable_sources': sorted(set(unavailable)),
            'data': {'core': core, 'window': window, 'count': len(analytics), 'analytics': analytics}}


@app.get('/v1/nwdaf/analytics/{analytic_id}')
def v1_nwdaf_analytic_detail(analytic_id: str, core: str = None, window: str = None):
    c = get_clients()
    cores = _v1_nwdaf_core(core)
    if window is not None:
        _v1_window(window, c.cfg)
    aid = _v1_analytic_id(analytic_id)
    unavailable = []

    def compute():
        errors = []
        return [nwdaf_analyzer.analytic(c.prom, aid, one_core, c.cfg, window, errors) for one_core in cores], errors

    result = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-nwdaf-detail', aid, tuple(cores), window),
                      compute, unavailable)
    analytics, errors = result if result is not None else ([], [])
    for a in analytics:
        internal_metrics.record_nwdaf_query(a['core'], a['analytic_id'], error=a['status'] == 'unknown' and bool(errors))
    return {'partial': bool(unavailable) or bool(errors), 'unavailable_sources': sorted(set(unavailable)),
            'data': {'analytic_id': aid, 'core': core, 'window': window, 'results': analytics}}


@app.get('/v1/nwdaf/summary')
def v1_nwdaf_summary(core: str = None, window: str = None):
    c = get_clients()
    cores = _v1_nwdaf_core(core)
    if window is not None:
        _v1_window(window, c.cfg)
    unavailable = []

    def compute():
        errors = []
        return [nwdaf_analyzer.summary(c.prom, one_core, c.cfg, window, errors) for one_core in cores], errors

    result = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-nwdaf-summary', tuple(cores), window), compute, unavailable)
    summaries, errors = result if result is not None else ([], [])
    for s in summaries:
        internal_metrics.record_nwdaf_source_available(s['core'], s['source_available'])
    return {'partial': bool(unavailable) or bool(errors), 'unavailable_sources': sorted(set(unavailable)),
            'data': {'core': core, 'window': window, 'summaries': summaries}}


def _net_kpis_compute(c, core, window):
    """Core-wide KPIs and the reasons the missing ones are missing -- shared by /v1/network-summary and the
    nf_kpis observation under the same cache key."""
    errors, gaps = [], []
    kpis = metrics_analyzer.network_kpis(c.prom, core, window, c.cfg, errors, gaps)
    return {'kpis': kpis, 'unavailable_kpis': gaps}, errors


def _kpis_compute(c, core, window, nf):
    """/v1/kpis' computation (one NF, or the whole core when nf is None), shared with the observations."""
    errors, gaps = [], []
    if nf:
        return {'kpis': metrics_analyzer.nf_kpis(c.prom, core, nf, window, c.cfg, errors), 'unavailable_kpis': gaps}, errors
    out = list(metrics_analyzer.network_kpis(c.prom, core, window, c.cfg, errors, gaps))
    for one in NFS_BY_CORE[core]:
        out.extend(metrics_analyzer.nf_kpis(c.prom, core, one, window, c.cfg, errors))
    return {'kpis': out, 'unavailable_kpis': gaps}, errors


@app.get('/v1/network-summary')
def v1_network_summary(core: str = None, window: str = None):
    c = get_clients()
    window = window or c.cfg.default_window
    core = _v1_core(core)
    _v1_window(window, c.cfg)
    unavailable = []
    got = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-net-kpis', core, window),
                   lambda: _net_kpis_compute(c, core, window), unavailable)
    res = _absorbed(got, {'kpis': [], 'unavailable_kpis': []}, unavailable)
    backends = metrics_analyzer.backend_reachability(c.prom, c.loki, c.tempo)
    data = {'core': core, 'window': window, 'kpis': res['kpis'], 'unavailable_kpis': res['unavailable_kpis'], 'backends': backends,
            'generated_at': utc_now()}
    return {'partial': bool(unavailable), 'unavailable_sources': sorted(set(unavailable)), 'data': data}


@app.get('/v1/network-functions')
def v1_network_functions(core: str = None):
    core = _v1_core(core)
    return {'core': core, 'network_functions': list(NFS_BY_CORE[core])}


@app.get('/v1/network-functions/{nf}/health')
def v1_nf_health(nf: str, core: str = None, window: str = None):
    c = get_clients()
    window = window or c.cfg.default_window
    core = _v1_core(core)
    _v1_window(window, c.cfg)
    nf = _v1_nf(core, nf)
    unavailable = []
    got = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-nf-health', core, nf, window),
                   lambda: _with_errors(metrics_analyzer.nf_status, c.prom, core, nf, window, c.cfg), unavailable)
    if got is None:
        return {'partial': True, 'unavailable_sources': ['prometheus'], 'data': None}
    health = _absorbed(got, None, unavailable)
    return {'partial': bool(unavailable), 'unavailable_sources': sorted(set(unavailable)), 'data': health}


@app.get('/v1/kpis')
def v1_kpis(core: str = None, window: str = None, network_function: str = None):
    c = get_clients()
    window = window or c.cfg.default_window
    core = _v1_core(core)
    _v1_window(window, c.cfg)
    nf = _v1_nf(core, network_function)
    unavailable = []
    got = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-kpis', core, window, nf),
                   lambda: _kpis_compute(c, core, window, nf), unavailable)
    res = _absorbed(got, {'kpis': [], 'unavailable_kpis': []}, unavailable)
    return {'partial': bool(unavailable), 'unavailable_sources': sorted(set(unavailable)),
            'data': {'core': core, 'window': window, 'network_function': nf, 'kpis': res['kpis'],
                     'unavailable_kpis': res['unavailable_kpis']}}


def _logs_compute(c, core, window_s, nf, severity, limit):
    """/v1/log-events' computation (groups keep epoch-second timestamps), shared with the log_events observation."""
    now = time.time()
    result = c.loki.query_range(loki_selector(core, nf, severity), now - window_s, now, limit=limit)
    raw = log_analyzer.events_from_loki_streams(result['result'], core)
    groups = log_analyzer.group(raw, c.cfg.log_group_window_seconds)
    groups.sort(key=lambda g: g['last_seen'], reverse=True)
    return groups[:limit], result['truncated']


@app.get('/v1/log-events')
def v1_log_events(core: str = None, window: str = None, network_function: str = None, severity: str = None,
                  limit: int = None):
    c = get_clients()
    window = window or c.cfg.default_window
    core = _v1_core(core)
    window_s = _v1_window(window, c.cfg)
    nf = _v1_nf(core, network_function)
    if severity is not None and severity not in ('info', 'warning', 'error', 'critical'):
        raise HTTPException(422, {'error': 'invalid_severity', 'detail': 'severity must be one of info, warning, error, critical'})
    limit = _v1_limit(limit, c.cfg)
    unavailable = []
    got = _guarded('loki', c.breakers['loki'], c.cache, ('v1-logs', core, window, nf, severity, limit),
                   lambda: _logs_compute(c, core, window_s, nf, severity, limit), unavailable)
    groups, truncated = got if got is not None else ([], False)
    # Built as NEW dicts, never mutating `groups` in place: TTLCache stores the exact objects `compute()`
    # returned, so an in-place rewrite here (as a previous version of this function did) corrupts the
    # cached value itself -- a second request hitting the same cache key within the TTL would then receive
    # already-ISO-8601 strings and crash trying to convert them again (real bug, found and fixed here).
    events = [{**g, 'first_seen': utc_ts(g['first_seen']), 'last_seen': utc_ts(g['last_seen'])} for g in groups]
    return {'partial': bool(unavailable), 'unavailable_sources': unavailable,
            'data': {'core': core, 'window': window, 'network_function': nf, 'severity': severity,
                    'truncated': truncated, 'count': len(events), 'events': events}}


def _procedures_compute(c, core, window, kind, limit):
    """/v1/procedures' computation, shared with the procedures observation."""
    if kind == 'pdu-session-establishment':
        return analyzers.pdu_session_establishment(c.tempo, window, limit, c.workers, core)
    return analyzers.procedure_summary(kind, c.tempo, c.prom, c.loki, window, core, _namespace(core), limit, c.workers)


@app.get('/v1/procedures')
def v1_procedures(core: str = None, window: str = None, kind: str = 'pdu-session-establishment', limit: int = None):
    c = get_clients()
    window = window or c.cfg.default_window
    core = _v1_core(core)
    _v1_window(window, c.cfg)
    limit = _v1_limit(limit, c.cfg)
    unavailable = []
    if kind not in ('registration', 'authentication', 'pdu-session', 'pdu-session-establishment'):
        raise HTTPException(422, {'error': 'invalid_kind', 'detail': 'kind must be one of registration, authentication, pdu-session, pdu-session-establishment'})

    result = _guarded('tempo', c.breakers['tempo'], c.cache, ('v1-proc', core, window, kind, limit),
                      lambda: _procedures_compute(c, core, window, kind, limit), unavailable)
    if kind == 'registration' and isinstance(result, dict):
        # registration is reconstructed from Loki (AMF NAS logs) + Tempo (related authentication traces):
        # either backend failing makes the answer partial instead of a complete-looking empty list
        for e in result.get('errors') or []:
            if e.get('source') in ('loki', 'tempo') and e['source'] not in unavailable:
                unavailable.append(e['source'])
    return {'partial': bool(unavailable), 'unavailable_sources': unavailable, 'data': result}


# ------------------------------------------------------------------- core-agnostic observations (contract 1.0)
# services/README.md: a versioned projection of the /v1 results above (same compute
# functions, same cache keys), in one shape for both cores. /v1 itself is unchanged.
def _obs_nf(nf):
    """Any NF name of the lab is accepted; one that the core does not run answers 'unsupported', not 422, so the
    same command works on both cores. A name outside the lab is invalid input."""
    if nf not in observations.ALL_NETWORK_FUNCTIONS:
        raise HTTPException(422, {'error': 'invalid_network_function',
                                  'detail': 'network_function must be one of %s' % list(observations.ALL_NETWORK_FUNCTIONS)})
    return nf


def _obs_window(window, cfg):
    window = window or cfg.default_window
    return window, _v1_window(window, cfg)


@app.get('/v1/observations/schema')
def obs_schema():
    return observations.schema()


@app.get('/v1/observations/capabilities')
def obs_capabilities(core: str = None):
    c = get_clients()
    core = _v1_core(core)
    matrix = c.cache.get_or_compute(('v1-cap-matrix',), lambda: _capability_matrix(c))
    return observations.capabilities_observation(core, matrix)


@app.get('/v1/observations/network-functions/{nf}/health')
def obs_nf_health(nf: str, core: str = None, window: str = None):
    c = get_clients()
    core = _v1_core(core)
    window, window_s = _obs_window(window, c.cfg)
    nf = _obs_nf(nf)
    if nf not in NFS_BY_CORE[core]:
        return observations.nf_health(core, nf, window, window_s, None, [], [], c.cfg)
    unavailable = []
    got = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-nf-health', core, nf, window),
                   lambda: _with_errors(metrics_analyzer.nf_status, c.prom, core, nf, window, c.cfg), unavailable)
    health = _absorbed(got, None, unavailable)
    kp = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-kpis', core, window, nf),
                  lambda: _kpis_compute(c, core, window, nf), unavailable)
    kpis = _absorbed(kp, {'kpis': [], 'unavailable_kpis': []}, unavailable)
    return observations.nf_health(core, nf, window, window_s, health, kpis['kpis'], unavailable, c.cfg)


@app.get('/v1/observations/network-functions/{nf}/kpis')
def obs_nf_kpis(nf: str, core: str = None, window: str = None):
    c = get_clients()
    core = _v1_core(core)
    window, window_s = _obs_window(window, c.cfg)
    nf = _obs_nf(nf)
    if nf not in NFS_BY_CORE[core]:
        return observations.nf_kpis(core, nf, window, window_s, [], [], [], [])
    unavailable = []
    kp = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-kpis', core, window, nf),
                  lambda: _kpis_compute(c, core, window, nf), unavailable)
    per_nf = _absorbed(kp, {'kpis': [], 'unavailable_kpis': []}, unavailable)
    network = {'kpis': [], 'unavailable_kpis': []}
    if observations.needs_network_kpis(core, nf):
        net = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-net-kpis', core, window),
                       lambda: _net_kpis_compute(c, core, window), unavailable)
        network = _absorbed(net, network, unavailable)
    return observations.nf_kpis(core, nf, window, window_s, per_nf['kpis'], network['kpis'], network['unavailable_kpis'],
                                unavailable)


@app.get('/v1/observations/log-events')
def obs_log_events(core: str = None, window: str = None, network_function: str = None, severity: str = None, limit: int = None):
    c = get_clients()
    core = _v1_core(core)
    window, window_s = _obs_window(window, c.cfg)
    nf = _obs_nf(network_function) if network_function is not None else None
    if severity is not None and severity not in ('info', 'warning', 'error', 'critical'):
        raise HTTPException(422, {'error': 'invalid_severity', 'detail': 'severity must be one of info, warning, error, critical'})
    limit = _v1_limit(limit, c.cfg)
    if nf is not None and nf not in NFS_BY_CORE[core]:
        return observations.log_events(core, nf, severity, window, window_s, [], False, [])
    unavailable = []
    got = _guarded('loki', c.breakers['loki'], c.cache, ('v1-logs', core, window, nf, severity, limit),
                   lambda: _logs_compute(c, core, window_s, nf, severity, limit), unavailable)
    groups, truncated = got if got is not None else (None, None)
    return observations.log_events(core, nf, severity, window, window_s, groups, truncated, unavailable)


@app.get('/v1/observations/procedures')
def obs_procedures(core: str = None, window: str = None, procedure: str = None, limit: int = None):
    c = get_clients()
    core = _v1_core(core)
    window, window_s = _obs_window(window, c.cfg)
    if procedure not in observations.PROCEDURES:
        raise HTTPException(422, {'error': 'invalid_procedure', 'detail': 'procedure must be one of %s' % list(observations.PROCEDURES)})
    limit = _v1_limit(limit, c.cfg)
    kind = observations.PROCEDURE_V1_KIND[procedure]
    unavailable = []
    result = _guarded('tempo', c.breakers['tempo'], c.cache, ('v1-proc', core, window, kind, limit),
                      lambda: _procedures_compute(c, core, window, kind, limit), unavailable)
    return observations.procedures(core, procedure, window, window_s, result, unavailable, limit)


@app.get('/v1/traces/{trace_id}')
def v1_trace(trace_id: str):
    return trace(trace_id)


@app.get('/v1/anomalies')
def v1_anomalies(core: str = None, window: str = None, network_function: str = None,
                 rule_kind: str = None, severity: str = None, status: str = None):
    """Driven by the calibrated rule engine (anomaly_engine.py) since services/README.md: each
    result carries its own rule_id/threshold/hysteresis status, not a flat KPI warning/critical repackage.
    `window` is still validated for API-contract compatibility but no longer overrides a rule's own
    calibrated window -- each rule was calibrated against a specific real baseline window and always uses
    it, regardless of what the caller passes here."""
    c = get_clients()
    window = window or c.cfg.default_window
    core = _v1_core(core)
    _v1_window(window, c.cfg)
    nf = _v1_nf(core, network_function)
    if rule_kind is not None and rule_kind not in anomaly_config.RULE_KINDS:
        raise HTTPException(422, {'error': 'invalid_rule_kind', 'detail': 'rule_kind must be one of %s' % list(anomaly_config.RULE_KINDS)})
    if severity is not None and severity not in anomaly_config.SEVERITIES:
        raise HTTPException(422, {'error': 'invalid_severity', 'detail': 'severity must be one of %s' % list(anomaly_config.SEVERITIES)})
    if status is not None and status not in anomaly_state.STATUSES:
        raise HTTPException(422, {'error': 'invalid_status', 'detail': 'status must be one of %s' % list(anomaly_state.STATUSES)})

    engine = get_engine()
    unavailable = []
    try:
        pairs = engine.evaluate_core(c, core, network_function=nf, rule_kind=rule_kind, severity=severity)
    except (BackendFailure, BackendUnreachable) as exc:
        # metrics_analyzer.py/nwdaf_analyzer.py already absorb a Prometheus failure internally (their own
        # _try() helper -> an individual KPI/analytic reads as absent, never raises past it -- see
        # anomaly_engine.Engine._metrics_value()/_nwdaf_value()), so the only exception that can actually
        # reach this except clause today is a Tempo failure during a procedure-domain rule
        # (anomaly_engine.Engine._procedure_value() -> analyzers.find_procedures(), which has no such
        # internal catch-all). Labeling it 'prometheus' regardless was a real inaccuracy, found live:
        # label the backend this exception can actually come from.
        unavailable.append('tempo')
        pairs = []
    anomalies = []
    for anomaly, meta in pairs:
        internal_metrics.record_anomaly_evaluation(meta['rule_id'], meta['core'], meta['status'],
                                                   previous_status=meta['previous_status'], notify=meta['notify'],
                                                   cooldown_suppressed=meta['cooldown_suppressed'], unknown_reason=meta['unknown_reason'])
        if status is None or anomaly['status'] == status:
            anomalies.append(anomaly)
    return {'partial': bool(unavailable), 'unavailable_sources': unavailable,
            'data': {'core': core, 'window': window, 'count': len(anomalies), 'anomalies': anomalies}}


def _compute_incidents(c, core, window):
    unavailable = []
    incidents = []
    for nf in NFS_BY_CORE[core]:
        got = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-inc-health', core, nf, window),
                       lambda nf=nf: _with_errors(metrics_analyzer.nf_status, c.prom, core, nf, window, c.cfg), unavailable)
        if got is None:
            continue
        health = _absorbed(got, None, unavailable)
        # A confirmed telemetry/scrape problem that platform
        # evidence did NOT corroborate as a real NF failure is its own, separate incident domain --
        # never NF_UNAVAILABLE/NF_DEGRADATION, which stay reserved for health['status'] in (down, degraded).
        if health['status'] == 'unknown' and health.get('telemetry_state') == 'unavailable':
            kpi_ev = [correlation.evidence_from_kpi(k) for k in health.get('kpis', [])]
            incident = correlation.telemetry_incident_from_health(core, nf, health, kpi_ev, c.cfg, window)
            if incident:
                incidents.append(incident)
            continue
        if health['status'] not in ('down', 'degraded'):
            continue
        kpi_ev = [correlation.evidence_from_kpi(k) for k in health.get('kpis', [])]
        def _fetch_logs(nf=nf):
            now = time.time()
            raw = c.loki.query_range(loki_selector(core, nf, 'error'), now - analyzers.parse_window(window), now, limit=c.cfg.max_results)
            events = log_analyzer.events_from_loki_streams(raw['result'], core)
            return log_analyzer.group(events, c.cfg.log_group_window_seconds)

        log_groups = _guarded('loki', c.breakers['loki'], c.cache, ('v1-inc-logs', core, nf, window), _fetch_logs, unavailable) or []
        log_ev = [correlation.evidence_from_log_group(g) for g in log_groups]
        nwdaf_ev = []
        # AMF is where registration lives: an AMF incident is the one case NUM_OF_UE is meaningful
        # context for (services/README.md: a drop of NUM_OF_UE together with a
        # failed registration event), never for other NFs and never merged with a different core's reading.
        if nf == 'amf':
            errors = []
            num_ue = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('v1-inc-nwdaf', core, window),
                              lambda: nwdaf_analyzer.num_of_ue(c.prom, core, c.cfg, window, errors), unavailable)
            if num_ue is not None:
                nwdaf_ev = [correlation.evidence_from_nwdaf_analytic(num_ue)]
        incident = correlation.nf_incident_from_health(core, nf, health, kpi_ev, log_ev, c.cfg, window, nwdaf_ev)
        if incident:
            incidents.append(incident)
    # procedure failures (strong, trace-id correlated) from the last-window PDU establishment search
    proc_result = _guarded('tempo', c.breakers['tempo'], c.cache, ('v1-inc-proc', core, window),
                           lambda: analyzers.pdu_session_establishment(c.tempo, window, c.cfg.max_results, c.workers, core), unavailable)
    for proc in (proc_result or {}).get('procedures', []):
        incident = correlation.procedure_incident(proc, c.cfg, window) or correlation.procedure_unknown_incident(proc, c.cfg, window)
        if incident:
            incidents.append(incident)
    # NWDAF pipeline health is its own incident domain (services/README.md):
    # a degraded/stale analytics pipeline is worth surfacing even when every 5G core NF is healthy.
    nwdaf_errors = []
    for a in nwdaf_analyzer.all_analytics(c.prom, core, c.cfg, window, nwdaf_errors):
        incident = correlation.nwdaf_pipeline_incident(core, a, c.cfg, window)
        if incident:
            incidents.append(incident)
    if nwdaf_errors:
        unavailable.append('prometheus')
    if core == steering.CORE:
        steer_incidents, steer_unavailable = _steering_incidents(c, window)
        incidents.extend(steer_incidents)
        unavailable.extend(steer_unavailable)
    return incidents, unavailable


# ------------------------------------------------------------------- traffic steering (steering/README.md)
STEERING_MAX_RTT_WINDOW_S = 3600
STEERING_MAX_PATH_WINDOW_S = 1800


def _steering_ctx(core):
    """(client, catalog) for core=free5gc with steering enabled; OAI answers `unsupported` (never unknown)."""
    core = _v1_core(core)
    if core != steering.CORE:
        return core, None, None
    c = get_clients()
    if getattr(c, 'steering', None) is None:
        raise HTTPException(503, {'error': 'steering_disabled', 'detail': 'traffic-steering observations are off (STEERING_ENABLED=0)'})
    if c.steering_catalog is None:
        try:
            c.steering_catalog = steering.load_catalog(c.steering_cfg.catalog_path)
        except (OSError, ValueError) as exc:
            raise HTTPException(503, {'error': 'steering_catalog_unavailable', 'detail': type(exc).__name__}) from exc
    return core, c.steering, c.steering_catalog


def _steering_unsupported(core):
    return {'partial': False, 'unavailable_sources': [], 'data': steering.unsupported(core)}


def _steering_seconds(window, default, maximum):
    try:
        seconds = analyzers.parse_window(window or default)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if seconds > maximum:
        raise HTTPException(422, {'error': 'window_too_large', 'detail': 'steering window exceeds %ds' % maximum})
    return seconds


def _steering_ue(cat, ue):
    names = [u['ue_ref'] for u in cat.get('ue_simulators', [])]
    if ue not in names:
        raise HTTPException(422, {'error': 'invalid_ue', 'detail': 'ue must be one of %s' % names})
    return ue


def _steering_server(cat, server):
    """A catalogued application, named or by its IPv4."""
    apps = cat['applications']
    if server in apps:
        return server, apps[server]['server_ipv4']
    for name, a in apps.items():
        if a['server_ipv4'] == server:
            return name, server
    raise HTTPException(422, {'error': 'invalid_server', 'detail': 'server must be one of %s or their IPv4' % sorted(apps)})


def _steering_alias(cat, alias):
    if alias not in cat['scopes']:
        raise HTTPException(422, {'error': 'invalid_alias', 'detail': 'alias must be one of %s' % sorted(cat['scopes'])})
    return alias


def _steering_sessions(core, alias, identities):
    core, client, cat = _steering_ctx(core)
    if client is None:
        return _steering_unsupported(core)
    alias = _steering_alias(cat, alias)
    try:
        data = steering.sessions(client, cat, alias, identities=identities)
    except steering.SteeringUnavailable as exc:
        return {'partial': True, 'unavailable_sources': [exc.source],
                'data': {'scope': steering.resolve_scope(cat, alias), 'sessions': None, 'reason': str(exc)}}
    return {'partial': bool(data['unavailable_sources']), 'unavailable_sources': data['unavailable_sources'], 'data': data}


@app.get('/v1/steering/scope')
def v1_steering_scope(core: str = None, alias: str = 'slice-1'):
    """The scope resolution and its sessions (masked identities)."""
    return _steering_sessions(core, alias, identities=False)


@app.get('/v1/steering/sessions')
def v1_steering_sessions(core: str = None, scope: str = 'slice-1', identities: int = 0):
    """Census of the scope for the steering controller: identities=1 adds the full SUPI and the GPSI (UDM)."""
    return _steering_sessions(core, scope, identities=identities == 1)


@app.get('/v1/steering/measurements')
def v1_steering_measurements(core: str = None, ue: str = 'ue001', window: str = None):
    core, client, cat = _steering_ctx(core)
    if client is None:
        return _steering_unsupported(core)
    ue = _steering_ue(cat, ue)
    seconds = _steering_seconds(window, '5m', STEERING_MAX_RTT_WINDOW_S)
    now = time.time()
    try:
        data = steering.rtt(client, cat, ue, now - seconds, now, now)
    except steering.SteeringUnavailable as exc:
        return {'partial': True, 'unavailable_sources': [exc.source],
                'data': {'ue_ref': ue, 'criteria': client.cfg.criteria(), 'windows': None,
                         'evaluation': {'trigger': 'unknown', 'trigger_reason': str(exc), 'recovery': 'unknown'}}}
    return {'partial': data['stale'], 'unavailable_sources': ['ue-probe'] if data['stale'] else [], 'data': data}


@app.get('/v1/steering/slice-rtt')
def v1_steering_slice_rtt(core: str = None, scope: str = 'slice-1', ue_refs: str = '', expected: int = 0, since: float = None,
                          window: str = None, threshold_ms: float = None):
    """Slice-level RTT criterion over the given UE probes (the steered members): windows since `since` (or the last
    `window`), evaluation of the trigger with `threshold_ms` (default: the configured trigger)."""
    core, client, cat = _steering_ctx(core)
    if client is None:
        return _steering_unsupported(core)
    _steering_alias(cat, scope)
    refs = [r for r in (ue_refs or '').split(',') if r]
    for r in refs:
        _steering_ue(cat, r)
    if expected < 0 or expected > 1000 or (threshold_ms is not None and not 0 < threshold_ms <= 10000):
        raise HTTPException(422, {'error': 'invalid_argument'})
    now = time.time()
    seconds = _steering_seconds(window, '5m', STEERING_MAX_RTT_WINDOW_S)
    start = max(float(since), now - STEERING_MAX_RTT_WINDOW_S) if since is not None else now - seconds
    data = steering.slice_rtt(client, cat, refs, max(expected, len(refs)), start, now, threshold_ms, now)
    return {'partial': bool(data['unavailable']) or data['stale'], 'unavailable_sources': ['ue-probe'] if data['unavailable'] else [],
            'data': data}


@app.get('/v1/steering/path')
def v1_steering_path(core: str = None, ue: str = None, ue_ip: str = None, server: str = 'lab-server', window: str = None):
    """Branch of one UE flow towards a catalogued server on the DN taps (by UE address, or by catalogued UE simulator)."""
    core, client, cat = _steering_ctx(core)
    if client is None:
        return _steering_unsupported(core)
    server_name, server_ip = _steering_server(cat, server)
    seconds = _steering_seconds(window, '60s', STEERING_MAX_PATH_WINDOW_S)
    now = time.time()
    try:
        if ue_ip is None:
            ue = _steering_ue(cat, ue or '')
            scope = steering.sessions(client, cat, 'slice-1')
            ue_ip = next((x['ue_ipv4'] for x in scope['sessions'] if x['ue_ref'] == ue and x['ue_ipv4']), None)
            if ue_ip is None:
                return {'partial': True, 'unavailable_sources': ['session'], 'data': {'ue_ref': ue, 'current_uplink_branch': 'unknown',
                                                                                  'current_reason': 'no PDU address known for this UE'}}
        elif not steering.is_scope_address(cat, ue_ip):
            raise HTTPException(422, {'error': 'invalid_ue_ip', 'detail': 'the address must be in a steering scope pool'})
        data = steering.path(client, ue_ip, server_ip, now - seconds, now, now)
    except steering.SteeringUnavailable as exc:
        return {'partial': True, 'unavailable_sources': [exc.source],
                'data': {'ue_ip': ue_ip, 'current_uplink_branch': 'unknown', 'current_reason': str(exc)}}
    data.update(ue_ref=ue, server_name=server_name)
    return {'partial': data['current_uplink_branch'] == 'unknown', 'unavailable_sources': [], 'data': data}


@app.get('/v1/steering/topology')
def v1_steering_topology(core: str = None):
    core, client, cat = _steering_ctx(core)
    if client is None:
        return _steering_unsupported(core)
    try:
        data = steering.topology(client, cat)
    except steering.SteeringUnavailable as exc:
        return {'partial': True, 'unavailable_sources': [exc.source], 'data': {'paths': None, 'reason': str(exc)}}
    return {'partial': False, 'unavailable_sources': [], 'data': data}


def _steering_incidents(c, window):
    """Incident domain of the traffic steering (free5GC only, STEERING_ENABLED=1): the slice-level RTT criterion of the
    steerable flow of each scope, over the UE probes of its sessions. Probes that cannot be read mark 'steering'
    unavailable (open incidents go unknown)."""
    client = getattr(c, 'steering', None)
    if client is None:
        return [], []
    if c.steering_catalog is None:
        try:
            c.steering_catalog = steering.load_catalog(c.steering_cfg.catalog_path)
        except (OSError, ValueError):
            return [], ['steering']
    cat = c.steering_catalog
    incidents, unavailable = [], []
    now = time.time()
    seconds = (client.cfg.trigger_windows + 2) * client.cfg.window_s
    server = cat['applications']['lab-server']['server_ipv4']
    for alias in cat['scopes']:
        try:
            scope = steering.sessions(client, cat, alias)
        except steering.SteeringUnavailable:
            unavailable.append('steering')
            continue
        members = [x for x in scope['sessions'] if x['compatible']]
        refs = sorted({x['ue_ref'] for x in members if x['rtt_probe']})
        if not refs:
            continue
        r = steering.slice_rtt(client, cat, refs, len(members), now - seconds, now, None, now)
        if r['stale'] or r['unavailable']:
            unavailable.append('steering')
            if r['stale']:
                continue
        branches = {}
        for x in members:
            try:
                branches[x['ue_ref']] = steering.path(client, x['ue_ipv4'], server, now - 30, now, now)['current_uplink_branch']
            except steering.SteeringUnavailable:
                pass
        incident = correlation.steering_rtt_incident(steering.CORE, alias, server, r, branches, client.cfg.window_s, window)
        if incident:
            incidents.append(incident)
    return incidents, sorted(set(unavailable))


# ------------------------------------------------------------------- persistent incident history
_PERSISTED_KEYS = ('incident_id', 'fingerprint', 'occurrence', 'state', 'opened_at', 'last_seen_at', 'resolved_at', 'rule_ids',
                   'source_status', 'transition_reason', 'observations', 'persisted')


_FALLBACK_LOCK = threading.Lock()


def _incident_attrs(c):
    """Clients built before the persistent store existed (or test doubles) behave exactly as before: no store."""
    for name, default in (('store', None), ('incident_lock', _FALLBACK_LOCK), ('last_purge', 0.0), ('playbook_catalog', None)):
        if not hasattr(c, name):
            setattr(c, name, default)
    return c


def _remember(c, incidents):
    """Process-local fallback for incidents that are not (or cannot be) persisted: same bounded map as before."""
    for incident in incidents:
        c.incidents[incident['incident_id']] = incident
        if len(c.incidents) > MAX_INCIDENT_STORE:
            c.incidents.pop(next(iter(c.incidents)))


def _rule_ids_for(core):
    """Read-only view of the anomaly engine's current hysteresis state: ids of the rules of the same core and NF
    that are pending/active/recovering. Never evaluates a rule (the engine's cadence stays request-driven)."""
    try:
        engine = get_engine()
    except anomaly_config.ConfigError:
        return lambda incident: []
    snap = engine.states.snapshot()

    def ids(incident):
        nfs = set(incident.get('affected_network_functions') or [])
        return [r['id'] for r in engine.ruleset.rules if r['core'] == core and r.get('network_function') in nfs
                and (snap.get(r['id']) or {}).get('status') in ('pending', 'active', 'recovering')]
    return ids


def _maybe_purge(c):
    if time.time() - c.last_purge < 3600:
        return
    c.last_purge = time.time()
    try:
        c.store.purge()
        internal_metrics.record_incident_store('purge', 'ok')
    except incident_store.StoreUnavailable:
        internal_metrics.record_incident_store('purge', 'error')


def _record_events(events):
    """Metrics and one structured log line per journal event committed by an evaluation (ids in the log only,
    never in a metric label)."""
    for ev in events:
        internal_metrics.record_incident_event(ev['event_type'], ev['sequence'])
        logger.info('incident event recorded', extra={'fields': {
            'event': 'incident_event_recorded', 'event_type': ev['event_type'], 'event_id': ev['event_id'], 'sequence': ev['sequence'],
            'incident_id': ev['incident_id'], 'core': ev['core'], 'network_function': ev['network_function'],
            'incident_type': ev['incident_type'], 'severity': ev['severity'], 'previous_status': ev['previous_status'],
            'status': ev['status']}})


def _persist_incidents(c, core, window, incidents, unavailable):
    """Gives every computed incident its persistent identity and lifecycle state. Only evaluations with the
    lifecycle window (INCIDENT_EVALUATION_WINDOW) write; other windows read the open occurrence with the same
    fingerprint. A store failure never drops, invents or alters an incident: they are returned as computed,
    with the process-local id, and 'incident-store' is reported unavailable."""
    _incident_attrs(c)
    if c.store is None:
        _remember(c, incidents)
        return incidents
    operation = 'observe' if window == c.cfg.incident_evaluation_window else 'lookup'
    try:
        if operation == 'observe':
            with c.incident_lock:
                records = c.store.observe(core, window, incidents, unavailable, rule_ids_for=_rule_ids_for(core))
                transitions = list(c.store.transitions_recorded)
                events = list(c.store.events_recorded)
            for frm, to in transitions:
                internal_metrics.record_incident_transition(frm, to)
            _record_events(events)
            _maybe_purge(c)
        else:
            records = {}
            for incident in incidents:
                rec = c.store.find_open(incident['fingerprint'])
                if rec is not None:
                    records[incident['fingerprint']] = rec
        internal_metrics.record_incident_store(operation, 'ok')
    except incident_store.StoreUnavailable as exc:
        internal_metrics.record_incident_store(operation, 'error')
        logger.warning('incident store unavailable (%s): incidents served without persistence', exc)
        unavailable.append('incident-store')
        _remember(c, incidents)
        return [dict(i, persisted=False) for i in incidents]
    out = []
    for incident in incidents:
        rec = records.get(incident.get('fingerprint'))
        if rec is None:
            _remember(c, [incident])
            out.append(dict(incident, persisted=False))
            continue
        merged = dict(incident)        # freshly computed evidence and correlation; identity and lifecycle from the store
        merged.update({k: rec[k] for k in _PERSISTED_KEYS})
        merged['status'] = rec['state']
        merged['started_at'] = rec['opened_at']
        out.append(merged)
    return out


def evaluate_incidents_once(c, core, unavailable_out=None):
    """One lifecycle evaluation of a core (the background loop's unit of work). `unavailable_out`, when given,
    receives the sources (backends, 'incident-store') that could not be used in this evaluation."""
    window = c.cfg.incident_evaluation_window
    incidents, unavailable = _compute_incidents(c, core, window)
    out = _persist_incidents(c, core, window, incidents, unavailable)
    if unavailable_out is not None:
        unavailable_out.extend(sorted(set(unavailable)))
    return out


class IncidentEvaluator(threading.Thread):
    """Evaluates both cores every INCIDENT_EVALUATION_INTERVAL_SECONDS so the history (and the event journal) exists
    even when nobody asks. Read-only towards the backends (the same queries as GET /v1/incidents); never raises.

    Each cycle runs in a worker bounded by `timeout`: a cycle still running at the deadline is reported as a timeout
    and, while it runs, later cycles are skipped (`cycle_lock`), so two evaluations never overlap. A backend that
    does not answer makes the affected incidents `unknown` (never resolved), as for any other evaluation."""

    def __init__(self, interval, timeout=45.0):
        super().__init__(name='incident-evaluator', daemon=True)
        self.interval = interval
        self.timeout = timeout
        self.stopped = threading.Event()
        self.cycle_lock = threading.Lock()

    def _cycle(self):
        started = time.monotonic()
        outcome = 'ok'
        try:
            c = get_clients()
            for core in CORES:
                if self.stopped.is_set():
                    break
                try:
                    unavailable = []
                    evaluate_incidents_once(c, core, unavailable)
                    if 'incident-store' in unavailable:
                        result = 'error'        # nothing could be persisted: no transition, no event for this core
                    else:
                        result = 'partial' if unavailable else 'ok'   # a silent backend: its incidents become unknown
                    internal_metrics.record_incident_evaluation(core, result)
                    if result != 'ok' and outcome != 'error':
                        outcome = result
                except Exception as exc:   # one failed core must never stop the history
                    outcome = 'error'
                    internal_metrics.record_incident_evaluation(core, 'error')
                    logger.warning('incident evaluation of %s failed: %s', core, exc,
                                   extra={'fields': {'event': 'incident_evaluation_failed', 'core': core}})
        finally:
            duration = time.monotonic() - started
            internal_metrics.record_incident_evaluation_cycle(outcome, duration)
            self.cycle_lock.release()

    def run_cycle(self):
        """One cycle; returns 'done', 'timeout' or 'skipped' (the cycle's own outcome -- ok | partial | error -- is in the
        metrics and in the logs)."""
        if not self.cycle_lock.acquire(blocking=False):
            internal_metrics.record_incident_evaluation_cycle('skipped', None)
            logger.warning('incident evaluation cycle skipped: the previous one is still running',
                           extra={'fields': {'event': 'incident_evaluation_skipped'}})
            return 'skipped'
        worker = threading.Thread(target=self._cycle, name='incident-evaluation-cycle', daemon=True)
        worker.start()
        worker.join(self.timeout)
        if worker.is_alive():
            internal_metrics.record_incident_evaluation_cycle('timeout', None)
            logger.warning('incident evaluation cycle exceeded %.0fs: still running, next cycles skipped until it ends', self.timeout,
                           extra={'fields': {'event': 'incident_evaluation_timeout'}})
            return 'timeout'
        return 'done'

    def run(self):
        logger.info('incident evaluator started', extra={'fields': {'event': 'incident_evaluator_started',
                                                                     'interval_seconds': self.interval, 'timeout_seconds': self.timeout}})
        while not self.stopped.wait(self.interval):
            self.run_cycle()
        logger.info('incident evaluator stopped', extra={'fields': {'event': 'incident_evaluator_stopped'}})

    def stop(self, wait=5.0):
        self.stopped.set()
        self.join(wait)


_evaluator = None


def _start_incident_evaluator():
    global _evaluator
    c = get_clients()
    if c.store is None:
        return
    try:
        c.store.open()
        internal_metrics.record_incident_store('open', 'ok')
        internal_metrics.set_incident_events_latest_sequence(c.store.latest_sequence())
    except incident_store.StoreUnavailable as exc:
        internal_metrics.record_incident_store('open', 'error')
        logger.warning('incident store not available at startup: %s', exc)
    if c.cfg.incident_evaluation_interval_seconds > 0 and _evaluator is None:
        _evaluator = IncidentEvaluator(c.cfg.incident_evaluation_interval_seconds, c.cfg.incident_evaluation_timeout_seconds)
        _evaluator.start()


def _stop_incident_evaluator():
    global _evaluator
    if _evaluator is not None:
        _evaluator.stop()
        _evaluator = None


def _store_status(c):
    _incident_attrs(c)
    if c.store is None:
        return {'configured': False, 'available': False, 'reason': 'INCIDENT_DB_PATH not set'}
    try:
        counts = c.store.counts()
        return {'configured': True, 'available': True, 'schema_version': c.store.schema_version(), 'occurrences_by_state': counts,
                'retention_days': c.cfg.incident_retention_days, 'lifecycle_window': c.cfg.incident_evaluation_window,
                'evaluation_interval_seconds': c.cfg.incident_evaluation_interval_seconds,
                'events': {'latest_sequence': c.store.latest_sequence(), 'by_type': c.store.event_counts(),
                           'retention_days': c.cfg.incident_event_retention_days}}
    except incident_store.StoreUnavailable as exc:
        return {'configured': True, 'available': False, 'reason': str(exc)}


@app.get('/v1/incidents')
def v1_incidents(core: str = None, window: str = None):
    c = get_clients()
    window = window or c.cfg.default_window
    core = _v1_core(core)
    _v1_window(window, c.cfg)
    incidents, unavailable = _compute_incidents(c, core, window)
    incidents = _persist_incidents(c, core, window, incidents, unavailable)
    persistence = {'store': 'disabled' if c.store is None else ('unavailable' if 'incident-store' in unavailable else 'available'),
                   'lifecycle_window': c.cfg.incident_evaluation_window,
                   'lifecycle_updated': c.store is not None and window == c.cfg.incident_evaluation_window
                   and 'incident-store' not in unavailable}
    return {'partial': bool(unavailable), 'unavailable_sources': sorted(set(unavailable)),
            'data': {'core': core, 'window': window, 'count': len(incidents), 'incidents': incidents, 'persistence': persistence}}


@app.get('/v1/incident-history')
def v1_incident_history(core: str = None, state: str = None, limit: int = None):
    """Persisted occurrences, newest first (any state, or one of pending/active/recovering/resolved/unknown)."""
    c = get_clients()
    core = _v1_core(core)
    limit = _v1_limit(limit, c.cfg)
    if state is not None and state not in incident_store.STATES:
        raise HTTPException(422, {'error': 'invalid_state', 'detail': 'state must be one of %s' % list(incident_store.STATES)})
    if c.store is None:
        raise HTTPException(503, {'error': 'incident_store_disabled', 'detail': 'INCIDENT_DB_PATH not set'})
    try:
        items = c.store.list(core=core, states=[state] if state else None, limit=limit)
        internal_metrics.record_incident_store('list', 'ok')
    except incident_store.StoreUnavailable as exc:
        internal_metrics.record_incident_store('list', 'error')
        raise HTTPException(503, {'error': 'incident_store_unavailable', 'detail': str(exc)})
    return {'partial': False, 'unavailable_sources': [],
            'data': {'core': core, 'state': state, 'count': len(items), 'incidents': items, 'store': _store_status(c)}}


def _lookup_incident(c, incident_id):
    """(record, origin) with origin 'store' or 'memory'. 404 when the id exists nowhere; 503 when the store
    could not be read and the id is not known in memory either (never a 404 that is really an outage)."""
    _incident_attrs(c)
    store_error = None
    if c.store is not None:
        try:
            rec = c.store.get(incident_id)
            internal_metrics.record_incident_store('get', 'ok')
            if rec is not None:
                return rec, 'store'
        except incident_store.StoreUnavailable as exc:
            internal_metrics.record_incident_store('get', 'error')
            store_error = str(exc)
    rec = c.incidents.get(incident_id)
    if rec is not None:
        return dict(rec, persisted=False), 'memory'
    if store_error:
        raise HTTPException(503, {'error': 'incident_store_unavailable', 'incident_id': incident_id, 'detail': store_error})
    raise HTTPException(404, {'error': 'incident_not_found', 'incident_id': incident_id,
                              'detail': 'not in the persistent incident history nor among the incidents computed by this process'})


@app.get('/v1/incidents/{incident_id}')
def v1_incident(incident_id: str):
    rec, _ = _lookup_incident(get_clients(), incident_id)
    return rec


@app.get('/v1/incidents/{incident_id}/evidence')
def v1_incident_evidence(incident_id: str):
    rec, _ = _lookup_incident(get_clients(), incident_id)
    return {k: v for k, v in (rec.get('evidence') or {}).items() if isinstance(v, list)}


@app.get('/v1/incidents/{incident_id}/timeline')
def v1_incident_timeline(incident_id: str):
    c = get_clients()
    rec, origin = _lookup_incident(c, incident_id)
    base = {'incident_id': incident_id, 'core': rec.get('core'), 'type': rec.get('type'), 'state': rec.get('state', rec.get('status'))}
    if origin == 'memory':
        return dict(base, persisted=False, count=0, transitions=[],
                    note='incident computed for a window other than the lifecycle window (or while the store was unavailable): '
                         'it has no persistent timeline')
    try:
        transitions = c.store.timeline(incident_id)
        internal_metrics.record_incident_store('timeline', 'ok')
    except incident_store.StoreUnavailable as exc:
        internal_metrics.record_incident_store('timeline', 'error')
        raise HTTPException(503, {'error': 'incident_store_unavailable', 'incident_id': incident_id, 'detail': str(exc)})
    return dict(base, persisted=True, fingerprint=rec['fingerprint'], occurrence=rec['occurrence'], opened_at=rec['opened_at'],
                last_seen_at=rec['last_seen_at'], resolved_at=rec['resolved_at'], count=len(transitions), transitions=transitions,
                note=None if transitions else 'timeline empty')


# ------------------------------------------------------------------- event journal (services/README.md)
EVENTS_MAX_LIMIT = 500
EVENTS_DEFAULT_LIMIT = 100


def _events_store(c):
    _incident_attrs(c)
    if c.store is None:
        raise HTTPException(503, {'error': 'incident_store_disabled', 'detail': 'INCIDENT_DB_PATH not set: no event journal'})
    return c.store


def _nonneg_int(name, raw, default, maximum=None, minimum=0):
    """Strict integer query parameter: digits only (no sign, no float, no blank), within [minimum, maximum]."""
    if raw is None:
        return default
    text = raw.strip()
    if not text.isdigit() or len(text) > 18:
        raise HTTPException(422, {'error': 'invalid_%s' % name, 'detail': '%s must be an integer >= %d' % (name, minimum)})
    n = int(text)
    if n < minimum or (maximum is not None and n > maximum):
        raise HTTPException(422, {'error': 'invalid_%s' % name,
                                  'detail': '%s must be between %d and %s' % (name, minimum, maximum if maximum is not None else 'inf')})
    return n


@app.get('/v1/events')
def v1_events(after_sequence: Optional[str] = None, limit: Optional[str] = None):
    """Incident lifecycle events (incident.opened / incident.resolved) with sequence > after_sequence, ascending.
    `latest_sequence` is the highest sequence ever assigned; `gap` is true when events after the cursor were
    already removed by retention; `cursor_ahead` when the cursor is beyond the journal (a different database)."""
    c = get_clients()
    after = _nonneg_int('after_sequence', after_sequence, 0)
    lim = _nonneg_int('limit', limit, EVENTS_DEFAULT_LIMIT, maximum=EVENTS_MAX_LIMIT, minimum=1)
    store = _events_store(c)
    try:
        page = store.events_after(after, lim)
        internal_metrics.record_incident_store('events', 'ok')
    except incident_store.StoreUnavailable as exc:
        internal_metrics.record_incident_store('events', 'error')
        raise HTTPException(503, {'error': 'incident_store_unavailable', 'detail': str(exc)})
    internal_metrics.set_incident_events_latest_sequence(page['latest_sequence'])
    events = page['events']
    oldest = page['oldest_retained_sequence']
    return {'partial': False, 'unavailable_sources': [],
            'data': {'after_sequence': after, 'limit': lim, 'count': len(events), 'events': events,
                     'next_after_sequence': events[-1]['sequence'] if events else min(after, page['latest_sequence']),
                     'has_more': page['has_more'], 'latest_sequence': page['latest_sequence'], 'oldest_retained_sequence': oldest,
                     'gap': oldest is not None and after + 1 < oldest,
                     'cursor_ahead': after > page['latest_sequence'],
                     'event_types': list(incident_store.EVENT_TYPES), 'retention_days': c.cfg.incident_event_retention_days}}


@app.get('/v1/events/{event_id}')
def v1_event(event_id: str):
    if not incident_store.EVENT_ID_RE.match(event_id or ''):
        raise HTTPException(422, {'error': 'invalid_event_id', 'detail': "event_id must match 'evt_' followed by 16 lowercase hex characters"})
    store = _events_store(get_clients())
    try:
        ev = store.event(event_id)
        latest = store.latest_sequence()
        internal_metrics.record_incident_store('event', 'ok')
    except incident_store.StoreUnavailable as exc:
        internal_metrics.record_incident_store('event', 'error')
        raise HTTPException(503, {'error': 'incident_store_unavailable', 'event_id': event_id, 'detail': str(exc)})
    if ev is None:
        raise HTTPException(404, {'error': 'event_not_found', 'event_id': event_id, 'latest_sequence': latest,
                                  'detail': 'not in the event journal (never recorded, or removed by retention)'})
    return dict(ev, latest_sequence=latest)


# ------------------------------------------------------------------- operational guidance
def _playbook_catalog(c):
    _incident_attrs(c)
    if c.playbook_catalog is None:
        try:
            c.playbook_catalog = playbooks.load(c.cfg.playbooks_path or None)
        except playbooks.PlaybookError as exc:
            raise HTTPException(503, {'error': 'playbooks_unavailable', 'detail': str(exc)})
    return c.playbook_catalog


def _active_rule_signals(core, nf):
    try:
        engine = get_engine()
    except anomaly_config.ConfigError:
        return []
    snap = engine.states.snapshot()
    return sorted({r['signal'] for r in engine.ruleset.rules if r['core'] == core and (nf is None or r.get('network_function') == nf)
                   and (snap.get(r['id']) or {}).get('status') in ('pending', 'active', 'recovering')})


def _nwdaf_rule_not_normal(core):
    try:
        engine = get_engine()
    except anomaly_config.ConfigError:
        return False
    snap = engine.states.snapshot()
    return any(r['core'] == core and r['rule_kind'] == 'nwdaf' and (snap.get(r['id']) or {}).get('status') in ('pending', 'active', 'recovering')
               for r in engine.ruleset.rules)


def _live_health(c, core, nf, unavailable):
    if nf is None:
        return None
    got = _guarded('prometheus', c.breakers['prometheus'], c.cache, ('guidance-health', core, nf, c.cfg.incident_evaluation_window),
                   lambda: _with_errors(metrics_analyzer.nf_status, c.prom, core, nf, c.cfg.incident_evaluation_window, c.cfg), unavailable)
    return _absorbed(got, None, unavailable) if got is not None else None


def _unreachable_backends(c):
    return sorted(b['name'] for b in metrics_analyzer.backend_reachability(c.prom, c.loki, c.tempo) if not b.get('reachable'))


def _incident_context(c, rec, unavailable):
    ev = rec.get('evidence') or {}
    counts = {b: len(ev.get(b) or []) for b in ('metrics', 'logs', 'traces', 'nwdaf')}
    degraded = sorted({(e.get('attributes') or {}).get('name') for e in ev.get('metrics') or []
                       if e.get('severity') in ('warning', 'critical')} - {None})
    trace_attrs = [(e.get('attributes') or {}) for e in ev.get('traces') or []]
    http = next((a.get('http_status_code') for a in trace_attrs if a.get('http_status_code') is not None), None)
    kind = rec.get('type')
    nf = rec.get('network_function') or (rec.get('affected_network_functions') or [None])[0]
    down_sources = sorted({s for s, v in (rec.get('source_status') or {}).items() if v == 'unavailable'} | set(_unreachable_backends(c)))
    health = _live_health(c, rec['core'], nf, unavailable) if kind in ('NF_UNAVAILABLE', 'NF_DEGRADATION', 'TELEMETRY_UNAVAILABLE') else None
    return {
        'incident_type': kind, 'state': rec.get('state', rec.get('status')), 'severity': rec.get('severity'), 'core': rec['core'],
        'network_function': nf, 'correlation_type': (rec.get('correlation') or {}).get('type'),
        'correlation_confidence': (rec.get('correlation') or {}).get('confidence', rec.get('confidence')),
        'evidence_counts': counts, 'degraded_signals': degraded, 'active_rule_signals': _active_rule_signals(rec['core'], nf),
        'unavailable_sources': down_sources, 'nf_status': (health or {}).get('status'),
        'platform_state': (health or {}).get('platform_state'), 'telemetry_state': (health or {}).get('telemetry_state'),
        'procedure_status': {'PROCEDURE_FAILURE': 'failure', 'PROCEDURE_UNKNOWN': 'unknown'}.get(kind),
        'http_status_code': http, 'situations': ['NWDAF_ABNORMAL_UNCALIBRATED'] if _nwdaf_rule_not_normal(rec['core']) else [],
    }


def _guidance_result(sel):
    if sel['recommended_actions']:
        return 'actions'
    return 'checks_only' if sel['playbooks'] else 'no_playbook'


@app.get('/v1/incidents/{incident_id}/guidance')
def v1_incident_guidance(incident_id: str):
    """Playbooks selected for one incident and filtered against its real context. Read-only: every item is
    manual, automatic_execution is always false, and an action whose conditions do not hold is withheld."""
    c = get_clients()
    catalog = _playbook_catalog(c)
    try:
        rec, origin = _lookup_incident(c, incident_id)
    except HTTPException as exc:
        internal_metrics.record_guidance('incident', 'not_found' if exc.status_code == 404 else 'error')
        raise
    unavailable = []
    ctx = _incident_context(c, rec, unavailable)
    sel = catalog.select(ctx)
    timeline = []
    if origin == 'store':
        try:
            timeline = c.store.timeline(incident_id)[-10:]
        except incident_store.StoreUnavailable:
            unavailable.append('incident-store')
    internal_metrics.record_guidance('incident', 'ok', _guidance_result(sel))
    data = {'incident_id': incident_id, 'core': rec['core'], 'network_function': ctx['network_function'], 'incident_type': ctx['incident_type'],
            'state': ctx['state'], 'severity': rec.get('severity'), 'summary': rec.get('summary'), 'opened_at': rec.get('opened_at', rec.get('started_at')),
            'last_seen_at': rec.get('last_seen_at'), 'resolved_at': rec.get('resolved_at'), 'correlation': rec.get('correlation'),
            'persisted': origin == 'store', 'timeline': timeline,
            'context': {k: ctx[k] for k in ('evidence_counts', 'degraded_signals', 'active_rule_signals', 'unavailable_sources', 'nf_status',
                                            'platform_state', 'telemetry_state', 'procedure_status', 'http_status_code', 'situations')},
            **sel}
    data['automatic_execution'] = False
    return {'partial': bool(unavailable), 'unavailable_sources': sorted(set(unavailable)), 'data': data}


@app.get('/v1/guidance')
def v1_guidance(core: str = None, network_function: str = None):
    """Guidance when no incident id is at hand: open incidents of the core/NF (to be read one by one), or the
    situation playbooks -- no anomaly detected, insufficient data, observability backend unavailable,
    uncalibrated NWDAF anomaly. Never invents an incident."""
    c = get_clients()
    core = _v1_core(core)
    nf = _v1_nf(core, network_function)
    catalog = _playbook_catalog(c)
    unavailable = []
    unreachable = _unreachable_backends(c)
    open_items = []
    if c.store is not None:
        try:
            open_items = c.store.list(core=core, states=list(incident_store.OPEN_STATES), limit=100)
            internal_metrics.record_incident_store('list', 'ok')
        except incident_store.StoreUnavailable:
            internal_metrics.record_incident_store('list', 'error')
            unavailable.append('incident-store')
    if c.store is None or 'incident-store' in unavailable:
        computed, more = _compute_incidents(c, core, c.cfg.incident_evaluation_window)
        unavailable += more
        open_items = computed
    if nf is not None:
        open_items = [i for i in open_items if nf in (i.get('affected_network_functions') or [])]
    health = _live_health(c, core, nf, unavailable)
    situations = []
    if unreachable:
        situations.append('BACKEND_UNAVAILABLE')
    if nf is not None and (health is None or health.get('status') == 'unknown'):
        situations.append('INSUFFICIENT_DATA')
    if _nwdaf_rule_not_normal(core):
        situations.append('NWDAF_ABNORMAL_UNCALIBRATED')
    if not open_items and 'INSUFFICIENT_DATA' not in situations and 'BACKEND_UNAVAILABLE' not in situations \
            and (health is None or health.get('status') == 'up'):
        situations.append('NO_ANOMALY_DETECTED')
    ctx = {'core': core, 'network_function': nf, 'situations': situations, 'open_incidents': len(open_items),
           'unavailable_sources': unreachable, 'nf_status': (health or {}).get('status'),
           'platform_state': (health or {}).get('platform_state'), 'telemetry_state': (health or {}).get('telemetry_state'),
           'evidence_counts': {}}
    sel = catalog.select(ctx)
    internal_metrics.record_guidance('situational', 'ok', _guidance_result(sel))
    data = {'core': core, 'network_function': nf, 'situations': situations,
            'open_incidents': [{'incident_id': i['incident_id'], 'type': i['type'], 'state': i.get('state', i.get('status')),
                                'severity': i.get('severity'), 'affected_network_functions': i.get('affected_network_functions')}
                               for i in open_items],
            'context': {k: ctx[k] for k in ('unavailable_sources', 'nf_status', 'platform_state', 'telemetry_state', 'open_incidents')},
            **sel}
    if open_items:
        data['limitations'] = data['limitations'] + ['Ci sono incidenti aperti: la guidance specifica di ciascuno si ottiene con il suo incident_id.']
    data['automatic_execution'] = False
    return {'partial': bool(unavailable), 'unavailable_sources': sorted(set(unavailable)), 'data': data}


# ---------------------------------------------------------------------------- anomaly rules / baselines
def _rule_public(r, engine):
    """A rule as the API exposes it: the declared config plus its live hysteresis state -- never the
    internal `_cooldown_seconds` cache field."""
    state = engine.states.get(r['id'])
    out = {k: v for k, v in r.items() if not k.startswith('_')}
    out['current_status'] = state.status
    out['last_seen'] = state.last_seen
    return out


@app.get('/v1/anomaly-rules')
def v1_anomaly_rules(core: str = None, network_function: str = None, rule_kind: str = None,
                     severity: str = None, signal: str = None):
    """Read-only listing of every declared rule (enabled or not -- a disabled/uncalibrated rule, e.g.
    REGISTRATION duration, is still listed so a caller can see the gap instead of it being invisible)."""
    if core is not None:
        core = _v1_core(core)
    if rule_kind is not None and rule_kind not in anomaly_config.RULE_KINDS:
        raise HTTPException(422, {'error': 'invalid_rule_kind', 'detail': 'rule_kind must be one of %s' % list(anomaly_config.RULE_KINDS)})
    if severity is not None and severity not in anomaly_config.SEVERITIES:
        raise HTTPException(422, {'error': 'invalid_severity', 'detail': 'severity must be one of %s' % list(anomaly_config.SEVERITIES)})
    engine = get_engine()
    rules = engine.ruleset.rules
    if core:
        rules = [r for r in rules if r['core'] == core]
    if network_function:
        rules = [r for r in rules if r.get('network_function') == network_function]
    if rule_kind:
        rules = [r for r in rules if r['rule_kind'] == rule_kind]
    if severity:
        rules = [r for r in rules if r['severity'] == severity]
    if signal:
        rules = [r for r in rules if r['signal'] == signal]
    return {'config_version': engine.ruleset.config_version, 'baseline_reference': engine.ruleset.baseline_reference,
            'count': len(rules), 'rules': [_rule_public(r, engine) for r in rules]}


@app.get('/v1/anomaly-rules/{rule_id}')
def v1_anomaly_rule(rule_id: str):
    engine = get_engine()
    r = engine.ruleset.by_id(rule_id)
    if r is None:
        raise HTTPException(404, {'error': 'rule_not_found', 'rule_id': rule_id})
    return _rule_public(r, engine)


@app.get('/v1/baselines')
def v1_baselines():
    """Per-core summary of how many rules are genuinely calibrated vs. static vs. uncalibrated, and which
    baseline report backs the currently-loaded config -- not the raw baseline samples themselves (those
    stay in baselines/anomaly-baseline/<ts>/, git-ignored, never served by this API)."""
    engine = get_engine()
    return {'config_version': engine.ruleset.config_version, 'generated_at': engine.ruleset.generated_at,
            'baseline_reference': engine.ruleset.baseline_reference,
            'cores': {core: _baseline_summary(engine, core) for core in CORES}}


def _baseline_summary(engine, core):
    rules = [r for r in engine.ruleset.rules if r['core'] == core]
    by_status = {}
    for r in rules:
        by_status[r['calibration_status']] = by_status.get(r['calibration_status'], 0) + 1
    return {'rule_count': len(rules), 'by_calibration_status': by_status,
            'uncalibrated_rule_ids': sorted(r['id'] for r in rules if r['calibration_status'] == 'uncalibrated')}


@app.get('/v1/baselines/{core}')
def v1_baseline(core: str):
    core = _v1_core(core)
    engine = get_engine()
    return {'core': core, 'config_version': engine.ruleset.config_version,
            'baseline_reference': engine.ruleset.baseline_reference, **_baseline_summary(engine, core)}
