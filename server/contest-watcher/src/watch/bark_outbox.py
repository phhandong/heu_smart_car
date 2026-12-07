"""Durable, credential-free Bark notification outbox for the watch database.

The check log is the source of truth. Ingesting an event and advancing the
high-water mark share one transaction. Delivery is at least once: if Bark
accepts a request and the process dies before recording success, its lease
expires and the notification can be replayed.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from time import time


_SCHEMA = """
CREATE TABLE IF NOT EXISTS bark_state (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    armed INTEGER NOT NULL DEFAULT 0 CHECK(armed IN (0,1)),
    scan_after INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO bark_state(singleton) VALUES (1);
CREATE TABLE IF NOT EXISTS bark_notifications (
    check_id INTEGER PRIMARY KEY REFERENCES check_runs(id) ON DELETE CASCADE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','sent','failed','cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0,
    available_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS bark_notifications_pending
    ON bark_notifications(available_at,check_id) WHERE status='pending';
CREATE TABLE IF NOT EXISTS bark_rounds (
    id INTEGER PRIMARY KEY,
    start_after INTEGER NOT NULL,
    end_at INTEGER,
    CHECK(end_at IS NULL OR end_at >= start_after)
);
CREATE UNIQUE INDEX IF NOT EXISTS bark_rounds_open ON bark_rounds((1)) WHERE end_at IS NULL;
CREATE INDEX IF NOT EXISTS bark_rounds_end ON bark_rounds(end_at);
"""

_MAX_ATTEMPTS = 5
_LEASE_SECONDS = 300
_FIRST_RETRY_SECONDS = 30


class Outbox:
    def __init__(self, db_file: Path | str, *, clock: Callable[[], float] = time):
        self.path = Path(db_file).resolve(strict=True)
        self._clock = clock
        with self._connect() as db:
            db.executescript(_SCHEMA)
        with self._connect(write=True) as db:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(bark_notifications)")}
            if "round_id" not in columns:
                db.execute("ALTER TABLE bark_notifications ADD COLUMN round_id INTEGER REFERENCES bark_rounds(id)")
            db.execute("""CREATE INDEX IF NOT EXISTS bark_notifications_round_pending
                        ON bark_notifications(round_id,available_at,check_id) WHERE status='pending'""")

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _high_water(db: sqlite3.Connection) -> int:
        return db.execute("SELECT coalesce(max(id), 0) FROM check_runs").fetchone()[0]

    def arm(self) -> bool:
        """Enable future events only; restarting while enabled keeps the queue."""
        with self._connect(write=True) as db:
            return db.execute(
                "UPDATE bark_state SET armed=1,scan_after=? WHERE singleton=1 AND armed=0",
                (self._high_water(db),),
            ).rowcount == 1

    def disarm(self) -> bool:
        """Disable and cancel every unsent notification, including leased ones."""
        with self._connect(write=True) as db:
            db.execute("UPDATE bark_notifications SET status='cancelled' WHERE status='pending'")
            return db.execute(
                "UPDATE bark_state SET armed=0,scan_after=? WHERE singleton=1 AND armed=1",
                (self._high_water(db),),
            ).rowcount == 1

    def is_armed(self) -> bool:
        with self._connect() as db:
            return bool(db.execute("SELECT armed FROM bark_state WHERE singleton=1").fetchone()[0])

    def begin_round(self) -> bool:
        """Create a persistent fence; nothing inside the round is eligible until it closes."""
        with self._connect(write=True) as db:
            if db.execute("SELECT 1 FROM bark_rounds WHERE end_at IS NULL").fetchone() is not None:
                return False
            db.execute("INSERT INTO bark_rounds(start_after) VALUES (?)", (self._high_water(db),))
            return True

    def finish_round(self) -> bool:
        with self._connect(write=True) as db:
            return db.execute("UPDATE bark_rounds SET end_at=? WHERE end_at IS NULL", (self._high_water(db),)).rowcount == 1

    def recover_round(self) -> bool:
        """On single-watcher startup, retain completed observations from an interrupted sweep."""
        return self.finish_round()

    def _ingest(self, db: sqlite3.Connection, now: float) -> bool:
        state = db.execute("SELECT armed,scan_after FROM bark_state WHERE singleton=1").fetchone()
        if not state["armed"]:
            return False
        open_round = db.execute("SELECT start_after FROM bark_rounds WHERE end_at IS NULL").fetchone()
        last = open_round["start_after"] if open_round else self._high_water(db)
        if last > state["scan_after"]:
            db.execute(
                """INSERT OR IGNORE INTO bark_notifications(check_id,round_id)
                SELECT c.id,(SELECT r.id FROM bark_rounds r WHERE r.end_at >= c.id AND r.start_after < c.id
                             ORDER BY r.end_at LIMIT 1)
                FROM check_runs c
                JOIN watch_targets t ON t.id=c.target_id
                JOIN post_versions v ON v.target_id=c.target_id AND v.version=c.version
                WHERE c.id > ? AND c.id <= ? AND c.outcome='changed' AND c.version >= 2 AND t.is_demo=0""",
                (state["scan_after"], last),
            )
            db.execute("UPDATE bark_state SET scan_after=? WHERE singleton=1", (last,))
        db.execute(
            """UPDATE bark_notifications SET status='failed'
               WHERE status='pending' AND attempts >= ? AND available_at <= ?""",
            (_MAX_ATTEMPTS, now),
        )
        return True

    @staticmethod
    def _lease(db: sqlite3.Connection, rows: list[sqlite3.Row], now: float) -> list[dict]:
        db.executemany(
            "UPDATE bark_notifications SET attempts=?,available_at=? WHERE check_id=?",
            ((r["attempt"], now + _LEASE_SECONDS, r["id"]) for r in rows),
        )
        return [dict(row) for row in rows]

    def pending(self, limit: int = 20) -> list[dict]:
        """Compatibility helper: lease singleton notifications, never part of a round."""
        limit = max(0, min(int(limit), 100))
        if not limit:
            return []
        now = self._clock()
        with self._connect(write=True) as db:
            if not self._ingest(db, now):
                return []
            rows = self._select(db, "q.round_id IS NULL AND q.available_at <= ? AND q.attempts < ?",
                                (now, _MAX_ATTEMPTS), limit=limit)
            return self._lease(db, rows, now)

    @staticmethod
    def _select(db: sqlite3.Connection, where: str, params: tuple, *, limit: int | None = None) -> list[sqlite3.Row]:
        query = """SELECT c.id AS id,c.target_id,c.version,v.title,t.display_name,t.url,c.checked_at,
                  coalesce(nullif(v.source_updated_at,''),c.checked_at) AS updated_at,q.attempts+1 AS attempt,q.round_id
                  FROM bark_notifications q JOIN check_runs c ON c.id=q.check_id
                  JOIN watch_targets t ON t.id=c.target_id
                  JOIN post_versions v ON v.target_id=c.target_id AND v.version=c.version
                  WHERE q.status='pending' AND """ + where + " ORDER BY q.check_id"
        if limit is not None:
            query += " LIMIT ?"
            params += (limit,)
        return db.execute(query, params).fetchall()

    def pending_delivery(self) -> list[dict]:
        """Lease the entire oldest available sweep or a standalone manual update."""
        now = self._clock()
        with self._connect(write=True) as db:
            if not self._ingest(db, now):
                return []
            first = db.execute(
                """SELECT q.check_id,q.round_id FROM bark_notifications q
                   WHERE q.status='pending' AND q.available_at <= ? AND q.attempts < ?
                     AND (q.round_id IS NULL OR NOT EXISTS (
                         SELECT 1 FROM bark_notifications other WHERE other.round_id=q.round_id AND other.status='pending'
                           AND (other.available_at > ? OR other.attempts >= ?)))
                   ORDER BY q.check_id LIMIT 1""",
                (now, _MAX_ATTEMPTS, now, _MAX_ATTEMPTS),
            ).fetchone()
            if first is None:
                return []
            rows = (self._select(db, "q.check_id=?", (first["check_id"],)) if first["round_id"] is None
                    else self._select(db, "q.round_id=?", (first["round_id"],)))
            return self._lease(db, rows, now)

    def mark_delivery(self, rows: list[dict], *, success: bool, retryable: bool = True) -> bool:
        """Acknowledge or retry the exact leased group in a single transaction."""
        if not rows:
            return False
        round_id = rows[0]["round_id"]
        attempts = {r["id"]: r["attempt"] for r in rows}
        if (len(attempts) != len(rows) or any(r["round_id"] != round_id for r in rows)
                or (round_id is None and len(rows) != 1)):
            return False
        with self._connect(write=True) as db:
            field, value = ("check_id", rows[0]["id"]) if round_id is None else ("round_id", round_id)
            active = db.execute(f"SELECT check_id,attempts FROM bark_notifications WHERE status='pending' AND {field}=?",
                                (value,)).fetchall()
            if attempts != {row["check_id"]: row["attempts"] for row in active} or min(attempts.values()) < 1:
                return False
            number = max(attempts.values())
            if success:
                status, next_at = "sent", 0
            elif retryable and number < _MAX_ATTEMPTS:
                status, next_at = "pending", self._clock() + _FIRST_RETRY_SECONDS * (2 ** (number - 1))
            else:
                status, next_at = "failed", 0
            db.executemany(
                "UPDATE bark_notifications SET status=?,available_at=? WHERE check_id=?",
                ((status, next_at, check_id) for check_id in attempts),
            )
            return True

    def mark_sent(self, check_id: int, attempt: int | None = None) -> bool:
        return self._finish(check_id, attempt, sent=True)

    def mark_failed(self, check_id: int, attempt: int | None = None, *, retryable: bool = True) -> bool:
        return self._finish(check_id, attempt, sent=False, retryable=retryable)

    def _finish(self, check_id: int, attempt: int | None, *, sent: bool, retryable: bool = False) -> bool:
        with self._connect(write=True) as db:
            old = db.execute(
                "SELECT attempts FROM bark_notifications WHERE check_id=? AND status='pending' AND round_id IS NULL",
                (check_id,),
            ).fetchone()
            if old is None or old["attempts"] == 0 or (attempt is not None and old["attempts"] != attempt):
                return False
            number = old["attempts"]
            if sent:
                status, next_at = "sent", 0
            elif retryable and number < _MAX_ATTEMPTS:
                status, next_at = "pending", self._clock() + _FIRST_RETRY_SECONDS * (2 ** (number - 1))
            else:
                status, next_at = "failed", 0
            return db.execute(
                "UPDATE bark_notifications SET status=?,available_at=? WHERE check_id=?",
                (status, next_at, check_id),
            ).rowcount == 1
