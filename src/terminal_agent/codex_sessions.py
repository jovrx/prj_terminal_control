"""List local, resumable Codex threads through its App Server."""

import json
import os
import re
import subprocess
from datetime import datetime
from queue import Empty, Queue
from threading import Thread

from .agent_discovery import discover_agents
from .storage import Conflict

SESSION_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)
SESSION_LIMIT = 20


def _read_list(executable, directory):
    requests = (
        {
            "id": 1, "method": "initialize",
            "params": {"clientInfo": {"name": "termlooper", "version": "0.1.0"}},
        },
        {"method": "initialized"},
        {
            "id": 2, "method": "thread/list",
            "params": {"cwd": directory, "limit": SESSION_LIMIT, "sortKey": "updated_at"},
        },
    )
    result = Queue()
    with subprocess.Popen(
        [executable, "app-server"],
        cwd=directory,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        def receive():
            try:
                for line in process.stdout:
                    message = json.loads(line)
                    if message.get("id") == 2:
                        result.put(message["result"]["data"])
                        return
            except (OSError, TypeError, ValueError, KeyError, AttributeError):
                pass
            result.put(None)

        reader = Thread(target=receive, daemon=True)
        reader.start()
        try:
            for request in requests:
                process.stdin.write(json.dumps(request) + "\n")
            process.stdin.flush()
            return result.get(timeout=10)
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
            reader.join(timeout=1)


def list_sessions(settings, directory):
    codex = next(item for item in discover_agents(settings) if item["agent"] == "codex")
    try:
        threads = _read_list(codex["executable"], directory) if codex["executable"] else None
    except (OSError, Empty):
        threads = None
    if not isinstance(threads, list):
        raise Conflict("无法读取 Codex 会话，请在终端打开会话菜单后使用「操作终端菜单」。")
    directory_key = os.path.normcase(os.path.realpath(directory))
    options = {}
    for item in threads:
        if not isinstance(item, dict):
            continue
        session, cwd = item.get("id"), item.get("cwd")
        if (
            not isinstance(session, str)
            or not SESSION_ID.fullmatch(session)
            or not isinstance(cwd, str)
            or not os.path.isabs(cwd)
            or os.path.normcase(os.path.realpath(cwd)) != directory_key
            or item.get("ephemeral")
        ):
            continue
        title = item.get("name") or item.get("preview")
        title = " ".join(title.split()) if isinstance(title, str) else ""
        updated_at = item.get("updatedAt")
        try:
            time = datetime.fromtimestamp(updated_at).strftime("%Y-%m-%d %H:%M")
        except (TypeError, ValueError, OSError, OverflowError):
            time = ""
        label = title[:60] or f"会话 {session[-8:]}"
        options[session] = f"{label} · {time}" if time else label
    return list(options.items())[:SESSION_LIMIT]
