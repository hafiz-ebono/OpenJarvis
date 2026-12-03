"""Assistant task tools: free only while a person chats, refused with work off."""

import gc
import json
import threading
import time

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolCall
from openjarvis.tools._stubs import ToolExecutor
from openjarvis.tools.work_tasks import (
    WorkTaskAddTool,
    WorkTaskListTool,
    WorkTaskUpdateTool,
)
from openjarvis.work import approvals as ap
from openjarvis.work import free_list, gate, runner, tasks

NAMES = ("work_task_list", "work_task_add", "work_task_update")
CLASSES = (WorkTaskListTool, WorkTaskAddTool, WorkTaskUpdateTool)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(gate, "WAIT_SECONDS", 2.0)
    monkeypatch.setattr(gate, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(runner, "RUNNER_GRACE_SECONDS", 0.0)
    for name, cls in zip(NAMES, CLASSES):  # another test may reset the registry
        if not ToolRegistry.contains(name):
            ToolRegistry.register_value(name, cls)


def _call(ex, name, args):
    return ex.execute(ToolCall(id="1", name=name, arguments=json.dumps(args)))


def _store_do(fn):
    s = ap.work_store()
    try:
        return fn(s)
    finally:
        s.close()


def _with_person(fn):
    out = {}

    def worker():
        with gate.user_waiting():
            out["r"] = fn()

    th = threading.Thread(target=worker)
    th.start()
    th.join(10)
    return out["r"]


def _all_tasks():
    with tasks.open_manager() as m:
        return tasks.list_tasks(m)


def test_task_tools_free_only_with_a_person(work_on):
    db = work_on.parent / "agents.db"
    ex = ToolExecutor([cls() for cls in CLASSES])
    calls = [
        ("work_task_list", {}),
        ("work_task_add", {"description": "Write report", "project": "Alpha"}),
        ("work_task_update", {"task_id": "x", "status": "active"}),
    ]
    for name, args in calls:
        r = _call(ex, name, args)
        assert r.success is False and r.content.startswith("Queued for approval as w-")
    assert len(_store_do(ap.list_pending)) == 3
    assert not db.exists()

    added = _with_person(
        lambda: _call(ex, "work_task_add", {"description": "Write report"})
    )
    assert added.success, added.content
    task = json.loads(added.content)
    listed = _with_person(lambda: _call(ex, "work_task_list", {}))
    assert [t["id"] for t in json.loads(listed.content)] == [task["id"]]
    changed = _with_person(
        lambda: _call(
            ex,
            "work_task_update",
            {"task_id": task["id"], "status": "active", "due": "2026-12-10"},
        )
    )
    assert changed.success, changed.content
    assert json.loads(changed.content)["status"] == "active"
    cleared = _with_person(
        lambda: _call(ex, "work_task_update", {"task_id": task["id"], "due": ""})
    )
    assert "due" not in json.loads(cleared.content)["progress"]
    assert len(_store_do(ap.list_pending)) == 3  # nothing more queued


def test_approved_unattended_add_runs_from_registry(work_on):
    tool = WorkTaskAddTool()
    ex = ToolExecutor([tool])
    r = _call(ex, "work_task_add", {"description": "From mail"})
    wid = r.metadata["work_approval"]
    del ex, tool, r
    gc.collect()
    assert runner.decide_and_schedule(wid, True)[0]
    deadline = time.monotonic() + 5
    while (runner.status(wid) or {}).get("state") not in ("done", "failed", "unknown"):
        assert time.monotonic() < deadline, runner.status(wid)
        time.sleep(0.02)
    assert runner.status(wid)["state"] == "done"
    assert [t["description"] for t in _all_tasks()] == ["From mail"]


def test_task_tools_refuse_when_work_off(work_off):
    for cls, args in zip(
        CLASSES, ({}, {"description": "x"}, {"task_id": "x", "status": "active"})
    ):
        r = cls().execute(**args)
        assert r.success is False and r.content == "Work mode only"
    assert not (work_off.parent / "agents.db").exists()
    assert not (work_off.parent / "work_activity.db").exists()


def test_tool_bad_input_is_a_failed_result(work_on):
    r = WorkTaskListTool().execute(status="done")
    assert r.success is False
    for s in tasks.STATUSES:
        assert s in r.content
    r = WorkTaskAddTool().execute(description=123)
    assert r.success is False and "string" in r.content
    r = WorkTaskAddTool().execute(description="x", owner="me")
    assert r.success is False and "owner" in r.content
    r = WorkTaskUpdateTool().execute(task_id="nope", status="active")
    assert r.success is False and "nope" in r.content


def test_assistant_add_shows_in_upstream_route(work_on, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openjarvis.agents.manager import AgentManager
    from openjarvis.core.paths import get_config_dir
    from openjarvis.server.api_routes import include_all_routes
    from openjarvis.server.auth_middleware import AuthMiddleware

    monkeypatch.setenv("OPENJARVIS_API_KEY", "test-access-key")
    app = FastAPI()
    m = AgentManager(str(get_config_dir() / "agents.db"))
    app.state.agent_manager = m
    include_all_routes(app)
    app.add_middleware(AuthMiddleware, api_key="test-access-key")
    client = TestClient(app, headers={"Authorization": "Bearer test-access-key"})
    try:
        ex = ToolExecutor([WorkTaskAddTool()])
        r = _with_person(lambda: _call(ex, "work_task_add", {"description": "Plan"}))
        assert r.success, r.content
        agent = tasks.work_agent_id(m)
        body = client.get(f"/v1/managed-agents/{agent}/tasks").json()
        rows = body if isinstance(body, list) else body["tasks"]
        assert [t["description"] for t in rows] == ["Plan"]
    finally:
        m.close()


def test_task_tools_module_is_registered():
    import openjarvis.tools

    assert "work_tasks" in openjarvis.tools._BUILTIN_TOOL_MODULES


def test_serve_builds_task_tools_from_config():
    from openjarvis.cli.serve import _build_serve_tools

    config = JarvisConfig()
    from openjarvis.work.files import WORK_SETTINGS

    config.agent.tools = WORK_SETTINGS["agent"]["tools"]
    built = _build_serve_tools(config, engine=None, model_name="m")
    assert set(NAMES) <= {t.spec.name for t in built}


def test_task_tools_in_terminal_chat_by_provenance(work_on):
    from openjarvis.cli import work_cmd

    kept = work_cmd._agent_safe([cls() for cls in CLASSES])
    assert {t.spec.name for t in kept} == set(NAMES)

    class Fake(WorkTaskAddTool):
        pass

    assert work_cmd._agent_safe([Fake()]) == []


def test_work_tools_add_task_tools_only_interactive(work_on):
    from openjarvis.tools.work_assistant_tools import build_work_tools

    config = JarvisConfig()
    config.tools.mcp.enabled = False
    chat = {t.spec.name for t in build_work_tools(config, interactive=True)}
    status = {t.spec.name for t in build_work_tools(config, interactive=False)}
    assert set(NAMES) <= chat and not set(NAMES) & status
    assert free_list.STATELESS_BUILTINS >= set(NAMES)
