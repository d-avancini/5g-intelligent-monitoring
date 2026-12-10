"""The only network code of the controller.

  * NefClient -- 3gpp-traffic-influence/v1 of the NEF, for the controller's own AF id only: list, create, read, replace,
    delete subscriptions. No other NEF API, no UDR, no PCF, no MongoDB.
  * AnalyticsClient -- GET /v1/steering/* of the analytics-service (the semantic layer: census of the scope, observed path,
    slice-level RTT, topology). No backend is read directly.
  * ProbeClient -- PUT /v1/demand of the catalog's UE RTT probes (a bounded lease that makes a probe send its echoes while a
    control needs measures). No other probe API is called.

Outcomes are explicit: a timeout or a connection error on a write is UNKNOWN (the request may or may not have reached
the NEF) and is reconciled by the caller, never turned into success or failure.
"""
import requests


class NefUnknown(Exception):
    """The outcome of a NEF request is unknown (timeout, connection reset)."""


class NefError(Exception):
    def __init__(self, status, body):
        super().__init__('NEF HTTP %s' % status)
        self.status = status
        self.body = body


class AnalyticsUnavailable(Exception):
    pass


class NefClient:
    def __init__(self, base_url, af_id, timeout, session=None):
        self.base = '%s/3gpp-traffic-influence/v1/%s/subscriptions' % (base_url.rstrip('/'), af_id)
        self.timeout = timeout
        self.http = session or requests.Session()

    def _call(self, method, url, body=None):
        # A fresh TCP connection per request (Connection: close): a pooled keep-alive connection survives a NetworkPolicy
        # change (the k3s policy controller accepts ESTABLISHED traffic first), so nef_reachable would report a NEF that
        # no new connection can reach (live finding of the E2E run 20261021T223511Z). The AF makes few requests.
        try:
            resp = self.http.request(method, url, json=body, timeout=self.timeout, headers={'Connection': 'close'})
        except (requests.Timeout, requests.ConnectionError) as exc:
            raise NefUnknown(type(exc).__name__) from exc
        try:
            payload = resp.json() if resp.content else None
        except ValueError:
            payload = None
        if resp.status_code >= 400:
            raise NefError(resp.status_code, payload)
        return resp.status_code, payload, resp.headers.get('Location')

    @staticmethod
    def sub_id(self_link):
        if not self_link or '/subscriptions/' not in self_link:
            return None
        return self_link.rstrip('/').rsplit('/', 1)[-1]

    def list(self):
        """Every subscription of this AF; [] when the NEF does not know the AF yet (its 404 'AF is not found')."""
        try:
            return self._call('GET', self.base)[1] or []
        except NefError as exc:
            if exc.status == 404:
                return []
            raise

    def create(self, body):
        return self._call('POST', self.base, body)

    def get(self, sub_id):
        return self._call('GET', '%s/%s' % (self.base, sub_id))[1]

    def replace(self, sub_id, body):
        return self._call('PUT', '%s/%s' % (self.base, sub_id), body)

    def delete(self, sub_id):
        return self._call('DELETE', '%s/%s' % (self.base, sub_id))


class ProbeClient:
    def __init__(self, token, timeout, session=None):
        self.token = token
        self.timeout = timeout
        self.http = session or requests.Session()

    def lease(self, hostport, ttl_s):
        """True only when the probe confirmed the lease (HTTP 200); no token, an error or a refusal is False."""
        if not self.token:
            return False
        try:
            resp = self.http.put('http://%s/v1/demand' % hostport, json={'ttl_s': int(ttl_s)},
                                 headers={'Authorization': 'Bearer ' + self.token}, timeout=self.timeout)
        except requests.RequestException:
            return False
        return resp.status_code == 200


class AnalyticsClient:
    PATHS = ('/v1/steering/sessions', '/v1/steering/path', '/v1/steering/slice-rtt', '/v1/steering/topology')

    def __init__(self, base_url, timeout, session=None):
        self.base = base_url.rstrip('/')
        self.timeout = timeout
        self.http = session or requests.Session()

    def get(self, path, **params):
        if path not in self.PATHS:
            raise ValueError('path not allowed')
        try:
            resp = self.http.get(self.base + path, params=dict(params, core='free5gc'), timeout=self.timeout)
        except requests.RequestException as exc:
            raise AnalyticsUnavailable(type(exc).__name__) from exc
        if resp.status_code != 200:
            raise AnalyticsUnavailable('HTTP %d' % resp.status_code)
        try:
            body = resp.json()
        except ValueError as exc:
            raise AnalyticsUnavailable('malformed JSON') from exc
        if not isinstance(body, dict) or 'data' not in body:
            raise AnalyticsUnavailable('unexpected envelope')
        return body
