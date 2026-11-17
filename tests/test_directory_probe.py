from types import SimpleNamespace

import pytest

from terminal_agent.models import RawWindow, Screen
from terminal_agent.windows import InputError


class Console:
    def __init__(self):
        self.attached = False

    def candidates(self, pid):
        return [(200, 2.0)]

    def attach(self, pid):
        self.attached = True
        return True

    def detach(self):
        self.attached = False

    def created(self, pid):
        return 2.0

    def console_window(self):
        return 20

    def owner(self, hwnd):
        return 10

    def process_ids(self):
        return [200, 201]


def test_directory_uses_agent_cwd_instead_of_terminal_host_or_parent_shell(tmp_path):
    from terminal_agent.directory_probe import probe

    api = Console()
    backend = SimpleNamespace(validate=lambda w: True, capture=lambda w: Screen())
    processes = {
        200: SimpleNamespace(
            pid=200, name=lambda: "pwsh.exe", parents=lambda: [], cwd=lambda: "C:/wrong"
        ),
        201: SimpleNamespace(
            pid=201, name=lambda: "codex.exe", parents=lambda: [], cwd=lambda: str(tmp_path)
        ),
    }
    assert probe(
        RawWindow(10, 100, "WindowsTerminal.exe", 1, "Codex"), backend, api, processes.__getitem__
    ) == str(tmp_path)
    assert not api.attached


@pytest.mark.parametrize("directory", [None, "C:\\", "D:\\中文 project"])
def test_powershell_reads_provider_directory_from_current_prompt(tmp_path, directory):
    from terminal_agent.directory_probe import probe

    api = Console()
    api.process_ids = lambda: [200]
    directory = directory or str(tmp_path)
    screen = Screen(text=f"PS C:\\old> cd new\nPS {directory}> ")
    backend = SimpleNamespace(validate=lambda w: True, capture=lambda w: screen)
    shell = SimpleNamespace(
        pid=200, name=lambda: "pwsh.exe", parents=lambda: [], cwd=lambda: "C:/wrong"
    )
    window = RawWindow(10, 100, "WindowsTerminal.exe", 1, "Codex")
    assert probe(window, backend, api, lambda pid: shell) == directory
    screen = Screen(text="PS C:\\old> run-command\nOutput without a prompt")
    with pytest.raises(InputError):
        probe(window, backend, api, lambda pid: shell)
    assert not api.attached


def test_ambiguous_console_or_changed_window_has_no_directory(tmp_path):
    from terminal_agent.directory_probe import probe

    api = Console()
    backend = SimpleNamespace(validate=lambda w: False)
    with pytest.raises(InputError):
        probe(RawWindow(10, 100, "WindowsTerminal.exe", 1, "Codex"), backend, api)
    assert not api.attached
    backend.validate = lambda w: True
    api.owner = lambda hwnd: 99
    with pytest.raises(InputError):
        probe(RawWindow(10, 100, "WindowsTerminal.exe", 1, "Codex"), backend, api)
