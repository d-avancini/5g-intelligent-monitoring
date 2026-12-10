"""Short-TTL cache, concurrent-request de-duplication and a per-backend circuit breaker (Phase 9).

Everything here is process-local, in memory, with no external dependency -- appropriate for a service
that must never hold telemetry longer than a request needs it (Phase 9: "non deve scaricare grandi
quantità di telemetria").
"""
import threading
import time


class TTLCache:
    """Small cache with a short TTL, used to fold identical concurrent requests (e.g. two /v1/kpis
    calls landing in the same second) into one backend call, and to skip re-querying a backend for the
    same query within the TTL window."""

    def __init__(self, ttl_seconds=5.0):
        self.ttl = float(ttl_seconds)
        self._store = {}          # key -> (expires_at, value)
        self._inflight = {}       # key -> threading.Event (result stashed in _store once the leader finishes)
        self._lock = threading.Lock()

    def get_or_compute(self, key, compute):
        """Runs `compute()` at most once per key per TTL window; concurrent callers for the same key wait
        for the first one instead of issuing their own backend call (request de-duplication)."""
        now = time.monotonic()
        with self._lock:
            hit = self._store.get(key)
            if hit and hit[0] > now:
                return hit[1]
            event = self._inflight.get(key)
            if event is None:
                event = threading.Event()
                self._inflight[key] = event
                leader = True
            else:
                leader = False
        if not leader:
            event.wait(timeout=30)
            with self._lock:
                hit = self._store.get(key)
            if hit:
                return hit[1]
            # the leader raised before storing a result: fall through and compute it ourselves
        try:
            value = compute()
        except Exception:
            with self._lock:
                self._inflight.pop(key, None)
            if leader:
                event.set()
            raise
        with self._lock:
            self._store[key] = (time.monotonic() + self.ttl, value)
            self._inflight.pop(key, None)
        if leader:
            event.set()
        return value

    def clear(self):
        with self._lock:
            self._store.clear()
            self._inflight.clear()


class CircuitBreaker:
    """Simple consecutive-failure breaker per backend: after `failure_threshold` failures in a row the
    breaker stays 'open' (calls are short-circuited) for `reset_seconds`, so a downed backend does not
    make every request pay its full timeout. A success at any point resets the failure count."""

    def __init__(self, failure_threshold=3, reset_seconds=15.0):
        self.failure_threshold = failure_threshold
        self.reset_seconds = reset_seconds
        self._failures = 0
        self._opened_at = None
        self._lock = threading.Lock()

    def allow(self):
        with self._lock:
            if self._opened_at is None:
                return True
            if time.monotonic() - self._opened_at >= self.reset_seconds:
                self._opened_at = None   # half-open: let the next call probe the backend
                return True
            return False

    def record_success(self):
        with self._lock:
            self._failures = 0
            self._opened_at = None

    def record_failure(self):
        with self._lock:
            self._failures += 1
            if self._failures >= self.failure_threshold and self._opened_at is None:
                self._opened_at = time.monotonic()

    @property
    def is_open(self):
        with self._lock:
            return self._opened_at is not None
