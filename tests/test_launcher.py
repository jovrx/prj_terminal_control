import subprocess
import sys
import time

import pytest

from terminal_agent.launcher import is_project_service, stop_existing


@pytest.mark.parametrize(
    "arguments,expected",
    [
        (["python", "-m", "terminal_agent", "tray", "--config", "config.local.toml"], True),
        (["python", "-m", "terminal_agent", "serve"], True),
        (["pythonw", "-m", "terminal_agent.tray", "--config=config.local.toml"], True),
        (["termlooper-tray.exe", "--config", "config.local.toml"], True),
        (["python", "-m", "terminal_agent", "diagnose"], False),
        (["python", "-m", "terminal_agent.launcher", "config.local.toml"], False),
        (["python", "-m", "terminal_agent", "serve", "--config", "other.toml"], False),
        (["python", "-c", "import terminal_agent"], False),
        (["python", "-m", "terminal_agent.capture_worker"], False),
    ],
)
def test_only_service_entry_points_using_project_config_are_selected(tmp_path, arguments, expected):
    assert is_project_service(arguments, tmp_path, tmp_path / "config.local.toml") is expected


def test_absolute_config_is_matched_even_when_started_from_another_directory(tmp_path):
    config = tmp_path / "project" / "config.local.toml"
    assert is_project_service(
        ["python", "-m", "terminal_agent", "serve", "--config", str(config)],
        tmp_path, config,
    )
    assert not is_project_service(
        ["python", "-m", "terminal_agent", "serve"], tmp_path, config
    )


def test_restart_stops_only_matching_service_process_and_handles_no_service(tmp_path):
    # A real process with the service's command line, without starting Windows automation.
    package = tmp_path / "terminal_agent"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "__main__.py").write_text(
        "import time\nfrom pathlib import Path\n"
        "Path(__import__('sys').argv[-1] + '.ready').touch()\ntime.sleep(60)\n",
        encoding="utf-8",
    )
    processes = [
        subprocess.Popen(
            [sys.executable, "-m", "terminal_agent", "serve", "--config", str(tmp_path / name)],
            cwd=tmp_path,
        )
        for name in ("config.local.toml", "other.toml")
    ]
    try:
        deadline = time.monotonic() + 10
        while not all((tmp_path / f"{name}.ready").exists() for name in (
            "config.local.toml", "other.toml"
        )):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert stop_existing(tmp_path / "config.local.toml") == 1
        assert processes[0].wait(timeout=5) is not None
        assert processes[1].poll() is None
        assert stop_existing(tmp_path / "config.local.toml") == 0
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows batch entry point")
def test_start_batch_starts_then_restarts_and_check_preserves_running_service(tmp_path):
    import os
    import shutil
    import venv
    from pathlib import Path

    import terminal_agent.launcher as launcher

    root = Path(__file__).resolve().parents[1]
    shutil.copyfile(root / "start.bat", tmp_path / "start.bat")
    venv.EnvBuilder(system_site_packages=True).create(tmp_path / ".venv")
    package = tmp_path / "terminal_agent"
    package.mkdir()
    (package / "__init__.py").touch()
    shutil.copyfile(launcher.__file__, package / "launcher.py")
    (package / "api.py").write_text("def create_app(): pass\n", encoding="utf-8")
    (package / "tray.py").write_text("def prepare_settings(path): pass\n", encoding="utf-8")
    (tmp_path / "config.local.toml").touch()
    (package / "__main__.py").write_text(
        "import os, time\nfrom pathlib import Path\n"
        "with Path('starts.txt').open('a') as f: f.write(str(os.getpid()) + '\\n')\n"
        "if not os.environ.get('TERMINAL_LAUNCHER_TEST_EXIT'): time.sleep(60)\n",
        encoding="utf-8",
    )
    environment = {**os.environ, "TERMINAL_LAUNCHER_TEST_EXIT": "1"}

    def run(mode):
        return subprocess.run(
            [os.environ["COMSPEC"], "/d", "/c", "start.bat", mode],
            cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30,
        )

    first = run("console")
    assert first.returncode == 0, first.stdout + first.stderr
    assert "not running" in first.stdout
    assert len((tmp_path / "starts.txt").read_text().splitlines()) == 1
    running = subprocess.Popen(
        [sys.executable, "-m", "terminal_agent", "serve", "--config", "config.local.toml"],
        cwd=tmp_path,
    )
    try:
        deadline = time.monotonic() + 10
        while len((tmp_path / "starts.txt").read_text().splitlines()) != 2:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        check = run("check")
        assert check.returncode == 0, check.stdout + check.stderr
        assert running.poll() is None
        restarted = run("console")
        assert restarted.returncode == 0, restarted.stdout + restarted.stderr
        assert "Restarting" in restarted.stdout
        assert running.wait(timeout=5) is not None
        assert len((tmp_path / "starts.txt").read_text().splitlines()) == 3
    finally:
        if running.poll() is None:
            running.terminate()
        running.wait(timeout=5)
