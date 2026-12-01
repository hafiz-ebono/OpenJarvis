"""``jarvis work`` — work-assistant chat wired to the typed approval gate.

Safety rules (see docs/work-assistant.md, "Using it"):

* Every typed line goes to ``handle_approval_reply`` FIRST. A line that made a
  decision, or names a stored proposal id next to yes/no/approve/deny without
  being an exact decision, never reaches the model.
* Only typed text reaches the gate: model replies and tool output are printed,
  never parsed for approvals.
* Proposals are shown from the store (``/pending`` and after each turn, even a
  failed one) inside a CLI-only frame; model replies are stripped of control
  characters, prefixed ``jarvis> `` and cannot contain that frame header.
* The agent only gets allowlisted tools: read-only extras, the Trello read
  allowlist and ``ProposeTool`` wrappers.
* ``build_work_tools(interactive=True)`` is called here and only here; the
  ``status`` subcommand goes through ``run_status`` (``interactive=False``).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Callable, Optional

import click

from openjarvis.cli.ask import _build_tools
from openjarvis.cli.chat_cmd import _read_input
from openjarvis.core.config import load_config
from openjarvis.core.types import Message, Role
from openjarvis.recipes.work_status import READ_ONLY_EXTRAS, load_work_env, run_status
from openjarvis.tools.approval_store import ApprovalStore
from openjarvis.tools.proposals import ProposeTool, pending_proposals
from openjarvis.tools.work_assistant_tools import (
    TRELLO_READ_TOOLS,
    build_work_tools,
    close_mcp_clients,
    format_pending,
    handle_approval_reply,
    work_store,
)

AGENT = "orchestrator"  # function-calling loop; the cloud engine maps tools natively
ALLOWED = set(READ_ONLY_EXTRAS) | TRELLO_READ_TOOLS
FRAME = "── pending proposals (from the store) ──"
FRAME_END = "─" * len(FRAME)
UNCLEAR = "I didn't understand that approval; reply exactly `yes <id>` or `no <id>`."
_ID_RE = re.compile(r"\b[0-9a-f]{12}\b", re.IGNORECASE)
_DECISION_WORD_RE = re.compile(r"\b(yes|no|approve|deny)\b", re.IGNORECASE)
BLANKED = "[line removed: imitates the CLI proposal listing]"
MAX_LINE = 500
# Bidi controls, zero-width and invisible chars, line/paragraph separators.
_UNSAFE_EXTRA = frozenset(
    "\u061c\u2028\u2029\ufeff"
    + "".join(map(chr, range(0x200B, 0x2010)))
    + "".join(map(chr, range(0x202A, 0x202F)))
    + "".join(map(chr, range(0x2060, 0x2065)))
    + "".join(map(chr, range(0x2066, 0x206A)))
)
_HEADER = "pending proposals (from the store)"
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
    """Allowlist: read-only extras, Trello reads, real ProposeTool wrappers."""
    return [
        t
        for t in tools
        if t.spec.name in ALLOWED
        or (isinstance(t, ProposeTool) and t.spec.name.startswith("propose_"))
    ]


def agent_tools(config: Any, store: ApprovalStore) -> list:
    """Read-only ``[agent] tools`` + ``build_work_tools(interactive=True)``."""
    import openjarvis.tools  # noqa: F401  (registers git/retrieval tools)

    wanted = (getattr(config.agent, "tools", None) or "").split(",")
    names = [n.strip() for n in wanted if n.strip() in READ_ONLY_EXTRAS]
    tools = _build_tools(names, config, None, "")
    tools += build_work_tools(config, interactive=True, store=store)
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
        # Sequential tool calls: parallel propose_* would share the proposal
        # store's single sqlite connection across threads.
        parallel_tools=False,
        interactive=False,  # no confirm prompts: typed yes/no is the only approval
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


def _approved_label(action: Any, available: set[str]) -> str:
    """Why an approved action did not run this time."""
    if action is None or action.action_type not in available:
        return "approved but not run (tool unavailable)"
    return (
        "approved but not run (busy/expired — will retry on your next message "
        "or expire)"
    )


def _print_decisions(
    decisions: list[dict], results: list, store: ApprovalStore, available: set[str]
) -> None:
    ran = {r.metadata["action_id"] for r in results}
    for d in decisions:
        if "ignored" in d:
            verdict = f"ignored ({d['ignored']})"
        elif not d["approved"]:
            verdict = "denied"
        elif d["id"] in ran:
            verdict = "approved"
        else:
            verdict = _approved_label(store.get_action(d["id"]), available)
        click.echo(
            f"[{_escape(d['id'])}] {verdict}: {_escape(d.get('description', ''))}"
        )
    decided = {d["id"] for d in decisions}
    for r in results:
        aid = r.metadata["action_id"]
        state = "ran" if r.success else "FAILED"
        if aid not in decided:
            state += " (approved earlier)"
        click.echo(f"[{_escape(aid)}] {state}: {_escape(r.metadata['description'])}")
        click.echo(f"  {_strip(r.content)}")


def _print_new(store: ApprovalStore, before: set[str]) -> None:
    try:
        new = [a for a in pending_proposals(store) if a.id not in before]
    except Exception:  # never mask the turn's own error
        click.echo("could not read pending proposals; run /pending")
        return
    if not new:
        return
    click.echo(FRAME)
    for a in new:
        click.echo(
            f"[{_escape(a.id)}] {_escape(a.description)} "
            f"(expires {_escape(a.expires_at)})"
        )
    click.echo("Nothing runs until you type one of:")
    for a in new:
        click.echo(f"  yes {_escape(a.id)}  |  no {_escape(a.id)}")
    click.echo(FRAME_END)


def _names_known_id(line: str, store: ApprovalStore) -> bool:
    return any(store.get_action(m.lower()) for m in _ID_RE.findall(line))


def run_loop(
    agent: Any,
    tools: list,
    store: ApprovalStore,
    read: Callable[[], Optional[str]] = _read_input,
) -> None:
    from openjarvis.agents._stubs import AgentContext

    available = {t.inner.spec.name for t in tools if isinstance(t, ProposeTool)}
    history: list[Message] = []
    while True:
        line = read()
        if line is None:
            break
        line = line.strip()
        if not line:
            continue
        # Typed text only, and before anything else sees it.
        decisions, results = handle_approval_reply(line, tools, store)
        # stale approved runs are shown too
        _print_decisions(decisions, results, store, available)
        if decisions:
            continue
        if _DECISION_WORD_RE.search(line) and _names_known_id(line, store):
            click.echo(UNCLEAR)
            continue
        cmd = line.lower()
        if cmd in ("/quit", "/exit", "/q"):
            break
        if cmd == "/pending":
            click.echo(f"{FRAME}\n{_escape(format_pending(store))}\n{FRAME_END}")
            continue

        before: set[str] = set()
        try:
            before = {a.id for a in pending_proposals(store)}
            ctx = AgentContext()
            for msg in history:
                ctx.conversation.add(msg)
            content = agent.run(line, context=ctx).content
            history += [
                Message(role=Role.USER, content=line),
                Message(role=Role.ASSISTANT, content=content),
            ]
            click.echo(f"\n{_model_reply(content)}\n")
        except Exception as exc:
            click.echo(f"Error: {_strip(exc)}")
        finally:  # proposals queued before a failure must still be shown
            _print_new(store, before)


@click.group(invoke_without_command=True)
@click.pass_context
def work(ctx: click.Context) -> None:
    """Work-assistant chat. Writes run only after you type `yes <id>`.

    Commands during chat: /pending (stored proposals), /quit.
    """
    load_work_env()  # ~/.openjarvis/env, unset names only (also for `status`)
    if ctx.invoked_subcommand is not None:
        return
    config = load_config()
    store = work_store()
    tools: list = []
    try:
        tools = agent_tools(config, store)
        agent = _make_agent(config, tools)
        click.echo(
            "Work assistant. Writes are proposals: approve with `yes <id>`, "
            "deny with `no <id>`, /pending lists them, /quit exits."
        )
        run_loop(agent, tools, store)
    finally:
        close_mcp_clients(tools)
        store.close()


@work.command()
@click.argument("repos", nargs=-1)
@click.option("--hours", default=24, show_default=True, help="Look-back window.")
def status(repos: tuple[str, ...], hours: int) -> None:
    """Print the daily work status (read-only tools only)."""
    click.echo(run_status(load_config(), window_hours=hours, repos=repos))


__all__ = ["agent_tools", "run_loop", "work"]
