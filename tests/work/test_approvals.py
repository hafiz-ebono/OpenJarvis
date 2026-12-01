import os
import sqlite3
import stat
import threading
from datetime import datetime, timedelta, timezone

import pytest

from openjarvis.tools.approval_store import ApprovalStore
from openjarvis.work import approvals as ap

BUILTIN = "openjarvis.tools.file_write:FileWriteTool"


@pytest.fixture
def s(work_on):
    store = ap.work_store()
    yield store
    store.close()


def _q(s, **kw):
    return ap.queue(s, "file_write", BUILTIN, {"a": 1}, timeout=30, **kw)


def _sql(s, sql, args=()):
    s._conn.execute(sql, args)
    s._conn.commit()


def _ago(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


def test_db_is_owner_only(s):
    assert stat.S_IMODE(os.stat(s._db_path).st_mode) == 0o600


def test_queue_shows_exact_args(s):
    item = ap.queue(s, "file_write", BUILTIN, {"b": 1, "a": "x"}, timeout=30)
    assert item.description == 'file_write {"a": "x", "b": 1}'
    assert item.state == "waiting" and item.id.startswith("w-")
    m = ap.queue(s, "move_card", "mcp:trello:move_card", {"id": "c"}, timeout=30)
    assert m.description.startswith("move_card (mcp:trello) ")


def test_queue_extra_and_unobserved(s):
    item = _q(s, extra="EXTRA", unobserved=True)
    assert "EXTRA" in item.description and "unobserved" in item.description


def test_queue_dedupes_identical_pending(s):
    a, b = _q(s), _q(s)
    assert a.id == b.id and len(ap.list_pending(s)) == 1
    ap.queue(s, "file_write", BUILTIN, {"a": 2}, timeout=30)
    assert len(ap.list_pending(s)) == 2


def test_decide_only_from_pending(s):
    i = _q(s).id
    assert ap.decide(s, i, True) == (True, "approved")
    assert ap.decide(s, i, True) == (False, "approved")
    assert ap.decide(s, i, False) == (False, "approved")
    j = ap.queue(s, "file_write", BUILTIN, {"a": 9}, timeout=30).id
    assert ap.decide(s, j, False) == (True, "rejected")
    assert ap.decide(s, j, True) == (False, "rejected")


def test_approve_after_executed_changes_nothing(s):
    i = _q(s).id
    ap.decide(s, i, True)
    assert ap.claim(s, i)
    assert ap.decide(s, i, True) == (False, "running")
    assert ap.decide(s, i, False) == (False, "running")


def test_expired_cannot_be_decided_or_claimed(s):
    i = _q(s).id
    _sql(s, "UPDATE pending_actions SET expires_at=?", (_ago(hours=1),))
    assert ap.decide(s, i, True) == (False, "expired")
    j = ap.queue(s, "file_write", BUILTIN, {"a": 5}, timeout=30).id
    assert ap.decide(s, j, True) == (True, "approved")
    _sql(
        s, "UPDATE pending_actions SET expires_at=? WHERE id=?", (_ago(hours=1), j[2:])
    )
    assert ap.claim(s, j) is False
    assert ap.get(s, j).state == "expired"


def test_claim_is_once_only_across_threads(s):
    i = _q(s).id
    ap.decide(s, i, True)
    start, wins, errs = threading.Barrier(20), [], []

    def run():
        st = ap.work_store()
        try:
            start.wait()
            wins.append(ap.claim(st, i))
        except Exception as exc:  # pragma: no cover
            errs.append(exc)
        finally:
            st.close()

    ts = [threading.Thread(target=run) for _ in range(20)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs and wins.count(True) == 1 and len(wins) == 20


def test_claim_requires_approved(s):
    i = _q(s).id
    assert ap.claim(s, i) is False
    ap.decide(s, i, True)
    assert ap.claim(s, i) is True and ap.claim(s, i) is False


def test_record_is_insert_only_and_states(s):
    i = _q(s).id
    ap.decide(s, i, True)
    ap.claim(s, i)
    assert ap.get(s, i).state == "running"
    ap.record(s, i, "failed", "boom")
    ap.record(s, i, "done", "later")
    got = ap.get(s, i)
    assert (got.state, got.detail) == ("failed", "boom")


def test_running_too_long_reads_unknown(s):
    i = _q(s).id
    ap.decide(s, i, True)
    ap.claim(s, i)
    _sql(s, "UPDATE pending_actions SET decision_at=?", (_ago(minutes=10),))
    assert ap.get(s, i).state == "unknown"


def test_list_approved_older_than(s):
    i = _q(s).id
    ap.decide(s, i, True)
    assert ap.list_approved(s, 60) == []
    _sql(s, "UPDATE pending_actions SET decision_at=?", (_ago(seconds=120),))
    assert [x.id for x in ap.list_approved(s, 60)] == [i]


def test_busy_db_returns_none(s, tmp_path):
    i = _q(s).id
    s._conn.execute("PRAGMA busy_timeout=0")
    other = sqlite3.connect(s._db_path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        assert ap.decide(s, i, True) is None
        assert ap.claim(s, i) is False
    finally:
        other.execute("ROLLBACK")
        other.close()
    assert ap.decide(s, i, True) == (True, "approved")


def test_upstream_store_untouched(tmp_path):
    st = ApprovalStore(str(tmp_path / "plain.db"))
    names = {
        r[0]
        for r in st._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    st.close()
    assert "work_outcomes" not in names
