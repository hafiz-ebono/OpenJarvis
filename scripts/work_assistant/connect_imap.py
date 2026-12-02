"""Store IMAP credentials for the work assistant (mail status + save_mail_draft).

``jarvis connect imap`` cannot do this (the IMAP connector is registered as an
OAuth connector, so the CLI looks for an OAuth provider). This validates LOGIN +
INBOX with ``IMAPConnector.connect_with_credentials`` and stores the account in
``<OPENJARVIS_HOME>/connectors/imap.json`` with mode 0600.

    python scripts/work_assistant/connect_imap.py you@company.in [imap-host]

The password is read with getpass and never printed. Failure reasons are fixed
strings, never exception text.
"""

from __future__ import annotations

from openjarvis.work.sources import DEFAULT_HOST, connect_imap  # noqa: F401

if __name__ == "__main__":
    import getpass
    import sys

    if len(sys.argv) not in (2, 3):
        sys.exit("usage: connect_imap.py EMAIL [IMAP_HOST]")
    host = sys.argv[2] if len(sys.argv) == 3 else DEFAULT_HOST
    ok, message = connect_imap(sys.argv[1], getpass.getpass("App password: "), host)
    print(message)
    sys.exit(0 if ok else 1)
