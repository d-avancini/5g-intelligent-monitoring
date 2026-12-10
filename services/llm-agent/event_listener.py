"""Persistent MCP subscription listener and automatic event analysis (services/README.md, "Listener and automatic analyses").

    connect (MCP Streamable HTTP, 2026-07-28) -> subscriptions/listen resource_subscriptions=['5g://network/events']
    -> wait for the acknowledgement -> catch-up: resources/read 5g://network/events?after_sequence=<cursor> (pages)
    -> every notifications/resources/updated: the same read again (the notification carries no data)
    -> each new event: recorded `queued` (event_id unique) -> bounded queue -> worker(s), in sequence order:
       claim (queued -> running) -> deterministic allow-listed question (event_prompt) -> Agent.answer(), exactly
       the read-only flow of a manual question -> outcome recorded (answered | failed | discarded) and the cursor
       advanced in the same transaction -> SSE.

Delivery is at-least-once: a dropped stream, a restart or a duplicate notification only causes re-reads; the event_id
primary key and the atomic claim make the processing idempotent, and a terminal analysis is never run again (no
second model call). An analysis interrupted by a restart is queued again. Transient failures (MCP, model provider,
timeouts) are retried up to SUBSCRIPTION_MAX_RETRIES with exponential backoff, without blocking later events; a
permanent failure is recorded `failed` and the next events go on. Reconnection: exponential backoff with jitter.
Nothing here can act: the agent's tools are read-only and automatic_execution is always false.
"""
import asyncio
import json
import logging
import random
import time
from datetime import datetime, timezone

import event_prompt
import telemetry
from errors import AgentError
from event_store import StoreUnavailable

log = logging.getLogger('llm-agent.subscription')

EVENTS_URI = '5g://network/events'
AFTER_URI = '5g://network/events?after_sequence=%d'
STATES = ('disabled', 'connecting', 'connected', 'reconnecting', 'error')
TRANSIENT = ('mcp_unavailable', 'mcp_protocol_error', 'model_unavailable', 'model_rate_limited', 'model_timeout', 'model_bad_response',
             'timeout', 'internal', 'store_unavailable')
MAX_CATCH_UP_PAGES = 200


def _utc(epoch=None):
    return datetime.fromtimestamp(time.time() if epoch is None else epoch, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _epoch(iso):
    try:
        return datetime.strptime(iso, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _category(exc):
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    if isinstance(exc, AgentError):
        return exc.category
    name = type(exc).__name__
    if name in ('SubscriptionLost',):
        return 'subscription_lost'
    if name in ('ListenNotSupportedError',):
        return 'listen_not_supported'
    if 'Timeout' in name:
        return 'timeout'
    if name in ('ConnectError', 'ConnectTimeout', 'RemoteProtocolError', 'ReadError', 'OSError', 'ConnectionError'):
        return 'mcp_unavailable'
    if name == 'MCPError':
        return 'mcp_error'
    return 'mcp_unavailable'


class ChangeNotifier:
    """Wakes every SSE stream when an analysis row changed (in-process broadcast; the stream re-reads the store)."""

    def __init__(self):
        self._event = asyncio.Event()

    def notify(self):
        self._event.set()
        self._event = asyncio.Event()

    async def wait(self, timeout):
        ev = self._event
        try:
            await asyncio.wait_for(ev.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False


class EventListener:
    def __init__(self, cfg, agent, store, gateway, clock=time.time, rand=random.random):
        self.cfg, self.agent, self.store, self.gateway = cfg, agent, store, gateway
        self.clock, self.rand = clock, rand
        self.notifier = ChangeNotifier()
        self.queue = asyncio.Queue(maxsize=cfg.subscription_queue_size)
        self._pending = set()            # event_ids currently in the in-memory queue or being processed
        self._tasks = []
        self._retries = set()            # pending retry timers (each removes itself when done)
        self._stop = asyncio.Event()
        self.read_cursor = 0
        self.status = {'enabled': cfg.subscription_enabled, 'state': 'connecting' if cfg.subscription_enabled else 'disabled',
                       'resource': EVENTS_URI, 'last_connected_at': None, 'last_reconnect_at': None, 'last_notification_at': None,
                       'reconnect_count': 0, 'notifications_received': 0, 'consecutive_failures': 0, 'next_retry_in_seconds': None,
                       'last_error_category': None, 'latest_sequence_seen': None, 'journal_gap_detected': False,
                       'last_analysis_delay_seconds': None, 'in_progress': 0}
        self._set_state(self.status['state'])

    # ------------------------------------------------------------------------------------------ lifecycle
    async def start(self):
        if not self.cfg.subscription_enabled:
            return
        recovered = self.store.recover_interrupted()
        if recovered:
            log.info(json.dumps({'event': 'subscription_recovered', 'requeued': recovered}))
        self.read_cursor = self.store.cursor()
        for _ in range(self.cfg.subscription_max_concurrency):
            self._tasks.append(asyncio.create_task(self._worker(), name='event-analysis-worker'))
        self._tasks.append(asyncio.create_task(self._replay_queued(), name='event-analysis-replay'))
        self._tasks.append(asyncio.create_task(self._listen_loop(), name='event-subscription'))

    async def stop(self):
        self._stop.set()
        tasks = self._tasks + list(self._retries)
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await asyncio.wait_for(t, 5)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        self._tasks = []
        self._retries.clear()
        # an analysis cancelled mid-way is `running` in the store: the next start queues it again (at-least-once)

    async def _sleep(self, seconds):
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=max(0.0, seconds))
        except asyncio.TimeoutError:
            pass

    def _set_state(self, state):
        self.status['state'] = state
        for s in STATES:
            telemetry.SUBSCRIPTION_STATE.labels(state=s).set(1 if s == state else 0)
        self.notifier.notify()               # the SSE streams push the new subscription status

    # ------------------------------------------------------------------------------------------ subscription
    def reconnect_delay(self, attempt):
        """Exponential backoff with jitter: base * 2^(attempt-1), capped, times a factor in [0.5, 1)."""
        base = min(self.cfg.subscription_reconnect_max_seconds, self.cfg.subscription_reconnect_min_seconds * (2 ** max(0, attempt - 1)))
        return base * (0.5 + self.rand() / 2)

    async def _listen_loop(self):
        attempt = 0
        while not self._stop.is_set():
            try:
                async with self.gateway.subscription(EVENTS_URI) as (client, sub):
                    if attempt or self.status['last_connected_at']:
                        self.status['reconnect_count'] += 1
                        self.status['last_reconnect_at'] = _utc()
                        telemetry.SUBSCRIPTION_RECONNECTS.inc()
                    attempt = 0
                    self.status.update(last_connected_at=_utc(), consecutive_failures=0, next_retry_in_seconds=None)
                    self._set_state('connected')
                    log.info(json.dumps({'event': 'subscription_connected', 'resource': EVENTS_URI,
                                         'honored': list(sub.honored.resource_subscriptions or [])}))
                    await self._catch_up(client)
                    async for _event in sub:      # ResourceUpdated(uri=5g://network/events): re-read, never trust a payload
                        self.status['notifications_received'] += 1
                        self.status['last_notification_at'] = _utc()
                        telemetry.SUBSCRIPTION_NOTIFICATIONS.inc()
                        await self._catch_up(client)
                    raise ConnectionError('listen stream closed by the server')
            except asyncio.CancelledError:
                raise
            except BaseException as exc:      # noqa: B036 -- anyio groups; cancellation re-raised above
                if self._stop.is_set():
                    break
                category = _category(exc)
                attempt += 1
                delay = self.reconnect_delay(attempt)
                self.status.update(consecutive_failures=attempt, last_error_category=category, next_retry_in_seconds=round(delay, 1))
                self._set_state('error' if category == 'listen_not_supported' else 'reconnecting')
                telemetry.SUBSCRIPTION_CONNECT_FAILURES.labels(category=category).inc()
                log.warning(json.dumps({'event': 'subscription_lost', 'category': category, 'attempt': attempt,
                                        'retry_in_seconds': round(delay, 1)}))
                self.notifier.notify()
                await self._sleep(delay)
                if not self._stop.is_set():
                    self._set_state('connecting')

    async def _catch_up(self, client):
        """Reads every event after the read cursor, page by page, and records/queues the new ones (sequence order)."""
        for _ in range(MAX_CATCH_UP_PAGES):
            text = (await client.read_resource(AFTER_URI % self.read_cursor)).contents[0].text
            page = json.loads(text)
            self.status['latest_sequence_seen'] = page.get('latest_sequence')
            if page.get('cursor_ahead'):
                # the journal is not the one the cursor refers to (recreated analytics database): start again from 0;
                # event_ids already analysed are never analysed twice
                log.error(json.dumps({'event': 'journal_cursor_ahead', 'cursor': self.read_cursor, 'latest_sequence': page.get('latest_sequence')}))
                telemetry.JOURNAL_ANOMALIES.labels(kind='cursor_ahead').inc()
                self.status['last_error_category'] = 'journal_reset'
                self.read_cursor = 0
                self.store.set_cursor(0)
                continue
            if page.get('gap'):
                self.status['journal_gap_detected'] = True
                telemetry.JOURNAL_ANOMALIES.labels(kind='gap').inc()
                log.warning(json.dumps({'event': 'journal_gap', 'cursor': self.read_cursor,
                                        'oldest_retained_sequence': page.get('oldest_retained_sequence')}))
            for ev in sorted(page.get('events') or [], key=lambda e: e.get('sequence') or 0):
                await self._accept(ev)
                self.read_cursor = max(self.read_cursor, int(ev.get('sequence') or 0))
            if not page.get('has_more'):
                return
        log.warning(json.dumps({'event': 'catch_up_truncated', 'pages': MAX_CATCH_UP_PAGES}))

    async def _accept(self, ev):
        if not isinstance(ev, dict) or not ev.get('event_id') or not isinstance(ev.get('sequence'), int):
            return
        rec, created = self.store.enqueue(ev)
        telemetry.EVENTS_RECEIVED.labels(event_type=ev.get('event_type') or 'unknown', outcome='new' if created else 'duplicate').inc()
        if created:
            log.info(json.dumps({'event': 'event_received', 'event_id': ev['event_id'], 'sequence': ev['sequence'],
                                 'event_type': ev.get('event_type'), 'incident_id': ev.get('incident_id'), 'core': ev.get('core')}))
            self.notifier.notify()
        if rec['analysis_status'] == 'queued':
            await self._enqueue(rec['event_id'])

    async def _enqueue(self, event_id):
        if event_id in self._pending:
            return
        self._pending.add(event_id)
        await self.queue.put(event_id)            # bounded: blocks the catch-up when full (backpressure, nothing lost)
        telemetry.EVENT_QUEUE_DEPTH.set(self.queue.qsize())

    async def _replay_queued(self):
        """Events recorded `queued` by a previous process (or re-queued after a restart) are processed first."""
        try:
            for event_id in self.store.queued():
                await self._enqueue(event_id)
        except StoreUnavailable as exc:
            log.error(json.dumps({'event': 'replay_failed', 'detail': str(exc)[:200]}))

    async def _retry_later(self, event_id, delay):
        await self._sleep(delay)
        if not self._stop.is_set():
            self._pending.discard(event_id)
            await self._enqueue(event_id)

    # ------------------------------------------------------------------------------------------ processing
    async def _worker(self):
        while not self._stop.is_set():
            event_id = await self.queue.get()
            telemetry.EVENT_QUEUE_DEPTH.set(self.queue.qsize())
            retry = False
            try:
                self.status['in_progress'] += 1
                retry = await self.process(event_id)
            except StoreUnavailable as exc:
                log.error(json.dumps({'event': 'analysis_store_unavailable', 'detail': str(exc)[:200]}))
            except Exception:
                log.exception('unexpected failure while processing an event')
            finally:
                self.status['in_progress'] -= 1
                if not retry:
                    self._pending.discard(event_id)
                self.queue.task_done()

    async def process(self, event_id):
        """Processes one queued event. Returns True when a retry was scheduled (the event stays pending)."""
        rec = self.store.claim(event_id)
        if rec is None:
            return False                                   # already running elsewhere or terminal: no second model call
        self.notifier.notify()
        etype = rec['event_type']
        started = time.monotonic()
        observed = _epoch(rec.get('event_observed_at'))
        if self.cfg.subscription_max_event_age_seconds and observed is not None and \
                self.clock() - observed > self.cfg.subscription_max_event_age_seconds:
            return self._finish(rec, 'discarded', None, 'event_too_old', started)
        event = {'event_id': rec['event_id'], 'event_type': etype, 'incident_id': rec['incident_id'], 'core': rec['core'],
                 'network_function': rec['network_function'], 'severity': rec['severity'], 'status': rec['status'],
                 'previous_status': rec['previous_status'], 'observed_at': rec['event_observed_at']}
        try:
            question, core, window = event_prompt.build_question(event)
        except event_prompt.InvalidEvent as exc:
            log.warning(json.dumps({'event': 'event_discarded', 'event_id': rec['event_id'], 'reason': str(exc)}))
            return self._finish(rec, 'discarded', None, 'invalid_event', started)
        try:
            resp = await asyncio.wait_for(self.agent.answer(question, core, window, trigger='event'), timeout=self.cfg.subscription_analysis_timeout_seconds)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            return self._failure(rec, 'timeout', started)
        except AgentError as err:
            return self._failure(rec, err.category, started)
        except Exception:
            log.exception('automatic analysis failed unexpectedly')
            return self._failure(rec, 'internal', started)
        if resp.get('status') == 'answered':
            return self._finish(rec, 'answered', resp, None, started)
        # refused / clarification_needed are not analyses: recorded as failed, never retried (deterministic outcomes)
        category = resp.get('status') if resp.get('status') in ('refused', 'clarification_needed') else \
            ((resp.get('error') or {}).get('category') or 'not_answered')
        return self._finish(rec, 'failed', resp, category, started)

    def _failure(self, rec, category, started):
        if category in TRANSIENT and rec['attempt_count'] <= self.cfg.subscription_max_retries:
            delay = min(self.cfg.subscription_retry_backoff_max_seconds,
                        self.cfg.subscription_retry_backoff_seconds * (2 ** max(0, rec['attempt_count'] - 1)))
            self.store.requeue(rec['event_id'], category)
            telemetry.EVENT_ANALYSIS_RETRIES.labels(category=category).inc()
            log.warning(json.dumps({'event': 'analysis_retry', 'event_id': rec['event_id'], 'category': category,
                                    'attempt': rec['attempt_count'], 'retry_in_seconds': delay}))
            self.notifier.notify()
            task = asyncio.create_task(self._retry_later(rec['event_id'], delay), name='event-analysis-retry')
            self._retries.add(task)
            task.add_done_callback(self._retries.discard)
            return True
        return self._finish(rec, 'failed', None, category, started)

    def _finish(self, rec, status, resp, category, started):
        result = None
        if resp is not None:
            result = {'request_id': resp.get('request_id'), 'answer': resp.get('answer'), 'confidence': resp.get('confidence'),
                      'observed_facts': resp.get('observed_facts'), 'interpretation': resp.get('interpretation'),
                      'hypotheses': resp.get('hypotheses'), 'evidence': resp.get('evidence'), 'limitations': resp.get('limitations'),
                      'operational_guidance': resp.get('recommendations'), 'tools_used': resp.get('tools_used'),
                      'grounding': resp.get('grounding'), 'unavailable_sources': resp.get('unavailable_sources'),
                      'model': ((resp.get('model') or {}).get('name') if isinstance(resp.get('model'), dict) else resp.get('model'))}
        done, cursor = self.store.complete(rec['event_id'], status, result, category)
        elapsed = time.monotonic() - started
        observed, completed = _epoch(done.get('event_observed_at')), _epoch(done.get('completed_at'))
        if observed is not None and completed is not None:
            self.status['last_analysis_delay_seconds'] = round(completed - observed, 1)
            telemetry.EVENT_ANALYSIS_LAG.set(completed - observed)
        telemetry.EVENT_ANALYSES.labels(event_type=rec['event_type'], outcome=status).inc()
        telemetry.EVENT_ANALYSIS_DURATION.observe(elapsed)
        log.info(json.dumps({'event': 'event_analysis', 'event_id': rec['event_id'], 'sequence': rec['sequence'], 'event_type': rec['event_type'],
                             'analysis_status': status, 'error_category': category, 'request_id': (result or {}).get('request_id'),
                             'confidence': (result or {}).get('confidence'), 'attempt': rec['attempt_count'], 'cursor': cursor,
                             'duration_s': round(elapsed, 1), 'trigger_source': event_prompt.TRIGGER_SOURCE, 'automatic_execution': False}))
        self.notifier.notify()
        return False

    # ------------------------------------------------------------------------------------------ status
    def public_status(self):
        out = dict(self.status)
        out['queue_depth'] = self.queue.qsize()
        out['automatic_execution'] = False
        out['trigger_source'] = event_prompt.TRIGGER_SOURCE
        out['model_configured'] = self.cfg.model_configured
        try:
            st = self.store.state()
            out.update(store='available', cursor=st['cursor'], counts=st['counts'], last_event=st['last_event'])
        except StoreUnavailable as exc:
            out.update(store='unavailable', store_error=str(exc)[:200], cursor=None, counts={}, last_event=None)
        return out
