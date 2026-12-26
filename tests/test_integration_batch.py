"""Three simulated workers in real, separate Git worktrees."""

import sys
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from terminal_agent.api import create_app
from terminal_agent.config import ProjectChecks
from terminal_agent.development import git
from terminal_agent.models import RawWindow
from terminal_agent.storage import Conflict

from .test_api import AUTH
from .test_autonomous_development import finish, setup, versions


@pytest.fixture
def team(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    git(root, "init", "-b", "master")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.org")
    (root / ".gitignore").write_text(".worktrees/\n")
    git(root, "add", ".")
    git(root, "commit", "-m", "initial")
    store, manager, pid, first = setup(tmp_path)
    with closing(store):
        store.update_project(pid, dict(directory=str(root), directory_key=str(root)))
        project = store.get_project(pid)
        manager.settings.autonomous_checks[pid] = ProjectChecks(directory=root, minimum_level=2)
        manager.settings.development_check_commands = [
            [
                sys.executable,
                "-c",
                "from pathlib import Path; "
                'assert all(Path(f"module{i}").exists() for i in range(3))',
            ]
        ]
        manager.settings.api_token = "local-test-token"
        app = create_app(manager.settings, store=store, manager=manager, background=False)
        with TestClient(app) as client:
            manager.backend.windows += [
                RawWindow(i, 100 + i, "WindowsTerminal.exe", 1.0, f"agent{i}") for i in (11, 12)
            ]
            manager.refresh()
            nodes = []
            for i, t in enumerate(store.list_terminals()):
                terminal = t["terminal_id"]
                name = f"worker-{i}"
                w = manager.development.create(project, name, "codex")
                store.reserve_launch(pid, name, directory=w["path"], agent="codex", parallel=True)
                store.assign_project(terminal, pid)
                store.db.execute(
                    "UPDATE terminal_launches SET terminal_id=?,status='opened' WHERE request_id=?",
                    (terminal, name),
                )
                nodes.append((terminal, Path(w["path"])))
            assert len(nodes) == 3
            yield client, manager, root, nodes, pid


def develop(team, overlap=False):
    _, manager, root, nodes, pid = team
    runs = []
    for i, (terminal, _) in enumerate(nodes):
        run = manager.autonomous.create(
            pid, terminal, "codex", versions()[:1], depends_on=runs[:2] if i == 2 else []
        )
        runs.append(run["run_id"])
        if i == 2:
            assert run["steps"][0]["task_id"] is None
    for i, (_, path) in enumerate(nodes):
        run = manager.autonomous.detail(runs[i])
        (path / f"module{i}").write_text("code")
        if overlap:
            (path / "shared").write_text(str(i))
        git(path, "add", ".")
        git(path, "commit", "-m", f"module {i}")
        finish(manager.store, run["steps"][0]["task_id"], "TERMLOOPER: PASS")
        manager.autonomous.reconcile()
        manager.acceptance.tick()
        manager.autonomous.reconcile()
        assert manager.autonomous.detail(runs[i])["status"] == "COMPLETED"
    return f"/api/projects/{pid}/integrations", {"run_ids": runs[::-1]}


def test_batch_preview_prepare_and_separate_approval(team):
    client, manager, root, nodes, _ = team
    url, body = develop(team)
    original = git(root, "rev-parse", "HEAD")
    assert client.post(url + "/preview", json=body).status_code == 401
    preview = client.post(url + "/preview", headers=AUTH, json=body)
    assert preview.status_code == 200, preview.text
    data = preview.json()
    assert data["sources"][-1]["run_id"] == body["run_ids"][0] and not data["overlap"]
    assert client.post(url, headers=AUTH, json=body | {"token": "0" * 64}).status_code == 409
    create = body | {"token": data["token"]}
    result = client.post(url, headers=AUTH, json=create)
    assert result.status_code == 200, result.text
    batch = result.json()
    assert batch["status"] == "ready", batch
    assert git(root, "rev-parse", "HEAD") == original
    assert client.post(url, headers=AUTH, json=create).json()["request_id"] == batch["request_id"]
    assert client.get(url, headers=AUTH).json()[0]["request_id"] == batch["request_id"]
    assert all(not (path / f"module{(i + 1) % 3}").exists() for i, (_, path) in enumerate(nodes))
    approve = url + "/" + batch["request_id"] + "/confirm"
    proof = {"target_sha": original, "result_sha": batch["result_sha"]}
    assert (
        client.post(approve, headers=AUTH, json=proof | {"result_sha": "0" * 40}).status_code == 409
    )
    assert git(root, "rev-parse", "HEAD") == original
    with pytest.raises(Conflict, match="多分支"):
        manager.development.confirm(batch["request_id"])
    with pytest.raises(Conflict, match="多分支"):
        manager.development.prepare(batch["request_id"])
    response = client.post(approve, headers=AUTH, json=proof)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "merged"
    assert git(root, "rev-parse", "HEAD") == batch["result_sha"]
    assert all((root / f"module{i}").is_file() for i in range(3))


def test_batch_conflict_is_isolated_and_not_approvable(team):
    client, manager, root, _, pid = team
    url, body = develop(team, overlap=True)
    preview = client.post(url + "/preview", headers=AUTH, json=body).json()
    assert preview["overlap"] == ["shared"]
    result = client.post(url, headers=AUTH, json=body | {"token": preview["token"]}).json()
    assert result["status"] == "conflict" and "shared" in result["detail"]
    assert not (root / "shared").exists()
    assert not manager.store.list_task_pool()
    repair = url + "/" + result["request_id"] + "/repair-task"
    first = client.post(repair, headers=AUTH)
    assert first.status_code == 200, first.text
    assert client.post(repair, headers=AUTH).json() == first.json()
    (item,) = manager.store.list_task_pool()
    assert item["project_id"] == pid and result["request_id"] in item["instruction"]
    assert "shared" not in item["instruction"]  # never inject raw Git output into tasks
    assert git(root, "rev-parse", "HEAD") == preview["target_sha"]


def test_batch_failure_stale_evidence_and_target_drift(team):
    client, manager, root, nodes, pid = team
    url, body = develop(team)
    manager.settings.development_check_commands = []
    assert client.post(url + "/preview", headers=AUTH, json=body).status_code == 409
    manager.settings.development_check_commands = [[sys.executable, "-c", "exit(3)"]]
    preview = client.post(url + "/preview", headers=AUTH, json=body).json()
    failed = client.post(url, headers=AUTH, json=body | {"token": preview["token"]}).json()
    assert failed["status"] == "failed" and "exit 3" in failed["detail"]
    assert git(root, "rev-parse", "HEAD") == preview["target_sha"]
    manager.settings.development_check_commands = [[sys.executable, "-c", "pass"]]
    assert (
        client.post(url, headers=AUTH, json=body | {"token": preview["token"]}).status_code == 409
    )
    preview = client.post(url + "/preview", headers=AUTH, json=body).json()
    ready = client.post(url, headers=AUTH, json=body | {"token": preview["token"]}).json()
    assert ready["status"] == "ready"
    git(root, "commit", "--allow-empty", "-m", "new base")
    new_base = git(root, "rev-parse", "HEAD")
    proof = {"target_sha": preview["target_sha"], "result_sha": ready["result_sha"]}
    assert (
        client.post(
            url + "/" + ready["request_id"] + "/confirm", headers=AUTH, json=proof
        ).status_code
        == 409
    )
    assert git(root, "rev-parse", "HEAD") == new_base
    (nodes[0][1] / "drift").write_text("change")
    assert client.post(url + "/preview", headers=AUTH, json=body).status_code == 409
