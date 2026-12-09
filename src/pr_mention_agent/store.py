"""SQLite state store for deduplication, poll cursors, PR cache, and run history."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS cursors (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS pr_cache (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    is_pr INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (repo, number)
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT UNIQUE NOT NULL,
    repo TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    source_id TEXT NOT NULL,
    target_user TEXT NOT NULL,
    requester TEXT NOT NULL,
    head_sha TEXT NOT NULL DEFAULT '',
    agent_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    response_mode TEXT NOT NULL DEFAULT '',
    publish_mode TEXT NOT NULL DEFAULT '',
    html_url TEXT NOT NULL DEFAULT '',
    local_draft_path TEXT NOT NULL DEFAULT '',
    draft_json_path TEXT NOT NULL DEFAULT '',
    review_id INTEGER,
    summary_preview TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_repo_pr ON runs(repo, pr_number);
"""


class StateStore:
    """Thread-safe SQLite store (opens short-lived connections in WAL mode)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            self._migrate(conn)

    def _migrate(self, conn: sqlite3.Connection) -> None:
        cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        if "draft_json_path" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN draft_json_path TEXT NOT NULL DEFAULT ''")
        if "review_id" not in cols:
            conn.execute("ALTER TABLE runs ADD COLUMN review_id INTEGER")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    # --- Cursors ---

    def get_cursor(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM cursors WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def set_cursor(self, key: str, value: str) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO cursors(key, value, updated_at) VALUES(?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )

    # --- Issue -> PR cache ---

    def get_is_pr(self, repo: str, number: int) -> bool | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT is_pr FROM pr_cache WHERE repo = ? AND number = ?",
                (repo, number),
            ).fetchone()
            return bool(row["is_pr"]) if row else None

    def set_is_pr(self, repo: str, number: int, is_pr: bool) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO pr_cache(repo, number, is_pr, updated_at) VALUES(?, ?, ?, ?)
                ON CONFLICT(repo, number) DO UPDATE SET is_pr = excluded.is_pr, updated_at = excluded.updated_at
                """,
                (repo, number, 1 if is_pr else 0, now),
            )

    # --- Run deduplication & audit log ---

    def is_processed(self, dedupe_key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM runs WHERE dedupe_key = ?", (dedupe_key,)).fetchone()
            return row is not None

    def try_claim(
        self,
        *,
        dedupe_key: str,
        repo: str,
        pr_number: int,
        event_type: str,
        source_id: str,
        target_user: str,
        requester: str,
        agent_name: str,
        publish_mode: str,
    ) -> bool:
        """Atomically claim a mention event; returns False if already claimed/processed."""
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO runs(
                    dedupe_key, repo, pr_number, event_type, source_id,
                    target_user, requester, agent_name, status, publish_mode,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'in_progress', ?, ?, ?)
                """,
                (
                    dedupe_key,
                    repo,
                    pr_number,
                    event_type,
                    source_id,
                    target_user,
                    requester,
                    agent_name,
                    publish_mode,
                    now,
                    now,
                ),
            )
            return cur.rowcount == 1

    def update_run(
        self,
        dedupe_key: str,
        *,
        status: str,
        head_sha: str | None = None,
        response_mode: str | None = None,
        html_url: str | None = None,
        local_draft_path: str | None = None,
        draft_json_path: str | None = None,
        review_id: int | None = None,
        summary_preview: str | None = None,
        detail: str | None = None,
    ) -> None:
        now = utc_now_iso()
        fields: list[str] = ["status = ?", "updated_at = ?"]
        params: list[Any] = [status, now]
        for col, val in (
            ("head_sha", head_sha),
            ("response_mode", response_mode),
            ("html_url", html_url),
            ("local_draft_path", local_draft_path),
            ("draft_json_path", draft_json_path),
            ("review_id", review_id),
            ("summary_preview", summary_preview),
            ("detail", detail),
        ):
            if val is not None:
                fields.append(f"{col} = ?")
                params.append(val)
        params.append(dedupe_key)
        with self._connect() as conn:
            conn.execute(f"UPDATE runs SET {', '.join(fields)} WHERE dedupe_key = ?", params)

    def update_run_by_id(
        self,
        run_id: int,
        *,
        status: str,
        html_url: str | None = None,
        detail: str | None = None,
    ) -> None:
        now = utc_now_iso()
        fields: list[str] = ["status = ?", "updated_at = ?"]
        params: list[Any] = [status, now]
        if html_url is not None:
            fields.append("html_url = ?")
            params.append(html_url)
        if detail is not None:
            fields.append("detail = ?")
            params.append(detail)
        params.append(run_id)
        with self._connect() as conn:
            conn.execute(f"UPDATE runs SET {', '.join(fields)} WHERE id = ?", params)

    def get_run(self, run_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
            return dict(row) if row else None

    def list_draft_runs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM runs
                WHERE status IN ('drafted', 'draft_saved_locally', 'dry_run')
                ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_claim(self, dedupe_key: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM runs WHERE dedupe_key = ?", (dedupe_key,))

    def list_runs(
        self,
        *,
        limit: int = 20,
        repo: str | None = None,
        target_user: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if repo:
            clauses.append("repo = ?")
            params.append(repo)
        if target_user:
            clauses.append("LOWER(target_user) = LOWER(?)")
            params.append(target_user)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM runs {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def summary_counts(self) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM runs GROUP BY status").fetchall()
            return {str(r["status"]): int(r["cnt"]) for r in rows}
