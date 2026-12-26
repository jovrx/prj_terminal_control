"""Opt-in, project allow-listed placement for Web tasks. No automatic reassignment."""

from typing import Literal

import psutil
from pydantic import BaseModel, ConfigDict, Field

from . import roles

HEADER = "x-termlooper-placement"


class Load(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cpu: float = Field(ge=0, le=100)
    memory: float = Field(ge=0, le=100)
    active: int = Field(ge=0)
    busy_projects: list[str] = Field(max_length=500)


class CandidateProject(BaseModel):
    model_config = ConfigDict(extra="forbid")
    machine_id: str = Field(min_length=1, max_length=80)
    project_id: str = Field(min_length=1, max_length=80)
    priority: int = Field(default=0, ge=0, le=10)


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: roles.RoleRef | None = None
    projects: list[CandidateProject] = Field(min_length=1, max_length=100)
    agent: Literal["codex", "claude", "deepseek"]


def busy_projects(store):
    # Worktrees on a node may share the project checkout. Err on the side of exclusion.
    return {
        row["project_id"]
        for row in store._rows(
            "SELECT task_project_id AS project_id FROM tasks WHERE reserved=1 "
            "UNION SELECT project_id FROM autonomous_runs "
            "WHERE status IN ('RUNNING','PAUSED','WAITING_MANUAL') "
            "UNION SELECT t.task_project_id FROM tasks t JOIN version_checks c USING(task_id) "
            "WHERE c.status IN ('PENDING','RUNNING','CANCELLING','REVIEWING')"
        )
    }


def sample(store, projects):
    try:
        busy = busy_projects(store)
        return Load(
            cpu=psutil.cpu_percent(),
            memory=psutil.virtual_memory().percent,
            active=store._rows("SELECT count(*) AS n FROM tasks WHERE reserved=1")[0]["n"],
            busy_projects=[p.project_id for p in projects if p.project_id in busy],
        )
    except (OSError, psutil.Error, ValueError):
        return None


def recommend(gateway, preferences):
    allowed = {(p.machine_id, p.project_id): p.priority for p in preferences.projects}
    result = []
    with gateway.store.lock:
        affinity = set()
        if role := preferences.role:
            roles.get(gateway.store, role.role_id, role.revision)
            affinity = {
                (r["machine_id"], r["project_id"], r["terminal_id"], r["web_stamp"])
                for r in gateway.store._rows(
                    "SELECT DISTINCT machine_id,project_id,terminal_id,web_stamp FROM fleet_tasks "
                    "WHERE web_role=? AND agent=? AND status='COMPLETED' AND finished=1 "
                    "AND web_stamp IS NOT NULL",
                    (f"{role.role_id}:{role.revision}", preferences.agent),
                )
            }
        occupied = {
            (row["machine_id"], row["project_id"])
            for row in gateway.store._rows(
                "SELECT machine_id,project_id FROM fleet_tasks WHERE finished=0"
            )
        }
        for machine_id in {p.machine_id for p in preferences.projects}:
            if not gateway.online(machine_id):
                continue
            if machine_id == gateway.store.machine_id:
                snapshot = gateway.node.snapshot([], scheduling=True)
            elif machine_id in gateway.credentials:
                snapshot = gateway.snapshots[machine_id][1]
            else:
                continue
            load = snapshot.load
            if not load:
                continue
            projects = {p.project_id: p.name for p in snapshot.projects}
            for t in snapshot.terminals:
                key = (machine_id, t.project_id)
                if (
                    key not in allowed
                    or key in occupied
                    or t.project_id not in projects
                    or t.project_id in load.busy_projects
                    or not t.ready
                    or t.reservation
                    or not t.target_stamp
                    or t.agent != preferences.agent
                ):
                    continue
                matched = (*key, t.terminal_id, t.target_stamp) in affinity
                score = (
                    20 * allowed[key]
                    + 10 * matched
                    - 15 * load.active
                    - (load.cpu + load.memory) / 2
                )
                result.append(
                    dict(
                        machine_id=machine_id,
                        project_id=t.project_id,
                        terminal_id=t.terminal_id,
                        name=t.name,
                        agent=t.agent,
                        target_stamp=t.target_stamp,
                        machine_name=snapshot.name,
                        project_name=projects[t.project_id],
                        role_match=matched,
                        score=round(score, 2),
                        cpu=load.cpu,
                        memory=load.memory,
                        active=load.active,
                    )
                )
    return sorted(result, key=lambda c: (-c["score"], c["machine_id"], c["terminal_id"]))
