"""Double-click launcher using this project's Python environment, without a console."""

import ctypes
import subprocess
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent
    python = root / ".venv/Scripts/pythonw.exe"
    if not python.is_file():
        ctypes.windll.user32.MessageBoxW(
            0, "请先按 README 创建 .venv 并安装本项目，再双击启动。", "终端管理", 0x10
        )
        return
    try:
        subprocess.Popen(
            [
                str(python),
                "-m",
                "terminal_agent",
                "tray",
                "--config",
                str(root / "config.local.toml"),
            ],
            cwd=root,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError:
        ctypes.windll.user32.MessageBoxW(
            0, "无法启动托盘，请检查 .venv、config.local.toml 和安装依赖。", "终端管理", 0x10
        )


if __name__ == "__main__":
    main()
