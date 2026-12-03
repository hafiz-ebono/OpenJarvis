"""Spike: verify Zoho IMAP access with an app password (read-only)."""

import imaplib


def check_zoho_imap(
    email: str, app_password: str, host: str = "imap.zoho.in", port: int = 993
) -> tuple[bool, str]:
    """Return (ok, message). Never includes the password in the message."""
    try:
        conn = imaplib.IMAP4_SSL(host, port, timeout=15)
    except OSError as exc:
        return False, f"Cannot connect to {host}:{port}: {type(exc).__name__}"
    try:
        conn.login(email, app_password)
        _, data = conn.select("INBOX", readonly=True)
        count = data[0].decode() if data and data[0] else "?"
        return True, f"IMAP OK for {email}: INBOX has {count} messages"
    except imaplib.IMAP4.error:
        return False, (
            "IMAP login failed. Check the app password, and ask your Zoho "
            "admin to enable IMAP access for this account."
        )
    except OSError as exc:
        return False, f"IMAP connection error: {type(exc).__name__}"
    finally:
        try:
            conn.logout()
        except Exception:  # ponytail: best-effort close
            pass


if __name__ == "__main__":
    import getpass
    import sys

    ok, message = check_zoho_imap(sys.argv[1], getpass.getpass("App password: "))
    print(message)
    sys.exit(0 if ok else 1)
