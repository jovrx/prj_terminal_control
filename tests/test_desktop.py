import pytest

from terminal_agent import desktop
from terminal_agent.config import load_settings


def release(root, name):
    path = root / "releases" / (name * 32)
    path.mkdir(parents=True)
    (path / "pythonw.exe").touch()
    return path


def test_upgrade_and_rollback_preserve_separate_profiles(tmp_path):
    first = release(tmp_path, "a")
    second = release(tmp_path, "b")
    desktop.activate(first)
    config = first / "profile/config.local.toml"
    token = load_settings(config).api_token
    assert len(token) >= 32
    data = first / "profile/data"
    data.mkdir()
    (data / "terminal-agent.db").write_bytes(b"original")
    desktop.activate(second)
    assert load_settings(second / "profile/config.local.toml").api_token == token
    new_db = second / "profile/data/terminal-agent.db"
    assert new_db.read_bytes() == b"original"
    new_db.write_bytes(b"migrated")
    assert desktop.active(tmp_path) == second
    desktop.rollback(second)
    assert desktop.active(tmp_path) == first
    assert (data / "terminal-agent.db").read_bytes() == b"original"
    assert new_db.read_bytes() == b"migrated"
    with pytest.raises(ValueError):
        desktop.rollback(second)


def test_unsafe_upgrade_keeps_previous_active(tmp_path):
    first = release(tmp_path, "a")
    desktop.activate(first)
    with (first / "profile/config.local.toml").open("a") as config:
        config.write('database_path = "../external.db"\n')
    with pytest.raises(ValueError):
        desktop.activate(release(tmp_path, "b"))
    assert desktop.active(tmp_path) == first


def test_updates_only_offer_newer_stable_tags():
    assert desktop.newer("v0.5.10", "0.5.4")
    for tag in ["v0.5.4", "0.4.8", "v1.0.0-beta", "https://example.org"]:
        assert not desktop.newer(tag, "0.5.4")


def test_startup_and_update_preferences(tmp_path, monkeypatch):
    path = release(tmp_path, "a")
    desktop.activate(path)
    (path / "version.txt").write_text("0.5.4")
    monkeypatch.setattr(desktop, "_installed", path)
    monkeypatch.setattr(desktop, "_shortcut", lambda folder: tmp_path / folder)
    monkeypatch.setattr(desktop, "_update", "current")
    (tmp_path / "PROGRAMS").write_text("launcher")
    for enabled in (True, False):
        state = desktop.configure(desktop.DesktopOptions(startup=enabled, updates=enabled))
        assert state["startup"] == enabled == state["updates"]
        assert (tmp_path / "STARTUP").exists() == enabled


def test_real_project_settings_are_restored_with_the_previous_database(tmp_path):
    from contextlib import closing

    from terminal_agent.storage import Store

    original, upgraded = release(tmp_path, "c"), release(tmp_path, "d")
    desktop.activate(original)
    db = "profile/data/terminal-agent.db"
    with closing(Store(original / db)) as store:
        project = store.create_project("原项目", str(tmp_path), str(tmp_path))
    desktop.activate(upgraded)
    with closing(Store(upgraded / db)) as store:
        assert store.get_project(project["project_id"])["name"] == "原项目"
        store.delete_project(project["project_id"])
        assert not store.list_projects()
    desktop.rollback(upgraded)
    with closing(Store(desktop.active(tmp_path) / db)) as store:
        assert store.get_project(project["project_id"])["name"] == "原项目"


def test_offline_update_check_never_fetches_an_asset(tmp_path, monkeypatch):
    import httpx

    (tmp_path / "version.txt").write_text("0.5.4")
    monkeypatch.setattr(desktop, "_update", "")
    urls = []

    def get(url, **kwargs):
        urls.append(url)
        assert kwargs["trust_env"] is False
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={"tag_name": "v0.5.5", "assets": [{"url": "https://example.org/release.exe"}]},
        )

    monkeypatch.setattr(desktop.httpx, "get", get)
    desktop._check(tmp_path)
    assert desktop._update == "v0.5.5"
    assert urls == [f"https://api.github.com/repos/{desktop.REPOSITORY}/releases/latest"]


def test_windows_shortcuts_use_stable_launcher_in_temporary_folder(tmp_path, monkeypatch):
    if desktop.sys.platform != "win32":
        pytest.skip("Windows desktop only")
    import win32com.client

    path = release(tmp_path, "a")
    (path / "TermLooper.exe").touch()
    monkeypatch.setattr(desktop, "_shortcut", lambda folder, label: tmp_path / f"{label}.lnk")
    desktop._links(path)
    shell = win32com.client.Dispatch("WScript.Shell")
    for label, expected in [("TermLooper", ""), ("TermLooper 回滚", "rollback")]:
        link = shell.CreateShortcut(str(tmp_path / f"{label}.lnk"))
        assert link.TargetPath == str(tmp_path / "TermLooper.exe")
        assert link.Arguments == expected
