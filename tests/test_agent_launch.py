import base64
import json
import sqlite3
import subprocess
import sys

import pytest

from terminal_agent.config import Settings
from terminal_agent.service import Manager
from terminal_agent.storage import Conflict, Store
from terminal_agent.windows import WindowsBackend

from .helpers import FakeWindows
from .test_api import AUTH
from .test_api import client as client


@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_selected_agent_uses_current_config_and_durable_launch_snapshot(tmp_path, agent):
    path = tmp_path / "launch.db"
    store = Store(path)
    project = store.create_project("project", str(tmp_path), str(tmp_path))
    settings = Settings(
        codex_command="custom-codex --profile work", claude_command="custom-claude --verbose"
    )
    backend = FakeWindows()
    starts = []
    backend.launch_terminal = lambda directory, marker, command=None: starts.append(
        (directory, command)
    )
    manager = Manager(settings, store, backend)
    expected = "custom-codex --profile work" if agent == "codex" else "custom-claude --verbose"
    try:
        result = manager.create_terminal(project["project_id"], "agent-launch", agent=agent)
        assert starts == [(str(tmp_path), expected)]
        assert result["agent"] == agent and result["startup_command"] == expected
        setattr(settings, f"{agent}_command", "new-config-command")
        assert manager.create_terminal(project["project_id"], "agent-launch", agent=agent) == result
        with pytest.raises(Conflict):
            manager.create_terminal(
                project["project_id"],
                "agent-launch",
                agent="claude" if agent == "codex" else "codex",
            )
        assert len(starts) == 1
    finally:
        store.close()
    reopened = Store(path)
    try:
        restarted = Manager(settings, reopened, backend)
        assert (
            restarted.create_terminal(project["project_id"], "agent-launch", agent=agent) == result
        )
        assert len(starts) == 1
    finally:
        reopened.close()


def test_launch_agent_schema_migrates_existing_shell_rows(tmp_path):
    path = tmp_path / "legacy.db"
    store = Store(path)
    store.reserve_launch(None, "old", directory=str(tmp_path))
    store.close()
    with sqlite3.connect(path) as db:
        columns = {r[1] for r in db.execute("PRAGMA table_info(terminal_launches)")}
        for name in ("agent", "startup_command"):
            if name in columns:
                db.execute(f"ALTER TABLE terminal_launches DROP COLUMN {name}")
    reopened = Store(path)
    try:
        old = reopened.get_launch("old")
        assert old["agent"] is None and old["startup_command"] == ""
        assert old["directory"] == str(tmp_path)
        assert not reopened.db.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        reopened.close()


def test_project_api_launches_configured_agent_and_rejects_arbitrary_commands(client, tmp_path):
    session, store, manager = client
    project = session.post("/api/projects", headers=AUTH, json={"directory": str(tmp_path)}).json()
    endpoint = f"/api/projects/{project['project_id']}/terminals"
    manager.settings.codex_command = "backend-codex --configured"
    starts = []
    manager.backend.launch_terminal = lambda directory, marker, command=None: starts.append(command)
    result = session.post(endpoint, headers=AUTH, json={"request_id": "agent", "agent": "codex"})
    assert result.status_code == 202
    assert starts == ["backend-codex --configured"]
    for invalid in ({"agent": "arbitrary"}, {"agent": "codex", "command": "untrusted"}):
        assert (
            session.post(
                endpoint, headers=AUTH, json={"request_id": "invalid", **invalid}
            ).status_code
            == 422
        )
    assert len(store.list_launches()) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="native PowerShell boundary")
@pytest.mark.parametrize("exists", [True, False])
def test_native_agent_script_runs_in_literal_directory_and_stops_if_missing(
    monkeypatch, tmp_path, exists
):
    directory = tmp_path / "中文 'quoted'; & $folder"
    if exists:
        directory.mkdir()
    output = tmp_path / "result.json"
    escaped = str(output).replace("'", "''")
    command = (
        "@{cwd=(Get-Location).Path;value='中文; & $literal'} | ConvertTo-Json | "
        "Set-Content -Encoding UTF8 -LiteralPath '" + escaped + "'"
    )
    run = subprocess.run
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: calls.append((args, kwargs)))
    WindowsBackend().launch_terminal(str(directory), "owned-marker", command=command)
    args, options = calls[0]
    assert args[:4] == ["wt.exe", "-w", "new", "new-tab"]
    assert args[args.index("-d") + 1].replace(r"\;", ";") == str(directory)
    assert "--suppressApplicationTitle" in args and "owned-marker" in args
    encoded = args[args.index("-EncodedCommand") + 1]
    decoded = base64.b64decode(encoded).decode("utf-16-le")
    assert command in decoded
    assert ";" not in encoded and not options.get("shell")
    # Execute the actual generated script without WT or an interactive -NoExit window.
    run(
        ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True,
        timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if exists:
        assert json.loads(output.read_text(encoding="utf-8-sig")) == {
            "cwd": str(directory),
            "value": "中文; & $literal",
        }
    else:
        assert not output.exists(), "Agent command must never execute after failed cwd change"


def test_default_codex_launch_preserves_terminal_scrollback(tmp_path):
    store = Store(tmp_path / "inline.db")
    backend = FakeWindows()
    commands = []
    backend.launch_terminal = lambda directory, marker, command=None: commands.append(command)
    try:
        Manager(Settings(), store, backend).create_terminal(
            None, "inline", directory=str(tmp_path), agent="codex"
        )
        assert commands == ["codex --no-alt-screen"]
    finally:
        store.close()
