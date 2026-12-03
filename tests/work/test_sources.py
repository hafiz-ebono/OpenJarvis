"""Per-source connect and test helpers: fakes only, no network, no secrets out."""

import http.client
import imaplib
import json
import os
import stat
import urllib.error

import pytest

from openjarvis.tools.work_assistant_tools import TRELLO_WRITE_TOOLS
from openjarvis.work import sources
from openjarvis.work.free_list import TRELLO_READ_TOOLS
from openjarvis.work.policy import WorkModeError

KEY = "trello-KEY-SENTINEL"
TOKEN = "trello-TOKEN-SENTINEL"


def test_connect_imap_reraises_work_mode_error():
    class Conn:
        def connect_with_credentials(self, *a, **kw):
            raise WorkModeError("work mode is unreadable")

    with pytest.raises(WorkModeError):
        sources.connect_imap("me@example.invalid", "pw", connector=Conn())


class _Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_trello_secrets_in_header_not_url():
    seen = []

    def ok_opener(req, timeout):
        seen.append((req, timeout))
        return _Resp(200)

    result = sources.check_trello(KEY, TOKEN, opener=ok_opener)
    assert result.ok and result.name == "trello"
    req, timeout = seen[0]
    assert req.full_url == sources.TRELLO_ME_URL
    assert req.full_url.startswith("https://")
    assert TOKEN not in req.full_url and KEY not in req.full_url
    assert TOKEN in req.headers["Authorization"]
    assert KEY in req.headers["Authorization"]
    assert timeout == 10
    assert TOKEN not in result.message

    def denied(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)

    result = sources.check_trello(KEY, TOKEN, opener=denied)
    assert not result.ok
    assert result.message == "Trello rejected the key or token"
    assert TOKEN not in result.message and KEY not in result.message


def test_trello_network_error_and_bad_token():
    def down(req, timeout):
        raise urllib.error.URLError(f"dns {TOKEN}")

    result = sources.check_trello(KEY, TOKEN, opener=down)
    assert not result.ok and TOKEN not in result.message

    def never(req, timeout):
        raise AssertionError("must not send a header-injecting token")

    result = sources.check_trello(KEY, TOKEN + '"\r\nX: y', opener=never)
    assert not result.ok and TOKEN not in result.message


def test_trello_entry_is_read_only():
    entry = sources.trello_mcp_entry()
    assert entry["name"] == "trello"
    assert set(entry["include_tools"]) == TRELLO_READ_TOOLS
    assert not set(entry["include_tools"]) & TRELLO_WRITE_TOOLS
    assert not any(t in str(entry) for t in TRELLO_WRITE_TOOLS)


def test_gdrive_oauth_error_is_a_failed_result(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))

    def boom(connector_id, client_id, client_secret):
        raise RuntimeError("boom secret")

    result = sources.connect_gdrive("cid", "csecret", oauth=boom)
    assert not result.ok
    assert "secret" not in result.message

    def bad_mode(*a):
        raise WorkModeError("unreadable")

    with pytest.raises(WorkModeError):
        sources.connect_gdrive("cid", "csecret", oauth=bad_mode)


def test_gdrive_success_reports_connected(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    calls = []

    class Conn:
        def is_connected(self):
            return True

    def fake_oauth(connector_id, client_id, client_secret):
        calls.append(connector_id)
        return {}

    result = sources.connect_gdrive(
        "cid", "csecret", oauth=fake_oauth, connector=Conn()
    )
    assert result.ok and calls == ["gdrive"]


def test_paths_checked(tmp_path):
    missing = tmp_path / "missing-folder"
    plain = tmp_path / "plain-folder"
    plain.mkdir()
    repo = tmp_path / "a-repo"
    (repo / ".git").mkdir(parents=True)
    result = sources.check_paths([str(missing), str(plain), str(repo)], git=True)
    assert not result.ok
    assert "2" in result.message
    assert str(tmp_path) not in result.message
    assert "missing-folder" not in result.message
    assert "plain-folder" not in result.message
    assert sources.check_paths([str(plain), str(repo)], git=False).ok
    assert sources.check_paths([str(repo)], git=True).ok


def test_sources_file_0600_and_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    assert sources.read_sources() == {}
    choices = {
        "mail": "read",
        "trello": "off",
        "gdrive": "off",
        "claude_sessions": "read",
        "folders": [str(tmp_path / "notes")],
        "repos": [],
    }
    sources.write_sources(choices)
    path = sources.sources_path()
    assert path == tmp_path / "work-sources.toml"
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert sources.read_sources() == choices
    with pytest.raises(ValueError):
        sources.write_sources({"mail": "write"})
    with pytest.raises(ValueError):
        sources.write_sources({"unknown": "read"})


@pytest.mark.parametrize(
    "text",
    ["mail = [unclosed\n", 'mail = "write"\n', 'repos = "not-a-list"\n', "x = 1\n"],
)
def test_unreadable_sources_file_is_not_off(tmp_path, monkeypatch, text):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    sources.sources_path().write_text(text)
    with pytest.raises(WorkModeError) as err:
        sources.read_sources()
    assert str(tmp_path) not in str(err.value) and "write" not in str(err.value)


def _imap_file(tmp_path, **extra):
    (tmp_path / "connectors").mkdir(exist_ok=True)
    creds = {
        "email": "me@example.invalid",
        "password": PW,
        "imap_host": "imap.example.invalid",
        "validated": True,
        **extra,
    }
    (tmp_path / "connectors" / "imap.json").write_text(json.dumps(creds))


PW = "imap-PASSWORD-SENTINEL"


def test_corrupt_mail_credentials_are_a_failed_result(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    _imap_file(tmp_path, imap_port="nope", imap_security="tls")
    for live in (False, True):
        result = sources.status("mail", {"mail": "read"}, live=live)
        assert not result.ok and PW not in result.message


def test_live_mail_status(tmp_path, monkeypatch):
    from openjarvis.connectors.imap import IMAPConnector

    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    _imap_file(tmp_path)
    seen = []

    def ok_open(self, email, password, host, port, security):
        seen.append(password)
        return None

    monkeypatch.setattr(IMAPConnector, "_open_authenticated_imap", ok_open)
    result = sources.status("mail", {"mail": "read"}, live=True)
    assert result.ok and seen == [PW] and PW not in result.message

    def denied(self, *a):
        raise imaplib.IMAP4.error("AUTHENTICATIONFAILED " + PW)

    monkeypatch.setattr(IMAPConnector, "_open_authenticated_imap", denied)
    result = sources.status("mail", {"mail": "read"}, live=True)
    assert not result.ok and "login failed" in result.message
    assert PW not in result.message


def test_odd_paths_are_counted_not_raised(tmp_path):
    locked = tmp_path / "locked"
    (locked / "inner").mkdir(parents=True)
    locked.chmod(0)
    try:
        result = sources.check_paths(
            ["~no-such-user-xyz/notes", str(locked / "inner"), "bad\0path"], git=True
        )
    finally:
        locked.chmod(0o700)
    assert not result.ok and result.message.startswith("3 of 3")


def test_gdrive_offline_status(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    assert not sources.status("gdrive", {"gdrive": "read"}).ok
    (tmp_path / "connectors").mkdir()
    (tmp_path / "connectors" / "gdrive.json").write_text('{"access_token": "x"}')
    assert sources.status("gdrive", {"gdrive": "read"}).ok


def test_claude_sessions_uses_the_connector():
    class Conn:
        def __init__(self, ok):
            self.ok = ok

        def is_connected(self):
            return self.ok

    assert sources.check_claude_sessions(Conn(True)).ok
    assert not sources.check_claude_sessions(Conn(False)).ok


def test_trello_odd_input_and_http_errors():
    def never(req, timeout):
        raise AssertionError("must not send")

    for key in ("k\u00e9y", "", "k\ty"):
        assert not sources.check_trello(key, TOKEN, opener=never).ok

    def broken(req, timeout):
        raise http.client.RemoteDisconnected("gone " + TOKEN)

    result = sources.check_trello(KEY, TOKEN, opener=broken)
    assert not result.ok and TOKEN not in result.message


def test_status_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    monkeypatch.delenv("TRELLO_API_KEY", raising=False)
    monkeypatch.delenv("TRELLO_TOKEN", raising=False)
    assert sources.status("mail", {"mail": "off"}).ok
    assert not sources.status("mail", {"mail": "read"}).ok
    assert not sources.status("trello", {"trello": "read"}).ok
    (tmp_path / "env").write_text(f"TRELLO_API_KEY={KEY}\nTRELLO_TOKEN={TOKEN}\n")
    result = sources.status("trello", {"trello": "read"})
    assert result.ok and TOKEN not in result.message
    assert sources.status("repos", {"repos": [str(tmp_path)]}).ok is False
    with pytest.raises(ValueError):
        sources.status("nope", {})
