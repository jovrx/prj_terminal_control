"""Combine approved local worktree revisions, never moving the target during preparation."""

import hashlib
import json
import uuid
from collections import Counter
from pathlib import Path

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from .development import git, repository_lock
from .parallel_development import repository_root
from .storage import Conflict, NotFound
from .verification import snapshot, verify_delta


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_ids: list[str] = Field(min_length=2, max_length=12)


class Preparation(Selection):
    token: str = Field(pattern=r"^[0-9a-f]{64}$")


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_sha: str = Field(pattern=r"^[a-f0-9]{40}([a-f0-9]{24})?$")
    result_sha: str = Field(pattern=r"^[a-f0-9]{40}([a-f0-9]{24})?$")


def _digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _source(manager, project, run):
    store, pid = manager.store, project["project_id"]
    policy = manager.settings.autonomous_checks.get(pid)
    if (
        run["project_id"] != pid
        or run["status"] != "COMPLETED"
        or not run["steps"]
        or not policy
        or policy.minimum_level < 2
    ):
        raise Conflict("只能集成同项目、已完成且有 L2 以上提交证据的计划。")
    passed = {a["task_id"] for a in run["attempts"] if a["verdict"] == "PASS"}
    first, previous, workspace = None, None, None
    for step in run["steps"]:
        task_id = step["task_id"]
        proof = snapshot(store, task_id)
        if (
            task_id not in passed
            or step["status"] != "COMPLETED"
            or not proof
            or proof["policy"] != manager.acceptance.fingerprint(policy)
            or proof["run_id"] != run["run_id"]
            or proof["step_no"] != step["step_no"]
        ):
            raise Conflict("验收配置已变化或缺少逐版通过记录。")
        task = store.get_task(task_id)
        delta = json.loads(proof["git_json"])
        if (
            not task["development_workspace"]
            or task["task_project_id"] != pid
            or task["development_branch"] != delta.get("branch")
            or not delta.get("base")
            or not delta.get("head")
            or (
                previous
                and (previous != delta["base"] or workspace != task["development_workspace"])
            )
        ):
            raise Conflict("需要同一受管工作区的连续提交，不能包含未验收的中间变更。")
        workspace = task["development_workspace"]
        first = first or delta["base"]
        previous = delta["head"]
    try:
        directory = manager.acceptance.directory(task, policy)
    except (OSError, ValueError) as exc:
        raise Conflict("计划工作区绑定已变化。") from exc
    verify_delta(directory, delta)
    return dict(
        run_id=run["run_id"],
        branch=delta["branch"],
        base=first,
        head=previous,
        workspace_id=workspace,
        minimum_level=policy.minimum_level,
    )


def preview(manager, pid, ids):
    project = manager.store.get_project(pid)
    root = repository_root(project["directory"])
    if (
        project["machine_id"] != manager.store.machine_id
        or root != Path(project["directory"]).resolve()
        or git(root, "check-ignore", ".worktrees/probe", check=False).returncode
    ):
        raise Conflict("需要本机主仓库且已忽略 .worktrees/。")
    commands = manager.settings.development_check_commands
    if not commands:
        raise Conflict("请先在可信项目配置 development_check_commands 集成测试。")
    target = manager.development._target(root)
    sha = git(root, "rev-parse", f"refs/heads/{target}")
    runs = {i: manager.autonomous.detail(i) for i in sorted(set(ids))}
    if len(runs) != len(ids):
        raise Conflict("计划不能重复。")
    sources, files = [], Counter()
    for run in runs.values():
        if any(d["run_id"] not in runs for d in run["dependencies"]):
            raise Conflict("请选择全部前置计划，以便按依赖顺序集成。")
    while runs:
        ready = [
            r for r in runs.values() if not any(d["run_id"] in runs for d in r["dependencies"])
        ]
        if not ready:
            raise Conflict("计划依赖成环。")
        for run in ready:
            source = _source(manager, project, run)
            if any(s["workspace_id"] == source["workspace_id"] for s in sources):
                raise Conflict("请使用不同的工作区。")
            if not any(
                git(
                    root, "merge-base", "--is-ancestor", source["base"], head, check=False
                ).returncode
                == 0
                for head in [sha, *(s["head"] for s in sources)]
            ):
                raise Conflict("分支基线不属于目标分支或已选上游成果。")
            names = git(
                root,
                "diff",
                "--no-renames",
                "--name-only",
                "-z",
                source["base"],
                source["head"],
                "--",
                raw=True,
            )
            files.update(set(filter(None, names.split("\0"))))
            sources.append(source)
            del runs[run["run_id"]]
    overlap = sorted(name for name, count in files.items() if count > 1)
    data = dict(
        target=target,
        target_sha=sha,
        sources=sources,
        overlap=overlap[:100],
        overlap_count=len(overlap),
        check_count=len(commands),
    )
    data["token"] = _digest([pid, str(root), commands, data])
    return data


def _batch(row):
    return {
        **json.loads(row["bundle_json"]),
        "repair_pool_id": row["bundle_repair_id"],
        **{k: row[k] for k in ("request_id", "status", "result_sha", "integration_path", "detail")},
    }


def _history(store, pid):
    return [
        _batch(row)
        for row in store._rows(
            "SELECT m.* FROM development_merges m "
            "JOIN development_workspaces w USING(workspace_id) "
            "WHERE w.project_id=? AND m.bundle_json IS NOT NULL ORDER BY m.rowid DESC LIMIT 50",
            (pid,),
        )
    ]


def prepare(manager, pid, body):
    dev, store = manager.development, manager.store
    project = store.get_project(pid)
    plan = preview(manager, pid, body.run_ids)
    if plan["token"] != body.token:
        raise Conflict("集成范围、验收配置或目标分支已变化，请重新预览。")
    for item in _history(store, pid):
        if item["token"] == body.token and item["status"] in {"ready", "preparing"}:
            return item
    request_id = uuid.uuid4().hex
    if store.get_project(pid) != project:
        raise Conflict("项目已变化，请重新预览。")
    w = dev.create(project, "batch-" + request_id, "integration")
    path, root = w["path"], w["root"]
    with repository_lock(root):
        # A second client may have completed the same preview while this one waited.
        for item in _history(store, pid):
            if item["token"] == body.token and item["status"] in {"ready", "preparing"}:
                return item
        if (
            w["target"] != plan["target"]
            or git(path, "rev-parse", "HEAD") != plan["target_sha"]
            or store.get_project(pid)["directory"] != project["directory"]
        ):
            raise Conflict("目标已变化，请重新预览。")
        dev._clean(path)
        with store.transaction():
            store.db.execute(
                """INSERT INTO development_merges
                (request_id,workspace_id,root,target,branch,source_sha,title,status,
                 target_sha,integration_path,attempt,bundle_json)
                VALUES(?,?,?,?,?,?,?,'preparing',?,?,1,?)""",
                (
                    request_id,
                    w["workspace_id"],
                    root,
                    w["target"],
                    w["branch"],
                    plan["target_sha"],
                    f"Integrate {len(plan['sources'])} accepted plans",
                    plan["target_sha"],
                    path,
                    json.dumps(plan),
                ),
            )
        status, detail, revision = "failed", "", None
        try:
            for source in plan["sources"]:
                merge = git(
                    path,
                    "merge",
                    "--no-ff",
                    "--no-edit",
                    "-m",
                    "Integrate " + source["run_id"],
                    source["head"],
                    check=False,
                )
                if merge.returncode:
                    files = git(path, "diff", "--name-only", "--diff-filter=U")
                    if files:
                        status = "conflict"
                        raise Conflict(
                            f"修复任务：核对 {source['run_id']} 的冲突文件：\n{files}\n"
                            "请在来源工作区修复并重新验收，再重新集成。不要直接合入主分支。"
                        )
                    raise Conflict(merge.stderr or "Git 集成失败。")
            revision = git(path, "rev-parse", "HEAD")
            if revision == plan["target_sha"]:
                raise Conflict("所有提交已包含在目标分支。")
            git(path, "diff", "--check", plan["target_sha"], revision, "--")
            ok, detail = dev._checks(path)
            dev._validate(w)
            if (
                git(path, "rev-parse", "HEAD") != revision
                or git(root, "rev-parse", f"refs/heads/{w['target']}") != plan["target_sha"]
            ):
                raise Conflict("检查期间集成版本或主分支变化。")
            if ok:
                status = "ready"
        except (Conflict, OSError) as exc:
            detail = str(exc)[-6000:]
        dev._update(
            "development_merges",
            "request_id",
            request_id,
            status=status,
            detail=detail,
            source_sha=revision or plan["target_sha"],
            result_sha=revision,
        )
        return _batch(dev.request(request_id))


def router(manager, protected):
    api = APIRouter(prefix="/api/projects/{project_id}/integrations", dependencies=protected)

    @api.post("/preview")
    def inspect(project_id: str, body: Selection):
        return preview(manager, project_id, body.run_ids)

    @api.post("")
    def integrate(project_id: str, body: Preparation):
        return prepare(manager, project_id, body)

    @api.get("")
    def history(project_id: str):
        manager.store.get_project(project_id)
        return _history(manager.store, project_id)

    @api.post("/{request_id}/repair-task")
    def repair_task(project_id: str, request_id: str):
        store, dev = manager.store, manager.development
        with store.transaction():
            row = dev.request(request_id)
            if (
                not row["bundle_json"]
                or dev.workspace(row["workspace_id"])["project_id"] != project_id
            ):
                raise NotFound("未找到本项目的集成申请。")
            if row["status"] != "conflict":
                raise Conflict("只有存在冲突的申请可以创建修复任务。")
            if pool_id := row["bundle_repair_id"]:
                return {"pool_id": pool_id}
            # Never turn untrusted file names, logs or branch names into instructions.
            plan = _batch(row)
            refs = "、".join(s["run_id"] for s in plan["sources"])
            item = store.create_task_pool(
                f"修复集成冲突 {request_id[:10]}",
                f"核对多分支集成申请 {request_id}（计划 {refs}）的冲突记录。"
                "在当前独立开发分支修复相关变更并补充回归测试，不要改动其他工作区或主分支。"
                "说明修改和测试结果，交由用户重新验收和集成。",
                project_id,
            )
            dev._update(
                "development_merges", "request_id", request_id, bundle_repair_id=item["pool_id"]
            )
            return {"pool_id": item["pool_id"]}

    @api.post("/{request_id}/confirm")
    def confirm(project_id: str, request_id: str, body: Approval):
        dev = manager.development
        row = dev.request(request_id)
        workspace = dev.workspace(row["workspace_id"])
        if not row["bundle_json"] or workspace["project_id"] != project_id:
            raise NotFound("未找到本项目的集成申请。")
        plan = _batch(row)

        def guard():
            dev._validate(workspace)
            ids = [s["run_id"] for s in plan["sources"]]
            if plan["token"] != preview(manager, project_id, ids)["token"]:
                raise Conflict("目标分支、来源或配置已变化，请重新预览并集成。")
            return True

        return _batch(
            dev.confirm(
                request_id,
                expected_target_sha=body.target_sha,
                expected_result_sha=body.result_sha,
                guard=guard,
                batch_approval=True,
            )
        )

    return api
