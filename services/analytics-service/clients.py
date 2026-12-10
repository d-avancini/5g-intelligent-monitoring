"""HTTP clients for Tempo, Prometheus and Loki with distinct failure classes.

Tempo's client (Phase 6: "mantieni le funzionalità già presenti per Tempo") is unchanged in behaviour and
signature from the version this module replaces -- `get_trace`, `search`, `ready` all still exist with the
same contract, so `traces.py`/`analyzers.py`/`semantics.py` and every existing test keep working untouched.

Prometheus and Loki gained the read-only surface the service needs (`query_range`, `series`, `labels`,
`label_values`) plus configurable timeouts and result caps, and both distinguish the failure classes those
phases list explicitly: unreachable, timeout (a specific case of unreachable), non-200, `status=error`,
malformed JSON, absent series (not an error), truncated/partial results (surfaced, not silently dropped).
"""
import re
import time

import requests

TRACE_ID_RE = re.compile(r'^(?:[0-9a-fA-F]{16}|[0-9a-fA-F]{32})$')


class BackendError(Exception):
    """Base class of backend failures."""


class InvalidTraceId(ValueError):
    pass


class TraceNotFound(BackendError):
    pass


class BackendUnreachable(BackendError):
    pass


class BackendTimeout(BackendUnreachable):
    """A specific, distinguishable case of BackendUnreachable: still caught by any `except
    BackendUnreachable`, but analyzers/logging can tell a hung backend apart from a refused connection."""


class BackendFailure(BackendError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class QueryError(BackendFailure):
    """The backend answered HTTP 200 but its own JSON body reports status=error (a malformed/rejected
    query on a syntactically valid catalog entry, or an internal backend error)."""


class MalformedResponse(BackendError):
    pass


def canonical_search_id(trace_id):
    """Tempo search results may drop the leading zeros of a 128-bit trace id
    (e.g. 31 hex chars); restore the canonical 32-character form."""
    tid = (trace_id or '').lower()
    if re.fullmatch(r'[0-9a-f]{1,32}', tid) and len(tid) not in (16, 32):
        return tid.zfill(32)
    return tid


def validate_trace_id(trace_id):
    if not isinstance(trace_id, str) or not TRACE_ID_RE.match(trace_id):
        raise InvalidTraceId('trace id must be 16 or 32 hexadecimal characters')
    return trace_id.lower()


class _Base:
    name = 'backend'

    def __init__(self, base_url, timeout=10.0, session=None):
        self.base_url = (base_url or '').rstrip('/')
        self.timeout = timeout
        self.session = session or requests.Session()

    def _get(self, path, params=None, not_found=None):
        if not self.base_url:
            raise BackendUnreachable(f'{self.name} URL is not configured')
        try:
            resp = self.session.get(self.base_url + path, params=params, timeout=self.timeout,
                                    headers={'Accept': 'application/json'})
        except requests.exceptions.Timeout as exc:
            raise BackendTimeout(f'{self.name} timed out after {self.timeout}s') from exc
        except requests.exceptions.RequestException as exc:
            raise BackendUnreachable(f'{self.name} unreachable: {exc.__class__.__name__}') from exc
        if resp.status_code == 404 and not_found is not None:
            raise not_found
        if resp.status_code != 200:
            raise BackendFailure(f'{self.name} returned HTTP {resp.status_code}', resp.status_code)
        try:
            return resp.json()
        except ValueError as exc:
            raise MalformedResponse(f'{self.name} returned malformed JSON') from exc


class TempoClient(_Base):
    name = 'tempo'

    def get_trace(self, trace_id):
        trace_id = validate_trace_id(trace_id)
        return self._get(f'/api/traces/{trace_id}', not_found=TraceNotFound(trace_id))

    def search(self, query, start, end, limit=20):
        body = self._get('/api/search', params={'q': query, 'start': int(start), 'end': int(end), 'limit': int(limit)})
        traces = body.get('traces') if isinstance(body, dict) else None
        if traces is None:
            if isinstance(body, dict) and 'traces' not in body:
                return []
            raise MalformedResponse('tempo search response has no "traces" list')
        if not isinstance(traces, list):
            raise MalformedResponse('tempo search "traces" is not a list')
        return traces

    def ready(self):
        if not self.base_url:
            return False
        try:
            return self.session.get(self.base_url + '/ready', timeout=min(self.timeout, 3)).status_code == 200
        except requests.exceptions.RequestException:
            return False


def _require_success(body, backend, default_data=None):
    """`default_data` accommodates a real Loki quirk: `/label/{name}/values` answers
    `{"status":"success"}` with no "data" key at all when there are zero values, instead of `"data": []`
    -- treated as that default rather than a malformed response."""
    if not isinstance(body, dict):
        raise MalformedResponse(f'{backend} response is not a JSON object')
    status = body.get('status')
    if status == 'error':
        raise QueryError(f'{backend} query failed: {body.get("error") or body.get("errorType") or "unknown error"}')
    if status != 'success':
        raise MalformedResponse(f'{backend} response has no status=success')
    if 'data' not in body:
        if default_data is not None:
            return default_data, body.get('warnings') or []
        raise MalformedResponse(f'{backend} response has no "data"')
    return body['data'], body.get('warnings') or []


class PrometheusClient(_Base):
    name = 'prometheus'

    def __init__(self, base_url, timeout=10.0, session=None, max_points=11000):
        super().__init__(base_url, timeout, session)
        self.max_points = int(max_points)

    def query(self, expr):
        """Instant query. Returns [] for a genuinely absent series (not an error) -- callers that need to
        tell "absent" apart from "present but zero" check `len(result) == 0` themselves."""
        body = self._get('/api/v1/query', params={'query': expr})
        data, warnings = _require_success(body, self.name)
        result = data.get('result')
        if not isinstance(result, list):
            raise MalformedResponse('prometheus query "result" is not a list')
        self.last_warnings = warnings
        return result

    def scalar(self, expr):
        rows = self.query(expr)
        if not rows:
            return 0.0
        return float(rows[0]['value'][1])

    def query_range(self, expr, start, end, step_seconds):
        """Range query, capped to `max_points` samples per series: if the requested (start,end,step) would
        exceed it, the step is widened server-request-side and the response says so via `truncated`."""
        start, end, step_seconds = float(start), float(end), max(1.0, float(step_seconds))
        span = max(0.0, end - start)
        want_points = int(span / step_seconds) + 1
        truncated = want_points > self.max_points
        if truncated:
            step_seconds = span / max(1, self.max_points - 1)
        body = self._get('/api/v1/query_range', params={'query': expr, 'start': start, 'end': end, 'step': step_seconds})
        data, warnings = _require_success(body, self.name)
        result = data.get('result')
        if not isinstance(result, list):
            raise MalformedResponse('prometheus query_range "result" is not a list')
        return {'result': result, 'truncated': truncated, 'step_seconds': step_seconds, 'warnings': warnings}

    def series(self, match, start=None, end=None):
        params = {'match[]': match if isinstance(match, list) else [match]}
        if start is not None:
            params['start'] = start
        if end is not None:
            params['end'] = end
        body = self._get('/api/v1/series', params=params)
        data, _ = _require_success(body, self.name)
        if not isinstance(data, list):
            raise MalformedResponse('prometheus series response is not a list')
        return data

    def labels(self, start=None, end=None):
        params = {k: v for k, v in {'start': start, 'end': end}.items() if v is not None}
        body = self._get('/api/v1/labels', params=params)
        data, _ = _require_success(body, self.name)
        return data

    def label_values(self, name, start=None, end=None):
        params = {k: v for k, v in {'start': start, 'end': end}.items() if v is not None}
        body = self._get(f'/api/v1/label/{name}/values', params=params)
        data, _ = _require_success(body, self.name)
        return data


class LokiClient(_Base):
    name = 'loki'

    def __init__(self, base_url, timeout=10.0, session=None, max_entries=1000):
        super().__init__(base_url, timeout, session)
        self.max_entries = int(max_entries)

    def query(self, expr, at=None):
        """Instant query (aggregations like `sum(count_over_time(...))`); raw stream selectors are not
        valid here (Loki itself rejects them) -- use `query_range` for raw log lines."""
        params = {'query': expr}
        if at:
            params['time'] = int(at * 1e9)
        body = self._get('/loki/api/v1/query', params=params)
        data, warnings = _require_success(body, self.name)
        result = data.get('result')
        if not isinstance(result, list):
            raise MalformedResponse('loki query "result" is not a list')
        self.last_warnings = warnings
        return result

    def scalar(self, expr):
        rows = self.query(expr, at=time.time())
        return float(rows[0]['value'][1]) if rows else 0.0

    def query_range(self, expr, start, end, limit=None, direction='backward'):
        """Raw log lines for a stream selector, newest-first by default. `limit` is capped by
        `max_entries`; the response says whether the cap was hit (`truncated`) so a caller never mistakes
        a capped result for the complete history of the window."""
        limit = min(int(limit) if limit else self.max_entries, self.max_entries)
        body = self._get('/loki/api/v1/query_range', params={
            'query': expr, 'start': int(start * 1e9), 'end': int(end * 1e9), 'limit': limit, 'direction': direction})
        data, warnings = _require_success(body, self.name)
        result = data.get('result')
        if not isinstance(result, list):
            raise MalformedResponse('loki query_range "result" is not a list')
        entry_count = sum(len(stream.get('values') or []) for stream in result if isinstance(stream, dict))
        return {'result': result, 'truncated': entry_count >= limit, 'entry_count': entry_count, 'warnings': warnings}

    def labels(self, start=None, end=None):
        params = {k: int(v * 1e9) for k, v in {'start': start, 'end': end}.items() if v is not None}
        body = self._get('/loki/api/v1/labels', params=params)
        data, _ = _require_success(body, self.name, default_data=[])
        if not isinstance(data, list):
            raise MalformedResponse('loki labels response is not a list')
        return data

    def label_values(self, name, start=None, end=None):
        params = {k: int(v * 1e9) for k, v in {'start': start, 'end': end}.items() if v is not None}
        body = self._get(f'/loki/api/v1/label/{name}/values', params=params)
        data, _ = _require_success(body, self.name, default_data=[])
        if not isinstance(data, list):
            raise MalformedResponse('loki label values response is not a list')
        return data
