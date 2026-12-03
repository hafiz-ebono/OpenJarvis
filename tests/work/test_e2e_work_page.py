"""End to end: the assistant's task and a gated write reach the Work page."""

import json
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

import openjarvis.server.approval_routes as ar
from openjarvis.agents.manager import AgentManager
from openjarvis.core.types import ToolCall, ToolResult
from openjarvis.server.api_routes import include_all_routes
from openjarvis.server.auth_middleware import AuthMiddleware
from openjarvis.tools._stubs import BaseTool, ToolExecutor, ToolSpec
from openjarvis.tools.approval_store import ApprovalStore
from openjarvis.tools.work_tasks import WorkTaskAddTool
from openjarvis.work import activity, gate, runner

KEY = "test-access-key"


class WriteTool(BaseTool):
    tool_id = "fake_write"

    @property
    def spec(self):
        return ToolSpec(name="fake_write", description="w", timeout_seconds=5.0)

    def execute(self, **params):
        return ToolResult(tool_name="fake_write", content="wrote it")


def _until(fn, what):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        got = fn()
        if got:
            return got
        time.sleep(0.02)
    raise AssertionError(what)


def test_assistant_task_and_approval_reach_the_page(work_on, tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(runner, "RUNNER_GRACE_SECONDS", 0.2)
    monkeypatch.setenv("OPENJARVIS_API_KEY", KEY)
    monkeypatch.setattr(
        ar, "_store", ApprovalStore(db_path=str(tmp_path / "approvals.db"))
    )
    manager = AgentManager(str(tmp_path / "agents.db"))
    app = FastAPI()
    app.state.agent_manager = manager
    include_all_routes(app)
    app.add_middleware(AuthMiddleware, api_key=KEY)
    client = TestClient(app, headers={"Authorization": f"Bearer {KEY}"})

    out = {}
    executor = ToolExecutor([WorkTaskAddTool(), WriteTool()])

    def call(name, args):
        return executor.execute(ToolCall(id="1", name=name, arguments=json.dumps(args)))

    def chat():
        with gate.user_waiting():
            out["task"] = call("work_task_add", {"description": "Write plan"})
            out["write"] = call("fake_write", {"text": "hello"})

    th = threading.Thread(target=chat, daemon=True)
    th.start()
    try:
        card = _until(
            lambda: next(
                (
                    a
                    for a in client.get("/v1/approvals/pending").json()["actions"]
                    if a["id"].startswith("w-")
                ),
                None,
            ),
            "no work card appeared",
        )
        agent_id = client.get("/v1/work/state").json()["agent_id"]
        listed = client.get(f"/v1/managed-agents/{agent_id}/tasks").json()
        assert [t["description"] for t in listed["tasks"]] == ["Write plan"]
        state = client.get("/v1/work/state").json()
        assert [w["id"] for w in state["waiting"]] == [card["id"]]

        assert client.post(f"/v1/approvals/{card['id']}/approve").status_code == 200
    finally:
        th.join(10)
    assert out["task"].success and out["write"].content == "wrote it"
    assert client.get("/v1/work/state").json()["waiting"] == []

    def outcome():
        a = client.get("/v1/work/state").json()["activity"]
        return a if a and a[0]["who"] == "system" else None

    acts = _until(outcome, "no outcome line")
    assert [(a["who"], a["kind"]) for a in acts[:4]] == [
        ("system", "approval"),
        ("user", "approval"),
        ("assistant", "approval"),
        ("assistant", "task"),
    ]
    assert acts[1]["text"].startswith("Approved")
    assert acts[2]["text"].startswith("Asked to run")
    assert acts[3]["text"] == "Added task: Write plan"
    assert activity.recent(1)[0]["id"] == acts[0]["id"]
    manager.close()
