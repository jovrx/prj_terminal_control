import pytest
from pydantic import ValidationError

from terminal_agent.config import Settings, load_settings
from terminal_agent.models import TaskRequest


def test_environment_credentials_override_file_without_repr_leak(tmp_path, monkeypatch):
    config = tmp_path / "test.toml"
    config.write_text('timeout_seconds = 60\n[feishu]\nallowed_users = ["ou_1"]', encoding="utf-8")
    monkeypatch.setenv("TERMINAL_AGENT_API_TOKEN", "secret-api-token")
    monkeypatch.setenv("FEISHU_APP_SECRET", "secret-app-key")
    settings = load_settings(config)
    assert settings.timeout_seconds == 60
    assert settings.api_token == "secret-api-token"
    assert settings.feishu.app_secret == "secret-app-key"
    assert "secret-api-token" not in repr(settings)
    assert "secret-app-key" not in repr(settings)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"host": "0.0.0.0"},
        {"codex_command": "codex\nrun"},
        {"stable_samples": 1},
        {"detector_rules": {"typo": "x"}},
    ],
)
def test_configuration_rejects_unsafe_or_unusable_settings(kwargs):
    with pytest.raises(ValidationError):
        Settings(**kwargs)


@pytest.mark.parametrize("instruction", ["\x1b[31mwork", "\x00work", "\x03", "   "])
def test_instruction_cannot_embed_terminal_controls(instruction):
    with pytest.raises(ValidationError):
        TaskRequest(agent="codex", terminal_id="t", instruction=instruction)
