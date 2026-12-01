"""Save an approved mail draft to the IMAP Drafts folder (never sends).

Write tool: the model reaches it only through ``ProposeTool`` (approval gate).
It builds one RFC 822 message and APPENDs it with the ``\\Draft`` flag using the
stored IMAP account (``~/.openjarvis/connectors/imap.json``) and the connector's
DNS-pinned, public-address-only client.
"""

from __future__ import annotations

import imaplib
import re
import time
from email.message import EmailMessage
from email.utils import formataddr, formatdate, getaddresses, make_msgid
from typing import Any, Optional

from openjarvis.connectors.imap import IMAPConnector
from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.tools._stubs import BaseTool, ToolSpec

MAX_SUBJECT = 998
MAX_BODY = 200_000
MAX_RECIPIENTS = 20

MAX_TO = 2000

# Header values: every C0/C1 control and Unicode line separator (CR, LF, NEL,
# VT, FF, U+2028/2029 ...) is rejected. Body: controls other than TAB/CR/LF.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_BODY_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_PARAMS = {"to", "subject", "body"}
_PART = r"[^@\s<>,;:\"()\[\]\\]+"
_ADDR = re.compile(rf"^{_PART}@{_PART}\.{_PART}$")
_LIST_LINE = re.compile(
    rb'^\((?P<flags>[^)]*)\)\s+(?:"(?:[^"\\]|\\.)*"|NIL)\s+(?P<name>.+)$'
)
_CONNECT = "python scripts/work_assistant/connect_imap.py <email> imap.zoho.in"
_NO_CREDS = f"IMAP credentials not configured; run `{_CONNECT}`"


def _fail(msg: str) -> ToolResult:
    return ToolResult(tool_name="save_mail_draft", content=msg, success=False)


def _parse_recipients(to: str) -> list[tuple[str, str]]:
    pairs = getaddresses([to])
    if not pairs or len(pairs) > MAX_RECIPIENTS:
        raise ValueError(f"'to' needs 1 to {MAX_RECIPIENTS} addresses")
    for _, addr in pairs:
        if not _ADDR.match(addr):
            raise ValueError("'to' contains an invalid address")
    return pairs


def _quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _drafts_mailbox(imap: Any) -> str:
    """Mailbox with the \\Drafts special-use flag, else "Drafts" (quoted)."""
    typ, lines = imap.list()
    for line in (lines or []) if typ == "OK" else []:
        if not isinstance(line, bytes):
            continue
        m = _LIST_LINE.match(line.strip())
        if m and b"\\drafts" in m["flags"].lower().split():
            name = m["name"].strip()
            if name.startswith(b'"') and name.endswith(b'"'):
                name = name[1:-1].replace(b'\\"', b'"').replace(b"\\\\", b"\\")
            return _quote(name.decode("ascii", errors="replace"))
    return _quote("Drafts")


@ToolRegistry.register("save_mail_draft")
class SaveMailDraftTool(BaseTool):
    tool_id = "save_mail_draft"

    def __init__(self, connector: Optional[IMAPConnector] = None) -> None:
        self._connector = connector or IMAPConnector()

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="save_mail_draft",
            description=(
                "Save an email as a DRAFT in the mail account's Drafts folder. "
                "It cannot send mail; the user reviews and sends it themselves."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "Recipient address(es)"},
                    "subject": {"type": "string"},
                    "body": {"type": "string", "description": "Plain-text body"},
                },
                "required": ["to", "subject", "body"],
            },
            category="mail",
            # Raw use (``--tools``, server tool picker, MCP server) needs an
            # interactive confirm; ``jarvis work`` reaches it via ProposeTool,
            # whose own spec and ``run_approved`` (inner.execute) bypass this.
            requires_confirmation=True,
        )

    def execute(self, **params: Any) -> ToolResult:
        try:
            return self._save(params)
        except Exception as exc:  # noqa: BLE001 - never raise into the agent
            return _fail(f"Could not save draft ({type(exc).__name__})")

    def _save(self, params: dict[str, Any]) -> ToolResult:
        extra = sorted(set(params) - _PARAMS)
        if extra:
            return _fail(f"Unexpected parameter(s): {', '.join(map(str, extra))}")
        to, subject, body = (params.get(k) for k in ("to", "subject", "body"))
        if not all(isinstance(v, str) for v in (to, subject, body)):
            return _fail("to, subject and body must all be strings")
        if _CONTROL.search(to) or _CONTROL.search(subject):
            return _fail("'to' and 'subject' must not contain control characters")
        if not subject.strip() or len(subject) > MAX_SUBJECT:
            return _fail(f"subject must be 1 to {MAX_SUBJECT} characters")
        if len(body) > MAX_BODY:
            return _fail(f"body is longer than {MAX_BODY} characters")
        if len(to) > MAX_TO:
            return _fail(f"'to' is longer than {MAX_TO} characters")
        if _BODY_CONTROL.search(body):
            return _fail("body must not contain control characters")
        try:
            recipients = _parse_recipients(to)
        except ValueError as exc:
            return _fail(str(exc))

        try:
            account, password, host, port, security, _ = (
                self._connector._resolve_connection()
            )
        except ValueError as exc:
            return _fail(f"IMAP settings invalid: {exc}")
        if not (account and password and host):
            return _fail(_NO_CREDS)

        msg = EmailMessage()
        msg["From"] = account
        msg["To"] = ", ".join(formataddr(p) for p in recipients)
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain=account.rpartition("@")[2] or None)
        msg.set_content(body)

        imap = None
        try:
            imap = self._connector._make_imap_client(host, port, security)
            status, _ = imap.login(account, password)
            if status != "OK":
                return _fail(f"IMAP login rejected; re-run `{_CONNECT}`")
            mailbox = _drafts_mailbox(imap)
            status, data = imap.append(
                mailbox,
                "(\\Draft)",
                imaplib.Time2Internaldate(time.time()),
                # imaplib sizes the literal after CRLF-normalising; do it here so
                # the bytes we build are exactly the bytes sent.
                imaplib.MapCRLF.sub(imaplib.CRLF, msg.as_bytes()),
            )
            if status != "OK":
                return _fail(f"Server refused the draft (APPEND {status})")
        except (imaplib.IMAP4.error, OSError, ValueError) as exc:
            # Never echo exception text: it could carry connection details.
            return _fail(f"Could not save draft ({type(exc).__name__})")
        finally:
            if imap is not None:
                try:
                    imap.logout()
                except Exception:  # noqa: BLE001
                    try:
                        imap.shutdown()  # close the socket if LOGOUT failed
                    except Exception:  # noqa: BLE001
                        pass
        return ToolResult(
            tool_name="save_mail_draft",
            content=f"Draft saved to {mailbox} for {msg['To']}; not sent.",
        )
