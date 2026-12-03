"""``jarvis work setup``: asks, writes owner-only, never echoes a secret."""

from __future__ import annotations

import json
import logging
import os
import stat

import pytest
import tomlkit
from click.testing import CliRunner

from openjarvis.cli import work_cmd
from openjarvis.core.paths import get_config_path
from openjarvis.work.files import WORK_SETTINGS, env_path, read_env
from openjarvis.work.policy import work_mode
from openjarvis.work.setup import Testers
from openjarvis.work.sources import SourceResult, read_sources

SENTINEL = "sk-ant-TESTSECRET-1"
IMAP_PW = "imap-PASSWORD-SENTINEL"
TRELLO_KEY = "trello-KEY-SENTINEL"
TRELLO_TOKEN = "trello-TOKEN-SENTINEL"
GOOGLE_SECRET = "google-SECRET-SENTINEL"
SECRETS = (SENTINEL, IMAP_PW, TRELLO_KEY, TRELLO_TOKEN, GOOGLE_SECRET)
ALL_OFF = "n\n" * 6  # mail, trello, gdrive, folders, repos, claude_sessions


@pytest.fixture
def fake_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("OPENJARVIS_HOME", str(home))
    monkeypatch.delenv("OPENJARVIS_CONFIG", raising=False)
    return home


class FakeTesters:
    def __init__(self, mail=(True, "ok"), trello=True, gdrive=True, folders=True):
        self.calls: list[tuple] = []
        self._mail, self._trello, self._gdrive = mail, trello, gdrive
        self._folders = folders

    def build(self) -> Testers:
        def imap(email, password, host):
            self.calls.append(("imap", email, host))
            return self._mail

        def trello(key, token):
            self.calls.append(("trello",))
            return SourceResult("trello", self._trello, "Trello says so.")

        def gdrive(client_id, secret):
            self.calls.append(("gdrive", client_id))
            return SourceResult("gdrive", self._gdrive, "Drive says so.")

        def paths(paths, *, git):
            self.calls.append(("paths", tuple(paths), git))
            ok = True if git else self._folders
            return SourceResult("repos" if git else "folders", ok, "checked")

        def claude_sessions():
            self.calls.append(("claude_sessions",))
            return SourceResult("claude_sessions", True, "found")

        return Testers(imap, trello, gdrive, paths, claude_sessions)


def _run(args, text, testers=None):
    fake = testers or FakeTesters()
    from openjarvis.work import setup as setup_mod

    orig = setup_mod.run_setup

    def run_setup(**kw):
        return orig(**kw, testers=fake.build())

    mp = pytest.MonkeyPatch()
    mp.setattr(setup_mod, "run_setup", run_setup)
    try:
        return CliRunner().invoke(work_cmd.work, ["setup", *args], input=text)
    finally:
        mp.undo()


def _clean(result, caplog):
    for secret in SECRETS:
        assert secret not in result.output
        assert secret not in caplog.text


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def _backups(path):
    return sorted(path.parent.glob(f"{path.name}.bak-*"))


def test_fresh_setup_writes_everything(fake_home, caplog):
    caplog.set_level(logging.DEBUG)
    result = _run([], f"{SENTINEL}\n{ALL_OFF}")
    assert result.exit_code == 0, result.output
    env = read_env(env_path())
    assert env["ANTHROPIC_API_KEY"] == SENTINEL
    assert len(env["OPENJARVIS_API_KEY"]) == 43
    assert _mode(env_path()) == 0o600
    doc = tomlkit.parse(get_config_path().read_text()).unwrap()
    for table, values in WORK_SETTINGS.items():
        for key, value in values.items():
            assert doc[table][key] == value
    assert work_mode() is True
    assert "jarvis work doctor" in result.output
    _clean(result, caplog)
    assert env["OPENJARVIS_API_KEY"] not in result.output


def test_no_secret_in_output_or_logs(fake_home, caplog):
    caplog.set_level(logging.DEBUG)
    text = (
        f"{SENTINEL}\n"
        f"y\nme@example.invalid\n\n{IMAP_PW}\nn\n"  # mail, no propose
        f"y\n{TRELLO_KEY}\n{TRELLO_TOKEN}\nn\n"  # trello, no propose
        f"y\nclient-id\n{GOOGLE_SECRET}\n"  # gdrive
        "n\nn\nn\n"
    )
    result = _run([], text)
    assert result.exit_code == 0, result.output
    _clean(result, caplog)
    env = read_env(env_path())
    assert env["OPENJARVIS_API_KEY"] not in result.output
    assert env["TRELLO_TOKEN"] == TRELLO_TOKEN
    assert IMAP_PW not in get_config_path().read_text()
    assert GOOGLE_SECRET not in env_path().read_text()


def test_existing_config_needs_confirmation(fake_home, caplog):
    fake_home.mkdir(mode=0o700)
    path = get_config_path()
    path.write_text('# keep me\n[engine]\ndefault = "ollama"\n')
    before = path.read_bytes()
    result = _run([], f"{SENTINEL}\n{ALL_OFF}n\n")
    assert result.exit_code == 0, result.output
    assert 'engine.default: "ollama" -> "cloud"' in result.output
    assert "Config left unchanged; work mode is not on" in result.output
    assert path.read_bytes() == before
    assert _backups(path) == []
    assert not env_path().exists()
    result = _run([], f"{SENTINEL}\n{ALL_OFF}y\n")
    assert result.exit_code == 0, result.output
    assert "# keep me" in path.read_text()
    assert work_mode() is True
    assert len(_backups(path)) == 1
    _clean(result, caplog)


def test_setup_twice_changes_nothing_second_time(fake_home, caplog):
    answers = "n\ny\n{}\n{}\nn\nn\nn\nn\nn\n"
    first = _run([], f"{SENTINEL}\n" + answers.format(TRELLO_KEY, TRELLO_TOKEN))
    assert first.exit_code == 0, first.output
    env_before = env_path().read_bytes()
    config_before = get_config_path().read_bytes()
    second = _run([], "\n" + answers.format("", ""))
    assert second.exit_code == 0, second.output
    assert env_path().read_bytes() == env_before
    assert get_config_path().read_bytes() == config_before
    assert _backups(get_config_path()) == []
    assert "Config already up to date" in second.output
    assert "Apply these changes?" not in second.output
    _clean(first, caplog)
    _clean(second, caplog)


def test_failing_source_does_not_abort(fake_home, caplog):
    fake = FakeTesters(
        mail=(False, "IMAP login failed: check the app password."),
        trello=False,
        gdrive=True,
        folders=False,
    )
    text = (
        f"{SENTINEL}\n"
        f"y\nme@example.invalid\n\n{IMAP_PW}\nn\n"
        f"y\n{TRELLO_KEY}\n{TRELLO_TOKEN}\nn\n"
        f"y\nclient-id\n{GOOGLE_SECRET}\n"
        "y\n/no/such/folder\nn\nn\n"
    )
    result = _run([], text, fake)
    assert result.exit_code == 0, result.output
    assert "FAIL mail: IMAP login failed" in result.output
    assert "FAIL trello:" in result.output
    assert "PASS gdrive:" in result.output
    assert "FAIL folders:" in result.output
    assert "Setup done" in result.output
    assert "Next: uv run jarvis work doctor" in result.output
    assert ("imap", "me@example.invalid", "imap.zoho.in") in fake.calls
    choices = read_sources()
    assert choices["mail"] == choices["trello"] == choices["gdrive"] == "read"
    assert choices["claude_sessions"] == "off"
    assert choices["folders"] == ["/no/such/folder"]
    _clean(result, caplog)


def test_existing_work_keys_kept(fake_home, caplog):
    fake_home.mkdir(mode=0o700)
    path = get_config_path()
    path.write_text('[work]\nreply_senders = ["a@example.invalid"]\n')
    result = _run(["--yes"], f"{SENTINEL}\n{ALL_OFF}")
    assert result.exit_code == 0, result.output
    work = tomlkit.parse(path.read_text())["work"]
    assert work["reply_senders"] == ["a@example.invalid"]
    assert work["enabled"] is True
    _clean(result, caplog)


def test_invalid_work_setting_stops(fake_home, caplog):
    fake_home.mkdir(mode=0o700)
    path = get_config_path()
    path.write_text('[work]\nenabled = "yes"\n')
    before = path.read_bytes()
    result = _run([], f"{SENTINEL}\n{ALL_OFF}y\n")
    assert result.exit_code != 0
    assert "enabled" in result.output
    assert not env_path().exists()
    assert path.read_bytes() == before
    _clean(result, caplog)


def test_trello_entry_added_on_first_run(fake_home, caplog):
    text = f"{SENTINEL}\nn\ny\n{TRELLO_KEY}\n{TRELLO_TOKEN}\nn\nn\nn\nn\nn\n"
    result = _run([], text)
    assert result.exit_code == 0, result.output
    mcp = tomlkit.parse(get_config_path().read_text())["tools"]["mcp"]
    assert mcp["enabled"] is True
    names = [s["name"] for s in json.loads(str(mcp["servers"]))]
    assert names == ["trello"]
    assert TRELLO_TOKEN not in get_config_path().read_text()
    _clean(result, caplog)


def test_pii_scanner_only_with_mail(fake_home, tmp_path, monkeypatch, caplog):
    text = f"{SENTINEL}\ny\nme@example.invalid\n\n{IMAP_PW}\n" + "n\n" * 6
    result = _run([], text)
    assert result.exit_code == 0, result.output
    doc = tomlkit.parse(get_config_path().read_text())
    assert doc["security"]["pii_scanner"] is False
    assert "work content including addresses goes to Anthropic unredacted" in (
        result.output
    )
    _clean(result, caplog)

    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path / "other"))
    result = _run([], f"{SENTINEL}\n{ALL_OFF}")
    assert result.exit_code == 0, result.output
    assert "security" not in tomlkit.parse(get_config_path().read_text())
    assert "unredacted" not in result.output


def test_writes_openjarvis_config_path(fake_home, tmp_path, monkeypatch, caplog):
    other = tmp_path / "other.toml"
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(other))
    result = _run([], f"{SENTINEL}\n{ALL_OFF}")
    assert result.exit_code == 0, result.output
    assert tomlkit.parse(other.read_text())["work"]["enabled"] is True
    assert not (fake_home / "config.toml").exists()
    assert str(other) in result.output
    _clean(result, caplog)


def test_loose_env_fixed_before_read(fake_home, monkeypatch, caplog):
    fake_home.mkdir(mode=0o700)
    env_path().write_text(f"ANTHROPIC_API_KEY={SENTINEL}\n")
    os.chmod(env_path(), 0o644)
    loads: list[int] = []
    monkeypatch.setattr(work_cmd, "load_work_env", lambda: loads.append(1))
    result = _run([], f"\n{ALL_OFF}")  # empty: keep the existing key
    assert result.exit_code == 0, result.output
    assert _mode(env_path()) == 0o600
    assert "readable by others" in result.output
    assert "keep existing" in result.output
    assert loads == []
    assert read_env(env_path())["ANTHROPIC_API_KEY"] == SENTINEL
    _clean(result, caplog)


def test_claude_key_required(fake_home, caplog):
    result = _run([], "\n\n")
    assert result.exit_code == 1
    assert "A Claude API key is needed" in result.output
    assert not env_path().exists()


def test_new_access_key_flag_rotates(fake_home, caplog):
    assert _run([], f"{SENTINEL}\n{ALL_OFF}").exit_code == 0
    old = read_env(env_path())["OPENJARVIS_API_KEY"]
    kept = _run([], f"\n{ALL_OFF}")
    assert read_env(env_path())["OPENJARVIS_API_KEY"] == old
    assert "reopen" not in kept.output
    result = _run(["--new-access-key"], f"\n{ALL_OFF}")
    assert result.exit_code == 0, result.output
    new = read_env(env_path())["OPENJARVIS_API_KEY"]
    assert new != old and len(new) == 43
    assert "jarvis work start" in result.output
    assert new not in result.output and old not in result.output
    _clean(result, caplog)


def test_trello_off_after_on_removes_server(fake_home, caplog):
    on = f"{SENTINEL}\nn\ny\n{TRELLO_KEY}\n{TRELLO_TOKEN}\nn\nn\nn\nn\nn\n"
    assert _run([], on).exit_code == 0
    path = get_config_path()
    path.write_text("# mine\n" + path.read_text())
    result = _run([], f"\n{ALL_OFF}y\n")
    assert result.exit_code == 0, result.output
    assert "tools.mcp.servers: trello entry removed" in result.output
    assert f"its keys remain in {env_path()}" in result.output
    text = path.read_text()
    assert "# mine" in text
    servers = json.loads(str(tomlkit.parse(text)["tools"]["mcp"]["servers"]))
    assert [s for s in servers if s.get("name") == "trello"] == []
    assert read_sources()["trello"] == "off"
    _clean(result, caplog)


def test_trello_off_declined_keeps_server(fake_home, caplog):
    on = f"{SENTINEL}\nn\ny\n{TRELLO_KEY}\n{TRELLO_TOKEN}\nn\nn\nn\nn\nn\n"
    assert _run([], on).exit_code == 0
    before = get_config_path().read_bytes()
    result = _run([], f"\n{ALL_OFF}n\n")
    assert "Config left unchanged" in result.output
    assert get_config_path().read_bytes() == before
    _clean(result, caplog)


def test_rerun_keeps_saved_mail_and_drive_login(fake_home, monkeypatch, caplog):
    from openjarvis.work import sources

    first = (
        f"{SENTINEL}\ny\nme@example.invalid\n\n{IMAP_PW}\nn\nn\n"
        f"y\nclient-id\n{GOOGLE_SECRET}\nn\nn\nn\n"
    )
    assert _run([], first).exit_code == 0
    seen = []

    def offline(name, choices, **kw):
        seen.append((name, kw))
        return SourceResult(name, True, "saved login found")

    monkeypatch.setattr(sources, "status", offline)
    fake = FakeTesters()
    # Empty address and client id: keep the saved logins, no secret prompts.
    result = _run([], "\ny\n\nn\nn\ny\n\nn\nn\nn\n", fake)
    assert result.exit_code == 0, result.output
    assert "App password" not in result.output
    assert "Google client secret" not in result.output
    assert seen == [("mail", {}), ("gdrive", {})]
    assert not [c for c in fake.calls if c[0] in ("imap", "gdrive")]
    assert "PASS mail: saved login found" in result.output
    assert "PASS gdrive: saved login found" in result.output
    choices = read_sources()
    assert choices["mail"] == choices["gdrive"] == "read"
    _clean(result, caplog)


def test_first_run_mail_without_address_is_off(fake_home, caplog):
    result = _run([], f"{SENTINEL}\ny\n\n" + "n\n" * 5)
    assert result.exit_code == 0, result.output
    assert "No mail address given, so mail stays off." in result.output
    assert "FAIL mail" not in result.output
    assert "unredacted" not in result.output
    assert read_sources()["mail"] == "off"
    assert "security" not in tomlkit.parse(get_config_path().read_text())
    _clean(result, caplog)


def test_unreadable_env_stops_cleanly(fake_home, caplog):
    fake_home.mkdir(mode=0o700)
    env_path().write_text(f"ANTHROPIC_API_KEY={SENTINEL}\n")
    os.chmod(env_path(), 0o000)
    try:
        result = _run([], f"{SENTINEL}\n{ALL_OFF}")
    finally:
        os.chmod(env_path(), 0o600)
    assert result.exit_code == 1
    assert f"Cannot read {env_path()}" in result.output
    assert not isinstance(result.exception, PermissionError)
    assert not get_config_path().exists()
    assert not (fake_home / "work-sources.toml").exists()
    _clean(result, caplog)


def test_invalid_sources_file_is_rewritten(fake_home, caplog):
    fake_home.mkdir(mode=0o700)
    (fake_home / "work-sources.toml").write_text('mail = "maybe"\n')
    result = _run([], f"{SENTINEL}\n{ALL_OFF}")
    assert result.exit_code == 0, result.output
    assert "work-sources.toml is not valid" in result.output
    assert read_sources()["mail"] == "off"
    _clean(result, caplog)


def test_loose_config_tightened_without_changes(fake_home, caplog):
    assert _run([], f"{SENTINEL}\n{ALL_OFF}").exit_code == 0
    os.chmod(get_config_path(), 0o644)
    result = _run([], f"\n{ALL_OFF}")
    assert result.exit_code == 0, result.output
    assert "Config already up to date" in result.output
    assert "readable by others" in result.output
    assert _mode(get_config_path()) == 0o600
    _clean(result, caplog)


def test_first_run_drive_without_client_id_is_off(fake_home, caplog):
    fake = FakeTesters()
    result = _run([], f"{SENTINEL}\nn\nn\ny\n\nn\nn\nn\n", fake)
    assert result.exit_code == 0, result.output
    assert "No Google client ID given, so Google Drive stays off." in result.output
    assert "FAIL gdrive" not in result.output
    assert read_sources()["gdrive"] == "off"
    assert not [c for c in fake.calls if c[0] == "gdrive"]
    _clean(result, caplog)


def test_decline_when_work_mode_already_on(fake_home, caplog):
    fake_home.mkdir(mode=0o700)
    get_config_path().write_text('[work]\nenabled = true\n[engine]\ndefault = "x"\n')
    result = _run([], f"{SENTINEL}\n{ALL_OFF}n\n")
    assert result.exit_code == 0, result.output
    assert "Config left unchanged." in result.output
    assert "work mode is not on" not in result.output
    _clean(result, caplog)


def test_unusable_mcp_servers_stops_before_questions(fake_home, caplog):
    fake_home.mkdir(mode=0o700)
    path = get_config_path()
    path.write_text('[tools.mcp]\nservers = "servers.json"\n')
    before = path.read_bytes()
    result = _run([], f"{SENTINEL}\n{ALL_OFF}")
    assert result.exit_code == 1
    assert "not an inline JSON list" in result.output
    assert "Claude API key" not in result.output
    assert path.read_bytes() == before
    assert not env_path().exists()
    _clean(result, caplog)


def test_symlinked_sources_file_stops(fake_home, tmp_path, caplog):
    fake_home.mkdir(mode=0o700)
    real = tmp_path / "real.toml"
    real.write_text("")
    (fake_home / "work-sources.toml").symlink_to(real)
    result = _run([], f"{SENTINEL}\n{ALL_OFF}")
    assert result.exit_code == 1
    assert "symbolic link" in result.output
    assert not env_path().exists()
    _clean(result, caplog)
