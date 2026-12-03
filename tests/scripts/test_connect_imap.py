"""connect_imap.py: stores validated IMAP credentials 0600, never prints them."""

import imaplib
import importlib.util
import json
import os
from pathlib import Path

import pytest

from openjarvis.connectors.imap import IMAPConnector

_PATH = (
    Path(__file__).resolve().parents[2]
    / "scripts" / "work_assistant" / "connect_imap.py"
)  # fmt: skip
PASSWORD = "s3cret-app-pw"
ME = "me@company.in"


def _load():
    spec = importlib.util.spec_from_file_location("connect_imap", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _connector(tmp_path, monkeypatch, exc=None):
    conn = IMAPConnector(credentials_path=str(tmp_path / "connectors" / "imap.json"))
    seen = {}

    def fake_open(email, password, host, port, security):
        seen.update(host=host, port=port, security=security)
        if exc is not None:
            raise exc
        return None  # _close_imap(None) is a no-op

    monkeypatch.setattr(conn, "_open_authenticated_imap", fake_open)
    return conn, seen


def test_success_stores_0600_credentials_and_hides_password(tmp_path, monkeypatch):
    conn, seen = _connector(tmp_path, monkeypatch)
    ok, msg = _load().connect_imap(ME, PASSWORD, connector=conn)
    assert ok, msg
    assert PASSWORD not in msg
    assert seen["host"] == "imap.zoho.in"
    path = tmp_path / "connectors" / "imap.json"
    assert os.stat(path).st_mode & 0o777 == 0o600
    stored = json.loads(path.read_text())
    assert stored["email"] == ME and stored["imap_host"] == "imap.zoho.in"
    assert stored["validated"] is True
    assert conn.is_connected()


@pytest.mark.parametrize(
    "exc, word",
    [
        (imaplib.IMAP4.error("AUTHENTICATIONFAILED " + PASSWORD), "login failed"),
        (OSError("dns " + PASSWORD), "network error"),
        (ValueError("bad " + PASSWORD), "Invalid"),
        (RuntimeError("weird " + PASSWORD), "failed"),
    ],
)
def test_failures_use_fixed_reasons(tmp_path, monkeypatch, exc, word):
    conn, _ = _connector(tmp_path, monkeypatch, exc=exc)
    ok, msg = _load().connect_imap(ME, PASSWORD, connector=conn)
    assert not ok
    assert word in msg and PASSWORD not in msg
    assert not (tmp_path / "connectors" / "imap.json").exists()


def test_main_prompts_with_getpass(tmp_path, monkeypatch, capsys):
    import runpy
    import sys

    calls = {}

    class FakeConn:
        _credentials_path = str(tmp_path / "none.json")

        def connect_with_credentials(self, email, pw, imap_host=""):
            calls.update(email=email, pw=pw, host=imap_host)

    monkeypatch.setattr("openjarvis.connectors.imap.IMAPConnector", FakeConn)
    monkeypatch.setattr("getpass.getpass", lambda prompt="": PASSWORD)
    monkeypatch.setattr(sys, "argv", ["connect_imap.py", ME])
    with pytest.raises(SystemExit) as ex:
        runpy.run_path(str(_PATH), run_name="__main__")
    assert ex.value.code == 0
    assert calls == {"email": ME, "pw": PASSWORD, "host": "imap.zoho.in"}
    assert PASSWORD not in capsys.readouterr().out
