"""Client of the steering controller -- the ONLY code of this server that may issue a non-GET request
(steering/README.md, "API and tools"). Kept apart from analytics_client.py, which stays GET-only.

Guarantees:
  * only the allow-listed operations below (method + path template), with identifiers re-checked against strict
    patterns; nothing else can be requested, and nothing reaches the NEF, the Core or Kubernetes from here;
  * request bodies are built HERE from validated tool arguments; the authorisation of a start/stop is forwarded as an
    opaque string (this server cannot mint or read one: the controller verifies it and consumes it once, so a repeated
    call never acts twice);
  * no retry for writes (an unknown outcome is reported as such, the controller reconciles); GETs retry like reads;
  * bearer token from a mounted file (Secret steering-controller-auth, key mcp-token), never logged;
  * response size cap, SUPI and GPSI scrubbing, typed errors with read_only=false for the action tools.
"""
import asyncio
import json
import re
import time

import httpx2
from opentelemetry import propagate
from opentelemetry.trace import SpanKind, StatusCode

import telemetry
from analytics_client import scrub_supi
from errors import McpServerError

ID = {'control': r'ctl_[0-9a-f]{16}'}
# operation -> (method, path template regex). Nothing outside this table can be requested.
OPERATIONS = {
    'capabilities': ('GET', r'/v1/steering/capabilities'),
    'state': ('GET', r'/v1/steering/state'),
    'control_start': ('POST', r'/v1/steering/controls'),
    'control_stop': ('POST', r'/v1/steering/stop'),
    'control_get': ('GET', r'/v1/steering/controls/%s' % ID['control']),
    'control_list': ('GET', r'/v1/steering/controls'),
}
_COMPILED = {k: (m, re.compile(rx)) for k, (m, rx) in OPERATIONS.items()}
_PARAM_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,64}$')
GPSI_RE = re.compile(r'\bmsisdn-\d{5,15}\b', re.I)
MAX_BYTES = 1024 * 1024


def scrub(value):
    value = scrub_supi(value)
    if isinstance(value, str):
        return GPSI_RE.sub('[REDACTED_GPSI]', value)
    if isinstance(value, list):
        return [scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub(v) for k, v in value.items()}
    return value


def _read_token(path):
    try:
        with open(path, encoding='utf-8') as fh:
            token = fh.read().strip()
    except (OSError, TypeError, UnicodeDecodeError):   # missing, unreadable (e.g. Secret mode/fsGroup) or not text: fail closed
        return None
    return token or None


class ControllerResult:
    __slots__ = ('operation', 'method', 'path', 'status_code', 'body', 'observed_at', 'elapsed_ms')

    def __init__(self, operation, method, path, status_code, body, elapsed_ms):
        self.operation, self.method, self.path = operation, method, path
        self.status_code, self.body, self.elapsed_ms = status_code, body, elapsed_ms
        self.observed_at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


class SteeringClient:
    def __init__(self, cfg, transport=None):
        self.cfg = cfg
        self.token = _read_token(cfg.steering_controller_token_file)
        self._client = httpx2.AsyncClient(
            base_url=cfg.steering_controller_url, transport=transport, follow_redirects=False,
            timeout=httpx2.Timeout(cfg.steering_request_timeout_seconds, connect=cfg.connect_timeout_seconds),
            headers={'Accept': 'application/json', 'User-Agent': 'mcp-server-steering'})

    async def aclose(self):
        await self._client.aclose()

    async def call(self, operation, path, params=None, body=None, request_id=None):
        method, rx = _COMPILED[operation]
        if not rx.fullmatch(path):
            raise McpServerError('invalid_argument', 'identifier does not match the expected pattern', read_only=method == 'GET')
        params = {k: v for k, v in (params or {}).items() if v is not None}
        for k, v in params.items():
            if not _PARAM_RE.match(str(v)):
                raise McpServerError('invalid_argument', 'argument %s outside the allowed character set' % k, read_only=method == 'GET')
        if not self.token:
            raise McpServerError('controller_unavailable', 'the steering controller credential is not configured on this server',
                                 read_only=method == 'GET')
        headers = {'Authorization': 'Bearer ' + self.token}
        if request_id:
            headers['X-Request-ID'] = request_id
        propagate.inject(headers)
        started = time.monotonic()
        attempts = 1 if method != 'GET' else 3
        with telemetry.tracer.start_as_current_span('steering-controller %s %s' % (method, operation), kind=SpanKind.CLIENT,
                                                    attributes={'http.request.method': method, 'mcp.steering.operation': operation}) as span:
            for attempt in range(1, attempts + 1):
                try:
                    status, raw = await asyncio.wait_for(self._once(method, path, params, body, headers),
                                                         timeout=self.cfg.steering_request_timeout_seconds + 5)
                    break
                except (asyncio.TimeoutError, httpx2.TimeoutException):
                    err = McpServerError('controller_timeout', 'the steering controller did not answer in time%s' % (
                        '' if method == 'GET' else ': the outcome is unknown, read the steering state before retrying'),
                        retryable=method == 'GET', read_only=method == 'GET')
                except httpx2.TransportError:
                    err = McpServerError('controller_unavailable', 'the steering controller is unreachable', retryable=method == 'GET',
                                         read_only=method == 'GET')
                if attempt == attempts:
                    span.set_status(StatusCode.ERROR)
                    span.set_attribute('error.type', err.category)
                    raise err
                await asyncio.sleep(0.2 * attempt)
            span.set_attribute('http.response.status_code', status)
        try:
            payload = json.loads(raw.decode('utf-8')) if raw else {}
        except (UnicodeDecodeError, ValueError):
            raise McpServerError('controller_bad_response', 'the steering controller returned malformed JSON',
                                 read_only=method == 'GET') from None
        if status >= 400:
            e = payload.get('error') if isinstance(payload, dict) else None
            if not isinstance(e, dict):
                d = payload.get('detail') if isinstance(payload, dict) else None
                e = d if isinstance(d, dict) else {}
            code = e.get('code') if isinstance(e.get('code'), str) and re.match(r'^[a-z_]{1,40}$', e.get('code')) else None
            message = str(e.get('message') or 'HTTP %d' % status)[:300]
            raise McpServerError('controller_rejected', message, http_status=status, read_only=method == 'GET', code=code)
        if not isinstance(payload, dict):
            raise McpServerError('controller_bad_response', 'non-object JSON payload', read_only=method == 'GET')
        return ControllerResult(operation, method, path, status, scrub(payload), round((time.monotonic() - started) * 1000, 1))

    async def _once(self, method, path, params, body, headers):
        req = self._client.build_request(method, path, params=params, json=body, headers=headers)
        resp = await self._client.send(req, stream=True)
        try:
            chunks, size = [], 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > MAX_BYTES:
                    raise McpServerError('controller_bad_response', 'controller response exceeded %d bytes' % MAX_BYTES,
                                         read_only=method == 'GET')
                chunks.append(chunk)
        finally:
            await resp.aclose()
        return resp.status_code, b''.join(chunks)
