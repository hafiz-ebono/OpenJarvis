"""``jarvis work`` — work-assistant chat; writes wait for a click in the browser.

Safety rules (see docs/work-assistant.md, "Using it"):

* Approval happens only in the browser (``jarvis serve``), through the work
  approval gate. A typed line naming a stored work item next to
  yes/no/approve/deny approves nothing and never reaches the model.
* While the server runs, a write call waits (up to the gate's limit) for its
  click; its card is printed once, from the store, when it is queued. With the
  server down it is queued at once and runs after approval once the server runs.
* Store text is shown inside a CLI-only frame; model replies are stripped of
  control characters, prefixed ``jarvis> `` and cannot contain that frame header.
* The agent only gets allowlisted tools: read-only extras, the Trello read
  allowlist and, in work mode, the few gated writes from ``build_work_tools``.
* ``build_work_tools(interactive=True)`` is called here and only here; the
  ``status`` subcommand goes through ``run_status`` (``interactive=False``).
"""

from __future__ import annotations

import re
import sys
import unicodedata
from contextlib import nullcontext
from typing import Any, Callable, Optional
from urllib.error import HTTPError

import click

from openjarvis.cli.ask import _build_tools
from openjarvis.cli.chat_cmd import _read_input
from openjarvis.core.config import load_config
from openjarvis.core.types import Message, Role
from openjarvis.recipes.work_status import READ_ONLY_EXTRAS, load_work_env, run_status
from openjarvis.tools.approval_store import ApprovalStore
from openjarvis.tools.work_assistant_tools import (
    GATED_TRELLO_WRITES,
    MAIL_DRAFT_TOOL,
    TASK_TOOLS,
    TRELLO_READ_TOOLS,
    build_work_tools,
    close_mcp_clients,
    work_store,
)
from openjarvis.work import approvals as ap
from openjarvis.work.free_list import (
    FREE_WHEN_USER_PRESENT,
    TRELLO_SERVER,
    provenance,
)
from openjarvis.work.gate import user_waiting
from openjarvis.work.policy import local_urlopen, work_mode
from openjarvis.work.sources import MODES, SOURCES

AGENT = "orchestrator"  # function-calling loop; the cloud engine maps tools natively
ALLOWED = set(READ_ONLY_EXTRAS) | TRELLO_READ_TOOLS
# Writes allowed by where they came from, never by name alone.
ALLOWED_WRITES = {f"mcp:{TRELLO_SERVER}:{n}" for n in GATED_TRELLO_WRITES} | {
    "openjarvis.tools.mail_draft:SaveMailDraftTool",
    *(FREE_WHEN_USER_PRESENT[n] for n in TASK_TOOLS),
}
FRAME = "── pending approvals (from the store) ──"
FRAME_END = "─" * len(FRAME)
TYPED = (
    "Typed approvals do nothing: approve or reject it in the browser (jarvis serve)."
)
QUEUED = (
    "Not run yet. It runs after you approve it in the browser, once "
    "`jarvis serve` is running."
)
_ID_RE = re.compile(r"\b[0-9a-f]{12}\b", re.IGNORECASE)
_DECISION_WORD_RE = re.compile(r"\b(yes|no|approve|deny)\b", re.IGNORECASE)
BLANKED = "[line removed: imitates the CLI approval listing]"
MAX_LINE = 500
# Bidi controls, zero-width and invisible chars, line/paragraph separators.
_UNSAFE_EXTRA = frozenset(
    "\u061c\u2028\u2029\ufeff"
    + "".join(map(chr, range(0x200B, 0x2010)))
    + "".join(map(chr, range(0x202A, 0x202F)))
    + "".join(map(chr, range(0x2060, 0x2065)))
    + "".join(map(chr, range(0x2066, 0x206A)))
)
_HEADER = "pending approvals (from the store)"
_FAKE_DECISION_RE = re.compile(r"\b(?:yes|no)\s+[0-9a-f]{12}\b")


def _unsafe(ch: str) -> bool:
    if ch in "\n\t":
        return False
    return ch in _UNSAFE_EXTRA or unicodedata.category(ch) in ("Cf", "Cc")


def _strip(text: str) -> str:
    """Untrusted text (model/tool output): no ANSI, control or format chars."""
    return "".join(c for c in click.unstyle(str(text)) if not _unsafe(c))


def _escape(text: str) -> str:
    """Store text shown verbatim, with control/format chars as visible \\uNNNN."""
    return "".join(f"\\u{ord(c):04x}" if _unsafe(c) else c for c in str(text))


def _imitates_frame(line: str) -> bool:
    norm = _strip(unicodedata.normalize("NFKC", line)).casefold()
    norm = " ".join(norm.split())
    return _HEADER in norm or bool(_FAKE_DECISION_RE.search(norm))


def _model_reply(content: str) -> str:
    out = []
    for line in _strip(content).splitlines() or [""]:
        line = " ".join(line.split())  # no soft-wrap into an unprefixed line
        if len(line) > MAX_LINE:
            line = line[:MAX_LINE] + "…"
        out.append(f"jarvis> {BLANKED if _imitates_frame(line) else line}")
    return "\n".join(out)


def _agent_safe(tools: list) -> list:
    """Allowlist: read-only extras, Trello reads, the gated writes by provenance."""
    return [
        t
        for t in tools
        if t.spec.name in ALLOWED
        or (
            t.spec.name in (*GATED_TRELLO_WRITES, MAIL_DRAFT_TOOL, *TASK_TOOLS)
            and provenance(t) in ALLOWED_WRITES
        )
    ]


def agent_tools(config: Any) -> list:
    """Read-only ``[agent] tools`` + ``build_work_tools(interactive=True)``."""
    import openjarvis.tools  # noqa: F401  (registers git/retrieval tools)

    wanted = (getattr(config.agent, "tools", None) or "").split(",")
    names = [n.strip() for n in wanted if n.strip() in READ_ONLY_EXTRAS]
    tools = _build_tools(names, config, None, "")
    tools += build_work_tools(config, interactive=True)
    return _agent_safe(tools)  # second guard, on top of build_work_tools


def _make_agent(config: Any, tools: list) -> Any:
    """Engine/model/security exactly as ``jarvis chat`` resolves them."""
    from rich.console import Console

    import openjarvis.agents  # noqa: F401  (registers agents)
    from openjarvis.cli._model_switch import resolve_chat_cli_model
    from openjarvis.core.events import EventBus
    from openjarvis.core.registry import AgentRegistry
    from openjarvis.engine import get_engine
    from openjarvis.intelligence import register_builtin_models
    from openjarvis.prompt.builder import SystemPromptBuilder
    from openjarvis.security import setup_security
    from openjarvis.security.runtime import (
        agent_security_kwargs,
        wire_agent_security,
    )

    register_builtin_models()
    resolved = get_engine(config, None)
    if resolved is None:
        raise click.ClickException("No inference engine available.")
    engine_name, engine = resolved
    model = resolve_chat_cli_model(
        console=Console(stderr=True),
        config=config,
        engine=engine,
        engine_name=engine_name,
        cli_model=None,
        chat_variant="chat",
    )
    if not model:
        raise click.ClickException("No model available.")
    bus = EventBus(record_history=False)
    security = setup_security(config, engine, bus)
    agent_cls = AgentRegistry.get(AGENT)
    agent = agent_cls(
        security.engine,
        model,
        tools=tools,
        bus=bus,
        max_turns=config.agent.max_turns,
        # Sequential tool calls: a parallel call runs on a pool thread, outside
        # this session's user_waiting(), so it would queue instead of waiting.
        parallel_tools=False,
        interactive=False,  # no confirm prompts: the browser click is the approval
        prompt_builder=SystemPromptBuilder(
            agent_template=config.agent.default_system_prompt or "",
            memory_files_config=config.memory_files,
            system_prompt_config=config.system_prompt,
        ),
        **agent_security_kwargs(
            agent_cls,
            capability_policy=security.capability_policy,
            rate_limiter=security.rate_limiter,
            agent_id=AGENT,
        ),
    )
    wire_agent_security(
        agent,
        bus=bus,
        capability_policy=security.capability_policy,
        rate_limiter=security.rate_limiter,
        agent_id=AGENT,
    )
    return agent


def server_running(config: Any) -> bool:
    """Whether ``jarvis serve`` answers on this machine (1 s probe of /health)."""
    server = getattr(config, "server", None)
    host = getattr(server, "host", "") or "127.0.0.1"
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    port = getattr(server, "port", 8000)
    try:
        local_urlopen(f"http://{host}:{port}/health", 1.0).close()
    except HTTPError:
        return True  # it answered (e.g. engine unhealthy): the bell still works
    except (OSError, ValueError):
        return False
    return True


def _card(item: ap.WorkItem) -> str:
    return f"{_escape(item.description)} [{_escape(item.id)}]"


def _print_card(item: ap.WorkItem) -> None:
    click.echo(f"{FRAME}\nApprove in the browser (jarvis serve): {_card(item)}")
    click.echo(FRAME_END)


def _print_queued(store: ApprovalStore, before: set[str]) -> None:
    try:
        new = [i for i in ap.list_pending(store) if i.id not in before]
    except Exception:  # never mask the turn's own error
        click.echo("could not read pending approvals; run /pending")
        return
    if not new:
        return
    click.echo(FRAME)
    for item in new:
        click.echo(f"Queued: {_card(item)}")
    click.echo(QUEUED)
    click.echo(FRAME_END)


def _names_known_id(line: str, store: ApprovalStore) -> bool:
    return any(ap.get(store, m.lower()) for m in _ID_RE.findall(line))


def run_loop(
    agent: Any,
    config: Any,
    store: ApprovalStore,
    read: Callable[[], Optional[str]] = _read_input,
) -> None:
    from openjarvis.agents._stubs import AgentContext

    history: list[Message] = []
    while True:
        line = read()
        if line is None:
            break
        line = line.strip()
        if not line:
            continue
        # Typed text never approves; a line that looks like it never reaches
        # the model either.
        if _DECISION_WORD_RE.search(line) and _names_known_id(line, store):
            click.echo(TYPED)
            continue
        cmd = line.lower()
        if cmd in ("/quit", "/exit", "/q"):
            break
        if cmd == "/pending":
            items = ap.list_pending(store)
            body = "\n".join(_card(i) for i in items) or "Nothing waiting."
            click.echo(f"{FRAME}\n{body}\n{FRAME_END}")
            continue

        waiting = server_running(config)
        before: set[str] = set()
        try:
            if not waiting:
                before = {i.id for i in ap.list_pending(store)}
            ctx = AgentContext()
            for msg in history:
                ctx.conversation.add(msg)
            scope = user_waiting(on_queued=_print_card) if waiting else nullcontext()
            with scope:
                content = agent.run(line, context=ctx).content
            history += [
                Message(role=Role.USER, content=line),
                Message(role=Role.ASSISTANT, content=content),
            ]
            click.echo(f"\n{_model_reply(content)}\n")
        except Exception as exc:
            click.echo(f"Error: {_strip(exc)}")
        finally:  # items queued before a failure must still be shown
            if not waiting:
                _print_queued(store, before)


@click.group(invoke_without_command=True)
@click.pass_context
def work(ctx: click.Context) -> None:
    """Work-assistant chat. Writes run only after you approve them in the browser.

    Commands during chat: /pending (items waiting for approval), /quit.
    """
    if ctx.invoked_subcommand != "setup":  # setup fixes a loose env before reading
        load_work_env()  # ~/.openjarvis/env, unset names only (also for `status`)
    if ctx.invoked_subcommand is not None:
        return
    config = load_config()
    store = work_store()
    tools: list = []
    try:
        tools = agent_tools(config)
        agent = _make_agent(config, tools)
        click.echo(
            "Work assistant. Writes wait for your approval in the browser "
            "(jarvis serve); /pending lists them, /quit exits."
        )
        run_loop(agent, config, store)
    finally:
        close_mcp_clients(tools)
        store.close()


@work.command()
@click.argument("repos", nargs=-1)
@click.option("--hours", default=24, show_default=True, help="Look-back window.")
def status(repos: tuple[str, ...], hours: int) -> None:
    """Print the daily work status (read-only tools only)."""
    click.echo(run_status(load_config(), window_hours=hours, repos=repos))


@work.command()
@click.option("--yes", is_flag=True, help="Apply config changes without asking.")
@click.option("--new-access-key", is_flag=True, help="Make a new browser access key.")
def setup(yes: bool, new_access_key: bool) -> None:
    """Answer a few questions; writes the env file and config (owner-only)."""
    from openjarvis.work import setup as work_setup

    sys.exit(work_setup.run_setup(yes=yes, new_access_key=new_access_key))


@work.command()
@click.option(
    "--live", is_flag=True, help="Also make one tiny Claude call and test sources."
)
def doctor(live: bool) -> None:
    """Check the work setup; prints no secrets.

    Reports only; loading the config makes its folder owner-only.
    """
    import tomllib

    from openjarvis.work import doctor as work_doctor
    from openjarvis.work.files import config_target

    was_loose = work_doctor.folder_loose()  # load_config tightens it
    try:
        config = load_config()
    except tomllib.TOMLDecodeError:
        raise click.ClickException(f"{config_target()} is not valid TOML.") from None
    checks = work_doctor.run_checks(config, live=live, folder_was_loose=was_loose)
    for check in checks:
        click.echo(f"{check.status}  {check.name}: {check.detail}")
    failed = [c.name for c in checks if c.status == "FAIL"]
    click.echo(
        f"Not safe to use yet: {', '.join(failed)}" if failed else "Safe to use."
    )
    sys.exit(work_doctor.exit_code(checks))


@work.command()
@click.option("--port", type=int, default=None, help="Port (default: config).")
@click.option("--no-browser", is_flag=True, help="Print a one-time link instead.")
def start(port: int | None, no_browser: bool) -> None:
    """Run the web app on this machine and sign the browser in once."""
    from openjarvis.work import start as work_start

    sys.exit(work_start.run_start(port=port, open_browser=not no_browser))


@work.command("sources")
@click.argument("name", required=False, type=click.Choice(SOURCES))
@click.argument("mode", required=False, type=click.Choice(MODES))
def sources_cmd(name: str | None, mode: str | None) -> None:
    """List the work sources, or switch one: off, read or propose."""
    from openjarvis.work import sources as work_sources

    if name and not mode:
        raise click.UsageError("Give a mode too: off, read or propose.")
    if not name:
        if not work_mode():
            raise click.ClickException("Work mode is off; run uv run jarvis work setup")
        for h in work_sources.source_health():
            line = f"{h.name}: {h.mode}"
            if h.state != "off":
                line += f", {h.state}: {h.detail}"
            if h.checked_at:
                line += f" (checked {h.checked_at})"
            click.echo(line)
        return
    for line in work_sources.set_mode(name, mode) or [f"{name} is already {mode}."]:
        click.echo(line)


__all__ = ["agent_tools", "run_loop", "work"]
