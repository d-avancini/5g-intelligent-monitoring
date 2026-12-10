"""All configuration read from the environment, in one place, with documented defaults and rationale.
Nothing here is a secret; the ConfigMap that feeds these variables carries none either.
"""
import os


def _float(name, default):
    return float(os.environ.get(name, default))


def _int(name, default):
    return int(os.environ.get(name, default))


class Config:
    def __init__(self, env=None):
        env = env if env is not None else os.environ
        g = lambda n, d, cast=str: cast(env.get(n, d))  # noqa: E731

        self.prometheus_url = g('PROMETHEUS_URL', '')
        self.loki_url = g('LOKI_URL', '')
        self.tempo_url = g('TEMPO_URL', '')
        self.core_label = g('CORE_LABEL', 'free5gc')
        self.core_namespace = g('CORE_NAMESPACE', 'free5gc')
        self.oai_core_namespace = g('OAI_CORE_NAMESPACE', 'oai5gc')
        self.tempo_max_concurrency = g('TEMPO_MAX_CONCURRENCY', '4', int)

        # per-backend timeouts and result caps, each independently configurable so a slow
        # backend never stalls the other two (separate timeouts per backend).
        self.prometheus_timeout_seconds = g('PROMETHEUS_TIMEOUT_SECONDS', '8', float)
        self.loki_timeout_seconds = g('LOKI_TIMEOUT_SECONDS', '8', float)
        self.tempo_timeout_seconds = g('TEMPO_TIMEOUT_SECONDS', '10', float)
        self.prometheus_max_points = g('PROMETHEUS_MAX_POINTS', '2000', int)
        self.loki_max_entries = g('LOKI_MAX_ENTRIES', '500', int)

        # window and result limits shared by every /v1 endpoint.
        self.default_window = g('DEFAULT_WINDOW', '5m')
        self.max_window_seconds = g('MAX_WINDOW', str(7 * 86400), int)   # 7d, same ceiling analyzers.py already used
        self.max_results = g('MAX_RESULTS', '200', int)
        self.cache_ttl_seconds = g('CACHE_TTL_SECONDS', '5', float)

        # Metrics-analyzer thresholds: declared and documented,
        # never silently baked into a formula. Restart threshold of 1 reflects that these are long-running
        # NFs in a lab with no rolling-update traffic: any restart inside the window is worth surfacing as
        # degraded, not just a "many restarts" spike. The 10% SBI error-rate threshold is a conservative,
        # documented starting point, not a statistically fitted baseline -- distinguishable from one because
        # it is a single round number, overridable here, and never derived from observed traffic.
        self.restart_degraded_threshold = g('METRICS_RESTART_DEGRADED_THRESHOLD', '1', int)
        self.sbi_error_rate_warning = g('METRICS_SBI_ERROR_RATE_WARNING', '0.05', float)
        self.sbi_error_rate_critical = g('METRICS_SBI_ERROR_RATE_CRITICAL', '0.20', float)
        self.sbi_latency_p95_warning_ms = g('METRICS_SBI_LATENCY_P95_WARNING_MS', '500', float)
        self.sbi_latency_p95_critical_ms = g('METRICS_SBI_LATENCY_P95_CRITICAL_MS', '2000', float)
        # A `timestamp(up{...})` older than this counts as stale even though the series is still present
        # (Prometheus keeps a series "up" for up to its 5m staleness window after the last real scrape).
        self.freshness_stale_after_seconds = g('METRICS_FRESHNESS_STALE_AFTER_SECONDS', '120', float)

        # Log-analyzer grouping: lines within this window with the same fingerprint fold into one
        # log_event instead of one row per line.
        self.log_group_window_seconds = g('LOG_GROUP_WINDOW_SECONDS', '300', float)

        # Correlation engine: a log/metric evidence counts as "contextual" support for an incident
        # only if it falls within this many seconds of the incident's own window.
        self.correlation_context_seconds = g('CORRELATION_CONTEXT_SECONDS', '120', float)

        # Persistent incident history (services/README.md): SQLite in the service's own PVC.
        # Empty INCIDENT_DB_PATH = no store (incidents computed per request only, as before). The lifecycle is
        # driven by evaluations with INCIDENT_EVALUATION_WINDOW (the background loop every
        # INCIDENT_EVALUATION_INTERVAL_SECONDS, 0 = off, and requests using that window); other windows only read.
        self.incident_db_path = g('INCIDENT_DB_PATH', '')
        self.incident_retention_days = g('INCIDENT_RETENTION_DAYS', '30', int)
        self.incident_evaluation_interval_seconds = g('INCIDENT_EVALUATION_INTERVAL_SECONDS', '0', float)
        self.incident_evaluation_window = g('INCIDENT_EVALUATION_WINDOW', '15m')
        self.incident_confirm_evaluations = g('INCIDENT_CONFIRM_EVALUATIONS', '2', int)
        self.incident_resolve_evaluations = g('INCIDENT_RESOLVE_EVALUATIONS', '2', int)
        self.incident_min_spacing_seconds = g('INCIDENT_MIN_SPACING_SECONDS', '20', float)
        # Background evaluation budget (services/README.md): a cycle (both cores) that takes longer
        # is reported as a timeout and the next cycle is skipped while it is still running (never two at once).
        self.incident_evaluation_timeout_seconds = g('INCIDENT_EVALUATION_TIMEOUT_SECONDS', '45', float)
        # Event journal (incident.opened / incident.resolved) retention, independent from the incidents' one.
        self.incident_event_retention_days = g('INCIDENT_EVENT_RETENTION_DAYS', '30', int)
        # Operational playbooks: mounted read-only from their own ConfigMap; empty = the copy in the image.
        self.playbooks_path = g('PLAYBOOKS_PATH', '')
