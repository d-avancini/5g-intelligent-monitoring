"""All mcp-server configuration, read from the environment in one place (services/README.md).

Nothing here is a secret except the optional bearer token, which is only ever read from a mounted file
(`MCP_AUTH_TOKEN_FILE`, a Kubernetes Secret volume) and never logged. The upstreams this service may call are
`ANALYTICS_SERVICE_URL` (read-only tools) and, only when set, `STEERING_CONTROLLER_URL` (steering tools,
steering/README.md): there is deliberately no setting for Prometheus, Loki, Tempo, MongoDB, the NEF or
the Kubernetes API, and none may be added.
"""
import os
from urllib.parse import urlsplit

VERSION = '1.5.1'


class ConfigError(ValueError):
    pass


def _read_token(path):
    if not path:
        return None
    try:
        with open(path, encoding='utf-8') as fh:
            token = fh.read().strip()
    except FileNotFoundError:
        return None
    if token and len(token) < 16:
        raise ConfigError('the bearer token in MCP_AUTH_TOKEN_FILE is shorter than 16 characters')
    return token or None


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        g = lambda n, d, cast=str: cast(env.get(n, d))  # noqa: E731

        self.analytics_service_url = g('ANALYTICS_SERVICE_URL', '').rstrip('/')
        parts = urlsplit(self.analytics_service_url)
        if parts.scheme not in ('http', 'https') or not parts.netloc or parts.path not in ('', '/') or parts.query:
            raise ConfigError('ANALYTICS_SERVICE_URL must be an http(s) base URL without path or query')

        # Upstream call budget (per attempt / whole call), retries only for transient failures.
        self.connect_timeout_seconds = g('ANALYTICS_CONNECT_TIMEOUT_SECONDS', '2', float)
        self.request_timeout_seconds = g('ANALYTICS_REQUEST_TIMEOUT_SECONDS', '25', float)
        self.total_timeout_seconds = g('ANALYTICS_TOTAL_TIMEOUT_SECONDS', '45', float)
        self.max_retries = g('ANALYTICS_MAX_RETRIES', '2', int)
        self.retry_backoff_seconds = g('ANALYTICS_RETRY_BACKOFF_SECONDS', '0.2', float)
        self.retry_backoff_max_seconds = g('ANALYTICS_RETRY_BACKOFF_MAX_SECONDS', '1.0', float)
        self.max_response_bytes = g('ANALYTICS_MAX_RESPONSE_BYTES', str(2 * 1024 * 1024), int)
        self.breaker_failure_threshold = g('ANALYTICS_BREAKER_FAILURE_THRESHOLD', '3', int)
        self.breaker_reset_seconds = g('ANALYTICS_BREAKER_RESET_SECONDS', '15', float)

        # Tool limits shared by every list-returning tool.
        self.default_limit = g('MCP_DEFAULT_LIMIT', '20', int)
        self.max_limit = g('MCP_MAX_LIMIT', '100', int)
        self.max_example_chars = g('MCP_MAX_LOG_EXAMPLE_CHARS', '300', int)
        self.max_trace_calls = g('MCP_MAX_TRACE_CALLS', '50', int)

        # HTTP surface.
        self.host = g('MCP_HOST', '0.0.0.0')
        self.port = g('MCP_PORT', '8080', int)
        self.metrics_port = g('METRICS_PORT', '0', int)   # 0 = only /metrics on the main port
        self.max_request_body_bytes = g('MCP_MAX_REQUEST_BODY_BYTES', str(256 * 1024), int)
        self.allowed_hosts = [h.strip() for h in g('MCP_ALLOWED_HOSTS', 'mcp-server:*,mcp-server.observability:*,'
                                                   'mcp-server.observability.svc:*,mcp-server.observability.svc.cluster.local:*,'
                                                   '127.0.0.1:*,localhost:*').split(',') if h.strip()]
        self.auth_token = _read_token(g('MCP_AUTH_TOKEN_FILE', ''))

        # Traffic-steering tools (steering/README.md): registered ONLY when the steering controller is configured.
        # Empty URL (the default) = this server exposes exactly the read-only tools above, nothing else.
        self.steering_controller_url = g('STEERING_CONTROLLER_URL', '').rstrip('/')
        if self.steering_controller_url:
            sp = urlsplit(self.steering_controller_url)
            if sp.scheme not in ('http', 'https') or not sp.netloc or sp.path not in ('', '/') or sp.query:
                raise ConfigError('STEERING_CONTROLLER_URL must be an http(s) base URL without path or query')
        self.steering_controller_token_file = g('STEERING_CONTROLLER_TOKEN_FILE', '/app/steering-secrets/mcp-token')
        self.steering_request_timeout_seconds = g('STEERING_REQUEST_TIMEOUT_SECONDS', '20', float)
        self.log_level = g('LOG_LEVEL', 'INFO').upper()

        # Event journal resources and their subscription (services/README.md): the journal is read only
        # through analytics-service /v1/events; one small GET per interval, and only while a subscription is open.
        self.events_poll_seconds = g('MCP_EVENTS_POLL_SECONDS', '10', float)
        self.events_poll_max_backoff_seconds = g('MCP_EVENTS_POLL_MAX_BACKOFF_SECONDS', '60', float)
        self.max_subscriptions = g('MCP_MAX_SUBSCRIPTIONS', '16', int)
        self.events_page_limit = g('MCP_EVENTS_PAGE_LIMIT', '50', int)
        self.events_head_limit = g('MCP_EVENTS_HEAD_LIMIT', '20', int)

        if not 1 <= self.default_limit <= self.max_limit:
            raise ConfigError('MCP_DEFAULT_LIMIT must be between 1 and MCP_MAX_LIMIT')
        if self.max_retries < 0 or self.max_retries > 5:
            raise ConfigError('ANALYTICS_MAX_RETRIES must be between 0 and 5')
        if not 2 <= self.events_poll_seconds <= 300:
            raise ConfigError('MCP_EVENTS_POLL_SECONDS must be between 2 and 300 (no aggressive polling)')
        if not self.events_poll_seconds <= self.events_poll_max_backoff_seconds <= 900:
            raise ConfigError('MCP_EVENTS_POLL_MAX_BACKOFF_SECONDS must be between MCP_EVENTS_POLL_SECONDS and 900')
        if not 1 <= self.max_subscriptions <= 256:
            raise ConfigError('MCP_MAX_SUBSCRIPTIONS must be between 1 and 256')
        if not 1 <= self.events_page_limit <= 500 or not 1 <= self.events_head_limit <= 500:
            raise ConfigError('MCP_EVENTS_PAGE_LIMIT and MCP_EVENTS_HEAD_LIMIT must be between 1 and 500')

    @property
    def auth_enabled(self):
        return self.auth_token is not None
