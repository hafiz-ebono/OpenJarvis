from pathlib import Path

import pytest

from openjarvis.core.config import JarvisConfig, load_config
from openjarvis.work.policy import WorkModeError, work_mode


def test_on(work_on):
    assert work_mode() is True
    assert work_mode(JarvisConfig()) is True


def test_off(work_off):
    assert work_mode() is False


def test_missing_default_file_is_off(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    monkeypatch.delenv("OPENJARVIS_CONFIG", raising=False)
    assert work_mode() is False
    assert work_mode(JarvisConfig()) is False
    assert work_mode(load_config()) is False


@pytest.mark.parametrize(
    "source", ["env", "env-default", "loaded", "explicit", "explicit-default"]
)
def test_missing_named_file_stops(tmp_path, monkeypatch, source):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OPENJARVIS_CONFIG", raising=False)
    path = tmp_path / "typo.toml"
    if source.endswith("default"):  # naming the default path still names a file
        path = tmp_path / "home" / "config.toml"
    explicit = source.startswith("explicit")
    if not explicit:
        monkeypatch.setenv("OPENJARVIS_CONFIG", str(path))
    config = None
    if explicit:
        config = load_config(path)
    elif source == "loaded":
        config = load_config()
    with pytest.raises(WorkModeError, match=path.name):
        work_mode(config)


def test_relative_env_path_lost_by_chdir_stops(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OPENJARVIS_CONFIG", "mine.toml")
    (tmp_path / "mine.toml").write_text("[work]\nenabled = true\n")
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path)
    assert work_mode() is True
    monkeypatch.chdir(tmp_path / "elsewhere")
    with pytest.raises(WorkModeError, match="mine.toml"):
        work_mode()


@pytest.mark.parametrize("source", ["env", "explicit"])
def test_dangling_parent_folder_stops(tmp_path, monkeypatch, source):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OPENJARVIS_CONFIG", raising=False)
    (tmp_path / "linked").symlink_to(tmp_path / "gone")
    path = tmp_path / "linked" / "config.toml"
    config = None
    if source == "env":
        monkeypatch.setenv("OPENJARVIS_CONFIG", str(path))
    else:
        config = load_config(path)
    with pytest.raises(WorkModeError, match="config.toml"):
        work_mode(config)


@pytest.mark.parametrize("text", ['[work]\nenabled = "yes"\n', "[work\n"])
def test_bad_setting_stops(work_off, text):
    work_off.write_text(text)
    with pytest.raises(WorkModeError, match="config.toml"):
        work_mode()


@pytest.mark.parametrize(
    "data",
    [
        b"work = true\n",
        b"[[work]]\nenabled = true\n",
        b"[work]\nenabled = 1\n",
        b"\xff",
    ],
)
def test_other_bad_settings_stop(work_off, data):
    work_off.write_bytes(data)
    with pytest.raises(WorkModeError, match="config.toml"):
        work_mode()


def test_unreadable_file_stops(work_off):
    work_off.unlink()
    work_off.mkdir()
    with pytest.raises(WorkModeError, match="config.toml"):
        work_mode()


def test_loaded_config_path_wins_over_env(work_off, tmp_path):
    cfg = JarvisConfig()
    cfg._config_path = tmp_path / "other.toml"
    cfg._config_path.write_text("[work]\nenabled = true\n")
    assert work_mode(cfg) is True


@pytest.mark.parametrize(
    "text",
    [
        "[work]\nenable = true\n",
        "[work]\nenabled = true\nenable = false\n",
        "[Work]\nenabled = true\n",
        '[" work "]\nenabled = true\n',
        "WORK = true\n",
    ],
)
def test_mistyped_setting_stops(work_off, text):
    work_off.write_text(text)
    with pytest.raises(WorkModeError, match="config.toml"):
        work_mode()


@pytest.mark.parametrize(
    "source", ["env", "default", "loaded", "env-changed", "explicit", "relative"]
)
def test_dangling_symlink_stops(tmp_path, monkeypatch, source):
    link, target = tmp_path / "config.toml", tmp_path / "target.toml"
    link.symlink_to(target)
    elsewhere = str(tmp_path / "home")  # a default config that is not the link
    explicit = source in ("explicit", "relative")
    monkeypatch.setenv("OPENJARVIS_HOME", elsewhere if explicit else str(tmp_path))
    if source in ("env", "loaded", "env-changed"):
        monkeypatch.setenv("OPENJARVIS_CONFIG", str(link))
    # load_config() stores the resolved target, not the link itself.
    config = None
    if source in ("loaded", "env-changed"):
        config = load_config()
    elif source == "explicit":
        config = load_config(link)
    elif source == "relative":
        monkeypatch.chdir(tmp_path)
        config = load_config(Path("config.toml"))
        monkeypatch.chdir(tmp_path.parent)
    if source == "env-changed":
        monkeypatch.delenv("OPENJARVIS_CONFIG")
        monkeypatch.setenv("OPENJARVIS_HOME", elsewhere)
    with pytest.raises(WorkModeError, match="config.toml"):
        work_mode(config)
    target.write_text("[work]\nenabled = true\n")
    assert work_mode(config) is True
