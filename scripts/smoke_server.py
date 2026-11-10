"""Live HTTP smoke check using a temporary database, no tasks or external credentials."""

import json
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import psutil


def main():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    token = secrets.token_urlsafe(32)
    environment = {key: value for key, value in os.environ.items() if not key.startswith("FEISHU_")}
    environment["TERMINAL_AGENT_API_TOKEN"] = token
    with tempfile.TemporaryDirectory(prefix="terminal-agent-smoke-") as directory:
        root = Path(directory)
        config = root / "config.toml"
        config.write_text(
            f"port = {port}\ndatabase_path = '{(root / 'smoke.db').as_posix()}'\n", encoding="utf-8"
        )
        with (root / "server.log").open("w", encoding="utf-8") as output:
            child = subprocess.Popen(
                [sys.executable, "-m", "terminal_agent", "serve", "--config", str(config)],
                cwd=root,
                env=environment,
                stdout=output,
                stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            try:
                deadline = time.monotonic() + 30
                with httpx.Client(
                    base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=3
                ) as client:
                    while True:
                        if child.poll() is not None:
                            raise RuntimeError("server exited before health check")
                        try:
                            if client.get("/health").status_code == 200:
                                break
                        except httpx.TransportError:
                            pass
                        if time.monotonic() >= deadline:
                            raise TimeoutError("server health deadline exceeded")
                        time.sleep(0.2)
                    assert client.get("/api/terminals").status_code == 401
                    headers = {"Authorization": f"Bearer {token}"}
                    response = client.get("/api/tasks", headers=headers)
                    assert response.status_code == 200 and response.json() == []
                    assert client.get("/docs").status_code == 200
                    assert (
                        client.get("/api/status", headers=headers).json()[
                            "notifications_configured"
                        ]
                        is False
                    )
                    print(
                        json.dumps(
                            {
                                "health": "ok",
                                "unauthorized": 401,
                                "tasks": 0,
                                "openapi_ui": 200,
                                "external_notifications": False,
                            }
                        )
                    )
            finally:
                # Windows venv's python.exe can be a launcher, with the real interpreter
                # as a child. Stop the entire tree we created, not just the launcher.
                try:
                    root_process = psutil.Process(child.pid)
                    processes = root_process.children(recursive=True) + [root_process]
                except psutil.NoSuchProcess:
                    processes = []
                for process in processes:
                    try:
                        process.terminate()
                    except psutil.NoSuchProcess:
                        pass
                _, remaining = psutil.wait_procs(processes, timeout=10)
                for process in remaining:
                    process.kill()
                psutil.wait_procs(remaining, timeout=5)
                child.wait(timeout=5)


if __name__ == "__main__":
    main()
