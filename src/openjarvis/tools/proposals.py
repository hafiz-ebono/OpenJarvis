"""Write-approval gate (B4): outside-world writes run only after user approval.

Lifecycle, enforced by atomic conditional status updates in ``ApprovalStore``:

    ProposeTool.execute  -> pending      (the model can only do this)
    approve_by_reply     -> approved | denied   (only from pending, before TTL)
    run_approved         -> executed     (claimed BEFORE the inner tool runs)
    past expires_at      -> expired      (pending or approved, swept on use)

``approve_by_reply``, ``run_approved``, ``pending_proposals`` and
``format_pending`` are plain functions for the chat/terminal layer; they are
deliberately not tools, so the model cannot approve or execute anything.
Permission memory (``always_approve``) is never read or written.

Informed consent: the user must see ``format_pending`` (built only from the
stored descriptions) printed by the terminal layer directly, never retold by
the model. Only text the user typed may be passed to ``approve_by_reply``.

Failure rule: an action is claimed (approved -> executed) before it runs, so a
failed or raising inner tool leaves it ``executed`` with the failure in the
returned ``ToolResult``. It is never retried automatically; re-propose instead.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Optional

from openjarvis.core.types import ToolResult
from openjarvis.tools._stubs import BaseTool, ToolSpec
from openjarvis.tools.approval_store import (
    STATUS_APPROVED,
    STATUS_DENIED,
    STATUS_EXECUTED,
    STATUS_EXPIRED,
    STATUS_PENDING,
    TIER_HIGH,
    ApprovalStore,
    PendingAction,
)

PROPOSAL_TTL_HOURS = 24
MAX_INNER_DESCRIPTION = 300
_WRITE_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write(store: ApprovalStore, sql: str, args: tuple) -> Optional[int]:
    """Run one UPDATE and commit; rowcount, or None if the DB is busy/locked."""
    # ponytail: reaches into the store's connection; one conditional UPDATE is
    # the whole race guard (SQLite serialises writers, rowcount says who won).
    # Count via RETURNING rows, not rowcount: rowcount comes from
    # sqlite3_changes(), which is per connection, so another thread's statement
    # on a shared connection could clobber it. The lock keeps our rollback from
    # undoing another thread's uncommitted claim on that same connection.
    # Global lock; per-store lock if throughput ever matters.
    with _WRITE_LOCK:
        try:
            n = len(store._conn.execute(sql + " RETURNING id", args).fetchall())
            store._conn.commit()
            return n
        except sqlite3.OperationalError:
            store._conn.rollback()
            return None


def _transition(
    store: ApprovalStore, action_id: str, src: str, dst: str
) -> Optional[bool]:
    """Atomically move ``src`` -> ``dst`` if not past TTL. None means DB busy."""
    now = _now()
    n = _write(
        store,
        "UPDATE pending_actions SET status = ?, decision_at = ? "
        "WHERE id = ? AND status = ? AND expires_at > ?",
        (dst, now, action_id, src, now),
    )
    return None if n is None else n == 1


def _expire(store: ApprovalStore) -> None:
    """Mark pending AND approved rows past their TTL as expired (best effort)."""
    _write(
        store,
        "UPDATE pending_actions SET status = ? "
        "WHERE status IN (?, ?) AND expires_at <= ?",
        (STATUS_EXPIRED, STATUS_PENDING, STATUS_APPROVED, _now()),
    )


class ProposeTool(BaseTool):
    """Exposes a write tool as ``propose_<name>``: queues it, never runs it."""

    tool_id = "propose"

    def __init__(self, inner: BaseTool, store: ApprovalStore) -> None:
        self.inner = inner
        self._store = store

    @property
    def spec(self) -> ToolSpec:
        s = self.inner.spec
        return ToolSpec(
            name=f"propose_{s.name}",
            description=(
                f"PROPOSE (does not run) '{s.name}'; nothing happens until the "
                "user approves the returned proposal id. Tool: "
                f"{s.description[:MAX_INNER_DESCRIPTION]}"
            ),
            parameters=s.parameters,
            category="proposal",
        )

    def execute(self, **params: Any) -> ToolResult:
        name = self.inner.spec.name
        try:
            # ensure_ascii: the stored description (shown to the user as the
            # truth) can never carry bidi/zero-width/control characters; the
            # payload is json.loads(rendered), so values run unchanged.
            rendered = json.dumps(params, ensure_ascii=True, sort_keys=True)
        except (TypeError, ValueError) as exc:
            return ToolResult(
                tool_name=self.spec.name,
                success=False,
                content=f"Proposal rejected: parameters are not JSON ({exc}).",
            )
        # Agents may run tool calls in parallel threads; the store has one
        # shared connection, so queue under the same lock as every other write.
        with _WRITE_LOCK:
            action = self._store.queue_action(
                action_type=name,
                description=f"{name} {rendered}",
                payload=json.loads(rendered),
                permission_key=f"{name}:manual",
                tier=TIER_HIGH,
                ttl_hours=PROPOSAL_TTL_HOURS,
            )
        return ToolResult(
            tool_name=self.spec.name,
            content=(
                f"Proposal {action.id} queued, NOT executed: {name} {rendered}. "
                f"The user must reply 'yes {action.id}' to run it "
                f"(expires in {PROPOSAL_TTL_HOURS}h)."
            ),
            metadata={"action_id": action.id, "status": action.status},
        )


def wrap_write_tools(
    tools: list[BaseTool],
    write_names: set[str],
    store: ApprovalStore,
    *,
    interactive: bool,
) -> list[BaseTool]:
    """Read tools as-is; write tools as ProposeTool, dropped if not interactive."""
    out: list[BaseTool] = []
    for tool in tools:
        if tool.spec.name not in write_names:
            out.append(tool)
        elif interactive:
            out.append(ProposeTool(tool, store))
    return out


def pending_proposals(store: ApprovalStore) -> list[PendingAction]:
    """Unexpired pending proposals, straight from the store."""
    _expire(store)
    return store.list_pending()


def format_pending(store: ApprovalStore) -> str:
    """User-facing listing built only from stored descriptions (not model text)."""
    actions = pending_proposals(store)
    if not actions:
        return "No pending proposals."
    lines = [f"{len(actions)} pending proposal(s); reply 'yes <id>' or 'no <id>':"]
    lines += [f"[{a.id}] {a.description} (expires {a.expires_at})" for a in actions]
    return "\n".join(lines)


_DECISION_RE = re.compile(
    r"\b(?:(?P<d1>yes|no)\s+(?P<id1>[0-9a-f]{12})"
    r"|(?P<id2>[0-9a-f]{12})\s+(?P<d2>yes|no))\b",
    re.IGNORECASE,
)
_FILLER_RE = re.compile(r"(?:[\s,;.!]|\band\b)*", re.IGNORECASE)


def approve_by_reply(text: str, store: ApprovalStore) -> list[dict]:
    """Apply a typed reply of yes/no decisions to pending, unexpired proposals.

    ONLY pass text the user typed. The reply must consist solely of
    ``yes <id>`` / ``no <id>`` / ``<id> yes`` / ``<id> no`` tokens (brackets,
    commas, ``and`` allowed); any other word ("always", "all", prose, a pasted
    listing or tool output) makes the whole reply count for nothing. An id given
    both yes and no is left pending and reported ``{"id", "ignored":
    "conflicting"}``; a busy DB is reported ``{"id", "ignored": "busy"}``.
    Unknown, non-pending and expired ids are silently ignored.
    """
    text = re.sub(r"[\[\]{}()]", " ", text)
    if not _FILLER_RE.fullmatch(_DECISION_RE.sub(" ", text)):
        return []
    decisions: dict[str, set[bool]] = {}
    for m in _DECISION_RE.finditer(text):
        action_id = (m.group("id1") or m.group("id2")).lower()
        yes = (m.group("d1") or m.group("d2")).lower() == "yes"
        decisions.setdefault(action_id, set()).add(yes)

    processed: list[dict] = []
    for action_id, votes in decisions.items():
        if len(votes) > 1:
            if store.get_action(action_id) is not None:
                processed.append({"id": action_id, "ignored": "conflicting"})
            continue
        (approved,) = votes
        dst = STATUS_APPROVED if approved else STATUS_DENIED
        moved = _transition(store, action_id, STATUS_PENDING, dst)
        if moved is None:
            processed.append({"id": action_id, "ignored": "busy"})
        elif moved:
            processed.append({"id": action_id, "approved": approved})
    return processed


def run_approved(
    store: ApprovalStore, write_tools: dict[str, BaseTool]
) -> list[ToolResult]:
    """Run each approved, unexpired action whose type is in ``write_tools``, once.

    Expired rows are first marked ``expired``. Actions of an unknown type keep
    ``approved``. If the DB is busy the action is skipped (still ``approved``)
    and its tool is not run.
    """
    _expire(store)
    results: list[ToolResult] = []
    for action in store.list_approved():
        tool = write_tools.get(action.action_type)
        if tool is None:
            continue
        if not _transition(store, action.id, STATUS_APPROVED, STATUS_EXECUTED):
            continue  # expired, busy, or another caller claimed it
        try:
            result = tool.execute(**action.payload)
        except Exception as exc:  # recorded, never retried
            result = ToolResult(
                tool_name=action.action_type,
                success=False,
                content=f"Approved action {action.id} failed: {exc}",
            )
        result.metadata["action_id"] = action.id
        result.metadata["description"] = action.description
        results.append(result)
    return results


__all__ = [
    "ProposeTool",
    "approve_by_reply",
    "format_pending",
    "pending_proposals",
    "run_approved",
    "wrap_write_tools",
]
