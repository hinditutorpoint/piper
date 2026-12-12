"""Job records in SQLite."""

import json
import uuid
from datetime import datetime, timezone

from .db import get_db


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def create_job(user_id: int, kind: str, params: dict | None = None,
               input_path: str | None = None, source: str = "web") -> str:
    job_id = uuid.uuid4().hex
    now = utcnow()
    db = get_db()
    db.execute(
        """
        INSERT INTO jobs (id, user_id, kind, status, source, params, input_path,
                          created_at, updated_at)
        VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?)
        """,
        (job_id, user_id, kind, source, json.dumps(params or {}), input_path, now, now),
    )
    db.commit()
    return job_id


def get_job(job_id: str):
    return get_db().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def get_owned_job(job_id: str, user_id: int):
    """Fetch a job only when it belongs to ``user_id`` (IDOR prevention)."""
    return get_db().execute(
        "SELECT * FROM jobs WHERE id = ? AND user_id = ?", (job_id, user_id)
    ).fetchone()


def list_jobs(user_id: int, limit: int = 20):
    return get_db().execute(
        "SELECT * FROM jobs WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
        (user_id, limit),
    ).fetchall()


JOB_KINDS = ("tts", "compress", "translate", "ai_text", "ai_stt", "ai_vision")
JOB_STATUSES = ("queued", "processing", "completed", "failed")
JOB_SOURCES = ("web", "api")
SORT_COLUMNS = {
    "created_at": "created_at",
    "updated_at": "updated_at",
    "kind": "kind",
    "status": "status",
    "source": "source",
}


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def query_jobs(
    user_id: int,
    *,
    q: str = "",
    kind: str = "",
    status: str = "",
    source: str = "",
    sort: str = "created_at",
    order: str = "desc",
    page: int = 1,
    per_page: int = 15,
) -> dict:
    """Return paginated, filtered, and sorted jobs owned by ``user_id``."""
    q = (q or "").strip()[:100]
    kind = kind if kind in JOB_KINDS else ""
    status = status if status in JOB_STATUSES else ""
    source = source if source in JOB_SOURCES else ""
    sort_key = sort if sort in SORT_COLUMNS else "created_at"
    order_dir = "asc" if (order or "").lower() == "asc" else "desc"

    per_page = max(1, min(100, int(per_page)))
    page = max(1, int(page))

    clauses = ["user_id = ?"]
    params: list = [user_id]

    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if source:
        clauses.append("source = ?")
        params.append(source)
    if q:
        pattern = f"%{_escape_like(q)}%"
        clauses.append(
            "(id LIKE ? ESCAPE '\\' OR kind LIKE ? ESCAPE '\\' "
            "OR status LIKE ? ESCAPE '\\' OR COALESCE(output_name, '') LIKE ? ESCAPE '\\' "
            "OR params LIKE ? ESCAPE '\\' OR COALESCE(error, '') LIKE ? ESCAPE '\\')"
        )
        params.extend([pattern] * 6)

    where_sql = " AND ".join(clauses)
    db = get_db()
    total = db.execute(
        f"SELECT COUNT(*) FROM jobs WHERE {where_sql}", tuple(params)
    ).fetchone()[0]

    total_pages = max(1, (total + per_page - 1) // per_page)
    if page > total_pages:
        page = total_pages
    offset = (page - 1) * per_page

    order_col = SORT_COLUMNS[sort_key]
    order_sql = "ASC" if order_dir == "asc" else "DESC"
    # Secondary tie-breaker on rowid keeps pagination deterministic.
    rows = db.execute(
        f"""
        SELECT * FROM jobs
        WHERE {where_sql}
        ORDER BY {order_col} {order_sql}, rowid DESC
        LIMIT ? OFFSET ?
        """,
        (*params, per_page, offset),
    ).fetchall()

    return {
        "items": rows,
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": total_pages,
        "has_prev": page > 1,
        "has_next": page < total_pages,
        "q": q,
        "kind": kind,
        "status": status,
        "source": source,
        "sort": sort_key,
        "order": order_dir,
    }


def job_stats(user_id: int) -> dict:
    """Status counts for a user's jobs, used by the dashboard summary."""
    rows = get_db().execute(
        """
        SELECT status, COUNT(*) AS n
        FROM jobs WHERE user_id = ?
        GROUP BY status
        """,
        (user_id,),
    ).fetchall()
    stats = {"total": 0, "queued": 0, "processing": 0, "completed": 0, "failed": 0}
    for row in rows:
        stats["total"] += row["n"]
        if row["status"] in stats:
            stats[row["status"]] += row["n"]
    return stats


def enqueue_or_fail(job_id: str) -> bool:
    """Push a job to Redis; mark it failed if the queue is unavailable."""
    from redis.exceptions import RedisError

    from .queue import enqueue_job

    try:
        enqueue_job(job_id)
    except RedisError:
        now = utcnow()
        db = get_db()
        db.execute(
            """
            UPDATE jobs SET status = 'failed', error = ?, finished_at = ?,
                            updated_at = ?
            WHERE id = ?
            """,
            ("Job queue unavailable", now, now, job_id),
        )
        db.commit()
        return False
    return True


def job_params(row) -> dict:
    try:
        value = json.loads(row["params"] or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}
