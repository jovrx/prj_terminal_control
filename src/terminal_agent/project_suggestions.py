"""Manual, read-only project suggestions for currently unassigned terminals."""

from .projects import normalize_directory
from .service import raw_window
from .storage import Conflict


def directory_key(manager, terminal):
    directory = manager.backend.working_directory(raw_window(terminal))
    return normalize_directory(directory)


def detect(manager):
    with manager.lock:
        terminals = [t for t in manager.refresh() if t["present"] and not t["project_id"]]
        projects = {}
        for project in manager.store.list_projects():
            try:
                _, key = normalize_directory(project["directory"])
                projects[key] = project
            except (ValueError, OSError):
                continue
        result = {"checked": len(terminals), "unmatched": 0, "unreadable": 0, "suggestions": []}
        for terminal in terminals:
            try:
                directory, key = directory_key(manager, terminal)
            except Exception:
                result["unreadable"] += 1
                continue
            project = projects.get(key)
            if project is None:
                result["unmatched"] += 1
                continue
            result["suggestions"].append(
                {
                    "terminal_id": terminal["terminal_id"],
                    "terminal_name": terminal["display_name"] or terminal["title"],
                    "project_id": project["project_id"],
                    "project_name": project["name"],
                    "directory": directory,
                }
            )
        return result


def confirm(manager, terminal_id, project_id):
    with manager.lock:
        manager.refresh()
        terminal = manager.store.get_terminal(terminal_id)
        if not terminal["present"] or terminal["project_id"]:
            raise Conflict("终端已关闭或已归入项目，请重新检测。")
        project = manager.store.get_project(project_id)
        try:
            _, actual = directory_key(manager, terminal)
            _, expected = normalize_directory(project["directory"])
        except Exception as exc:
            raise Conflict("无法重新确认终端目录，请重新检测。") from exc
        if actual != expected:
            raise Conflict("终端目录已变化，请重新检测。")
        return manager.store.assign_project(terminal_id, project_id)
