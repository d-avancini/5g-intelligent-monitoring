"""steering-controller: the AF of the lab's traffic steering (steering/README.md) -- the only component that calls the NEF.

A chat request ("For the UEs of slice 1, route traffic to application server 10.10.10.10 through DNAI edge-1. If the latency
exceeds 30 ms, evaluate switching to DNAI edge-2.") starts a persistent control (control.py): every UE session of the scope
steered to the primary DNAI, the slice-level latency criterion monitored, an automatic switch to the fallback DNAI when it
holds; a later chat request stops it and restores the default path.

HTTP surfaces:
  * agent surface  /v1/steering/*          Bearer = MCP token (only the MCP Server holds it). Reads: capabilities, state,
                                           controls. Writes (start, stop) ALSO need the chat authorisation of the user's
                                           request (grant.py), issued by the llm-agent's code and bound to the parameters;
  * NEF callback   POST /v1/callbacks/nef  the fixed endpoint given to the NEF as notificationDestination.

There is no field by which a caller could authorise anything ('approved=true', a token in a free-text field, ...). Inputs are
enums, catalog names, an IPv4 that must be a catalogued application, a bounded number or a strictly patterned identifier;
nothing becomes a URL, a DNAI string, a filter, a command, an interface or an object name.
"""
import hmac
import json
import logging
import re
import sys
import time
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

import catalog as catalog_mod
import grant as grant_mod
from clients import AnalyticsClient, AnalyticsUnavailable, NefClient, NefError, NefUnknown, ProbeClient
from config import VERSION, Config
from control import Engine, Refused, mask_supi
from store import SCHEMA_VERSION, Store

CONTROL_ID_RE = re.compile(r'^ctl_[0-9a-f]{16}$')
IPV4 = r'^(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}$'
GRANT_RE = r'^[A-Za-z0-9_-]{16,1500}\.[A-Za-z0-9_-]{20,100}$'

logger = logging.getLogger('steering-controller')
handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(logging.Formatter('%(message)s'))
logger.addHandler(handler)
logger.setLevel(logging.INFO)


def log(event, **fields):
    logger.info(json.dumps(dict(ts=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), logger='steering-controller', event=event, **fields),
                           sort_keys=True, default=str))


class Ctx:
    def __init__(self, cfg=None, cat=None, store=None, nef=None, analytics=None, start_threads=True, clock=time.time, sleep=time.sleep,
                 probes=None):
        self.cfg = cfg or Config()
        self.cat = cat or catalog_mod.load(self.cfg.catalog_path)
        self.store = store or Store(self.cfg.db_path)
        self.nef = nef or NefClient(self.cfg.nef_url, self.cat['af_id'], self.cfg.nef_timeout_s)
        self.analytics = analytics or AnalyticsClient(self.cfg.analytics_url, self.cfg.analytics_timeout_s)
        self.probes = probes or ProbeClient(self.cfg.probe_token, self.cfg.probe_timeout_s)
        self.engine = Engine(self.cfg, self.cat, self.store, self.nef, self.analytics, clock=clock, sleep=sleep,
                             start_threads=start_threads, log=log, probes=self.probes)
        self.clock = clock
        self.started_at = time.time()


_ctx = None


def get_ctx():
    global _ctx
    if _ctx is None:
        _ctx = Ctx()
        if _ctx.store.migrated:
            log('store_migrated', **_ctx.store.migrated)
        resumed = _ctx.engine.reconcile_on_start()
        log('started', version=VERSION, actions_enabled=_ctx.cfg.actions_enabled, grant_key_configured=bool(_ctx.cfg.grant_key),
            resumed_controls=resumed)
    return _ctx


def set_ctx(ctx):
    global _ctx
    _ctx = ctx


app = FastAPI(title='steering-controller', version=VERSION, docs_url=None, redoc_url=None, openapi_url=None)


def err(status, code, message, details=None):
    return JSONResponse(status_code=status, content={'error': {'code': code, 'message': message, 'details': details}})


@app.exception_handler(Refused)
def _refused(_request, exc):
    status = {'not_found': 404, 'conflict': 409, 'not_active': 409, 'grant_used': 409, 'path_unavailable': 409,
              'evidence_unavailable': 503, 'actions_disabled': 403}.get(exc.code, 422)
    return err(status, exc.code, exc.message, exc.details)


@app.exception_handler(grant_mod.GrantError)
def _grant_error(_request, exc):
    return err(503 if exc.code == 'grant_not_configured' else 403, exc.code, exc.message)


@app.exception_handler(catalog_mod.CatalogError)
def _catalog_error(_request, exc):
    return err(422, 'invalid_argument', str(exc))


def _auth(request):
    ctx = get_ctx()
    expected = ctx.cfg.mcp_token
    if not expected:
        raise HTTPException(503, {'code': 'auth_not_configured', 'message': 'The MCP credential is not configured.'})
    got = request.headers.get('authorization', '')
    if not got.startswith('Bearer ') or not hmac.compare_digest(got[7:].encode(), expected.encode()):
        ctx.store.audit('unknown', 'auth_rejected')
        raise HTTPException(401, {'code': 'unauthorized', 'message': 'Missing or invalid credential.'})
    return ctx


def _control_id(value):
    if not CONTROL_ID_RE.match(value or ''):
        raise HTTPException(422, {'code': 'invalid_argument', 'message': 'Malformed control identifier.'})
    return value


def _unsupported(core):
    if core != catalog_mod.CORE:
        raise Refused('unsupported_core', 'Traffic steering exists only for the free5GC core of this lab; OAI is unsupported.')


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid')


class StartRequest(Strict):
    core: Literal['free5gc', 'oai']
    scope: str = Field(pattern=r'^[a-z0-9][a-z0-9-]{0,31}$')
    server_ipv4: str = Field(pattern=IPV4)
    primary_path: str = Field(pattern=r'^[a-z0-9][a-z0-9-]{0,31}$')
    fallback_path: str = Field(pattern=r'^[a-z0-9][a-z0-9-]{0,31}$')
    latency_threshold_ms: float = Field(gt=0, le=10000)
    authorization: str = Field(pattern=GRANT_RE)


class StopRequest(Strict):
    core: Literal['free5gc', 'oai']
    scope: str = Field(pattern=r'^[a-z0-9][a-z0-9-]{0,31}$')
    control_id: Optional[str] = Field(default=None, pattern=r'^ctl_[0-9a-f]{16}$')
    authorization: str = Field(pattern=GRANT_RE)


@app.get('/health')
def health():
    return {'status': 'ok', 'version': VERSION}


@app.get('/ready')
def ready():
    ctx = get_ctx()
    problems = [p for p, ok in (('mcp_token', ctx.cfg.mcp_token), ('grant_key', ctx.cfg.grant_key)) if not ok]
    body = {'status': 'ready' if not problems else 'not_ready', 'version': VERSION, 'actions_enabled': ctx.cfg.actions_enabled,
            'catalog_version': ctx.cat['catalog_version'], 'store_schema': SCHEMA_VERSION,
            'active_controls': len(ctx.store.controls(active_only=True)), 'missing': problems}
    return JSONResponse(status_code=200 if not problems else 503, content=body)


@app.get('/v1/steering/capabilities')
def capabilities(request: Request, core: Literal['free5gc', 'oai'] = 'free5gc'):
    ctx = _auth(request)
    if core != catalog_mod.CORE:
        return {'core': core, 'support': 'unsupported', 'reason': 'traffic steering exists only for the free5GC core of this lab'}
    c = ctx.cat
    return {'core': core, 'support': 'supported', 'actions_enabled': ctx.cfg.actions_enabled,
            'scopes': {a: catalog_mod.scope(c, a) for a in c['scopes']},
            'applications': {n: {'server_ipv4': c['applications'][n]['server_ipv4']} for n in catalog_mod.steerable_servers(c)},
            'paths': {p: {'dnai': e['dnai'], 'role': e['role']} for p, e in c['paths'].items()},
            'requestable_paths': c['control']['requestable_paths'], 'latency_threshold_ms': c['control']['latency_threshold_ms'],
            'criterion': ctx.engine._criterion(30)['definition'], 'max_failovers': c['control']['max_failovers'],
            'membership': 'every PDU session of the scope (S-NSSAI and DNN), census every %s s' % c['control']['census_interval_s'],
            'authorization': 'the user\'s chat request itself (an authorisation issued by the llm-agent for that request); no '
                             'operator approval, no token typed by a person'}


@app.get('/v1/steering/state')
def state(request: Request, core: Literal['free5gc', 'oai'] = 'free5gc', scope: str = 'slice-1'):
    ctx = _auth(request)
    _unsupported(core)
    catalog_mod.scope(ctx.cat, scope)
    out = {'core': core, 'scope': catalog_mod.scope(ctx.cat, scope), 'unavailable_sources': []}
    try:
        sessions = ctx.engine._sessions()
        out['sessions'] = [{k: v for k, v in s.items() if k not in ('supi', 'gpsi')} for s in sessions.get('sessions') or []]
        out['other_sessions'] = sessions.get('other_sessions')
    except AnalyticsUnavailable as exc:
        out['unavailable_sources'].append('analytics-service sessions: %s' % exc)
    topo = ctx.engine._topology()
    if topo.get('unavailable'):
        out['unavailable_sources'].append('analytics-service topology: %s' % topo['unavailable'])
    out['paths'] = [{k: p.get(k) for k in ('path', 'dnai', 'role', 'upf_node', 'node_in_live_smf_topology', 'n6_link', 'dn_tap_running')}
                    for p in topo.get('paths') or []]
    active = ctx.store.active_control(scope)
    out['active_control'] = ctx.engine.public(active, events=False)
    return out


@app.post('/v1/steering/controls')
def start(request: Request, req: StartRequest):
    ctx = _auth(request)
    _unsupported(req.core)
    server = catalog_mod.server_by_ipv4(ctx.cat, req.server_ipv4)
    if server is None:
        raise Refused('invalid_argument', 'The server is not a steerable catalogued application.')
    params = catalog_mod.check_request(ctx.cat, req.scope, server, req.primary_path, req.fallback_path, req.latency_threshold_ms)
    payload = grant_mod.verify(ctx.cfg.grant_key, req.authorization, 'start', ctx.clock(), ctx.cfg.grant_max_age_s)
    asked = {'core': req.core, 'scope': req.scope, 'server': req.server_ipv4, 'primary': req.primary_path, 'fallback': req.fallback_path,
             'threshold_ms': req.latency_threshold_ms}
    if not grant_mod.matches(payload, asked):
        ctx.store.audit('mcp', 'grant_mismatch', grant_id=payload['gid'])
        raise grant_mod.GrantError('grant_mismatch', 'The authorisation does not cover these parameters.')
    control, replayed = ctx.engine.start(params, payload, 'mcp')
    log('start', control_id=control['control_id'], replayed=replayed, request_id=payload.get('rid'))
    return JSONResponse(status_code=200 if replayed else 202, content=dict(ctx.engine.public(control), replayed=replayed))


@app.post('/v1/steering/stop')
def stop(request: Request, req: StopRequest):
    ctx = _auth(request)
    _unsupported(req.core)
    catalog_mod.scope(ctx.cat, req.scope)
    payload = grant_mod.verify(ctx.cfg.grant_key, req.authorization, 'stop', ctx.clock(), ctx.cfg.grant_max_age_s)
    if payload.get('core') != req.core or payload.get('scope') != req.scope:
        raise grant_mod.GrantError('grant_mismatch', 'The authorisation does not cover this scope.')
    target = ctx.store.control(req.control_id) if req.control_id else ctx.store.active_control(req.scope)
    if target is None or target['scope'] != req.scope:
        raise Refused('not_active', 'There is no active steering control on this scope.')
    control, replayed = ctx.engine.stop(target['control_id'], payload, 'mcp')
    log('stop', control_id=control['control_id'], replayed=replayed, request_id=payload.get('rid'))
    return JSONResponse(status_code=200 if replayed else 202, content=dict(ctx.engine.public(control), replayed=replayed))


@app.get('/v1/steering/controls/{control_id}')
def get_control(request: Request, control_id: str):
    ctx = _auth(request)
    c = ctx.store.control(_control_id(control_id))
    if c is None:
        raise Refused('not_found', 'Unknown steering control.')
    return ctx.engine.public(c)


@app.get('/v1/steering/controls')
def list_controls(request: Request, scope: Optional[str] = None, active: bool = False, limit: int = 10):
    ctx = _auth(request)
    if scope is not None:
        catalog_mod.scope(ctx.cat, scope)
    return {'controls': [ctx.engine.public(c, events=False) for c in ctx.store.controls(scope=scope, active_only=active,
                                                                                         limit=max(1, min(limit, 50)))]}


@app.post('/v1/callbacks/nef')
async def nef_callback(request: Request):
    """NEF -> AF notification (SMF UP path change). Stored for evidence; it carries no UE identity: informative only."""
    ctx = get_ctx()
    raw = await request.body()
    if len(raw) > 32768:
        return err(413, 'too_large', 'Notification too large.')
    try:
        body = json.loads(raw)
        notifs = body.get('eventNotifs')
        if not isinstance(notifs, list):
            raise ValueError
    except (ValueError, AttributeError):
        return err(400, 'malformed', 'Not an Nsmf event exposure notification.')
    for n in notifs[:10]:
        if not isinstance(n, dict):
            continue
        ctx.store.add_callback(n.get('ueIpv4Addr') or (n.get('ueIpAddr') or {}).get('ipv4Addr'), str(n.get('sourceDnai') or '')[:32],
                               str(n.get('targetDnai') or '')[:32], str(n.get('event') or '')[:32], n)
    ctx.store.audit('nef-callback', 'up_path_notification', count=len(notifs), notif_id=str(body.get('notifId') or '')[:64])
    return Response(status_code=204)


__all__ = ['app', 'Ctx', 'set_ctx', 'get_ctx', 'mask_supi', 'NefError', 'NefUnknown']


if __name__ == '__main__':
    import uvicorn
    get_ctx()
    uvicorn.run(app, host='0.0.0.0', port=8080, log_level='warning')
