"""save_mail_draft: IMAP APPEND of a \\Draft message, with a fake IMAP client."""

from __future__ import annotations

import email
import imaplib
import inspect
from email import policy

import pytest

from openjarvis.connectors.imap import IMAPConnector
from openjarvis.tools import mail_draft
from openjarvis.tools.mail_draft import SaveMailDraftTool

PASSWORD = "s3cret-app-pw"
ME = "me@company.in"


class FakeIMAP:
    def __init__(self, listing=None, append_status="OK"):
        self.listing = (
            [b'(\\HasNoChildren) "/" "Drafts"'] if listing is None else listing
        )
        self.append_status = append_status
        self.appended: list[tuple] = []
        self.logged_in = None
        self.logged_out = False
        self.login_status = "OK"
        self.shut = False
        self.logout_raises = False

    def login(self, user, pw):
        self.logged_in = (user, pw)
        if self.login_status != "OK":
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED " + pw)
        return "OK", [b"ok"]

    def shutdown(self):
        self.shut = True

    def list(self, *a):
        return "OK", self.listing

    def append(self, mailbox, flags, date_time, message):
        if self.append_status == "RAISE":
            raise OSError("boom " + PASSWORD)
        self.appended.append((mailbox, flags, date_time, message))
        return self.append_status, [b"done"]

    def logout(self):
        if self.logout_raises:
            raise OSError("gone")
        self.logged_out = True
        return "BYE", [b""]


def make_tool(monkeypatch, tmp_path, fake=None, creds=True):
    fake = fake or FakeIMAP()
    conn = IMAPConnector(
        ME if creds else "",
        PASSWORD if creds else "",
        str(tmp_path / "imap.json"),
        imap_host="imap.zoho.in",
    )
    monkeypatch.setattr(conn, "_make_imap_client", lambda *a: fake)
    return SaveMailDraftTool(connector=conn), fake


def run(tool, **kw):
    p = {"to": "a@example.com", "subject": "Hi", "body": "Hello"}
    p.update(kw)
    return tool.execute(**p)


def test_appends_to_drafts_with_draft_flag(monkeypatch, tmp_path):
    tool, fake = make_tool(monkeypatch, tmp_path)
    res = run(tool)
    assert res.success, res.content
    ((mailbox, flags, date_time, _),) = fake.appended
    assert mailbox == '"Drafts"'
    assert flags == "(\\Draft)"
    assert date_time is not None
    assert fake.logged_in == (ME, PASSWORD)
    assert fake.logged_out


def test_no_send_method_exists():
    src = inspect.getsource(mail_draft)
    for word in ("smtplib", "sendmail", "send_message", "SMTP"):
        assert word not in src
    assert not hasattr(SaveMailDraftTool, "send")


def test_missing_credentials_returns_clear_error(monkeypatch, tmp_path):
    tool, fake = make_tool(monkeypatch, tmp_path, creds=False)
    res = run(tool)
    assert not res.success
    assert "scripts/work_assistant/connect_imap.py" in res.content
    assert "jarvis connect imap" not in res.content  # that command cannot do IMAP
    assert fake.appended == []


@pytest.mark.parametrize(
    "kw",
    [
        {"subject": "Hi\r\nBcc: evil@x.com"},
        {"subject": "Hi\nX: y"},
        {"to": "a@example.com\r\nBcc: evil@x.com"},
        {"to": "a@example.com\nbcc: e@x.com"},
        {"subject": "bad\x00"},
        *[
            {k: f"x{c}Bcc: e@x.com" if k == "subject" else "a@example.com"}
            for c in ("\u2028", "\u2029", "\u0085", "\x0b", "\x0c", "\x80", "\x9f")
            for k in ("subject",)
        ],
        *[
            {"to": f"a@example.com{c}Bcc: e@x.com"}
            for c in ("\u2028", "\u2029", "\u0085", "\x0b", "\x0c", "\x9f")
        ],
    ],
)
def test_rejects_crlf_in_subject_and_to(monkeypatch, tmp_path, kw):
    tool, fake = make_tool(monkeypatch, tmp_path)
    res = run(tool, **kw)
    assert not res.success
    assert fake.appended == []


@pytest.mark.parametrize(
    "to", ["", "   ", "nobody", "a@", "@b.com", "a b@c.com", ",,", "a@b.com, junk"]
)
def test_rejects_bad_address(monkeypatch, tmp_path, to):
    tool, fake = make_tool(monkeypatch, tmp_path)
    assert not run(tool, to=to).success
    assert fake.appended == []


def test_rejects_limits(monkeypatch, tmp_path):
    tool, fake = make_tool(monkeypatch, tmp_path)
    many = ",".join(f"u{i}@example.com" for i in range(21))
    assert not run(tool, to=many).success
    assert not run(tool, subject="s" * 999).success
    assert not run(tool, body="b" * 200_001).success
    assert fake.appended == []


def test_message_is_well_formed(monkeypatch, tmp_path):
    tool, fake = make_tool(monkeypatch, tmp_path)
    body = "Line1\nBcc: evil@x.com\n\nLine3"
    res = run(tool, to="A <a@example.com>, b@example.com", body=body)
    assert res.success, res.content
    msg = email.message_from_bytes(fake.appended[0][3], policy=policy.default)
    assert msg["From"] == ME
    assert [a.addr_spec for a in msg["To"].addresses] == [
        "a@example.com",
        "b@example.com",
    ]
    assert msg["Subject"] == "Hi"
    assert msg["Date"] and msg["Message-ID"]
    assert msg["Bcc"] is None
    assert msg.get_content().replace("\r\n", "\n").strip() == body


def test_drafts_folder_found_by_special_use(monkeypatch, tmp_path):
    fake = FakeIMAP(
        listing=[
            b'(\\HasNoChildren) "/" "Drafts"',
            b'(\\HasNoChildren \\Drafts) "/" "My Drafts"',
        ]
    )
    tool, fake = make_tool(monkeypatch, tmp_path, fake)
    assert run(tool).success
    assert fake.appended[0][0] == '"My Drafts"'


def test_append_failure_reported(monkeypatch, tmp_path):
    for status in ("NO", "RAISE"):
        tool, _ = make_tool(monkeypatch, tmp_path, FakeIMAP(append_status=status))
        res = run(tool)
        assert not res.success
        assert PASSWORD not in res.content
        assert _.logged_out


def test_credentials_not_in_results(monkeypatch, tmp_path):
    tool, _ = make_tool(monkeypatch, tmp_path)
    res = run(tool)
    assert PASSWORD not in res.content and PASSWORD not in str(res.metadata)


def test_body_control_chars_rejected_tab_cr_lf_ok(monkeypatch, tmp_path):
    tool, fake = make_tool(monkeypatch, tmp_path)
    for bad in ("a\x00b", "a\x07b", "a\x7fb"):
        assert not run(tool, body=bad).success
    assert fake.appended == []
    assert run(tool, body="a\tb\r\nc\n").success


def test_message_id_uses_account_domain(monkeypatch, tmp_path):
    tool, fake = make_tool(monkeypatch, tmp_path)
    assert run(tool).success
    msg = email.message_from_bytes(fake.appended[0][3], policy=policy.default)
    assert msg["Message-ID"].strip("<>").endswith("@company.in")


def test_to_length_capped(monkeypatch, tmp_path):
    tool, fake = make_tool(monkeypatch, tmp_path)
    to = "a@example.com," + " " * 2000 + "b@example.com"
    assert not run(tool, to=to).success
    assert fake.appended == []


@pytest.mark.parametrize("extra", ["from", "folder", "cc", "bcc"])
def test_unknown_params_rejected(monkeypatch, tmp_path, extra):
    tool, fake = make_tool(monkeypatch, tmp_path)
    res = run(tool, **{extra: "x@evil.com"})
    assert not res.success and extra in res.content
    assert fake.appended == []


def test_login_rejected_fails_cleanly_and_logs_out(monkeypatch, tmp_path):
    fake = FakeIMAP()
    fake.login_status = "NO"
    tool, fake = make_tool(monkeypatch, tmp_path, fake)
    res = run(tool)
    assert not res.success and PASSWORD not in res.content
    assert fake.appended == [] and fake.logged_out


def test_logout_failure_falls_back_to_shutdown(monkeypatch, tmp_path):
    fake = FakeIMAP()
    fake.logout_raises = True
    tool, fake = make_tool(monkeypatch, tmp_path, fake)
    assert run(tool).success
    assert fake.shut


def test_execute_never_raises(monkeypatch, tmp_path):
    tool, fake = make_tool(monkeypatch, tmp_path)
    for s in ("a\u2028b", "x" * 5, "\ud800"):
        assert isinstance(run(tool, subject=s).success, bool)


def test_literal_is_crlf_normalised(monkeypatch, tmp_path):
    tool, fake = make_tool(monkeypatch, tmp_path)
    assert run(tool, body="l1\nl2\rl3\r\nl4").success
    raw = fake.appended[0][3]
    assert imaplib.MapCRLF.sub(imaplib.CRLF, raw) == raw
    assert b"\n" not in raw.replace(b"\r\n", b"")
    assert b"\r" not in raw.replace(b"\r\n", b"")


ARGS = {"to": "a@example.com", "subject": "Hi", "body": "Hello"}


def test_raw_tool_requires_confirmation_so_executor_refuses(monkeypatch, tmp_path):
    """Any entry point handing a model the raw tool (non-interactive) is refused."""
    import json

    from openjarvis.core.types import ToolCall
    from openjarvis.tools._stubs import ToolExecutor

    tool, fake = make_tool(monkeypatch, tmp_path)
    assert tool.spec.requires_confirmation is True
    res = ToolExecutor([tool], interactive=False).execute(
        ToolCall(id="1", name="save_mail_draft", arguments=json.dumps(ARGS))
    )
    assert not res.success
    assert "requires confirmation" in res.content
    assert fake.appended == [] and fake.logged_in is None


def test_gated_path_still_saves_after_typed_approval(monkeypatch, tmp_path):
    from openjarvis.tools import proposals  # resolve at call time (reloads)
    from openjarvis.tools.approval_store import ApprovalStore

    tool, fake = make_tool(monkeypatch, tmp_path)
    store = ApprovalStore(str(tmp_path / "a.db"))
    try:
        propose = proposals.ProposeTool(tool, store)
        assert propose.spec.requires_confirmation is False
        aid = propose.execute(**ARGS).metadata["action_id"]
        assert fake.appended == []
        proposals.approve_by_reply(f"yes {aid}", store)
        (res,) = proposals.run_approved(store, {"save_mail_draft": tool})
        assert res.success, res.content
        assert len(fake.appended) == 1
    finally:
        store.close()
