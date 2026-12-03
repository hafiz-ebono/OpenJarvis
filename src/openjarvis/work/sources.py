"""Per-source connect and test helpers for work setup and doctor.

Every result message is a fixed string: never exception text, a secret or a
full path. ``WorkModeError`` always propagates.
"""

from __future__ import annotations

import http.client
import imaplib
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import tomlkit
import tomllib

from openjarvis.connectors.oauth import run_connector_oauth
from openjarvis.core.paths import get_config_dir
from openjarvis.security.file_utils import secure_write_text
from openjarvis.work.files import _refuse_symlink, env_path, read_env
from openjarvis.work.free_list import TRELLO_READ_TOOLS, TRELLO_SERVER
from openjarvis.work.policy import WorkModeError, work_mode

SOURCES = ("mail", "trello", "gdrive", "folders", "repos", "claude_sessions")
_MODE_SOURCES = ("mail", "trello", "gdrive", "claude_sessions")
MODES = ("off", "read", "propose")
PROPOSE_SOURCES = frozenset({"mail", "trello"})
LIST_SOURCES = frozenset({"folders", "repos"})
# Upstream connector ids that belong to each source (S4-R6); others are untouched.
CONNECTORS: dict[str, tuple[str, ...]] = {
    "mail": ("imap", "gmail", "gmail_imap", "outlook"),
    "gdrive": ("gdrive",),
    "claude_sessions": ("claude_sessions",),
}
# ``source`` names their documents carry in the knowledge index.
INDEX_SOURCES: dict[str, tuple[str, ...]] = {
    "mail": ("imap", "gmail", "outlook"),
    "gdrive": ("gdrive",),
    "claude_sessions": ("claude_sessions",),
}

DEFAULT_HOST = "imap.zoho.in"
TRELLO_ME_URL = "https://api.trello.com/1/members/me?fields=username"
TRELLO_PACKAGE = "@delorenj/mcp-server-trello@1.8.1"
TRELLO_ENV = ("TRELLO_API_KEY", "TRELLO_TOKEN")


@dataclass(frozen=True)
class SourceResult:
    name: str
    ok: bool
    message: str  # never contains a secret


# -- choices file (S-R4) ------------------------------------------------------


def sources_path() -> Path:
    return get_config_dir() / "work-sources.toml"


def _validate(choices: dict) -> dict:
    for key, value in choices.items():
        if key in _MODE_SOURCES:
            if value not in MODES:
                raise ValueError(f"{key} must be one of {', '.join(MODES)}")
            if value == "propose" and key not in PROPOSE_SOURCES:
                raise ValueError(f"{key} cannot be propose")
        elif key in LIST_SOURCES:
            if not isinstance(value, list) or not all(
                isinstance(p, str) for p in value
            ):
                raise ValueError(f"{key} must be a list of folder paths")
        else:
            raise ValueError(f"Unknown source: {key}")
    return choices


def read_sources() -> dict:
    """The saved choices; ``{}`` when none. A bad file raises (never reads as off)."""
    path = sources_path()
    _refuse_symlink(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        return _validate(tomllib.loads(text))  # TOMLDecodeError is a ValueError
    except ValueError:
        # Fail closed: a bad choices file never reads as "all sources off".
        raise WorkModeError(
            "work-sources.toml is not valid. Run: uv run jarvis work setup"
        ) from None


def write_sources(choices: dict) -> None:
    """Rewrite the whole choices file, owner-only."""
    path = sources_path()
    _refuse_symlink(path)
    secure_write_text(path, tomlkit.dumps(_validate(dict(choices))), mode=0o600)


class SourceOffError(RuntimeError):
    """A sync of a source that is off in work mode."""


def source_modes(config: Any = None) -> dict[str, str]:
    """Mode of every source. Work mode off: all ``read`` (S4-R2).

    Work mode on: a missing file or key is ``off``; folders and repos are
    ``read`` when their list is non-empty (S4-R3); a bad file raises.
    """
    if not work_mode(config):
        return dict.fromkeys(SOURCES, "read")
    choices = read_sources()
    return {
        n: ("read" if choices.get(n) else "off")
        if n in LIST_SOURCES
        else choices.get(n, "off")
        for n in SOURCES
    }


def _source_of(connector_id: str) -> Optional[str]:
    return next((s for s, ids in CONNECTORS.items() if connector_id in ids), None)


def source_enabled(connector_id: str) -> bool:
    """Work mode off: True. On: only a mapped connector whose source is on.

    ``work_mode`` raises ``WorkModeError`` on an unreadable setting.
    """
    if not work_mode():
        return True
    name = _source_of(connector_id)
    return name is not None and source_modes()[name] != "off"


def sync_allowed(connector_id: str) -> None:
    """Refuse a sync that is not a chosen work source, before any checkpoint write."""
    if source_enabled(connector_id):
        return
    name = _source_of(connector_id)
    if name is None:
        raise SourceOffError(f"{connector_id} is not a work source")
    raise SourceOffError(
        f"{name} is off in work mode (uv run jarvis work sources {name} read)"
    )


# -- mail ---------------------------------------------------------------------


def _imap_failure(exc: BaseException, host: str) -> str:
    if isinstance(exc, imaplib.IMAP4.error):
        return (
            "IMAP login failed: check the app password and that IMAP access is "
            "enabled for this account."
        )
    if isinstance(exc, ValueError):
        return "Invalid email, password or IMAP host (private hosts refused)."
    if isinstance(exc, OSError):
        return f"Could not reach {host} (network error)."
    return "IMAP connection failed."


def connect_imap(
    email: str, app_password: str, host: str = DEFAULT_HOST, connector: Any = None
) -> tuple[bool, str]:
    """Return (ok, message). The message never contains the password."""
    if connector is None:
        from openjarvis.connectors.imap import IMAPConnector  # lazy: tests patch it

        connector = IMAPConnector()
    try:
        connector.connect_with_credentials(email, app_password, imap_host=host)
    except WorkModeError:
        raise
    except Exception as exc:  # noqa: BLE001 - never echo exception text
        return False, _imap_failure(exc, host)
    path: Optional[str] = getattr(connector, "_credentials_path", None)
    if path and os.path.exists(path):
        os.chmod(path, 0o600)  # save_tokens already writes 0600; keep it so
    return True, f"IMAP connected for {email} via {host}; credentials saved (0600)."


def _mail_status(live: bool) -> SourceResult:
    from openjarvis.connectors.imap import IMAPConnector

    conn = IMAPConnector(
        credentials_path=str(get_config_dir() / "connectors" / "imap.json")
    )
    host = "the mail server"
    try:
        if not conn.is_connected():
            return SourceResult("mail", False, "Mail is not connected; run setup.")
        if not live:
            return SourceResult("mail", True, "Mail credentials saved.")
        em, pw, host, port, security, _ = conn._resolve_connection()
        conn._close_imap(conn._open_authenticated_imap(em, pw, host, port, security))
    except (imaplib.IMAP4.error, ValueError, OSError) as exc:
        return SourceResult("mail", False, _imap_failure(exc, host))
    return SourceResult("mail", True, f"Mail login works via {host}.")


# -- Trello (S-R7) --------------------------------------------------------------


def check_trello(api_key: str, token: str, opener=None) -> SourceResult:
    """One read-only GET; the key and token go in a header, never the URL."""
    if not all(
        s and s.isascii() and s.isprintable() and '"' not in s for s in (api_key, token)
    ):
        return SourceResult("trello", False, "The Trello key or token looks wrong.")
    opener = opener or urllib.request.urlopen
    req = urllib.request.Request(
        TRELLO_ME_URL,
        headers={
            "Authorization": (
                f'OAuth oauth_consumer_key="{api_key}", oauth_token="{token}"'
            )
        },
    )
    try:
        with opener(req, timeout=10) as resp:
            code = resp.status
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        return SourceResult("trello", False, "Could not reach Trello (network error).")
    if code in (401, 403):
        return SourceResult("trello", False, "Trello rejected the key or token")
    if code != 200:
        return SourceResult("trello", False, f"Trello answered HTTP {code}.")
    return SourceResult("trello", True, "Trello key and token work.")


def trello_mcp_entry() -> dict:
    """The read-only ``trello`` MCP server entry for ``[tools.mcp] servers``."""
    return {
        "name": TRELLO_SERVER,
        "command": "npx",
        "args": ["-y", TRELLO_PACKAGE],
        "include_tools": sorted(TRELLO_READ_TOOLS),
    }


def _trello_status(live: bool) -> SourceResult:
    path = env_path()
    _refuse_symlink(path)
    try:
        saved = read_env(path)
    except FileNotFoundError:
        saved = {}
    # The shell wins over the env file, as when the env file is loaded.
    values = [os.environ.get(n) or saved.get(n, "") for n in TRELLO_ENV]
    if not all(values):
        return SourceResult(
            "trello", False, "TRELLO_API_KEY or TRELLO_TOKEN is missing; run setup."
        )
    if live:
        return check_trello(*values)
    return SourceResult("trello", True, "Trello key and token saved.")


# -- Google Drive ---------------------------------------------------------------


def _gdrive_connector():
    from openjarvis.connectors.gdrive import GDriveConnector

    return GDriveConnector(str(get_config_dir() / "connectors" / "gdrive.json"))


def connect_gdrive(
    client_id: str, client_secret: str, oauth=run_connector_oauth, connector=None
) -> SourceResult:
    try:
        oauth("gdrive", client_id, client_secret)
    except WorkModeError:
        raise
    except Exception:  # noqa: BLE001 - third-party OAuth errors vary; never echoed
        return SourceResult("gdrive", False, "Google Drive sign-in failed.")
    if not (connector or _gdrive_connector()).is_connected():
        return SourceResult("gdrive", False, "Google Drive sign-in saved no token.")
    return SourceResult("gdrive", True, "Google Drive connected.")


# -- folders, repos, Claude sessions ---------------------------------------------


def check_paths(paths: list[str], *, git: bool) -> SourceResult:
    """Each path exists, is a readable folder (and a git repo when *git*)."""
    name = "repos" if git else "folders"
    bad = 0
    for raw in paths:
        try:
            p = Path(raw).expanduser()  # RuntimeError for ~unknownuser
            usable = p.is_dir() and os.access(p, os.R_OK | os.X_OK)
            if usable and git:
                usable = (p / ".git").exists()
        except (OSError, RuntimeError, ValueError):
            usable = False
        bad += not usable
    if bad:
        kind = (
            "missing, unreadable or not a git repo" if git else "missing or unreadable"
        )
        return SourceResult(name, False, f"{bad} of {len(paths)} {name}: {kind}.")
    return SourceResult(name, True, f"{len(paths)} {name} readable.")


def check_claude_sessions(connector=None) -> SourceResult:
    if connector is None:
        from openjarvis.connectors.claude_sessions import ClaudeSessionsConnector

        connector = ClaudeSessionsConnector()
    if connector.is_connected():
        return SourceResult("claude_sessions", True, "Claude Code sessions found.")
    return SourceResult(
        "claude_sessions", False, "No Claude Code sessions folder found."
    )


# -- status -------------------------------------------------------------------------


def status(name: str, choices: dict, *, live: bool = False) -> SourceResult:
    """Offline: are the credentials or folders there? ``live``: run the test."""
    if name not in SOURCES:
        raise ValueError(f"Unknown source: {name}")
    if name in LIST_SOURCES:
        paths = choices.get(name) or []
        if not paths:
            return SourceResult(name, True, "Off.")
        return check_paths(paths, git=name == "repos")
    if choices.get(name, "off") == "off":
        return SourceResult(name, True, "Off.")
    if name == "mail":
        return _mail_status(live)
    if name == "trello":
        return _trello_status(live)
    if name == "gdrive":
        if _gdrive_connector().is_connected():
            return SourceResult("gdrive", True, "Google Drive connected.")
        return SourceResult(
            "gdrive", False, "Google Drive is not connected; run setup."
        )
    return check_claude_sessions()


__all__ = [
    "CONNECTORS",
    "DEFAULT_HOST",
    "INDEX_SOURCES",
    "LIST_SOURCES",
    "MODES",
    "PROPOSE_SOURCES",
    "SOURCES",
    "SourceOffError",
    "SourceResult",
    "check_claude_sessions",
    "check_paths",
    "check_trello",
    "connect_gdrive",
    "connect_imap",
    "read_sources",
    "source_enabled",
    "source_modes",
    "sources_path",
    "status",
    "sync_allowed",
    "trello_mcp_entry",
    "write_sources",
]
