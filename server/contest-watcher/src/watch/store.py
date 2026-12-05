"""Durable local snapshots for the webpage watcher."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from difflib import unified_diff
import hashlib
import json
from pathlib import Path
import sqlite3
from time import monotonic, sleep
from uuid import uuid4


_SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_targets (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    is_demo INTEGER NOT NULL DEFAULT 0,
    latest_version INTEGER NOT NULL DEFAULT 0,
    read_version INTEGER NOT NULL DEFAULT 0,
    last_checked_at TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT NOT NULL DEFAULT '',
    missing_streak INTEGER NOT NULL DEFAULT 0,
    availability TEXT NOT NULL DEFAULT 'unknown',
    etag TEXT,
    last_modified TEXT,
    display_name TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 0,
    category TEXT NOT NULL DEFAULT '',
    archive_enabled INTEGER NOT NULL DEFAULT 1,
    archive_basis TEXT NOT NULL DEFAULT 'consent'
);
CREATE TABLE IF NOT EXISTS post_versions (
    target_id INTEGER NOT NULL REFERENCES watch_targets(id),
    version INTEGER NOT NULL,
    detected_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    article_html TEXT NOT NULL DEFAULT '',
    source_updated_at TEXT NOT NULL DEFAULT '',
    added INTEGER NOT NULL,
    deleted INTEGER NOT NULL,
    diff_json TEXT NOT NULL,
    PRIMARY KEY (target_id, version)
);
CREATE TABLE IF NOT EXISTS check_runs (
    id INTEGER PRIMARY KEY,
    target_id INTEGER NOT NULL REFERENCES watch_targets(id),
    checked_at TEXT NOT NULL,
    outcome TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT NOT NULL,
    http_status INTEGER,
    version INTEGER,
    restored INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS check_runs_target_id ON check_runs(target_id, id DESC);
"""

_CATALOG_COLUMNS = {
    "display_name": "TEXT NOT NULL DEFAULT ''",
    "priority": "INTEGER NOT NULL DEFAULT 0",
    "category": "TEXT NOT NULL DEFAULT ''",
    "archive_enabled": "INTEGER NOT NULL DEFAULT 1",
    "archive_basis": "TEXT NOT NULL DEFAULT 'consent'",
}

_VERSION_COLUMNS = {
    "article_html": "TEXT NOT NULL DEFAULT ''",
    "source_updated_at": "TEXT NOT NULL DEFAULT ''",
}


def _set_wal(db: sqlite3.Connection) -> None:
    # Changing the journal mode can report SQLITE_BUSY immediately even with
    # SQLite's busy timeout, e.g. when two processes first open a legacy DB.
    deadline = monotonic() + 10
    while True:
        try:
            if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                db.execute("PRAGMA journal_mode=WAL").fetchone()
            return
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
            if (code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} and "locked" not in str(exc)) or monotonic() >= deadline:
                raise
            sleep(0.05)


def _timestamp(value: str | datetime | None = None) -> str:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    dt = value if value is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _normalize_content(content: str) -> str:
    # Whitespace inside code blocks is significant. Only discard outer line endings.
    return content.replace("\r\n", "\n").replace("\r", "\n").strip("\n")


def _fingerprint(title: str, content: str) -> str:
    payload = json.dumps([title, content], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _diff(old_title: str, old_content: str, title: str, content: str) -> list[dict]:
    result = []
    if old_title != title:
        result.extend([
            {"op": "hunk", "text": "@@ 标题 @@"},
            {"op": "delete", "text": old_title},
            {"op": "add", "text": title},
        ])
    raw = unified_diff(
        old_content.split("\n") if old_content else [],
        content.split("\n") if content else [],
        lineterm="",
    )
    next(raw, None)  # Ignore the synthetic file headers, not any content lines.
    next(raw, None)
    ops = {"+": "add", "-": "delete", " ": "context"}
    for line in raw:
        if line.startswith("@@"):
            result.append({"op": "hunk", "text": line})
        else:
            result.append({"op": ops[line[0]], "text": line[1:]})
    return result


class Store:
    def __init__(self, path: str | Path):
        self._keeper = None
        self._uri = str(path) == ":memory:"
        if self._uri:
            self._db = f"file:watch-{uuid4().hex}?mode=memory&cache=shared"
            self._keeper = sqlite3.connect(self._db, uri=True, check_same_thread=False)
        else:
            self._db = str(Path(path).resolve())
            Path(self._db).parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as db:
            if not self._uri:
                _set_wal(db)
            db.executescript(_SCHEMA)
            # Serialize the schema inspection and additions across service/import processes.
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(watch_targets)")}
            for column, declaration in _CATALOG_COLUMNS.items():
                if column not in columns:
                    db.execute(f"ALTER TABLE watch_targets ADD COLUMN {column} {declaration}")
            version_columns = {row["name"] for row in db.execute("PRAGMA table_info(post_versions)")}
            for column, declaration in _VERSION_COLUMNS.items():
                if column not in version_columns:
                    db.execute(f"ALTER TABLE post_versions ADD COLUMN {column} {declaration}")

    @contextmanager
    def _connection(self, *, write: bool = False, snapshot: bool = False):
        db = sqlite3.connect(self._db, uri=self._uri, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            if write or snapshot:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _watch(row: sqlite3.Row | None) -> dict | None:
        if row is None:
            return None
        return {
            "id": row["id"],
            "url": row["url"],
            "title": row["title"],
            "unread": max(0, row["latest_version"] - max(1, row["read_version"])),
            "latest_version": row["latest_version"],
            "read_version": row["read_version"],
            "last_checked_at": row["last_checked_at"],
            "status": row["status"],
            "error": row["error"],
            "is_demo": bool(row["is_demo"]),
            "availability": row["availability"],
            "etag": row["etag"],
            "last_modified": row["last_modified"],
            "display_name": row["display_name"],
            "priority": row["priority"],
            "category": row["category"],
            "archive_enabled": bool(row["archive_enabled"]),
            "archive_basis": row["archive_basis"],
        }

    @staticmethod
    def _target(db: sqlite3.Connection, id: int) -> sqlite3.Row | None:
        return db.execute("SELECT * FROM watch_targets WHERE id=?", (id,)).fetchone()

    def add(self, url: str, *, title: str | None = None, is_demo: bool = False) -> dict:
        with self._connection(write=True) as db:
            db.execute(
                "INSERT INTO watch_targets(url,title,is_demo) VALUES (?,?,?) ON CONFLICT(url) DO NOTHING",
                (url, title or url, int(is_demo)),
            )
            row = db.execute("SELECT * FROM watch_targets WHERE url=?", (url,)).fetchone()
            return self._watch(row)

    def get(self, id: int) -> dict | None:
        with self._connection() as db:
            return self._watch(self._target(db, id))

    def list(self) -> list[dict]:
        with self._connection() as db:
            rows = db.execute("""SELECT t.*, v.detected_at AS latest_detected_at,
                    v.source_updated_at AS latest_source_updated_at,
                    coalesce(v.article_html != '', 0) AS latest_has_article_html
                FROM watch_targets t LEFT JOIN post_versions v
                  ON v.target_id=t.id AND v.version=t.latest_version
                ORDER BY t.priority DESC, t.is_demo, t.id""")
            return [dict(self._watch(row), latest_detected_at=row["latest_detected_at"],
                         latest_source_updated_at=row["latest_source_updated_at"],
                         latest_has_article_html=bool(row["latest_has_article_html"])) for row in rows]

    def rename(self, id: int, display_name: str) -> dict | None:
        with self._connection(write=True) as db:
            db.execute("UPDATE watch_targets SET display_name=? WHERE id=?", (display_name.strip(), id))
            return self._watch(self._target(db, id))

    def enable(self, ids: list[int]) -> int:
        """Enable the explicitly authorized targets, leaving prior history untouched."""
        with self._connection(write=True) as db:
            changed = db.executemany(
                """UPDATE watch_targets SET archive_enabled=1, archive_basis='consent',
                    status=CASE WHEN status='authorization_pending' THEN 'pending' ELSE status END,
                    error=CASE WHEN status='authorization_pending' THEN '' ELSE error END
                    WHERE id=? AND (archive_enabled=0 OR archive_basis!='consent')""",
                ((id,) for id in dict.fromkeys(ids)),
            )
            return changed.rowcount

    def upsert_catalog(self, entries: list[dict]) -> list[dict]:
        """Import a catalog without overwriting snapshots or existing approvals.

        Input URLs must already be canonical. Unspecified archival permission is false.
        """
        with self._connection(write=True) as db:
            urls: dict[str, None] = {}
            for entry in entries:
                url = entry["url"].strip()
                if not url:
                    raise ValueError("Catalog URL cannot be empty.")
                title = (entry.get("title") or "").strip() or url
                display_name = (entry.get("display_name") or "").strip()
                category = (entry.get("category") or "").strip()
                priority = entry.get("priority")
                if priority is not None and (type(priority) is not int or not -(2**63) <= priority < 2**63):
                    raise ValueError("Catalog priority must be a SQLite integer.")
                enabled = int(entry.get("archive_enabled") is True)
                basis = entry.get("archive_basis", "consent")
                if basis not in {"consent", "license"}:
                    raise ValueError("Catalog archival basis must be 'consent' or 'license'.")
                db.execute(
                    """INSERT INTO watch_targets
                       (url,title,display_name,priority,category,archive_enabled,archive_basis,status)
                       VALUES (?,?,?,coalesce(?,0),?,?,?,?)
                       ON CONFLICT(url) DO UPDATE SET
                       title=CASE WHEN excluded.title!=excluded.url AND
                           (watch_targets.latest_version=0 OR watch_targets.title=watch_targets.url OR watch_targets.title='')
                           THEN excluded.title ELSE watch_targets.title END,
                       display_name=CASE WHEN excluded.display_name!='' THEN excluded.display_name ELSE watch_targets.display_name END,
                       priority=coalesce(?,watch_targets.priority),
                       category=CASE WHEN excluded.category!='' THEN excluded.category ELSE watch_targets.category END,
                       archive_enabled=CASE WHEN watch_targets.archive_basis='license' AND
                           watch_targets.status='authorization_pending' AND excluded.archive_basis='license'
                           THEN watch_targets.archive_enabled
                           ELSE max(watch_targets.archive_enabled,excluded.archive_enabled) END,
                       archive_basis=CASE WHEN watch_targets.archive_enabled=1 AND watch_targets.archive_basis='consent'
                           THEN 'consent' WHEN excluded.archive_enabled=1 THEN excluded.archive_basis
                           ELSE watch_targets.archive_basis END,
                       error=CASE WHEN excluded.archive_enabled=1 AND watch_targets.status='authorization_pending'
                           AND NOT(watch_targets.archive_basis='license' AND excluded.archive_basis='license')
                           THEN '' ELSE watch_targets.error END,
                       status=CASE WHEN excluded.archive_enabled=1 AND watch_targets.status='authorization_pending'
                           AND NOT(watch_targets.archive_basis='license' AND excluded.archive_basis='license')
                           THEN 'pending' ELSE watch_targets.status END""",
                    (url, title, display_name, priority, category, enabled, basis,
                     "pending" if enabled else "authorization_pending", priority),
                )
                urls[url] = None
            return [self._watch(db.execute("SELECT * FROM watch_targets WHERE url=?", (url,)).fetchone()) for url in urls]

    def detail(self, id: int) -> dict | None:
        with self._connection(snapshot=True) as db:
            watch = self._watch(self._target(db, id))
            if watch is None:
                return None
            rows = db.execute(
                "SELECT version,detected_at,source_updated_at,added,deleted FROM post_versions WHERE target_id=? ORDER BY version DESC",
                (id,),
            )
            latest = db.execute(
                "SELECT version,title,content,article_html,detected_at,source_updated_at FROM post_versions WHERE target_id=? AND version=?",
                (id, watch["latest_version"]),
            ).fetchone()
            checks = db.execute(
                """SELECT checked_at,outcome,status,error,http_status,version,restored
                   FROM check_runs WHERE target_id=? ORDER BY id DESC LIMIT 15""",
                (id,),
            )
            return {
                "watch": watch,
                "versions": [dict(row) for row in rows],
                "latest": dict(latest) if latest is not None else None,
                "checks": [dict(row) for row in checks],
            }

    def version(self, id: int, version: int) -> dict | None:
        with self._connection() as db:
            row = db.execute(
                """SELECT version,title,content,article_html,detected_at,source_updated_at,added,deleted,diff_json
                   FROM post_versions WHERE target_id=? AND version=?""",
                (id, version),
            ).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["diff"] = json.loads(result.pop("diff_json"))
            return result

    def mark_read(self, id: int, through_version: int) -> dict | None:
        with self._connection(write=True) as db:
            db.execute(
                """UPDATE watch_targets SET read_version=max(read_version,min(?,latest_version))
                   WHERE id=?""",
                (through_version, id),
            )
            return self._watch(self._target(db, id))

    def due_ids(self, interval_seconds: int | float) -> list[int]:
        threshold = _timestamp(datetime.now(timezone.utc) - timedelta(seconds=interval_seconds))
        with self._connection() as db:
            rows = db.execute(
                """SELECT id FROM watch_targets WHERE is_demo=0 AND archive_enabled=1
                   AND status NOT IN ('blocked','authorization_pending')
                   AND (last_checked_at IS NULL OR last_checked_at<=?)
                   ORDER BY priority DESC,last_checked_at,id""",
                (threshold,),
            )
            return [row["id"] for row in rows]

    def html_pending_ids(self) -> list[int]:
        """Select existing snapshots that could gain article formatting in a one-pass backfill."""
        with self._connection() as db:
            rows = db.execute(
                """SELECT t.id FROM watch_targets t
                   JOIN post_versions v ON v.target_id=t.id AND v.version=t.latest_version
                   WHERE t.is_demo=0 AND t.archive_enabled=1
                   AND t.status NOT IN ('blocked','authorization_pending') AND v.article_html=''
                   ORDER BY t.priority DESC,t.last_checked_at,t.id""",
            )
            return [row["id"] for row in rows]

    def record(
        self,
        id: int,
        *,
        title: str = "",
        content: str = "",
        article_html: str = "",
        source_updated_at: str = "",
        outcome: str = "ok",
        error: str = "",
        http_status: int | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        detected_at: str | datetime | None = None,
    ) -> dict | None:
        with self._connection(write=True) as db:
            target = self._target(db, id)
            if target is None:
                return None
            if not target["archive_enabled"]:
                return self._watch(target)
            checked_at = _timestamp(detected_at)
            latest = target["latest_version"]
            previous = db.execute(
                """SELECT title,content,content_hash,article_html,source_updated_at
                   FROM post_versions WHERE target_id=? AND version=?""",
                (id, latest),
            ).fetchone()
            new_version = None
            streak = 0
            restored = False
            availability = target["availability"]
            display_title = target["title"]
            next_etag, next_modified = target["etag"], target["last_modified"]
            archive_enabled = target["archive_enabled"]

            if outcome == "authorization_pending":
                status = check_outcome = "authorization_pending"
                archive_enabled = 0
                next_etag, next_modified = None, None
            elif outcome in {"missing", "not_found", "unavailable"} or http_status in {404, 410}:
                streak = target["missing_streak"] + 1
                status = "unavailable" if streak >= 2 or availability == "unavailable" else "missing_pending"
                if status == "unavailable":
                    availability = "unavailable"
                check_outcome = "missing"
            elif outcome == "blocked" or http_status in {401, 403}:
                status, check_outcome = "blocked", "blocked"
            elif outcome in {"not_modified", "unchanged"} or http_status == 304:
                if previous is None:
                    status, check_outcome = "error", "error"
                    error = error or "收到未修改响应，但没有可用的正文基线。"
                    next_etag, next_modified = None, None
                else:
                    status, check_outcome, error = "active", "unchanged", ""
                    restored = availability == "unavailable"
                    availability = "reachable"
                    next_etag = etag if etag is not None else next_etag
                    next_modified = last_modified if last_modified is not None else next_modified
            elif outcome == "ok" and (http_status is None or 200 <= http_status < 300):
                content = _normalize_content(content)
                if not content.strip():
                    status, check_outcome = "error", "error"
                    error = error or "正文为空；未覆盖上一次有效版本。"
                else:
                    status, check_outcome, error = "active", "unchanged", ""
                    restored = availability == "unavailable"
                    availability = "reachable"
                    display_title = title.strip() or display_title
                    next_etag, next_modified = etag, last_modified
                    digest = _fingerprint(display_title, content)
                    if previous is None or digest != previous["content_hash"]:
                        new_version = latest + 1
                        diff = [] if previous is None else _diff(
                            previous["title"], previous["content"], display_title, content,
                        )
                        db.execute(
                            """INSERT INTO post_versions
                               (target_id,version,detected_at,content_hash,title,content,article_html,source_updated_at,added,deleted,diff_json)
                               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                            (id, new_version, checked_at, digest, display_title, content, article_html, source_updated_at,
                             sum(row["op"] == "add" for row in diff),
                             sum(row["op"] == "delete" for row in diff),
                             json.dumps(diff, ensure_ascii=False, separators=(",", ":"))),
                        )
                        latest = new_version
                        check_outcome = "baseline" if previous is None else "changed"
                    elif ((article_html and not previous["article_html"])
                          or (source_updated_at and not previous["source_updated_at"])):
                        # Complete a matching text snapshot instead of manufacturing
                        # a change event, changing the date, or clearing unread state.
                        db.execute(
                            "UPDATE post_versions SET article_html=?,source_updated_at=? WHERE target_id=? AND version=?",
                            (previous["article_html"] or article_html,
                             previous["source_updated_at"] or source_updated_at, id, latest),
                        )
            else:
                status, check_outcome = "error", outcome if outcome != "ok" else "error"

            db.execute(
                """INSERT INTO check_runs(target_id,checked_at,outcome,status,error,http_status,version,restored)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (id, checked_at, check_outcome, status, error, http_status, new_version, int(restored)),
            )
            db.execute(
                """UPDATE watch_targets
                   SET title=?,latest_version=?,last_checked_at=?,status=?,error=?,missing_streak=?,
                       availability=?,etag=?,last_modified=?,archive_enabled=? WHERE id=?""",
                (display_title, latest, checked_at, status, error, streak,
                 availability, next_etag, next_modified, archive_enabled, id),
            )
            return self._watch(self._target(db, id))
