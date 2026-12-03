import pytest

from openjarvis.agents.manager import AgentManager
from openjarvis.work import activity, tasks


@pytest.fixture
def m(tmp_path):
    mgr = AgentManager(str(tmp_path / "agents.db"))
    yield mgr
    mgr.close()


def _lines(who=None):
    return [r for r in activity.recent() if who is None or r["who"] == who]


def test_work_agent_found_or_created_once(work_on, m):
    a = tasks.work_agent_id(m)
    assert tasks.work_agent_id(m) == a
    agents = [x for x in m.list_agents() if x["name"] == tasks.AGENT_NAME]
    assert len(agents) == 1 and agents[0]["config"]["schedule_type"] == "manual"


def test_work_agent_oldest_wins_and_archived_ignored(work_on, m):
    archived = m.create_agent(tasks.AGENT_NAME)["id"]
    m.delete_agent(archived)  # archives
    old = m.create_agent(tasks.AGENT_NAME)["id"]
    new = m.create_agent(tasks.AGENT_NAME)["id"]
    m.update_agent(old, current_activity="touched")  # newer updated_at, still oldest
    assert tasks.work_agent_id(m) == old
    assert new != old


def test_add_and_list_with_project_and_due(work_on, m):
    t = tasks.add_task(m, "Write report", project="Alpha", due="2026-12-10")
    assert t["progress"] == {"project": "Alpha", "due": "2026-12-10"}
    assert t["status"] == "pending"
    assert [x["id"] for x in tasks.list_tasks(m, project="Alpha")] == [t["id"]]
    assert tasks.list_tasks(m, project="Beta") == []
    assert [x["id"] for x in tasks.list_tasks(m, status="pending")] == [t["id"]]
    assert len(_lines("assistant")) == 1


def test_update_merges_progress_and_validates(work_on, m):
    t = tasks.add_task(m, "Write report", project="Alpha", due="2026-12-10")
    m.update_task(t["id"], progress={**t["progress"], "extra": 1})
    u = tasks.update_task(m, t["id"], status="active")
    assert u["status"] == "active"
    assert u["progress"] == {"project": "Alpha", "due": "2026-12-10", "extra": 1}
    for bad in ({"status": "done"}, {"due": "next week"}, {"description": "  "}):
        with pytest.raises(tasks.TaskError):
            tasks.update_task(m, t["id"], **bad)
    assert tasks.list_tasks(m)[0] == u
    with pytest.raises(tasks.TaskError):
        tasks.add_task(m, "x", due="2026-13-40")
    with pytest.raises(tasks.TaskError):
        tasks.add_task(m, " ")


def test_update_refuses_other_agents_task(work_on, m):
    other = m.create_agent("Other")["id"]
    t = m.create_task(other, "theirs")
    with pytest.raises(tasks.TaskError):
        tasks.update_task(m, t["id"], status="active")
    assert m.list_tasks(other)[0]["status"] == "pending"


def test_task_event_only_for_work_agent(work_on, m):
    mine = m.create_task(tasks.work_agent_id(m), "mine")
    other = m.create_agent("Other")["id"]
    theirs = m.create_task(other, "theirs")
    assert tasks.task_event(m, other, theirs, "added") is theirs
    assert _lines() == []
    assert tasks.task_event(m, other, mine, "changed") is mine
    assert tasks.task_event(m, other, mine["id"], "deleted") == mine["id"]
    assert tasks.task_event(m, other, theirs["id"], "deleted") == theirs["id"]
    assert tasks.task_event(m, other, None, "changed") is None
    lines = _lines()
    assert [r["who"] for r in lines] == ["user", "user"]
    assert "mine" in lines[0]["text"] and "deleted" in lines[0]["text"].lower()


def test_task_event_off_logs_nothing(work_off, m):
    a = m.create_agent(tasks.AGENT_NAME)["id"]
    t = m.create_task(a, "mine")
    assert tasks.task_event(m, a, t, "added") is t
    assert not activity.db_path().exists()


def test_open_manager_closes(tmp_path, monkeypatch):
    closed = []

    class Fake:
        def __init__(self, path):
            self.path = path

        def close(self):
            closed.append(self.path)

    class Cfg:
        class agent_manager:
            db_path = str(tmp_path / "a.db")

    monkeypatch.setattr(tasks, "AgentManager", Fake)
    with tasks.open_manager(Cfg) as mgr:
        assert mgr.path == str(tmp_path / "a.db")
    assert closed == [str(tmp_path / "a.db")]
    with pytest.raises(RuntimeError):
        with tasks.open_manager(Cfg):
            raise RuntimeError("boom")
    assert len(closed) == 2


def test_who_checked_and_no_op_not_logged(work_on, m):
    with pytest.raises(tasks.TaskError):
        tasks.add_task(m, "x", who="robot")
    assert tasks.list_tasks(m) == [] and _lines() == []
    t = tasks.add_task(m, "x", project="P")
    with pytest.raises(tasks.TaskError):
        tasks.update_task(m, t["id"], status="active", who="robot")
    assert tasks.update_task(m, t["id"], project="P", status="pending") == t
    assert len(_lines()) == 1
