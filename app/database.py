from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from app.config import BotSettings, DB_PATH, SHANGHAI_TZ, now_shanghai


def _now_str() -> str:
    return now_shanghai().strftime("%Y-%m-%d %H:%M:%S")


class Database:
    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS kv_store (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS participated_posts (
                    mid TEXT PRIMARY KEY,
                    mblogid TEXT,
                    author_uid TEXT,
                    author_name TEXT,
                    post_url TEXT,
                    text_snippet TEXT,
                    comment_text TEXT,
                    did_repost INTEGER DEFAULT 0,
                    did_comment INTEGER DEFAULT 0,
                    did_follow INTEGER DEFAULT 0,
                    did_like INTEGER DEFAULT 0,
                    status TEXT NOT NULL,
                    reason TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS auto_follows (
                    uid TEXT PRIMARY KEY,
                    screen_name TEXT,
                    source_mid TEXT,
                    followed_at TEXT NOT NULL,
                    unfollowed_at TEXT,
                    status TEXT NOT NULL DEFAULT 'followed'
                );

                CREATE TABLE IF NOT EXISTS win_alerts (
                    alert_key TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    sender TEXT,
                    content TEXT NOT NULL,
                    url TEXT,
                    notified INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS run_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    level TEXT NOT NULL,
                    category TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS original_posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    content TEXT NOT NULL,
                    mid TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    error TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_participated_created
                    ON participated_posts(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_follows_status_time
                    ON auto_follows(status, followed_at);
                CREATE INDEX IF NOT EXISTS idx_logs_id
                    ON run_logs(id DESC);
                CREATE INDEX IF NOT EXISTS idx_original_posts_created
                    ON original_posts(created_at DESC);
                """
            )
            # Safe schema migration for existing SQLite databases
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(participated_posts)").fetchall()
            }
            if "did_like" not in cols:
                conn.execute(
                    "ALTER TABLE participated_posts ADD COLUMN did_like INTEGER DEFAULT 0"
                )

    # ---------- KV / Settings / Runtime State ----------

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM kv_store WHERE key = ?", (key,)
            ).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["value"])
            except json.JSONDecodeError:
                return row["value"]

    def set_kv(self, key: str, value: Any) -> None:
        encoded = json.dumps(value, ensure_ascii=False)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO kv_store (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, encoded, _now_str()),
            )

    def load_settings(self) -> BotSettings:
        raw = self.get_kv("bot_settings")
        if isinstance(raw, dict):
            return BotSettings.model_validate(raw)
        settings = BotSettings()
        self.save_settings(settings)
        return settings

    def save_settings(self, settings: BotSettings) -> None:
        self.set_kv("bot_settings", settings.to_dict())

    def get_runtime_state(self) -> dict[str, Any]:
        default = {
            "paused": False,
            "pause_reason": "",
            "logged_in": False,
            "account_uid": "",
            "account_name": "",
            "last_run_at": "",
            "last_win_check_at": "",
            "last_unfollow_at": "",
        }
        stored = self.get_kv("runtime_state", {})
        if isinstance(stored, dict):
            default.update(stored)
        return default

    def update_runtime_state(self, **kwargs: Any) -> dict[str, Any]:
        state = self.get_runtime_state()
        state.update(kwargs)
        self.set_kv("runtime_state", state)
        return state

    # ---------- Participated Posts ----------

    def is_post_seen(self, mid: str) -> bool:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM participated_posts WHERE mid = ?", (mid,)
            ).fetchone()
            return row is not None

    def count_today_participated(self) -> int:
        today_prefix = now_shanghai().strftime("%Y-%m-%d")
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM participated_posts
                WHERE status = 'success' AND created_at LIKE ?
                """,
                (f"{today_prefix}%",),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def record_post(
        self,
        *,
        mid: str,
        mblogid: str = "",
        author_uid: str = "",
        author_name: str = "",
        post_url: str = "",
        text_snippet: str = "",
        comment_text: str = "",
        did_repost: bool = False,
        did_comment: bool = False,
        did_follow: bool = False,
        did_like: bool = False,
        status: str = "success",
        reason: str = "",
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO participated_posts (
                    mid, mblogid, author_uid, author_name, post_url,
                    text_snippet, comment_text, did_repost, did_comment,
                    did_follow, did_like, status, reason, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mid) DO UPDATE SET
                    status = excluded.status,
                    reason = excluded.reason,
                    did_repost = excluded.did_repost,
                    did_comment = excluded.did_comment,
                    did_follow = excluded.did_follow,
                    did_like = excluded.did_like
                """,
                (
                    mid,
                    mblogid,
                    author_uid,
                    author_name,
                    post_url,
                    text_snippet[:300],
                    comment_text[:300],
                    int(did_repost),
                    int(did_comment),
                    int(did_follow),
                    int(did_like),
                    status,
                    reason[:300],
                    _now_str(),
                ),
            )

    def list_participated(self, limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if status:
                rows = conn.execute(
                    """
                    SELECT * FROM participated_posts
                    WHERE status = ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM participated_posts
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    # ---------- Auto Follows ----------

    def record_auto_follow(self, uid: str, screen_name: str, source_mid: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO auto_follows (
                    uid, screen_name, source_mid, followed_at, status
                )
                VALUES (?, ?, ?, ?, 'followed')
                """,
                (str(uid), screen_name, source_mid, _now_str()),
            )

    def get_due_unfollows(self, older_than_days: int, limit: int) -> list[dict[str, Any]]:
        cutoff = (now_shanghai() - timedelta(days=older_than_days)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM auto_follows
                WHERE status = 'followed' AND followed_at <= ?
                ORDER BY followed_at ASC
                LIMIT ?
                """,
                (cutoff, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_unfollowed(self, uid: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE auto_follows
                SET status = 'unfollowed', unfollowed_at = ?
                WHERE uid = ?
                """,
                (_now_str(), str(uid)),
            )

    def list_auto_follows(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM auto_follows
                ORDER BY followed_at DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def count_active_auto_follows(self) -> int:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM auto_follows WHERE status = 'followed'"
            ).fetchone()
            return int(row["cnt"]) if row else 0

    # ---------- Win Alerts ----------

    def record_win_alert(
        self,
        *,
        alert_key: str,
        source: str,
        sender: str,
        content: str,
        url: str = "",
        notified: bool = True,
    ) -> bool:
        """Insert a win alert if new. Returns True if newly inserted."""
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO win_alerts (
                    alert_key, source, sender, content, url, notified, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (alert_key, source, sender, content[:500], url, int(notified), _now_str()),
            )
            return cur.rowcount > 0

    def list_win_alerts(self, limit: int = 30) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM win_alerts ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- Logs ----------

    def add_log(self, level: str, category: str, message: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO run_logs (level, category, message, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (level.upper(), category, message[:1000], _now_str()),
            )
            # Keep latest 1000 log lines to avoid unbounded DB growth
            conn.execute(
                """
                DELETE FROM run_logs
                WHERE id NOT IN (
                    SELECT id FROM run_logs ORDER BY id DESC LIMIT 1000
                )
                """
            )

    def list_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM run_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    # ---------- Original Posts (AI) ----------

    def record_original_post(
        self,
        *,
        content: str,
        mid: str = "",
        status: str = "success",
        error: str = "",
        created_at: str | None = None,
    ) -> int:
        ts = created_at or _now_str()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO original_posts (content, mid, status, error, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (content[:500], str(mid or ""), status, error[:500], ts),
            )
            return int(cur.lastrowid or 0)

    def count_today_original_posts(
        self,
        status: str = "success",
        date_str: str | None = None,
    ) -> int:
        today_prefix = date_str or now_shanghai().strftime("%Y-%m-%d")
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM original_posts
                WHERE status = ? AND created_at LIKE ?
                """,
                (status, f"{today_prefix}%"),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def list_recent_original_contents(self, limit: int = 10) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT content FROM original_posts
                WHERE status = 'success' AND content != ''
                ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [str(r["content"]) for r in rows]

    def count_today_original_failures(self, date_str: str | None = None) -> int:
        return self.count_today_original_posts(status="failed", date_str=date_str)

    def get_last_original_post_time(self) -> datetime | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT created_at FROM original_posts
                WHERE status = 'success'
                ORDER BY created_at DESC, id DESC LIMIT 1
                """
            ).fetchone()
            if not row or not row["created_at"]:
                return None
            try:
                return datetime.strptime(row["created_at"], "%Y-%m-%d %H:%M:%S").replace(
                    tzinfo=SHANGHAI_TZ
                )
            except ValueError:
                return None
