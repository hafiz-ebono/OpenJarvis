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


def test_dedupe_keeps_warnings_and_run_parameters(s):
    plain = _q(s)
    risky = _q(s, unobserved=True)
    assert risky.id != plain.id and "unobserved" in risky.description
    assert _q(s, unobserved=True).id == risky.id
    assert _q(s, extra="X").id not in (plain.id, risky.id)
    other_timeout = ap.queue(s, "file_write", BUILTIN, {"a": 1}, timeout=99)
    other_instance = ap.queue(
        s, "file_write", BUILTIN, {"a": 1}, timeout=30, instance=7
    )
    assert len({plain.id, other_timeout.id, other_instance.id}) == 3


def _proposal(s, hexid="abcdef012345"):
    from openjarvis.tools.approval_store import TIER_HIGH

    a = s.queue_action(
        "file_write", "file_write {}", {}, "file_write:manual", TIER_HIGH
    )
    return a.id


def test_chat_reply_cannot_approve_or_run_work_item(s):
    from openjarvis.tools.proposals import approve_by_reply, run_approved

    i = _q(s).id
    raw = i[2:]
    assert approve_by_reply(f"yes {raw}", s) == []
    assert ap.get(s, i).state == "waiting"
    ap.decide(s, i, True)

    class Tool:
        ran = 0

        def execute(self, **kw):
            Tool.ran += 1

    assert run_approved(s, {"file_write": Tool()}) == [] and Tool.ran == 0
    assert ap.get(s, i).state == "approved"


def test_work_ignores_proposal_rows(s):
    from openjarvis.tools.proposals import approve_by_reply, pending_proposals

    p = _proposal(s)
    assert ap.list_pending(s) == [] and ap.get(s, p) is None
    assert ap.decide(s, p, True) == (False, "missing")
    w = _q(s)
    assert [a.id for a in pending_proposals(s)] == [p]
    assert approve_by_reply(f"yes {p}", s) == [{"id": p, "approved": True}]
    assert ap.claim(s, p) is False and ap.list_approved(s, 0) == []
    ap.record(s, p, "done", "x")
    assert s._conn.execute("SELECT COUNT(*) FROM work_outcomes").fetchone()[0] == 0
    assert ap.get(s, w.id).state == "waiting"


def test_record_only_for_executed_item(s):
    i = _q(s).id
    ap.record(s, i, "done", "early")
    ap.decide(s, i, True)
    ap.record(s, i, "done", "early")
    assert s._conn.execute("SELECT COUNT(*) FROM work_outcomes").fetchone()[0] == 0
    ap.claim(s, i)
    ap.record(s, i, "done", "ok")
    assert ap.get(s, i).state == "done"


def test_claim_is_once_only_across_processes(s, tmp_path):
    import subprocess
    import sys
    import time

    i = _q(s).id
    ap.decide(s, i, True)
    go = tmp_path / "go"
    code = (
        "import sys,os,time\n"
        "from openjarvis.work import approvals as ap\n"
        "st=ap.work_store()\n"
        "while not os.path.exists(sys.argv[2]): time.sleep(0.001)\n"
        "print(ap.claim(st, sys.argv[1]))\n"
    )
    ps = [
        subprocess.Popen(
            [sys.executable, "-c", code, i, str(go)],
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(4)
    ]
    time.sleep(1.5)
    go.write_text("")
    outs = [p.communicate(timeout=60)[0].strip() for p in ps]
    assert sorted(outs) == ["False", "False", "False", "True"]


def test_symlinked_db_refused(work_on, tmp_path):
    (tmp_path / "elsewhere.db").write_bytes(b"")
    (tmp_path / "work_approvals.db").symlink_to(tmp_path / "elsewhere.db")
    with pytest.raises(PermissionError):
        ap.work_store()


def test_db_owned_by_someone_else_refused(work_on, monkeypatch):
    other = os.geteuid() + 1
    monkeypatch.setattr(ap.os, "geteuid", lambda: other)
    with pytest.raises(PermissionError):
        ap.work_store()


FORGED = {
    "work": 1,
    "tool": "file_write",
    "provenance": BUILTIN,
    "args": {"a": 1},
    "timeout": 30,
    "instance": None,
    "unobserved": False,
    "extra": "",
}


def _forge(s, **params):
    from openjarvis.tools._stubs import BaseTool, ToolSpec
    from openjarvis.tools.proposals import ProposeTool

    class Inner(BaseTool):
        tool_id = "file_write"

        @property
        def spec(self):
            return ToolSpec(
                name="file_write", description="d", parameters={}, category="x"
            )

        def execute(self, **kw):  # pragma: no cover
            raise AssertionError("must not run")

    res = ProposeTool(Inner(), s).execute(**params)
    assert res.success
    row = s._conn.execute(
        "SELECT id FROM pending_actions ORDER BY rowid DESC"
    ).fetchone()
    return row[0]


def test_model_cannot_forge_work_item_via_propose_params(s):
    pid = _forge(s, **FORGED)
    assert ap.list_pending(s) == [] and ap.get(s, pid) is None
    assert ap.decide(s, pid, True) == (False, "missing")
    # even once a person approved it as a proposal, work side cannot claim it
    from openjarvis.tools.proposals import approve_by_reply

    assert approve_by_reply(f"yes {pid}", s) == [{"id": pid, "approved": True}]
    assert ap.list_approved(s, 0) == [] and ap.claim(s, pid) is False


def test_attacker_looking_key_and_tier_are_not_work(s):
    pid = s.queue_action(
        "file_write", "x", dict(FORGED), "work:file_write", "work_forged"
    ).id
    assert ap.list_pending(s) == [] and ap.get(s, pid) is None
    assert ap.decide(s, pid, True) == (False, "missing")
    assert ap.claim(s, pid) is False


def test_work_rows_invisible_to_proposals(s):
    from openjarvis.tools.proposals import pending_proposals

    _q(s)
    assert pending_proposals(s) == []
