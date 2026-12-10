"""llm-agent HTTP API (services/README.md, "API") and read-only web interface (services/README.md).

    GET  /              redirect to /ui
    GET  /ui            web interface (static HTML; CSS and JS under /ui/assets/, same origin, no CDN)
    GET  /health        liveness
    GET  /ready         readiness + non-secret configuration (provider/model configured or not, response policy
                        version/digest); 503 when the response policy is not loaded
    GET  /metrics       Prometheus
    POST /v1/query      {"question": str, "core"?: free5gc|oai|all, "window"?: "15m"}
    GET  /v1/event-analyses             automatic analyses of journal events (filters: core, network_function, severity,
                                        event_type, analysis_status, incident_id, limit) -- services/README.md
    GET  /v1/event-analyses/stream      SSE: initial cards, new records and state changes (id = change sequence,
                                        Last-Event-ID resumes), subscription status, heartbeat
    GET  /v1/event-analyses/{event_id}  one analysis (full record)
    GET  /v1/subscription/status        state of the MCP subscription (connected | reconnecting | disabled | error ...)
    GET  /v1/steering/controls          recent steering controls of slice 1 (?active=1: only the active one), read through
                                        mcp-server for the chat card after a reload (steering/README.md)
    GET  /v1/steering/controls/{id}     one steering control (members, initial result, monitoring, failover, events): the
                                        chat card follows it. Read-only: only a chat request starts or stops a control

Every outcome returns the same JSON shape (schemas.RESPONSE_KEYS). A provider or MCP failure is an explicit
error with `answer: null` -- never a made-up answer. Questions are independent: nothing is remembered.
Every response carries the security headers below (restrictive CSP, nosniff, no referrer, no framing); a
browser request to /v1/query from another origin is refused (Origin / Sec-Fetch-Site), clients without
those headers (curl, scripts) are unaffected.
"""
import contextlib
import json
import logging
import re
import sys
import time
import uuid
from pathlib import Path

import uvicorn
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from starlette.routing import Route

import event_store
import telemetry
from agent import Agent
from config import VERSION, Config
from errors import AgentError
from event_listener import ChangeNotifier, EventListener
from schemas import QueryRequest

log = logging.getLogger('llm-agent')
MAX_BODY_BYTES = 16 * 1024
UI_DIR = Path(__file__).resolve().parent / 'ui'
# Only these files are served, from bytes read once at start-up: no directory listing, no path from the URL.
UI_ASSETS = {'app.js': 'text/javascript; charset=utf-8', 'notifications.js': 'text/javascript; charset=utf-8',
             'steering.js': 'text/javascript; charset=utf-8',
             'app.css': 'text/css; charset=utf-8', 'favicon.svg': 'image/svg+xml'}
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; base-uri 'none'; "
       "form-action 'none'; frame-ancestors 'none'; object-src 'none'; require-trusted-types-for 'script'")
SECURITY_HEADERS = [
    (b'content-security-policy', CSP.encode()),
    (b'x-content-type-options', b'nosniff'),
    (b'referrer-policy', b'no-referrer'),
    (b'x-frame-options', b'DENY'),
    (b'cross-origin-opener-policy', b'same-origin'),
    (b'cross-origin-resource-policy', b'same-origin'),
    (b'permissions-policy', b'camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()'),
]


class SecurityHeaders:
    """Pure ASGI middleware: the security headers on every response (UI, API, health, metrics)."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message['type'] == 'http.response.start':
                names = {k.lower() for k, _ in message.get('headers', [])}
                message['headers'] = list(message.get('headers', [])) + [(k, v) for k, v in SECURITY_HEADERS if k not in names]
            await send(message)
        return await self.app(scope, receive, send_with_headers)


def _cross_origin(request):
    """A browser request coming from another origin (CSRF from a page the user visits): refused. Sec-Fetch-Site,
    set by the browser and not by page scripts, decides when present (with the no-referrer policy a same-origin
    POST carries `Origin: null`); otherwise the Origin header must be this origin. Requests without either
    header (curl, scripts, the validator) are not browser cross-site requests."""
    site = request.headers.get('sec-fetch-site')
    if site:
        return site not in ('same-origin', 'none')
    origin = request.headers.get('origin')
    return bool(origin) and origin != '%s://%s' % (request.url.scheme, request.headers.get('host', ''))


def load_ui(ui_dir=UI_DIR):
    files = {'index.html': (ui_dir / 'index.html').read_bytes()}
    for name in UI_ASSETS:
        files[name] = (ui_dir / name).read_bytes()
    return files


class _JsonFormatter(logging.Formatter):
    def format(self, record):
        return json.dumps({'ts': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(record.created)), 'level': record.levelname,
                           'logger': record.name, 'message': record.getMessage()})


def configure_logging(level):
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(_JsonFormatter())
    root = logging.getLogger()
    root.handlers = [h]
    root.setLevel(level)
    for noisy in ('httpx', 'httpx2', 'httpcore', 'httpcore2', 'mcp', 'openai', 'anthropic'):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# event-analyses API: closed vocabularies / strict formats for every filter (services/README.md)
_FILTER_RULES = {
    'core': lambda v: v in ('free5gc', 'oai'),
    'network_function': lambda v: bool(re.fullmatch(r'[a-z][a-z0-9-]{0,23}', v)),
    'severity': lambda v: v in ('info', 'warning', 'minor', 'major', 'error', 'critical'),
    'event_type': lambda v: v in event_store.EVENT_TYPES,
    'analysis_status': lambda v: v in event_store.STATUSES,
    'incident_id': lambda v: bool(re.fullmatch(r'[0-9a-f]{16}', v)),
}
_EVENT_ID = re.compile(r'evt_[0-9a-f]{16}')
_CONTROL_ID = re.compile(r'ctl_[0-9a-f]{16}')
SSE_HEARTBEAT_SECONDS = 15
SSE_SNAPSHOT = 100
CARD_FIELDS = ('event_id', 'sequence', 'event_type', 'incident_id', 'incident_type', 'occurrence', 'core', 'network_function', 'severity',
               'status', 'previous_status', 'event_observed_at', 'analysis_status', 'confidence', 'attempt_count', 'created_at',
               'started_at', 'completed_at', 'updated_at', 'error_category', 'trigger_source', 'automatic_execution', 'change_seq')


def card(rec):
    """The compact view the notification drawer needs (the full analysis is read on demand)."""
    out = {k: rec.get(k) for k in CARD_FIELDS}
    out['answer_preview'] = (rec.get('answer') or '')[:240] or None
    return out


def build(cfg=None, agent=None, store=None, listener=None):
    cfg = cfg or Config()
    agent = agent or Agent(cfg)
    ui = load_ui()
    if store is None and cfg.event_analyses_db_path:
        store = event_store.EventAnalysisStore(cfg.event_analyses_db_path, cfg.event_analyses_retention_days)
    if listener is None and store is not None:
        listener = EventListener(cfg, agent, store, agent.gateway)
    notifier = listener.notifier if listener is not None else ChangeNotifier()

    async def root(_: Request):
        return RedirectResponse('/ui', status_code=302)

    async def ui_page(_: Request):
        return Response(ui['index.html'], media_type='text/html; charset=utf-8', headers={'cache-control': 'no-cache'})

    async def ui_asset(request: Request):
        name = request.path_params['name']
        if name not in UI_ASSETS:
            return Response('not found', status_code=404, media_type='text/plain; charset=utf-8')
        return Response(ui[name], media_type=UI_ASSETS[name], headers={'cache-control': 'no-cache'})

    async def health(_: Request):
        return JSONResponse({'status': 'ok', 'version': VERSION})

    async def ready(_: Request):
        # not ready without the response policy (services/README.md, "Response policy"): the readiness probe takes the pod
        # out of the Service instead of answering without it. Version, digest and outcome only, never the text.
        rp = agent.response_policy
        # read_only: false only with the steering mode, whose one bounded action is a chat request (steering/README.md)
        body = {'status': 'ready' if rp.ok else 'not_ready', 'version': VERSION, 'read_only': not cfg.steering_enabled,
                'steering': cfg.steering_enabled, **cfg.public(),
                'response_policy': rp.public()}
        return JSONResponse(body, status_code=200 if rp.ok else 503)

    async def metrics(_: Request):
        return Response(telemetry.render(), media_type=telemetry.CONTENT_TYPE_LATEST)

    async def query(request: Request):
        if _cross_origin(request):
            return _error(agent, AgentError('forbidden_origin', 'cross-origin browser requests are not accepted'))
        body = await request.body()
        if len(body) > MAX_BODY_BYTES:
            return _error(agent, AgentError('invalid_request', 'request body too large'))
        try:
            req = QueryRequest.model_validate_json(body or b'{}')
        except ValidationError as exc:
            fields = sorted({'.'.join(str(p) for p in e['loc']) or 'body' for e in exc.errors()})
            return _error(agent, AgentError('invalid_request', 'invalid request fields: %s' % ', '.join(fields)))
        try:
            resp = await agent.answer(req.question, req.core, req.window)
        except AgentError as err:
            return _error(agent, err, req.question)
        except Exception:
            log.exception('unexpected failure while answering')
            return _error(agent, AgentError('internal', 'internal error'), req.question)
        log.info(json.dumps({'event': 'query', 'request_id': resp['request_id'], 'status': resp['status'],
                             'confidence': resp['confidence'], 'tools': [t['name'] for t in resp['tools_used']],
                             'core': (resp.get('scope') or {}).get('core'), 'window': (resp.get('scope') or {}).get('window')}))
        telemetry.HTTP_RESPONSES.labels(code_class='2xx').inc()
        return JSONResponse(resp, headers={'cache-control': 'no-store'})

    def _store_error(exc=None):
        if store is None:
            return JSONResponse({'error': {'category': 'event_analyses_disabled', 'message': 'EVENT_ANALYSES_DB_PATH not set'}},
                                status_code=503, headers={'cache-control': 'no-store'})
        return JSONResponse({'error': {'category': 'event_analyses_unavailable', 'message': str(exc)[:200]}}, status_code=503,
                            headers={'cache-control': 'no-store'})

    def _invalid(name, message):
        return JSONResponse({'error': {'category': 'invalid_request', 'field': name, 'message': message}}, status_code=422,
                            headers={'cache-control': 'no-store'})

    async def analyses(request: Request):
        q = request.query_params
        unknown = sorted(set(q) - set(_FILTER_RULES) - {'limit'})
        if unknown:
            return _invalid(unknown[0], 'unknown query parameter')
        filters = {}
        for name, rule in _FILTER_RULES.items():
            v = q.get(name)
            if v is not None:
                if not rule(v):
                    return _invalid(name, 'value outside the allowed vocabulary')
                filters[name] = v
        raw = q.get('limit', '50')
        if not raw.isdigit() or not 1 <= int(raw) <= 200:
            return _invalid('limit', 'limit must be an integer between 1 and 200')
        if store is None:
            return _store_error()
        try:
            items = store.list(filters, int(raw))
        except event_store.StoreUnavailable as exc:
            return _store_error(exc)
        return JSONResponse({'count': len(items), 'filters': filters, 'limit': int(raw), 'analyses': items, 'read_only': True,
                             'automatic_execution': False}, headers={'cache-control': 'no-store'})

    async def analysis(request: Request):
        event_id = request.path_params['event_id']
        if not _EVENT_ID.fullmatch(event_id):
            return _invalid('event_id', "event_id must be 'evt_' followed by 16 lowercase hex characters")
        if store is None:
            return _store_error()
        try:
            rec = store.get(event_id)
        except event_store.StoreUnavailable as exc:
            return _store_error(exc)
        if rec is None:
            return JSONResponse({'error': {'category': 'not_found', 'message': 'no automatic analysis for this event'}}, status_code=404,
                                headers={'cache-control': 'no-store'})
        return JSONResponse(rec, headers={'cache-control': 'no-store'})

    def _status():
        if listener is None:
            return {'enabled': False, 'state': 'disabled', 'store': 'disabled' if store is None else 'available',
                    'automatic_execution': False, 'trigger_source': 'mcp_subscription'}
        return listener.public_status()

    async def subscription_status(_: Request):
        return JSONResponse(_status(), headers={'cache-control': 'no-store'})

    async def stream(request: Request):
        if store is None:
            return _store_error()
        # Last-Event-ID header (automatic EventSource reconnection) or ?last_event_id= (a new EventSource created by the page
        # after the browser closed the previous one for good, e.g. on a network change: a constructor cannot set headers)
        raw = (request.headers.get('last-event-id') or request.query_params.get('last_event_id') or '').strip()
        last = int(raw) if raw.isdigit() and len(raw) < 16 else None

        def sse(event, data, ident=None):
            head = ('id: %d\n' % ident) if ident is not None else ''
            return '%sevent: %s\ndata: %s\n\n' % (head, event, json.dumps(data, separators=(',', ':'), sort_keys=True))

        async def gen():
            nonlocal last
            telemetry.SSE_CLIENTS.inc()
            try:
                yield 'retry: 3000\n\n'
                status = _status()
                yield sse('status', status)
                try:
                    if last is None:
                        rows, last = store.snapshot(SSE_SNAPSHOT)
                    else:
                        rows = store.changes_after(last)
                except event_store.StoreUnavailable:
                    rows = []
                    yield sse('error', {'category': 'event_analyses_unavailable'})
                for r in rows:
                    yield sse('analysis', card(r), r['change_seq'])
                    last = max(last or 0, r['change_seq'])
                last = last or 0
                yield sse('ready', {'change_seq': last})      # end of the initial cards: later frames are real changes
                beat = time.monotonic()
                while True:
                    await notifier.wait(timeout=2.0)
                    try:
                        for r in store.changes_after(last):
                            yield sse('analysis', card(r), r['change_seq'])
                            last = r['change_seq']
                    except event_store.StoreUnavailable:
                        pass
                    current = _status()
                    if current != status:
                        status = current
                        yield sse('status', status)
                    if time.monotonic() - beat >= SSE_HEARTBEAT_SECONDS:
                        beat = time.monotonic()
                        yield ': heartbeat\n\n'
            finally:
                telemetry.SSE_CLIENTS.dec()
        return StreamingResponse(gen(), media_type='text/event-stream',
                                 headers={'cache-control': 'no-store', 'x-accel-buffering': 'no'})

    async def steering_controls(request: Request):
        """Read-only view of the steering controls for the chat card (services/README.md): through mcp-server like every
        other read, never the controller directly. There is no start or stop here: only a chat request does that."""
        headers = {'cache-control': 'no-store'}
        if not cfg.steering_enabled:
            return JSONResponse({'error': {'code': 'steering_disabled', 'message': 'Traffic steering is not enabled.'}}, status_code=404,
                                headers=headers)
        if _cross_origin(request):
            return JSONResponse({'error': {'code': 'forbidden_origin', 'message': 'Cross-origin browser requests are not accepted.'}},
                                status_code=403, headers=headers)
        ident = request.path_params.get('control_id')
        if ident is not None:
            if not _CONTROL_ID.fullmatch(ident):
                return JSONResponse({'error': {'code': 'invalid_request', 'message': 'Malformed control identifier.'}}, status_code=422,
                                    headers=headers)
            tool, args = 'get_steering_control', {'control_id': ident}
        else:
            tool, args = 'list_steering_controls', {'scope': 'slice-1', 'active': request.query_params.get('active', '1') != '0', 'limit': 5}
        try:
            async with agent.gateway.session('ui-' + uuid.uuid4().hex[:16]) as mcp:
                outcome = await mcp.call_tool(tool, args)
        except AgentError as err:
            return JSONResponse({'error': {'code': err.category, 'message': err.message}}, status_code=503, headers=headers)
        except BaseExceptionGroup:
            return JSONResponse({'error': {'code': 'mcp_unavailable', 'message': 'mcp-server failed during the read.'}}, status_code=503,
                                headers=headers)
        if not outcome.ok:
            err = (outcome.error or {}).get('error') or {}
            code = err.get('code') or err.get('category') or 'unavailable'
            return JSONResponse({'error': {'code': code, 'message': str(err.get('message') or 'unavailable')[:300]}},
                                status_code=404 if code == 'not_found' else 502, headers=headers)
        sc = outcome.structured or {}
        return JSONResponse({'data': sc.get('data'), 'observed_at': sc.get('observed_at'), 'limitations': sc.get('limitations') or []},
                            headers=headers)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        if store is not None:
            try:
                store.open()
                store.purge()
            except event_store.StoreUnavailable as exc:
                log.error(json.dumps({'event': 'event_analyses_store_unavailable', 'detail': str(exc)[:200]}))
        if listener is not None:
            try:
                await listener.start()
            except event_store.StoreUnavailable as exc:
                listener.status['last_error_category'] = 'store_unavailable'
                listener._set_state('error')
                log.error(json.dumps({'event': 'subscription_not_started', 'detail': str(exc)[:200]}))
        try:
            yield
        finally:
            if listener is not None:
                await listener.stop()
            if store is not None:
                store.close()

    app = Starlette(routes=[Route('/', root, methods=['GET']), Route('/ui', ui_page, methods=['GET']),
                            Route('/ui/assets/{name}', ui_asset, methods=['GET']),
                            Route('/health', health, methods=['GET']), Route('/ready', ready, methods=['GET']),
                            Route('/metrics', metrics, methods=['GET']), Route('/v1/query', query, methods=['POST']),
                            Route('/v1/event-analyses', analyses, methods=['GET']),
                            Route('/v1/event-analyses/stream', stream, methods=['GET']),
                            Route('/v1/event-analyses/{event_id}', analysis, methods=['GET']),
                            Route('/v1/subscription/status', subscription_status, methods=['GET']),
                            Route('/v1/steering/controls', steering_controls, methods=['GET']),
                            Route('/v1/steering/controls/{control_id}', steering_controls, methods=['GET'])],
                    lifespan=lifespan)
    app.state.listener, app.state.store = listener, store
    return SecurityHeaders(app)


def _error(agent, err, question=''):
    telemetry.QUERIES.labels(outcome='error').inc()
    telemetry.QUERY_ERRORS.labels(category=err.category).inc()
    log.warning(json.dumps({'event': 'query_error', 'category': err.category, 'http_status': err.http_status, 'request_id': err.request_id}))
    telemetry.HTTP_RESPONSES.labels(code_class='%dxx' % (err.http_status // 100)).inc()
    return JSONResponse(agent.error_response(err, question), status_code=err.http_status, headers={'cache-control': 'no-store'})


def main():
    cfg = Config()
    configure_logging(cfg.log_level)
    telemetry.configure_tracing('llm-agent', VERSION)
    if cfg.metrics_port:
        # Dedicated scrape port: the NetworkPolicy lets Prometheus reach only this port, never POST /v1/query.
        from prometheus_client import start_http_server
        start_http_server(cfg.metrics_port, addr=cfg.host, registry=telemetry.REGISTRY)
    log.info(json.dumps({'event': 'start', 'version': VERSION, **cfg.public()}))
    # the SSE stream of the drawer never ends on its own: bound the graceful shutdown (browsers reconnect with Last-Event-ID)
    uvicorn.run(build(cfg), host=cfg.host, port=cfg.port, log_level='warning', access_log=False, server_header=False,
                timeout_graceful_shutdown=5)


if __name__ == '__main__':
    main()
