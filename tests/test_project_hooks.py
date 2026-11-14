import json
import sys
import tomllib
from pathlib import Path

import pytest

from terminal_agent import project_hooks
from terminal_agent.config import Settings
from terminal_agent.storage import Conflict


def project(tmp_path):
    return {"project_id": "project-test", "directory": str(tmp_path)}


def test_install_is_local_idempotent_and_preserves_existing_settings(tmp_path):
    claude = tmp_path / ".claude" / "settings.local.json"
    claude.parent.mkdir()
    claude.write_text(
        json.dumps(
            {
                "permissions": {"allow": ["Read"]},
                "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo existing"}]}]},
            }
        ),
        encoding="utf8",
    )
    codex = tmp_path / ".codex" / "config.toml"
    codex.parent.mkdir()
    codex.write_text(
        'model = "my-model"\n[features]\nhooks = false\nother = true\n', encoding="utf8"
    )
    result = project_hooks.install_hooks(project(tmp_path), Settings())
    first = {p: p.read_bytes() for p in (claude, codex)}
    project_hooks.install_hooks(project(tmp_path), Settings())
    assert first == {p: p.read_bytes() for p in first}
    assert result["enabled"] is True
    settings = json.loads(claude.read_text(encoding="utf8"))
    assert settings["permissions"] == {"allow": ["Read"]}
    assert settings["hooks"]["Stop"][0]["hooks"][0]["command"] == "echo existing"
    assert len(settings["hooks"]["Stop"]) == 2
    config = tomllib.loads(codex.read_text(encoding="utf8"))
    assert config["model"] == "my-model"
    assert config["features"] == {"hooks": True, "other": True}
    assert "Stop" in config["hooks"] and "SubagentStop" not in config["hooks"]
    assert Path(result["config_path"]).parent.parent == tmp_path


def test_malformed_cli_configuration_does_not_partially_install(tmp_path):
    path = tmp_path / ".codex" / "config.toml"
    path.parent.mkdir()
    path.write_text("not valid TOML = [", encoding="utf8")
    with pytest.raises(Conflict):
        project_hooks.install_hooks(project(tmp_path), Settings())
    assert not (tmp_path / ".terminal-agent").exists()
    assert not (tmp_path / ".claude").exists()
    assert path.read_text(encoding="utf8") == "not valid TOML = ["


def test_unconfigured_disabled_and_foreign_project_are_not_enabled(tmp_path):
    p = project(tmp_path)
    assert not project_hooks.read_hook_config(p)["enabled"]
    project_hooks.install_hooks(p, Settings())
    cfg = tmp_path / ".terminal-agent" / "hooks.json"
    data = json.loads(cfg.read_text(encoding="utf8"))
    data["enabled"] = False
    cfg.write_text(json.dumps(data), encoding="utf8")
    assert not project_hooks.read_hook_config(p)["enabled"]
    data.update(enabled=True, project_id="different")
    cfg.write_text(json.dumps(data), encoding="utf8")
    assert not project_hooks.read_hook_config(p)["enabled"]


def test_reporter_ignores_unmanaged_and_subagent_events(tmp_path, monkeypatch):
    from terminal_agent import hook_reporter

    monkeypatch.delenv("TERMINAL_AGENT_HOOK_TOKEN", raising=False)
    assert hook_reporter.report(tmp_path, "codex", {"hook_event_name": "Stop"}) == {}
    monkeypatch.setenv("TERMINAL_AGENT_HOOK_TOKEN", "t" * 48)
    assert hook_reporter.report(tmp_path, "codex", {"hook_event_name": "SubagentStop"}) == {}


def test_tray_installs_console_python_for_stdin_hook_payload(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "executable", "C:/venv/Scripts/pythonw.exe")
    project_hooks.install_hooks(project(tmp_path), Settings())
    ps = (tmp_path / ".terminal-agent/hooks/agent-event.ps1").read_text(encoding="utf-8-sig")
    assert "pythonw.exe" not in ps and "C:/venv/Scripts/python.exe" in ps


def test_install_rejects_directory_junction_outside_project(tmp_path):
    import _winapi

    root, external = tmp_path / "project", tmp_path / "external"
    root.mkdir()
    external.mkdir()
    config = external / "settings.local.json"
    config.write_text('{"custom": true}', encoding="utf8")
    _winapi.CreateJunction(str(external), str(root / ".claude"))
    with pytest.raises(Conflict):
        project_hooks.install_hooks(project(root), Settings())
    assert config.read_text(encoding="utf8") == '{"custom": true}'
    assert not (root / ".terminal-agent").exists()


@pytest.mark.parametrize("header", ["[features] # personal", "  [features]"])
def test_codex_features_enable_preserves_indented_following_tables(tmp_path, header):
    path = tmp_path / ".codex/config.toml"
    path.parent.mkdir()
    path.write_text(
        header + "\nother = true\n  [profiles.personal.features]\nhooks = false\n", encoding="utf8"
    )
    project_hooks.install_hooks(project(tmp_path), Settings())
    config = tomllib.loads(path.read_text(encoding="utf8"))
    assert config["features"]["hooks"] is True
    assert config["profiles"]["personal"]["features"]["hooks"] is False
