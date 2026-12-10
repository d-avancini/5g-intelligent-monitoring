"""Persistent incident history (services/README.md).

SQLite in the analytics-service's own PVC -- never a Core Network database. One writer: the Deployment runs
one replica with strategy Recreate, and every write in this process goes through one lock and one
`BEGIN IMMEDIATE` transaction, so an evaluation is applied entirely or not at all. WAL journal, busy timeout,
schema migrations keyed by `PRAGMA user_version` (a database written by a NEWER schema is refused, never
silently downgraded). Nothing of the user's question, no Secret and no raw backend payload is stored: only
the incident the correlation engine built (already redacted, bounded in size).

Identity: one `fingerprint` per logical incident (kind, core, network function or trace -- never the query
window); each OCCURRENCE has its own 16-hex `incident_id`, stable for the whole occurrence. An incident seen
again after it was resolved is a new occurrence: new id, same fingerprint.

Lifecycle of an occurrence:
  first observation        -> pending (state-like kinds) | active (event-like kinds: a failed or unobserved
                              procedure is a fact already observed in a trace)
  observed again           -> pending -> active after `confirm_evaluations` spaced observations
  not observed             -> pending: resolved ("never confirmed"); active/unknown -> recovering;
                              recovering -> resolved after `resolve_evaluations` spaced non-observations
  source not evaluable     -> unknown: a backend that did not answer never resolves (nor opens) an incident
  observed while recovering -> active again (same occurrence)
Observations and misses count only when spaced by >= `min_spacing_s`, so a burst of identical requests is
one evaluation, never a fast confirmation.

Event journal (services/README.md, schema v2): two lifecycle transitions are also recorded as
events, in the SAME transaction as the transition itself (both committed or neither):
  incident.opened    the FIRST time an occurrence becomes active (from pending, or at creation for event-like
                     kinds). Re-activation of the same occurrence (recovering/unknown -> active) is not a new event.
  incident.resolved  the occurrence becomes resolved AND it had been opened. A pending occurrence resolved as
                     "never confirmed" (or one opened before the journal existed) produces no event.
`sequence` is an AUTOINCREMENT key (strictly increasing, never reused, even after retention deletes rows);
`event_id` is derived from (incident_id, event_type) and unique, so one occurrence has at most one event of each
type. Events have their own retention (`event_retention_days`); they never reference a Core Network database.
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone

SCHEMA_VERSION = 2
STATES = ('pending', 'active', 'recovering', 'resolved', 'unknown')
OPEN_STATES = ('pending', 'active', 'recovering', 'unknown')
EVENT_KINDS = ('PROCEDURE_FAILURE', 'PROCEDURE_UNKNOWN')
# the observability source whose answer is needed to say whether an incident of this kind is still present
SOURCE_OF_KIND = {'NF_UNAVAILABLE': 'prometheus', 'NF_DEGRADATION': 'prometheus', 'TELEMETRY_UNAVAILABLE': 'prometheus',
                  'NWDAF_PIPELINE_DEGRADED': 'prometheus', 'PROCEDURE_FAILURE': 'tempo', 'PROCEDURE_UNKNOWN': 'tempo',
                  # traffic-steering experiment (steering/README.md): the UE-side RTT probe read by steering.py
                  'USER_PLANE_RTT_DEGRADED': 'steering'}
EVIDENCE_BUCKETS = ('metrics', 'logs', 'traces', 'nwdaf')
EVENT_TYPES = ('incident.opened', 'incident.resolved')
EVENT_ID_RE = re.compile(r'^evt_[0-9a-f]{16}$')
MAX_TEXT = 300
MAX_SNAPSHOT_BYTES = 65536

MIGRATIONS = [
    (1, [
        """CREATE TABLE incidents (
             incident_id TEXT PRIMARY KEY,
             fingerprint TEXT NOT NULL,
             occurrence INTEGER NOT NULL,
             core TEXT NOT NULL,
             network_function TEXT,
             incident_type TEXT NOT NULL,
             severity TEXT NOT NULL,
             state TEXT NOT NULL CHECK (state IN ('pending','active','recovering','resolved','unknown')),
             opened_at TEXT NOT NULL,
             opened_epoch REAL NOT NULL,
             last_seen_at TEXT NOT NULL,
             last_seen_epoch REAL NOT NULL,
             resolved_at TEXT,
             resolved_epoch REAL,
             confidence TEXT,
             summary TEXT,
             rule_ids TEXT NOT NULL DEFAULT '[]',
             source_status TEXT NOT NULL DEFAULT '{}',
             evidence_snapshot TEXT NOT NULL DEFAULT '{}',
             correlation TEXT NOT NULL DEFAULT '{}',
             affected TEXT NOT NULL DEFAULT '[]',
             transition_reason TEXT,
             observations INTEGER NOT NULL DEFAULT 1,
             misses INTEGER NOT NULL DEFAULT 0,
             last_counted_epoch REAL NOT NULL,
             evaluation_window TEXT NOT NULL,
             created_at TEXT NOT NULL,
             updated_at TEXT NOT NULL)""",
        # at most ONE open occurrence per fingerprint, enforced by the database itself
        "CREATE UNIQUE INDEX ux_incidents_open_fingerprint ON incidents(fingerprint) WHERE state != 'resolved'",
        'CREATE INDEX ix_incidents_core_state ON incidents(core, state)',
        'CREATE INDEX ix_incidents_resolved ON incidents(resolved_epoch)',
        """CREATE TABLE incident_transitions (
             id INTEGER PRIMARY KEY AUTOINCREMENT,
             incident_id TEXT NOT NULL REFERENCES incidents(incident_id) ON DELETE CASCADE,
             at TEXT NOT NULL,
             epoch REAL NOT NULL,
             from_state TEXT,
             to_state TEXT NOT NULL,
             reason TEXT NOT NULL,
             severity TEXT,
             confidence TEXT)""",
        'CREATE INDEX ix_transitions_incident ON incident_transitions(incident_id, id)',
    ]),
    (2, [
        # event journal (services/README.md): no foreign key on purpose -- events and incidents have
        # independent retention, and an event is an immutable fact about a transition that happened
        """CREATE TABLE incident_events (
             sequence INTEGER PRIMARY KEY AUTOINCREMENT,
             event_id TEXT NOT NULL UNIQUE,
             event_type TEXT NOT NULL CHECK (event_type IN ('incident.opened','incident.resolved')),
             incident_id TEXT NOT NULL,
             incident_fingerprint TEXT NOT NULL,
             occurrence INTEGER NOT NULL,
             core TEXT NOT NULL,
             network_function TEXT,
             incident_type TEXT NOT NULL,
             severity TEXT NOT NULL,
             status TEXT NOT NULL,
             previous_status TEXT,
             observed_at TEXT NOT NULL,
             observed_epoch REAL NOT NULL,
             created_at TEXT NOT NULL,
             created_epoch REAL NOT NULL,
             UNIQUE (incident_id, event_type))""",
        'CREATE INDEX ix_events_type_sequence ON incident_events(event_type, sequence)',
        'CREATE INDEX ix_events_core_sequence ON incident_events(core, sequence)',
        'CREATE INDEX ix_events_created ON incident_events(created_epoch)',
        'CREATE INDEX ix_events_observed ON incident_events(observed_epoch)',
        # the opened event of the occurrence, if any: decides whether its resolution is an event
        'ALTER TABLE incidents ADD COLUMN opened_event_id TEXT',
    ]),
]


class StoreUnavailable(Exception):
    """The incident store cannot be used (not configured, not writable, corrupted, newer schema). Never a
    network fault: callers report it as an unavailable observability component."""


def event_id_of(incident_id, event_type):
    return 'evt_' + hashlib.sha256(('%s|%s' % (incident_id, event_type)).encode()).hexdigest()[:16]


def _iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _short(v):
    return v[:MAX_TEXT] if isinstance(v, str) and len(v) > MAX_TEXT else v


def _bounded(value, depth=0):
    if isinstance(value, dict):
        return {k: _bounded(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [_bounded(v, depth + 1) for v in value[:20]]
    return _short(value)


def snapshot_of(evidence):
    """Bounded copy of an incident's evidence: every bucket kept (lists only, as the evidence endpoint
    returns), at most 20 items each, strings cut at 300 characters, 64 KiB overall (log examples dropped
    first when over budget)."""
    evidence = evidence if isinstance(evidence, dict) else {}
    snap = {b: _bounded(evidence.get(b) if isinstance(evidence.get(b), list) else []) for b in EVIDENCE_BUCKETS}
    for b, v in evidence.items():
        if b not in snap and isinstance(v, list):
            snap[b] = _bounded(v)
    text = json.dumps(snap, sort_keys=True)
    if len(text) > MAX_SNAPSHOT_BYTES:
        for item in snap.get('logs', []):
            (item.get('attributes') or {}).pop('example', None)
        text = json.dumps(snap, sort_keys=True)
    if len(text) > MAX_SNAPSHOT_BYTES:
        snap = {b: v[:3] for b, v in snap.items()}
    return snap


class IncidentStore:
    def __init__(self, path, retention_days=30, confirm_evaluations=2, resolve_evaluations=2, min_spacing_s=20.0,
                 busy_timeout_s=5.0, clock=time.time, event_retention_days=30):
        self.path = path
        self.retention_days = retention_days
        self.event_retention_days = event_retention_days
        self.confirm_evaluations = max(1, int(confirm_evaluations))
        self.resolve_evaluations = max(1, int(resolve_evaluations))
        self.min_spacing_s = float(min_spacing_s)
        self.busy_timeout_s = busy_timeout_s
        self.clock = clock
        self.lock = threading.Lock()
        self._conn = None
        self.error = None
        self.transitions_recorded = []     # (from_state, to_state) of the last observe(): read by app.py for metrics
        self.events_recorded = []          # public events committed by the last observe(): read by app.py for metrics/logs
        self.events_purged = 0             # events removed by the last purge()

    # ------------------------------------------------------------------------------------------ connection
    def open(self):
        """Opens (creating if needed) and migrates the database. Raises StoreUnavailable with the reason."""
        with self.lock:
            if self._conn is not None:
                return
            if not self.path:
                raise StoreUnavailable('incident store not configured (INCIDENT_DB_PATH empty)')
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
                conn.execute('PRAGMA foreign_keys=ON')
                if conn.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise StoreUnavailable('incident database failed PRAGMA quick_check')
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
            raise StoreUnavailable('incident database schema v%d is newer than this code (v%d): refusing to use it'
                                   % (current, SCHEMA_VERSION))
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

    def schema_version(self):
        return self._run(lambda c: c.execute('PRAGMA user_version').fetchone()[0])

    def close(self):
        with self.lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _run(self, fn, write=False):
        if self._conn is None:
            self.open()
        with self.lock:
            conn = self._conn
            if conn is None:
                raise StoreUnavailable(self.error or 'incident store closed')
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

    # ------------------------------------------------------------------------------------------ writes
    @staticmethod
    def _occurrence_id(fingerprint, occurrence, opened_epoch):
        return hashlib.sha256(('%s|%d|%.6f' % (fingerprint, occurrence, opened_epoch)).encode()).hexdigest()[:16]

    def observe(self, core, window, candidates, unavailable_sources, now=None, rule_ids_for=None):
        """Applies one evaluation of `core` atomically. `candidates`: incidents the correlation engine found now
        (each with `fingerprint`); `unavailable_sources`: backends that did not answer. Returns
        {fingerprint: public record} for every candidate."""
        now = self.clock() if now is None else now
        unavailable = set(unavailable_sources or [])
        source_status = {s: ('unavailable' if s in unavailable else 'ok') for s in ('prometheus', 'loki', 'tempo')}
        rule_ids_for = rule_ids_for or (lambda incident: [])

        def apply(conn):
            transitions = []
            events = []
            out = {}
            seen = set()
            for inc in candidates:
                fp = inc['fingerprint']
                if fp in seen:
                    continue
                seen.add(fp)
                row = conn.execute("SELECT * FROM incidents WHERE fingerprint=? AND state != 'resolved'", (fp,)).fetchone()
                snap = json.dumps(snapshot_of(inc.get('evidence')), sort_keys=True)
                common = {'severity': inc['severity'], 'confidence': (inc.get('correlation') or {}).get('confidence'),
                          'summary': _short(inc.get('summary')), 'rule_ids': json.dumps(sorted(set(rule_ids_for(inc)))),
                          'source_status': json.dumps(source_status, sort_keys=True), 'evidence_snapshot': snap,
                          'correlation': json.dumps(_bounded(inc.get('correlation') or {}), sort_keys=True),
                          'affected': json.dumps(inc.get('affected_network_functions') or [])}
                if row is None:
                    occ = (conn.execute('SELECT COALESCE(MAX(occurrence), 0) FROM incidents WHERE fingerprint=?', (fp,)).fetchone()[0]) + 1
                    iid = self._occurrence_id(fp, occ, now)
                    event = inc['type'] in EVENT_KINDS
                    state = 'active' if event or self.confirm_evaluations <= 1 else 'pending'
                    reason = ('observed in a trace: an event already happened' if event
                              else 'first observation (%d/%d to confirm)' % (1, self.confirm_evaluations))
                    nf = (inc.get('affected_network_functions') or [None])[0]
                    conn.execute(
                        """INSERT INTO incidents (incident_id, fingerprint, occurrence, core, network_function, incident_type, severity,
                             state, opened_at, opened_epoch, last_seen_at, last_seen_epoch, confidence, summary, rule_ids, source_status,
                             evidence_snapshot, correlation, affected, transition_reason, observations, misses, last_counted_epoch,
                             evaluation_window, created_at, updated_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,0,?,?,?,?)""",
                        (iid, fp, occ, inc['core'], nf, inc['type'], common['severity'], state, _iso(now), now, _iso(now), now,
                         common['confidence'], common['summary'], common['rule_ids'], common['source_status'], snap,
                         common['correlation'], common['affected'], reason, now, window, _iso(now), _iso(now)))
                    self._transition(conn, iid, None, state, reason, now, common['severity'], common['confidence'], events)
                    transitions.append((None, state))
                else:
                    iid, state = row['incident_id'], row['state']
                    counted = now - row['last_counted_epoch'] >= self.min_spacing_s
                    observations = row['observations'] + (1 if counted else 0)
                    new_state, reason = state, row['transition_reason']
                    if state == 'pending' and observations >= self.confirm_evaluations:
                        new_state, reason = 'active', 'confirmed by %d spaced observations' % observations
                    elif state in ('recovering', 'unknown'):
                        new_state, reason = 'active', ('observed again while recovering' if state == 'recovering'
                                                       else 'source evaluable again and incident still observed')
                    conn.execute(
                        """UPDATE incidents SET severity=?, confidence=?, summary=?, rule_ids=?, source_status=?, evidence_snapshot=?,
                             correlation=?, affected=?, last_seen_at=?, last_seen_epoch=?, observations=?, misses=0,
                             last_counted_epoch=?, state=?, transition_reason=?, updated_at=? WHERE incident_id=?""",
                        (common['severity'], common['confidence'], common['summary'], common['rule_ids'], common['source_status'], snap,
                         common['correlation'], common['affected'], _iso(now), now, observations,
                         now if counted else row['last_counted_epoch'], new_state, reason, _iso(now), iid))
                    if new_state != state:
                        self._transition(conn, iid, state, new_state, reason, now, common['severity'], common['confidence'], events)
                        transitions.append((state, new_state))
                out[fp] = self._public(conn.execute('SELECT * FROM incidents WHERE incident_id=?', (iid,)).fetchone())
            # open occurrences of this core that were NOT observed in this evaluation
            for row in conn.execute("SELECT * FROM incidents WHERE core=? AND state != 'resolved'", (core,)).fetchall():
                if row['fingerprint'] in seen:
                    continue
                state, iid = row['state'], row['incident_id']
                source = SOURCE_OF_KIND.get(row['incident_type'], 'prometheus')
                counted = now - row['last_counted_epoch'] >= self.min_spacing_s
                if source in unavailable:
                    if state != 'unknown':
                        reason = '%s unavailable: presence of the incident cannot be evaluated (never resolved for that)' % source
                        conn.execute('UPDATE incidents SET state=?, transition_reason=?, source_status=?, updated_at=? WHERE incident_id=?',
                                     ('unknown', reason, json.dumps(source_status, sort_keys=True), _iso(now), iid))
                        self._transition(conn, iid, state, 'unknown', reason, now, row['severity'], row['confidence'], events)
                        transitions.append((state, 'unknown'))
                    continue
                if not counted:
                    continue
                misses = row['misses'] + 1
                if state == 'pending':
                    new_state, reason = 'resolved', 'not observed again: never confirmed'
                elif state in ('active', 'unknown'):
                    new_state, reason = ('resolved', 'not observed in %d spaced evaluations' % misses) if misses >= self.resolve_evaluations \
                        else ('recovering', 'not observed (%d/%d to resolve)' % (misses, self.resolve_evaluations))
                else:   # recovering
                    new_state, reason = ('resolved', 'not observed in %d spaced evaluations' % misses) if misses >= self.resolve_evaluations \
                        else ('recovering', 'not observed (%d/%d to resolve)' % (misses, self.resolve_evaluations))
                resolved = (_iso(now), now) if new_state == 'resolved' else (None, None)
                conn.execute("""UPDATE incidents SET state=?, misses=?, last_counted_epoch=?, transition_reason=?, resolved_at=?,
                                  resolved_epoch=?, source_status=?, updated_at=? WHERE incident_id=?""",
                             (new_state, misses, now, reason, resolved[0], resolved[1], json.dumps(source_status, sort_keys=True),
                              _iso(now), iid))
                if new_state != state:
                    self._transition(conn, iid, state, new_state, reason, now, row['severity'], row['confidence'], events)
                    transitions.append((state, new_state))
            return out, transitions, events

        out, transitions, events = self._run(apply, write=True)
        self.transitions_recorded = transitions
        self.events_recorded = events
        return out

    def _transition(self, conn, iid, from_state, to_state, reason, now, severity, confidence, events):
        conn.execute('INSERT INTO incident_transitions (incident_id, at, epoch, from_state, to_state, reason, severity, confidence) '
                     'VALUES (?,?,?,?,?,?,?,?)', (iid, _iso(now), now, from_state, to_state, _short(reason), severity, confidence))
        if to_state not in ('active', 'resolved'):
            return
        row = conn.execute('SELECT fingerprint, occurrence, core, network_function, incident_type, opened_event_id '
                           'FROM incidents WHERE incident_id=?', (iid,)).fetchone()
        if to_state == 'active' and row['opened_event_id'] is None:
            event_type = 'incident.opened'
        elif to_state == 'resolved' and row['opened_event_id'] is not None:
            event_type = 'incident.resolved'
        else:
            return       # re-activation of an opened occurrence, or resolution of one that was never opened
        eid = event_id_of(iid, event_type)
        created = self.clock()
        cur = conn.execute(
            """INSERT INTO incident_events (event_id, event_type, incident_id, incident_fingerprint, occurrence, core,
                 network_function, incident_type, severity, status, previous_status, observed_at, observed_epoch, created_at,
                 created_epoch) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (eid, event_type, iid, row['fingerprint'], row['occurrence'], row['core'], row['network_function'], row['incident_type'],
             severity, to_state, from_state, _iso(now), now, _iso(created), created))
        if event_type == 'incident.opened':
            conn.execute('UPDATE incidents SET opened_event_id=? WHERE incident_id=?', (eid, iid))
        events.append(self._public_event(conn.execute('SELECT * FROM incident_events WHERE sequence=?', (cur.lastrowid,)).fetchone()))

    def purge(self, now=None):
        """Retention: resolved occurrences older than `retention_days` (and their transitions) are deleted.
        Open occurrences are never purged. Events older than `event_retention_days` are deleted too (their
        sequence numbers are never reused). Returns the number of incidents removed."""
        now = self.clock() if now is None else now
        cutoff = now - self.retention_days * 86400
        event_cutoff = now - self.event_retention_days * 86400

        def apply(conn):
            removed = conn.execute("DELETE FROM incidents WHERE state='resolved' AND resolved_epoch < ?", (cutoff,)).rowcount
            return removed, conn.execute('DELETE FROM incident_events WHERE created_epoch < ?', (event_cutoff,)).rowcount
        removed, self.events_purged = self._run(apply, write=True)
        return removed

    # ------------------------------------------------------------------------------------------ reads
    def get(self, incident_id):
        def read(conn):
            row = conn.execute('SELECT * FROM incidents WHERE incident_id=?', (incident_id,)).fetchone()
            return None if row is None else self._public(row, with_evidence=True)
        return self._run(read)

    def find_open(self, fingerprint):
        def read(conn):
            row = conn.execute("SELECT * FROM incidents WHERE fingerprint=? AND state != 'resolved'", (fingerprint,)).fetchone()
            return None if row is None else self._public(row)
        return self._run(read)

    def timeline(self, incident_id):
        def read(conn):
            return [dict(r) for r in conn.execute('SELECT at, from_state, to_state, reason, severity, confidence '
                                                  'FROM incident_transitions WHERE incident_id=? ORDER BY id', (incident_id,)).fetchall()]
        return self._run(read)

    def list(self, core=None, states=None, limit=50):
        def read(conn):
            q, args = 'SELECT * FROM incidents WHERE 1=1', []
            if core:
                q += ' AND core=?'
                args.append(core)
            if states:
                q += ' AND state IN (%s)' % ','.join('?' * len(states))
                args.extend(states)
            q += ' ORDER BY last_seen_epoch DESC LIMIT ?'
            args.append(int(limit))
            return [self._public(r) for r in conn.execute(q, args).fetchall()]
        return self._run(read)

    # ------------------------------------------------------------------------------------------ event journal
    @staticmethod
    def _latest_sequence(conn):
        # sqlite_sequence keeps the highest sequence ever assigned, even when retention deleted every row
        row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='incident_events'").fetchone()
        return int(row[0]) if row else 0

    def events_after(self, after_sequence=0, limit=100):
        """Events with sequence > after_sequence, ascending, at most `limit`; plus the journal's bounds so a
        consumer can tell an empty page from a gap (events removed by retention) or from a cursor that is
        ahead of the journal (a different or recreated database)."""
        def read(conn):
            rows = conn.execute('SELECT * FROM incident_events WHERE sequence > ? ORDER BY sequence LIMIT ?',
                                (int(after_sequence), int(limit) + 1)).fetchall()
            oldest = conn.execute('SELECT MIN(sequence) FROM incident_events').fetchone()[0]
            return {'events': [self._public_event(r) for r in rows[:limit]], 'has_more': len(rows) > limit,
                    'latest_sequence': self._latest_sequence(conn), 'oldest_retained_sequence': oldest}
        return self._run(read)

    def event(self, event_id):
        def read(conn):
            row = conn.execute('SELECT * FROM incident_events WHERE event_id=?', (event_id,)).fetchone()
            return None if row is None else self._public_event(row)
        return self._run(read)

    def latest_sequence(self):
        return self._run(self._latest_sequence)

    def event_counts(self):
        def read(conn):
            return {r[0]: r[1] for r in conn.execute('SELECT event_type, COUNT(*) FROM incident_events GROUP BY event_type').fetchall()}
        return self._run(read)

    @staticmethod
    def _public_event(row):
        return {'event_id': row['event_id'], 'sequence': row['sequence'], 'event_type': row['event_type'],
                'incident_id': row['incident_id'], 'incident_fingerprint': row['incident_fingerprint'], 'occurrence': row['occurrence'],
                'core': row['core'], 'network_function': row['network_function'], 'incident_type': row['incident_type'],
                'severity': row['severity'], 'status': row['status'], 'previous_status': row['previous_status'],
                'observed_at': row['observed_at'], 'created_at': row['created_at']}

    def counts(self):
        def read(conn):
            return {r[0]: r[1] for r in conn.execute('SELECT state, COUNT(*) FROM incidents GROUP BY state').fetchall()}
        return self._run(read)

    @staticmethod
    def _public(row, with_evidence=False):
        out = {
            'incident_id': row['incident_id'], 'fingerprint': row['fingerprint'], 'occurrence': row['occurrence'],
            'core': row['core'], 'network_function': row['network_function'], 'type': row['incident_type'],
            'incident_type': row['incident_type'], 'status': row['state'], 'state': row['state'], 'severity': row['severity'],
            'started_at': row['opened_at'], 'opened_at': row['opened_at'], 'last_seen_at': row['last_seen_at'],
            'resolved_at': row['resolved_at'], 'confidence': row['confidence'], 'summary': row['summary'],
            'rule_ids': json.loads(row['rule_ids']), 'source_status': json.loads(row['source_status']),
            'affected_network_functions': json.loads(row['affected']), 'correlation': json.loads(row['correlation']),
            'transition_reason': row['transition_reason'], 'observations': row['observations'],
            'evaluation_window': row['evaluation_window'], 'created_at': row['created_at'], 'updated_at': row['updated_at'],
            'persisted': True,
        }
        if with_evidence:
            out['evidence'] = json.loads(row['evidence_snapshot'])
        return out
