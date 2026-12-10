"""Persistent state of the steering controller: SQLite (WAL) on the controller's own PVC, one process, one writer.

Schema 3 (steering/README.md, "Persistent control"):
  controls     one row per control started from the chat (parameters, state, phase, path, results as JSON)
  members      the UE sessions of a control's scope found by the census, each with its NEF subscription and outcome
  events       the timeline of a control (what the chat card shows)
  grants_used  the chat authorisations already consumed (one operation per authorisation)
  callbacks    NEF/SMF UP-path-change notifications (informative: they carry no UE identity)
  audit        append-only
Migration from schema 2 (plans, approvals, policies, actions, managed_subscriptions of the operator-approved steering and
the nfr_* tables of the removed NF restart): their rows are archived as JSON next to the database, then the tables are
dropped. Nothing of schema 2 is used by schema 3.
"""
import json
import os
import sqlite3
import threading
import time

SCHEMA_VERSION = 3
CONTROL_STATES = ('active', 'stopping', 'stopped', 'stop_failed', 'failed')
TERMINAL_CONTROL_STATES = ('stopped', 'stop_failed', 'failed')
LEGACY_TABLES = ('plans', 'approvals', 'policies', 'actions', 'managed_subscriptions', 'nfr_plans', 'nfr_actions', 'nfr_policies')

DDL = [
    """CREATE TABLE IF NOT EXISTS controls (
         control_id TEXT PRIMARY KEY, grant_id TEXT UNIQUE NOT NULL, request_id TEXT, scope TEXT NOT NULL, core TEXT NOT NULL,
         server TEXT NOT NULL, primary_path TEXT NOT NULL, fallback_path TEXT NOT NULL, threshold_ms REAL NOT NULL,
         state TEXT NOT NULL, phase TEXT NOT NULL, desired_path TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
         stop_requested_at REAL, body TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS members (
         member_id TEXT PRIMARY KEY, control_id TEXT NOT NULL, seq INTEGER NOT NULL, supi TEXT NOT NULL, gpsi TEXT,
         ue_ref TEXT, pdu_session_id INTEGER NOT NULL, ue_ipv4 TEXT NOT NULL, state TEXT NOT NULL, requested_path TEXT,
         observed_path TEXT, sub_id TEXT, af_trans_id TEXT, attempts INTEGER NOT NULL DEFAULT 0, joined_at REAL NOT NULL,
         left_at REAL, updated_at REAL NOT NULL, body TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS members_control ON members (control_id)",
    """CREATE TABLE IF NOT EXISTS events (
         seq INTEGER PRIMARY KEY AUTOINCREMENT, control_id TEXT NOT NULL, ts REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS events_control ON events (control_id, seq)",
    """CREATE TABLE IF NOT EXISTS grants_used (
         grant_id TEXT PRIMARY KEY, used_at REAL NOT NULL, action TEXT NOT NULL, control_id TEXT, request_id TEXT)""",
    """CREATE TABLE IF NOT EXISTS callbacks (
         seq INTEGER PRIMARY KEY AUTOINCREMENT, received_at REAL NOT NULL, ue_ipv4 TEXT, source_dnai TEXT, target_dnai TEXT,
         event TEXT, body TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS audit (
         seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, actor TEXT NOT NULL, event TEXT NOT NULL,
         control_id TEXT, detail TEXT NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
]


class Store:
    def __init__(self, path, clock=time.time):
        self.clock = clock
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        if path != ':memory:':
            self.conn.execute('PRAGMA journal_mode=WAL')
        self.conn.execute('PRAGMA busy_timeout=5000')
        with self.lock:
            self.migrated = self._migrate()
            for stmt in DDL:
                self.conn.execute(stmt)
            self.conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))

    # ---- migration ------------------------------------------------------------------------------------------
    def _read(self, sql, args=(), one=False):
        """Reads hold the lock too: the connection is shared by the API threads and the control workers, and sqlite3 raises
        InterfaceError ("bad parameter or other API misuse") when two threads use one connection at once (live finding,
        2026-10-27: a status read during a member update answered 500)."""
        with self.lock:
            cur = self.conn.execute(sql, args)
            return cur.fetchone() if one else cur.fetchall()

    def _tables(self):
        return {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def _migrate(self):
        tables = self._tables()
        legacy = [t for t in LEGACY_TABLES if t in tables]
        if not legacy:
            return None
        version = None
        if 'meta' in tables:
            row = self.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            version = row[0] if row else None
        archive = {'from_schema': version, 'to_schema': SCHEMA_VERSION, 'archived_at': self.clock(), 'tables': {}}
        for t in legacy:
            archive['tables'][t] = [dict(r) for r in self.conn.execute('SELECT * FROM %s' % t)]
        out = None
        if self.path != ':memory:':
            out = '%s.schema%s-archive-%d.json' % (self.path, version or 'x', int(self.clock()))
            with open(out, 'w') as fh:
                json.dump(archive, fh, default=str)
            os.chmod(out, 0o600)
        # schema 2 audit had plan/action/policy columns: archived above, rebuilt with the schema 3 columns
        if 'audit' in tables:
            archive['tables']['audit'] = [dict(r) for r in self.conn.execute('SELECT * FROM audit')]
            legacy.append('audit')
        for t in legacy:
            self.conn.execute('DROP TABLE %s' % t)
        return {'archive': out, 'tables': {t: len(rows) for t, rows in archive['tables'].items()}, 'from_schema': version}

    # ---- helpers ----------------------------------------------------------------------------------------------
    def audit(self, actor, event, control_id=None, **detail):
        with self.lock:
            self.conn.execute('INSERT INTO audit (ts, actor, event, control_id, detail) VALUES (?,?,?,?,?)',
                              (self.clock(), actor, event, control_id, json.dumps(detail, sort_keys=True, default=str)))

    def audit_tail(self, limit=50, control_id=None):
        q, args = 'SELECT * FROM audit', []
        if control_id:
            q, args = q + ' WHERE control_id=?', [control_id]
        rows = self._read(q + ' ORDER BY seq DESC LIMIT ?', args + [limit])
        return [dict(r, detail=json.loads(r['detail'])) for r in rows]

    # ---- grants -------------------------------------------------------------------------------------------------
    def consume_grant(self, grant_id, action, request_id):
        """True when the grant was not used before (now consumed); False when it was."""
        with self.lock:
            try:
                self.conn.execute('INSERT INTO grants_used (grant_id, used_at, action, request_id) VALUES (?,?,?,?)',
                                  (grant_id, self.clock(), action, request_id))
                return True
            except sqlite3.IntegrityError:
                return False

    def bind_grant(self, grant_id, control_id):
        with self.lock:
            self.conn.execute('UPDATE grants_used SET control_id=? WHERE grant_id=?', (control_id, grant_id))

    def grant_use(self, grant_id):
        row = self._read('SELECT * FROM grants_used WHERE grant_id=?', (grant_id,), one=True)
        return dict(row) if row else None

    # ---- controls -------------------------------------------------------------------------------------------------
    def insert_control(self, c):
        now = self.clock()
        with self.lock:
            self.conn.execute('INSERT INTO controls (control_id, grant_id, request_id, scope, core, server, primary_path, fallback_path, '
                              'threshold_ms, state, phase, desired_path, created_at, updated_at, body) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                              (c['control_id'], c['grant_id'], c.get('request_id'), c['scope'], c['core'], c['server'], c['primary'],
                               c['fallback'], c['threshold_ms'], c['state'], c['phase'], c['desired_path'], now, now,
                               json.dumps(c.get('body') or {}, default=str)))

    @staticmethod
    def _control(row):
        if row is None:
            return None
        d = dict(row)
        d['body'] = json.loads(d['body'])
        return d

    def control(self, control_id):
        return self._control(self._read('SELECT * FROM controls WHERE control_id=?', (control_id,), one=True))

    def control_by_grant(self, grant_id):
        return self._control(self._read('SELECT * FROM controls WHERE grant_id=?', (grant_id,), one=True))

    def controls(self, scope=None, active_only=False, limit=20):
        q, args = 'SELECT * FROM controls WHERE 1=1', []
        if scope:
            q, args = q + ' AND scope=?', args + [scope]
        if active_only:
            q += " AND state IN ('active','stopping')"
        return [self._control(r) for r in self._read(q + ' ORDER BY created_at DESC LIMIT ?', args + [limit])]

    def active_control(self, scope, server=None):
        q, args = "SELECT * FROM controls WHERE scope=? AND state IN ('active','stopping')", [scope]
        if server:
            q, args = q + ' AND server=?', args + [server]
        return self._control(self._read(q + ' ORDER BY created_at DESC LIMIT 1', args, one=True))

    def update_control(self, control_id, body=None, **cols):
        with self.lock:
            cur = self.control(control_id)
            if body is not None:
                merged = dict(cur['body'])
                merged.update(body)
                cols['body'] = json.dumps(merged, default=str)
            cols['updated_at'] = self.clock()
            sets = ', '.join('%s=?' % k for k in cols)
            self.conn.execute('UPDATE controls SET %s WHERE control_id=?' % sets, list(cols.values()) + [control_id])
            return self.control(control_id)

    # ---- members --------------------------------------------------------------------------------------------------
    @staticmethod
    def _member(row):
        if row is None:
            return None
        d = dict(row)
        d['body'] = json.loads(d['body'])
        return d

    def insert_member(self, m):
        now = self.clock()
        with self.lock:
            seq = (self.conn.execute('SELECT COALESCE(MAX(seq), 0) FROM members WHERE control_id=?', (m['control_id'],)).fetchone()[0]) + 1
            member_id = '%s-m%d' % (m['control_id'], seq)
            self.conn.execute('INSERT INTO members (member_id, control_id, seq, supi, gpsi, ue_ref, pdu_session_id, ue_ipv4, state, '
                              'joined_at, updated_at, body) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                              (member_id, m['control_id'], seq, m['supi'], m.get('gpsi'), m.get('ue_ref'), m['pdu_session_id'],
                               m['ue_ipv4'], m['state'], now, now, json.dumps(m.get('body') or {}, default=str)))
            return self.member(member_id)

    def member(self, member_id):
        return self._member(self._read('SELECT * FROM members WHERE member_id=?', (member_id,), one=True))

    def members(self, control_id, current_only=False):
        q = 'SELECT * FROM members WHERE control_id=?'
        if current_only:
            q += ' AND left_at IS NULL'
        return [self._member(r) for r in self._read(q + ' ORDER BY seq', (control_id,))]

    def update_member(self, member_id, body=None, **cols):
        with self.lock:
            cur = self.member(member_id)
            if body is not None:
                merged = dict(cur['body'])
                merged.update(body)
                cols['body'] = json.dumps(merged, default=str)
            cols['updated_at'] = self.clock()
            sets = ', '.join('%s=?' % k for k in cols)
            self.conn.execute('UPDATE members SET %s WHERE member_id=?' % sets, list(cols.values()) + [member_id])
            return self.member(member_id)

    # ---- events -------------------------------------------------------------------------------------------------
    def event(self, control_id, kind, **detail):
        with self.lock:
            self.conn.execute('INSERT INTO events (control_id, ts, kind, detail) VALUES (?,?,?,?)',
                              (control_id, self.clock(), kind, json.dumps(detail, sort_keys=True, default=str)))

    def events(self, control_id, since_seq=0, limit=200):
        rows = self._read('SELECT * FROM events WHERE control_id=? AND seq>? ORDER BY seq LIMIT ?', (control_id, since_seq, limit))
        return [dict(r, detail=json.loads(r['detail'])) for r in rows]

    # ---- callbacks ------------------------------------------------------------------------------------------------
    def add_callback(self, ue_ipv4, source_dnai, target_dnai, event, body):
        with self.lock:
            self.conn.execute('INSERT INTO callbacks (received_at, ue_ipv4, source_dnai, target_dnai, event, body) VALUES (?,?,?,?,?,?)',
                              (self.clock(), ue_ipv4, source_dnai, target_dnai, event, json.dumps(body, default=str)[:20000]))

    def callbacks_since(self, since, target_dnai=None):
        q, args = 'SELECT * FROM callbacks WHERE received_at>=?', [since]
        if target_dnai is not None:
            q, args = q + ' AND target_dnai=?', args + [target_dnai]
        return [dict(r) for r in self._read(q + ' ORDER BY seq', args)]
