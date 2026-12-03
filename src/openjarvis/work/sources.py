"""Per-source connect and test helpers for work setup and doctor.

Every result message is a fixed string: never exception text, a secret or a
full path. ``WorkModeError`` always propagates.
"""

from __future__ import annotations

import http.client
import imaplib
import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
from collections.abc import MutableMapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Optional

import tomlkit
import tomllib

from openjarvis.connectors.oauth import run_connector_oauth
from openjarvis.core.paths import get_config_dir
from openjarvis.security.file_utils import secure_write_text
from openjarvis.work.files import (
    MAIL_SETTINGS,
    UNREDACTED,
    WORK_SETTINGS,
    _plain,
    _refuse_symlink,
    config_target,
    env_path,
    plan_config,
    read_env,
    remove_mcp_server,
    upsert_mcp_server,
    write_config,
)
from openjarvis.work.free_list import TRELLO_READ_TOOLS, TRELLO_SERVER
from openjarvis.work.policy import WorkModeError, work_mode

if TYPE_CHECKING:
    from openjarvis.connectors.store import KnowledgeStore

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
    return modes_of(read_sources())


def modes_of(choices: dict) -> dict[str, str]:
    """The mode of every source in *choices* (a missing key is ``off``)."""
    return {
        n: ("read" if choices.get(n) else "off")
        if n in LIST_SOURCES
        else choices.get(n, "off")
        for n in SOURCES
    }


def trello_off() -> bool:
    """Work mode with Trello off; a bad sources file raises (fail closed)."""
    return work_mode() and source_modes()["trello"] == "off"


def proposes(name: str) -> bool:
    """True when source *name* is ``propose`` (work mode on; a bad file raises)."""
    return source_modes()[name] == "propose"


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


def trello_mcp_entry(mode: str = "read") -> dict:
    """The ``trello`` MCP server entry: reads, plus the gated writes for propose."""
    from openjarvis.tools.work_assistant_tools import GATED_TRELLO_WRITES

    tools = sorted(TRELLO_READ_TOOLS)
    if mode == "propose":
        tools += GATED_TRELLO_WRITES
    return {
        "name": TRELLO_SERVER,
        "command": "npx",
        "args": ["-y", TRELLO_PACKAGE],
        "include_tools": tools,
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


# -- switching a mode (S4-R4, S4-R5, S4-R11) -------------------------------------

KNOWLEDGE_TOOL = "knowledge_search"
CLAUDE_MEM = "claude-mem-observer-sessions"  # observer logs, indexed before Task 4
RESTART = (
    "Restart the server (uv run jarvis work start) to apply tool changes; "
    "a running server keeps its current tools until then."
)
NOT_CLEARED = (
    "Deleted text is fully cleared from disk at the next "
    "`uv run jarvis work start` (start purges before serving)."
)
NOT_REMOVED = (
    "Indexed content of off sources is removed at the next "
    "`uv run jarvis work start` (start purges before serving)."
)
_NOT_SCRUBBED = "deleted, but the index is in use: not yet cleared from disk"
DRIFT = "config does not match work sources; run: uv run jarvis work start (or setup)"
UPLOAD_SOURCE = "upload"  # pasted and uploaded files (server/upload_router.py)
TOOLS_OVERRIDE = "[tools] enabled overrides [agent] tools; remove it or edit it by hand"


def agent_tools(modes: dict[str, str], existing: str) -> str:
    """``[agent] tools`` for *modes*; names in *existing* no source owns stay."""
    from openjarvis.tools.work_assistant_tools import (
        GATED_TRELLO_WRITES,
        MAIL_DRAFT_TOOL,
    )

    def on(name: str) -> bool:
        return modes.get(name, "off") != "off"

    names = str(WORK_SETTINGS["agent"]["tools"]).split(",")
    if any(on(n) for n in INDEX_SOURCES):
        names.append(KNOWLEDGE_TOOL)
    if on("trello"):
        names += sorted(TRELLO_READ_TOOLS)
    if modes.get("trello") == "propose":
        names += GATED_TRELLO_WRITES
    if modes.get("mail") == "propose":
        names.append(MAIL_DRAFT_TOOL)
    owned = {KNOWLEDGE_TOOL, MAIL_DRAFT_TOOL, *TRELLO_READ_TOOLS, *GATED_TRELLO_WRITES}
    extras = [n.strip() for n in existing.split(",")]
    names += [n for n in extras if n and n not in owned]
    return ",".join(dict.fromkeys(names))


def mode_settings(
    modes: dict[str, str], existing_tools: str
) -> dict[str, dict[str, object]]:
    """Settings for *modes*; the mail settings only when mail is on."""
    settings: dict[str, dict[str, object]] = {
        "agent": {"tools": agent_tools(modes, existing_tools)}
    }
    if modes.get("mail", "off") != "off":
        settings.update(MAIL_SETTINGS)
    return settings


def current_tools(doc: Any) -> str:
    """``[agent] tools`` of a parsed config, as one comma-separated string."""
    agent = doc.get("agent")
    value = _plain(agent.get("tools")) if isinstance(agent, MutableMapping) else None
    if isinstance(value, list):
        return ",".join(str(v) for v in value)
    return value if isinstance(value, str) else ""


def apply_trello(doc: Any, mode: str) -> bool:
    """Add, update or remove the ``trello`` MCP entry; True if *doc* changed."""
    if mode == "off":
        return remove_mcp_server(doc, TRELLO_SERVER)
    return upsert_mcp_server(doc, trello_mcp_entry(mode))


def _purge_pending() -> Path:
    return get_config_dir() / "work-purge-pending"


def tools_enabled_set(doc: Any) -> bool:
    """``[tools] enabled`` is set, so it overrides ``[agent] tools``."""
    tools = doc.get("tools")
    return isinstance(tools, MutableMapping) and bool(_plain(tools.get("enabled")))


def purge_off_sources(
    *, store: KnowledgeStore | None = None, state_db: str = ""
) -> int:
    """Remove indexed content of every off source; returns the chunks removed.

    Resets the checkpoints of the source's connectors, then deletes its chunks
    with ``secure_delete`` on, merges the FTS index and truncates the WAL, so
    the text is not left in free pages, old FTS segments or the WAL. Also drops
    claude-mem observer rows. Idempotent; a no-op with work mode off. The
    default DBs are the ones sync writes; a missing one is not created.
    """
    if not work_mode():
        return 0
    from openjarvis.connectors import sync_engine
    from openjarvis.core import config as core_config

    modes = source_modes()
    off = [s for s in INDEX_SOURCES if modes[s] == "off"]
    state = (
        Path(state_db)
        if state_db
        else sync_engine.DEFAULT_CONFIG_DIR / ("sync_state.db")
    )
    if off and state.exists():
        # Checkpoints only: the engine never touches its pipeline here.
        with sync_engine.SyncEngine(None, state_db=str(state)) as engine:  # type: ignore[arg-type]
            for name in off:
                for connector_id in CONNECTORS[name]:
                    engine.reset_checkpoint(connector_id)
    own = store is None
    if own:
        from openjarvis.connectors.store import KnowledgeStore

        path = core_config.DEFAULT_CONFIG_DIR / "knowledge.db"
        if not path.exists():
            return 0
        store = KnowledgeStore(db_path=path)
    try:
        conn = store._conn  # ponytail: the store has no secure-delete API
        conn.execute("PRAGMA secure_delete=ON")  # before the deletes, to scrub
        removed = store.delete_by_sources(n for s in off for n in INDEX_SOURCES[s])
        cur = conn.execute(
            "DELETE FROM knowledge_chunks WHERE source = 'claude_sessions' "
            "AND title LIKE ?",
            (f"%{CLAUDE_MEM}%",),
        )
        conn.commit()
        removed += cur.rowcount
        if removed:
            conn.execute("INSERT INTO knowledge_fts(knowledge_fts) VALUES('optimize')")
            conn.commit()
        pending = _purge_pending()
        if removed or pending.exists():
            # secure_delete misses stale copies left by earlier page splits:
            # VACUUM rewrites every page, the checkpoint moves them into the
            # file and empties the WAL. A reader (a running server) blocks
            # that; remember it so the next purge (start) finishes the job.
            try:
                conn.execute("VACUUM")
                busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
                if busy:
                    raise sqlite3.OperationalError("database is locked")
            except sqlite3.OperationalError as exc:
                secure_write_text(pending, "", mode=0o600)
                raise sqlite3.OperationalError(_NOT_SCRUBBED) from exc
            pending.unlink(missing_ok=True)
        else:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        if own:
            store.close()
    return removed


def locked_purge_line(exc: sqlite3.OperationalError) -> str:
    """What to print when a purge met a lock (a running server); else re-raise."""
    if str(exc) == _NOT_SCRUBBED:
        return NOT_CLEARED
    if "locked" in str(exc) or "busy" in str(exc):
        return NOT_REMOVED
    raise exc


def _plan_tools(modes: dict[str, str]) -> tuple[Path, Any, list, bool]:
    """The config with ``[agent] tools`` and the Trello entry set for *modes*."""
    target = config_target()
    doc, _ = plan_config(target, {})
    tools = {"agent": {"tools": agent_tools(modes, current_tools(doc))}}
    doc, changes = plan_config(target, tools)
    return target, doc, changes, apply_trello(doc, modes["trello"])


def config_drift() -> bool:
    """Work mode: the tool config does not match the sources file (C1)."""
    if not work_mode():
        return False
    _, _, changes, trello_changed = _plan_tools(source_modes())
    return bool(changes or trello_changed)


def reconcile_config() -> list[str]:
    """Make the tool config match the sources file; the lines to print."""
    if not work_mode():
        return []
    target, doc, changes, trello_changed = _plan_tools(source_modes())
    if not (changes or trello_changed):
        return []
    backup = write_config(target, doc)
    line = f"Tool config updated to match work sources: {target}"
    return [line + (f" (backup: {backup})" if backup else "")]


def searchable(results: list) -> list:
    """Work mode: only results from on sources and uploads (I2)."""
    if not work_mode():
        return results
    modes = source_modes()
    allowed = {UPLOAD_SOURCE}
    for name, ids in INDEX_SOURCES.items():
        if modes[name] != "off":
            allowed.update(ids)
    # ponytail: filtered after top_k, so fewer results can come back; pass the
    # allowed sources into the store query if that matters.
    return [r for r in results if (r.source or r.metadata.get("source", "")) in allowed]


def set_mode(name: str, mode: str, *, purge=purge_off_sources) -> list[str]:
    """Switch source *name* to *mode*; returns the lines to print (S4-R11).

    Everything is checked before anything is written. The config is backed up
    and rewritten only when it changes; the purge runs every time.
    """
    import click

    if not work_mode():
        raise click.ClickException("Work mode is off; run uv run jarvis work setup")
    if name not in SOURCES:
        raise click.ClickException(f"Unknown source: {name}")
    if mode not in MODES:
        raise click.ClickException(f"Mode must be one of: {', '.join(MODES)}")
    if name in LIST_SOURCES and mode != "off":
        raise click.ClickException(
            f"{name} is a list of paths; set paths with uv run jarvis work setup"
        )
    if mode == "propose" and name not in PROPOSE_SOURCES:
        raise click.ClickException(f"{name} can only be off or read")
    prev = read_sources()
    choices = {**prev, name: [] if name in LIST_SOURCES else mode}
    old, new = modes_of(prev), modes_of(choices)

    target = config_target()
    doc, _ = plan_config(target, {})
    if tools_enabled_set(doc):
        raise click.ClickException(TOOLS_OVERRIDE)
    doc, changes = plan_config(target, mode_settings(new, current_tools(doc)))
    trello_changed = apply_trello(doc, new["trello"])

    lines: list[str] = []
    if changes or trello_changed:
        lines.append(RESTART)
    if old[name] != new[name]:
        lines.append(f"{name}: {old[name]} -> {new[name]}")
    if choices != prev:  # the sources file is the source of truth: first
        write_sources(choices)
    if changes or trello_changed:
        backup = write_config(target, doc)
        lines.append(f"Config written: {target}")
        if backup:
            lines.append(f"Backup: {backup}")
        for c in changes:
            lines.append(f"  {c.key}: {json.dumps(c.old)} -> {json.dumps(c.new)}")
        if trello_changed:
            what = "removed" if new["trello"] == "off" else f"({new['trello']})"
            lines.append(f"  tools.mcp.servers: trello entry {what}")
    if old["mail"] == "off" and new["mail"] != "off":
        lines.append(UNREDACTED)
    try:
        removed = purge()
    except sqlite3.OperationalError as exc:
        lines.append(locked_purge_line(exc))
        return lines
    if removed:
        lines.append(f"Removed {removed} indexed items of sources that are off.")
    return lines


# -- health (S4-R10) -------------------------------------------------------------

FIXED_REASONS = frozenset(
    {"login failed", "timeout", "network error", "sync error", "not connected", "off"}
)


@dataclass(frozen=True)
class SourceHealth:
    name: str
    mode: str
    state: Literal["off", "ok", "failed", "not set up"]
    detail: str  # a fixed reason or a stage 2 status message; never error text
    checked_at: str | None


def health_path() -> Path:
    return get_config_dir() / "work-source-health.json"


def status_reason(text: str) -> str:
    """Fixed reason for a connector's saved error text (never the text itself)."""
    low = text.lower()
    if re.search(r"auth|login|password|credential|401|403|unauthor", low):
        return "login failed"
    return "timeout" if re.search(r"time", low) else "sync error"


def safe_reason(exc: BaseException) -> str:
    """Fixed reason for *exc*: only our own fixed ``RuntimeError`` texts pass."""
    if isinstance(exc, RuntimeError):
        return str(exc) if str(exc) in FIXED_REASONS else "sync error"
    from openjarvis.recipes.work_status import _reason  # lazy: it imports us

    return _reason(exc)


def _valid_record(rec: Any) -> bool:
    if not isinstance(rec, dict) or not isinstance(rec.get("ok"), bool):
        return False
    at = rec.get("at")
    if at is None:
        return True
    try:
        datetime.fromisoformat(at)
    except (TypeError, ValueError):
        return False
    return True


def _read_health() -> dict[str, dict] | None:
    """Recorded results; ``None`` when the file is damaged (fail closed)."""
    path = health_path()
    _refuse_symlink(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    data = {k: v for k, v in data.items() if k in SOURCES}
    return data if all(_valid_record(v) for v in data.values()) else None


def record_result(name: str, ok: bool, reason: str = "") -> None:
    """Save the last ``run_status`` result of *name* (0600, written whole).

    A damaged file is replaced with every other source marked failed, so no
    earlier failure turns into ``ok``.
    """
    data = _read_health()
    if data is None:
        failed = {"ok": False, "reason": "sync error", "at": None}
        data = {n: dict(failed) for n in SOURCES}
    data[name] = {
        "ok": ok,
        "reason": "" if ok else (reason if reason in FIXED_REASONS else "sync error"),
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    path = health_path()
    _refuse_symlink(path)
    secure_write_text(path, json.dumps(data, indent=2), mode=0o600)


def _checkpoint_errors() -> dict[str, str] | None:
    """Connector id -> saved sync error text; ``None`` if the DB cannot be read."""
    from openjarvis.connectors import sync_engine

    db = sync_engine.DEFAULT_CONFIG_DIR / "sync_state.db"
    if not db.exists():
        return {}
    try:
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True)) as conn:
            rows = conn.execute(
                "SELECT connector_id, error FROM sync_state "
                "WHERE error IS NOT NULL AND error != ''"
            ).fetchall()
    except sqlite3.Error:
        return None
    return dict(rows)


def source_health(config: Any = None, *, live: bool = False) -> list[SourceHealth]:
    """Health of every source, in ``SOURCES`` order; ``[]`` with work mode off.

    ``failed`` if a connector's saved sync error or the last recorded result
    failed. A bad sources file raises ``WorkModeError``. ``live`` also runs the
    stage 2 live test of a source that is set up.
    """
    if not work_mode(config):
        return []
    choices = read_sources()
    modes = modes_of(choices)
    errors = _checkpoint_errors()
    recorded = _read_health()
    out = []
    for name in SOURCES:
        mode = modes[name]
        if mode == "off":
            out.append(SourceHealth(name, mode, "off", "off", None))
            continue
        if recorded is None:  # damaged record file: never reads as ok
            out.append(SourceHealth(name, mode, "failed", "sync error", None))
            continue
        rec = recorded.get(name, {})
        at = rec.get("at")
        offline = status(name, choices)
        if not offline.ok:
            out.append(SourceHealth(name, mode, "not set up", offline.message, at))
            continue
        ids = CONNECTORS.get(name, ())
        if errors is None and ids:
            reason = "sync error"
        else:
            saved = [(errors or {}).get(c) for c in ids]
            reason = next((status_reason(str(e)) for e in saved if e), "")
        if not reason and rec and rec.get("ok") is not True:
            r = rec.get("reason")
            reason = r if r in FIXED_REASONS else "sync error"
        if reason:
            out.append(SourceHealth(name, mode, "failed", reason, at))
            continue
        if live and not (result := status(name, choices, live=True)).ok:
            out.append(SourceHealth(name, mode, "failed", result.message, at))
            continue
        out.append(SourceHealth(name, mode, "ok", offline.message, at))
    return out


__all__ = [
    "FIXED_REASONS",
    "SourceHealth",
    "health_path",
    "record_result",
    "safe_reason",
    "source_health",
    "status_reason",
    "CONNECTORS",
    "DRIFT",
    "NOT_CLEARED",
    "NOT_REMOVED",
    "config_drift",
    "locked_purge_line",
    "reconcile_config",
    "searchable",
    "RESTART",
    "TOOLS_OVERRIDE",
    "agent_tools",
    "apply_trello",
    "current_tools",
    "mode_settings",
    "modes_of",
    "proposes",
    "trello_off",
    "purge_off_sources",
    "set_mode",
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
    "tools_enabled_set",
    "sync_allowed",
    "trello_mcp_entry",
    "write_sources",
]
