"""SQLite persistence layer for sessions, posted items, retries, and run logs."""

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class AuthSession:
    source: str
    access_token: str
    refresh_token: str | None
    client_uuid: str
    expires_at: str
    status: str
    updated_at: str


@dataclass(frozen=True)
class RetryItem:
    source: str
    post_id: str
    target_channel_id: str
    payload_json: str
    attempt_count: int
    next_retry_at: str
    last_error: str | None
    created_at: str


class Database:
    """Thin, atomic SQLite wrapper using WAL mode."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        self._init_pragmas_and_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_pragmas_and_schema(self) -> None:
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS auth_session (
                    source TEXT PRIMARY KEY,
                    access_token TEXT NOT NULL,
                    refresh_token TEXT,
                    client_uuid TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS source_state (
                    source TEXT PRIMARY KEY,
                    baseline_initialized INTEGER NOT NULL DEFAULT 0,
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    last_run_at TEXT,
                    last_success_at TEXT
                );

                CREATE TABLE IF NOT EXISTS posted_posts (
                    source TEXT NOT NULL,
                    post_id TEXT NOT NULL,
                    target_channel_id TEXT NOT NULL,
                    published_at TEXT NOT NULL,
                    sent_at TEXT NOT NULL,
                    discord_message_id TEXT,
                    PRIMARY KEY (source, post_id, target_channel_id)
                );

                CREATE TABLE IF NOT EXISTS retry_queue (
                    source TEXT NOT NULL,
                    post_id TEXT NOT NULL,
                    target_channel_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    next_retry_at TEXT NOT NULL,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (source, post_id, target_channel_id)
                );

                CREATE TABLE IF NOT EXISTS run_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    fetched_count INTEGER NOT NULL DEFAULT 0,
                    sent_count INTEGER NOT NULL DEFAULT 0,
                    error_summary TEXT
                );

                CREATE TABLE IF NOT EXISTS youtube_upcoming (
                    video_id TEXT PRIMARY KEY,
                    channel_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    detected_at TEXT NOT NULL
                );
                """
            )

    # --- Auth Session ---

    def get_auth_session(self, source: str) -> AuthSession | None:
        row = self._conn.execute(
            "SELECT * FROM auth_session WHERE source = ?",
            (source,),
        ).fetchone()
        if not row:
            return None
        return AuthSession(
            source=row["source"],
            access_token=row["access_token"],
            refresh_token=row["refresh_token"],
            client_uuid=row["client_uuid"],
            expires_at=row["expires_at"],
            status=row["status"],
            updated_at=row["updated_at"],
        )

    def save_auth_session_atomic(
        self,
        source: str,
        access_token: str,
        refresh_token: str | None,
        client_uuid: str,
        expires_at: str,
        status: str = "ACTIVE",
    ) -> None:
        now = utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO auth_session (
                    source, access_token, refresh_token, client_uuid, expires_at, status, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    access_token = excluded.access_token,
                    refresh_token = excluded.refresh_token,
                    client_uuid = excluded.client_uuid,
                    expires_at = excluded.expires_at,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (source, access_token, refresh_token, client_uuid, expires_at, status, now),
            )

    def mark_auth_expired(self, source: str) -> None:
        now = utc_now_iso()
        with self._conn:
            self._conn.execute(
                "UPDATE auth_session SET status = 'EXPIRED', updated_at = ? WHERE source = ?",
                (now, source),
            )

    # --- Source State & Baseline ---

    def is_baseline_initialized(self, source: str) -> bool:
        row = self._conn.execute(
            "SELECT baseline_initialized FROM source_state WHERE source = ?",
            (source,),
        ).fetchone()
        return bool(row and row["baseline_initialized"])

    def mark_baseline_initialized(self, source: str) -> None:
        now = utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO source_state (
                    source, baseline_initialized, consecutive_failures, last_run_at, last_success_at
                )
                VALUES (?, 1, 0, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    baseline_initialized = 1,
                    consecutive_failures = 0,
                    last_run_at = excluded.last_run_at,
                    last_success_at = excluded.last_success_at
                """,
                (source, now, now),
            )

    def record_run_success(self, source: str) -> None:
        now = utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO source_state (
                    source, baseline_initialized, consecutive_failures, last_run_at, last_success_at
                )
                VALUES (?, 0, 0, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    consecutive_failures = 0,
                    last_run_at = excluded.last_run_at,
                    last_success_at = excluded.last_success_at
                """,
                (source, now, now),
            )

    def record_run_failure(self, source: str) -> int:
        now = utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO source_state (
                    source, baseline_initialized, consecutive_failures, last_run_at
                )
                VALUES (?, 0, 1, ?)
                ON CONFLICT(source) DO UPDATE SET
                    consecutive_failures = source_state.consecutive_failures + 1,
                    last_run_at = excluded.last_run_at
                """,
                (source, now),
            )
            row = self._conn.execute(
                "SELECT consecutive_failures FROM source_state WHERE source = ?",
                (source,),
            ).fetchone()
            return int(row["consecutive_failures"]) if row else 1

    # --- Posted Posts ---

    def is_posted(self, source: str, post_id: str, target_channel_id: str) -> bool:
        row = self._conn.execute(
            """
            SELECT 1 FROM posted_posts
            WHERE source = ? AND post_id = ? AND target_channel_id = ?
            """,
            (source, post_id, target_channel_id),
        ).fetchone()
        return row is not None

    def any_posted_for_source(self, source: str, post_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM posted_posts WHERE source = ? AND post_id = ? LIMIT 1",
            (source, post_id),
        ).fetchone()
        return row is not None

    def get_posted_message_ids(
        self,
        source: str,
        post_id: str,
        target_channel_id: str,
    ) -> list[str]:
        row = self._conn.execute(
            """
            SELECT discord_message_id FROM posted_posts
            WHERE source = ? AND post_id = ? AND target_channel_id = ?
            """,
            (source, post_id, target_channel_id),
        ).fetchone()
        if not row or not row["discord_message_id"]:
            return []
        return [mid for mid in str(row["discord_message_id"]).split(",") if mid]

    def mark_posted(
        self,
        source: str,
        post_id: str,
        target_channel_id: str,
        published_at: str,
        discord_message_id: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO posted_posts (
                    source, post_id, target_channel_id, published_at, sent_at, discord_message_id
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, post_id, target_channel_id) DO NOTHING
                """,
                (source, post_id, target_channel_id, published_at, now, discord_message_id),
            )

    # --- Retry Queue ---

    def enqueue_retry(
        self,
        source: str,
        post_id: str,
        target_channel_id: str,
        payload_json: str,
        error: str,
        base_delay_seconds: int = 60,
    ) -> int:
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        with self._conn:
            existing = self._conn.execute(
                """
                SELECT attempt_count FROM retry_queue
                WHERE source = ? AND post_id = ? AND target_channel_id = ?
                """,
                (source, post_id, target_channel_id),
            ).fetchone()
            attempts = (int(existing["attempt_count"]) + 1) if existing else 1
            delay = min(base_delay_seconds * (2 ** (attempts - 1)), 3600)
            next_retry_at = (now_dt + timedelta(seconds=delay)).isoformat()

            self._conn.execute(
                """
                INSERT INTO retry_queue (
                    source, post_id, target_channel_id, payload_json,
                    attempt_count, next_retry_at, last_error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, post_id, target_channel_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    attempt_count = excluded.attempt_count,
                    next_retry_at = excluded.next_retry_at,
                    last_error = excluded.last_error
                """,
                (
                    source,
                    post_id,
                    target_channel_id,
                    payload_json,
                    attempts,
                    next_retry_at,
                    error,
                    now,
                ),
            )
            return attempts

    def get_due_retries(self, source: str, max_attempts: int = 10) -> list[RetryItem]:
        now = utc_now_iso()
        rows = self._conn.execute(
            """
            SELECT * FROM retry_queue
            WHERE source = ? AND next_retry_at <= ? AND attempt_count < ?
            ORDER BY created_at ASC
            """,
            (source, now, max_attempts),
        ).fetchall()
        return [
            RetryItem(
                source=r["source"],
                post_id=r["post_id"],
                target_channel_id=r["target_channel_id"],
                payload_json=r["payload_json"],
                attempt_count=r["attempt_count"],
                next_retry_at=r["next_retry_at"],
                last_error=r["last_error"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def delete_retry(self, source: str, post_id: str, target_channel_id: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                DELETE FROM retry_queue
                WHERE source = ? AND post_id = ? AND target_channel_id = ?
                """,
                (source, post_id, target_channel_id),
            )

    # --- Run Logs ---

    def log_run(
        self,
        started_at: str,
        finished_at: str,
        source: str,
        fetched_count: int,
        sent_count: int,
        error_summary: str | None = None,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO run_logs (
                    started_at, finished_at, source, fetched_count, sent_count, error_summary
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (started_at, finished_at, source, fetched_count, sent_count, error_summary),
            )

    # --- YouTube Upcoming Streams ---

    def upsert_youtube_upcoming(self, video_id: str, channel_id: str, title: str) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO youtube_upcoming (video_id, channel_id, title, detected_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(video_id) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    title = excluded.title
                """,
                (video_id, channel_id, title, utc_now_iso()),
            )

    def remove_youtube_upcoming(self, video_id: str) -> None:
        with self._conn:
            self._conn.execute(
                "DELETE FROM youtube_upcoming WHERE video_id = ?",
                (video_id,),
            )

    def list_youtube_upcoming(self) -> list[tuple[str, str, str]]:
        rows = self._conn.execute(
            "SELECT video_id, channel_id, title FROM youtube_upcoming ORDER BY detected_at ASC"
        ).fetchall()
        return [(r["video_id"], r["channel_id"], r["title"]) for r in rows]
