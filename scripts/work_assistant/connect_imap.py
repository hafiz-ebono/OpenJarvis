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

import imaplib
import os
from typing import Any, Optional

DEFAULT_HOST = "imap.zoho.in"


def connect_imap(
    email: str, app_password: str, host: str = DEFAULT_HOST, connector: Any = None
) -> tuple[bool, str]:
    """Return (ok, message). The message never contains the password."""
    if connector is None:
        from openjarvis.connectors.imap import IMAPConnector

        connector = IMAPConnector()
    try:
        connector.connect_with_credentials(email, app_password, imap_host=host)
    except imaplib.IMAP4.error:
        return False, (
            "IMAP login failed: check the app password and that IMAP access is "
            "enabled for this account."
        )
    except ValueError:
        return False, "Invalid email, password or IMAP host (private hosts refused)."
    except OSError:
        return False, f"Could not reach {host} (network error)."
    except Exception:  # noqa: BLE001 - never echo exception text
        return False, "IMAP connection failed."
    path: Optional[str] = getattr(connector, "_credentials_path", None)
    if path and os.path.exists(path):
        os.chmod(path, 0o600)  # save_tokens already writes 0600; keep it so
    return True, f"IMAP connected for {email} via {host}; credentials saved (0600)."


if __name__ == "__main__":
    import getpass
    import sys

    if len(sys.argv) not in (2, 3):
        sys.exit("usage: connect_imap.py EMAIL [IMAP_HOST]")
    host = sys.argv[2] if len(sys.argv) == 3 else DEFAULT_HOST
    ok, message = connect_imap(sys.argv[1], getpass.getpass("App password: "), host)
    print(message)
    sys.exit(0 if ok else 1)
