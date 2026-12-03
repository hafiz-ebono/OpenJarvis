import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from openjarvis.tools.approval_store import STATUS_EXPIRED, STATUS_PENDING
from openjarvis.work import activity
from openjarvis.work import approvals as ap
from openjarvis.work.policy import WorkModeError

BUILTIN = "openjarvis.tools.file_write:FileWriteTool"


@pytest.fixture
def s(work_on):
    store = ap.work_store()
    yield store
    store.close()


def _q(s, args=None):
    return ap.queue(s, "file_write", BUILTIN, args or {"a": 1}, timeout=30)


def _lines(who=None):
    return [r for r in activity.recent() if who is None or r["who"] == who]


def _past(s, raw_id):
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    s._conn.execute(
        "UPDATE pending_actions SET expires_at = ? WHERE id = ?", (past, raw_id)
    )
    s._conn.commit()


def test_queue_logs_once_decide_logs_user(s):
    item = _q(s)
    assert _q(s).id == item.id
    queued = _lines("assistant")
    assert len(queued) == 1 and queued[0]["kind"] == "approval"
    assert "file_write" in queued[0]["text"] and item.id in queued[0]["text"]
    assert '"a": 1' not in queued[0]["text"]
    assert ap.decide(s, item.id, True) == (True, "approved")
    assert len(_lines("user")) == 1
    assert ap.decide(s, item.id, True) == (False, "approved")
    assert len(_lines("user")) == 1
    assert len(_lines()) == 2


def test_outcomes_logged_once(s):
    for outcome in ("done", "failed", "unknown"):
        item = _q(s, {"o": outcome})
        ap.decide(s, item.id, True)
        assert ap.claim(s, item.id)
        before = len(_lines("system"))
        assert ap.record(s, item.id, outcome, "secret detail")
        assert ap.record(s, item.id, outcome, "secret detail")
        new = _lines("system")[: len(_lines("system")) - before]
        assert len(new) == 1 and item.id in new[0]["text"]
        assert "secret detail" not in new[0]["text"]
    unknown = _lines("system")[0]["text"]
    assert "check the outside system before trying again" in unknown


def test_expire_logs_each_expired(s):
    a, b = _q(s, {"x": 1}), _q(s, {"x": 2})
    upstream = s.queue_action("file_write", "d", {}, BUILTIN, "auto")
    for item_id in (ap._raw(a.id), ap._raw(b.id), upstream.id):
        _past(s, item_id)
    ap.expire(s)
    expired = _lines("system")
    assert len(expired) == 2
    texts = " ".join(r["text"] for r in expired)
    assert a.id in texts and b.id in texts
    ap.expire(s)
    s.expire_stale()
    assert len(_lines("system")) == 2


def test_approve_works_with_broken_activity_db(s, tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "db_path", lambda: tmp_path)
    item = _q(s)
    assert ap.decide(s, item.id, True) == (True, "approved")
    assert ap.claim(s, item.id)
    assert ap.record(s, item.id, "done", "ok")
    assert ap.get(s, item.id).state == "done"


def test_activity_lookup_error_never_fails_record(s, monkeypatch):
    item = _q(s)
    ap.decide(s, item.id, True)
    assert ap.claim(s, item.id)

    def busy(_id):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(s, "get_action", busy)
    assert ap.record(s, item.id, "done", "ok")
    row = s._conn.execute(
        "SELECT outcome FROM work_outcomes WHERE id = ?", (ap._raw(item.id),)
    ).fetchone()
    assert row == ("done",)


def test_transition_to_expired_logs(s):
    item = _q(s)
    raw = ap._raw(item.id)
    assert ap.transition(s, raw, STATUS_PENDING, STATUS_EXPIRED, work=True)
    assert not ap.transition(s, raw, STATUS_PENDING, STATUS_EXPIRED, work=True)
    expired = _lines("system")
    assert len(expired) == 1 and expired[0]["text"].startswith("Expired")
    assert item.id in expired[0]["text"]


def test_work_mode_error_in_logging_propagates_after_commit(s, monkeypatch):
    item = _q(s)

    def unreadable():
        raise WorkModeError("unreadable")

    monkeypatch.setattr(activity, "work_mode", unreadable)
    with pytest.raises(WorkModeError):
        ap.decide(s, item.id, True)
    assert ap.get(s, item.id).state == "approved"


def test_approval_activity_off(work_off):
    store = ap.work_store()
    try:
        item = _q(store)
        ap.decide(store, item.id, True)
        ap.claim(store, item.id)
        ap.record(store, item.id, "done", "ok")
    finally:
        store.close()
    assert not activity.db_path().exists()
