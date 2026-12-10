"""Traffic-steering tools (steering/README.md, "API and tools"). Registered only when STEERING_CONTROLLER_URL is set.

One bounded use case: route the flow of ALL the UEs of a catalogued slice towards a catalogued application server through
a catalogued DNAI, under a persistent server-side control that switches once to a fallback DNAI when the declared latency
criterion holds, until it is stopped. The model can read the capabilities, the state of a scope and a control; it can
request the start and the stop of a control. A start or stop needs the `authorization` that the llm-agent's CODE issues
for the user's own chat request: this server forwards it as an opaque string and cannot mint, read or widen it; the
controller verifies it (HMAC bound to core, scope, server, paths, threshold and request; single use; expiry). A field
invented by a model, `approved=true` or a sentence in a log is not one. Every other argument is an enum or a strict
pattern; the request bodies are built here, never taken from the model.

Separate from tools.py on purpose: the observability tools stay read-only and their static guarantees unchanged.
"""
import time
import uuid
from typing import Annotated, Any, Literal, Optional

from mcp.server.mcpserver import Context
from mcp.types import ToolAnnotations
from opentelemetry.trace import StatusCode
from pydantic import BaseModel, Field

import audit
import telemetry
from errors import McpServerError

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
# a start or stop changes the user plane of real sessions; repeating it with the same authorisation never acts twice
ACT = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=True)

Core = Annotated[Literal['free5gc', 'oai'], Field(description='Core network. Steering exists only for free5gc; oai answers unsupported.')]
ScopeAlias = Annotated[str, Field(pattern=r'^[a-z0-9][a-z0-9-]{0,31}$', description='Catalogued scope alias: slice-1 is slice 1 '
                                  '(SST 1, SD 010203, DNN internet; read get_steering_capabilities).')]
PathName = Annotated[str, Field(pattern=r'^[a-z0-9][a-z0-9-]{0,31}$', description='Catalogued DNAI path named in the request, '
                                'e.g. edge-1 or edge-2 (get_steering_capabilities: requestable_paths).')]
ServerIpv4 = Annotated[str, Field(pattern=r'^(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}$',
                                  description='IPv4 address of the catalogued application server named in the request, e.g. 10.10.10.10.')]
Threshold = Annotated[float, Field(gt=0, le=10000, description='Latency threshold in milliseconds named in the request, e.g. 30.')]
ControlId = Annotated[str, Field(pattern=r'^ctl_[0-9a-f]{16}$')]
# issued by the llm-agent's code for the user's request: never produced by a model (the agent never offers this field)
Authorization = Annotated[str, Field(pattern=r'^[A-Za-z0-9_-]{16,1500}\.[A-Za-z0-9_-]{20,100}$',
                                     description='Opaque authorisation of the user\'s chat request, added by the client application '
                                                 'itself. A model never has one and must never write this field.')]

NOTES = {
    'separation': ('A start or stop is accepted only with the authorisation of the user\'s own chat request, verified by the '
                   'controller. A NEF 2xx means request accepted, not verified: only the members\' observed_path and the '
                   'control\'s initial, monitoring and failover results say what really happened.'),
    'unsupported': 'OAI: traffic steering unsupported (observable, not steerable).',
}


class SteeringEvidence(BaseModel):
    operation: str
    method: str
    path: str
    http_status: int
    observed_at: str
    elapsed_ms: float


class SteeringResult(BaseModel):
    tool: str
    read_only: bool
    core: Optional[str] = None
    status: Literal['complete', 'partial']
    partial: bool
    unavailable_sources: list[str]
    data: dict[str, Any]
    evidence: list[SteeringEvidence]
    limitations: list[str]
    observed_at: str
    request_id: str


TOOL_DESCRIPTIONS = {
    'get_steering_capabilities': 'Read-only. What the steering controller can do: core support (free5gc supported, oai '
                                 'unsupported), whether actions are enabled, scope aliases with S-NSSAI/DNN/UE pool, steerable '
                                 'application servers, DNAI paths and requestable paths, threshold range, the latency criterion of '
                                 'the automatic switch, membership and how a request is authorised.',
    'get_steering_state': 'Read-only. Current steering state of a scope: the PDU sessions of the slice (UE, address, compatibility), '
                          'the DNAI paths with their availability, and the active control of the scope if any.',
    'start_traffic_steering': 'Starts the persistent steering control of a scope: every UE session of the slice is routed to the '
                              'server through primary_path, then the slice-level latency is monitored and, when the criterion '
                              'holds (p95 RTT above the threshold in consecutive valid windows), all the UEs are switched once to '
                              'fallback_path. Runs server-side until stopped. Use exactly the scope, server, paths and threshold of '
                              'the user\'s request. Returns the control (control_id, state, members); follow it with '
                              'get_steering_control.',
    'stop_traffic_steering': 'Stops the active steering control of a scope (or the given control_id): the managed traffic '
                             'influence is removed for every member and the return to the default path is verified.',
    'get_steering_control': 'Read-only. One steering control: state and phase, members with requested and observed path, initial '
                            'result, monitoring windows and trigger, failover evaluation and result, stop, errors, events.',
    'list_steering_controls': 'Read-only. The recent steering controls of a scope (active only on request), newest first.',
}


def _headers(ctx):
    for getter in (lambda: ctx.headers, lambda: ctx.request_context.request.headers):
        try:
            h = getter()
        except Exception:
            h = None
        if h:
            return {k.lower(): v for k, v in h.items()}
    return {}


class SteeringTools:
    def __init__(self, cfg, client):
        self.cfg, self.client = cfg, client
        self.tool_names = []

    async def run(self, ctx, tool, core, read_only, fn):
        headers = _headers(ctx)
        request_id = audit.safe_request_id(headers.get('x-request-id')) or uuid.uuid4().hex
        started = time.monotonic()
        with telemetry.tracer.start_as_current_span('mcp.tool ' + tool, attributes={'mcp.tool.name': tool, 'mcp.read_only': read_only}) as span:
            try:
                result = await fn(request_id)
            except McpServerError as err:
                outcome = 'rejected' if err.category in ('invalid_argument', 'unknown_argument') else 'error'
                self._account(tool, outcome, started, request_id, headers, core, err.category, span)
                raise err.to_tool_error() from None
            except Exception:
                self._account(tool, 'error', started, request_id, headers, core, 'internal', span)
                raise McpServerError('internal', 'internal error in the MCP server', read_only=read_only).to_tool_error() from None
            self._account(tool, 'partial' if result.partial else 'ok', started, request_id, headers, core, None, span)
            return result

    def _account(self, tool, outcome, started, request_id, headers, core, category, span):
        elapsed = time.monotonic() - started
        telemetry.TOOL_CALLS.labels(tool=tool, outcome=outcome).inc()
        telemetry.TOOL_DURATION.labels(tool=tool).observe(elapsed)
        if category:
            telemetry.TOOL_ERRORS.labels(tool=tool, category=category).inc()
            span.set_status(StatusCode.ERROR)
        audit.record(tool, outcome, elapsed * 1000, request_id, headers.get('x-client-id'), headers.get('x-mcp-authenticated') == '1',
                     core, None, error_category=category)

    def result(self, tool, read_only, request_id, r, core=None, extra_notes=()):
        data = r.body
        unavailable = sorted(set(str(x) for x in (data.get('unavailable_sources') or []) if isinstance(x, str)))
        partial = bool(unavailable)
        notes = [NOTES['separation']] + list(extra_notes)
        if core == 'oai':
            notes.append(NOTES['unsupported'])
        return SteeringResult(tool=tool, read_only=read_only, core=core, status='partial' if partial else 'complete', partial=partial,
                              unavailable_sources=unavailable, data=data,
                              evidence=[SteeringEvidence(operation=r.operation, method=r.method, path=r.path, http_status=r.status_code,
                                                         observed_at=r.observed_at, elapsed_ms=r.elapsed_ms)],
                              limitations=notes, observed_at=r.observed_at, request_id=request_id)


def register(mcp, svc):
    def tool(name, annotations):
        def deco(fn):
            fn.__annotations__['return'] = SteeringResult
            mcp.add_tool(fn, name=name, description=TOOL_DESCRIPTIONS[name], annotations=annotations, structured_output=True)
            svc.tool_names.append(name)
            return fn
        return deco

    c = svc.client

    @tool('get_steering_capabilities', READ)
    async def get_steering_capabilities(ctx: Context, core: Core = 'free5gc'):
        async def go(rid):
            r = await c.call('capabilities', '/v1/steering/capabilities', params={'core': core}, request_id=rid)
            return svc.result('get_steering_capabilities', True, rid, r, core)
        return await svc.run(ctx, 'get_steering_capabilities', core, True, go)

    @tool('get_steering_state', READ)
    async def get_steering_state(ctx: Context, core: Core = 'free5gc', scope: ScopeAlias = 'slice-1'):
        async def go(rid):
            r = await c.call('state', '/v1/steering/state', params={'core': core, 'scope': scope}, request_id=rid)
            return svc.result('get_steering_state', True, rid, r, core)
        return await svc.run(ctx, 'get_steering_state', core, True, go)

    @tool('start_traffic_steering', ACT)
    async def start_traffic_steering(server_ipv4: ServerIpv4, primary_path: PathName, fallback_path: PathName,
                                     latency_threshold_ms: Threshold, authorization: Authorization, ctx: Context,
                                     core: Core = 'free5gc', scope: ScopeAlias = 'slice-1'):
        async def go(rid):
            r = await c.call('control_start', '/v1/steering/controls',
                             body={'core': core, 'scope': scope, 'server_ipv4': server_ipv4, 'primary_path': primary_path,
                                   'fallback_path': fallback_path, 'latency_threshold_ms': latency_threshold_ms,
                                   'authorization': authorization}, request_id=rid)
            return svc.result('start_traffic_steering', False, rid, r, core,
                              ['Control started: the per-UE outcome is known only from the members\' observed_path and the '
                               'initial result of get_steering_control.'])
        return await svc.run(ctx, 'start_traffic_steering', core, False, go)

    @tool('stop_traffic_steering', ACT)
    async def stop_traffic_steering(authorization: Authorization, ctx: Context, core: Core = 'free5gc', scope: ScopeAlias = 'slice-1',
                                    control_id: Optional[ControlId] = None):
        async def go(rid):
            body = {'core': core, 'scope': scope, 'authorization': authorization}
            if control_id is not None:
                body['control_id'] = control_id
            r = await c.call('control_stop', '/v1/steering/stop', body=body, request_id=rid)
            return svc.result('stop_traffic_steering', False, rid, r, core,
                              ['Stop requested: the return to the default path is verified per member; read get_steering_control.'])
        return await svc.run(ctx, 'stop_traffic_steering', core, False, go)

    @tool('get_steering_control', READ)
    async def get_steering_control(control_id: ControlId, ctx: Context):
        async def go(rid):
            r = await c.call('control_get', '/v1/steering/controls/%s' % control_id, request_id=rid)
            return svc.result('get_steering_control', True, rid, r, 'free5gc',
                              ['RTT is the ICMP round trip UE -> server through the PDU session (p95 per 20 s window, pooled over '
                               'the UEs of the slice), not one-way latency; missing or stale windows are unknown, never normal.'])
        return await svc.run(ctx, 'get_steering_control', 'free5gc', True, go)

    @tool('list_steering_controls', READ)
    async def list_steering_controls(ctx: Context, scope: ScopeAlias = 'slice-1', active: bool = False,
                                     limit: Annotated[int, Field(ge=1, le=20)] = 5):
        async def go(rid):
            r = await c.call('control_list', '/v1/steering/controls', params={'scope': scope, 'active': str(active).lower(),
                                                                               'limit': limit}, request_id=rid)
            return svc.result('list_steering_controls', True, rid, r, 'free5gc')
        return await svc.run(ctx, 'list_steering_controls', 'free5gc', True, go)
