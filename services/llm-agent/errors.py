"""Typed failures of the agent. Each maps to one HTTP status and one stable `category`; the message never
contains the question, a tool payload, a key or a token."""

HTTP_STATUS = {
    'invalid_request': 422,
    'forbidden_origin': 403,
    'model_not_configured': 503,
    'model_unavailable': 503,
    'model_auth_failed': 502,
    'model_rate_limited': 503,
    'model_quota_exceeded': 502,
    'model_not_found': 502,
    'model_request_rejected': 502,
    'model_bad_response': 502,
    'model_timeout': 504,
    'mcp_unavailable': 503,
    'policy_unavailable': 503,
    'mcp_protocol_error': 502,
    'output_language_violation': 502,
    'timeout': 504,
    'internal': 500,
}


class AgentError(Exception):
    def __init__(self, category, message, request_id=None):
        if category not in HTTP_STATUS:
            raise ValueError(category)
        super().__init__(message)
        self.category = category
        self.message = message
        self.request_id = request_id      # set when the failure belongs to a request already under way (kept in the response)

    @property
    def http_status(self):
        return HTTP_STATUS[self.category]
