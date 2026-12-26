"""Stop the project's service before start.bat launches its replacement."""

import sys
from pathlib import Path

import psutil


def _service_options(arguments):
    if len(arguments) >= 3 and arguments[1] == "-m":
        if arguments[2] == "terminal_agent.tray":
            return arguments[3:]
        if arguments[2] == "terminal_agent":
            options = arguments[3:]
            command = options[0] if options and not options[0].startswith("-") else "serve"
            return options if command in {"serve", "tray"} else None
    if arguments and Path(arguments[0]).stem.lower() in {
        "termlooper", "terminal-agent", "termlooper-tray", "terminal-agent-tray"
    }:
        options = arguments[1:]
        if options and options[0] == "diagnose":
            return None
        return options
    return None


def is_project_service(arguments, cwd, config):
    options = _service_options(arguments)
    if options is None:
        return False
    configured = "config.local.toml"
    for index, option in enumerate(options):
        if option == "--config":
            if index + 1 == len(options):
                return False
            configured = options[index + 1]
            break
        if option.startswith("--config="):
            configured = option.split("=", 1)[1]
            break
    return (Path(cwd) / configured).resolve() == Path(config).resolve()


def stop_existing(config):
    targets = []
    parents = {}
    current_pid = psutil.Process().pid
    for process in psutil.process_iter(["name"]):
        try:
            if process.pid == current_pid:
                continue
            # Avoid expensive remote command-line reads for unrelated Windows processes.
            name = Path(process.info["name"] or "").stem.lower()
            if sys.platform == "win32" and not name.startswith("python") and name not in {
                "termlooper", "terminal-agent", "termlooper-tray", "terminal-agent-tray",
            }:
                continue
            try:
                arguments = process.cmdline()
            except psutil.AccessDenied:
                # Unrelated interpreters from another user's session may be unreadable.
                continue
            if _service_options(arguments) is not None:
                if is_project_service(arguments, process.cwd(), config):
                    parents[process.pid] = process.ppid()
                    targets.append(process)
        except psutil.NoSuchProcess:
            continue
    for process in targets:
        try:
            # Stop only the controller, preserving terminal windows and their Agent processes.
            process.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(targets, timeout=15)
    if alive:
        raise RuntimeError("The previous service did not exit; no replacement was started.")
    # Windows venv launches the interpreter as a child of a matching redirector.
    # Wait for both PIDs above, but count the service tree only once.
    return sum(parent not in parents for parent in parents.values())


def main():
    try:
        stopped = stop_existing(sys.argv[1])
    except (psutil.Error, OSError, RuntimeError):
        print("[ERROR] Could not stop the previous service. Check permissions and retry.")
        return 1
    print(
        "Previous service stopped. Restarting..." if stopped
        else "Service is not running. Starting..."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
