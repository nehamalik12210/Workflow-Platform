"""
state_manager.py - SQLite-backed state management with full change history.

Thread-safety note: DB_PATH is set once at startup via init_db() and treated
as read-only thereafter. Thread-local connections each operate on the same
database file — SQLite WAL mode handles concurrent readers safely.
"""

import sqlite3
import json
import os
import threading
from datetime import datetime
from typing import Optional


_DB_PATH = os.environ.get("WORKFLOW_DB_PATH", "workflow_platform.db")
_db_lock = threading.Lock()

# Thread-local storage for SQLite connections
_local = threading.local()


def get_db_path() -> str:
    return _DB_PATH


def get_conn():
    if not hasattr(_local, "conn") or _local.conn is None:
        _local.conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
        _local.conn.row_factory = sqlite3.Row
        _local.conn.execute("PRAGMA journal_mode=WAL")
        _local.conn.execute("PRAGMA foreign_keys=ON")
    return _local.conn


def _reset_conn():
    """Close and clear the thread-local connection. Call after changing DB_PATH."""
    if hasattr(_local, "conn") and _local.conn:
        try:
            _local.conn.close()
        except Exception:
            pass
        _local.conn = None


def init_db(db_path: str = None):
    """
    Initialize the database. db_path should only be set once at startup.
    Tests may pass a temp path — this resets the module-level path and
    clears all cached connections to avoid stale file handles.
    """
    global _DB_PATH
    with _db_lock:
        if db_path:
            _DB_PATH = db_path
        _reset_conn()
        conn = get_conn()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS workflow_requests (
                request_id       TEXT PRIMARY KEY,
                workflow_id      TEXT NOT NULL,
                idempotency_key  TEXT NOT NULL,
                status           TEXT NOT NULL,
                payload          TEXT NOT NULL,
                result           TEXT,
                submitted_at     TEXT NOT NULL,
                updated_at       TEXT NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_idempotency
                ON workflow_requests(workflow_id, idempotency_key);

            CREATE TABLE IF NOT EXISTS workflow_history (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id       TEXT NOT NULL,
                workflow_id      TEXT NOT NULL,
                old_status       TEXT,
                new_status       TEXT NOT NULL,
                reason           TEXT,
                changed_at       TEXT NOT NULL,
                changed_by       TEXT DEFAULT 'system'
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                audit_id         TEXT PRIMARY KEY,
                request_id       TEXT NOT NULL,
                workflow_id      TEXT NOT NULL,
                event_type       TEXT NOT NULL,
                stage_id         TEXT,
                rule_id          TEXT,
                old_status       TEXT,
                new_status       TEXT,
                details          TEXT,
                timestamp        TEXT NOT NULL,
                actor            TEXT DEFAULT 'system'
            );

            CREATE INDEX IF NOT EXISTS idx_audit_request
                ON audit_log(request_id);

            CREATE INDEX IF NOT EXISTS idx_audit_workflow
                ON audit_log(workflow_id);
        """)
        conn.commit()


class StateManager:

    def check_duplicate(self, workflow_id: str, idempotency_key: str) -> Optional[dict]:
        """Returns the existing row if this is a duplicate request, else None."""
        conn = get_conn()
        row = conn.execute(
            "SELECT * FROM workflow_requests WHERE workflow_id=? AND idempotency_key=?",
            (workflow_id, idempotency_key)
        ).fetchone()
        return dict(row) if row else None

    def save_request(self, request_id: str, workflow_id: str,
                     idempotency_key: str, payload: dict):
        conn = get_conn()
        now = datetime.utcnow().isoformat()
        try:
            conn.execute(
                """INSERT INTO workflow_requests
                   (request_id, workflow_id, idempotency_key, status, payload,
                    submitted_at, updated_at)
                   VALUES (?, ?, ?, 'pending', ?, ?, ?)""",
                (request_id, workflow_id, idempotency_key,
                 json.dumps(payload), now, now)
            )
            conn.commit()
        except sqlite3.IntegrityError:
            pass  # duplicate key — already handled upstream by check_duplicate

    def update_status(self, request_id: str, workflow_id: str,
                      new_status: str, old_status: str = "", reason: str = ""):
        conn = get_conn()
        now = datetime.utcnow().isoformat()
        conn.execute(
            "UPDATE workflow_requests SET status=?, updated_at=? WHERE request_id=?",
            (new_status, now, request_id)
        )
        conn.execute(
            """INSERT INTO workflow_history
               (request_id, workflow_id, old_status, new_status, reason, changed_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (request_id, workflow_id, old_status, new_status, reason, now)
        )
        conn.commit()

    def save_result(self, request_id: str, result: dict):
        conn = get_conn()
        now = datetime.utcnow().isoformat()
        conn.execute(
            "UPDATE workflow_requests SET result=?, status=?, updated_at=? WHERE request_id=?",
            (json.dumps(result), result.get("status", "completed"), now, request_id)
        )
        conn.commit()

    def get_request(self, request_id: str) -> Optional[dict]:
        conn = get_conn()
        row = conn.execute(
            "SELECT * FROM workflow_requests WHERE request_id=?", (request_id,)
        ).fetchone()
        if row:
            d = dict(row)
            if d.get("result"):
                d["result"] = json.loads(d["result"])
            return d
        return None

    def get_history(self, request_id: str) -> list:
        conn = get_conn()
        rows = conn.execute(
            "SELECT * FROM workflow_history WHERE request_id=? ORDER BY id ASC",
            (request_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def list_requests(self, workflow_id: str = None, status: str = None,
                      limit: int = 50, offset: int = 0) -> list:
        conn = get_conn()
        query = (
            "SELECT request_id, workflow_id, status, submitted_at, updated_at "
            "FROM workflow_requests WHERE 1=1"
        )
        params = []
        if workflow_id:
            query += " AND workflow_id=?"
            params.append(workflow_id)
        if status:
            query += " AND status=?"
            params.append(status)
        query += " ORDER BY submitted_at DESC LIMIT ? OFFSET ?"
        params += [limit, offset]
        rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]


class AuditLogger:

    def log(self, audit_id: str, request_id: str, workflow_id: str,
            event_type: str, stage_id: str = "", rule_id: str = "",
            old_status: str = "", new_status: str = "",
            details: dict = None, actor: str = "system"):
        conn = get_conn()
        now = datetime.utcnow().isoformat()
        conn.execute(
            """INSERT OR IGNORE INTO audit_log
               (audit_id, request_id, workflow_id, event_type, stage_id, rule_id,
                old_status, new_status, details, timestamp, actor)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (audit_id, request_id, workflow_id, event_type,
             stage_id, rule_id, old_status, new_status,
             json.dumps(details or {}), now, actor)
        )
        conn.commit()

    def get_audit_trail(self, request_id: str) -> list:
        conn = get_conn()
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE request_id=? ORDER BY timestamp ASC",
            (request_id,)
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            if d.get("details"):
                try:
                    d["details"] = json.loads(d["details"])
                except Exception:
                    pass
            result.append(d)
        return result

    def get_workflow_audit(self, workflow_id: str, limit: int = 100) -> list:
        conn = get_conn()
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE workflow_id=? ORDER BY timestamp DESC LIMIT ?",
            (workflow_id, limit)
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            if d.get("details"):
                try:
                    d["details"] = json.loads(d["details"])
                except Exception:
                    pass
            result.append(d)
        return result
