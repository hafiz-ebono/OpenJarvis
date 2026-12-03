"""The approval gate in ``ToolExecutor.execute`` (work mode only).

Free calls run as upstream. Every other call is queued in the work approvals
store; it runs only after a click, from the stored arguments, exactly once
(``approvals.claim``). The caller waits for the click only when a person is
waiting (``user_waiting``), off any event loop thread, outside tool threads
(nested executors), and under ``MAX_WAITERS``; otherwise it gets "queued".
"""

from __future__ import annotations

import asyncio
import itertools
import json
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable, ContextManager, Iterator, Optional

from openjarvis.core.types import ToolResult
from openjarvis.tools._stubs import BaseTool
from openjarvis.work import approvals as ap
from openjarvis.work import free_list as fl
from openjarvis.work.policy import WorkModeError, work_mode

WAIT_SECONDS = 300.0
POLL_SECONDS = 0.5
MAX_WAITERS = 4

_TOOL_THREAD_PREFIX = "openjarvis-tool-"  # _BoundedToolRunner worker names
_WAITING: ContextVar[Optional[tuple[Optional[Callable]]]] = ContextVar(
    "work_user_waiting", default=None
)
_LIVE: "weakref.WeakValueDictionary[str, BaseTool]" = weakref.WeakValueDictionary()
# Tokens unique across processes and restarts (unlike id(), which CPython reuses
# after GC, or a bare counter, which restarts at 1 in every process).
_PREFIX = uuid.uuid4().hex
_TOKENS = itertools.count(1)
_TOKEN_ATTR = "_work_live_token"
# ponytail: a counter, not a BoundedSemaphore, so MAX_WAITERS is read per call.
_waiters = 0
_waiters_lock = threading.Lock()
# Items a person is waiting on right now -> wall-clock end of the wait.
_WAITED: dict[str, float] = {}


@contextmanager
def user_waiting(
    on_queued: Optional[Callable[[ap.WorkItem], None]] = None,
) -> Iterator[None]:
    """A person is waiting on this call chain; gated calls may wait for a click."""
    token = _WAITING.set((on_queued,))
    try:
        yield
    finally:
        _WAITING.reset(token)


def chat_scope(
    agent: Any, model: Optional[str], lock_for: Callable[[Any], ContextManager]
) -> ContextManager[None]:
    """Server chat: wait for clicks without holding the agent's model lock (R13).

    Work mode off, or a request that overrides the model: the upstream lock, and
    gated calls queue. Otherwise no lock, and a person is waiting.
    """
    if work_mode() and (not model or model == agent._model):
        return user_waiting()
    return lock_for(agent)


def may_wait() -> bool:
    if _WAITING.get() is None:
        return False
    if threading.current_thread().name.startswith(_TOOL_THREAD_PREFIX):
        return False
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return True
    return False


def check_tools(tools: list[BaseTool]) -> None:
    if not work_mode():
        return
    dups = fl.duplicate_names(tools)
    if dups:
        names = ", ".join(repr(n) for n in sorted(dups))
        raise WorkModeError(
            f"Work mode refuses two tools with one name: {names}. "
            "Exclude the tool from one of its sources."
        )
    for t in tools:
        live_token(t)


def live_token(tool: BaseTool) -> Optional[str]:
    """Register ``tool`` for later lookup; its token (None: cannot be tagged)."""
    attrs = getattr(tool, "__dict__", None)
    if not isinstance(attrs, dict):
        return None  # never resolvable by instance: fail closed
    token = attrs.get(_TOKEN_ATTR)
    if token is None:
        token = attrs[_TOKEN_ATTR] = f"{_PREFIX}:{next(_TOKENS)}"
    _LIVE[token] = tool
    return token


def live_tool(instance: str, provenance: str) -> Optional[BaseTool]:
    tool = _LIVE.get(instance)
    if tool is None or fl.provenance(tool) != provenance:
        return None
    return tool


@dataclass
class Approval:
    """``result`` set: return it, nothing runs. Else ``args`` is a dict (claimed)."""

    item_id: str
    args: Optional[dict]
    result: Optional[ToolResult]


def describe_extra(tool: str, args: dict) -> str:
    """For ``execute_pending_actions``: the stored proactive actions it would run."""
    ids = args.get("action_ids")
    if tool != "execute_pending_actions" or not isinstance(ids, list):
        return ""
    from openjarvis.tools.proactive_tools import get_store

    store = get_store()
    parts = []
    for aid in ids:
        a = store.get_action(str(aid))
        if a is None:
            parts.append(f"[{aid}: not found]")
        else:
            payload = json.dumps(a.payload, sort_keys=True, ensure_ascii=True)
            parts.append(f"[{aid}: {a.action_type} {a.description} {payload}]")
    return " ".join(parts)


def _result(name: str, item_id: str, content: str) -> ToolResult:
    return ToolResult(
        tool_name=name,
        content=content,
        success=False,
        metadata={"work_approval": item_id},
    )


def _queued(name: str, item_id: str) -> Approval:
    return Approval(
        item_id,
        None,
        _result(
            name,
            item_id,
            f"Queued for approval as {item_id}: {name}. Not run yet. Do not "
            "retry; the user decides in the browser. Tell the user it waits "
            "for their approval.",
        ),
    )


def _acquire() -> bool:
    global _waiters
    with _waiters_lock:
        if _waiters >= MAX_WAITERS:
            return False
        _waiters += 1
        return True


def _release() -> None:
    global _waiters
    with _waiters_lock:
        _waiters -= 1


def waiting_items() -> dict[str, float]:
    """A copy of the items a person is waiting on (id -> epoch seconds)."""
    with _waiters_lock:
        return dict(_WAITED)


def _wait(store, name: str, item_id: str) -> Approval:
    until = time.time() + WAIT_SECONDS
    with _waiters_lock:
        _WAITED[item_id] = until
    try:
        return _poll(store, name, item_id)
    finally:
        with _waiters_lock:
            # ponytail: a deduped retry waiting on the same id overwrote this
            # entry; leave it to that waiter (its wait ends later).
            if _WAITED.get(item_id) == until:
                del _WAITED[item_id]


def _poll(store, name: str, item_id: str) -> Approval:
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        item = ap.get(store, item_id)
        state = item.state if item else "missing"
        if state == "approved" and ap.claim(store, item_id):
            claimed = ap.get(store, item_id)  # the stored args, read after the claim
            if claimed is not None and isinstance(claimed.args, dict):
                return Approval(item_id, claimed.args, None)
            ap.record_retrying(
                store,
                item_id,
                "failed",
                "Stored arguments unreadable; nothing was run.",
            )
            return Approval(
                item_id,
                None,
                _result(
                    name,
                    item_id,
                    f"{item_id} ({name}): stored arguments "
                    "unreadable. Nothing was run.",
                ),
            )
        if state in ("rejected", "expired", "missing"):
            return Approval(
                item_id,
                None,
                _result(name, item_id, f"{item_id} ({name}) was {state}. Not run."),
            )
        if state in ("done", "failed", "unknown"):  # another runner claimed it
            res = _result(
                name,
                item_id,
                f"{item_id} ({name}) was run elsewhere: {state}. {item.detail}",
            )
            res.success = state == "done"
            return Approval(item_id, None, res)
        if time.monotonic() >= deadline:
            return Approval(
                item_id,
                None,
                _result(
                    name,
                    item_id,
                    f"{item_id} ({name}): still waiting ({state}). Not run by "
                    "this call. Do not retry; the user decides in the browser.",
                ),
            )
        time.sleep(POLL_SECONDS)


def check(
    tool: BaseTool, name: str, params: dict, default_timeout: float = 30.0
) -> Optional[Approval]:
    """None: run as upstream. Else run ``args`` (claimed) or return ``result``."""
    if not work_mode():
        return None
    if fl.trello_refused(tool):  # refused, never queued (config may lag the mode)
        return Approval("", None, ToolResult(name, fl.TRELLO_OFF, success=False))
    present = may_wait()
    if fl.is_free(tool, user_present=present):
        return None
    token = live_token(tool)
    store = ap.work_store()
    try:
        item = ap.queue(
            store,
            name,
            fl.provenance(tool),
            params,
            timeout=tool.spec.timeout_seconds
            or default_timeout,  # what the executor uses
            instance=token,
            extra=describe_extra(name, params),
        )
        waiting = _WAITING.get()
        if waiting and waiting[0]:
            waiting[0](item)
        if not present or not _acquire():
            return _queued(name, item.id)
        try:
            approval = _wait(store, name, item.id)
        finally:
            _release()
        if approval.args is not None and fl.trello_refused(tool):
            # Claimed, but Trello was switched off while we waited.
            ap.record_retrying(store, item.id, "failed", fl.TRELLO_OFF)
            return Approval(item.id, None, _result(name, item.id, fl.TRELLO_OFF))
        return approval
    finally:
        store.close()


def finish(
    approval: Approval, result: ToolResult, timed_out: bool, not_started: bool
) -> None:
    """Record the outcome of a claimed call (never retried)."""
    if not_started:
        outcome, detail = "failed", "Tool capacity was exhausted; nothing was run."
    elif not isinstance(result, ToolResult):
        outcome, detail = (
            "unknown",
            "The tool returned no result; check the outside system before trying "
            "again.",
        )
    elif timed_out:
        outcome, detail = (
            "unknown",
            "Timed out while running; check the outside system before trying again.",
        )
    else:
        outcome, detail = ("done" if result.success else "failed"), result.content
    store = ap.work_store()
    try:
        ap.record_retrying(store, approval.item_id, outcome, detail)
    finally:
        store.close()


def approve_agent_run(agent: str, task: str) -> Optional[str]:
    """Work mode: wait for one click that approves a whole unobserved agent run.

    Returns the claimed item id (``None`` with work mode off); pass it to
    ``agent_run_env(started=...)`` where the process starts, which records it.
    Otherwise raises :class:`WorkModeError`. A caller that cannot wait, or stops
    waiting, expires the item: the run never starts later.
    """
    if not work_mode():
        return None
    store = ap.work_store()
    try:
        item = ap.queue(
            store,
            agent,
            f"agent_run:{agent}",
            {"task": task},
            timeout=0.0,
            unobserved=True,
        )
        waiting = _WAITING.get()
        if waiting and waiting[0]:
            waiting[0](item)
        approval = None
        if may_wait() and _acquire():
            try:
                approval = _wait(store, agent, item.id)
            finally:
                _release()
        if approval is not None and approval.args is not None:
            return item.id
        for src in (ap.STATUS_PENDING, ap.STATUS_APPROVED):
            ap.transition(store, ap._raw(item.id), src, ap.STATUS_EXPIRED, work=True)
        now = ap.get(store, item.id)
        state = now.state if now else "missing"
    finally:
        store.close()
    raise WorkModeError(
        f"Work mode: the {agent} run ({item.id}) was {state} and was not started. "
        "It starts only while you wait for the click: approve it in the browser "
        "and start it again."
    )


def agent_run_started(item_id: str) -> None:
    """Record that a claimed agent run's process is starting (never retried).

    A claimed run whose setup fails before this shows as ``unknown``.
    """
    store = ap.work_store()
    try:
        ap.record_retrying(store, item_id, "done", "run started")
    finally:
        store.close()
