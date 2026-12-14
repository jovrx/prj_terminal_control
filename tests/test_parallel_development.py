import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from terminal_agent.config import Settings
from terminal_agent.service import Manager
from terminal_agent.storage import Conflict, Store

from .helpers import FakeWindows
from .test_feishu_cards import buttons, click, panel
from .test_feishu_cards import cards_context as cards_context


@pytest.fixture
def repository(tmp_path):
    root = tmp_path / "project '中文'; $test"
    root.mkdir()
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@local",
            "commit",
            "--allow-empty",
            "-m",
            "initial",
        ],
        check=True,
        capture_output=True,
    )
    (root / ".gitignore").write_text(".worktrees/\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", ".gitignore"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@local",
            "commit",
            "-m",
            "ignore worktrees",
        ],
        check=True,
        capture_output=True,
    )
    return root


@pytest.fixture
def bootstrap(tmp_path, monkeypatch):
    from terminal_agent import parallel_development as parallel

    path = tmp_path / "skills/using-superpowers/SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("Superpowers", encoding="utf-8")
    monkeypatch.setattr(parallel, "superpowers_skill", lambda *a, **kw: path)
    return path


@pytest.mark.parametrize("agent", ["codex", "claude", "deepseek"])
def test_parallel_launch_bootstraps_in_managed_worktree_and_never_replays(
    repository, bootstrap, agent, monkeypatch
):
    monkeypatch.setattr(
        "terminal_agent.storage.now_iso", lambda: "2026-11-21T15:11:59.750+08:00"
    )
    store = Store(repository.parent / "parallel.db")
    config = Settings(codex_command="custom-codex --profile work", claude_command="custom-claude")
    launcher = repository.parent / "DeepSeek Harness CLI.cmd"
    launcher.touch()
    config.deepseek_command = str(launcher)
    backend, starts, titles = FakeWindows(), [], []
    backend.launch_terminal = lambda directory, marker, command=None, **kwargs: starts.append(
        (directory, command, marker)
    )
    backend.set_terminal_title = lambda window, name: titles.append(name)
    project = store.create_project("Project", str(repository), str(repository))
    manager = Manager(config, store, backend)
    try:
        result = manager.create_terminal(
            project["project_id"], "parallel", agent=agent, parallel=True
        )
        assert len(starts) == 1
        assert Path(starts[0][0]).parent == repository / ".worktrees"
        expected_name = "Project 202611211511"
        assert result["display_name"] == expected_name
        assert starts[0][2].startswith("并行 ")
        assert starts[0][2] == result["marker"]
        from terminal_agent.models import RawWindow

        store.sync_windows(
            [RawWindow(10, 20, "WindowsTerminal.exe", 1, result["marker"], window_token=7)]
        )
        associated = store.get_launch("parallel")
        assert associated["status"] == "opened"
        manager.refresh_terminal_names()
        assert store.get_terminal(associated["terminal_id"])["display_name"] == expected_name
        assert store.list_terminals()[0]["display_name"] == expected_name
        assert titles == [expected_name]
        result = associated
        command = starts[0][1]
        if agent == "deepseek":
            assert "terminal_agent.deepseek" in command and str(launcher) in command
        else:
            assert command.startswith("custom-" + agent)
        from terminal_agent.parallel_development import SESSION_MARKER

        assert SESSION_MARKER in command
        assert "当前目录" in command
        assert (repository / ".worktrees").exists()
        assert store._rows("SELECT * FROM development_workspaces")[0]["path"] == starts[0][0]
        assert (
            manager.create_terminal(project["project_id"], "parallel", agent=agent, parallel=True)
            == result
        )
        assert not store.list_tasks()
        assert len(starts) == 1
    finally:
        store.close()


def test_parallel_git_root_uses_main_checkout_and_reuses_linked_worktree(repository):
    from terminal_agent.parallel_development import repository_root

    child = repository / ".worktrees/feature"
    subprocess.run(
        ["git", "-C", str(repository), "worktree", "add", "-b", "feature", str(child)],
        check=True,
        capture_output=True,
    )
    assert repository_root(child) == repository.resolve()


def test_parallel_rejects_non_git_directory_before_opening_terminal(tmp_path, bootstrap):
    store = Store(tmp_path / "store.db")
    project = store.create_project("not git", str(tmp_path), str(tmp_path))
    backend = FakeWindows()
    backend.launch_terminal = lambda *a, **kw: pytest.fail("must not open terminal")
    try:
        with pytest.raises(Conflict, match="Git"):
            Manager(Settings(), store, backend).create_terminal(
                project["project_id"], "bad", agent="codex", parallel=True
            )
        assert not store.list_launches()
    finally:
        store.close()


@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_superpowers_requires_enabled_installed_plugin_and_reads_agent_specific_home(
    tmp_path, monkeypatch, agent
):
    from terminal_agent.parallel_development import superpowers_skill

    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    root = tmp_path / (".codex" if agent == "codex" else ".claude")
    plugin = root / "plugins/cache/local/superpowers/1.0.0"
    skill = plugin / "skills/using-superpowers/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("skill", encoding="utf-8")
    worktree_skill = plugin / "skills/using-git-worktrees/SKILL.md"
    worktree_skill.parent.mkdir(parents=True)
    worktree_skill.write_text("worktree skill", encoding="utf-8")
    if agent == "codex":
        config = root / "config.toml"
        config.write_text('[plugins."superpowers@local"]\nenabled=true\n', encoding="utf-8")
    else:
        config = root / "settings.json"
        config.write_text(json.dumps({"enabledPlugins": {"superpowers@local": True}}))
        (root / "plugins/installed_plugins.json").write_text(
            json.dumps(
                {
                    "version": 2,
                    "plugins": {
                        "superpowers@local": [{"scope": "user", "installPath": str(plugin)}]
                    },
                }
            )
        )
    assert superpowers_skill(agent, tmp_path / "project", home=tmp_path) == skill.resolve()
    worktree_skill.unlink()
    with pytest.raises(Conflict, match="Superpowers"):
        superpowers_skill(agent, tmp_path / "project", home=tmp_path)
    worktree_skill.write_text("worktree skill", encoding="utf-8")
    config.write_text(
        '[plugins."superpowers@local"]\nenabled=false\n'
        if agent == "codex"
        else json.dumps({"enabledPlugins": {"superpowers@local": False}}),
        encoding="utf-8",
    )
    with pytest.raises(Conflict, match="Superpowers"):
        superpowers_skill(agent, tmp_path / "project", home=tmp_path)


def parallel_form(context):
    _, _, settings, cards, outgoing = context
    return click(cards, settings, panel(cards, settings, outgoing), "并行开发")["card"]["data"]


def test_parallel_menu_and_card_default_to_bound_project_and_codex(cards_context, repository):
    store, _, settings, cards, outgoing = cards_context
    project = store.create_project("Project", str(repository), str(repository))
    store.set_feishu_project(settings.app_id, project["project_id"], expected=None)
    result = cards.handle_menu(
        settings,
        {"event_id": "parallel-menu"},
        {
            "event_key": "terminal_parallel",
            "operator": {"operator_id": {"open_id": "ou_owner"}},
        },
    )
    assert result["handled"]
    form = outgoing[-1][2]["card"]
    controls = form["body"]["elements"][1]["elements"]
    selector = next(e for e in controls if e.get("name") == "agent")
    assert selector["initial_option"] == "codex"
    assert {o["value"] for o in selector["options"]} == {"codex", "claude", "deepseek"}
    project_selector = next(e for e in controls if e.get("name") == "project_id")
    assert project_selector["initial_option"] == project["project_id"]
    assert len(project_selector["options"]) == 1
    assert "启动并行开发" in [b["text"]["content"] for b in buttons(form)]
    assert not store.list_launches()


@pytest.mark.parametrize("agent", [None, "claude"])
def test_parallel_callback_only_queues_and_worker_starts_once(
    cards_context, repository, bootstrap, agent
):
    store, _, settings, cards, outgoing = cards_context
    project = store.create_project("Project", str(repository), str(repository))
    form = parallel_form(cards_context)
    fields = {"project_id": project["project_id"], "terminal_name": "parallel"}
    if agent:
        fields["agent"] = agent
    result = click(cards, settings, form, "启动并行开发", fields=fields)
    assert result["toast"]["type"] == "success" and not store.list_launches()
    backend, starts, sent = FakeWindows(), [], []
    backend.launch_terminal = lambda directory, marker, command=None: starts.append(
        (directory, command)
    )
    manager = Manager(Settings(), store, backend)
    notifier = SimpleNamespace(
        send_card=lambda chat, content, **kw: sent.append(content),
        send_text=lambda chat, content, **kw: sent.append(content),
    )
    for _ in range(2):
        cards.terminal_controls.deliver(settings, outgoing[-1][2], notifier, manager)
    assert len(starts) == 1
    assert Path(starts[0][0]).parent == repository / ".worktrees"
    assert "TermLooper Worktree" in starts[0][1]
    assert store.list_launches()[0]["agent"] == (agent or "codex")
    assert "工作区" in json.dumps(sent, ensure_ascii=False)
    assert not store.list_tasks()


@pytest.mark.parametrize("agent", ["shell", "bad"])
def test_parallel_form_rejects_shell_or_unknown_agent(cards_context, repository, agent):
    store, _, settings, cards, _ = cards_context
    project = store.create_project("Project", str(repository), str(repository))
    result = click(
        cards,
        settings,
        parallel_form(cards_context),
        "启动并行开发",
        fields={
            "project_id": project["project_id"],
            "agent": agent,
        },
    )
    assert result["toast"]["type"] == "error"
    assert not store.list_launches()


@pytest.mark.parametrize("change", ["directory", "rebound", "revoked", "expired", "plugin"])
def test_parallel_worker_revalidates_before_opening(
    cards_context, repository, bootstrap, monkeypatch, change
):
    from terminal_agent import parallel_development as parallel

    store, _, settings, cards, outgoing = cards_context
    project = store.create_project("Project", str(repository), str(repository))
    form = parallel_form(cards_context)
    click(cards, settings, form, "启动并行开发", fields={"project_id": project["project_id"]})
    payload = outgoing[-1][2]
    if change == "directory":
        other = repository / "moved"
        other.mkdir()
        store.update_project(
            project["project_id"], {"directory": str(other), "directory_key": str(other)}
        )
    elif change == "rebound":
        store.set_feishu_project(settings.app_id, project["project_id"], expected=None)
    elif change == "revoked":
        store.revoke_feishu_bindings(settings.app_id)
    elif change == "expired":
        cards.clock = lambda: 10**12
    else:

        def unavailable(*args, **kw):
            raise Conflict("Superpowers 未安装")

        monkeypatch.setattr(parallel, "superpowers_skill", unavailable)
    backend = FakeWindows()
    backend.launch_terminal = lambda *a, **kw: pytest.fail("stale request must not launch")
    messages = []
    notifier = SimpleNamespace(
        send_card=lambda *a, **kw: messages.append(a),
        send_text=lambda *a, **kw: messages.append(a),
    )
    cards.terminal_controls.deliver(
        settings, payload, notifier, Manager(Settings(), store, backend)
    )
    assert not store.list_launches()
    if change in {"directory", "plugin"}:
        assert messages


def test_parallel_project_pages_preserve_mode_and_reject_ungrouped(cards_context, repository):
    store, _, settings, cards, _ = cards_context
    for i in range(11):
        store.create_project(f"Project {i}", str(repository), str(repository) + str(i))
    form = parallel_form(cards_context)
    next_page = click(cards, settings, form, "下一页项目")["card"]["data"]
    assert "Worktree" in next_page["header"]["title"]["content"]
    result = click(
        cards, settings, next_page, "启动并行开发", fields={"project_id": "__ungrouped__"}
    )
    assert result["toast"]["type"] == "error"
    assert not store.list_launches()


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell literal argument boundary")
def test_parallel_bootstrap_is_one_literal_argument(repository, bootstrap, monkeypatch):
    from terminal_agent.parallel_development import parallel_command
    from terminal_agent.windows import WindowsBackend

    output = repository.parent / "prompt.json"
    escaped = str(output).replace("'", "''")
    base = (
        "function Save-AgentArgument { "
        "@{count=$args.Count;prompt=$args[0]} | ConvertTo-Json | "
        f"Set-Content -Encoding UTF8 -LiteralPath '{escaped}' "
        "}; Save-AgentArgument"
    )
    command = parallel_command(base, str(repository), "codex")
    launches = []
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", lambda args, **kwargs: launches.append(args))
        WindowsBackend(2, 0.2).launch_terminal(str(repository), "Parallel test", command)
    encoded = launches[0][-1]
    subprocess.run(
        ["powershell.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        check=True,
        capture_output=True,
        timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    value = json.loads(output.read_text(encoding="utf-8-sig"))
    assert value["count"] == 1
    assert "TermLooper Worktree" in value["prompt"]
    assert "当前分支" in value["prompt"]
    assert "Write Git commit messages and merge request titles and descriptions in English." in (
        value["prompt"]
    )


def test_parallel_rejects_project_change_during_environment_check(
    repository, bootstrap, monkeypatch
):
    import terminal_agent.service as service

    store = Store(repository.parent / "changed.db")
    project = store.create_project("Project", str(repository), str(repository))
    original = service.parallel_command
    other = repository / "other"
    other.mkdir()

    def changed(*args):
        command = original(*args)
        store.update_project(
            project["project_id"], {"directory": str(other), "directory_key": str(other)}
        )
        return command

    monkeypatch.setattr(service, "parallel_command", changed)
    backend = FakeWindows()
    backend.launch_terminal = lambda *a, **kw: pytest.fail("changed directory must not launch")
    try:
        with pytest.raises(Conflict, match="目录"):
            Manager(Settings(), store, backend).create_terminal(
                project["project_id"], "changed", agent="codex", parallel=True
            )
        assert not store.list_launches()
    finally:
        store.close()
