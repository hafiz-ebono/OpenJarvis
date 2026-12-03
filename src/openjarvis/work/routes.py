"""Approval routes for work mode, and the status guard for every approval.

``decide`` backs the upstream approve/deny routes: an item moves only from
pending, once, and only before it expires (work mode or not). ``w-`` ids go to
the work store; the rest stay in the upstream store.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from openjarvis.core.events import EventType
from openjarvis.tools.approval_store import (
    STATUS_APPROVED,
    STATUS_DENIED,
    STATUS_PENDING,
    ApprovalStore,
)
from openjarvis.work import activity, brief, gate, runner, sources, tasks
from openjarvis.work import approvals as ap
from openjarvis.work.policy import WorkModeError, refusal_response, work_mode

router = APIRouter()
_BUSY = "Approvals are busy, try again."


def decide(store: ApprovalStore, action_id: str, *, approve: bool) -> dict[str, Any]:
    """200 body, or HTTPException 404 (unknown), 409 (not pending), 503 (busy)."""
    if action_id.startswith("w-"):
        try:
            res = runner.decide_and_schedule(action_id, approve)
        except runner.StoreBusy:
            raise HTTPException(status_code=503, detail=_BUSY) from None
        if res is None:
            raise HTTPException(status_code=404, detail="Action not found")
        changed, state = res
    else:
        store.expire_stale()
        if store.get_action(action_id) is None:
            raise HTTPException(status_code=404, detail="Action not found")
        dst = STATUS_APPROVED if approve else STATUS_DENIED
        changed = ap.transition(store, action_id, STATUS_PENDING, dst)
        if changed is None:
            raise HTTPException(status_code=503, detail=_BUSY)
        action = store.get_action(action_id)
        state = action.status if action else "missing"
    if not changed:
        raise HTTPException(status_code=409, detail={"id": action_id, "status": state})
    return {"status": "approved" if approve else "denied", "id": action_id}


@router.get("/v1/approvals/{item_id}")
async def approval_status(item_id: str) -> dict[str, Any]:
    if item_id.startswith("w-"):
        out = runner.status(item_id)
    else:
        from openjarvis.server.approval_routes import _get_store

        a = _get_store().get_action(item_id)
        out = a and {
            "id": a.id,
            "state": a.status,
            "description": a.description,
            "detail": "",
        }
    if out is None:
        raise HTTPException(status_code=404, detail="Action not found")
    return out


@router.get("/v1/work/state")
def work_state(request: Request) -> dict[str, Any]:
    """Work page state: the task agent, newest activity, items a person waits on."""
    if not work_mode():  # before recent(), which creates the activity DB
        raise HTTPException(status_code=404, detail="Not found")
    manager = getattr(request.app.state, "agent_manager", None)
    return {
        "agent_id": tasks.work_agent_id(manager) if manager else None,
        "wait_seconds": int(gate.WAIT_SECONDS),
        "activity": activity.recent(50),
        "waiting": [
            {"id": i, "until": datetime.fromtimestamp(t, timezone.utc).isoformat()}
            for i, t in gate.waiting_items().items()
        ],
        "brief": brief.brief_view(),
    }


def _not_found() -> HTTPException:
    return HTTPException(status_code=404, detail="Not found")


def _click_brief() -> brief.Brief:
    if not work_mode():
        raise _not_found()
    from openjarvis.core.config import load_config

    return brief.run_brief(load_config(), trigger="click")


@router.post("/v1/work/brief")
async def work_brief_run() -> Any:
    """Run the brief now (a person clicked); 409 while one is running."""
    try:  # config reads happen in the thread too, off the event loop
        result = await asyncio.to_thread(_click_brief)
    except brief.BriefBusy:
        raise HTTPException(status_code=409, detail="A brief is already running")
    except WorkModeError as exc:
        return refusal_response(exc)
    return result.to_dict()


class _Schedule(BaseModel):
    daily_at: Optional[str]


@router.put("/v1/work/brief/schedule")
def work_brief_schedule(body: _Schedule) -> Any:
    """Set (``"HH:MM"``, local time) or clear (null) the daily brief time."""
    try:
        if not work_mode():
            raise _not_found()
        daily_at = brief.parse_daily_at(body.daily_at)
        brief.update_state(daily_at=daily_at)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except WorkModeError as exc:
        return refusal_response(exc)
    return {"daily_at": daily_at}


@router.get("/v1/work/sources")
def work_sources() -> dict[str, Any]:
    """Health of every work source; an invalid sources file is a 500 with its
    message (shown on the Work page), never a fallback."""
    try:
        health = sources.source_health()  # [] with work mode off
    except WorkModeError as exc:
        raise HTTPException(status_code=500, detail=exc.message) from None
    return {"sources": [asdict(h) for h in health]}


def mount(app: Any) -> None:
    """Work mode only: the work routes (after ``/pending``), a restart sweep
    and the daily brief clock, started when the server starts."""
    if not work_mode():
        return
    app.include_router(router)
    runner.sweep_approved()
    # FastAPI keeps startup handlers on the router (app.add_event_handler is gone).
    app.router.add_event_handler("startup", brief.start_clock)
    bus = getattr(app.state, "bus", None)
    if bus is not None:  # memory saves are listed in activity
        bus.subscribe(EventType.TOOL_CALL_END, brief.on_tool_end)
