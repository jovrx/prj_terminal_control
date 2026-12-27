"""Project-level statistics over retained local records, not terminal's current binding."""


def metrics(store, project_id):
    tasks = store._rows(
        """
        SELECT COUNT(*) AS finished_tasks, AVG(status='COMPLETED') AS completion_rate,
               SUM(CASE WHEN time_basis='observed_running' THEN duration_seconds END)
                   AS observed_seconds
        FROM tasks WHERE task_project_id=? AND input_kind='task'
        AND status IN ('COMPLETED','FAILED','TIMEOUT','CANCELLED','NEEDS_MANUAL_CHECK')
    """,
        (project_id,),
    )[0]
    attention = store._rows(
        """
        SELECT COUNT(*) AS attention_events FROM history h JOIN tasks t USING(task_id)
        WHERE t.task_project_id=? AND h.status IN ('WAITING_APPROVAL','NEEDS_MANUAL_CHECK')
    """,
        (project_id,),
    )[0]
    # One independent outcome per evaluated attempt. A PASS without checks is self-report.
    checks = store._rows(
        """
        SELECT COUNT(*) AS independent_attempts,
               AVG(c.status='PASS' AND a.verdict='PASS') AS independent_rate
        FROM version_attempts a JOIN autonomous_runs r USING(run_id)
        JOIN version_checks c USING(task_id)
        WHERE r.project_id=? AND a.step_no>=0 AND c.status IN ('PASS','FAIL')
    """,
        (project_id,),
    )[0]
    versions = store._rows(
        """
        WITH ranked AS (
            SELECT a.run_id,a.step_no,a.verdict,a.updated_at,t.created_at,
                   ROW_NUMBER() OVER(PARTITION BY a.run_id,a.step_no ORDER BY a.rowid) AS n
            FROM version_attempts a JOIN autonomous_runs r USING(run_id)
            LEFT JOIN tasks t ON t.task_id=a.task_id
            WHERE r.project_id=? AND a.step_no>=0
        ), steps AS (
            SELECT MAX(CASE WHEN n=1 THEN verdict='PASS' END) AS first_pass,
                   COUNT(*)-1 AS repairs,
                   MIN(CASE WHEN verdict='PASS' THEN julianday(updated_at) END)
                   - MIN(CASE WHEN n=1 THEN julianday(created_at) END) AS days
            FROM ranked GROUP BY run_id,step_no
        )
        SELECT COUNT(*) AS evaluated_versions, AVG(first_pass) AS first_pass_rate,
               AVG(repairs) AS avg_repairs,
               ROUND(AVG(CASE WHEN days>=0 THEN days*86400 END), 2) AS avg_delivery_seconds
        FROM steps
    """,
        (project_id,),
    )[0]
    return tasks | attention | checks | versions | {"tokens": None, "cost": None}
