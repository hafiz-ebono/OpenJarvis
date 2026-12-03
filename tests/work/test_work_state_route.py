"""GET /v1/work/state and the upstream task-route hooks that log page changes."""

from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openjarvis.agents.manager import AgentManager
from openjarvis.server.api_routes import include_all_routes
from openjarvis.server.auth_middleware import AuthMiddleware
from openjarvis.work import activity, gate, tasks

KEY = "test-access-key"


def _client(tmp_path, monkeypatch, *, manager=True, key=True):
    monkeypatch.setenv("OPENJARVIS_API_KEY", KEY)
    app = FastAPI()
    m = AgentManager(str(tmp_path / "agents.db")) if manager else None
    app.state.agent_manager = m
    include_all_routes(app)
    app.add_middleware(AuthMiddleware, api_key=KEY)
    headers = {"Authorization": f"Bearer {KEY}"} if key else {}
    return TestClient(app, headers=headers), m


@pytest.fixture
def on(work_on, tmp_path, monkeypatch):
    client, m = _client(tmp_path, monkeypatch)
    yield client, m
    m.close()


def _user_lines():
    return [a["text"] for a in activity.recent() if a["who"] == "user"]


def test_state_shape(on, monkeypatch):
    client, m = on
    monkeypatch.setattr(gate, "waiting_items", lambda: {"w-1": 1_800_000_000.0})
    activity.log("system", "test", "hello")
    r = client.get("/v1/work/state")
    assert r.status_code == 200
    body = r.json()
    assert body["agent_id"] == tasks.work_agent_id(m)
    assert body["wait_seconds"] == 300
    assert [a["text"] for a in body["activity"]] == ["hello"]
    [w] = body["waiting"]
    assert w["id"] == "w-1"
    assert datetime.fromisoformat(w["until"]).timestamp() == 1_800_000_000.0
    assert "sources" not in body


def test_state_needs_access_key(work_on, tmp_path, monkeypatch):
    client, m = _client(tmp_path, monkeypatch, key=False)
    assert client.get("/v1/work/state").status_code == 401
    m.close()


def test_state_404_when_work_off(work_off, tmp_path, monkeypatch):
    client, m = _client(tmp_path, monkeypatch)
    assert client.get("/v1/work/state").status_code == 404
    assert not activity.db_path().exists()
    m.close()


def test_state_agent_null_without_manager(work_on, tmp_path, monkeypatch):
    client, _ = _client(tmp_path, monkeypatch, manager=False)
    r = client.get("/v1/work/state")
    assert r.status_code == 200
    assert r.json()["agent_id"] is None


def test_task_route_hooks_log_user_activity(on):
    client, m = on
    work = tasks.work_agent_id(m)
    other = m.create_agent("Other")["id"]
    base = "/v1/managed-agents"

    t = client.post(f"{base}/{work}/tasks", json={"description": "Write plan"})
    assert t.status_code == 200
    tid = t.json()["id"]
    assert (
        client.patch(f"{base}/{work}/tasks/{tid}", json={"status": "active"}).json()[
            "status"
        ]
        == "active"
    )
    assert client.delete(f"{base}/{work}/tasks/{tid}").json() == {"status": "deleted"}
    assert _user_lines() == [
        "Deleted task: Write plan",
        "Changed task: Write plan",
        "Added task: Write plan",
    ]

    o = client.post(f"{base}/{other}/tasks", json={"description": "Not work"})
    oid = o.json()["id"]
    client.patch(f"{base}/{other}/tasks/{oid}", json={"status": "active"})
    client.patch(f"{base}/{work}/tasks/{oid}", json={"status": "waiting"})
    client.delete(f"{base}/{work}/tasks/{oid}")  # not the work agent's: not logged
    assert m.list_tasks(other) == []  # upstream behaviour: deleted anyway
    assert len(_user_lines()) == 3

    w2 = client.post(f"{base}/{work}/tasks", json={"description": "Via other"})
    client.patch(f"{base}/{other}/tasks/{w2.json()['id']}", json={"status": "active"})
    assert _user_lines()[:2] == ["Changed task: Via other", "Added task: Via other"]


def test_task_route_hooks_noop_when_off(work_off, tmp_path, monkeypatch):
    client, m = _client(tmp_path, monkeypatch)
    agent = m.create_agent(tasks.AGENT_NAME)["id"]
    base = f"/v1/managed-agents/{agent}/tasks"
    t = client.post(base, json={"description": "Write plan"}).json()
    assert t["description"] == "Write plan" and t["status"] == "pending"
    p = client.patch(f"{base}/{t['id']}", json={"status": "active"}).json()
    assert p["status"] == "active"
    assert client.delete(f"{base}/{t['id']}").json() == {"status": "deleted"}
    assert not activity.db_path().exists()
    m.close()


def test_state_route_guard_refuses_when_off(work_off, tmp_path):
    """The route itself answers 404 with work off, even if mounted."""
    from openjarvis.work import routes

    app = FastAPI()
    m = AgentManager(str(tmp_path / "agents.db"))
    app.state.agent_manager = m
    app.include_router(routes.router)
    assert TestClient(app).get("/v1/work/state").status_code == 404
    assert not activity.db_path().exists()
    assert m.list_agents() == []
    m.close()
