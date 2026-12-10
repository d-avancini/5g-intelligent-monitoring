"""llm-agent configuration (services/README.md). Read from the environment in one place.

The provider API key comes only from `LLM_API_KEY` (injected from a Kubernetes Secret via secretKeyRef) or
from the file named by `LLM_API_KEY_FILE`; it is never logged, never put in a prompt and never returned.
The only upstream for data is `MCP_SERVER_URL`: there is no setting for the semantic layer, Prometheus, Loki,
Tempo or Kubernetes, and none may be added. The agent never calls the steering controller
directly: steering goes through mcp-server like every other tool (steering/README.md).
"""
import os
from urllib.parse import urlsplit

import response_policy

VERSION = '1.9.7'
PROVIDERS = ('openai-compatible', 'anthropic')
REASONING_EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')


class ConfigError(ValueError):
    pass


def _read_file(path):
    if not path:
        return None
    try:
        with open(path, encoding='utf-8') as fh:
            return fh.read().strip() or None
    except FileNotFoundError:
        return None


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        g = lambda n, d='', cast=str: cast(env.get(n, d))  # noqa: E731

        self.mcp_server_url = g('MCP_SERVER_URL').rstrip('/')
        parts = urlsplit(self.mcp_server_url)
        if parts.scheme not in ('http', 'https') or not parts.netloc or parts.path != '/mcp':
            raise ConfigError('MCP_SERVER_URL must be an http(s) URL ending in /mcp')
        self.mcp_token = _read_file(g('MCP_AUTH_TOKEN_FILE'))
        self.mcp_timeout_seconds = g('MCP_TIMEOUT_SECONDS', '60', float)

        self.provider = g('LLM_PROVIDER').strip().lower() or None
        self.model = g('LLM_MODEL').strip() or None
        self.base_url = g('LLM_BASE_URL').strip() or None
        self.api_key = (g('LLM_API_KEY').strip() or None) or _read_file(g('LLM_API_KEY_FILE'))
        self.timeout_seconds = g('LLM_TIMEOUT_SECONDS', '60', float)
        self.max_tool_steps = g('LLM_MAX_TOOL_STEPS', '6', int)
        self.max_output_tokens = g('LLM_MAX_OUTPUT_TOKENS', '1500', int)
        self.max_tokens_param = g('LLM_MAX_TOKENS_PARAM', 'max_tokens')
        temp = g('LLM_TEMPERATURE', '0').strip()
        self.temperature = float(temp) if temp else None
        # OpenAI Chat Completions only: some models (e.g. gpt-6-luna) accept tool calls there only with
        # reasoning_effort="none" (services/README.md). Empty = parameter not sent.
        self.reasoning_effort = g('LLM_REASONING_EFFORT').strip().lower() or None
        if self.reasoning_effort is not None and self.reasoning_effort not in REASONING_EFFORTS:
            raise ConfigError('LLM_REASONING_EFFORT must be one of %s' % (REASONING_EFFORTS,))
        if self.provider is not None and self.provider not in PROVIDERS:
            raise ConfigError('LLM_PROVIDER must be one of %s' % (PROVIDERS,))
        if self.max_tokens_param not in ('max_tokens', 'max_completion_tokens'):
            raise ConfigError('LLM_MAX_TOKENS_PARAM must be max_tokens or max_completion_tokens')
        if not 1 <= self.max_tool_steps <= 12:
            raise ConfigError('LLM_MAX_TOOL_STEPS must be between 1 and 12')

        self.total_timeout_seconds = g('AGENT_TOTAL_TIMEOUT_SECONDS', '150', float)
        self.max_tool_result_chars = g('AGENT_MAX_TOOL_RESULT_CHARS', '14000', int)
        self.max_evidence_items = g('AGENT_MAX_EVIDENCE_ITEMS', '12', int)
        self.max_question_chars = g('AGENT_MAX_QUESTION_CHARS', '2000', int)
        self.host = g('AGENT_HOST', '0.0.0.0')
        self.port = g('AGENT_PORT', '8080', int)
        self.metrics_port = g('METRICS_PORT', '0', int)   # 0 = only /metrics on the main port
        self.log_level = g('LOG_LEVEL', 'INFO').upper()
        # services/README.md, "Response policy": ConfigMap llm-agent-response-policy, mounted read-only
        self.response_policy_path = g('AGENT_RESPONSE_POLICY_PATH').strip() or response_policy.DEFAULT_PATH

        # MCP subscription and automatic event analyses (services/README.md). Off unless enabled; the analyses
        # live in SQLite on the agent's own PVC (EVENT_ANALYSES_DB_PATH).
        self.subscription_enabled = g('SUBSCRIPTION_ENABLED', 'false').strip().lower() in ('1', 'true', 'yes')
        self.event_analyses_db_path = g('EVENT_ANALYSES_DB_PATH').strip()
        self.event_analyses_retention_days = g('EVENT_ANALYSES_RETENTION_DAYS', '30', int)
        self.subscription_max_concurrency = g('SUBSCRIPTION_MAX_CONCURRENCY', '1', int)
        self.subscription_queue_size = g('SUBSCRIPTION_QUEUE_SIZE', '100', int)
        self.subscription_analysis_timeout_seconds = g('SUBSCRIPTION_ANALYSIS_TIMEOUT_SECONDS', '180', float)
        self.subscription_max_retries = g('SUBSCRIPTION_MAX_RETRIES', '2', int)
        self.subscription_retry_backoff_seconds = g('SUBSCRIPTION_RETRY_BACKOFF_SECONDS', '15', float)
        self.subscription_retry_backoff_max_seconds = g('SUBSCRIPTION_RETRY_BACKOFF_MAX_SECONDS', '300', float)
        self.subscription_reconnect_min_seconds = g('SUBSCRIPTION_RECONNECT_MIN_SECONDS', '1', float)
        self.subscription_reconnect_max_seconds = g('SUBSCRIPTION_RECONNECT_MAX_SECONDS', '60', float)
        self.subscription_max_event_age_seconds = g('SUBSCRIPTION_MAX_EVENT_AGE_SECONDS', '0', float)   # 0 = no limit
        if self.subscription_enabled and not self.event_analyses_db_path:
            raise ConfigError('SUBSCRIPTION_ENABLED requires EVENT_ANALYSES_DB_PATH')
        if not 1 <= self.subscription_max_concurrency <= 4:
            raise ConfigError('SUBSCRIPTION_MAX_CONCURRENCY must be between 1 and 4')
        if not 1 <= self.subscription_queue_size <= 1000:
            raise ConfigError('SUBSCRIPTION_QUEUE_SIZE must be between 1 and 1000')
        if not 0 <= self.subscription_max_retries <= 5:
            raise ConfigError('SUBSCRIPTION_MAX_RETRIES must be between 0 and 5')
        if not 0 < self.subscription_reconnect_min_seconds <= self.subscription_reconnect_max_seconds <= 600:
            raise ConfigError('SUBSCRIPTION_RECONNECT_MIN_SECONDS/MAX_SECONDS must satisfy 0 < min <= max <= 600')
        if self.subscription_max_event_age_seconds < 0:
            raise ConfigError('SUBSCRIPTION_MAX_EVENT_AGE_SECONDS must be >= 0')

        # Traffic steering on slice 1 (steering/README.md): the rendered profile turns it on. A user's question recognised
        # as a steering request is offered the MCP steering tools; the agent's code validates the arguments of a start/stop
        # against the user's text (steering_command.py) and adds the authorisation of the request (grant.py, key from the
        # Secret steering-chat-grant), which the model never sees. Every other question keeps the read-only toolset.
        self.steering_enabled = g('STEERING_TOOLS_ENABLED', '0').strip() == '1'
        self.steering_grant_key_file = g('STEERING_GRANT_KEY_FILE', '/app/grant/hmac-key')
        self.steering_grant_ttl_seconds = g('STEERING_GRANT_TTL_SECONDS', '120', float)
        # after a start, how long the agent follows the control (get_steering_control) so that the answer reports the
        # initial per-UE result; the control itself runs server-side regardless
        self.steering_initial_wait_seconds = g('STEERING_INITIAL_WAIT_SECONDS', '60', float)
        if not 10 <= self.steering_grant_ttl_seconds <= 300:
            raise ConfigError('STEERING_GRANT_TTL_SECONDS must be between 10 and 300 (the controller refuses older authorisations)')
        if not 0 <= self.steering_initial_wait_seconds <= 90:
            raise ConfigError('STEERING_INITIAL_WAIT_SECONDS must be between 0 and 90')

    @property
    def model_configured(self):
        """A provider is usable only with an explicit provider, model and key. Nothing is defaulted or invented."""
        return bool(self.provider and self.model and self.api_key)

    def public(self):
        """Configuration safe to expose on /ready and in logs: never the key or the MCP token."""
        return {'provider': self.provider, 'model': self.model, 'base_url_configured': bool(self.base_url),
                'reasoning_effort': self.reasoning_effort,
                'api_key_configured': bool(self.api_key), 'model_configured': self.model_configured,
                'mcp_auth': bool(self.mcp_token), 'max_tool_steps': self.max_tool_steps}
