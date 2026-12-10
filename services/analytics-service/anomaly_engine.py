"""Evaluates the declarative rules of anomaly_config.py against real KPI/procedure/NWDAF values and drives
their hysteresis/cooldown state (anomaly_state.py). Deliberately reuses metrics_analyzer.py's and
analyzers.py's existing, already-tested data-fetching instead of re-querying Prometheus/Tempo a second
time: this module discards a KPI's OLD warning/critical classification (computed from the flat, shared,
not-yet-calibrated Config thresholds) and re-evaluates the SAME real `value` against the new per-rule,
per-core, per-NF declarative threshold instead. metrics_analyzer.py/analyzers.py themselves are untouched.

    metrics/logs/traces/NWDAF -> normalisation (metrics_analyzer/analyzers/nwdaf_analyzer, unchanged)
        -> anomaly_engine (this module: match rule to real value, one of three domains below)
        -> anomaly_state (hysteresis/cooldown)
        -> anomaly_result_of (models.py)
        -> correlation (correlation.py, extended to consume these results)
"""
import time

import analyzers
import anomaly_config
import catalog
import metrics_analyzer
import models
import nwdaf_analyzer


def _now_iso():
    return models.utc_now()


def _prepare(rule):
    """Attach derived, non-schema fields once (cooldown in seconds) instead of re-parsing on every eval."""
    if '_cooldown_seconds' not in rule:
        rule['_cooldown_seconds'] = anomaly_config.duration_seconds(rule['cooldown'])
    return rule


class Engine:
    def __init__(self, ruleset, statestore):
        self.ruleset = ruleset
        self.states = statestore
        self._kpi_cache = {}       # (core, nf_or_None, window) -> [kpi, ...]
        self._proc_cache = {}      # (core, procedure, window) -> [proc, ...]

    # ---- metrics-domain rules (availability, restarts, SBI rate/error/latency, UPF) ------------------
    def _kpis_for(self, clients, core, nf, window):
        key = (core, nf, window)
        if key in self._kpi_cache:
            return self._kpi_cache[key]
        prom, cfg = clients.prom, clients.cfg
        if core == 'free5gc':
            kpis = metrics_analyzer.nf_kpis(prom, core, nf, window, cfg) if nf else metrics_analyzer.network_kpis(prom, core, window, cfg)
        else:
            kpis = metrics_analyzer.oai_nf_kpis(prom, nf, window, cfg) if nf else metrics_analyzer.oai_network_kpis(prom, window, cfg)
        self._kpi_cache[key] = kpis
        return kpis

    def _oai_freshness(self, prom, nf, window_s):
        """Independent freshness check for OAI availability rules (catalog.q_oai_nf_up_timestamp) --
        metrics_analyzer.oai_nf_status() has none, so this engine computes it itself
        rather than trusting kpi_of()'s default fresh=True for OAI KPIs."""
        ts = prom.scalar(catalog.q_oai_nf_up_timestamp(nf))
        if ts is None:
            return False
        return (time.time() - ts) <= window_s

    def _metrics_value(self, clients, rule):
        core, nf, signal, window = rule['core'], rule.get('network_function'), rule['signal'], rule['window']
        kpis = self._kpis_for(clients, core, nf, window)
        kpi = next((k for k in kpis if k['name'] == signal), None)
        if kpi is None:
            return None, False, None   # absent: e.g. SBI error-rate KPI skipped because rate==0 this window
        fresh = kpi.get('fresh', True)
        if core == 'oai' and signal == 'NF_AVAILABILITY' and nf:
            fresh = self._oai_freshness(clients.prom, nf, anomaly_config.duration_seconds(rule.get('freshness_limit') or window))
        sample_count = kpi.get('sample_count')   # not carried by kpi_of today; None means "not applicable" for this signal
        return kpi['value'], fresh, sample_count

    # ---- NWDAF-domain rules -------------------------------------------------------------------------
    def _nwdaf_value(self, clients, rule):
        analytic = nwdaf_analyzer.abnormal_behaviour(clients.prom, rule['core'], clients.cfg)
        return analytic.get('value'), analytic.get('fresh', False), None, analytic.get('calibrated_probability')

    # ---- procedure-domain rules (duration p95, failure count) --------------------------------------
    def _procedures_for(self, clients, core, procedure, window):
        key = (core, procedure, window)
        if key in self._proc_cache:
            return self._proc_cache[key]
        rule_map = {'AUTHENTICATION': ('authentication', None), 'PDU_SESSION_ESTABLISHMENT': ('pdu-session-establishment', None)}
        kind, _ = rule_map.get(procedure, (None, None))
        if kind is None:
            self._proc_cache[key] = []   # REGISTRATION: no trace-classification rule exists
            return []
        if kind == 'pdu-session-establishment':
            data = analyzers.pdu_session_establishment(clients.tempo, window, clients.cfg.max_results, clients.workers, core)
            procs = data.get('procedures', [])
        else:
            data = analyzers.procedure_summary(kind, clients.tempo, clients.prom, clients.loki, window, core,
                                               clients.namespaces[core], clients.cfg.max_results, clients.workers)
            procs = ((data.get('traces') or {}).get('procedures')) or []
        self._proc_cache[key] = procs
        return procs

    def _procedure_value(self, clients, rule):
        core, procedure, signal, window = rule['core'], rule['procedure'], rule['signal'], rule['window']
        procs = self._procedures_for(clients, core, procedure, window)
        if signal == 'PROCEDURE_FAILURE_COUNT':
            failures = [p for p in procs if p.get('status') == 'failure']
            # a genuinely empty trace search (procedure never attempted) is absence, not "0 failures observed"
            return (float(len(failures)) if procs else None), True, len(procs)
        if signal == 'PROCEDURE_DURATION_P95_MS':
            durations = sorted(p['duration_ms'] for p in procs if p.get('status') == 'success' and isinstance(p.get('duration_ms'), (int, float)))
            if not durations:
                return None, True, 0
            k = int(round(0.95 * (len(durations) - 1)))
            return float(durations[min(k, len(durations) - 1)]), True, len(durations)
        return None, False, None

    # ---- one rule ------------------------------------------------------------------------------------
    def evaluate_rule(self, clients, rule, now=None):
        """Returns (anomaly_result_of dict, meta). `meta` carries everything app.py needs to record the
        internal metrics at the call site (this module never imports internal_metrics itself,
        matching how nwdaf_analyzer.py/metrics_analyzer.py results are recorded from app.py, not inline)."""
        rule = _prepare(rule)
        calibrated = rule.get('calibration_status', 'static') != 'uncalibrated'
        calibrated_probability = None
        if rule['rule_kind'] == 'nwdaf':
            value, fresh, sample_count, calibrated_probability = self._nwdaf_value(clients, rule)
        elif rule.get('procedure'):
            value, fresh, sample_count = self._procedure_value(clients, rule)
        else:
            value, fresh, sample_count = self._metrics_value(clients, rule)
        state = self.states.get(rule['id'])
        previous_status = state.status
        result = state.evaluate(rule, value, fresh, sample_count, calibrated, now=now)
        anomaly = models.anomaly_result_of(
            rule_id=rule['id'], rule_version=self.ruleset.config_version, rule_kind=rule['rule_kind'],
            core=rule['core'], network_function=rule.get('network_function'), signal=rule['signal'],
            status=result['status'], observed_value=value, unit=rule['unit'],
            trigger_threshold=rule['trigger'].get('threshold'), recovery_threshold=rule['recovery'].get('threshold'),
            window=rule['window'], sample_count=sample_count, fresh=fresh, observed_at=_now_iso(),
            severity=rule['severity'], source=rule['source'],
            explanation=result['reason'], calibrated_probability=calibrated_probability,
        )
        cooldown_suppressed = (result['status'] == 'active' and previous_status != 'active' and not result['notify'])
        unknown_reason = result['reason'] if result['status'] == 'unknown' else None
        meta = {'rule_id': rule['id'], 'core': rule['core'], 'status': result['status'],
                'previous_status': previous_status, 'notify': result['notify'],
                'cooldown_suppressed': cooldown_suppressed, 'unknown_reason': unknown_reason}
        return anomaly, meta

    # ---- every rule of one core (optionally scoped) ---------------------------------------------------
    def evaluate_core(self, clients, core, network_function=None, rule_kind=None, severity=None, signal=None):
        self._kpi_cache = {}
        self._proc_cache = {}
        rules = self.ruleset.filtered(core=core, network_function=network_function, rule_kind=rule_kind,
                                       severity=severity, signal=signal)
        return [self.evaluate_rule(clients, rule) for rule in rules]
