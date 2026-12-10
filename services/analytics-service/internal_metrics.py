"""The service's own Prometheus metrics (the internal metrics of the service), exposed at GET
/metrics in the standard text exposition format. Counters are process-local, thread-safe, in memory --
no external time-series storage is introduced by this service.
"""
import threading
import time

_lock = threading.Lock()
_requests_total = {}          # (route, status_class) -> count
_backend_calls_total = {}     # (backend, outcome) -> count   outcome: ok | error | circuit_open
_cache_events_total = {}      # outcome -> count              outcome: hit | miss
# NWDAF-specific counters (services/README.md), kept separate from the
# generic ones above so a caller can watch the NWDAF domain in isolation. Labels are the same
# low-cardinality (core, analytic_id, result) triad everywhere -- never a SUPI, trace id or URL.
_nwdaf_queries_total = {}         # (core, analytic_id) -> count
_nwdaf_query_errors_total = {}    # (core, analytic_id) -> count
_nwdaf_cache_hits_total = {}      # (core, analytic_id) -> count
_nwdaf_cache_misses_total = {}    # (core, analytic_id) -> count
_nwdaf_partial_responses_total = {}  # (core,) -> count
_nwdaf_source_available = {}      # core -> 0/1 (gauge, last observed)

# Anomaly-detection engine counters/gauges (services/README.md). Labels are rule_id,
# core, status/from_status/to_status/reason -- rule_id and status are both small, fixed, config-defined
# vocabularies (never a trace id, SUPI, IMSI, incident id, timestamp or free-text error message).
_anomaly_evaluations_total = {}   # (rule_id, core, result) -> count        result: normal|pending|active|recovering|unknown
_anomaly_state = {}               # (rule_id, core) -> status               gauge, last observed
_anomaly_transitions_total = {}   # (rule_id, core, from_status, to_status) -> count
_anomaly_unknown_total = {}       # (rule_id, core, reason) -> count
_anomaly_cooldown_suppressed_total = {}  # (rule_id, core) -> count
_anomaly_config_info = {}         # config_version -> 1 (gauge, last observed; a new version replaces the old key)
# Incident persistence and operational guidance (services/README.md). Labels are closed vocabularies
# only (operation, outcome, from/to state, guidance kind, result) -- never an incident id, fingerprint, playbook
# content, trace id or question text.
_incident_store_operations_total = {}   # (operation, outcome) -> count   outcome: ok | error
_incident_store_errors_total = {}       # (operation,) -> count
_incident_state_transitions_total = {}  # (from_state, to_state) -> count  from_state 'none' for a new occurrence
_guidance_requests_total = {}           # (kind, outcome) -> count         kind: incident | situational
_guidance_results_total = {}            # (result,) -> count               result: actions | checks_only | no_playbook
# Event journal and background evaluation (services/README.md): event_type, core and outcome only --
# never an event id, incident id or sequence as a label (the latest sequence is a gauge VALUE).
_incident_events_total = {}             # (event_type,) -> count
_incident_events_latest_sequence = [None]   # gauge: highest sequence assigned by the journal (None until known)
_incident_evaluations_total = {}        # (core, outcome) -> count         outcome: ok | partial | error
_incident_evaluation_cycles_total = {}  # (outcome,) -> count              outcome: ok | partial | error | timeout | skipped
_incident_evaluation_cycle_seconds = [0.0, 0]   # summary: [sum, count] of completed cycles
_incident_evaluation_last_success = [None]      # gauge: unix time of the last cycle that completed with outcome ok


def _bump(table, key):
    with _lock:
        table[key] = table.get(key, 0) + 1


def record_request(route, status_code):
    _bump(_requests_total, (route, '%dxx' % (status_code // 100)))


def record_backend_call(backend, outcome):
    _bump(_backend_calls_total, (backend, outcome))


def record_cache(outcome):
    _bump(_cache_events_total, (outcome,))


def record_nwdaf_query(core, analytic_id, error=False):
    _bump(_nwdaf_queries_total, (core, analytic_id))
    if error:
        _bump(_nwdaf_query_errors_total, (core, analytic_id))


def record_nwdaf_cache(core, analytic_id, hit):
    _bump(_nwdaf_cache_hits_total if hit else _nwdaf_cache_misses_total, (core, analytic_id))


def record_nwdaf_partial(core):
    _bump(_nwdaf_partial_responses_total, (core,))


def record_nwdaf_source_available(core, available):
    with _lock:
        _nwdaf_source_available[core] = 1 if available else 0


def record_anomaly_evaluation(rule_id, core, status, previous_status=None, notify=False, cooldown_suppressed=False, unknown_reason=None):
    # Each call below takes _lock itself (_bump is not reentrant-safe to call while already holding it) --
    # deliberately NOT one big `with _lock:` block wrapping all of them.
    _bump(_anomaly_evaluations_total, (rule_id, core, status))
    with _lock:
        _anomaly_state[(rule_id, core)] = status
    if previous_status is not None and previous_status != status:
        _bump(_anomaly_transitions_total, (rule_id, core, previous_status, status))
    if status == 'unknown' and unknown_reason:
        _bump(_anomaly_unknown_total, (rule_id, core, unknown_reason))
    if cooldown_suppressed:
        _bump(_anomaly_cooldown_suppressed_total, (rule_id, core))


def record_anomaly_config_info(config_version):
    with _lock:
        _anomaly_config_info.clear()
        _anomaly_config_info[config_version] = 1


def record_incident_store(operation, outcome):
    _bump(_incident_store_operations_total, (operation, outcome))
    if outcome != 'ok':
        _bump(_incident_store_errors_total, (operation,))


def record_incident_transition(from_state, to_state):
    _bump(_incident_state_transitions_total, (from_state or 'none', to_state))


def record_guidance(kind, outcome, result=None):
    _bump(_guidance_requests_total, (kind, outcome))
    if result:
        _bump(_guidance_results_total, (result,))


def record_incident_event(event_type, sequence):
    _bump(_incident_events_total, (event_type,))
    set_incident_events_latest_sequence(sequence)


def set_incident_events_latest_sequence(sequence):
    with _lock:
        if sequence is not None and (_incident_events_latest_sequence[0] is None or sequence > _incident_events_latest_sequence[0]):
            _incident_events_latest_sequence[0] = int(sequence)


def record_incident_evaluation(core, outcome):
    _bump(_incident_evaluations_total, (core, outcome))


def record_incident_evaluation_cycle(outcome, duration_seconds):
    _bump(_incident_evaluation_cycles_total, (outcome,))
    if duration_seconds is not None:
        with _lock:
            _incident_evaluation_cycle_seconds[0] += float(duration_seconds)
            _incident_evaluation_cycle_seconds[1] += 1
            if outcome == 'ok':
                _incident_evaluation_last_success[0] = time.time()


def render():
    lines = [
        '# HELP analytics_service_requests_total HTTP requests served by this instance, by route and status class.',
        '# TYPE analytics_service_requests_total counter',
    ]
    with _lock:
        for (route, status_class), n in sorted(_requests_total.items()):
            lines.append('analytics_service_requests_total{route="%s",status="%s"} %d' % (route, status_class, n))
        lines += ['# HELP analytics_service_backend_calls_total Calls to Tempo/Prometheus/Loki, by outcome.',
                 '# TYPE analytics_service_backend_calls_total counter']
        for (backend, outcome), n in sorted(_backend_calls_total.items()):
            lines.append('analytics_service_backend_calls_total{backend="%s",outcome="%s"} %d' % (backend, outcome, n))
        lines += ['# HELP analytics_service_cache_events_total Internal TTL-cache hits/misses.',
                 '# TYPE analytics_service_cache_events_total counter']
        for (outcome,), n in sorted(_cache_events_total.items()):
            lines.append('analytics_service_cache_events_total{outcome="%s"} %d' % (outcome, n))
        lines += ['# HELP analytics_nwdaf_queries_total NWDAF analytic queries served, by core and analytic_id.',
                 '# TYPE analytics_nwdaf_queries_total counter']
        for (core, aid), n in sorted(_nwdaf_queries_total.items()):
            lines.append('analytics_nwdaf_queries_total{core="%s",analytic_id="%s"} %d' % (core, aid, n))
        lines += ['# HELP analytics_nwdaf_query_errors_total NWDAF analytic queries that hit a backend error.',
                 '# TYPE analytics_nwdaf_query_errors_total counter']
        for (core, aid), n in sorted(_nwdaf_query_errors_total.items()):
            lines.append('analytics_nwdaf_query_errors_total{core="%s",analytic_id="%s"} %d' % (core, aid, n))
        lines += ['# HELP analytics_nwdaf_cache_hits_total NWDAF query cache hits, by core and analytic_id.',
                 '# TYPE analytics_nwdaf_cache_hits_total counter']
        for (core, aid), n in sorted(_nwdaf_cache_hits_total.items()):
            lines.append('analytics_nwdaf_cache_hits_total{core="%s",analytic_id="%s"} %d' % (core, aid, n))
        lines += ['# HELP analytics_nwdaf_cache_misses_total NWDAF query cache misses, by core and analytic_id.',
                 '# TYPE analytics_nwdaf_cache_misses_total counter']
        for (core, aid), n in sorted(_nwdaf_cache_misses_total.items()):
            lines.append('analytics_nwdaf_cache_misses_total{core="%s",analytic_id="%s"} %d' % (core, aid, n))
        lines += ['# HELP analytics_nwdaf_partial_responses_total /v1/nwdaf/* responses returned partial, by core.',
                 '# TYPE analytics_nwdaf_partial_responses_total counter']
        for (core,), n in sorted(_nwdaf_partial_responses_total.items()):
            lines.append('analytics_nwdaf_partial_responses_total{core="%s"} %d' % (core, n))
        lines += ['# HELP analytics_nwdaf_source_available Whether the NWDAF pipeline was reachable at the last check (1/0), by core.',
                 '# TYPE analytics_nwdaf_source_available gauge']
        for core, v in sorted(_nwdaf_source_available.items()):
            lines.append('analytics_nwdaf_source_available{core="%s"} %d' % (core, v))
        lines += ['# HELP analytics_anomaly_evaluations_total Anomaly rule evaluations, by rule, core and result.',
                 '# TYPE analytics_anomaly_evaluations_total counter']
        for (rid, core, result), n in sorted(_anomaly_evaluations_total.items()):
            lines.append('analytics_anomaly_evaluations_total{rule_id="%s",core="%s",result="%s"} %d' % (rid, core, result, n))
        lines += ['# HELP analytics_anomaly_state Current status of each anomaly rule (last observed evaluation), one series per status value (1 = current, 0 = not current).',
                 '# TYPE analytics_anomaly_state gauge']
        for (rid, core), status in sorted(_anomaly_state.items()):
            for s in ('normal', 'pending', 'active', 'recovering', 'unknown'):
                lines.append('analytics_anomaly_state{rule_id="%s",core="%s",status="%s"} %d' % (rid, core, s, 1 if s == status else 0))
        lines += ['# HELP analytics_anomaly_transitions_total State transitions of each anomaly rule.',
                 '# TYPE analytics_anomaly_transitions_total counter']
        for (rid, core, frm, to), n in sorted(_anomaly_transitions_total.items()):
            lines.append('analytics_anomaly_transitions_total{rule_id="%s",core="%s",from_status="%s",to_status="%s"} %d' % (rid, core, frm, to, n))
        lines += ['# HELP analytics_anomaly_unknown_total Evaluations that resulted in status=unknown, by reason.',
                 '# TYPE analytics_anomaly_unknown_total counter']
        for (rid, core, reason), n in sorted(_anomaly_unknown_total.items()):
            lines.append('analytics_anomaly_unknown_total{rule_id="%s",core="%s",reason="%s"} %d' % (rid, core, reason, n))
        lines += ['# HELP analytics_anomaly_cooldown_suppressed_total Notifications suppressed by an active cooldown (state itself is never suppressed).',
                 '# TYPE analytics_anomaly_cooldown_suppressed_total counter']
        for (rid, core), n in sorted(_anomaly_cooldown_suppressed_total.items()):
            lines.append('analytics_anomaly_cooldown_suppressed_total{rule_id="%s",core="%s"} %d' % (rid, core, n))
        lines += ['# HELP analytics_anomaly_config_info Currently loaded anomaly-rules config version (always 1).',
                 '# TYPE analytics_anomaly_config_info gauge']
        for version, v in sorted(_anomaly_config_info.items()):
            lines.append('analytics_anomaly_config_info{config_version="%s"} %d' % (version, v))
        lines += ['# HELP incident_store_operations_total Operations on the persistent incident store, by operation and outcome.',
                  '# TYPE incident_store_operations_total counter']
        for (op, outcome), n in sorted(_incident_store_operations_total.items()):
            lines.append('incident_store_operations_total{operation="%s",outcome="%s"} %d' % (op, outcome, n))
        lines += ['# HELP incident_store_errors_total Failed operations on the persistent incident store (never a network fault).',
                  '# TYPE incident_store_errors_total counter']
        for (op,), n in sorted(_incident_store_errors_total.items()):
            lines.append('incident_store_errors_total{operation="%s"} %d' % (op, n))
        lines += ['# HELP incident_state_transitions_total Lifecycle transitions of persisted incident occurrences.',
                  '# TYPE incident_state_transitions_total counter']
        for (frm, to), n in sorted(_incident_state_transitions_total.items()):
            lines.append('incident_state_transitions_total{from_state="%s",to_state="%s"} %d' % (frm, to, n))
        lines += ['# HELP operational_guidance_requests_total Operational guidance requests, by kind and outcome.',
                  '# TYPE operational_guidance_requests_total counter']
        for (kind, outcome), n in sorted(_guidance_requests_total.items()):
            lines.append('operational_guidance_requests_total{kind="%s",outcome="%s"} %d' % (kind, outcome, n))
        lines += ['# HELP operational_guidance_results_total Guidance answers by result (actions, checks only, no applicable playbook).',
                  '# TYPE operational_guidance_results_total counter']
        for (result,), n in sorted(_guidance_results_total.items()):
            lines.append('operational_guidance_results_total{result="%s"} %d' % (result, n))
        lines += ['# HELP incident_events_total Incident lifecycle events written to the event journal, by type.',
                  '# TYPE incident_events_total counter']
        for (event_type,), n in sorted(_incident_events_total.items()):
            lines.append('incident_events_total{event_type="%s"} %d' % (event_type, n))
        if _incident_events_latest_sequence[0] is not None:
            lines += ['# HELP incident_events_latest_sequence Highest sequence number assigned by the event journal.',
                      '# TYPE incident_events_latest_sequence gauge',
                      'incident_events_latest_sequence %d' % _incident_events_latest_sequence[0]]
        lines += ['# HELP incident_evaluations_total Background lifecycle evaluations, by core and outcome.',
                  '# TYPE incident_evaluations_total counter']
        for (core, outcome), n in sorted(_incident_evaluations_total.items()):
            lines.append('incident_evaluations_total{core="%s",outcome="%s"} %d' % (core, outcome, n))
        lines += ['# HELP incident_evaluation_cycles_total Background evaluation cycles (both cores), by outcome.',
                  '# TYPE incident_evaluation_cycles_total counter']
        for (outcome,), n in sorted(_incident_evaluation_cycles_total.items()):
            lines.append('incident_evaluation_cycles_total{outcome="%s"} %d' % (outcome, n))
        lines += ['# HELP incident_evaluation_cycle_duration_seconds Duration of completed background evaluation cycles.',
                  '# TYPE incident_evaluation_cycle_duration_seconds summary',
                  'incident_evaluation_cycle_duration_seconds_sum %.6f' % _incident_evaluation_cycle_seconds[0],
                  'incident_evaluation_cycle_duration_seconds_count %d' % _incident_evaluation_cycle_seconds[1]]
        if _incident_evaluation_last_success[0] is not None:
            lines += ['# HELP incident_evaluation_last_success_timestamp_seconds Unix time of the last successful evaluation cycle.',
                      '# TYPE incident_evaluation_last_success_timestamp_seconds gauge',
                      'incident_evaluation_last_success_timestamp_seconds %.3f' % _incident_evaluation_last_success[0]]
    return '\n'.join(lines) + '\n'


def reset():
    """Test-only: clears every counter."""
    with _lock:
        _requests_total.clear()
        _backend_calls_total.clear()
        _cache_events_total.clear()
        _nwdaf_queries_total.clear()
        _nwdaf_query_errors_total.clear()
        _nwdaf_cache_hits_total.clear()
        _nwdaf_cache_misses_total.clear()
        _nwdaf_partial_responses_total.clear()
        _nwdaf_source_available.clear()
        _anomaly_evaluations_total.clear()
        _anomaly_state.clear()
        _anomaly_transitions_total.clear()
        _anomaly_unknown_total.clear()
        _anomaly_cooldown_suppressed_total.clear()
        _anomaly_config_info.clear()
        _incident_store_operations_total.clear()
        _incident_store_errors_total.clear()
        _incident_state_transitions_total.clear()
        _guidance_requests_total.clear()
        _guidance_results_total.clear()
        _incident_events_total.clear()
        _incident_events_latest_sequence[0] = None
        _incident_evaluations_total.clear()
        _incident_evaluation_cycles_total.clear()
        _incident_evaluation_cycle_seconds[:] = [0.0, 0]
        _incident_evaluation_last_success[0] = None
