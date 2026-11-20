import subprocess
from pathlib import Path

import pytest

from terminal_agent.development import Development
from terminal_agent.storage import Conflict, Store


def git(path, *args):
    result = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, encoding="utf-8"
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def development(tmp_path):
    root = tmp_path / "repo 中文's"
    root.mkdir()
    git(root, "init", "-b", "master")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.com")
    (root / "base.txt").write_text("base\n")
    (root / ".gitignore").write_text(".worktrees/\n")
    git(root, "add", ".")
    git(root, "commit", "-m", "initial")
    store = Store(tmp_path / "data.db")
    project = store.create_project("Project", str(root), str(root))
    service = Development(store)
    yield service, project, root
    store.close()


def test_two_workspaces_merge_against_latest_and_reuse_directory(development):
    service, project, root = development
    a = service.create(project, "launch-a", "codex")
    b = service.create(project, "launch-b", "claude")
    assert Path(a["path"]).parent == root / ".worktrees"
    assert git(root, "check-ignore", ".worktrees/probe")
    assert service.create(project, "launch-a", "codex")["path"] == a["path"]
    (Path(a["path"]) / "login.txt").write_text("login")
    ra = service.submit(a["workspace_id"], "login")
    assert service.prepare(ra["request_id"])["status"] == "ready"
    service.confirm(ra["request_id"])
    assert (root / "login.txt").exists()
    old_branch = a["branch"]
    a = service.next_requirement(a["workspace_id"], "search")
    assert a["branch"] != old_branch
    assert (Path(a["path"]) / "login.txt").exists()
    assert service.request(ra["request_id"])["status"] == "merged"
    (Path(b["path"]) / "export.txt").write_text("export")
    rb = service.submit(b["workspace_id"], "export")
    assert service.prepare(rb["request_id"])["status"] == "ready"
    service.confirm(rb["request_id"])
    assert (root / "login.txt").exists() and (root / "export.txt").exists()
    assert not (Path(a["path"]) / "export.txt").exists()
    assert service.confirm(rb["request_id"])["status"] == "merged"


def test_confirmation_revalidates_target_and_dirty_master_is_preserved(development):
    service, project, root = development
    w = service.create(project, "launch", "codex")
    (Path(w["path"]) / "feature.txt").write_text("feature")
    request = service.submit(w["workspace_id"], "feature")
    service.prepare(request["request_id"])
    (root / "other.txt").write_text("other")
    git(root, "add", "other.txt")
    git(root, "commit", "-m", "other")
    with pytest.raises(Conflict, match="变化|重新"):
        service.confirm(request["request_id"])
    service.prepare(request["request_id"])
    (root / "base.txt").write_text("uncommitted")
    with pytest.raises(Conflict, match="未提交"):
        service.confirm(request["request_id"])
    assert (root / "base.txt").read_text() == "uncommitted"
    assert not (root / "feature.txt").exists()


def test_conflict_keeps_integration_and_other_workspace_can_merge(development):
    service, project, root = development
    a = service.create(project, "a", "codex")
    b = service.create(project, "b", "codex")
    for w, text in [(a, "a\n"), (b, "b\n")]:
        (Path(w["path"]) / "base.txt").write_text(text)
    ra = service.submit(a["workspace_id"], "a")
    service.prepare(ra["request_id"])
    service.confirm(ra["request_id"])
    rb = service.submit(b["workspace_id"], "b")
    result = service.prepare(rb["request_id"])
    assert result["status"] == "conflict"
    assert "base.txt" in result["detail"]
    assert Path(result["integration_path"]).exists()
    assert (root / "base.txt").read_text() == "a\n"
    c = service.create(project, "c", "claude")
    (Path(c["path"]) / "third.txt").write_text("third")
    rc = service.submit(c["workspace_id"], "c")
    assert service.prepare(rc["request_id"])["status"] == "ready"
    service.confirm(rc["request_id"])
    assert (root / "third.txt").exists()


def test_new_requirement_rejects_dirty_workspace_and_preserves_pending_branch(development):
    service, project, root = development
    w = service.create(project, "a", "codex")
    path = Path(w["path"])
    (path / "change.txt").write_text("change")
    with pytest.raises(Conflict, match="未提交"):
        service.next_requirement(w["workspace_id"], "next")
    request = service.submit(w["workspace_id"], "first")
    new = service.next_requirement(w["workspace_id"], "next")
    assert new["path"] == w["path"] and new["branch"] != w["branch"]
    assert not (path / "change.txt").exists()
    assert service.prepare(request["request_id"])["status"] == "ready"
    service.confirm(request["request_id"])
    assert (root / "change.txt").exists()


def test_checks_failure_retains_integration_and_can_recheck(development):
    import sys

    from terminal_agent.config import Settings

    original, project, root = development
    service = Development(
        original.store,
        Settings(development_check_commands=[[sys.executable, "-c", "raise SystemExit(7)"]]),
    )
    w = service.create(project, "checks", "codex")
    (Path(w["path"]) / "feature.txt").write_text("feature")
    r = service.submit(w["workspace_id"], "feature")
    result = service.prepare(r["request_id"])
    assert result["status"] == "failed" and "exit 7" in result["detail"]
    assert Path(result["integration_path"]).exists()
    with pytest.raises(Conflict, match="尚未通过"):
        service.confirm(r["request_id"])
    service.settings = Settings()
    assert service.recheck(r["request_id"])["status"] == "ready"
    service.confirm(r["request_id"])
    assert (root / "feature.txt").exists()


def test_requests_survive_restart_and_later_source_commits_are_not_merged(development):
    service, project, root = development
    w = service.create(project, "restart", "codex")
    path = Path(w["path"])
    (path / "first.txt").write_text("first")
    r = service.submit(w["workspace_id"], "first")
    (path / "later.txt").write_text("later")
    git(path, "add", ".")
    git(path, "commit", "-m", "later")
    restarted = Development(service.store)
    assert restarted.request(r["request_id"])["source_sha"] == r["source_sha"]
    restarted.prepare(r["request_id"])
    restarted.confirm(r["request_id"])
    assert (root / "first.txt").exists() and not (root / "later.txt").exists()
    assert restarted.create(project, "restart", "codex")["workspace_id"] == w["workspace_id"]


def test_manual_conflict_resolution_can_be_checked_and_merged(development):
    service, project, root = development
    w = service.create(project, "manual", "codex")
    (Path(w["path"]) / "base.txt").write_text("feature\n")
    r = service.submit(w["workspace_id"], "feature")
    (root / "base.txt").write_text("master\n")
    git(root, "commit", "-am", "master")
    result = service.prepare(r["request_id"])
    assert result["status"] == "conflict"
    integration = Path(result["integration_path"])
    (integration / "base.txt").write_text("combined\n")
    git(integration, "add", "base.txt")
    git(integration, "commit", "-m", "resolve")
    assert service.recheck(r["request_id"])["status"] == "ready"
    service.confirm(r["request_id"])
    assert (root / "base.txt").read_text() == "combined\n"


def test_unignored_worktree_rule_is_added_without_committing_user_changes(development):
    service, project, root = development
    (root / ".gitignore").write_text("")
    (root / "base.txt").write_text("user changes")
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(Conflict, match="gitignore"):
        service.create(project, "missing-ignore", "codex")
    assert git(root, "check-ignore", ".worktrees/probe")
    assert git(root, "rev-parse", "HEAD") == before
    assert (root / "base.txt").read_text() == "user changes"
    assert not (root / ".worktrees").exists()


def test_modified_integration_requires_new_check(development):
    service, project, root = development
    w = service.create(project, "modified", "codex")
    (Path(w["path"]) / "feature.txt").write_text("feature")
    r = service.submit(w["workspace_id"], "feature")
    ready = service.prepare(r["request_id"])
    integration = Path(ready["integration_path"])
    (integration / "extra.txt").write_text("extra")
    git(integration, "add", ".")
    git(integration, "commit", "-m", "extra")
    with pytest.raises(Conflict, match="重新检查"):
        service.confirm(r["request_id"])
    assert not (root / "feature.txt").exists()


def test_two_confirmations_serialize_and_second_requires_fresh_prepare(development):
    from concurrent.futures import ThreadPoolExecutor

    service, project, root = development
    requests = []
    for name in ("a", "b"):
        w = service.create(project, name, "codex")
        (Path(w["path"]) / (name + ".txt")).write_text(name)
        request = service.submit(w["workspace_id"], name)
        requests.append(service.prepare(request["request_id"]))

    def confirm(r):
        try:
            return service.confirm(r["request_id"])["status"]
        except Conflict:
            return "stale"

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(confirm, requests)) == ["merged", "stale"]
    remaining = next(r for r in requests if service.request(r["request_id"])["status"] != "merged")
    service.prepare(remaining["request_id"])
    service.confirm(remaining["request_id"])
    assert (root / "a.txt").exists() and (root / "b.txt").exists()


def test_confirmation_is_pinned_to_the_reviewed_integration_version(development):
    service, project, root = development
    w = service.create(project, "reviewed", "codex")
    (Path(w["path"]) / "feature.txt").write_text("feature")
    r = service.submit(w["workspace_id"], "feature")
    old = service.prepare(r["request_id"])
    (root / "other.txt").write_text("other")
    git(root, "add", ".")
    git(root, "commit", "-m", "other")
    new = service.prepare(r["request_id"])
    with pytest.raises(Conflict, match="版本已变化"):
        service.confirm(
            r["request_id"],
            expected_result_sha=old["result_sha"],
            expected_target_sha=old["target_sha"],
        )
    service.confirm(
        r["request_id"],
        expected_result_sha=new["result_sha"],
        expected_target_sha=new["target_sha"],
    )
    assert (root / "feature.txt").exists()


def test_restart_recovers_switch_intent_and_requires_new_conversation(development, monkeypatch):
    service, project, _ = development
    w = service.create(project, "interrupted", "codex")
    original = service._update

    def fail_after_switch(table, key, value, **fields):
        if "generation" in fields:
            raise OSError("simulated process interruption")
        return original(table, key, value, **fields)

    monkeypatch.setattr(service, "_update", fail_after_switch)
    with pytest.raises(OSError, match="interruption"):
        service.next_requirement(w["workspace_id"], "next")
    restarted = Development(service.store)
    recovered = restarted.workspace(w["workspace_id"])
    assert recovered["branch"] != w["branch"] and recovered["generation"] == 2
    assert recovered["reset_required"] == 1 and recovered["next_branch"] is None
    assert git(recovered["path"], "branch", "--show-current") == recovered["branch"]
