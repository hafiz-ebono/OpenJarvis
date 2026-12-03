"""Browser approvals for work items: approve once, run once, from stored content."""

import inspect
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import openjarvis.server.approval_routes as ar
from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.server.api_routes import include_all_routes
from openjarvis.server.auth_middleware import AuthMiddleware
from openjarvis.tools._stubs import BaseTool, ToolSpec
from openjarvis.tools.approval_store import ApprovalStore
from openjarvis.work import approvals as ap
from openjarvis.work import free_list, gate, runner

KEY = "test-access-key"
ARGS = {"card": "example", "text": "hello"}


class WriteTool(BaseTool):
    tool_id = "fake_write"

    def __init__(self, fail=False, name="fake_write"):
        self.fail, self.name = fail, name
        self.calls = []

    @property
    def spec(self):
        return ToolSpec(name=self.name, description="w", timeout_seconds=5.0)

    def execute(self, **params):
        self.calls.append(params)
        if self.fail:
            raise RuntimeError("boom")
        return ToolResult(tool_name="fake_write", content="wrote")


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(runner, "RUNNER_GRACE_SECONDS", 0.0)


def _app(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_API_KEY", KEY)
    upstream = ApprovalStore(db_path=str(tmp_path / "approvals.db"))
    monkeypatch.setattr(ar, "_store", upstream)
    app = FastAPI()
    include_all_routes(app)
    app.add_middleware(AuthMiddleware, api_key=KEY)
    return app, upstream


@pytest.fixture
def env(work_on, tmp_path, monkeypatch):
    app, upstream = _app(tmp_path, monkeypatch)
    client = TestClient(app, headers={"Authorization": f"Bearer {KEY}"})
    return app, client, upstream


@pytest.fixture
def env_off(work_off, tmp_path, monkeypatch):
    app, upstream = _app(tmp_path, monkeypatch)
    client = TestClient(app, headers={"Authorization": f"Bearer {KEY}"})
    return app, client, upstream


def _store_do(fn):
    s = ap.work_store()
    try:
        return fn(s)
    finally:
        s.close()


def _queue(tool, args=ARGS, *, instance="live", provenance=None, name="fake_write"):
    return _store_do(
        lambda s: ap.queue(
            s,
            name,
            provenance or free_list.provenance(tool),
            args,
            timeout=5.0,
            instance=gate.live_token(tool) if instance == "live" else instance,
        )
    ).id


def _wait(item_id, states=("done", "failed", "unknown")):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        st = runner.status(item_id)
        if st and st["state"] in states:
            return st
        time.sleep(0.02)
    raise AssertionError(f"{item_id} stuck at {runner.status(item_id)}")


def _upstream(store):
    return store.queue_action("file_write", "Write a report", {"p": 1}, "k", "high").id


def test_pending_lists_both_stores(env):
    _, client, upstream = env
    uid = _upstream(upstream)
    tool = WriteTool()
    wid = _queue(tool)
    body = client.get("/v1/approvals/pending").json()
    ids = {a["id"]: a for a in body["actions"]}
    assert body["count"] == 2 and uid in ids and wid in ids
    assert wid.startswith("w-")
    assert '{"card": "example", "text": "hello"}' in ids[wid]["description"]
    assert ids[wid]["payload"] == ARGS
    assert ids[wid]["status"] == "pending"


def test_approve_runs_once_from_stored_content(env):
    _, client, _ = env
    tool = WriteTool()
    wid = _queue(tool)
    r = client.post(f"/v1/approvals/{wid}/approve")
    assert r.status_code == 200 and r.json() == {"status": "approved", "id": wid}
    assert _wait(wid)["state"] == "done"
    assert tool.calls == [ARGS]


def test_second_approve_is_409_and_runs_nothing(env):
    _, client, _ = env
    tool = WriteTool()
    wid = _queue(tool)
    assert client.post(f"/v1/approvals/{wid}/approve").status_code == 200
    r = client.post(f"/v1/approvals/{wid}/approve")
    assert r.status_code == 409 and r.json()["detail"]["id"] == wid
    _wait(wid)
    time.sleep(0.1)
    assert tool.calls == [ARGS]


def test_approve_after_executed_is_409(env):
    _, client, _ = env
    tool = WriteTool()
    wid = _queue(tool)
    client.post(f"/v1/approvals/{wid}/approve")
    _wait(wid)
    r = client.post(f"/v1/approvals/{wid}/approve")
    assert r.status_code == 409
    assert r.json()["detail"] == {"id": wid, "status": "done"}
    assert len(tool.calls) == 1


def test_approve_after_deny_changes_nothing(env):
    _, client, _ = env
    tool = WriteTool()
    wid = _queue(tool)
    r = client.post(f"/v1/approvals/{wid}/deny")
    assert r.status_code == 200 and r.json() == {"status": "denied", "id": wid}
    r = client.post(f"/v1/approvals/{wid}/approve")
    assert r.status_code == 409 and r.json()["detail"]["status"] == "rejected"
    time.sleep(0.1)
    assert runner.status(wid)["state"] == "rejected" and tool.calls == []


def test_deny_after_approve_is_409(env):
    _, client, _ = env
    tool = WriteTool()
    wid = _queue(tool)
    client.post(f"/v1/approvals/{wid}/approve")
    assert client.post(f"/v1/approvals/{wid}/deny").status_code == 409


def test_expired_item_cannot_be_approved(env):
    _, client, _ = env
    tool = WriteTool()
    wid = _queue(tool)

    def age(s):
        s._conn.execute(
            "UPDATE pending_actions SET expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", wid[2:]),
        )
        s._conn.commit()

    _store_do(age)
    r = client.post(f"/v1/approvals/{wid}/approve")
    assert r.status_code == 409 and r.json()["detail"]["status"] == "expired"
    time.sleep(0.1)
    assert tool.calls == []


def test_failed_action_is_not_retried(env):
    _, client, _ = env
    tool = WriteTool(fail=True)
    wid = _queue(tool)
    client.post(f"/v1/approvals/{wid}/approve")
    assert _wait(wid)["state"] == "failed"
    assert client.post(f"/v1/approvals/{wid}/approve").status_code == 409
    assert runner.run_item(wid).state == "failed"
    assert len(tool.calls) == 1


def test_unresolvable_tool_fails_without_running(env):
    _, client, _ = env
    tool = WriteTool()
    gone = _queue(tool, instance=None)
    mcp = _queue(None, instance=None, provenance="mcp::fake_write")
    for wid in (gone, mcp):
        client.post(f"/v1/approvals/{wid}/approve")
        st = _wait(wid)
        assert st["state"] == "failed" and "nothing was done" in st["detail"]
    assert tool.calls == []


def test_two_runners_run_once(env, monkeypatch):
    _, client, _ = env
    tool = WriteTool()
    wid = _queue(tool)
    monkeypatch.setattr(runner, "schedule_run", lambda *a, **k: None)
    client.post(f"/v1/approvals/{wid}/approve")
    threads = [threading.Thread(target=runner.run_item, args=(wid,)) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert _wait(wid)["state"] == "done" and tool.calls == [ARGS]


def test_stateless_builtin_resolves_from_registry(env):
    from openjarvis.tools.mail_draft import SaveMailDraftTool

    if not ToolRegistry.contains("save_mail_draft"):
        ToolRegistry.register_value("save_mail_draft", SaveMailDraftTool)
    prov = f"{SaveMailDraftTool.__module__}:{SaveMailDraftTool.__qualname__}"
    wid = _queue(
        None, {"to": "a"}, instance=None, provenance=prov, name="save_mail_draft"
    )
    item = _store_do(lambda s: ap.get(s, wid))
    assert isinstance(runner.resolve_tool(item, None), SaveMailDraftTool)
    # same name from another source does not resolve to the builtin
    other = _queue(
        None, {"to": "b"}, instance=None, provenance="x:Fake", name="save_mail_draft"
    )
    assert runner.resolve_tool(_store_do(lambda s: ap.get(s, other)), None) is None


def test_stateless_builtins_take_no_sandbox_args():
    import openjarvis.tools  # noqa: F401  (registers builtins)
    from openjarvis.tools import work_tasks
    from openjarvis.tools.mail_draft import SaveMailDraftTool

    classes = {
        "save_mail_draft": SaveMailDraftTool,
        "work_task_list": work_tasks.WorkTaskListTool,
        "work_task_add": work_tasks.WorkTaskAddTool,
        "work_task_update": work_tasks.WorkTaskUpdateTool,
    }
    assert set(classes) == set(free_list.STATELESS_BUILTINS)
    for cls in classes.values():
        params = list(inspect.signature(cls.__init__).parameters.values())[1:]
        assert all(p.default is not inspect.Parameter.empty for p in params)
        assert not {p.name for p in params} & {"allowed_dirs", "sandbox", "root"}


def test_approved_item_runs_after_restart(env, monkeypatch):
    app, client, _ = env
    tool = WriteTool()
    wid = _queue(tool)

    class NeverTimer:
        def __init__(self, *a, **k):
            self.daemon = True

        def start(self):
            pass

    with monkeypatch.context() as m:
        m.setattr(runner.threading, "Timer", NeverTimer)
        assert client.post(f"/v1/approvals/{wid}/approve").status_code == 200
        time.sleep(0.1)
        assert runner.status(wid)["state"] == "approved" and tool.calls == []
    include_all_routes(FastAPI())  # simulated restart
    assert _wait(wid)["state"] == "done" and tool.calls == [ARGS]


def test_busy_db_is_503(env, monkeypatch):
    _, client, upstream = env
    tool = WriteTool()
    wid = _queue(tool)
    monkeypatch.setattr(ap, "decide", lambda *a, **k: None)
    assert client.post(f"/v1/approvals/{wid}/approve").status_code == 503
    assert runner.status(wid)["state"] == "waiting"
    uid = _upstream(upstream)
    monkeypatch.setattr(ap, "transition", lambda *a, **k: None)
    assert client.post(f"/v1/approvals/{uid}/approve").status_code == 503
    assert upstream.get_action(uid).status == "pending"


def test_status_route_shows_result(env):
    _, client, upstream = env
    tool = WriteTool()
    wid = _queue(tool)
    client.post(f"/v1/approvals/{wid}/approve")
    _wait(wid)
    body = client.get(f"/v1/approvals/{wid}").json()
    assert body["id"] == wid and body["state"] == "done" and body["detail"] == "wrote"
    uid = _upstream(upstream)
    assert client.get(f"/v1/approvals/{uid}").json()["state"] == "pending"
    assert client.get("/v1/approvals/w-000000000000").status_code == 404
    assert client.get("/v1/approvals/nope").status_code == 404


def test_status_route_does_not_shadow_pending(env):
    _, client, _ = env
    r = client.get("/v1/approvals/pending")
    assert r.status_code == 200 and "actions" in r.json()


def test_routes_need_the_access_key(env):
    app, _, _ = env
    tool = WriteTool()
    wid = _queue(tool)
    bare = TestClient(app)
    assert bare.get("/v1/approvals/pending").status_code == 401
    assert bare.post(f"/v1/approvals/{wid}/approve").status_code == 401
    assert bare.post(f"/v1/approvals/{wid}/deny").status_code == 401
    assert bare.get(f"/v1/approvals/{wid}").status_code == 401
    assert runner.status(wid)["state"] == "waiting"


def test_upstream_approve_after_deny_is_409(env_off):
    _, client, upstream = env_off
    uid = _upstream(upstream)
    assert client.post(f"/v1/approvals/{uid}/deny").status_code == 200
    r = client.post(f"/v1/approvals/{uid}/approve")
    assert r.status_code == 409 and r.json()["detail"] == {
        "id": uid,
        "status": "denied",
    }
    assert upstream.get_action(uid).status == "denied"


def test_upstream_deny_after_approve_is_409(env_off):
    _, client, upstream = env_off
    uid = _upstream(upstream)
    assert client.post(f"/v1/approvals/{uid}/approve").status_code == 200
    r = client.post(f"/v1/approvals/{uid}/deny")
    assert r.status_code == 409
    assert r.json()["detail"] == {"id": uid, "status": "approved"}
    assert upstream.get_action(uid).status == "approved"


def test_claimed_item_that_cannot_be_prepared_fails(env, monkeypatch):
    _, client, _ = env
    tool = WriteTool()
    wid = _queue(tool)
    monkeypatch.setattr(runner, "schedule_run", lambda *a, **k: None)
    client.post(f"/v1/approvals/{wid}/approve")

    def broken(*a, **k):
        raise ImportError("missing module")

    monkeypatch.setattr(runner, "resolve_tool", broken)
    with pytest.raises(ImportError):
        runner.run_item(wid)
    st = runner.status(wid)
    assert st["state"] == "failed" and "nothing was run" in st["detail"]
    assert tool.calls == []


def test_new_instance_does_not_inherit_an_old_token(env):
    import gc

    old = WriteTool()
    token = gate.live_token(old)
    prov = free_list.provenance(old)
    del old
    gc.collect()
    new = WriteTool()
    assert gate.live_token(new) != token
    assert gate.live_tool(token, prov) is None


def test_token_from_another_process_does_not_resolve(env):
    tool = WriteTool()
    local = gate.live_token(tool)
    counter = local.split(":")[1]
    foreign = f"{'0' * 32}:{counter}"  # same counter, another process's prefix
    assert foreign != local
    wid = _queue(tool, instance=foreign)
    item = _store_do(lambda s: ap.get(s, wid))
    assert runner.resolve_tool(item, None) is None  # not the live local tool
    assert gate.live_tool(foreign, free_list.provenance(tool)) is None


def test_same_class_with_another_name_is_refused(env):
    other = WriteTool(name="other_write")  # same class, so same provenance
    wid = _queue(other)  # queued as fake_write, live instance serves other_write
    item = _store_do(lambda s: ap.get(s, wid))
    assert runner.resolve_tool(item, None) is None


def test_upstream_transition_needs_no_returning(tmp_path):
    store = ApprovalStore(db_path=str(tmp_path / "a.db"))
    uid = _upstream(store)
    seen = []
    conn = store._conn

    class Spy:
        def execute(self, sql, *a):
            seen.append(sql)
            return conn.execute(sql, *a)

        def __getattr__(self, name):
            return getattr(conn, name)

    store._conn = Spy()
    assert ap.transition(store, uid, "pending", "approved") is True
    assert ap.transition(store, uid, "pending", "approved") is False
    assert seen and not any("RETURNING" in q for q in seen)
    store._conn = conn
    store.close()


def test_mcp_rung_resolves_only_the_named_server(env, monkeypatch):
    from types import SimpleNamespace

    import openjarvis.mcp.loader as loader
    from openjarvis.tools.mcp_adapter import MCPToolAdapter

    class Client:
        closed = False

        def close(self):
            self.closed = True

    spec = ToolSpec(name="fake_write", description="w")
    good_c, bad_c = Client(), Client()
    good = MCPToolAdapter(good_c, spec, server="srv")
    bad = MCPToolAdapter(bad_c, spec, server="other")
    served = {"tools": [bad, good]}
    monkeypatch.setattr(
        loader,
        "load_mcp_tools_from_config",
        lambda cfg, **k: (served["tools"], [c._client for c in served["tools"]]),
    )
    cfg = SimpleNamespace(
        tools=SimpleNamespace(
            mcp=SimpleNamespace(enabled=True, servers=[{"name": "srv", "command": "x"}])
        )
    )
    wid = _queue(None, instance=None, provenance="mcp:srv:fake_write")
    item = _store_do(lambda s: ap.get(s, wid))
    assert runner.resolve_tool(item, cfg) is good
    assert bad_c.closed and not good_c.closed
    served["tools"] = [bad]
    assert runner.resolve_tool(item, cfg) is None


def test_upstream_double_approve_is_409(env_off):
    _, client, upstream = env_off
    uid = _upstream(upstream)
    assert client.post(f"/v1/approvals/{uid}/approve").json() == {
        "status": "approved",
        "id": uid,
    }
    assert client.post(f"/v1/approvals/{uid}/approve").status_code == 409


def test_work_off_lists_only_upstream(env_off):
    _, client, upstream = env_off
    uid = _upstream(upstream)
    wid = _queue(WriteTool())  # a work DB with a pending item is present
    body = client.get("/v1/approvals/pending").json()
    assert [a["id"] for a in body["actions"]] == [uid] and body["count"] == 1
    assert client.post(f"/v1/approvals/{wid}/approve").status_code == 404
    assert client.get(f"/v1/approvals/{wid}").status_code in (404, 405)
    assert runner.pending() == [] and runner.status(wid) is None
