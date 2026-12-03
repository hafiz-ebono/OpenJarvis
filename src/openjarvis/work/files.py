"""Owner-only writers for the work env file and config.toml (used by setup)."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
import time
from collections.abc import MutableMapping
from dataclasses import dataclass
from pathlib import Path

import click
import tomlkit

from openjarvis.core.paths import get_config_dir, get_config_path
from openjarvis.security.file_utils import secure_write_text
from openjarvis.work.policy import WorkModeError, _read_section

_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

WORK_SETTINGS: dict[str, dict[str, object]] = {
    "work": {"enabled": True},
    "engine": {"default": "cloud"},
    "intelligence": {"default_model": "claude-sonnet-5-5"},
    "agent": {
        "tools": "git_status,git_diff,git_log,retrieval,"
        "work_task_list,work_task_add,work_task_update,"
        "memory_store,memory_search,memory_retrieve"
    },
    "speech": {"backend": "faster-whisper"},
    "server": {"host": "127.0.0.1"},
    "memory": {"enabled": True},
    "updates": {"auto_update": False},  # no PyPI version check
    "analytics": {"enabled": False},
}
# Merged only when the mail source is on: drafts need real recipient addresses.
MAIL_SETTINGS: dict[str, dict[str, object]] = {"security": {"pii_scanner": False}}
UNREDACTED = "Mail on: work content including addresses goes to Anthropic unredacted"


@dataclass(frozen=True)
class ConfigChange:
    key: str  # dotted, e.g. "work.enabled"
    old: object
    new: object


def env_path() -> Path:
    return get_config_dir() / "env"


def _parse_line(line: str) -> tuple[str, str] | None:
    """``(key, value)`` for a ``KEY=VALUE`` line, as ``load_work_env`` reads it."""
    line = line.strip()
    if line.startswith("export "):
        line = line[len("export ") :]
    key, sep, value = line.partition("=")
    key, value = key.strip(), value.strip()
    if line.startswith("#") or not sep or not _ENV_KEY.fullmatch(key):
        return None
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return key, value


def read_env(path: Path) -> dict[str, str]:
    """The pairs in *path*; the first of a repeated name wins, as when loading."""
    pairs: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        parsed = _parse_line(line)
        if parsed:
            pairs.setdefault(*parsed)
    return pairs


def _refuse_symlink(path: Path) -> None:
    if path.is_symlink():
        raise WorkModeError(
            f"{path} is a symbolic link, so it was left unchanged. "
            "Point OPENJARVIS_HOME at the real folder instead."
        )


def secure_existing(path: Path) -> bool:
    """Make an existing *path* owner-only; True when it had to be fixed."""
    _refuse_symlink(path)
    try:
        mode = stat.S_IMODE(os.lstat(path).st_mode)
    except FileNotFoundError:
        return False
    if not mode & 0o077:
        return False
    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        raise WorkModeError(f"cannot make {path} owner-only: {exc}") from exc
    click.echo(
        f"warning: {path} was readable by others and is now owner-only; "
        "consider rotating the keys in it.",
        err=True,
    )
    return True


def _format_value(value: str) -> str:
    # The reader splits with str.splitlines(), which knows more than \n.
    if value.splitlines() not in ([], [value]):
        raise click.ClickException("A value for the env file cannot span lines.")
    looks_quoted = len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'"
    # The reader strips spaces and one pair of matching quotes: quote those.
    quote = value != value.strip() or " " in value or "#" in value or looks_quoted
    return f"'{value}'" if quote else value


def write_env(updates: dict[str, str], path: Path | None = None) -> list[str]:
    """Merge *updates* into the env file; returns the changed names, never values."""
    path = path or env_path()
    for key in updates:
        if not _ENV_KEY.fullmatch(key):
            raise click.ClickException(f"Invalid env name: {key}")
    secure_existing(path)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    changed: list[str] = []
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        parsed = _parse_line(line)
        if not parsed or parsed[0] not in updates:
            out.append(line)
            continue
        key, old = parsed
        if key in seen:  # drop repeats so exactly one line remains
            if key not in changed:
                changed.append(key)
            continue
        seen.add(key)
        if old == updates[key]:
            out.append(line)
            continue
        prefix = "export " if line.strip().startswith("export ") else ""
        out.append(f"{prefix}{key}={_format_value(updates[key])}")
        changed.append(key)
    for key, value in updates.items():
        if key not in seen:
            out.append(f"{key}={_format_value(value)}")
            changed.append(key)
    if changed:
        secure_write_text(path, "\n".join(out) + "\n", mode=0o600)
    return changed


def config_target() -> Path:
    """The file setup writes: ``OPENJARVIS_CONFIG`` (unresolved) or the default."""
    env = os.environ.get("OPENJARVIS_CONFIG")
    return Path(env).expanduser() if env else get_config_path()


def _plain(value: object) -> object:
    return value.unwrap() if hasattr(value, "unwrap") else value


def plan_config(
    path: Path, settings: dict[str, dict[str, object]]
) -> tuple[tomlkit.TOMLDocument, list[ConfigChange]]:
    """*path* with *settings* merged in, and what changed. Writes nothing."""
    _refuse_symlink(path)
    if path.exists():
        _read_section(path)  # bad TOML or [work]: WorkModeError, not caught
        try:
            doc = tomlkit.parse(path.read_text(encoding="utf-8"))
        except tomlkit.exceptions.TOMLKitError as exc:
            raise click.ClickException(f"Cannot read {path}: {exc}") from exc
    else:
        doc = tomlkit.document()
    changes: list[ConfigChange] = []
    for table, values in settings.items():
        if table not in doc:
            doc[table] = tomlkit.table()
        section = doc[table]
        if not isinstance(section, MutableMapping):
            raise click.ClickException(f"[{table}] in {path} is not a table.")
        for key, new in values.items():
            old = _plain(section.get(key))
            if old != new or type(old) is not type(new):
                section[key] = new
                changes.append(ConfigChange(f"{table}.{key}", old, new))
    return doc, changes


def write_config(path: Path, doc: tomlkit.TOMLDocument) -> Path | None:
    """Atomically replace *path* (0600); returns the backup, None for a new file."""
    _refuse_symlink(path)
    backup = None
    if path.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.name}.bak-{stamp}")
        n = 1
        while True:  # O_EXCL: never overwrite an earlier backup
            try:
                fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                break
            except FileExistsError:
                backup = path.with_name(f"{path.name}.bak-{stamp}-{n}")
                n += 1
        with os.fdopen(fd, "wb") as out, open(path, "rb") as src:
            shutil.copyfileobj(src, out)
    _replace_owner_only(path, tomlkit.dumps(doc))
    return backup


def _replace_owner_only(path: Path, text: str) -> None:
    """Atomic 0600 write that leaves an existing parent folder's mode alone.

    ``secure_write_text`` chmods the parent to 0700, which is wrong when
    ``OPENJARVIS_CONFIG`` points into, say, the home folder.
    """
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def upsert_mcp_server(doc: tomlkit.TOMLDocument, entry: dict) -> bool:
    """Add or replace the ``[tools.mcp]`` server named ``entry["name"]``."""
    if "tools" not in doc:
        doc["tools"] = tomlkit.table(is_super_table=True)
    if not isinstance(doc["tools"], MutableMapping):
        raise click.ClickException("[tools] in the config is not a table.")
    if "mcp" not in doc["tools"]:
        doc["tools"]["mcp"] = tomlkit.table()
    mcp = doc["tools"]["mcp"]
    if not isinstance(mcp, MutableMapping):
        raise click.ClickException("[tools.mcp] in the config is not a table.")
    servers = _mcp_servers(mcp)
    new, placed = [], False
    for server in servers:
        if isinstance(server, dict) and server.get("name") == entry["name"]:
            if not placed:  # replace in place; drop any repeats
                new.append(entry)
                placed = True
        else:
            new.append(server)
    if not placed:
        new.append(entry)
    changed = False
    if _plain(mcp.get("enabled")) is not True:
        mcp["enabled"] = True
        changed = True
    if new != servers:
        mcp["servers"] = tomlkit.string(json.dumps(new, indent=2), multiline=True)
        changed = True
    return changed


def _mcp_servers(mcp: MutableMapping) -> list:
    raw = str(_plain(mcp.get("servers", "")) or "[]")
    try:
        servers = json.loads(raw)
        if not isinstance(servers, list):
            raise ValueError
    except ValueError as exc:
        raise click.ClickException(
            "[tools.mcp] servers is not an inline JSON list, so it was left "
            "unchanged. Change the server list by hand."
        ) from exc
    return servers


def remove_mcp_server(doc: tomlkit.TOMLDocument, name: str) -> bool:
    """Drop every ``[tools.mcp]`` server named *name*; True if one was there."""
    tools = doc.get("tools")
    mcp = tools.get("mcp") if isinstance(tools, MutableMapping) else None
    if not isinstance(mcp, MutableMapping) or "servers" not in mcp:
        return False
    servers = _mcp_servers(mcp)
    kept = [s for s in servers if not (isinstance(s, dict) and s.get("name") == name)]
    if kept == servers:
        return False
    mcp["servers"] = tomlkit.string(json.dumps(kept, indent=2), multiline=True)
    return True
