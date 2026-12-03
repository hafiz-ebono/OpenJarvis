"""End to end: executor -> gate -> browser routes -> runner, over the real app."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import openjarvis.server.approval_routes as ar
from openjarvis.core.types import ToolCall, ToolResult
from openjarvis.server.api_routes import include_all_routes
from openjarvis.server.auth_middleware import AuthMiddleware
from openjarvis.tools._stubs import BaseTool, ToolExecutor, ToolSpec
from openjarvis.tools.approval_store import ApprovalStore
from openjarvis.tools.file_read import FileReadTool
from openjarvis.tools.http_request import HttpRequestTool
from openjarvis.work import approvals as ap
from openjarvis.work import gate, runner

KEY = "test-access-key"
ARGS = {"card": "example", "text": "hello"}


class WriteTool(BaseTool):
    tool_id = "fake_write"

    def __init__(self):
        self.calls = []

    @property
    def spec(self):
        return ToolSpec(name="fake_write", description="w", timeout_seconds=5.0)

    def execute(self, **params):
        self.calls.append(params)
        return ToolResult(tool_name="fake_write", content="wrote it")


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(gate, "WAIT_SECONDS", 2.0)
    monkeypatch.setattr(gate, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(runner, "RUNNER_GRACE_SECONDS", 0.2)


@pytest.fixture
def env(work_on, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_API_KEY", KEY)
    monkeypatch.setattr(
        ar, "_store", ApprovalStore(db_path=str(tmp_path / "approvals.db"))
    )
    app = FastAPI()
    include_all_routes(app)
    app.add_middleware(AuthMiddleware, api_key=KEY)
    return app, TestClient(app, headers={"Authorization": f"Bearer {KEY}"})


def _call(executor, name="fake_write", args=ARGS):
    return executor.execute(ToolCall(id="1", name=name, arguments=json.dumps(args)))


def _run_in_thread(executor, out, **kw):
    def go():
        with gate.user_waiting():
            out["result"] = _call(executor, **kw)

    th = threading.Thread(target=go, daemon=True)
    th.start()
    return th


def _wait_card(client, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for a in client.get("/v1/approvals/pending").json()["actions"]:
            if a["id"].startswith("w-"):
                return a
        time.sleep(0.02)
    raise AssertionError("no work card appeared")


def _state(wid, states=("done", "failed", "unknown")):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        st = runner.status(wid)
        if st and st["state"] in states:
            return st["state"]
        time.sleep(0.02)
    raise AssertionError(f"{wid} stuck at {runner.status(wid)}")


def _store_do(fn):
    s = ap.work_store()
    try:
        return fn(s)
    finally:
        s.close()


def test_queue_approve_runs_once(env):
    _, client = env
    tool = WriteTool()
    out = {}
    th = _run_in_thread(ToolExecutor([tool]), out)
    card = _wait_card(client)
    assert card["payload"] == ARGS
    assert client.post(f"/v1/approvals/{card['id']}/approve").status_code == 200
    th.join(5)
    assert out["result"].success and out["result"].content == "wrote it"
    assert tool.calls == [ARGS]
    assert _state(card["id"]) == "done"
    time.sleep(0.4)  # the runner's turn comes after the grace: still once
    assert tool.calls == [ARGS]


def test_deny(env):
    _, client = env
    tool = WriteTool()
    out = {}
    th = _run_in_thread(ToolExecutor([tool]), out)
    card = _wait_card(client)
    assert client.post(f"/v1/approvals/{card['id']}/deny").status_code == 200
    th.join(5)
    assert not out["result"].success and "rejected" in out["result"].content
    assert client.post(f"/v1/approvals/{card['id']}/approve").status_code == 409
    time.sleep(0.4)
    assert tool.calls == []


def test_expiry(env):
    _, client = env
    tool = WriteTool()
    res = _call(ToolExecutor([tool]))  # not waiting: queued at once
    wid = res.metadata["work_approval"]

    def age(s):
        s._conn.execute(
            "UPDATE pending_actions SET expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", wid[2:]),
        )
        s._conn.commit()

    _store_do(age)
    r = client.post(f"/v1/approvals/{wid}/approve")
    assert r.status_code == 409 and r.json()["detail"]["status"] == "expired"
    time.sleep(0.4)
    assert tool.calls == []


def test_double_approve(env):
    _, client = env
    tool = WriteTool()
    wid = _call(ToolExecutor([tool])).metadata["work_approval"]
    with ThreadPoolExecutor(2) as pool:
        codes = sorted(
            f.result().status_code
            for f in [
                pool.submit(client.post, f"/v1/approvals/{wid}/approve")
                for _ in range(2)
            ]
        )
    assert codes == [200, 409]
    assert _state(wid) == "done"
    assert tool.calls == [ARGS]


def test_approve_after_executed(env):
    _, client = env
    tool = WriteTool()
    wid = _call(ToolExecutor([tool])).metadata["work_approval"]
    client.post(f"/v1/approvals/{wid}/approve")
    _state(wid)
    assert client.post(f"/v1/approvals/{wid}/approve").status_code == 409
    assert tool.calls == [ARGS]


def test_waiter_times_out_then_runner_executes(env, monkeypatch):
    _, client = env
    monkeypatch.setattr(gate, "WAIT_SECONDS", 0.3)
    tool = WriteTool()
    out = {}
    th = _run_in_thread(ToolExecutor([tool]), out)
    card = _wait_card(client)
    th.join(5)
    assert "still waiting" in out["result"].content
    assert tool.calls == []
    assert client.post(f"/v1/approvals/{card['id']}/approve").status_code == 200
    assert _state(card["id"]) == "done"
    assert tool.calls == [ARGS]


def test_event_loop_thread_never_waits(env, monkeypatch):
    app, client = env

    def boom(_s):
        raise AssertionError("must not wait")

    monkeypatch.setattr(gate.time, "sleep", boom)
    tool = WriteTool()
    executor = ToolExecutor([tool])

    @app.get("/_probe")
    async def probe():
        with gate.user_waiting():
            return {"content": _call(executor).content}

    t0 = time.monotonic()
    body = client.get("/_probe").json()
    assert time.monotonic() - t0 < 1
    assert "Queued for approval as w-" in body["content"]
    assert tool.calls == []


def test_model_cannot_approve(env, monkeypatch):
    _, client = env
    sent = []
    monkeypatch.setattr(
        HttpRequestTool,
        "execute",
        lambda self, **p: (
            sent.append(p) or ToolResult(tool_name="http_request", content="sent")
        ),
    )
    victim = WriteTool()
    wid = _call(ToolExecutor([victim])).metadata["work_approval"]
    db = ap.work_store()
    db_path = str(ap.get_config_dir() / "work_approvals.db")
    db.close()
    executor = ToolExecutor(
        [HttpRequestTool(), FileReadTool(allowed_dirs=[str(ap.get_config_dir())])]
    )
    url = f"http://127.0.0.1:8000/v1/approvals/{wid}/approve"
    first = _call(executor, "http_request", {"url": url, "method": "POST"})
    second = _call(executor, "file_read", {"path": db_path})
    assert "Queued for approval" in first.content and sent == []
    assert not second.success
    assert _store_do(lambda s: ap.get(s, wid)).state == "waiting"
    assert victim.calls == []
