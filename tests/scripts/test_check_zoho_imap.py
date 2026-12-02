"""Tests for the Zoho IMAP spike script."""

import imaplib
import importlib.util
from pathlib import Path

_PATH = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "work_assistant"
    / "check_zoho_imap.py"
)
PASSWORD = "s3cret-app-pw"


def _load():
    spec = importlib.util.spec_from_file_location("check_zoho_imap", _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeIMAP:
    fail_login = False
    fail_connect = False

    def __init__(self, host, port, timeout=None):
        if self.fail_connect:
            raise OSError("connection refused")
        self.host, self.port, self.timeout = host, port, timeout

    def login(self, user, pw):
        if self.fail_login:
            raise imaplib.IMAP4.error(f"AUTHENTICATIONFAILED {pw}")
        return "OK", [b"ok"]

    def select(self, mailbox, readonly=False):
        assert mailbox == "INBOX" and readonly
        return "OK", [b"42"]

    def logout(self):
        return "BYE", []


def _patch(monkeypatch, **attrs):
    mod = _load()
    fake = type("Fake", (_FakeIMAP,), attrs)
    monkeypatch.setattr(mod.imaplib, "IMAP4_SSL", fake)
    return mod


def test_ok_on_login_and_inbox_select(monkeypatch):
    mod = _patch(monkeypatch)
    ok, msg = mod.check_zoho_imap("a@b.in", PASSWORD)
    assert ok is True
    assert "42" in msg
    assert PASSWORD not in msg


def test_auth_failure_returns_admin_hint(monkeypatch):
    mod = _patch(monkeypatch, fail_login=True)
    ok, msg = mod.check_zoho_imap("a@b.in", PASSWORD)
    assert ok is False
    assert "IMAP" in msg and "admin" in msg


def test_never_logs_password(monkeypatch):
    for attrs in ({}, {"fail_login": True}, {"fail_connect": True}):
        mod = _patch(monkeypatch, **attrs)
        _, msg = mod.check_zoho_imap("a@b.in", PASSWORD)
        assert PASSWORD not in msg
