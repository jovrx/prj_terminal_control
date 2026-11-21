"""Project-scoped progress for managed merge requests."""

from .models import now_iso

MERGE_ACTIONS = {"submit", "prepare", "repair", "recheck", "confirm"}


def record(store, operation_id, stage, detail=""):
    if operation_id is None:
        return
    with store.transaction():
        store.db.execute(
            "INSERT INTO development_merge_events(operation_id,at,stage,detail) VALUES(?,?,?,?)",
            (operation_id, now_iso(), stage, detail[-6000:]),
        )


def stop_queued(store, operation_id, message, *, status="failed"):
    if operation_id is None:
        return
    with store.transaction():
        changed = store.db.execute(
            "UPDATE development_operations SET status=?,detail=? "
            "WHERE operation_id=? AND status='queued'",
            (status, message, operation_id),
        ).rowcount
        if changed:
            record(store, operation_id, status, message)


def _progress(row):
    error = row.pop("operation_error")
    row["attention"] = None
    if row["stash_state"] == "conflict":
        row["attention"] = {
            "message": "主目录改动恢复失败，备份已保留。请在主目录处理。",
            "next_action": None,
        }
    elif error and row["status"] != "merged":
        action = row["last_action"]
        if action == "repair" and row["status"] == "ready" and "主分支已变化" not in error:
            return row
        if "主分支已变化" in error:
            next_action, message = "prepare", "主分支已变化，请重新准备合并。"
        elif "主分支所在终端仍在执行任务或被占用" in error:
            next_action, message = "confirm", "主分支所在终端仍被占用，请等待空闲后再确认合入。"
        elif "集成提交已变化" in error:
            next_action, message = "recheck", "集成提交已变化，请重新检查。"
        else:
            next_action = action if row["request_id"] or action == "submit" else None
            if row["request_id"] and next_action == "submit":
                next_action = "prepare"
            message = error.splitlines()[0].strip() if error.strip() else "操作未完成。"
            if len(message) > 180:
                message = "操作未完成，请查看操作记录。"
        row["attention"] = {"message": message, "next_action": next_action}
    return row


def project_merges(store, project_id, entry_id=None, *, workspace_id=None):
    # An operation is shown on its own until a Git submission gives it a request ID.
    sql = """
        WITH entries AS (
            SELECT m.request_id AS id, m.request_id, m.workspace_id, m.title, m.branch,
                   m.target, m.source_sha, m.target_sha, m.result_sha, m.integration_path,
                   m.attempt, m.detail,
                   m.status, m.stash_state, m.rowid AS position
            FROM development_merges m JOIN development_workspaces w USING (workspace_id)
            WHERE w.project_id=?
            UNION ALL
            SELECT o.operation_id, NULL, o.workspace_id, o.title, o.branch, w.target,
                   NULL, NULL, NULL, NULL, 0, o.detail, o.status, NULL, o.rowid
            FROM development_operations o JOIN development_workspaces w USING (workspace_id)
            WHERE w.project_id=? AND o.branch IS NOT NULL AND o.request_id IS NULL
        ), latest AS (
            SELECT COALESCE(o.request_id, o.operation_id) AS id, MAX(e.id) AS event_id
            FROM development_merge_events e JOIN development_operations o USING (operation_id)
            JOIN development_workspaces w USING (workspace_id)
            WHERE w.project_id=?
            GROUP BY COALESCE(o.request_id, o.operation_id)
        )
        SELECT en.id,en.request_id,en.title,en.branch,en.target,en.source_sha,en.target_sha,
               en.result_sha,
               en.integration_path,en.attempt,CASE WHEN ? THEN en.detail ELSE '' END AS detail,
               CASE WHEN o.status IN ('queued','running') OR en.request_id IS NULL
                    THEN COALESCE(e.stage,en.status)
                    WHEN en.status='preparing' AND e.stage IN ('failed','interrupted')
                    THEN e.stage ELSE en.status END AS status,
               e.at AS updated_at, en.stash_state, o.action AS last_action,
               CASE WHEN o.status IN ('failed','interrupted') THEN e.detail ELSE '' END
                   AS operation_error
        FROM entries en LEFT JOIN latest l ON l.id=en.id
        LEFT JOIN development_merge_events e ON e.id=l.event_id
        LEFT JOIN development_operations o ON o.operation_id=e.operation_id
    """
    params = (project_id, project_id, project_id, entry_id is not None)
    if entry_id is None:
        if workspace_id is not None:
            sql += " WHERE en.workspace_id=?"
            params += (workspace_id,)
        rows = store._rows(sql + " ORDER BY l.event_id DESC, en.position DESC", params)
        return [_progress(row) for row in rows]
    with store.transaction():
        rows = store._rows(sql + " WHERE en.id=?", (*params, entry_id))
        if not rows:
            # Keep a link to a queued submission valid once it becomes a request.
            rows = store._rows(
                sql + " WHERE en.id=(SELECT request_id FROM development_operations "
                "WHERE operation_id=?)",
                (*params, entry_id),
            )
        if not rows:
            return None
        entry = rows[0]
        entry["events"] = store._rows(
            "SELECT e.id,e.operation_id,o.action,e.at,e.stage,e.detail "
            "FROM development_merge_events e JOIN development_operations o USING (operation_id) "
            "WHERE COALESCE(o.request_id,o.operation_id)=? ORDER BY e.id",
            (entry["id"],),
        )
        return _progress(entry)
