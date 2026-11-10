import pytest

from terminal_agent.instance import InstanceLock


def test_second_instance_cannot_control_same_desktop(tmp_path):
    path = tmp_path / "tasks.db"
    with InstanceLock(path):
        with pytest.raises(RuntimeError, match="already running"):
            with InstanceLock(path):
                pytest.fail("two controllers acquired the same desktop")
    with InstanceLock(path):
        pass
