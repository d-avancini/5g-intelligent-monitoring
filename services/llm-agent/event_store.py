"""Persistent automatic event analyses (services/README.md, "Listener and automatic analyses").

SQLite on the llm-agent's own PVC (never a Core Network or analytics database): WAL journal, busy timeout, schema
migrations keyed by `PRAGMA user_version` (a database written by a NEWER schema is refused), every write in one
`BEGIN IMMEDIATE` transaction under one lock.

One row per journal event (`event_id` is the PRIMARY KEY: an event delivered twice -- at-least-once delivery,
catch-up after a reconnection, a restart -- is recorded once). Lifecycle of a row:
    queued -> running -> answered | failed | discarded          (terminal states are never left)
    running -> queued                                          (retry of a transient failure, or a restart)
`claim()` moves queued -> running atomically, so two processes never analyse the same event. Every insert/update
takes the next value of a global `change_seq`, stored on the row: the SSE stream sends rows with change_seq greater
than the client's Last-Event-ID, so a reconnecting browser receives each changed card once, in its latest state.

The cursor of the subscription (`subscription_state.cursor`) is the highest journal sequence S such that every event
read with sequence <= S has a terminal outcome; it is written in the same transaction as the outcome.
"""
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone

SCHEMA_VERSION = 1
STATUSES = ('queued', 'running', 'answered', 'failed', 'discarded')
TERMINAL = ('answered', 'failed', 'discarded')
EVENT_TYPES = ('incident.opened', 'incident.resolved')
JSON_FIELDS = ('observed_facts', 'interpretation', 'hypotheses', 'evidence', 'limitations', 'operational_guidance', 'tools_used',
               'grounding', 'unavailable_sources')
FILTERS = ('core', 'network_function', 'severity', 'event_type', 'analysis_status', 'incident_id')

MIGRATIONS = [
    (1, [
        """CREATE TABLE event_analyses (
             event_id TEXT PRIMARY KEY,
             sequence INTEGER NOT NULL,
             event_type TEXT NOT NULL CHECK (event_type IN ('incident.opened','incident.resolved')),
             incident_id TEXT,
             incident_type TEXT,
             occurrence INTEGER,
             core TEXT,
             network_function TEXT,
             severity TEXT,
             status TEXT,
             previous_status TEXT,
             event_observed_at TEXT,
             analysis_status TEXT NOT NULL CHECK (analysis_status IN ('queued','running','answered','failed','discarded')),
             request_id TEXT,
             answer TEXT,
             confidence TEXT,
             observed_facts TEXT NOT NULL DEFAULT '[]',
             interpretation TEXT NOT NULL DEFAULT '[]',
             hypotheses TEXT NOT NULL DEFAULT '[]',
             evidence TEXT NOT NULL DEFAULT '[]',
             limitations TEXT NOT NULL DEFAULT '[]',
             operational_guidance TEXT NOT NULL DEFAULT '[]',
             tools_used TEXT NOT NULL DEFAULT '[]',
             grounding TEXT NOT NULL DEFAULT '{}',
             unavailable_sources TEXT NOT NULL DEFAULT '[]',
             model TEXT,
             attempt_count INTEGER NOT NULL DEFAULT 0,
             created_at TEXT NOT NULL,
             started_at TEXT,
             completed_at TEXT,
             updated_at TEXT NOT NULL,
             error_category TEXT,
             trigger_source TEXT NOT NULL DEFAULT 'mcp_subscription' CHECK (trigger_source = 'mcp_subscription'),
             automatic_execution INTEGER NOT NULL DEFAULT 0 CHECK (automatic_execution = 0),
             change_seq INTEGER NOT NULL,
             completed_epoch REAL)""",
        'CREATE INDEX ix_analyses_sequence ON event_analyses(sequence)',
        'CREATE INDEX ix_analyses_status_sequence ON event_analyses(analysis_status, sequence)',
        'CREATE INDEX ix_analyses_change ON event_analyses(change_seq)',
        'CREATE INDEX ix_analyses_incident ON event_analyses(incident_id, sequence)',
        'CREATE INDEX ix_analyses_completed ON event_analyses(completed_epoch)',
        'CREATE TABLE subscription_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)',
        "INSERT INTO subscription_state (key, value) VALUES ('cursor', '0'), ('change_seq', '0')",
    ]),
]


class StoreUnavailable(Exception):
    """The analyses store cannot be used (not configured, not writable, corrupted, newer schema)."""


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class EventAnalysisStore:
    def __init__(self, path, retention_days=30, busy_timeout_s=5.0, clock=time.time):
        self.path = path
        self.retention_days = retention_days
        self.busy_timeout_s = busy_timeout_s
        self.clock = clock
        self.lock = threading.Lock()
        self._conn = None
        self.error = None

    # ------------------------------------------------------------------------------------------ connection
    def open(self):
        with self.lock:
            if self._conn is not None:
                return
            if not self.path:
                raise StoreUnavailable('event analyses store not configured (EVENT_ANALYSES_DB_PATH empty)')
            try:
                d = os.path.dirname(self.path)
                if d:
                    os.makedirs(d, exist_ok=True)
                conn = sqlite3.connect(self.path, timeout=self.busy_timeout_s, isolation_level=None, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute('PRAGMA busy_timeout=%d' % int(self.busy_timeout_s * 1000))
                if self.path != ':memory:':
                    conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('PRAGMA synchronous=NORMAL')
                if conn.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise StoreUnavailable('event analyses database failed PRAGMA quick_check')
                self._migrate(conn)
            except sqlite3.Error as exc:
                self.error = 'sqlite: %s' % exc
                raise StoreUnavailable(self.error) from None
            except OSError as exc:
                self.error = 'storage: %s' % exc
                raise StoreUnavailable(self.error) from None
            except StoreUnavailable as exc:
                self.error = str(exc)
                raise
            self._conn, self.error = conn, None

    @staticmethod
    def _migrate(conn):
        current = conn.execute('PRAGMA user_version').fetchone()[0]
        if current > SCHEMA_VERSION:
            raise StoreUnavailable('event analyses schema v%d is newer than this code (v%d): refusing to use it' % (current, SCHEMA_VERSION))
        for version, statements in MIGRATIONS:
            if version <= current:
                continue
            conn.execute('BEGIN IMMEDIATE')
            try:
                for stmt in statements:
                    conn.execute(stmt)
                conn.execute('PRAGMA user_version=%d' % version)
                conn.execute('COMMIT')
            except sqlite3.Error:
                conn.execute('ROLLBACK')
                raise

    def close(self):
        with self.lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def schema_version(self):
        return self._run(lambda c: c.execute('PRAGMA user_version').fetchone()[0])

    def _run(self, fn, write=False):
        if self._conn is None:
            self.open()
        with self.lock:
            conn = self._conn
            if conn is None:
                raise StoreUnavailable(self.error or 'event analyses store closed')
            try:
                if write:
                    conn.execute('BEGIN IMMEDIATE')
                try:
                    out = fn(conn)
                    if write:
                        conn.execute('COMMIT')
                    return out
                except Exception:
                    if write:
                        conn.execute('ROLLBACK')
                    raise
            except sqlite3.Error as exc:
                self.error = 'sqlite: %s' % exc
                raise StoreUnavailable(self.error) from None

    @staticmethod
    def _next_change(conn):
        conn.execute("UPDATE subscription_state SET value = CAST(value AS INTEGER) + 1 WHERE key='change_seq'")
        return int(conn.execute("SELECT value FROM subscription_state WHERE key='change_seq'").fetchone()[0])

    @staticmethod
    def _advance_cursor(conn):
        """cursor = highest S with every recorded event <= S terminal (never moves backwards)."""
        first_open = conn.execute("SELECT MIN(sequence) FROM event_analyses WHERE analysis_status IN ('queued','running')").fetchone()[0]
        if first_open is None:
            top = conn.execute('SELECT MAX(sequence) FROM event_analyses').fetchone()[0] or 0
        else:
            top = first_open - 1
        cur = int(conn.execute("SELECT value FROM subscription_state WHERE key='cursor'").fetchone()[0])
        if top > cur:
            conn.execute("UPDATE subscription_state SET value=? WHERE key='cursor'", (str(top),))
            return top
        return cur

    # ------------------------------------------------------------------------------------------ writes
    def enqueue(self, event):
        """Records a journal event as queued. Returns (record, created): created=False when the event_id is already
        known (duplicate delivery) -- the existing row is returned unchanged, whatever its state."""
        now = self.clock()

        def apply(conn):
            row = conn.execute('SELECT * FROM event_analyses WHERE event_id=?', (event['event_id'],)).fetchone()
            if row is not None:
                return self._public(row), False
            seq = self._next_change(conn)
            conn.execute(
                """INSERT INTO event_analyses (event_id, sequence, event_type, incident_id, incident_type, occurrence, core,
                     network_function, severity, status, previous_status, event_observed_at, analysis_status, created_at,
                     updated_at, change_seq) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?)""",
                (event['event_id'], event['sequence'], event['event_type'], event.get('incident_id'), event.get('incident_type'),
                 event.get('occurrence'), event.get('core'), event.get('network_function'), event.get('severity'), event.get('status'),
                 event.get('previous_status'), event.get('observed_at'), _iso(now), _iso(now), seq))
            return self._public(conn.execute('SELECT * FROM event_analyses WHERE event_id=?', (event['event_id'],)).fetchone()), True
        return self._run(apply, write=True)

    def claim(self, event_id):
        """queued -> running atomically; returns the record, or None if it was not queued (already taken or done)."""
        now = self.clock()

        def apply(conn):
            seq = self._next_change(conn)
            cur = conn.execute("""UPDATE event_analyses SET analysis_status='running', attempt_count=attempt_count+1, started_at=?,
                                    updated_at=?, change_seq=? WHERE event_id=? AND analysis_status='queued'""",
                               (_iso(now), _iso(now), seq, event_id))
            if cur.rowcount != 1:
                raise _NotClaimed()
            return self._public(conn.execute('SELECT * FROM event_analyses WHERE event_id=?', (event_id,)).fetchone())
        try:
            return self._run(apply, write=True)
        except _NotClaimed:
            return None

    def requeue(self, event_id, error_category):
        """running -> queued (a transient failure that will be retried)."""
        now = self.clock()

        def apply(conn):
            seq = self._next_change(conn)
            conn.execute("""UPDATE event_analyses SET analysis_status='queued', error_category=?, updated_at=?, change_seq=?
                            WHERE event_id=? AND analysis_status='running'""", (error_category, _iso(now), seq, event_id))
        self._run(apply, write=True)

    def complete(self, event_id, analysis_status, result=None, error_category=None):
        """Terminal outcome (answered | failed | discarded) and the cursor, in one transaction. A row already terminal is
        never changed (returns its current record)."""
        if analysis_status not in TERMINAL:
            raise ValueError('not a terminal status: %r' % analysis_status)
        now = self.clock()
        result = result or {}

        def apply(conn):
            row = conn.execute('SELECT * FROM event_analyses WHERE event_id=?', (event_id,)).fetchone()
            if row is None:
                raise StoreUnavailable('unknown event_id %s' % event_id)
            if row['analysis_status'] in TERMINAL:
                return self._public(row), self._advance_cursor(conn)
            seq = self._next_change(conn)
            values = {f: json.dumps(result.get(f) if result.get(f) is not None else ({} if f == 'grounding' else []), sort_keys=True)
                      for f in JSON_FIELDS}
            conn.execute(
                """UPDATE event_analyses SET analysis_status=?, request_id=?, answer=?, confidence=?, observed_facts=?, interpretation=?,
                     hypotheses=?, evidence=?, limitations=?, operational_guidance=?, tools_used=?, grounding=?, unavailable_sources=?,
                     model=?, completed_at=?, completed_epoch=?, updated_at=?, error_category=?, change_seq=? WHERE event_id=?""",
                (analysis_status, result.get('request_id'), result.get('answer'), result.get('confidence'), values['observed_facts'],
                 values['interpretation'], values['hypotheses'], values['evidence'], values['limitations'],
                 values['operational_guidance'], values['tools_used'], values['grounding'], values['unavailable_sources'],
                 result.get('model'), _iso(now), now, _iso(now), error_category, seq, event_id))
            cursor = self._advance_cursor(conn)
            return self._public(conn.execute('SELECT * FROM event_analyses WHERE event_id=?', (event_id,)).fetchone()), cursor
        return self._run(apply, write=True)

    def recover_interrupted(self):
        """At start-up: an analysis left `running` by a previous process is queued again (at-least-once). Returns the
        number of rows recovered."""
        now = self.clock()

        def apply(conn):
            rows = conn.execute("SELECT event_id FROM event_analyses WHERE analysis_status='running'").fetchall()
            for r in rows:
                seq = self._next_change(conn)
                conn.execute("""UPDATE event_analyses SET analysis_status='queued', error_category='interrupted', updated_at=?, change_seq=?
                                WHERE event_id=?""", (_iso(now), seq, r['event_id']))
            return len(rows)
        return self._run(apply, write=True)

    def set_cursor(self, value):
        def apply(conn):
            conn.execute("UPDATE subscription_state SET value=? WHERE key='cursor'", (str(int(value)),))
        self._run(apply, write=True)

    def purge(self, now=None):
        """Retention: terminal analyses completed more than `retention_days` ago are deleted (the cursor is kept)."""
        now = self.clock() if now is None else now
        cutoff = now - self.retention_days * 86400

        def apply(conn):
            return conn.execute("DELETE FROM event_analyses WHERE analysis_status IN ('answered','failed','discarded') "
                                'AND completed_epoch < ?', (cutoff,)).rowcount
        return self._run(apply, write=True)

    # ------------------------------------------------------------------------------------------ reads
    def get(self, event_id):
        def read(conn):
            row = conn.execute('SELECT * FROM event_analyses WHERE event_id=?', (event_id,)).fetchone()
            return None if row is None else self._public(row)
        return self._run(read)

    def queued(self, limit=1000):
        def read(conn):
            return [r['event_id'] for r in conn.execute("SELECT event_id FROM event_analyses WHERE analysis_status='queued' "
                                                        'ORDER BY sequence LIMIT ?', (int(limit),)).fetchall()]
        return self._run(read)

    def list(self, filters=None, limit=50):
        filters = {k: v for k, v in (filters or {}).items() if k in FILTERS and v}

        def read(conn):
            q, args = 'SELECT * FROM event_analyses WHERE 1=1', []
            for k, v in filters.items():
                q += ' AND %s=?' % k            # k is one of FILTERS (closed list), never caller text
                args.append(v)
            q += ' ORDER BY sequence DESC LIMIT ?'
            args.append(int(limit))
            return [self._public(r) for r in conn.execute(q, args).fetchall()]
        return self._run(read)

    def changes_after(self, change_seq, limit=200):
        def read(conn):
            return [self._public(r) for r in conn.execute('SELECT * FROM event_analyses WHERE change_seq > ? ORDER BY change_seq LIMIT ?',
                                                         (int(change_seq), int(limit))).fetchall()]
        return self._run(read)

    def snapshot(self, limit=100):
        """(rows, change_seq) read together: the `limit` most recent rows by sequence, in change_seq order, and the global
        change counter at that instant -- the starting point of an SSE stream without Last-Event-ID."""
        def read(conn):
            rows = conn.execute('SELECT * FROM event_analyses ORDER BY sequence DESC LIMIT ?', (int(limit),)).fetchall()
            seq = int(conn.execute("SELECT value FROM subscription_state WHERE key='change_seq'").fetchone()[0])
            return sorted((self._public(r) for r in rows), key=lambda r: r['change_seq']), seq
        return self._run(read)

    def state(self):
        def read(conn):
            st = {r['key']: r['value'] for r in conn.execute('SELECT key, value FROM subscription_state').fetchall()}
            counts = {r[0]: r[1] for r in conn.execute('SELECT analysis_status, COUNT(*) FROM event_analyses GROUP BY analysis_status')}
            last = conn.execute('SELECT event_id, sequence, event_observed_at, completed_at FROM event_analyses '
                                'ORDER BY sequence DESC LIMIT 1').fetchone()
            return {'cursor': int(st.get('cursor', 0)), 'change_seq': int(st.get('change_seq', 0)), 'counts': counts,
                    'last_event': dict(last) if last else None}
        return self._run(read)

    def cursor(self):
        return self.state()['cursor']

    @staticmethod
    def _public(row):
        out = {k: row[k] for k in row.keys() if k not in JSON_FIELDS and k not in ('automatic_execution', 'completed_epoch')}
        for f in JSON_FIELDS:
            out[f] = json.loads(row[f])
        out['automatic_execution'] = False
        return out


class _NotClaimed(Exception):
    pass
