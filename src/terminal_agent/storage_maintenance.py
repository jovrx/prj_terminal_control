import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from time import monotonic

from .storage import Conflict

SCREENSHOT_CANDIDATES = (
    " FROM task_screenshots s JOIN tasks t USING(task_id) "
    "WHERE t.screenshot_status='captured' AND julianday(t.screenshot_at)<julianday(?)"
)
FLEET_SCREENSHOT_CANDIDATES = (
    " FROM fleet_result_images i JOIN fleet_tasks t USING(task_id) "
    "WHERE i.captured_at<? AND (i.delivered=1 OR t.source IN ('web','fleet_autonomous'))"
)


def _has_fleet_images(db):
    columns = db.execute("PRAGMA table_info(fleet_result_images)")
    return any(row[1] == "captured_at" for row in columns)


def _reader(path):
    return closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True))


def _size(path):
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0  # SQLite can remove WAL and SHM files when connections close.


def usage(path):
    with _reader(path) as db:
        tasks, instructions, results, summaries, screenshots, png = db.execute("""
            SELECT COUNT(*), COALESCE(SUM(length(CAST(instruction AS BLOB))), 0),
                   (SELECT COALESCE(SUM(length(CAST(text AS BLOB))), 0) FROM task_result_texts),
                   COALESCE(SUM(length(CAST(result_summary AS BLOB))), 0),
                   (SELECT COUNT(*) FROM task_screenshots),
                   (SELECT COALESCE(SUM(length(png)), 0) FROM task_screenshots)
            FROM tasks
        """).fetchone()
        if _has_fleet_images(db):
            fleet_count, fleet_bytes = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(length(png)), 0) FROM fleet_result_images"
            ).fetchone()
            screenshots += fleet_count
            png += fleet_bytes
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        free_pages = db.execute("PRAGMA freelist_count").fetchone()[0]
        return {
            "database_bytes": _size(path),
            "wal_bytes": _size(path.with_name(path.name + "-wal")),
            "shm_bytes": _size(path.with_name(path.name + "-shm")),
            "reusable_bytes": page_size * free_pages,
            "task_count": tasks,
            "instruction_bytes": instructions,
            "result_text_bytes": results,
            "result_summary_bytes": summaries,
            "screenshot_count": screenshots,
            "screenshot_bytes": png,
        }


def backup(path, destination):
    # Use a separate source connection so the worker can continue to update tasks.
    deadline = monotonic() + 120

    def progress(_status, _remaining, _total):
        if monotonic() > deadline:
            raise TimeoutError("SQLite backup timed out")

    with _reader(path) as source, closing(sqlite3.connect(destination)) as target:
        source.backup(target, pages=256, progress=progress)
        target.execute("PRAGMA journal_mode=DELETE")
        if target.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise sqlite3.DatabaseError("SQLite backup failed the integrity check")


def screenshot_preview(path, retention_days):
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    with _reader(path) as db:
        count, size = db.execute(
            "SELECT COUNT(*), COALESCE(SUM(length(s.png)), 0)" + SCREENSHOT_CANDIDATES,
            (cutoff.isoformat(),),
        ).fetchone()
        if _has_fleet_images(db):
            fleet_count, fleet_bytes = db.execute(
                "SELECT COUNT(*), COALESCE(SUM(length(i.png)), 0)" + FLEET_SCREENSHOT_CANDIDATES,
                (cutoff.timestamp(),),
            ).fetchone()
            count += fleet_count
            size += fleet_bytes
    return {"cutoff": cutoff.isoformat(), "count": count, "bytes": size}


def run_retention(store, settings):
    if settings.screenshot_retention_days is None:
        return None
    cutoff = datetime.now(UTC) - timedelta(days=settings.screenshot_retention_days)
    return prune_screenshots(store, cutoff, automatic=True)


def prune_screenshots(store, cutoff, *, automatic=False):
    if cutoff > datetime.now(UTC) - timedelta(days=1):
        raise Conflict("截图至少需要保留一天，请重新预览清理范围。")
    count = size = 0
    candidates = SCREENSHOT_CANDIDATES
    if automatic:
        candidates += (
            " AND NOT EXISTS (SELECT 1 FROM feishu_task_routes r WHERE r.task_id=t.task_id "
            "AND r.last_status!=t.status)"
            " AND NOT EXISTS (SELECT 1 FROM version_checks c WHERE c.task_id=t.task_id "
            "AND c.status IN ('PENDING','RUNNING','CANCELLING','REVIEWING'))"
        )
    last_id = ""
    while True:
        # Commit each batch so long histories do not hold the scheduler's write lock throughout.
        with store.transaction():
            rows = store.db.execute(
                "SELECT s.task_id, length(s.png) AS size"
                + candidates
                + " AND s.task_id>? ORDER BY s.task_id LIMIT 25",
                (cutoff.isoformat(), last_id),
            ).fetchall()
            if not rows:
                break
            ids = [row["task_id"] for row in rows]
            store.db.executemany(
                "UPDATE tasks SET screenshot_status='pruned' WHERE task_id=?",
                ((task_id,) for task_id in ids),
            )
            store.db.executemany(
                "DELETE FROM task_screenshots WHERE task_id=?", ((task_id,) for task_id in ids)
            )
        count += len(rows)
        size += sum(row["size"] for row in rows)
        last_id = ids[-1]
    with store.lock:
        has_fleet = _has_fleet_images(store.db)
    if has_fleet:
        while True:
            with store.transaction():
                rows = store.db.execute(
                    "SELECT i.task_id, length(i.png) AS size" + FLEET_SCREENSHOT_CANDIDATES
                    + " ORDER BY i.task_id LIMIT 25", (cutoff.timestamp(),),
                ).fetchall()
                if not rows:
                    break
                store.db.executemany(
                    "DELETE FROM fleet_result_images WHERE task_id=?",
                    ((row["task_id"],) for row in rows),
                )
            count += len(rows)
            size += sum(row["size"] for row in rows)
    return {"count": count, "bytes": size}
