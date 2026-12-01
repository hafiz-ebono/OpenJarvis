"""Work approvals store: queue, decide, and claim a call exactly once.

Items live in the upstream ``ApprovalStore`` (``work_approvals.db``); outcomes
go in a side table of the same file. Every state change is one conditional
UPDATE, so SQLite decides who wins: a second approve, an approve after reject
or after it ran, and a second claim all change nothing.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from openjarvis.core.paths import get_config_dir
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

_WRITE_LOCK = threading.Lock()
UNOBSERVED_NOTE = (
    "(runs unobserved, with a full shell and full access to this machine; "
    "it can act without further clicks)"
)
_UNKNOWN_AFTER_EXTRA = 60.0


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


def transition(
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


def expire(store: ApprovalStore) -> None:
    """Mark pending AND approved rows past their TTL as expired (best effort)."""
    _write(
        store,
        "UPDATE pending_actions SET status = ? "
        "WHERE status IN (?, ?) AND expires_at <= ?",
        (STATUS_EXPIRED, STATUS_PENDING, STATUS_APPROVED, _now()),
    )


def work_store() -> ApprovalStore:
    """Open the work approvals DB, created and kept owner-only (0600)."""
    path = get_config_dir() / "work_approvals.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    os.chmod(path, 0o600)
    store = ApprovalStore(str(path))
    store._conn.execute("PRAGMA busy_timeout=5000")
    store._conn.execute(
        "CREATE TABLE IF NOT EXISTS work_outcomes (id TEXT PRIMARY KEY, "
        "outcome TEXT, detail TEXT, finished_at TEXT)"
    )
    store._conn.commit()
    return store


@dataclass(frozen=True)
class WorkItem:
    id: str
    tool: str
    provenance: str
    args: dict
    description: str
    state: str
    detail: str
    created_at: str


def _raw(item_id: str) -> str:
    return item_id[2:] if item_id.startswith("w-") else item_id


def _item(store: ApprovalStore, a: PendingAction) -> WorkItem:
    row = store._conn.execute(
        "SELECT outcome, detail FROM work_outcomes WHERE id = ?", (a.id,)
    ).fetchone()
    now = datetime.now(timezone.utc)
    detail = ""
    if a.status == STATUS_PENDING:
        state = "expired" if a.expires_at <= now.isoformat() else "waiting"
    elif a.status == STATUS_APPROVED:
        state = "expired" if a.expires_at <= now.isoformat() else "approved"
    elif a.status == STATUS_DENIED:
        state = "rejected"
    elif a.status == STATUS_EXECUTED:
        if row:
            state, detail = row
        else:
            limit = float(a.payload.get("timeout", 0)) + _UNKNOWN_AFTER_EXTRA
            claimed = datetime.fromisoformat(a.decision_at or a.created_at)
            late = now - claimed > timedelta(seconds=limit)
            state = "unknown" if late else "running"
    else:
        state = a.status
    return WorkItem(
        id="w-" + a.id,
        tool=a.action_type,
        provenance=a.permission_key,
        args=a.payload.get("args", {}),
        description=a.description,
        state=state,
        detail=detail or "",
        created_at=a.created_at,
    )


def get(store: ApprovalStore, item_id: str) -> Optional[WorkItem]:
    a = store.get_action(_raw(item_id))
    return _item(store, a) if a else None


def list_pending(store: ApprovalStore) -> list[WorkItem]:
    expire(store)
    return [_item(store, a) for a in store.list_pending()]


def list_approved(store: ApprovalStore, older_than: float) -> list[WorkItem]:
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than)
    return [
        _item(store, a)
        for a in store.list_approved()
        if datetime.fromisoformat(a.decision_at or a.created_at) <= cutoff
    ]


def queue(
    store: ApprovalStore,
    tool: str,
    provenance: str,
    args: dict,
    *,
    timeout: float,
    instance: Optional[int] = None,
    unobserved: bool = False,
    extra: str = "",
) -> WorkItem:
    canon = json.dumps(args, sort_keys=True, ensure_ascii=True)
    for a in store.list_pending():
        if (
            a.action_type == tool
            and a.permission_key == provenance
            and json.dumps(a.payload.get("args"), sort_keys=True, ensure_ascii=True)
            == canon
        ):
            return _item(store, a)
    if provenance.startswith("mcp:"):
        desc = f"{tool} (mcp:{provenance.split(':')[1]}) {canon}"
    else:
        desc = f"{tool} {canon}"
    if extra:
        desc += f" {extra}"
    if unobserved:
        desc += f" {UNOBSERVED_NOTE}"
    payload = {
        "tool": tool,
        "provenance": provenance,
        "args": args,
        "timeout": timeout,
        "instance": instance,
    }
    return _item(store, store.queue_action(tool, desc, payload, provenance, TIER_HIGH))


def decide(
    store: ApprovalStore, item_id: str, approve: bool
) -> Optional[tuple[bool, str]]:
    raw = _raw(item_id)
    expire(store)
    dst = STATUS_APPROVED if approve else STATUS_DENIED
    ok = transition(store, raw, STATUS_PENDING, dst)
    if ok is None:
        return None
    item = get(store, raw)
    return ok, item.state if item else "missing"


def claim(store: ApprovalStore, item_id: str) -> bool:
    """approved -> executed, once. Busy or lost race -> False."""
    return transition(store, _raw(item_id), STATUS_APPROVED, STATUS_EXECUTED) is True


def record(
    store: ApprovalStore,
    item_id: str,
    outcome: Literal["done", "failed", "unknown"],
    detail: str,
) -> None:
    _write(
        store,
        "INSERT OR IGNORE INTO work_outcomes (id, outcome, detail, finished_at) "
        "VALUES (?, ?, ?, ?)",
        (_raw(item_id), outcome, detail, _now()),
    )
