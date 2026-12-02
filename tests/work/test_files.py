import json
import os
import re
import stat

import click
import pytest
import tomlkit

from openjarvis.core.paths import get_config_path
from openjarvis.work import files
from openjarvis.work.files import (
    MAIL_SETTINGS,
    WORK_SETTINGS,
    config_target,
    env_path,
    plan_config,
    read_env,
    upsert_mcp_server,
    write_config,
    write_env,
)
from openjarvis.work.policy import WorkModeError, work_mode

SENTINEL = "sk-ant-TESTSECRET-1"


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("OPENJARVIS_HOME", str(home))
    monkeypatch.delenv("OPENJARVIS_CONFIG", raising=False)
    return home


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_env_created_0600(fake_home):
    assert write_env({"ANTHROPIC_API_KEY": SENTINEL}) == ["ANTHROPIC_API_KEY"]
    path = env_path()
    assert path == fake_home / "env"
    assert _mode(path) == 0o600
    assert _mode(fake_home) == 0o700
    assert read_env(path) == {"ANTHROPIC_API_KEY": SENTINEL}


def test_env_merge_is_idempotent(fake_home):
    fake_home.mkdir(mode=0o700)
    path = env_path()
    path.write_text("# note\nexport TRELLO_TOKEN=a\nOTHER=1\n")
    path.chmod(0o600)
    assert write_env({"TRELLO_TOKEN": "b"}) == ["TRELLO_TOKEN"]
    assert write_env({"TRELLO_TOKEN": "b"}) == []
    text = path.read_text()
    assert len(re.findall(r"TRELLO_TOKEN=", text)) == 1
    assert "# note" in text and "OTHER=1" in text
    assert read_env(path)["TRELLO_TOKEN"] == "b"


def test_env_quotes_spaces_and_hash(fake_home):
    write_env({"A": "x y", "B": "p#q", "C": "plain"})
    assert read_env(env_path()) == {"A": "x y", "B": "p#q", "C": "plain"}


def test_loose_env_is_fixed_first(fake_home, monkeypatch):
    fake_home.mkdir(mode=0o700)
    path = env_path()
    path.write_text("OTHER=1\n")
    path.chmod(0o644)
    seen = []
    real = files.secure_existing

    def spy(p):
        seen.append(real(p))
        return seen[-1]

    monkeypatch.setattr(files, "secure_existing", spy)
    write_env({"A": "1"})
    assert seen == [True]
    assert _mode(path) == 0o600


def test_symlinked_env_refused(fake_home, tmp_path):
    fake_home.mkdir(mode=0o700)
    target = tmp_path / "real-env"
    target.write_text("A=1\n")
    env_path().symlink_to(target)
    with pytest.raises(WorkModeError):
        write_env({"A": "2"})
    assert target.read_text() == "A=1\n"
    assert env_path().is_symlink()


def _apply(path, settings=WORK_SETTINGS):
    doc, changes = plan_config(path, settings)
    write_config(path, doc)
    return changes


def test_merge_keeps_comments_and_other_tables(fake_home):
    fake_home.mkdir(mode=0o700)
    path = get_config_path()
    path.write_text(
        '# mine\n[work]\nenabled = false\nreply_senders = ["slack:U1"]\n'
        "[memory]\nenabled = true # keep\n"
    )
    changes = _apply(path)
    text = path.read_text()
    for kept in ("# mine", "# keep", "[memory]", "reply_senders"):
        assert kept in text
    data = tomlkit.parse(text).unwrap()
    assert data["work"]["reply_senders"] == ["slack:U1"]
    for table, values in WORK_SETTINGS.items():
        for key, value in values.items():
            assert data[table][key] == value
    names = [c.key for c in changes]
    assert "work.enabled" in names and "memory.enabled" not in names
    assert next(c for c in changes if c.key == "work.enabled").old is False
    assert work_mode()


def test_mail_settings_merge(fake_home):
    path = get_config_path()
    _apply(path, {**WORK_SETTINGS, **MAIL_SETTINGS})
    assert tomlkit.parse(path.read_text())["security"]["pii_scanner"] is False


def test_backup_and_atomic(fake_home, monkeypatch):
    fake_home.mkdir(mode=0o700)
    path = get_config_path()
    path.write_text("[memory]\nenabled = false\n")
    before = path.read_bytes()
    doc, _ = plan_config(path, WORK_SETTINGS)
    backup = write_config(path, doc)
    assert re.fullmatch(r"config\.toml\.bak-\d{8}-\d{6}", backup.name)
    assert backup.read_bytes() == before
    assert _mode(backup) == 0o600
    assert _mode(path) == 0o600

    # A second write in the same second keeps the first backup.
    after_first = path.read_bytes()
    doc, _ = plan_config(path, {"memory": {"enabled": False}})
    second = write_config(path, doc)
    assert second != backup and backup.read_bytes() == before
    assert second.read_bytes() == after_first

    current = path.read_bytes()
    doc, _ = plan_config(path, {"memory": {"enabled": True}})

    def boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    names_before = set(os.listdir(fake_home))
    with pytest.raises(OSError):
        write_config(path, doc)
    assert path.read_bytes() == current
    leftover = set(os.listdir(fake_home)) - names_before
    assert all(".bak-" in n for n in leftover)  # no temp file left


def test_new_config_has_no_backup(fake_home):
    path = get_config_path()
    doc, changes = plan_config(path, WORK_SETTINGS)
    assert write_config(path, doc) is None
    assert _mode(path) == 0o600
    assert "work.enabled" in [c.key for c in changes]


@pytest.mark.parametrize(
    "text,error",
    [
        ("[work\nenabled = true\n", click.ClickException),
        ('[work]\nenabled = "yes"\n', WorkModeError),
    ],
)
def test_invalid_existing_config_refused(fake_home, text, error):
    fake_home.mkdir(mode=0o700)
    path = get_config_path()
    path.write_text(text)
    with pytest.raises(error):
        plan_config(path, WORK_SETTINGS)
    assert path.read_text() == text


def test_symlinked_config_refused(fake_home, tmp_path):
    fake_home.mkdir(mode=0o700)
    real = tmp_path / "real.toml"
    real.write_text("")
    get_config_path().symlink_to(real)
    with pytest.raises(click.ClickException):
        plan_config(get_config_path(), WORK_SETTINGS)
    with pytest.raises(click.ClickException):
        write_config(get_config_path(), tomlkit.document())
    assert real.read_text() == ""


def test_no_change_reports_empty(fake_home):
    path = get_config_path()
    _apply(path)
    assert plan_config(path, WORK_SETTINGS)[1] == []


def test_config_target_follows_openjarvis_config(fake_home, tmp_path, monkeypatch):
    other = tmp_path / "other.toml"
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(other))
    assert config_target() == other
    monkeypatch.delenv("OPENJARVIS_CONFIG")
    assert config_target() == get_config_path()


def test_upsert_mcp_server_keeps_others():
    doc = tomlkit.parse(
        "[tools.mcp]\nenabled = false\nservers = '"
        + json.dumps([{"name": "other", "command": "x"}, {"name": "trello", "v": 1}])
        + "'\n"
    )
    entry = {"name": "trello", "command": "npx", "args": ["-y", "pkg"]}
    assert upsert_mcp_server(doc, entry) is True
    mcp = tomlkit.parse(tomlkit.dumps(doc))["tools"]["mcp"]
    assert mcp["enabled"] is True
    servers = json.loads(mcp["servers"])
    assert [s["name"] for s in servers] == ["other", "trello"]
    assert servers[1] == entry
    assert upsert_mcp_server(doc, entry) is False


def test_upsert_mcp_server_on_empty_doc():
    doc = tomlkit.document()
    assert upsert_mcp_server(doc, {"name": "trello"}) is True
    mcp = tomlkit.parse(tomlkit.dumps(doc))["tools"]["mcp"]
    assert json.loads(mcp["servers"]) == [{"name": "trello"}]


def test_upsert_refuses_unreadable_servers():
    doc = tomlkit.parse("[tools.mcp]\nservers = 'servers.json'\n")
    with pytest.raises(click.ClickException):
        upsert_mcp_server(doc, {"name": "trello"})


def test_settings_land_beside_existing_sub_tables(fake_home):
    import tomllib

    fake_home.mkdir(mode=0o700)
    path = get_config_path()
    path.write_text(
        '[engine.ollama]\nhost = "http://127.0.0.1:11434"\n'
        '[server.auth]\napi_key = "x"\n'
        "[work]\nenabled = false # why\n"
    )
    _apply(path)
    data = tomllib.loads(path.read_text())
    for table, values in WORK_SETTINGS.items():
        for key, value in values.items():
            assert data[table][key] == value
    assert data["engine"]["ollama"] == {"host": "http://127.0.0.1:11434"}
    assert data["server"]["auth"] == {"api_key": "x"}
    assert "# why" in path.read_text()


def test_env_value_that_looks_quoted_round_trips(fake_home):
    write_env({"A": '"abc"', "B": "'x'"})
    assert read_env(env_path()) == {"A": '"abc"', "B": "'x'"}
    assert write_env({"A": '"abc"', "B": "'x'"}) == []


@pytest.mark.parametrize(
    "sep",
    ["\n", "\r", "\r\n", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85"] + [" ", " "],
)
def test_env_value_cannot_split_lines(fake_home, sep):
    with pytest.raises(click.ClickException):
        write_env({"A": f"x{sep}INJECTED=1"})
    assert not env_path().exists()


def test_env_value_with_edge_spaces_round_trips(fake_home):
    write_env({"A": " x", "B": "y\t"})
    assert read_env(env_path()) == {"A": " x", "B": "y\t"}


def test_config_write_leaves_parent_mode_alone(fake_home, tmp_path, monkeypatch):
    parent = tmp_path / "shared"
    parent.mkdir(mode=0o755)
    parent.chmod(0o755)
    path = parent / "other.toml"
    path.write_text("")
    doc, _ = plan_config(path, WORK_SETTINGS)
    backup = write_config(path, doc)
    assert _mode(parent) == 0o755
    assert _mode(path) == 0o600 and _mode(backup) == 0o600
    new = tmp_path / "fresh" / "config.toml"
    write_config(new, plan_config(new, WORK_SETTINGS)[0])
    assert _mode(new.parent) == 0o700


def test_unfixable_loose_mode_is_work_mode_error(fake_home, monkeypatch):
    fake_home.mkdir(mode=0o700)
    env_path().write_text("A=1\n")
    env_path().chmod(0o644)

    def denied(*a, **kw):
        raise PermissionError("denied")

    monkeypatch.setattr(os, "chmod", denied)
    with pytest.raises(WorkModeError, match="owner-only"):
        files.secure_existing(env_path())


@pytest.mark.parametrize("text", ["tools = 1\n", "[tools]\nmcp = 1\n"])
def test_upsert_refuses_non_table_tools(text):
    with pytest.raises(click.ClickException):
        upsert_mcp_server(tomlkit.parse(text), {"name": "trello"})
