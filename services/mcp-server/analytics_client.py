"""Asynchronous, read-only HTTP client for analytics-service -- the ONLY upstream of this server.

Guarantees (services/README.md):
  * HTTP GET only: there is no code path that issues any other method;
  * only the allow-listed `/v1/*` path templates below, filled with values that already passed tool input
    validation and are re-checked here against a strict character set (no free query text can travel);
  * connection timeout, per-attempt timeout and a total deadline;
  * retries only for transient failures (connect error, timeout, HTTP 502/503/504), capped, with bounded
    exponential backoff -- every call here is an idempotent GET;
  * a consecutive-failure circuit breaker, exported as `mcp_circuit_breaker_state`;
  * a hard cap on the response body size (streamed, aborted past the cap);
  * JSON-object payload validation, typed errors (errors.py), correlation id propagation (`X-Request-ID`)
    and W3C trace-context propagation.
"""
import asyncio
import json
import re
import time
from urllib.parse import quote

import httpx2
from opentelemetry import propagate, trace
from opentelemetry.trace import SpanKind, StatusCode

import telemetry
from errors import McpServerError

# template -> compiled full-match regex of the concrete path. Nothing outside this table can be requested.
ENDPOINTS = {
    '/v1/health': r'/v1/health',
    '/v1/capabilities': r'/v1/capabilities',
    '/v1/network-summary': r'/v1/network-summary',
    '/v1/network-functions': r'/v1/network-functions',
    '/v1/network-functions/{nf}/health': r'/v1/network-functions/[a-z]{3,5}/health',
    '/v1/kpis': r'/v1/kpis',
    '/v1/log-events': r'/v1/log-events',
    '/v1/procedures': r'/v1/procedures',
    '/v1/traces/{trace_id}': r'/v1/traces/(?:[0-9a-f]{16}|[0-9a-f]{32})',
    '/v1/nwdaf/analytics': r'/v1/nwdaf/analytics',
    '/v1/nwdaf/summary': r'/v1/nwdaf/summary',
    '/v1/anomalies': r'/v1/anomalies',
    '/v1/incidents': r'/v1/incidents',
    '/v1/incidents/{incident_id}/evidence': r'/v1/incidents/[0-9a-f]{16}/evidence',
    '/v1/incidents/{incident_id}/guidance': r'/v1/incidents/[0-9a-f]{16}/guidance',
    '/v1/guidance': r'/v1/guidance',
    '/v1/anomaly-rules': r'/v1/anomaly-rules',
    '/v1/baselines': r'/v1/baselines',
    '/v1/baselines/{core}': r'/v1/baselines/(?:free5gc|oai)',
    # event journal (services/README.md): the only endpoints the resources and the subscription watcher read
    '/v1/events': r'/v1/events',
    '/v1/events/{event_id}': r'/v1/events/evt_[0-9a-f]{16}',
}
_COMPILED = {t: re.compile(rx) for t, rx in ENDPOINTS.items()}
# Every query-parameter value must already be a closed-vocabulary token (core, NF, window, enum, number).
_PARAM_KEY_RE = re.compile(r'^[a-z_]{1,32}$')
_PARAM_VALUE_RE = re.compile(r'^[A-Za-z0-9_.-]{1,64}$')
TRANSIENT_STATUS = (502, 503, 504)


class CircuitBreaker:
    """Consecutive-failure breaker: open after `threshold` failures, half-open after `reset_seconds`
    (one probe allowed), closed again on the first success."""

    def __init__(self, threshold, reset_seconds, clock=time.monotonic, upstream='analytics-service'):
        self.threshold, self.reset_seconds, self.clock = threshold, reset_seconds, clock
        self.upstream = upstream
        self.failures, self.opened_at, self.state = 0, None, 'closed'
        self._export()

    def _export(self):
        telemetry.BREAKER_STATE.labels(upstream=self.upstream).set({'closed': 0, 'open': 1, 'half_open': 2}[self.state])

    def allow(self):
        if self.state == 'open' and self.clock() - self.opened_at >= self.reset_seconds:
            self.state = 'half_open'
            self._export()
        return self.state != 'open'

    def success(self):
        self.failures, self.opened_at, self.state = 0, None, 'closed'
        self._export()

    def failure(self):
        self.failures += 1
        if self.state == 'half_open' or self.failures >= self.threshold:
            self.state, self.opened_at = 'open', self.clock()
        self._export()


def build_path(template, **values):
    """Fills one allow-listed template; raises if the result is not exactly what the template permits."""
    if template not in _COMPILED:
        raise McpServerError('internal', 'endpoint template not allow-listed')
    path = template
    for key, value in values.items():
        path = path.replace('{%s}' % key, quote(str(value), safe=''))
    if not _COMPILED[template].fullmatch(path):
        raise McpServerError('invalid_argument', 'value not allowed in the analytics-service path')
    return path


def _clean_params(params):
    out = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        value = str(value)
        if not _PARAM_KEY_RE.match(key) or not _PARAM_VALUE_RE.match(value):
            raise McpServerError('invalid_argument', 'query parameter %r has a value outside the allowed character set' % key)
        out[key] = value
    return out


class AnalyticsResult:
    __slots__ = ('template', 'path', 'params', 'status_code', 'body', 'attempts', 'elapsed_ms', 'observed_at')

    def __init__(self, template, path, params, status_code, body, attempts, elapsed_ms, observed_at):
        self.template, self.path, self.params = template, path, params
        self.status_code, self.body, self.attempts = status_code, body, attempts
        self.elapsed_ms, self.observed_at = elapsed_ms, observed_at


class AnalyticsClient:
    def __init__(self, cfg, transport=None, sleep=asyncio.sleep, clock=time.monotonic, breaker_upstream='analytics-service'):
        self.cfg = cfg
        # one breaker per client: the event watcher has its own client (services/README.md), so its background
        # checks can never open the breaker the tools depend on
        self.breaker = CircuitBreaker(cfg.breaker_failure_threshold, cfg.breaker_reset_seconds, clock=clock, upstream=breaker_upstream)
        self._sleep = sleep
        self._client = httpx2.AsyncClient(
            base_url=cfg.analytics_service_url, transport=transport, follow_redirects=False,
            timeout=httpx2.Timeout(cfg.request_timeout_seconds, connect=cfg.connect_timeout_seconds),
            headers={'Accept': 'application/json', 'User-Agent': 'mcp-server-readonly'},
        )

    async def aclose(self):
        await self._client.aclose()

    async def get(self, template, path_values=None, params=None, request_id=None):
        """The single network entry point. Returns AnalyticsResult for HTTP 200, raises McpServerError
        (typed) for everything else."""
        path = build_path(template, **(path_values or {}))
        params = _clean_params(params)
        started = time.monotonic()
        with telemetry.tracer.start_as_current_span('analytics-service GET ' + template, kind=SpanKind.CLIENT,
                                                    attributes={'http.request.method': 'GET', 'url.template': template,
                                                                'server.address': 'analytics-service'}) as span:
            try:
                result = await asyncio.wait_for(self._get_with_retries(template, path, params, request_id),
                                                timeout=self.cfg.total_timeout_seconds)
            except asyncio.TimeoutError:
                self.breaker.failure()
                err = McpServerError('analytics_timeout', 'analytics-service did not answer within the %.0fs total deadline'
                                     % self.cfg.total_timeout_seconds, retryable=True)
                self._record_error(template, err, span)
                raise err from None
            except McpServerError as err:
                self._record_error(template, err, span)
                raise
            finally:
                telemetry.ANALYTICS_DURATION.labels(endpoint=template).observe(time.monotonic() - started)
            result.elapsed_ms = round((time.monotonic() - started) * 1000, 1)
            span.set_attribute('http.response.status_code', result.status_code)
            span.set_attribute('mcp.analytics.attempts', result.attempts)
            telemetry.ANALYTICS_REQUESTS.labels(endpoint=template, outcome='ok').inc()
            return result

    def _record_error(self, template, err, span):
        telemetry.ANALYTICS_REQUESTS.labels(endpoint=template, outcome='error').inc()
        telemetry.ANALYTICS_ERRORS.labels(endpoint=template, category=err.category).inc()
        span.set_attribute('error.type', err.category)
        span.set_status(StatusCode.ERROR)

    async def _get_with_retries(self, template, path, params, request_id):
        attempts = 0
        while True:
            if not self.breaker.allow():
                raise McpServerError('analytics_circuit_open', 'analytics-service circuit breaker is open after repeated failures; '
                                     'retry after %.0fs' % self.cfg.breaker_reset_seconds, retryable=True)
            attempts += 1
            try:
                status, body = await self._once(path, params, request_id)
            except McpServerError as err:
                if err.retryable:
                    self.breaker.failure()
                if err.retryable and attempts <= self.cfg.max_retries:
                    await self._sleep(min(self.cfg.retry_backoff_max_seconds, self.cfg.retry_backoff_seconds * (2 ** (attempts - 1))))
                    continue
                raise
            self.breaker.success()
            return AnalyticsResult(template, path, params, status, body, attempts, None, _utc_now())

    async def _once(self, path, params, request_id):
        headers = {}
        if request_id:
            headers['X-Request-ID'] = request_id
        propagate.inject(headers)
        try:
            async with self._client.stream('GET', path, params=params, headers=headers) as resp:
                status = resp.status_code
                chunks, size = [], 0
                async for chunk in resp.aiter_bytes():
                    size += len(chunk)
                    if size > self.cfg.max_response_bytes:
                        raise McpServerError('analytics_response_too_large', 'analytics-service response exceeded %d bytes'
                                             % self.cfg.max_response_bytes)
                    chunks.append(chunk)
        except httpx2.TimeoutException:
            raise McpServerError('analytics_timeout', 'analytics-service timed out', retryable=True) from None
        except httpx2.TransportError:
            raise McpServerError('analytics_unavailable', 'analytics-service is unreachable', retryable=True) from None
        raw = b''.join(chunks)
        if status in TRANSIENT_STATUS:
            code = _detail_code(_decode_or_none(raw))
            if code in BACKEND_ERROR_CODES:
                # analytics-service itself answered: the failure is the Tempo/Prometheus/Loki backend behind
                # it, never retried here (analytics-service has its own per-backend breaker) and never
                # counted against this server's analytics-service breaker.
                raise McpServerError('backend_unavailable', 'analytics-service reports its backend failed (%s)' % code,
                                     http_status=status)
            raise McpServerError('analytics_unavailable', 'analytics-service returned HTTP %d' % status, retryable=True,
                                 http_status=status)
        body = _decode(raw)
        if status == 200:
            if not isinstance(body, dict):
                raise McpServerError('analytics_bad_response', 'analytics-service returned a non-object JSON payload', http_status=status)
            return status, scrub_supi(body)
        if status == 404:
            raise McpServerError('not_found', _detail_code(body) or 'not found', http_status=status)
        if 400 <= status < 500:
            raise McpServerError('analytics_rejected', 'analytics-service rejected the request: %s' % (_detail_code(body) or 'HTTP %d' % status),
                                 http_status=status)
        raise McpServerError('analytics_bad_response', 'analytics-service returned HTTP %d' % status, http_status=status)


# Defence in depth: analytics-service already pseudonymises every SUPI/IMSI (`supi-xxxxxxxx`, 8 hex chars).
# A raw 15-digit IMSI-shaped identifier reaching this server anyway is masked before any tool returns it.
RAW_SUPI_RE = re.compile(r'\b(?:imsi|supi|nai)-\d{14,15}\b', re.I)


def scrub_supi(value):
    if isinstance(value, str):
        if RAW_SUPI_RE.search(value):
            telemetry.SUPI_SCRUBBED.inc()
            return RAW_SUPI_RE.sub('[REDACTED_SUPI]', value)
        return value
    if isinstance(value, list):
        return [scrub_supi(v) for v in value]
    if isinstance(value, dict):
        return {k: scrub_supi(v) for k, v in value.items()}
    return value


BACKEND_ERROR_CODES = ('backend_unreachable', 'backend_error', 'malformed_backend_response')


def _decode_or_none(raw):
    try:
        return json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        return None


def _decode(raw):
    try:
        return json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError):
        raise McpServerError('analytics_bad_response', 'analytics-service returned malformed JSON') from None


_CODE_RE = re.compile(r'^[a-z_]{1,40}$')


def _detail_code(body):
    """Only the backend's short machine error code (e.g. `incident_not_found`, `window_too_large`) is
    surfaced -- never its free-text detail."""
    detail = body.get('detail') if isinstance(body, dict) else None
    code = detail.get('error') if isinstance(detail, dict) else None
    return code if isinstance(code, str) and _CODE_RE.match(code) else None


def _utc_now():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
