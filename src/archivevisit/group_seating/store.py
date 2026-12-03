"""团体留位账册的 SQLite 持久化。

与主登记册 :class:`archivevisit.storage.VisitLedger` 共用同一个数据库文件，
表名统一 ``gs_`` 前缀。每个写操作在 ``BEGIN IMMEDIATE`` 事务内完成
“读板 → 裁决 → 落账”，因此两个并发申请（例如两团同时抢最后一组座位）
会被 SQLite 写锁串行化：先提交者占用座位，后提交者看到最新容量，
绝不可能双重留位。
"""

from contextlib import contextmanager
import json
import sqlite3
from pathlib import Path

from ..storage import encoded
from .contracts import Assignment, Group, Session

GS_SCHEMA = '''
CREATE TABLE IF NOT EXISTS gs_sessions (
    session_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    capacity INTEGER NOT NULL CHECK(capacity >= 1),
    ord INTEGER NOT NULL DEFAULT 0,
    start_at INTEGER
);
CREATE TABLE IF NOT EXISTS gs_groups (
    request_id TEXT PRIMARY KEY,
    group_id TEXT NOT NULL,
    party_size INTEGER NOT NULL CHECK(party_size >= 1),
    choices TEXT NOT NULL,
    submitted_at INTEGER NOT NULL,
    seq INTEGER NOT NULL UNIQUE,
    status TEXT NOT NULL,
    session_id TEXT,
    epoch INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    payload_digest TEXT NOT NULL,
    decision TEXT
);
CREATE TABLE IF NOT EXISTS gs_assignments (
    request_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    session_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    reason TEXT NOT NULL,
    from_session TEXT,
    at INTEGER NOT NULL,
    PRIMARY KEY(request_id, epoch)
);
CREATE TABLE IF NOT EXISTS gs_waitlist (
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    position_seq INTEGER NOT NULL,
    PRIMARY KEY(session_id, request_id)
);
CREATE TABLE IF NOT EXISTS gs_events (
    event_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    request_id TEXT NOT NULL,
    outcome TEXT NOT NULL,
    received_at INTEGER NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS gs_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
'''


class GroupSeatStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = self._connect()
        try:
            connection.execute('PRAGMA journal_mode=WAL')
            connection.executescript(GS_SCHEMA)
        finally:
            connection.close()

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=8, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA busy_timeout=8000')
        connection.execute('PRAGMA foreign_keys=ON')
        return connection

    @contextmanager
    def transaction(self, writing=False):
        connection = self._connect()
        try:
            connection.execute('BEGIN IMMEDIATE' if writing else 'BEGIN')
            yield GroupSeatJournal(connection)
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()


class GroupSeatJournal:
    def __init__(self, sql):
        self.sql = sql

    # --- sessions ---------------------------------------------------------

    def put_session(self, session):
        self.sql.execute(
            'INSERT INTO gs_sessions(session_id,title,capacity,ord,start_at) '
            'VALUES (?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET '
            'title=excluded.title,capacity=excluded.capacity,ord=excluded.ord,start_at=excluded.start_at',
            (session.session_id, session.title, session.capacity, session.order, session.start_at))

    def sessions(self):
        rows = self.sql.execute('SELECT * FROM gs_sessions ORDER BY ord, session_id').fetchall()
        return [Session(session_id=row['session_id'], title=row['title'], capacity=row['capacity'],
                        order=row['ord'], start_at=row['start_at']) for row in rows]

    def session_count(self):
        return self.sql.execute('SELECT COUNT(*) FROM gs_sessions').fetchone()[0]

    # --- groups -----------------------------------------------------------

    def put_group(self, group, payload_digest):
        self.sql.execute(
            'INSERT INTO gs_groups(request_id,group_id,party_size,choices,submitted_at,seq,status,'
            'session_id,epoch,created_at,updated_at,payload_digest,decision) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(request_id) DO UPDATE SET '
            'group_id=excluded.group_id,party_size=excluded.party_size,choices=excluded.choices,'
            'submitted_at=excluded.submitted_at,seq=excluded.seq,status=excluded.status,'
            'session_id=excluded.session_id,epoch=excluded.epoch,updated_at=excluded.updated_at,'
            'decision=excluded.decision',
            (group.request_id, group.group_id, group.party_size, encoded(list(group.choices)),
             group.submitted_at, group.seq, group.status, group.session_id, group.epoch,
             group.created_at, group.updated_at, payload_digest,
             encoded(group.decision) if group.decision is not None else None))

    def group_row(self, request_id):
        return self.sql.execute('SELECT * FROM gs_groups WHERE request_id=?', (request_id,)).fetchone()

    def groups(self):
        return self.sql.execute('SELECT * FROM gs_groups ORDER BY seq, request_id').fetchall()

    def max_seq(self):
        return self.sql.execute('SELECT COALESCE(MAX(seq),0) FROM gs_groups').fetchone()[0]

    def put_assignment(self, request_id, assignment):
        self.sql.execute(
            'INSERT OR IGNORE INTO gs_assignments(request_id,epoch,session_id,kind,reason,from_session,at) '
            'VALUES (?,?,?,?,?,?,?)',
            (request_id, assignment.epoch, assignment.session_id, assignment.kind,
             assignment.reason, assignment.from_session, assignment.at))

    def assignments(self, request_id):
        rows = self.sql.execute(
            'SELECT * FROM gs_assignments WHERE request_id=? ORDER BY epoch, rowid', (request_id,)).fetchall()
        return tuple(Assignment(epoch=row['epoch'], session_id=row['session_id'], kind=row['kind'],
                                reason=row['reason'], at=row['at'], from_session=row['from_session'])
                     for row in rows)

    # --- waitlist ---------------------------------------------------------

    def replace_waitlist(self, waitlist):
        self.sql.execute('DELETE FROM gs_waitlist')
        for session_id, queue in waitlist.items():
            for position, request_id in enumerate(queue):
                seq_row = self.sql.execute('SELECT seq FROM gs_groups WHERE request_id=?',
                                          (request_id,)).fetchone()
                seq = seq_row['seq'] if seq_row else position
                self.sql.execute(
                    'INSERT OR REPLACE INTO gs_waitlist(session_id,request_id,position_seq) VALUES (?,?,?)',
                    (session_id, request_id, seq))

    def waitlist_rows(self):
        rows = self.sql.execute(
            'SELECT session_id,request_id FROM gs_waitlist ORDER BY session_id,position_seq,rowid').fetchall()
        result = {}
        for row in rows:
            result.setdefault(row['session_id'], []).append(row['request_id'])
        return result

    # --- events -----------------------------------------------------------

    def event(self, event_id):
        return self.sql.execute('SELECT * FROM gs_events WHERE event_id=?', (event_id,)).fetchone()

    def events_for(self, request_id):
        return [dict(row) for row in self.sql.execute(
            'SELECT * FROM gs_events WHERE request_id=? ORDER BY rowid', (request_id,)).fetchall()]

    def save_event(self, event_id, kind, request_id, outcome, received_at, payload):
        self.sql.execute(
            'INSERT INTO gs_events(event_id,kind,request_id,outcome,received_at,payload) VALUES (?,?,?,?,?,?)',
            (event_id, kind, request_id, outcome, received_at, encoded(payload)))

    # --- meta -------------------------------------------------------------

    def get_meta(self, key, default=None):
        row = self.sql.execute('SELECT value FROM gs_meta WHERE key=?', (key,)).fetchone()
        return json.loads(row['value']) if row else default

    def set_meta(self, key, value):
        self.sql.execute('INSERT INTO gs_meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                         (key, encoded(value)))
