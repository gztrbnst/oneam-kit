"""SQLite adapter for the Bridge storage contract."""

from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
import time
from typing import Any, Iterator

from .storage import Addresses, BridgeError, Row

SCHEMA_VERSION = 1

_PRAGMAS = (
    "PRAGMA busy_timeout = 5000",
    "PRAGMA secure_delete = ON",
    "PRAGMA journal_mode = WAL",
)

_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        """
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            harness TEXT NOT NULL,
            role TEXT NOT NULL,
            workspace TEXT NOT NULL,
            pid INTEGER,
            transcript TEXT,
            metadata_json TEXT NOT NULL DEFAULT '{}',
            first_seen INTEGER NOT NULL,
            last_seen INTEGER NOT NULL,
            ttl_sec INTEGER NOT NULL DEFAULT 3600
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS messages (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT UNIQUE NOT NULL,
            sender TEXT NOT NULL,
            recipient TEXT NOT NULL,
            topic TEXT,
            revision INTEGER,
            kind TEXT NOT NULL,
            priority INTEGER NOT NULL,
            created INTEGER NOT NULL,
            expires INTEGER,
            state TEXT NOT NULL,
            body TEXT,
            summary TEXT NOT NULL,
            digest TEXT NOT NULL,
            idem TEXT NOT NULL,
            superseded_by TEXT,
            offered INTEGER,
            delivered INTEGER,
            cancelled INTEGER,
            active_stop INTEGER NOT NULL DEFAULT 0,
            evidence TEXT,
            UNIQUE(sender, idem)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS wakes (
            recipient TEXT PRIMARY KEY,
            token TEXT NOT NULL,
            state TEXT NOT NULL,
            transport TEXT,
            native_id TEXT,
            updated INTEGER NOT NULL,
            error TEXT
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS pending_recipient
            ON messages(recipient, state, priority, seq)
        """,
    ),
}


class SQLiteStorage:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    @contextmanager
    def read(self) -> Iterator["SQLiteTransaction | None"]:
        """Pin a snapshot without initialization, migrations or a writer lock."""
        try:
            self.db_path.stat()
        except FileNotFoundError:
            yield None
            return
        uri = self.db_path.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1.0, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("BEGIN")
            if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                raise BridgeError("unsupported Bridge schema for read-only access")
            yield SQLiteTransaction(conn)

    @staticmethod
    def _ensure_schema(conn: sqlite3.Connection) -> None:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise BridgeError(
                f"неподдерживаемая версия схемы БД: {version} (поддерживается <= {SCHEMA_VERSION})"
            )
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if current > SCHEMA_VERSION:
                raise BridgeError(
                    f"неподдерживаемая версия схемы БД: {current} (поддерживается <= {SCHEMA_VERSION})"
                )
            for target in range(current + 1, SCHEMA_VERSION + 1):
                for stmt in _MIGRATIONS[target]:
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version = {target}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    @contextmanager
    def write(self) -> Iterator["SQLiteTransaction"]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            # Concurrent first opens can return SQLITE_BUSY while enabling WAL
            # without waiting for busy_timeout. Never replay a transaction.
            deadline = time.monotonic() + 5.0
            for pragma in _PRAGMAS:
                while True:
                    try:
                        conn.execute(pragma)
                        break
                    except sqlite3.OperationalError as exc:
                        # Python 3.10 lacks sqlite_errorcode.
                        code = getattr(exc, "sqlite_errorcode", None)
                        busy = str(exc) == "database is locked" if code is None else code == sqlite3.SQLITE_BUSY
                        if not busy or time.monotonic() >= deadline:
                            raise
                        time.sleep(0.01)
            self._ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield SQLiteTransaction(conn)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()


class SQLiteTransaction:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def status(
        self, actors: Addresses, recipients: Addresses, message_id: str | None, pending_only: bool,
        ts: int,
    ) -> list[Row]:
        clauses: list[str] = []
        params: list[Any] = []
        if actors:
            ap = ",".join("?" for _ in actors)
            clauses.append(f"(sender IN ({ap}) OR recipient IN ({ap}))")
            params.extend(actors)
            params.extend(actors)
        if recipients:
            rp = ",".join("?" for _ in recipients)
            clauses.append(f"recipient IN ({rp})")
            params.extend(recipients)
        if message_id is not None:
            clauses.append("id=?")
            params.append(message_id)
        order = "seq DESC"
        if pending_only:
            clauses.append("state IN ('queued', 'offered', 'needs-review')")
            clauses.append("NOT (state='queued' AND kind='status' AND expires IS NOT NULL AND expires <= ?)")
            params.append(ts)
            order = "active_stop DESC, seq ASC"
        where_sql = " AND ".join(clauses)
        return self.conn.execute(
            f"SELECT * FROM messages WHERE {where_sql} ORDER BY {order} LIMIT 200",
            tuple(params),
        ).fetchall()

    def monitor(self, ts: int) -> dict[str, Any]:
        # Match the external dashboard's TTL filter, including sticky STOP.
        active = """active_stop = 1 OR (
            state IN ('queued', 'offered', 'needs-review')
            AND (expires IS NULL OR expires > ?)
        )"""
        total, stops = self.conn.execute(
            f"SELECT COUNT(*), COUNT(CASE WHEN active_stop=1 THEN 1 END) FROM messages WHERE {active}",
            (ts,),
        ).fetchone()
        live = self.conn.execute(
            "SELECT COUNT(*) FROM sessions WHERE ? - last_seen <= ttl_sec * 1000", (ts,),
        ).fetchone()[0]
        pairs = self.conn.execute(
            f"""SELECT sender, recipient, state, COUNT(*) AS cnt FROM messages WHERE {active}
                GROUP BY sender, recipient, state
                ORDER BY cnt DESC, sender, recipient, state LIMIT 10""", (ts,),
        ).fetchall()
        items = self.conn.execute(
            f"""SELECT substr(id, 1, 8) AS id, sender, recipient, kind, state, active_stop,
                       substr(COALESCE(NULLIF(summary, ''), 'без темы'), 1, 90) AS summary
                FROM messages WHERE {active}
                ORDER BY active_stop DESC, priority DESC, seq DESC LIMIT 10""", (ts,),
        ).fetchall()
        return {
            "total": total, "stops": stops, "live_sessions": live,
            "by_pair": [dict(row) for row in pairs],
            "items": [dict(row, active_stop=bool(row["active_stop"])) for row in items],
        }

    def wake_metadata(self, rcpt: str) -> Row | None:
        return self.conn.execute(
            "SELECT state, transport, native_id, updated, error FROM wakes WHERE recipient=?",
            (rcpt,),
        ).fetchone()

    def stops(self, recipients: Addresses) -> list[Row]:
        placeholders = ",".join("?" for _ in recipients)
        return self.conn.execute(
            f"SELECT id, sender, topic, revision, summary, created FROM messages "
            f"WHERE recipient IN ({placeholders}) AND active_stop=1 ORDER BY seq ASC",
            recipients,
        ).fetchall()

    def inbox(self, cleaned: list[str], ts: int, limit: int) -> list[Row]:
        placeholders = ",".join("?" for _ in cleaned)
        return self.conn.execute(
            f"""
            SELECT id, sender, recipient, kind, summary, state, active_stop
            FROM messages
            WHERE recipient IN ({placeholders})
              AND (
                  active_stop = 1
                  OR (state IN ('queued', 'offered') AND (expires IS NULL OR expires > ?))
              )
            ORDER BY active_stop DESC, priority DESC, seq ASC
            LIMIT ?
            """,
            (*cleaned, ts, limit + 1),
        ).fetchall()

    def expire(self, now: int) -> None:
        self.conn.execute(
            "UPDATE messages SET state='expired', body=NULL "
            "WHERE state='queued' AND kind='status' AND expires IS NOT NULL AND expires <= ?",
            (now,),
        )
        self.conn.execute(
            "UPDATE messages SET state='needs-review' "
            "WHERE state='queued' AND kind='task' AND expires IS NOT NULL AND expires <= ?",
            (now,),
        )

    def session(self, session_id: str) -> Row | None:
        return self.conn.execute("SELECT * FROM sessions WHERE session_id = ?", (session_id,)).fetchone()

    def save_session(
        self, session_id: str, harness: str, kept_role: str, workspace: str, clean_pid: int | None,
        kept_transcript: str | None, meta_json: str, first_seen: int, ts: int, ttl_sec: int,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO sessions(session_id, harness, role, workspace, pid, transcript, metadata_json, first_seen, last_seen, ttl_sec)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                harness=excluded.harness,
                role=excluded.role,
                workspace=excluded.workspace,
                pid=excluded.pid,
                transcript=excluded.transcript,
                metadata_json=excluded.metadata_json,
                last_seen=excluded.last_seen,
                ttl_sec=excluded.ttl_sec
            """,
            (
                session_id,
                harness,
                kept_role,
                workspace,
                clean_pid,
                kept_transcript,
                meta_json,
                first_seen,
                ts,
                ttl_sec,
            ),
        )

    def sessions(self) -> list[Row]:
        return self.conn.execute("SELECT * FROM sessions ORDER BY last_seen DESC").fetchall()

    def by_key(self, sender: str, idem: str) -> Row | None:
        return self.conn.execute(
            "SELECT * FROM messages WHERE sender = ? AND idem = ?",
            (sender, idem),
        ).fetchone()

    def latest(self, sender: str, recipient: str, topic: str) -> Row | None:
        return self.conn.execute(
            "SELECT * FROM messages WHERE sender = ? AND recipient = ? AND topic = ? "
            "ORDER BY revision DESC LIMIT 1",
            (sender, recipient, topic),
        ).fetchone()

    def message(self, message_id: str) -> Row | None:
        return self.conn.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()

    def insert(self, record: Row) -> None:
        self.conn.execute(
            """
            INSERT INTO messages(
                id, sender, recipient, topic, revision, kind, priority,
                created, expires, state, body, summary, digest, idem,
                superseded_by, active_stop
            ) VALUES (:id, :sender, :recipient, :topic, :revision, :kind, :priority,
                      :created, :expires, :state, :body, :summary, :digest, :idem, :superseded_by, :active_stop)
            """,
            dict(record),
        )

    def supersede(self, msg_id: str, sender: str, recipient: str, topic: str, revision: int) -> None:
        self.conn.execute(
            "UPDATE messages SET state='superseded', body=NULL, superseded_by=? "
            "WHERE sender=? AND recipient=? AND topic=? AND revision<? "
            "AND state IN ('queued', 'needs-review') AND active_stop=0",
            (msg_id, sender, recipient, topic, revision),
        )
        self.conn.execute(
            "UPDATE messages SET superseded_by=? "
            "WHERE sender=? AND recipient=? AND topic=? AND revision<? "
            "AND state IN ('offered', 'delivered-to-context')",
            (msg_id, sender, recipient, topic, revision),
        )

    def requeue(self, recipients: Addresses, sender: str | None, cutoff: int) -> None:
        rcpt_placeholders = ",".join("?" for _ in recipients)
        self.conn.execute(
            f"UPDATE messages SET state='queued', offered=NULL "
            f"WHERE recipient IN ({rcpt_placeholders}) AND (? IS NULL OR sender=?) "
            f"AND state='offered' AND offered < ? "
            f"AND superseded_by IS NULL AND cancelled IS NULL",
            (*recipients, sender, sender, cutoff),
        )

    def candidates(self, recipients: Addresses, sender: str | None) -> list[Row]:
        rcpt_placeholders = ",".join("?" for _ in recipients)
        return self.conn.execute(
            f"SELECT * FROM messages WHERE recipient IN ({rcpt_placeholders}) "
            f"AND (? IS NULL OR sender=?) "
            f"AND state IN ('queued', 'needs-review') "
            f"ORDER BY priority DESC, seq ASC",
            (*recipients, sender, sender),
        ).fetchall()

    def mark_offered(self, message_id: str, ts: int) -> None:
        self.conn.execute("UPDATE messages SET state='offered', offered=? WHERE id=?", (ts, message_id))

    def for_recipient(self, message_id: str, recipients: Addresses) -> Row | None:
        rcpt_placeholders = ",".join("?" for _ in recipients)
        return self.conn.execute(
            f"SELECT * FROM messages WHERE id=? AND recipient IN ({rcpt_placeholders})",
            (message_id, *recipients),
        ).fetchone()

    def acknowledge(self, message_id: str, recipients: Addresses, ts: int, evidence: str) -> None:
        rcpt_placeholders = ",".join("?" for _ in recipients)
        self.conn.execute(
            f"UPDATE messages SET state='delivered-to-context', delivered=?, body=NULL, evidence=? "
            f"WHERE id=? AND recipient IN ({rcpt_placeholders}) AND state='offered'",
            (ts, evidence, message_id, *recipients),
        )

    def cancel(self, message_id: str, ts: int) -> None:
        self.conn.execute(
            "UPDATE messages SET "
            "state = CASE WHEN state IN ('queued', 'needs-review', 'offered') THEN 'cancelled' ELSE state END, "
            "cancelled=?, active_stop=0, body=NULL "
            "WHERE id=?",
            (ts, message_id),
        )

    def insert_control(
        self, control_id: str, actor: str, recipient: str, ts: int, control_body: str, digest: str,
        idem: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO messages(
                id, sender, recipient, kind, priority, created,
                state, body, summary, digest, idem
            ) VALUES (?, ?, ?, 'constraint', 90, ?, 'queued', ?, 'Явная отмена прежнего сообщения', ?, ?)
            """,
            (
                control_id,
                actor,
                recipient,
                ts,
                control_body,
                digest,
                idem,
            ),
        )

    def cancel_bulk(self, sender: str, recipients: Addresses, ts: int) -> list[str]:
        if not recipients:
            rows = self.conn.execute(
                "SELECT id FROM messages "
                "WHERE sender=? "
                "AND state IN ('queued', 'needs-review', 'offered') "
                "AND cancelled IS NULL "
                "ORDER BY seq ASC",
                (sender,),
            ).fetchall()
        else:
            rp = ",".join("?" for _ in recipients)
            rows = self.conn.execute(
                f"SELECT id FROM messages "
                f"WHERE sender=? AND recipient IN ({rp}) "
                f"AND state IN ('queued', 'needs-review', 'offered') "
                f"AND cancelled IS NULL "
                f"ORDER BY seq ASC",
                (sender, *recipients),
            ).fetchall()
        ids = [row["id"] for row in rows]
        if ids:
            placeholders = ",".join("?" for _ in ids)
            self.conn.execute(
                f"UPDATE messages SET state='cancelled', cancelled=?, active_stop=0, body=NULL "
                f"WHERE id IN ({placeholders})",
                (ts, *ids),
            )
        return ids

    def pending_wake(self, recipient: str) -> Row | None:
        return self.conn.execute(
            "SELECT id FROM messages WHERE recipient=? AND state IN ('queued', 'needs-review') "
            "AND kind != 'status' LIMIT 1",
            (recipient,),
        ).fetchone()

    def wake(self, recipient: str) -> Row | None:
        return self.conn.execute("SELECT * FROM wakes WHERE recipient=?", (recipient,)).fetchone()

    def reserve(self, recipient: str, token: str, ts: int) -> None:
        self.conn.execute(
            """
            INSERT INTO wakes(recipient, token, state, updated)
            VALUES (?, ?, 'reserved', ?)
            ON CONFLICT(recipient) DO UPDATE SET
                token=excluded.token,
                state='reserved',
                transport=NULL,
                native_id=NULL,
                updated=excluded.updated,
                error=NULL
            """,
            (recipient, token, ts),
        )

    def finish(
        self, recipient: str, token: str, state: str, transport: str, native_id: str | None,
        error: str | None, ts: int,
    ) -> None:
        self.conn.execute(
            "UPDATE wakes SET state=?, transport=?, native_id=?, error=?, updated=? "
            "WHERE recipient=? AND token=?",
            (state, transport, native_id, error, ts, recipient, token),
        )

    def remove_wake(self, recipient: str, token: str) -> None:
        self.conn.execute("DELETE FROM wakes WHERE recipient=? AND token=?", (recipient, token))
