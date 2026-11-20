import re
import subprocess
from dataclasses import replace

import pytest

from terminal_agent.models import RawWindow
from terminal_agent.storage import Conflict, Store
from terminal_agent.windows import WindowsBackend

from .test_api import AUTH
from .test_api import client as client


def project(session, tmp_path):
    response = session.post("/api/projects", headers=AUTH, json={"directory": str(tmp_path)})
    assert response.status_code == 201
    return response.json()["project_id"]


@pytest.mark.parametrize("folder", ["中文 folder; special & $test", "folder;;two", ";leading"])
def test_native_launch_arguments_keep_directory_and_marker_separate(monkeypatch, tmp_path, folder):
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: calls.append((args, kwargs)))
    directory = str(tmp_path / folder)
    WindowsBackend().launch_terminal(directory, "tam-unique-marker")
    raw_args, options = calls[0]
    # WT's AppCommandlineArgs splits each argv on unescaped ';', then Commandline
    # removes one '\\' before each escaped ';'. A shell=False list is insufficient.
    commands = [[]]
    for argument in raw_args:
        for index, fragment in enumerate(re.split(r"(?<!\\);", argument)):
            if index:
                commands.append([])
            if fragment:
                commands[-1].append(fragment.replace(r"\;", ";"))
    assert len(commands) == 1, "WT must receive exactly one new-tab command"
    args = commands[0]
    assert args[:4] == ["wt.exe", "-w", "new", "new-tab"]
    assert args[args.index("-d") + 1] == directory
    assert args[args.index("--title") + 1] == "tam-unique-marker"
    assert "--suppressApplicationTitle" in args
    assert args[-3:] == ["powershell.exe", "-NoLogo", "-NoExit"]
    assert not options.get("shell")
    assert options["timeout"] <= 10


def test_launch_is_idempotent_and_associates_only_its_marked_window(client, tmp_path):
    session, store, manager = client
    project_id = project(session, tmp_path)
    starts = []
    manager.backend.launch_terminal = lambda directory, marker: starts.append((directory, marker))
    endpoint = f"/api/projects/{project_id}/terminals"
    response = session.post(endpoint, headers=AUTH, json={"request_id": "request-one"})
    assert response.status_code == 202
    launch = response.json()
    assert launch["status"] == "pending"
    assert len(starts) == 1
    assert session.post(endpoint, headers=AUTH, json={"request_id": "request-one"}).json() == launch
    assert len(starts) == 1
    assert session.delete(f"/api/projects/{project_id}", headers=AUTH).status_code == 409
    assert session.get("/api/terminal-launches").status_code == 401
    manager.backend.windows += [
        RawWindow(20, 100, "WindowsTerminal.exe", 1.0, "other", window_token=2),
        RawWindow(30, 100, "WindowsTerminal.exe", 1.0, starts[0][1], window_token=3),
    ]
    manager.refresh()
    result = session.get("/api/terminal-launches/request-one", headers=AUTH).json()
    assert result["status"] == "opened"
    terminal = store.get_terminal(result["terminal_id"])
    assert terminal["hwnd"] == 30
    assert terminal["project_id"] == project_id
    assert terminal["display_name"] == "终端 1"
    assert next(t for t in store.list_terminals() if t["hwnd"] == 20)["project_id"] is None
    assert not manager.backend.sent
    assert session.get("/api/terminal-launches", headers=AUTH).json() == [result]


def test_multiple_launches_and_restart_do_not_replay_starts(client, tmp_path):
    session, store, manager = client
    project_id = project(session, tmp_path)
    starts = []
    manager.backend.launch_terminal = lambda directory, marker: starts.append(marker)
    one = manager.create_terminal(project_id, "first")
    two = manager.create_terminal(project_id, "second")
    assert one["display_name"] != two["display_name"]
    assert starts[0] != starts[1]
    other_project = store.create_project("other", "D:\\other", "d:\\other")
    with pytest.raises(Conflict):
        manager.create_terminal(other_project["project_id"], "first")
    reopened = Store(store.db.execute("PRAGMA database_list").fetchone()[2])
    try:
        windows = [
            RawWindow(21 + i, 100, "WindowsTerminal.exe", 1.0, marker, window_token=11 + i)
            for i, marker in enumerate(starts)
        ]
        terminals = reopened.sync_windows(windows)
        assert {t["project_id"] for t in terminals} == {project_id}
        assert all(item["status"] == "opened" for item in reopened.list_launches())
    finally:
        reopened.close()
    assert len(starts) == 2


def test_launch_failure_and_late_association_never_retry(client, tmp_path):
    session, store, manager = client
    project_id = project(session, tmp_path)
    calls = []

    def timeout(directory, marker):
        calls.append(marker)
        raise subprocess.TimeoutExpired("wt.exe", 5)

    manager.backend.launch_terminal = timeout
    result = manager.create_terminal(project_id, "slow")
    assert result["status"] == "unassociated"
    assert manager.create_terminal(project_id, "slow") == result
    manager.backend.windows.append(
        RawWindow(20, 100, "WindowsTerminal.exe", 1.0, calls[0], window_token=99)
    )
    manager.refresh()
    assert store.get_launch("slow")["status"] == "opened"
    assert len(calls) == 1


def test_missing_executable_and_changed_directory(client, tmp_path):
    session, store, manager = client
    folder = tmp_path / "project"
    folder.mkdir()
    project_id = project(session, folder)
    manager.backend.launch_terminal = lambda *_: (_ for _ in ()).throw(FileNotFoundError())
    assert manager.create_terminal(project_id, "failed")["status"] == "failed"
    folder.rmdir()
    response = session.post(
        f"/api/projects/{project_id}/terminals",
        headers=AUTH,
        json={"request_id": "missing-directory"},
    )
    assert response.status_code == 422
    assert store.get_launch("failed")["status"] == "failed"


def test_window_lifetime_survives_absence_but_not_reused_hwnd(client, tmp_path):
    session, store, manager = client
    project_id = project(session, tmp_path)
    window = RawWindow(40, 100, "WindowsTerminal.exe", 1.0, "window", window_token=42)
    first = store.sync_windows([window])[0]
    store.assign_project(first["terminal_id"], project_id)
    store.sync_windows([])
    recovered = store.sync_windows([replace(window, title="changed")])[0]
    assert recovered["terminal_id"] == first["terminal_id"]
    assert recovered["project_id"] == project_id
    replacement = store.sync_windows([replace(window, window_token=43)])[0]
    assert replacement["terminal_id"] != first["terminal_id"]
    assert replacement["project_id"] is None


def test_pending_timeout_and_ambiguous_marker_do_not_guess(client, tmp_path):
    session, store, manager = client
    project_id = project(session, tmp_path)
    markers = []
    manager.backend.launch_terminal = lambda _, marker: markers.append(marker)
    manager.create_terminal(project_id, "pending")
    manager.backend.windows = [
        RawWindow(i, 100, "WindowsTerminal.exe", 1.0, markers[0], window_token=i) for i in (50, 51)
    ]
    manager.refresh()
    assert store.get_launch("pending")["terminal_id"] is None
    assert all(t["project_id"] is None for t in store.list_terminals())
    store.db.execute("UPDATE terminal_launches SET created_at='2000-01-01T00:00:00+00:00'")
    manager.refresh()
    assert store.get_launch("pending")["status"] == "failed"


def test_project_terminal_name_follows_its_worktree_branch(client, tmp_path):
    session, store, manager = client
    root = tmp_path / "repo"
    root.mkdir()

    def git(path, *args):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)

    git(root, "init", "-b", "main")
    git(root, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit",
        "--allow-empty", "-m", "initial")
    worktree = tmp_path / "worktree"
    git(root, "worktree", "add", "-b", "feature/first", str(worktree))

    project_id = project(session, root)
    window = store.list_terminals()[0]
    store.assign_project(window["terminal_id"], project_id)
    manager.backend.working_directory = lambda target: str(worktree)

    manager.rescan()
    first = session.get("/api/terminals", headers=AUTH).json()[0]
    assert first["display_name"] == "repo · feature/first"

    git(worktree, "switch", "-c", "feature/second")
    manager.rescan()
    switched = session.get("/api/terminals", headers=AUTH).json()[0]
    assert switched["terminal_id"] == first["terminal_id"]
    assert switched["display_name"] == "repo · feature/second"


def test_native_project_launch_keeps_marker_until_title_update(monkeypatch, tmp_path):
    import base64

    calls = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: calls.append(args))
    WindowsBackend().launch_terminal(str(tmp_path), "tam-unique-marker", command="codex",
                                     dynamic_title=True)
    args = calls[0]
    assert args[args.index("--title") + 1] == "tam-unique-marker"
    assert "--useApplicationTitle" in args
    startup = base64.b64decode(args[-1]).decode("utf-16-le")
    assert "[Console]::Title = $launchMarker" in startup
    assert startup.index("[Console]::Title -eq $launchMarker") < startup.index("\ncodex")
