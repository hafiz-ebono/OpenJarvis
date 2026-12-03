"""Work approvals store: queue, decide, and claim a call exactly once.

Items live in the upstream ``ApprovalStore`` (``work_approvals.db``); outcomes
go in a side table of the same file. Every state change is one conditional
UPDATE, so SQLite decides who wins: a second approve, an approve after reject
or after it ran, and a second claim all change nothing.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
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
    ApprovalStore,
    PendingAction,
)
from openjarvis.work import activity

_WRITE_LOCK = threading.Lock()
UNOBSERVED_NOTE = (
    "(runs unobserved, with a full shell and full access to this machine; "
    "it can act without further clicks)"
)
_UNKNOWN_AFTER_EXTRA = 60.0
_OPEN_TRIES = 20
_RECORD_TRIES = 5


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _write(
    store: ApprovalStore, sql: str, args: tuple, *, returning: bool = True
) -> Optional[list]:
    """Run one write and commit; the changed ids, or None if the DB is busy.

    Without ``returning`` the ids are unknown: one ``None`` per changed row.
    """
    # ponytail: reaches into the store's connection; one conditional UPDATE is
    # the whole race guard (SQLite serialises writers, rowcount says who won).
    # Count via RETURNING rows, not rowcount: rowcount comes from
    # sqlite3_changes(), which is per connection, so another thread's statement
    # on a shared connection could clobber it. The lock keeps our rollback from
    # undoing another thread's uncommitted claim on that same connection.
    # Global lock; per-store lock if throughput ever matters.
    with _WRITE_LOCK:
        try:
            if returning:
                rows = store._conn.execute(sql + " RETURNING id", args).fetchall()
                ids = [r[0] for r in rows]
            else:  # upstream store: no SQLite >= 3.35 needed with work mode off
                ids = [None] * store._conn.execute(sql, args).rowcount
            store._conn.commit()
            return ids
        except sqlite3.OperationalError:
            store._conn.rollback()
            return None


# Work rows have tier "work", written only by queue(); tool-call parameters
# never choose a row's tier here, so the marker cannot be forged from them.
WORK_TIER = "work"
# Each side only touches its own rows (``work`` selects which).
_IS_WORK = "(tier = 'work') = ?"


def transition(
    store: ApprovalStore, action_id: str, src: str, dst: str, *, work: bool = False
) -> Optional[bool]:
    """Atomically move ``src`` -> ``dst`` if not past TTL. None means DB busy."""
    now = _now()
    n = _write(
        store,
        "UPDATE pending_actions SET status = ?, decision_at = ? "
        f"WHERE id = ? AND status = ? AND expires_at > ? AND {_IS_WORK}",
        (dst, now, action_id, src, now, int(work)),
        returning=work,
    )
    if n and work and dst == STATUS_EXPIRED:
        _log(store, "system", "Expired", action_id)
    return None if n is None else len(n) == 1


def expire(store: ApprovalStore) -> None:
    """Mark pending AND approved rows past their TTL as expired (best effort)."""
    for raw in (
        _write(
            store,
            "UPDATE pending_actions SET status = ? "
            "WHERE status IN (?, ?) AND expires_at <= ?",
            (STATUS_EXPIRED, STATUS_PENDING, STATUS_APPROVED, _now()),
        )
        or []
    ):
        _log(store, "system", "Expired", raw)


def _log(store: ApprovalStore, who, what: str, raw: str, note: str = "") -> None:
    """One activity line naming the tool and item, never its args or detail."""
    try:  # this read exists only for the line: it must not fail the change
        a = store.get_action(raw)
    except sqlite3.Error as exc:
        logging.getLogger(__name__).warning("work activity not recorded: %s", exc)
        return
    if _is_work(a):
        activity.log(who, "approval", f"{what}: {a.action_type} (w-{raw}){note}")


def work_store() -> ApprovalStore:
    """Open the work approvals DB, created and kept owner-only (0600)."""
    path = get_config_dir() / "work_approvals.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise PermissionError(f"refusing work approvals db {path}: {exc}") from None
    try:
        if os.fstat(fd).st_uid != os.geteuid():
            raise PermissionError(f"refusing work approvals db {path}: not yours")
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    # The first open of a new file switches it to WAL, which answers BUSY
    # without waiting when another process does the same: retry briefly.
    for attempt in range(_OPEN_TRIES):
        try:
            store = ApprovalStore(str(path))
            break
        except sqlite3.OperationalError:
            if attempt == _OPEN_TRIES - 1:
                raise
            time.sleep(0.05)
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


def _is_work(a: Optional[PendingAction]) -> bool:
    return a is not None and a.tier == WORK_TIER


def get(store: ApprovalStore, item_id: str) -> Optional[WorkItem]:
    # ponytail: reads share the connection without _WRITE_LOCK; a lock here
    # would need to be re-entrant (decide calls get). Add if torn reads show up.
    a = store.get_action(_raw(item_id))
    return _item(store, a) if _is_work(a) else None


def list_pending(store: ApprovalStore) -> list[WorkItem]:
    expire(store)
    return [_item(store, a) for a in store.list_pending() if _is_work(a)]


def list_approved(store: ApprovalStore, older_than: float) -> list[WorkItem]:
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=older_than)
    return [
        _item(store, a)
        for a in store.list_approved()
        if _is_work(a)
        and datetime.fromisoformat(a.decision_at or a.created_at) <= cutoff
    ]


def queue(
    store: ApprovalStore,
    tool: str,
    provenance: str,
    args: dict,
    *,
    timeout: float,
    instance: Optional[str] = None,
    unobserved: bool = False,
    extra: str = "",
) -> WorkItem:
    canon = json.dumps(args, sort_keys=True, ensure_ascii=True)
    if provenance.startswith("mcp:"):
        desc = f"{tool} (mcp:{provenance.split(':')[1]}) {canon}"
    else:
        desc = f"{tool} {canon}"
    if extra:
        desc += f" {extra}"
    if unobserved:
        desc += f" {UNOBSERVED_NOTE}"
    for a in store.list_pending():
        # reuse only a card that shows and runs exactly the same thing
        if (
            _is_work(a)
            and a.action_type == tool
            and a.permission_key == provenance
            and a.description == desc
            and a.payload.get("timeout") == timeout
            and a.payload.get("instance") == instance
        ):
            return _item(store, a)
    payload = {
        "tool": tool,
        "provenance": provenance,
        "args": args,
        "timeout": timeout,
        "instance": instance,
    }
    a = store.queue_action(tool, desc, payload, provenance, WORK_TIER)
    activity.log("assistant", "approval", f"Asked to run: {tool} (w-{a.id})")
    return _item(store, a)


def decide(
    store: ApprovalStore, item_id: str, approve: bool
) -> Optional[tuple[bool, str]]:
    raw = _raw(item_id)
    expire(store)
    dst = STATUS_APPROVED if approve else STATUS_DENIED
    ok = transition(store, raw, STATUS_PENDING, dst, work=True)
    if ok is None:
        return None
    if ok:
        _log(store, "user", "Approved" if approve else "Rejected", raw)
    item = get(store, raw)
    return ok, item.state if item else "missing"


def claim(store: ApprovalStore, item_id: str) -> bool:
    """approved -> executed, once. Busy or lost race -> False."""
    moved = transition(
        store, _raw(item_id), STATUS_APPROVED, STATUS_EXECUTED, work=True
    )
    return moved is True


def record(
    store: ApprovalStore,
    item_id: str,
    outcome: Literal["done", "failed", "unknown"],
    detail: str,
) -> bool:
    """Store the outcome once. False: the DB stayed busy (nothing written)."""
    what, note = _OUTCOME_TEXT[outcome]  # a bad outcome fails before the write
    ids = _write(
        store,
        "INSERT OR IGNORE INTO work_outcomes (id, outcome, detail, finished_at) "
        "SELECT id, ?, ?, ? FROM pending_actions "
        f"WHERE id = ? AND status = ? AND {_IS_WORK}",
        (outcome, detail, _now(), _raw(item_id), STATUS_EXECUTED, 1),
    )
    if ids is None:
        return False
    for raw in ids:  # empty when already recorded: logged once
        _log(store, "system", what, raw, note)
    return True


_OUTCOME_TEXT = {
    "done": ("Done", ""),
    "failed": ("Failed", ""),
    "unknown": (
        "Outcome unknown",
        "; check the outside system before trying again",
    ),
}


def record_retrying(
    store: ApprovalStore,
    item_id: str,
    outcome: Literal["done", "failed", "unknown"],
    detail: str,
) -> bool:
    """``record``, retried while the DB is busy (an outcome must not be lost)."""
    for attempt in range(_RECORD_TRIES):
        if record(store, item_id, outcome, detail):
            return True
        if attempt < _RECORD_TRIES - 1:
            time.sleep(0.2)
    return False
