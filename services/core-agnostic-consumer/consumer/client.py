"""Read-only HTTP client of analytics-service /v1/observations/*, the consumer's only upstream.

  * HTTP GET only, to the five allow-listed path templates below on the one base URL given at start;
  * every parameter value is a short closed-vocabulary token, re-checked here;
  * typed errors: invalid_input (rejected request), analytics_unreachable (connection, timeout, 502/503/504),
    analytics_bad_response (any other status, a body that is not a JSON object, or a body above MAX_BODY_BYTES);
  * pluggable transport: HttpTransport (urllib), RecordingTransport (saves every answer) and ReplayTransport
    (answers from a recording, no network) -- the last two make a run reproducible byte for byte.
"""
import hashlib
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__

ENDPOINTS = {
    'capabilities': '/v1/observations/capabilities',
    'nf-health': '/v1/observations/network-functions/{nf}/health',
    'nf-kpis': '/v1/observations/network-functions/{nf}/kpis',
    'log-events': '/v1/observations/log-events',
    'procedures': '/v1/observations/procedures',
}
OBSERVATION_TYPE = {'capabilities': 'capabilities', 'nf-health': 'nf_health', 'nf-kpis': 'nf_kpis',
                    'log-events': 'log_events', 'procedures': 'procedures'}
ERROR_KINDS = ('invalid_input', 'analytics_unreachable', 'analytics_bad_response')
MAX_BODY_BYTES = 4 * 1024 * 1024
_TOKEN = re.compile(r'^[A-Za-z0-9_.-]{1,64}$')
_NF = re.compile(r'^[a-z][a-z0-9]{1,15}$')


class ConsumerError(Exception):
    def __init__(self, kind, detail):
        if kind not in ERROR_KINDS:
            raise ValueError('unknown error kind %r' % (kind,))
        super().__init__('%s: %s' % (kind, detail))
        self.kind, self.detail = kind, detail


class HttpTransport:
    def __init__(self, timeout=15.0):
        self.timeout = timeout

    def get(self, url):
        req = urllib.request.Request(url, method='GET', headers={'Accept': 'application/json',
                                                                 'User-Agent': 'core-agnostic-consumer/%s' % __version__})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, r.read(MAX_BODY_BYTES + 1)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(MAX_BODY_BYTES + 1)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
            raise ConsumerError('analytics_unreachable', 'analytics-service not reachable: %s' % (getattr(exc, 'reason', None) or exc))


def _record_name(relative_url):
    return hashlib.sha256(relative_url.encode()).hexdigest()[:24] + '.json'


class RecordingTransport:
    """Delegates to `inner` and saves {request, status, body} of every answer under `directory`."""

    def __init__(self, inner, directory, base_url):
        self.inner, self.directory, self.base_url = inner, Path(directory), base_url
        self.directory.mkdir(parents=True, exist_ok=True)

    def get(self, url):
        status, body = self.inner.get(url)
        rel = url[len(self.base_url):]
        (self.directory / _record_name(rel)).write_text(json.dumps(
            {'request': rel, 'status': status, 'body': body.decode('utf-8', 'replace')}, indent=1, sort_keys=True) + '\n')
        return status, body


class ReplayTransport:
    """Answers from a recording made by RecordingTransport; a request that was never recorded is unreachable."""

    def __init__(self, directory, base_url):
        self.directory, self.base_url = Path(directory), base_url

    def get(self, url):
        rel = url[len(self.base_url):]
        path = self.directory / _record_name(rel)
        if not path.is_file():
            raise ConsumerError('analytics_unreachable', 'no recorded answer for %s' % rel)
        rec = json.loads(path.read_text())
        return rec['status'], rec['body'].encode('utf-8')


def normalize_base_url(base_url):
    parts = urllib.parse.urlsplit(base_url or '')
    if parts.scheme not in ('http', 'https') or not parts.netloc or parts.query or parts.fragment or parts.path not in ('', '/'):
        raise ConsumerError('invalid_input', 'base URL must look like http://host:port (no path, no query)')
    return '%s://%s' % (parts.scheme, parts.netloc)


class AnalyticsClient:
    def __init__(self, base_url, transport=None):
        self.base_url = normalize_base_url(base_url)
        self.transport = transport or HttpTransport()
        self.requests = []          # (endpoint template, sorted parameter names) of every call, in order

    def url_for(self, command, params):
        if command not in ENDPOINTS:
            raise ConsumerError('invalid_input', 'unknown command %r' % (command,))
        params = {k: str(v) for k, v in params.items() if v is not None}
        nf = params.pop('nf', None)
        template = ENDPOINTS[command]
        if '{nf}' in template:
            if nf is None or not _NF.match(nf):
                raise ConsumerError('invalid_input', 'a network function name (lower-case letters/digits) is required')
            path = template.format(nf=nf)
        elif nf is not None:
            raise ConsumerError('invalid_input', '%s takes no path network function' % command)
        else:
            path = template
        for k, v in params.items():
            if not _TOKEN.match(k) or not _TOKEN.match(v):
                raise ConsumerError('invalid_input', 'invalid parameter %s=%r' % (k, v))
        return template, path + '?' + urllib.parse.urlencode(sorted(params.items()))

    def fetch(self, command, **params):
        """The raw JSON object analytics-service answered for one command (validated later by models.parse)."""
        template, rel = self.url_for(command, params)
        self.requests.append((template, tuple(sorted(k for k, v in params.items() if v is not None))))
        status, body = self.transport.get(self.base_url + rel)
        if len(body) > MAX_BODY_BYTES:
            raise ConsumerError('analytics_bad_response', 'answer larger than %d bytes' % MAX_BODY_BYTES)
        if status == 422:
            raise ConsumerError('invalid_input', 'analytics-service rejected the request: %s' % _error_detail(body))
        if status in (502, 503, 504):
            raise ConsumerError('analytics_unreachable', 'analytics-service answered HTTP %d' % status)
        if status != 200:
            raise ConsumerError('analytics_bad_response', 'unexpected HTTP %d: %s' % (status, _error_detail(body)))
        try:
            doc = json.loads(body)
        except ValueError as exc:
            raise ConsumerError('analytics_bad_response', 'answer is not JSON: %s' % exc)
        if not isinstance(doc, dict):
            raise ConsumerError('analytics_bad_response', 'answer is not a JSON object')
        return doc


def _error_detail(body):
    try:
        detail = json.loads(body).get('detail')
    except (ValueError, AttributeError):
        return body[:200].decode('utf-8', 'replace')
    if isinstance(detail, dict):
        return '%s (%s)' % (detail.get('error'), detail.get('detail'))
    return str(detail)[:200]
