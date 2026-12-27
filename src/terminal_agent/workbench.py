"""Read-only workbench projections; do not return prompts, result bodies or paths."""

from .models import STOPPED


def plans(store, owner=None):
    route = ""
    if owner:
        route = (
            " JOIN feishu_autonomous_routes f ON f.run_id=r.run_id "
            "AND f.app_id=? AND f.user_id=? AND f.chat_id=? "
        )
    return store._rows(
        """
        WITH ranked AS (
            SELECT r.run_id,r.project_id,r.terminal_id,r.agent,r.status,r.updated_at,
                   ROW_NUMBER() OVER (PARTITION BY r.project_id ORDER BY r.updated_at DESC,
                        r.rowid DESC) AS position
            FROM autonomous_runs r """
        + route
        + """ WHERE r.status!='CANCELLED'
        )
        SELECT a.run_id,a.project_id,a.terminal_id,a.agent,a.status,p.name AS project_name,
               COUNT(s.step_no) AS total, SUM(s.status='COMPLETED') AS done
        FROM ranked a JOIN projects p USING(project_id) JOIN autonomous_steps s USING(run_id)
        WHERE a.position=1 OR a.status!='COMPLETED'
        GROUP BY a.run_id ORDER BY a.updated_at DESC
    """,
        owner or (),
    )


def snapshot(store, gateway):
    with store.lock:
        merges = store._rows("""
            SELECT w.project_id,m.request_id AS id,m.title,
                   CASE WHEN m.stash_state='conflict' THEN 'conflict' ELSE m.status END AS status
            FROM development_merges m JOIN development_workspaces w USING(workspace_id)
            WHERE m.status IN ('ready','failed','conflict') OR m.stash_state='conflict'
            ORDER BY m.rowid DESC
        """)
        return {
            "runs": plans(store),
            "merges": merges,
            "machines": [
                {
                    "name": m["name"],
                    "machine_id": m["machine_id"],
                    "online": m["online"],
                    "idle": [t.agent for t in m["terminals"] if t.ready],
                }
                for m in gateway.console_inventory()
                if not m["local"]
            ]
            if gateway
            else [],
            "remote": _remote_tasks(store) if gateway else [],
        }


def _remote_tasks(store):
    placeholders = ",".join("?" for _ in STOPPED)
    return store._rows(
        f"""
        SELECT machine_id,machine_name,project_name,terminal_name,status,agent,task_id,source
        FROM fleet_tasks WHERE finished=0
        UNION ALL
        SELECT t.machine_id,m.name,t.project_name,t.terminal_name,t.status,t.agent,t.task_id,'node'
        FROM fleet_node_tasks t JOIN machines m USING(machine_id)
        WHERE t.status NOT IN ({placeholders})
    """,
        tuple(STOPPED),
    )
