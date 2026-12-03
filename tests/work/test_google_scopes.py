"""Work mode: Google sign-in asks only for read-only access (S4-R7)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from openjarvis.connectors.oauth import GOOGLE_ALL_SCOPES
from openjarvis.work.policy import WorkModeError
from tests.connectors.test_connectors_router_oauth import (  # noqa: F401
    _CLIENT_PAIR,
    client,
    hermetic_connectors,
)

G = "https://www.googleapis.com/auth/"
READ_ONLY = [
    "openid",
    "email",
    "profile",
    G + "drive.readonly",
    G + "calendar.readonly",
    G + "contacts.readonly",
    G + "gmail.readonly",
    G + "tasks.readonly",
]


def _scopes(url: str) -> list[str]:
    return parse_qs(urlsplit(url).query)["scope"][0].split()


def _assert_read_only(url: str) -> None:
    scopes = _scopes(url)
    assert G + "gmail.modify" not in scopes
    assert G + "calendar" not in scopes
    assert G + "drive.readonly" in scopes
    from openjarvis.work.policy import google_scope_is_read_only

    assert all(google_scope_is_read_only(s) for s in scopes)


def test_mapping(work_on):
    from openjarvis.work.policy import consent_scopes

    assert consent_scopes("google", GOOGLE_ALL_SCOPES) == READ_ONLY
    extra = ["https://mail.google.com/", G + "drive", G + "drive.readonly"]
    assert consent_scopes("google", extra) == [G + "drive.readonly"]
    assert consent_scopes("strava", ["activity:read_all"]) == ["activity:read_all"]


def test_read_only_check():
    from openjarvis.work.policy import google_scope_is_read_only as ok

    assert ok(G + "userinfo.email") and ok(G + "drive.readonly") and ok("openid")
    assert not ok(G + "gmail.modify") and not ok("https://mail.google.com/")
    assert not ok("https://example.com/auth/drive.readonly")


def test_work_off_scopes_unchanged(work_off):
    from openjarvis.work.policy import consent_scopes

    assert consent_scopes("google", GOOGLE_ALL_SCOPES) == GOOGLE_ALL_SCOPES


def test_connector_oauth_is_read_only(work_on, tmp_path, monkeypatch):
    import openjarvis.connectors.oauth as oauth

    monkeypatch.setattr(oauth, "_CONNECTORS_DIR", tmp_path)
    urls: list[str] = []
    monkeypatch.setattr(oauth, "open_browser", urls.append)

    def stop(**_kw):
        raise RuntimeError("stop")

    monkeypatch.setattr(oauth, "_wait_for_callback_code", stop)
    with pytest.raises(RuntimeError, match="stop"):
        oauth.run_connector_oauth("gdrive", "id.apps.googleusercontent.com", "s")
    _assert_read_only(urls[0])


def test_router_oauth_start_is_read_only(work_on, client):  # noqa: F811
    client.post("/v1/connectors/gdrive/connect", json={"code": _CLIENT_PAIR})
    resp = client.get("/v1/connectors/gdrive/oauth/start", follow_redirects=False)
    assert resp.status_code in (302, 307), resp.text
    _assert_read_only(resp.headers["location"])


def test_router_oauth_start_work_off_unchanged(work_off, client):  # noqa: F811
    client.post("/v1/connectors/gdrive/connect", json={"code": _CLIENT_PAIR})
    resp = client.get("/v1/connectors/gdrive/oauth/start", follow_redirects=False)
    assert _scopes(resp.headers["location"]) == GOOGLE_ALL_SCOPES


def test_auth_url_is_read_only(work_on, tmp_path):
    from openjarvis.connectors.gdrive import GDriveConnector
    from openjarvis.connectors.oauth import save_tokens

    creds = str(tmp_path / "gdrive.json")
    save_tokens(creds, {"client_id": "test-id.apps.googleusercontent.com"})
    _assert_read_only(GDriveConnector(credentials_path=creds).auth_url())


def test_gmail_channel_refused_in_work_mode(work_on, tmp_path, monkeypatch):
    from openjarvis.channels.gmail import GmailChannel

    # Any Google import would fail: the refusal must come before it.
    monkeypatch.setitem(sys.modules, "google.oauth2.credentials", None)
    with pytest.raises(WorkModeError, match="change your mail"):
        GmailChannel(str(tmp_path / "credentials.json")).connect()


def test_gmail_channel_work_off_passes_guard(work_off, tmp_path, monkeypatch, caplog):
    from openjarvis.channels._stubs import ChannelStatus
    from openjarvis.channels.gmail import GmailChannel

    monkeypatch.setitem(sys.modules, "google.oauth2.credentials", None)
    channel = GmailChannel(str(tmp_path / "credentials.json"))
    channel.connect()
    assert channel.status() == ChannelStatus.ERROR
    assert "Google API libraries not installed" in caplog.text


_GRANTED = {"access_token": "a", "scope": f"openid {G}drive.readonly"}


def test_granted_scope_saved(work_on, tmp_path, monkeypatch):
    import openjarvis.connectors.oauth as oauth

    monkeypatch.setattr(oauth, "_CONNECTORS_DIR", tmp_path)
    monkeypatch.setattr(oauth, "open_browser", lambda url: None)
    monkeypatch.setattr(oauth, "_wait_for_callback_code", lambda **_kw: "code")
    monkeypatch.setattr(oauth, "_exchange_token", lambda *a, **kw: dict(_GRANTED))
    oauth.run_connector_oauth("gdrive", "id.apps.googleusercontent.com", "s")
    files = list(tmp_path.glob("*.json"))
    assert files
    for path in files:
        assert json.loads(path.read_text())["scope"] == _GRANTED["scope"]


def test_granted_scope_saved_by_router(
    work_on,
    client,  # noqa: F811
    hermetic_connectors: Path,  # noqa: F811
):
    import openjarvis.connectors.oauth as oauth

    client.post("/v1/connectors/gdrive/connect", json={"code": _CLIENT_PAIR})
    with patch.object(oauth, "_exchange_token", return_value=dict(_GRANTED)):
        resp = client.get("/v1/connectors/gdrive/oauth/callback?code=c")
    assert resp.status_code == 200, resp.text
    files = list(hermetic_connectors.glob("*.json"))
    assert files
    for path in files:
        assert json.loads(path.read_text())["scope"] == _GRANTED["scope"]
