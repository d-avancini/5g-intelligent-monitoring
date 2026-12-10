"""Typed errors of the read-only MCP Server.

Every failure a tool can report has a stable `category` (a bounded vocabulary, also the metric label) and
says whether retrying can help. A tool failure reaches the MCP client as `isError=true` whose text is
`Error executing tool <name>: {"error": {...}}` -- the JSON part is what clients parse. Messages never carry
upstream bodies, tokens or raw caller input.
"""
import json

from mcp.server.mcpserver.exceptions import ToolError

CATEGORIES = (
    'invalid_argument',        # value outside the allow-list / per-core NF mismatch
    'unknown_argument',        # an argument the tool's inputSchema does not declare
    'not_found',               # trace / incident id unknown to analytics-service
    'analytics_unavailable',   # connection refused, DNS, reset
    'analytics_timeout',       # per-attempt or total deadline exceeded
    'analytics_circuit_open',  # breaker open: call short-circuited without reaching the network
    'analytics_bad_response',  # non-JSON, wrong shape, unexpected HTTP status
    'analytics_response_too_large',
    'analytics_rejected',      # analytics-service answered 4xx (its own validation)
    'backend_unavailable',     # analytics-service answered, but the observability backend behind it did not
    'internal',
    # steering tools only (steering/README.md): the steering controller, never analytics-service
    'controller_unavailable',  # connection refused, DNS, reset, or the controller is not configured on this server
    'controller_timeout',
    'controller_rejected',     # the controller refused (not authorised, stale plan, preconditions, scope locked, ...)
    'controller_bad_response',
)

# Failures that mean "the semantic layer could not be read", as opposed to a caller mistake.
UNAVAILABLE_CATEGORIES = ('analytics_unavailable', 'analytics_timeout', 'analytics_circuit_open',
                          'analytics_bad_response', 'analytics_response_too_large')


class McpServerError(Exception):
    def __init__(self, category, message, retryable=False, http_status=None, unavailable_sources=None, read_only=True, code=None):
        if category not in CATEGORIES:
            raise ValueError('unknown error category %r' % (category,))
        super().__init__(message)
        self.category = category
        self.message = message
        self.retryable = retryable
        self.http_status = http_status
        self.unavailable_sources = list(unavailable_sources) if unavailable_sources else None
        self.read_only = read_only
        self.code = code

    def payload(self):
        err = {'category': self.category, 'message': self.message, 'retryable': self.retryable}
        if self.http_status is not None:
            err['http_status'] = self.http_status
        if self.code is not None:
            err['code'] = self.code
        out = {'error': err, 'read_only': self.read_only}
        if self.unavailable_sources:
            out['unavailable_sources'] = self.unavailable_sources
        elif self.category in UNAVAILABLE_CATEGORIES:
            out['unavailable_sources'] = ['analytics-service']
        return out

    def to_tool_error(self):
        return ToolError(json.dumps(self.payload(), sort_keys=True))


def invalid_argument(message):
    return McpServerError('invalid_argument', message)
