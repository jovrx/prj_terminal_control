"""Read-only operational totals. Do not include tasks, paths, user IDs or credentials."""

from .detector import BLOCKER_MESSAGES, UNKNOWN_CODEX_FOOTER
from .storage_maintenance import _reader


def runtime_summary(manager, gateway):
    store, settings = manager.store, manager.settings
    with _reader(store.path) as db:
        visible, unknown, footer = db.execute(
            "SELECT COUNT(*), COUNT(*) FILTER(WHERE agent='unknown'), "
            "COUNT(*) FILTER(WHERE reason=?) FROM terminals WHERE present=1 AND visible=1",
            (UNKNOWN_CODEX_FOOTER,),
        ).fetchone()
        counts = dict(db.execute("SELECT status,COUNT(*) FROM tasks GROUP BY status"))
        blockers = dict(db.execute(
            "SELECT error,COUNT(*) FROM tasks WHERE status='NEEDS_MANUAL_CHECK' AND reserved=1 "
            "AND error IN (?,?,?) GROUP BY error", tuple(BLOCKER_MESSAGES.values()),
        ))
        finished = sum(counts.get(s, 0) for s in ("COMPLETED", "FAILED", "TIMEOUT"))
        duration = db.execute(
            "SELECT AVG(duration_seconds) FROM tasks WHERE status='COMPLETED'"
        ).fetchone()[0]
        checks = dict(db.execute("SELECT status,COUNT(*) FROM version_checks GROUP BY status"))
        results = dict(db.execute("SELECT verdict,COUNT(*) FROM version_attempts GROUP BY verdict"))
        failed, retrying = db.execute(
            "SELECT COUNT(*) FILTER(WHERE notice_failed=1),"
            "COUNT(*) FILTER(WHERE notice_failed=0 AND notice_attempts>0 AND notified!=status "
            "AND NOT (tracking_overdue=1 AND overdue_notified=1 AND status IN "
            "('SENDING','RUNNING'))) "
            "FROM fleet_tasks WHERE source='feishu'"
        ).fetchone()
    with store.lock:
        nodes = []
        for machine in sorted({store.machine_id, *gateway.credentials}):
            local = machine == store.machine_id
            snapshot = gateway.snapshots.get(machine)
            online = gateway.online(machine)
            nodes.append(
                {
                    "machine_id": machine,
                    "online": online,
                    "acceptance": local or bool(online and snapshot and snapshot[6]),
                    "roadmap": local or bool(online and snapshot and snapshot[3]),
                    "project_groups": online and gateway.project_groups_supported(machine),
                }
            )
    return {
        "last_tick_at": manager.last_tick_at,
        "scheduler_error": bool(manager.last_error),
        "nodes": nodes,
        "terminal_detection": {
            "visible": visible,
            "unknown_agent": unknown,
            "unrecognized_codex_footer": footer,
        },
        "manual_blockers": {
            key: blockers.get(reason, 0) for key, reason in BLOCKER_MESSAGES.items()
        },
        "local_tasks": {
            "by_status": counts,
            "completion_rate": counts.get("COMPLETED", 0) / finished if finished else None,
            "average_completed_seconds": duration,
        },
        "local_checks": checks,
        "version_attempts": results,
        "notifications": store.notification_stats(),
        "fleet_notifications": {"failed": failed, "retrying": retrying},
        "screenshot_retention_days": settings.screenshot_retention_days,
    }
