"""Read-only directory suggestions; project assignment always requires confirmation."""

import hashlib
import json
from pathlib import Path

from .models import RawWindow
from .projects import normalize_directory
from .service import raw_window
from .storage import Conflict
from .windows import same_window


def directory_key(manager, terminal):
    directory = manager.backend.working_directory(raw_window(terminal))
    return normalize_directory(directory)


def _project_roots(store, *, local_only=False):
    roots = []
    for project in store.list_projects():
        if local_only and project["machine_id"] != store.machine_id:
            continue
        try:
            _, key = normalize_directory(project["directory"])
            roots.append((Path(key), project))
        except (ValueError, OSError):
            continue
    return roots


def _match(roots, key):
    matches = [(root, project) for root, project in roots if Path(key).is_relative_to(root)]
    if not matches:
        return None, "当前目录不属于已配置项目。"
    depth = max(len(root.parts) for root, _ in matches)
    best = [(root, project) for root, project in matches if len(root.parts) == depth]
    if len(best) != 1:
        return None, "当前目录匹配多个项目，请手动选择。"
    return best[0][1], ""


def _fingerprint(terminal, key):
    window = raw_window(terminal)
    return hashlib.sha256(json.dumps([
        window.hwnd, window.pid, window.process_created, window.process_name.lower(),
        window.window_token, key,
    ]).encode()).hexdigest()


def detect(manager, *, terminal_ids=None, guard=None, project_id=None):
    with manager.lock:
        terminals = [
            t
            for t in manager.refresh()
            if t["present"]
            and t["visible"]
            and not t["project_id"]
            and (terminal_ids is None or t["terminal_id"] in terminal_ids)
        ]
        roots = _project_roots(manager.store, local_only=project_id is not None)
        result = {
            "checked": len(terminals),
            "unmatched": 0,
            "unreadable": 0,
            "suggestions": [],
            "issues": [],
        }
        for terminal in terminals:
            if guard and not guard():
                raise Conflict("卡片已过期或项目绑定已变化，请重新打开。")
            item = {
                "terminal_id": terminal["terminal_id"],
                "terminal_name": terminal["display_name"] or terminal["title"],
            }
            try:
                directory, key = directory_key(manager, terminal)
            except Exception:
                result["unreadable"] += 1
                result["issues"].append({**item, "reason": "无法可靠读取终端当前目录。"})
                continue
            project, reason = _match(roots, key)
            if project is None:
                result["unmatched"] += 1
                result["issues"].append({**item, "directory": directory, "reason": reason})
                continue
            if project_id and project["project_id"] != project_id:
                continue
            if project_id:
                item["fingerprint"] = _fingerprint(terminal, key)
            result["suggestions"].append(
                {
                    **item,
                    "project_id": project["project_id"],
                    "project_name": project["name"],
                    "directory": directory,
                    "project_directory": project["directory"],
                    "match_kind": "exact"
                    if key == normalize_directory(project["directory"])[1]
                    else "subdirectory",
                }
            )
        return result


def confirm(
    manager, terminal_id, project_id, *, guard=None, identity=None, expected_directory=None,
    fingerprint=None,
):
    with manager.lock:
        if guard and not guard():
            raise Conflict("卡片已过期或项目绑定已变化，请重新打开。")
        manager.refresh()
        terminal = manager.store.get_terminal(terminal_id)
        if not terminal["present"] or terminal["project_id"]:
            raise Conflict("终端已关闭或已归入项目，请重新检测。")
        if identity and not same_window(RawWindow(**identity), raw_window(terminal)):
            raise Conflict("终端窗口身份已变化，请重新检测。")
        manager.store.get_project(project_id)
        try:
            _, actual = directory_key(manager, terminal)
            if expected_directory and actual != normalize_directory(expected_directory)[1]:
                raise Conflict("终端目录已变化，请重新检测。")
            if fingerprint and (
                not terminal["visible"] or _fingerprint(terminal, actual) != fingerprint
            ):
                raise Conflict("终端窗口或目录已变化，请重新检测。")
        except Conflict:
            raise
        except Exception as exc:
            raise Conflict("无法重新确认终端目录，请重新检测。") from exc
        with manager.store.transaction():
            if guard and not guard():
                raise Conflict("卡片已过期或项目绑定已变化，请重新打开。")
            current = manager.store.get_terminal(terminal_id)
            if (
                not current["present"]
                or current["project_id"]
                or manager.store.closing_terminal(terminal_id)
            ):
                raise Conflict("终端已关闭、正在关闭或已归入项目，请重新检测。")
            roots = _project_roots(manager.store, local_only=fingerprint is not None)
            project, _ = _match(roots, actual)
            if not project or project["project_id"] != project_id:
                raise Conflict("终端目录或项目配置已变化，请重新检测。")
            return manager.store.assign_project(terminal_id, project_id)
