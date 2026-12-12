"""Delete uploaded inputs and generated outputs older than FILE_TTL_HOURS."""

import os
import time
from pathlib import Path

from flask import current_app

from .db import get_db
from .jobs import utcnow


def cleanup_expired_files(ttl_hours: float | None = None) -> int:
    app = current_app
    ttl = app.config["FILE_TTL_HOURS"] if ttl_hours is None else ttl_hours
    cutoff = time.time() - (ttl * 3600)
    storage_dir = Path(app.config["STORAGE_DIR"])
    db = get_db()
    removed = 0

    rows = db.execute(
        "SELECT id, status, input_path, output_path FROM jobs"
    ).fetchall()

    referenced: set[str] = set()
    for row in rows:
        for path in (row["input_path"], row["output_path"]):
            if path:
                referenced.add(os.path.normpath(path))

        # Never touch files of a job that is currently being processed.
        if row["status"] == "processing":
            continue

        for column in ("input_path", "output_path"):
            path = row[column]
            if not path:
                continue
            try:
                if not (os.path.isfile(path) and os.path.getmtime(path) < cutoff):
                    continue
                os.remove(path)
                removed += 1
                now = utcnow()
                if column == "input_path":
                    db.execute(
                        "UPDATE jobs SET input_path = NULL, updated_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
                else:
                    db.execute(
                        "UPDATE jobs SET output_path = NULL, updated_at = ? WHERE id = ?",
                        (now, row["id"]),
                    )
            except OSError:
                app.logger.exception("Failed to remove expired file %s", path)

    # Orphan files (e.g. left behind by a crashed worker).
    if storage_dir.is_dir():
        for entry in storage_dir.iterdir():
            if not entry.is_file():
                continue
            if os.path.normpath(str(entry)) in referenced:
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
                    removed += 1
            except OSError:
                app.logger.exception("Failed to remove orphan file %s", entry)

    db.commit()
    return removed
