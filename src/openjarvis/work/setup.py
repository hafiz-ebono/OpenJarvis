"""``jarvis work setup``: a few questions, then owner-only env and config.

Secrets are read with hidden prompts and only ever written to the env file
(or by the connectors to their own 0600 files); they are never printed or
logged. ``WorkModeError`` is not caught: a bad config stops setup before any
write.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from dataclasses import dataclass
from typing import Callable

import click

from openjarvis.work import sources as src
from openjarvis.work.files import (
    UNREDACTED,
    WORK_SETTINGS,
    config_target,
    env_path,
    plan_config,
    read_env,
    remove_mcp_server,
    secure_existing,
    write_config,
    write_env,
)
from openjarvis.work.free_list import TRELLO_SERVER
from openjarvis.work.policy import WorkModeError

NEXT = "Next: uv run jarvis work doctor, then uv run jarvis work start"


@dataclass
class Testers:
    __test__ = False  # not a pytest class

    imap: Callable = src.connect_imap  # (email, password, host) -> (ok, msg)
    trello: Callable = src.check_trello  # (key, token) -> SourceResult
    gdrive: Callable = src.connect_gdrive  # (client_id, secret) -> SourceResult
    paths: Callable = src.check_paths  # (paths, *, git) -> SourceResult
    claude_sessions: Callable = src.check_claude_sessions  # () -> SourceResult


def _secret(label: str, existing: bool) -> str:
    """Hidden prompt; empty keeps the existing value (returns "")."""
    suffix = " [keep existing]" if existing else ""
    return click.prompt(
        f"{label}{suffix}", default="", hide_input=True, show_default=False
    ).strip()


def _visible(label: str, existing: bool = False, default: str = "") -> str:
    suffix = " [keep existing]" if existing else ""
    return click.prompt(
        f"{label}{suffix}", default=default, show_default=bool(default)
    ).strip()


def _show(value: object) -> str:
    return "(unset)" if value is None else json.dumps(value, default=str)


def run_setup(
    *, yes: bool, new_access_key: bool, testers: Testers | None = None
) -> int:
    testers = testers or Testers()
    # (0) Fix a loose env file before reading it; validate the config read-only.
    env_file = env_path()
    secure_existing(env_file)
    target = config_target()
    click.echo(f"Config file: {target}")
    secure_existing(target)  # a loose config is made owner-only (with a line)
    # Bad TOML / [work] / symlink / a [tools.mcp] servers we cannot edit: stop
    # here, before any question or write.
    remove_mcp_server(plan_config(target, WORK_SETTINGS)[0], TRELLO_SERVER)
    try:
        saved = read_env(env_file)
    except FileNotFoundError:
        saved = {}
    except (OSError, UnicodeDecodeError) as exc:
        raise click.ClickException(
            f"Cannot read {env_file}; fix its permissions and run setup again."
        ) from exc
    try:
        prev = src.read_sources()
    except WorkModeError:  # setup is the fix: start from no previous choices
        if src.sources_path().is_symlink():
            raise  # write_sources would refuse it too, after the other writes
        click.echo(
            "work-sources.toml is not valid; earlier source choices are ignored "
            "and the file is rewritten."
        )
        prev = {}
    env: dict[str, str] = {}

    # (1) Claude key.
    has_claude = bool(saved.get("ANTHROPIC_API_KEY"))
    claude = _secret("Claude API key", has_claude)
    if not claude and not has_claude:
        claude = _secret("Claude API key", False)
        if not claude:
            click.echo("A Claude API key is needed. Get one at console.anthropic.com.")
            return 1
    if claude:
        env["ANTHROPIC_API_KEY"] = claude

    # (2) Access key for the browser.
    rotated = new_access_key and bool(saved.get("OPENJARVIS_API_KEY"))
    if new_access_key or not saved.get("OPENJARVIS_API_KEY"):
        env["OPENJARVIS_API_KEY"] = secrets.token_urlsafe(32)

    # (3) Sources. Credentials are collected now, tested after the writes.
    choices: dict = {}
    tests: list[Callable[[], tuple[bool, str]]] = []

    def use(label: str, default: bool) -> bool:
        return click.confirm(f"Use {label}?", default=default)

    def on(name: str) -> bool:
        return prev.get(name, "off") != "off"

    def mode(name: str, what: str) -> str:
        """Second step (S4-R12), mail and Trello only."""
        propose = click.confirm(
            f"Let the assistant propose {what}? Each one waits for your click.",
            default=prev.get(name) == "propose",
        )
        return "propose" if propose else "read"

    mail = use("mail", on("mail"))
    if mail:
        address = _visible("Mail address", existing=on("mail"))
        if address:
            host = _visible("IMAP host", default=src.DEFAULT_HOST)
            password = _secret("App password", False)
            tests.append(lambda: ("mail", *testers.imap(address, password, host)))
        elif on("mail"):
            tests.append(lambda: _result(src.status("mail", choices)))
        else:
            click.echo("No mail address given, so mail stays off.")
            mail = False
    choices["mail"] = mode("mail", "drafts") if mail else "off"

    trello = use("Trello", on("trello"))
    if trello:
        key = _secret("Trello API key", bool(saved.get("TRELLO_API_KEY")))
        token = _secret("Trello token", bool(saved.get("TRELLO_TOKEN")))
        if key:
            env["TRELLO_API_KEY"] = key
        if token:
            env["TRELLO_TOKEN"] = token
        key = key or saved.get("TRELLO_API_KEY", "")
        token = token or saved.get("TRELLO_TOKEN", "")
        tests.append(lambda: _result(testers.trello(key, token)))
    choices["trello"] = mode("trello", "card changes") if trello else "off"

    gdrive = use("Google Drive", on("gdrive"))
    if gdrive:
        client_id = _visible("Google client ID", existing=on("gdrive"))
        if client_id:
            client_secret = _secret("Google client secret", False)
            tests.append(lambda: _result(testers.gdrive(client_id, client_secret)))
        elif on("gdrive"):
            tests.append(lambda: _result(src.status("gdrive", choices)))
        else:
            click.echo("No Google client ID given, so Google Drive stays off.")
            gdrive = False
    choices["gdrive"] = "read" if gdrive else "off"

    for name, label, git in (
        ("folders", "folders", False),
        ("repos", "git repos", True),
    ):
        before = prev.get(name) or []
        paths: list[str] = []
        if use(label, bool(before)):
            raw = _visible(
                f"{label.capitalize()} (comma-separated paths)",
                default=", ".join(before),
            )
            paths = [p.strip() for p in raw.split(",") if p.strip()]
        choices[name] = paths
        if paths:
            tests.append(lambda p=paths, g=git: _result(testers.paths(p, git=g)))

    sessions = use("Claude Code sessions", on("claude_sessions"))
    choices["claude_sessions"] = "read" if sessions else "off"
    if sessions:
        tests.append(lambda: _result(testers.claude_sessions()))

    # (4) Plan the config change and ask before touching an existing file.
    existing = src.current_tools(plan_config(target, {})[0])
    settings = {
        **WORK_SETTINGS,
        **src.mode_settings(src.modes_of(choices), existing),
    }
    doc, changes = plan_config(target, settings)
    mcp_changed = src.apply_trello(doc, choices["trello"])
    if src.tools_enabled_set(doc):
        click.echo(f"warning: {src.TOOLS_OVERRIDE}")
    if not trello and any(saved.get(n) for n in src.TRELLO_ENV):
        click.echo(f"Trello is off; its keys remain in {env_file}.")
    if mail:
        click.echo(UNREDACTED)
    write_cfg = bool(changes or mcp_changed)
    if not write_cfg:
        click.echo("Config already up to date.")
    elif target.exists():  # a new file needs no confirmation
        click.echo("Changes to the config:")
        for change in changes:
            click.echo(f"  {change.key}: {_show(change.old)} -> {_show(change.new)}")
        if mcp_changed:
            state = choices["trello"]
            what = f"trello entry ({state})" if trello else "trello entry removed"
            click.echo(f"  tools.mcp.servers: {what}")
        if not yes and not click.confirm(
            "Apply these changes? A backup is kept.", default=False
        ):
            turning_on = any(c.key == "work.enabled" for c in changes)
            tail = "; work mode is not on." if turning_on else "."
            click.echo(f"Config left unchanged{tail}")
            return 0

    # (5) Write: env first, then config.
    changed = write_env(env, env_file) if env else []
    if changed:
        click.echo(f"Saved to {env_file} (owner-only): {', '.join(changed)}")
    if rotated:
        click.echo(
            "New access key made: reopen the browser with uv run jarvis work start."
        )
    if write_cfg:
        backup = write_config(target, doc)
        click.echo(f"Config written: {target}")
        if backup:
            click.echo(f"Backup: {backup}")
            click.echo(src.RESTART)  # a server may be running with old tools

    # (6) Connection tests; a failure never stops setup.
    for test in tests:
        name, ok, message = test()
        if ok:
            click.echo(f"PASS {name}: {message}")
        else:
            click.echo(f"FAIL {name}: {message} (setup continues)")
    src.write_sources(choices)
    try:
        removed = src.purge_off_sources()
    except sqlite3.OperationalError as exc:  # a running server holds the index
        click.echo(src.locked_purge_line(exc))
    else:
        if removed:
            click.echo(f"Removed {removed} indexed items of sources that are off.")

    # (7) Summary.
    on_list = [k for k, v in choices.items() if v and v != "off"]
    click.echo(f"Setup done. Sources on: {', '.join(on_list) or 'none'}.")
    click.echo(NEXT)
    return 0


def _result(result: src.SourceResult) -> tuple[str, bool, str]:
    return result.name, result.ok, result.message


__all__ = ["Testers", "run_setup"]
