"""SQLite state tracking for Immich -> Pixel XL -> Google Photos sync."""

import sqlite3
from datetime import datetime, timezone
from typing import Dict, List, Optional


class SyncDB:
    """Tracks synced, pending, and skipped media files in SQLite."""

    def __init__(self, db_path: str):
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS files (
                source_path TEXT PRIMARY KEY,
                size_bytes INTEGER NOT NULL,
                mtime REAL NOT NULL,
                date_taken TEXT,
                remote_path TEXT,
                status TEXT NOT NULL,
                note TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_files_status_date ON files(status, date_taken)"
        )
        self.conn.commit()

    def get_status(self, source_path: str) -> Optional[sqlite3.Row]:
        cur = self.conn.execute(
            "SELECT * FROM files WHERE source_path = ?", (source_path,)
        )
        return cur.fetchone()

    def is_done_or_skipped(self, source_path: str, size_bytes: int, mtime: float) -> bool:
        """Return True if the file is already verified/pushed/skipped with matching size & mtime."""
        row = self.get_status(source_path)
        if not row:
            return False
        if row["size_bytes"] != size_bytes or abs(row["mtime"] - mtime) > 1.0:
            return False
        return row["status"] in ("verified_uploaded", "pushed", "skipped_too_large")

    def get_pushed_files(self) -> List[sqlite3.Row]:
        cur = self.conn.execute(
            "SELECT * FROM files WHERE status = 'pushed' ORDER BY updated_at ASC"
        )
        return cur.fetchall()

    def get_cached_map(self) -> Dict[str, tuple]:
        """Return {source_path: (size_bytes, mtime, status)} for all cached entries."""
        cur = self.conn.execute("SELECT source_path, size_bytes, mtime, status FROM files")
        return {r["source_path"]: (r["size_bytes"], r["mtime"], r["status"]) for r in cur.fetchall()}

    def bulk_upsert_scan(self, rows: List[tuple]) -> None:
        """Batch-insert/update newly scanned files in one transaction."""
        if not rows:
            return
        now = datetime.now(timezone.utc).isoformat()
        self.conn.executemany(
            """
            INSERT INTO files (source_path, size_bytes, mtime, date_taken, remote_path, status, note, updated_at)
            VALUES (?, ?, ?, ?, NULL, ?, NULL, ?)
            ON CONFLICT(source_path) DO UPDATE SET
                size_bytes = excluded.size_bytes,
                mtime = excluded.mtime,
                date_taken = excluded.date_taken,
                status = excluded.status,
                updated_at = excluded.updated_at
            """,
            [(p, sz, mt, dt, st, now) for (p, sz, mt, dt, st) in rows],
        )
        self.conn.commit()

    def get_queued(self, oldest_date_iso: str, limit: Optional[int] = None) -> List[sqlite3.Row]:
        """Return queued files >= oldest_date ordered oldest-first."""
        sql = (
            "SELECT * FROM files WHERE status = 'queued' AND date_taken >= ? "
            "ORDER BY date_taken ASC"
        )
        params: list = [oldest_date_iso]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return self.conn.execute(sql, params).fetchall()

    def upsert_file(
        self,
        source_path: str,
        size_bytes: int,
        mtime: float,
        status: str,
        date_taken: Optional[str] = None,
        remote_path: Optional[str] = None,
        note: Optional[str] = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """
            INSERT INTO files (source_path, size_bytes, mtime, date_taken, remote_path, status, note, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_path) DO UPDATE SET
                size_bytes = excluded.size_bytes,
                mtime = excluded.mtime,
                date_taken = COALESCE(excluded.date_taken, files.date_taken),
                remote_path = COALESCE(excluded.remote_path, files.remote_path),
                status = excluded.status,
                note = excluded.note,
                updated_at = excluded.updated_at
            """,
            (source_path, size_bytes, mtime, date_taken, remote_path, status, note, now),
        )
        self.conn.commit()

    def mark_status(self, source_path: str, status: str, note: Optional[str] = None) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "UPDATE files SET status = ?, note = ?, updated_at = ? WHERE source_path = ?",
            (status, note, now, source_path),
        )
        self.conn.commit()

    def summary(self) -> Dict[str, int]:
        cur = self.conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM files GROUP BY status"
        )
        return {row["status"]: row["cnt"] for row in cur.fetchall()}

    def close(self) -> None:
        self.conn.close()
