"""MCP client side of the agent: Streamable HTTP to mcp-server only (services/README.md).

One stateless MCP connection per question (no session reuse, no memory between questions). Only tools that
are BOTH in the agent's allow-list AND declared by the server are offered to the model; a tool the server does not
declare is never callable, and a server-declared tool outside the allow-list is ignored. Outside steering mode the
allow-list is read-only.
"""
import json
import logging
import time
from contextlib import asynccontextmanager

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import Implementation

from config import VERSION
from errors import AgentError

log = logging.getLogger('llm-agent')

ALLOWED_TOOLS = ('get_capabilities', 'get_network_summary', 'get_network_functions', 'get_nf_health', 'get_kpis',
                 'get_log_events', 'get_procedures', 'get_trace', 'get_nwdaf_analytics', 'get_anomalies', 'get_incidents',
                 'get_incident_evidence', 'get_anomaly_rules', 'get_baselines', 'get_operational_guidance')
# Traffic-steering tools (steering/README.md): offered ONLY in steering mode (STEERING_TOOLS_ENABLED=1 and a user's
# question recognised as a steering request), each with the exact annotations the MCP server must declare for it. The start
# and stop tools are offered only for a user's own request (never in an automatic event analysis) and WITHOUT their
# `authorization` argument: the agent's code adds it after validating the call (agent.py, steering_command.py, grant.py).
STEERING_READ_TOOLS = ('get_steering_capabilities', 'get_steering_state', 'get_steering_control', 'list_steering_controls')
STEERING_ACTION_TOOLS = ('start_traffic_steering', 'stop_traffic_steering')
STEERING_TOOLS = STEERING_READ_TOOLS + STEERING_ACTION_TOOLS
# the argument the agent's code fills in; never part of a schema offered to the model
AGENT_ONLY_ARGS = ('authorization',)
# without a core in scope only these are offered; get_operational_guidance then works only with an incident_id
# (agent.enforce_scope rejects a core argument the user did not give)
CORE_AGNOSTIC_TOOLS = ('get_capabilities', 'get_baselines', 'get_anomaly_rules', 'get_trace', 'get_incident_evidence',
                       'get_operational_guidance')


class ToolOutcome:
    def __init__(self, ok, structured=None, error=None, duration_ms=0.0):
        self.ok, self.structured, self.error, self.duration_ms = ok, structured, error, duration_ms

    @property
    def partial(self):
        return bool(self.ok and self.structured and self.structured.get('partial'))

    @property
    def unavailable_sources(self):
        if self.ok and self.structured:
            return list(self.structured.get('unavailable_sources') or [])
        return list((self.error or {}).get('unavailable_sources') or [])

    def for_model(self):
        if self.ok:
            return self.structured
        return {'error': (self.error or {}).get('error', {'category': 'unknown'}),
                'unavailable_sources': self.unavailable_sources, 'read_only': (self.error or {}).get('read_only', True)}


class McpSession:
    def __init__(self, client, read_timeout):
        self.client = client
        self.read_timeout = read_timeout

    async def list_tools(self, steering=False, allow_actions=True):
        """The read-only allow-list always; in steering mode also the steering read tools and, only when `allow_actions`
        (a user's own request, never an automatic event analysis), start/stop -- each only with its expected annotations."""
        declared = (await self.client.list_tools()).tools
        offered = []
        steering_ok = set(STEERING_READ_TOOLS + (STEERING_ACTION_TOOLS if allow_actions else ())) if steering else set()
        for t in declared:
            ann = t.annotations
            if t.name in steering_ok:
                if not _steering_annotations_ok(t.name, ann):
                    log.warning('ignoring steering tool with unexpected annotations: %s', t.name)
                    continue
                offered.append({'name': t.name, 'description': t.description or '', 'input_schema': _model_schema(t.input_schema)})
                continue
            if t.name not in ALLOWED_TOOLS:
                if t.name not in STEERING_TOOLS:
                    log.warning('ignoring MCP tool outside the read-only allow-list: %s', t.name)
                continue
            if ann is None or ann.read_only_hint is not True or ann.destructive_hint is not False:
                log.warning('ignoring MCP tool not annotated read-only: %s', t.name)
                continue
            offered.append({'name': t.name, 'description': t.description or '', 'input_schema': _clean_schema(t.input_schema)})
        return offered

    async def call_tool(self, name, arguments):
        started = time.monotonic()
        try:
            r = await self.client.call_tool(name, arguments, read_timeout_seconds=self.read_timeout)
        except Exception as exc:   # transport failure mid-question
            raise AgentError('mcp_unavailable', 'mcp-server failed during a tool call (%s)' % type(exc).__name__) from None
        elapsed = (time.monotonic() - started) * 1000
        if r.is_error:
            return ToolOutcome(False, error=_error_payload(r), duration_ms=elapsed)
        if not isinstance(r.structured_content, dict):
            return ToolOutcome(False, error={'error': {'category': 'mcp_protocol_error', 'message': 'no structured content'}},
                               duration_ms=elapsed)
        return ToolOutcome(True, structured=r.structured_content, duration_ms=elapsed)


def _steering_annotations_ok(name, ann):
    if ann is None:
        return False
    if name in STEERING_READ_TOOLS:
        return ann.read_only_hint is True and ann.destructive_hint is False
    return ann.read_only_hint is False and ann.destructive_hint is True and ann.idempotent_hint is True


def _model_schema(schema):
    """The schema offered to the model: without the arguments only the agent's code fills in."""
    out = _clean_schema(schema)
    if isinstance(out, dict) and isinstance(out.get('properties'), dict):
        out = dict(out, properties={k: v for k, v in out['properties'].items() if k not in AGENT_ONLY_ARGS})
        if isinstance(out.get('required'), list):
            out['required'] = [k for k in out['required'] if k not in AGENT_ONLY_ARGS]
    return out


def _error_payload(result):
    text = ''
    if result.content and hasattr(result.content[0], 'text'):
        text = result.content[0].text or ''
    if '{' in text:
        try:
            payload = json.loads(text[text.index('{'):])
            if isinstance(payload, dict) and 'error' in payload:
                return payload
        except ValueError:
            pass
    category = 'invalid_argument' if 'validation error' in text else ('unknown_tool' if text.startswith('Unknown tool') else 'tool_error')
    # The raw text can echo the rejected argument value; only a bounded, generic message is kept.
    return {'error': {'category': category, 'message': 'the MCP server rejected the call (%s)' % category}}


def _clean_schema(schema):
    """Input schema as offered to the model: pydantic titles removed (noise), everything else unchanged."""
    if isinstance(schema, dict):
        return {k: _clean_schema(v) for k, v in schema.items() if k != 'title'}
    if isinstance(schema, list):
        return [_clean_schema(v) for v in schema]
    return schema


class McpGateway:
    def __init__(self, cfg, transport=None):
        self.cfg = cfg
        self.transport = transport

    @asynccontextmanager
    async def session(self, request_id):
        headers = {'X-Client-Id': 'llm-agent', 'X-Request-ID': request_id}
        if self.cfg.mcp_token:
            headers['Authorization'] = 'Bearer ' + self.cfg.mcp_token
        hc = httpx2.AsyncClient(transport=self.transport, headers=headers, follow_redirects=False,
                                timeout=httpx2.Timeout(self.cfg.mcp_timeout_seconds, connect=3.0))
        entered = False
        try:
            async with hc:
                async with Client(streamable_http_client(self.cfg.mcp_server_url, http_client=hc),
                                  client_info=Implementation(name='llm-agent', version=VERSION),
                                  read_timeout_seconds=self.cfg.mcp_timeout_seconds) as client:
                    entered = True
                    yield McpSession(client, self.cfg.mcp_timeout_seconds)
        except AgentError:
            raise
        except Exception as exc:
            if entered:
                raise
            raise AgentError('mcp_unavailable', 'mcp-server is unreachable or not speaking MCP (%s)' % _root(exc)) from None


    @asynccontextmanager
    async def subscription(self, uri):
        """One long-lived MCP connection with an open `subscriptions/listen` stream on `uri` (services/README.md):
        yields (client, subscription) once the server acknowledged. The read timeout bounds silence on the stream (the
        server sends an SSE keepalive every 15 s); the caller re-connects with backoff when this context fails."""
        headers = {'X-Client-Id': 'llm-agent-subscription', 'X-Request-ID': 'subscription-%d' % int(time.time())}
        if self.cfg.mcp_token:
            headers['Authorization'] = 'Bearer ' + self.cfg.mcp_token
        hc = httpx2.AsyncClient(transport=self.transport, headers=headers, follow_redirects=False,
                                timeout=httpx2.Timeout(self.cfg.mcp_timeout_seconds, connect=3.0))
        async with hc:
            async with Client(streamable_http_client(self.cfg.mcp_server_url, http_client=hc),
                              client_info=Implementation(name='llm-agent', version=VERSION),
                              read_timeout_seconds=self.cfg.mcp_timeout_seconds) as client:
                async with client.listen(resource_subscriptions=[uri]) as sub:
                    yield client, sub


def _root(exc):
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return type(exc).__name__
