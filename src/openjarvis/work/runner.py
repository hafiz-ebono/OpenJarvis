"""The server side of work approvals: list, decide, and run approved items once.

Approving schedules ``run_item`` after a short grace (a waiting chat usually
claims first). Correctness rests only on ``approvals.claim``: whoever moves the
item ``approved -> executed`` runs it; everyone else does nothing.
"""

from __future__ import annotations

import concurrent.futures
import threading
from types import SimpleNamespace
from typing import Any, Optional

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.tools import _stubs
from openjarvis.tools._stubs import BaseTool
from openjarvis.tools.approval_store import ApprovalStore
from openjarvis.work import approvals as ap
from openjarvis.work import free_list as fl
from openjarvis.work import gate
from openjarvis.work.policy import work_mode

RUNNER_GRACE_SECONDS = 2.0
NOT_RESOLVED = "Tool not available to run here; nothing was done. Ask again."
AGENT_RUN = "Agent runs start only from a waiting chat; start the agent again."


class StoreBusy(Exception):
    """The work approvals DB was busy; nothing changed."""


def _with_store(fn):
    store = ap.work_store()
    try:
        return fn(store)
    finally:
        store.close()


def pending() -> list[dict]:
    """Waiting work items, shaped like the upstream list route's entries."""
    if not work_mode():
        return []
    sweep_approved()

    def rows(store: ApprovalStore) -> list[dict]:
        ap.expire(store)
        return [
            {
                "id": "w-" + a.id,
                "action_type": a.action_type,
                "description": a.description,
                "payload": a.payload.get("args", {}),
                "permission_key": a.permission_key,
                "tier": a.tier,
                "status": "pending",
                "created_at": a.created_at,
                "expires_at": a.expires_at,
            }
            for a in store.list_pending()
            if a.tier == ap.WORK_TIER
        ]

    return _with_store(rows)


def status(item_id: str) -> Optional[dict]:
    if not work_mode():
        return None
    item = _with_store(lambda s: ap.get(s, item_id))
    if item is None:
        return None
    return {
        "id": item.id,
        "state": item.state,
        "description": item.description,
        "detail": item.detail,
    }


def decide_and_schedule(item_id: str, approve: bool) -> Optional[tuple[bool, str]]:
    """None: no such work item (or work mode off). Raises ``StoreBusy``."""
    if not work_mode():
        return None

    def go(store: ApprovalStore):
        if ap.get(store, item_id) is None:
            return False
        return ap.decide(store, item_id, approve)

    res = _with_store(go)
    if res is False:
        return None
    if res is None:
        raise StoreBusy(item_id)
    if approve and res[0]:
        schedule_run(item_id, RUNNER_GRACE_SECONDS)
    return res


def schedule_run(item_id: str, delay: float = RUNNER_GRACE_SECONDS) -> None:
    t = threading.Timer(delay, run_item, (item_id,))
    t.daemon = True
    t.start()


def sweep_approved() -> int:
    """Schedule every approved item past the grace (restart, lost Timer)."""
    if not work_mode():
        return 0
    items = _with_store(lambda s: ap.list_approved(s, RUNNER_GRACE_SECONDS))
    for item in items:
        schedule_run(item.id, 0.0)
    return len(items)


def resolve_tool(item: ap.WorkItem, config: Any) -> Optional[BaseTool]:
    """The tool this item was queued for, or None. Provenance must match."""
    raw = _with_store(lambda s: s.get_action(item.id[2:]))
    instance = raw.payload.get("instance") if raw else None
    if isinstance(instance, int):
        tool = gate.live_tool(instance, item.provenance)
        if tool is not None:
            return tool
    if item.tool in fl.STATELESS_BUILTINS and ToolRegistry.contains(item.tool):
        cls = ToolRegistry.get(item.tool)
        if f"{cls.__module__}:{cls.__qualname__}" == item.provenance:
            return ToolRegistry.create(item.tool)
        return None
    suffix = ":" + item.tool
    if not (item.provenance.startswith("mcp:") and item.provenance.endswith(suffix)):
        return None
    server = item.provenance[len("mcp:") : -len(suffix)]
    if not server:
        return None
    return _mcp_tool(server, item, config)


def _mcp_tool(server: str, item: ap.WorkItem, config: Any) -> Optional[BaseTool]:
    from openjarvis.core.config import load_config
    from openjarvis.mcp.loader import load_mcp_tools_from_config
    from openjarvis.tools.work_assistant_tools import _mcp_config, close_mcp_clients

    mcp_cfg = _mcp_config(config if config is not None else load_config())
    if not mcp_cfg.enabled:
        return None
    entries = [
        s for s in mcp_cfg.servers if isinstance(s, dict) and s.get("name") == server
    ]
    if len(entries) != 1:
        return None
    entry = {**entries[0], "include_tools": [item.tool], "exclude_tools": []}
    found, _ = load_mcp_tools_from_config(
        SimpleNamespace(enabled=True, servers=[entry])
    )
    match = [t for t in found if fl.provenance(t) == item.provenance]
    close_mcp_clients([t for t in found if t not in match])
    return match[0] if len(match) == 1 else None


def run_item(item_id: str) -> Optional[ap.WorkItem]:
    """Claim and run one approved item. A lost claim does nothing."""
    store = ap.work_store()
    try:
        if not ap.claim(store, item_id):
            return ap.get(store, item_id)
        item = ap.get(store, item_id)  # the stored args, read after the claim
        raw = store.get_action(item_id[2:])
    finally:
        store.close()
    if item is None or raw is None or not isinstance(item.args, dict):
        return _fail(item_id, "Stored arguments unreadable; nothing was run.")
    if item.provenance.startswith("agent_run:"):
        return _fail(item_id, AGENT_RUN)
    try:
        tool = resolve_tool(item, None)
    except (ValueError, OSError, TypeError):  # bad config: claimed, never run
        tool = None
    if tool is None:
        return _fail(item_id, NOT_RESOLVED)
    # built here from config (not the live instance): close its MCP client after
    fresh_mcp = item.provenance.startswith("mcp:") and tool is not gate.live_tool(
        raw.payload.get("instance") or 0, item.provenance
    )
    approval = gate.Approval(item_id, item.args, None)
    timeout = float(raw.payload.get("timeout") or 30.0)
    timed_out = False
    future = None
    try:
        future = _stubs._TOOL_RUNNER.submit(tool.execute, **item.args)
        if future is None:
            result = ToolResult(tool_name=item.tool, content="", success=False)
        else:
            result = future.result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        timed_out = True
        future.cancel()
        result = ToolResult(tool_name=item.tool, content="", success=False)
    except Exception as exc:  # the tool's own failure, recorded as failed
        result = ToolResult(
            tool_name=item.tool, content=f"Tool execution error: {exc}", success=False
        )
    finally:
        if fresh_mcp:
            from openjarvis.tools.work_assistant_tools import close_mcp_clients

            close_mcp_clients([tool])
    gate.finish(approval, result, timed_out, future is None)
    return _with_store(lambda s: ap.get(s, item_id))


def _fail(item_id: str, detail: str) -> Optional[ap.WorkItem]:
    def go(store: ApprovalStore):
        ap.record(store, item_id, "failed", detail)
        return ap.get(store, item_id)

    return _with_store(go)
