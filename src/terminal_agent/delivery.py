"""Read-only local delivery reports. No commands, credentials or patches in list responses."""

import json
from pathlib import Path

from .acceptance import task_verdict
from .development import git
from .storage import Conflict, NotFound
from .verification import snapshot


def _attempt(store, task_id, final):
    task = store.get_task(task_id)
    proof = snapshot(store, task_id)
    delta = json.loads(proof["git_json"]) if proof else {}
    checks = store._rows(
        "SELECT status,evidence FROM version_checks WHERE task_id=?",
        (task_id,),
    )
    reviews = store._rows(
        "SELECT review_task_id,verdict,category FROM version_reviews WHERE task_id=?",
        (task_id,),
    )
    review = None
    if reviews and reviews[0]["review_task_id"]:
        reviewer = store.get_task(reviews[0]["review_task_id"])
        review = {
            "task_id": reviewer["task_id"],
            "agent": reviewer["agent"],
            "terminal_id": reviewer["terminal_id"],
            "status": reviewer["status"],
            "verdict": reviews[0]["verdict"],
            "category": reviews[0]["category"],
            "opinion": reviewer["result_summary"] or reviewer["error"],
            "screenshot_status": reviewer["screenshot_status"],
        }
    merges = []
    if delta.get("head") and task["development_workspace"]:
        merges = store._rows(
            "SELECT request_id,status,target,result_sha FROM development_merges "
            "WHERE workspace_id=? AND branch=? AND source_sha=?",
            (task["development_workspace"], delta["branch"], delta["head"]),
        )
    return {
        "task_id": task_id,
        "status": task["status"],
        "created_at": task["created_at"],
        "completed_at": task["completed_at"],
        "summary": task["result_summary"] or task["error"],
        "screenshot_status": task["screenshot_status"],
        "agent_verdict": task_verdict(store, task) if task["status"] == "COMPLETED" else None,
        "minimum_level": proof["minimum_level"] if proof else None,
        "check_status": checks[0]["status"] if checks else None,
        "verdict": final["verdict"] if final else None,
        "evidence": final["evidence"] if final else checks[0]["evidence"] if checks else "",
        "git": delta or None,
        "checks": json.loads(proof["checks_json"]) if proof else [],
        "review": review,
        "merge": merges[0] if merges else None,
    }


def report(manager, run_id):
    store = manager.store
    with store.lock:
        run = manager.autonomous.detail(run_id)
        drafts = store._rows(
            "SELECT d.requirement FROM roadmap_drafts d JOIN roadmap_plans p USING(plan_id) "
            "WHERE p.run_id=?",
            (run_id,),
        )
        finals = {a["task_id"]: a for a in run["attempts"]}
        # Older runs have only final attempts. Include interrupted and active attempts too.
        history = store._rows(
            "SELECT task_id,step_no FROM version_evidence WHERE run_id=? ORDER BY rowid",
            (run_id,),
        )
        versions = []
        for step in run["steps"]:
            ids = dict.fromkeys(
                a["task_id"]
                for a in (*run["attempts"], *history)
                if a["step_no"] == step["step_no"]
            )
            if step["task_id"]:
                ids[step["task_id"]] = None
            attempts = [_attempt(store, key, finals.get(key)) for key in ids]
            attempts.sort(key=lambda item: item["created_at"])
            versions.append(
                {
                    **step,
                    "attempts": attempts,
                    "retries": max(0, len(attempts) - 1),
                }
            )
        return {
            **{
                key: run[key]
                for key in (
                    "run_id",
                    "project_id",
                    "terminal_id",
                    "agent",
                    "created_at",
                    "updated_at",
                    "status",
                    "last_error",
                    "minimum_level",
                    "dependencies",
                )
            },
            "requirement": drafts[0]["requirement"] if drafts else None,
            "versions": versions,
        }


def patch(store, run_id, task_id):
    # Never accept paths, commits, revision expressions or flags from the client.
    with store.lock:
        proof = snapshot(store, task_id)
        if not proof or proof["run_id"] != run_id:
            raise NotFound("该计划没有此任务的差异。")
        delta = json.loads(proof["git_json"])
        if not delta.get("head"):
            raise NotFound("该任务没有已记录的 Git 差异。")
        task = store.get_task(task_id)
        project = store.get_project(task["task_project_id"])
        if project["directory_key"] != task["task_directory_key"]:
            raise Conflict("项目目录已变化。")
        root = Path(project["directory"])
    if Path(git(root, "rev-parse", "--show-toplevel")).resolve() != root.resolve():
        raise Conflict("无法确认原项目目录。")
    text = git(
        root,
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--no-renames",
        delta["base"],
        delta["head"],
        "--",
        raw=True,
    )
    return {"text": text[:100_000], "truncated": len(text) > 100_000}
