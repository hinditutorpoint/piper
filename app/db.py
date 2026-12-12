"""SQLite access helpers.

A connection is opened per app context (per request / per worker job) and is
always configured with the required PRAGMAs.
"""

import sqlite3
from pathlib import Path

from flask import current_app, g

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        connection = sqlite3.connect(current_app.config["DATABASE"], timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA journal_mode = WAL")
        g.db = connection
    return g.db


def close_db(_exception=None):
    connection = g.pop("db", None)
    if connection is not None:
        connection.close()


def _ensure_user_columns(connection: sqlite3.Connection) -> None:
    """Add newer optional columns to databases created by earlier versions."""
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)")}
    if "display_name" not in columns:
        connection.execute(
            "ALTER TABLE users ADD COLUMN display_name TEXT NOT NULL DEFAULT ''"
        )
    if "ai_enabled" not in columns:
        connection.execute(
            "ALTER TABLE users ADD COLUMN ai_enabled INTEGER NOT NULL DEFAULT 0"
        )
    if "webhook_enabled" not in columns:
        connection.execute(
            "ALTER TABLE users ADD COLUMN webhook_enabled INTEGER NOT NULL DEFAULT 0"
        )
    if "webhook_url" not in columns:
        connection.execute(
            "ALTER TABLE users ADD COLUMN webhook_url TEXT NOT NULL DEFAULT ''"
        )
    if "webhook_secret" not in columns:
        connection.execute(
            "ALTER TABLE users ADD COLUMN webhook_secret TEXT NOT NULL DEFAULT ''"
        )
    if "webhook_active" not in columns:
        connection.execute(
            "ALTER TABLE users ADD COLUMN webhook_active INTEGER NOT NULL DEFAULT 0"
        )


_JOB_COLUMNS = (
    "id", "user_id", "kind", "status", "params", "input_path", "output_path",
    "output_mime", "output_name", "error", "attempts", "created_at",
    "updated_at", "started_at", "finished_at",
)


def _ensure_jobs_schema(connection: sqlite3.Connection) -> None:
    """Migrate older job tables to the current CHECK constraints and columns.

    SQLite cannot ALTER a CHECK constraint, so databases created before the
    ``translate`` job type existed are rebuilt with the current definition.
    """
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'jobs'"
    ).fetchone()
    if row and not all(
        k in (row["sql"] or "")
        for k in ("'translate'", "'ai_text'", "'ai_stt'", "'ai_vision'")
    ):
        foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]
        connection.execute("PRAGMA foreign_keys = OFF")
        try:
            connection.execute("BEGIN")
            connection.execute(
                """
                CREATE TABLE jobs_upgraded (
                    id          TEXT PRIMARY KEY,
                    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    kind        TEXT NOT NULL CHECK (kind IN ('tts', 'compress', 'translate', 'ai_text', 'ai_stt', 'ai_vision')),
                    status      TEXT NOT NULL DEFAULT 'queued'
                                CHECK (status IN ('queued', 'processing', 'completed', 'failed')),
                    params      TEXT NOT NULL DEFAULT '{}',
                    input_path  TEXT,
                    output_path TEXT,
                    output_mime TEXT,
                    output_name TEXT,
                    output_text TEXT,
                    error       TEXT,
                    attempts    INTEGER NOT NULL DEFAULT 0,
                    created_at  TEXT NOT NULL,
                    updated_at  TEXT NOT NULL,
                    started_at  TEXT,
                    finished_at TEXT
                )
                """
            )
            columns = ", ".join(_JOB_COLUMNS)
            connection.execute(
                f"INSERT INTO jobs_upgraded ({columns}) SELECT {columns} FROM jobs"
            )
            connection.execute("DROP TABLE jobs")
            connection.execute("ALTER TABLE jobs_upgraded RENAME TO jobs")
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_user_created "
                "ON jobs(user_id, created_at DESC)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)"
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.execute(f"PRAGMA foreign_keys = {foreign_keys}")

    columns = {row["name"] for row in connection.execute("PRAGMA table_info(jobs)")}
    if "output_text" not in columns:
        connection.execute("ALTER TABLE jobs ADD COLUMN output_text TEXT")
    if "source" not in columns:
        connection.execute(
            "ALTER TABLE jobs ADD COLUMN source TEXT NOT NULL DEFAULT 'web'"
        )


def init_db() -> None:
    Path(current_app.config["DATA_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(current_app.config["STORAGE_DIR"]).mkdir(parents=True, exist_ok=True)
    connection = get_db()
    connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    _ensure_user_columns(connection)
    _ensure_jobs_schema(connection)
    connection.commit()


def query(sql: str, args=(), one: bool = False):
    cursor = get_db().execute(sql, args)
    rows = cursor.fetchall()
    cursor.close()
    return (rows[0] if rows else None) if one else rows
