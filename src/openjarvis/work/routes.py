"""Approval routes for work mode, and the status guard for every approval.

``decide`` backs the upstream approve/deny routes: an item moves only from
pending, once, and only before it expires (work mode or not). ``w-`` ids go to
the work store; the rest stay in the upstream store.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from openjarvis.tools.approval_store import (
    STATUS_APPROVED,
    STATUS_DENIED,
    STATUS_PENDING,
    ApprovalStore,
)
from openjarvis.work import activity, gate, runner, sources, tasks
from openjarvis.work import approvals as ap
from openjarvis.work.policy import WorkModeError, work_mode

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
    }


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
    """Work mode only: the status route (after ``/pending``) and a restart sweep."""
    if not work_mode():
        return
    app.include_router(router)
    runner.sweep_approved()
