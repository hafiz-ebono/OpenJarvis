"""Rewriting a config file must never turn work mode off."""

from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from openjarvis.cli import cli
from openjarvis.core.config import HardwareInfo
from openjarvis.work.policy import WorkModeError

ON = "[work]\nenabled = true\n"
OFF = '[engine]\ndefault = "ollama"\n'
COMMANDS = {
    "init": ["init", "--engine", "ollama", "--no-download", "--force"],
    "preset": ["init", "--preset", "chat-simple", "--force"],
    "bootstrap": ["_bootstrap", "--write-config", "--engine", "ollama", "--model", "m"],
    "quickstart": ["quickstart", "--force"],
}


@pytest.fixture
def default_config(tmp_path, monkeypatch):
    """The file the commands write; ``OPENJARVIS_CONFIG`` points elsewhere."""
    home = tmp_path / "home"
    path = home / "config.toml"
    for module in (
        "openjarvis.core.config",
        "openjarvis.cli.init_cmd",
        "openjarvis.cli.quickstart_cmd",
    ):
        monkeypatch.setattr(f"{module}.DEFAULT_CONFIG_DIR", home)
        monkeypatch.setattr(f"{module}.DEFAULT_CONFIG_PATH", path)
    monkeypatch.setattr("openjarvis.cli.init_cmd.PrivacyScanner", MagicMock())
    # quickstart goes on to probe engines after writing; none of that matters here.
    monkeypatch.setattr(
        "openjarvis.cli.quickstart_cmd._check_engine_health", lambda key: False
    )
    monkeypatch.setattr(
        "openjarvis.cli.quickstart_cmd._discover_healthy_engines", lambda: []
    )
    hw = HardwareInfo(platform="linux", cpu_brand="x", cpu_count=1, ram_gb=4.0)
    monkeypatch.setattr("openjarvis.cli.quickstart_cmd.detect_hardware", lambda: hw)
    monkeypatch.setenv("OPENJARVIS_HOME", str(home))
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(tmp_path / "not-there.toml"))
    return path


def _run(command):
    result = CliRunner().invoke(cli, COMMANDS[command])
    # quickstart exits 1 later on (no engine here); nothing may crash.
    assert isinstance(result.exception, (type(None), SystemExit)), result.output
    return result


@pytest.mark.parametrize("command", list(COMMANDS))
def test_work_config_is_not_overwritten(default_config, command):
    default_config.parent.mkdir()
    default_config.write_text(ON)
    result = _run(command)
    assert result.exit_code == 1, result.output
    assert "Remove the [work] section" in result.output
    assert "Traceback" not in result.output
    assert default_config.read_text() == ON


@pytest.mark.parametrize("command", list(COMMANDS))
def test_work_off_config_is_overwritten(default_config, command):
    default_config.parent.mkdir()
    default_config.write_text(OFF)
    result = _run(command)
    assert default_config.read_text() != OFF, result.output


@pytest.mark.parametrize("command", list(COMMANDS))
def test_first_time_setup_writes_the_config(default_config, command):
    result = _run(command)
    assert default_config.exists(), result.output


@pytest.mark.parametrize(
    "text", ["[work\n", '[work]\nenabled = "yes"\n', "[Work]\nenabled = true\n"]
)
def test_unreadable_setting_is_not_overwritten(tmp_path, text):
    from openjarvis.work.policy import refuse_to_drop_work_mode

    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(WorkModeError, match=r"Remove the \[work\] section"):
        refuse_to_drop_work_mode(path)


def test_dangling_link_is_not_overwritten(tmp_path):
    from openjarvis.work.policy import refuse_to_drop_work_mode

    path = tmp_path / "config.toml"
    path.symlink_to(tmp_path / "gone.toml")
    with pytest.raises(WorkModeError, match=r"Remove the \[work\] section"):
        refuse_to_drop_work_mode(path)
