import os
from contextlib import nullcontext

import pytest

from terminal_agent.config import Settings

from .test_api import AUTH
from .test_api import client as client


@pytest.mark.skipif(os.name != "nt", reason="Windows desktop installation")
def test_launch_deepseek_from_registered_desktop_installation(client, tmp_path, monkeypatch):
    import winreg

    session, _, manager = client
    install = tmp_path / "DeepSeek Harness"
    launcher = install / "resources/runtime/cli/bin/dsh.cmd"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("@exit /b 1")
    monkeypatch.setattr(winreg, "QueryValueEx", lambda key, name: (str(install), winreg.REG_SZ))
    monkeypatch.setattr(winreg, "OpenKey", lambda *args: nullcontext())
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr("sys.executable", str(tmp_path / "pythonw.exe"))
    commands = []
    manager.backend.launch_terminal = lambda directory, marker, command=None: commands.append(
        command
    )
    agents = session.get("/api/agents", headers=AUTH).json()
    deepseek = next((item for item in agents if item["agent"] == "deepseek"), None)
    assert deepseek is not None and deepseek["executable"] == str(launcher)
    project = session.post("/api/projects", headers=AUTH, json={"directory": str(tmp_path)}).json()
    launch = session.post(
        f"/api/projects/{project['project_id']}/terminals",
        headers=AUTH,
        json={"request_id": "deepseek-desktop", "agent": "deepseek"},
    )
    assert launch.status_code == 202
    assert str(tmp_path / "python.exe") in commands[0]
    assert "terminal_agent.deepseek" in commands[0] and str(launcher) in commands[0]


def test_discovery_finds_path_and_native_installs_without_executing(tmp_path, monkeypatch, client):
    session, _, _ = client
    npm = tmp_path / "npm"
    npm.mkdir()
    (npm / "codex.cmd").write_text("@exit /b 1")
    native = tmp_path / ".local" / "bin"
    native.mkdir(parents=True)
    (native / "claude.exe").write_bytes(b"not an executable")
    monkeypatch.setenv("PATH", str(npm))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    assert session.get("/api/agents").status_code == 401
    result = session.get("/api/agents", headers=AUTH)
    assert result.status_code == 200
    agents = {a["agent"]: a for a in result.json()}
    assert agents["codex"]["installed"] and agents["claude"]["installed"]
    assert agents["codex"]["executable"] == str(npm / "codex.cmd")
    assert agents["claude"]["executable"] == str(native / "claude.exe")


def test_discovery_respects_configured_path_and_reports_missing(tmp_path, monkeypatch):
    from terminal_agent.agent_discovery import discover_agents

    custom = tmp_path / "custom agent.exe"
    custom.write_bytes(b"do not run")
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    command = f"& '{custom}' --profile work"
    agents = discover_agents(Settings(codex_command=command))
    assert agents[0]["installed"] and agents[0]["command"] == command
    assert agents[0]["executable"] == str(custom)
    assert not agents[1]["installed"] and agents[1]["executable"] is None


def test_launch_uses_detected_native_agent_and_preserves_default_options(
    client, tmp_path, monkeypatch
):
    session, _, manager = client
    native = tmp_path / ".local/bin"
    native.mkdir(parents=True)
    binary = native / "codex.exe"
    binary.write_bytes(b"do not run")
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "empty"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "empty"))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    commands = []
    manager.backend.launch_terminal = lambda directory, marker, command=None: commands.append(
        command
    )
    project = session.post("/api/projects", headers=AUTH, json={"directory": str(tmp_path)}).json()
    response = session.post(
        f"/api/projects/{project['project_id']}/terminals",
        headers=AUTH,
        json={"request_id": "native-agent", "agent": "codex"},
    )
    assert response.status_code == 202
    assert commands == [f"& '{binary}' --no-alt-screen"]
