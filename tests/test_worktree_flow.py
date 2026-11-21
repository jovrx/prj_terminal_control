import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from terminal_agent.development import Development
from terminal_agent.development_cleanup import cleanup
from terminal_agent.models import RawWindow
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


def test_git_subjects_are_short_english_while_requirement_title_stays_original(development):
    service, project, root = development
    workspace = service.create(project, "english-subject", "codex")
    (Path(workspace["path"]) / "feature.txt").write_text("feature")
    title = "修复终端名称，并顺便调整后台配色和渠道页面结构"
    request = service.submit(workspace["workspace_id"], title)
    assert git(workspace["path"], "log", "-1", "--format=%s") == "Fix terminal naming"
    assert service.request(request["request_id"])["title"] == title
    assert service.prepare(request["request_id"])["status"] == "ready"
    integration = Path(service.request(request["request_id"])["integration_path"])
    assert git(integration, "log", "-1", "--format=%s") == "Merge: Fix terminal naming"


def test_development_cleanup_waits_seven_days_and_rechecks_unmerged_tips(development):
    service, project, root = development
    workspace = service.create(project, "cleanup-dev", "codex")
    path, branch = Path(workspace["path"]), workspace["branch"]
    launch, _ = service.store.reserve_launch(
        project["project_id"], workspace["launch_id"], directory=str(path),
        agent="codex", parallel=True,
    )
    window = RawWindow(10, 100, "WindowsTerminal.exe", 1.0, launch["marker"], window_token=5)
    terminal = service.store.sync_windows([window])[0]
    assert service.store.get_launch(launch["request_id"])["terminal_id"] == terminal["terminal_id"]
    assert cleanup(service, project)[0]["reason"] == "开发终端仍打开"

    service.store.sync_windows([])
    closed = service.store.get_terminal(terminal["terminal_id"])["closed_at"]
    assert closed is not None
    assert cleanup(service, project)[0]["reason"] == "终端关闭未满 7 天"
    assert path.exists()
    with service.store.transaction():
        service.store.db.execute(
            "UPDATE terminals SET closed_at=? WHERE terminal_id=?",
            ((datetime.now(UTC) - timedelta(days=7)).isoformat(), terminal["terminal_id"]),
        )
    service.store.sync_windows([])
    eligible = cleanup(service, project)[0]
    assert eligible["reason"] is None

    (path / "keep.txt").write_text("not merged")
    git(path, "add", "keep.txt")
    git(path, "commit", "-m", "new work")
    assert cleanup(service, project)[0]["reason"] == "分支最新提交尚未合入目标分支"
    result = cleanup(service, project, {branch: eligible["revision"]})
    assert result[0]["status"] == "skipped"
    assert (path / "keep.txt").read_text() == "not merged"

    git(root, "merge", "--ff-only", branch)
    eligible = cleanup(service, project)[0]
    result = cleanup(service, project, {branch: eligible["revision"]})
    assert result[0]["status"] == "removed", result
    assert not path.exists()
    assert (root / "keep.txt").read_text() == "not merged"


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
    assert service.confirm(request["request_id"])["status"] == "merged"
    assert (root / "base.txt").read_text() == "uncommitted"
    assert (root / "feature.txt").read_text() == "feature"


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


def test_confirm_restores_index_worktree_untracked_and_keeps_runtime(development):
    service, project, root = development
    w = service.create(project, "autostash", "codex")
    (Path(w["path"]) / "feature.txt").write_text("feature")
    r = service.prepare(service.submit(w["workspace_id"], "feature")["request_id"])
    (root / "base.txt").write_text("staged\n")
    git(root, "add", "base.txt")
    (root / "base.txt").write_text("unstaged\n")
    (root / "new 中文.txt").write_bytes(b"untracked\r\n")
    runtime = root / ".terminal-agent"
    runtime.mkdir()
    (runtime / "registration.token").write_text("keep running")
    result = service.confirm(r["request_id"])
    assert result["status"] == "merged"
    assert (root / "feature.txt").read_text() == "feature"
    assert (root / "base.txt").read_text() == "unstaged\n"
    assert git(root, "show", ":base.txt") == "staged"
    assert (root / "new 中文.txt").read_bytes() == b"untracked\r\n"
    assert (runtime / "registration.token").read_text() == "keep running"
    assert git(root, "check-ignore", ".terminal-agent/registration.token")
    assert result["stash_state"] == "restored"
    assert git(root, "rev-parse", result["stash_ref"]) == result["stash_sha"]
    assert service.confirm(r["request_id"])["status"] == "merged"
    assert (root / "base.txt").read_text() == "unstaged\n"


def test_confirm_retries_target_restore_after_transient_index_lock(development, monkeypatch):
    import terminal_agent.development as module

    service, project, root = development
    w = service.create(project, "retry-index-lock", "codex")
    (Path(w["path"]) / "feature.txt").write_text("feature")
    r = service.prepare(service.submit(w["workspace_id"], "feature")["request_id"])
    (root / "base.txt").write_text("local work")
    original = module.git
    attempts = 0

    def transient_lock(path, *args, **kwargs):
        nonlocal attempts
        if Path(path) == root and args[:3] == ("stash", "apply", "--index") and attempts == 0:
            attempts += 1
            return subprocess.CompletedProcess(
                ["git"], 1, "", "fatal: Unable to create '.git/index.lock': File exists."
            )
        return original(path, *args, **kwargs)

    monkeypatch.setattr(module, "git", transient_lock)
    result = service.confirm(r["request_id"])

    assert attempts == 1
    assert result["status"] == "merged"
    assert result["stash_state"] == "restored"
    assert (root / "base.txt").read_text() == "local work"
    assert (root / "feature.txt").read_text() == "feature"


def test_confirm_keeps_backup_when_local_changes_conflict_with_merge(development):
    service, project, root = development
    w = service.create(project, "conflicting-local", "codex")
    (Path(w["path"]) / "base.txt").write_text("feature\n")
    r = service.prepare(service.submit(w["workspace_id"], "feature")["request_id"])
    (root / "base.txt").write_text("local work\n")
    result = service.confirm(r["request_id"])
    assert result["status"] == "merged"
    assert git(root, "show", "HEAD:base.txt") == "feature"
    assert result["stash_state"] == "conflict"
    assert "local work" in (root / "base.txt").read_text()
    assert git(root, "show", result["stash_ref"] + ":base.txt") == "local work"
    assert result["stash_ref"] in result["detail"]
    before = (root / "base.txt").read_bytes()
    service.confirm(r["request_id"])
    assert (root / "base.txt").read_bytes() == before


def test_confirm_restores_saved_changes_if_merge_fails(development, monkeypatch):
    import terminal_agent.development as module

    service, project, root = development
    w = service.create(project, "failed-merge", "codex")
    (Path(w["path"]) / "feature.txt").write_text("feature")
    r = service.prepare(service.submit(w["workspace_id"], "feature")["request_id"])
    (root / "base.txt").write_text("local work")
    before = git(root, "rev-parse", "HEAD")
    original = module.git

    def fail_merge(path, *args, **kwargs):
        if Path(path) == root and args[:2] == ("merge", "--ff-only"):
            raise Conflict("simulated merge failure")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(module, "git", fail_merge)
    with pytest.raises(Conflict, match="simulated merge failure"):
        service.confirm(r["request_id"])
    assert git(root, "rev-parse", "HEAD") == before
    assert (root / "base.txt").read_text() == "local work"
    assert not (root / "feature.txt").exists()
    assert service.request(r["request_id"])["stash_state"] == "restored"


def test_confirm_refuses_unresolved_index_without_stashing(development):
    service, project, root = development
    w = service.create(project, "unresolved", "codex")
    (Path(w["path"]) / "feature.txt").write_text("feature")
    r = service.prepare(service.submit(w["workspace_id"], "feature")["request_id"])
    git(root, "checkout", "-b", "other")
    (root / "base.txt").write_text("other\n")
    git(root, "commit", "-am", "other")
    git(root, "checkout", "master")
    (root / "base.txt").write_text("local\n")
    git(root, "add", "base.txt")
    git(root, "stash", "push", "-m", "user backup")
    # Build Git's three conflict stages without a MERGE_HEAD marker.
    stages = [
        git(root, "rev-parse", revision + ":base.txt")
        for revision in ("HEAD", "other", "stash@{0}")
    ]
    index = "0 " + "0" * 40 + "\tbase.txt\n"
    index += "".join(f"100644 {sha} {stage}\tbase.txt\n" for stage, sha in enumerate(stages, 1))
    result = subprocess.run(
        ["git", "-C", str(root), "update-index", "--index-info"],
        input=index.encode("utf-8"),
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    assert git(root, "diff", "--name-only", "--diff-filter=U") == "base.txt"
    before = git(root, "status", "--porcelain")
    with pytest.raises(Conflict):
        service.confirm(r["request_id"])
    assert git(root, "status", "--porcelain") == before
    assert not (root / "feature.txt").exists()


@pytest.mark.parametrize("interrupt_at", ["saving", "saved", "restoring"])
def test_confirm_recovers_after_process_stops_during_autostash(development, interrupt_at):
    service, project, root = development
    w = service.create(project, "interrupted-stash", "codex")
    (Path(w["path"]) / "feature.txt").write_text("feature")
    r = service.prepare(service.submit(w["workspace_id"], "feature")["request_id"])
    (root / "base.txt").write_text("local work")
    ref = "refs/termlooper/autostash/interrupted"
    git(root, "stash", "push", "--include-untracked", "--message", ref)
    sha = git(root, "rev-parse", "refs/stash")
    git(root, "merge", "--ff-only", r["result_sha"])
    if interrupt_at == "restoring":
        git(root, "stash", "apply", "--index", sha)
    service._update(
        "development_merges",
        "request_id",
        r["request_id"],
        stash_path=str(root),
        stash_ref=ref,
        stash_sha=None if interrupt_at == "saving" else sha,
        stash_state=interrupt_at,
    )
    restarted = Development(service.store)
    result = restarted.confirm(r["request_id"])
    assert result["status"] == "merged"
    assert (root / "base.txt").read_text() == "local work"
    assert (root / "feature.txt").read_text() == "feature"
    assert git(root, "rev-parse", ref) == sha
    assert result["stash_state"] == ("conflict" if interrupt_at == "restoring" else "restored")
    assert ref in result["detail"]


def test_confirm_does_not_stash_if_integration_was_modified(development):
    service, project, root = development
    w = service.create(project, "dirty-integration", "codex")
    (Path(w["path"]) / "feature.txt").write_text("feature")
    r = service.prepare(service.submit(w["workspace_id"], "feature")["request_id"])
    (Path(r["integration_path"]) / "pending.txt").write_text("not reviewed")
    (root / "base.txt").write_text("local work")
    with pytest.raises(Conflict, match="未提交"):
        service.confirm(r["request_id"])
    assert (root / "base.txt").read_text() == "local work"
    assert git(root, "stash", "list") == ""
    assert service.request(r["request_id"])["stash_state"] is None


def test_stashing_dirty_gitignore_keeps_previously_ignored_files_private(development, monkeypatch):
    import terminal_agent.development as module

    service, project, root = development
    w = service.create(project, "dirty-ignore", "codex")
    (Path(w["path"]) / "feature.txt").write_text("feature")
    r = service.prepare(service.submit(w["workspace_id"], "feature")["request_id"])
    (root / ".gitignore").write_text(".worktrees/\n/private cache/\n")
    cache = root / "private cache"
    cache.mkdir()
    (cache / "secret.txt").write_text("keep private")
    original = module.git

    def inspect_during_merge(path, *args, **kwargs):
        if Path(path) == root and args[:2] == ("merge", "--ff-only"):
            assert (cache / "secret.txt").read_text() == "keep private"
            assert git(root, "status", "--porcelain") == ""
        return original(path, *args, **kwargs)

    monkeypatch.setattr(module, "git", inspect_during_merge)
    result = service.confirm(r["request_id"])
    assert result["status"] == "merged"
    assert (root / ".gitignore").read_text() == ".worktrees/\n/private cache/\n"
    assert (cache / "secret.txt").read_text() == "keep private"
    assert "private cache" not in git(root, "ls-tree", "-r", result["stash_sha"] + "^3")
    exclude = Path(git(root, "rev-parse", "--git-path", "info/exclude"))
    if not exclude.is_absolute():
        exclude = root / exclude
    assert result["stash_ref"] not in exclude.read_text()


def test_confirm_does_not_overwrite_ignored_local_files(development):
    service, project, root = development
    w = service.create(project, "ignored-collision", "codex")
    (Path(w["path"]) / "private.txt").write_text("incoming")
    r = service.prepare(service.submit(w["workspace_id"], "feature")["request_id"])
    (root / ".gitignore").write_text(".worktrees/\n/private.txt\n")
    (root / "private.txt").write_text("local private data")
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(Conflict):
        service.confirm(r["request_id"])
    assert git(root, "rev-parse", "HEAD") == before
    assert (root / "private.txt").read_text() == "local private data"
    assert (root / ".gitignore").read_text() == ".worktrees/\n/private.txt\n"


def test_other_request_cannot_merge_while_target_backup_is_pending(development):
    service, project, root = development
    a = service.create(project, "pending-backup", "codex")
    (Path(a["path"]) / "first.txt").write_text("first")
    first = service.prepare(service.submit(a["workspace_id"], "first")["request_id"])
    b = service.create(project, "other-request", "codex")
    (Path(b["path"]) / "second.txt").write_text("second")
    second = service.prepare(service.submit(b["workspace_id"], "second")["request_id"])
    (root / "base.txt").write_text("local work")
    ref = "refs/termlooper/autostash/pending"
    git(root, "stash", "push", "--message", ref)
    sha = git(root, "rev-parse", "refs/stash")
    service._update(
        "development_merges",
        "request_id",
        first["request_id"],
        stash_path=str(root),
        stash_ref=ref,
        stash_sha=sha,
        stash_state="saved",
    )
    before = git(root, "rev-parse", "HEAD")
    with pytest.raises(Conflict, match="待恢复"):
        service.confirm(second["request_id"])
    assert git(root, "rev-parse", "HEAD") == before
    assert git(root, "show", sha + ":base.txt") == "local work"
    assert not (root / "second.txt").exists()
