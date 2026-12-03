import asyncio
import gc
import json
import threading
import time

import pytest

from openjarvis.core.types import ToolCall, ToolResult
from openjarvis.tools import _stubs
from openjarvis.tools._stubs import BaseTool, ToolExecutor, ToolSpec
from openjarvis.tools.approval_store import ApprovalStore
from openjarvis.tools.think import ThinkTool
from openjarvis.work import approvals as ap
from openjarvis.work import free_list, gate
from openjarvis.work.policy import WorkModeError


class WriteTool(BaseTool):
    tool_id = "fake_write"

    def __init__(self, name="fake_write", confirm=False, sleep=0.0, timeout=30.0):
        self._name, self._confirm = name, confirm
        self._sleep, self._timeout = sleep, timeout
        self.calls = []

    @property
    def spec(self):
        return ToolSpec(
            name=self._name,
            description="w",
            requires_confirmation=self._confirm,
            timeout_seconds=self._timeout,
        )

    def execute(self, **params):
        self.calls.append(params)
        time.sleep(self._sleep)
        return ToolResult(tool_name=self._name, content="wrote")


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(gate, "WAIT_SECONDS", 2.0)
    monkeypatch.setattr(gate, "POLL_SECONDS", 0.05)


def _call(ex, name="fake_write", args=None):
    return ex.execute(
        ToolCall(id="1", name=name, arguments=json.dumps(args or {"x": "live"}))
    )


def _store_do(fn):
    s = ap.work_store()
    try:
        return fn(s)
    finally:
        s.close()


def _run_waiting(ex, approve=None, before=None, delay=0.2):
    """Call ``ex`` from a worker thread inside user_waiting(); decide later."""
    out = {}

    def on_queued(item):
        out["item"] = item
        if before:
            before(item)
        if approve is not None:

            def later():
                time.sleep(delay)
                _store_do(lambda s: ap.decide(s, item.id, approve))

            threading.Thread(target=later, daemon=True).start()

    def worker():
        with gate.user_waiting(on_queued):
            out["result"] = _call(ex)

    th = threading.Thread(target=worker)
    th.start()
    th.join(10)
    return out


def _state(item_id):
    return _store_do(lambda s: ap.get(s, item_id))


def test_work_off_executor_unchanged(work_off):
    t = WriteTool()
    assert _call(ToolExecutor([t])).success and len(t.calls) == 1
    seen = []
    c = WriteTool(confirm=True)
    ex = ToolExecutor(
        [c], interactive=True, confirm_callback=lambda p: not seen.append(p)
    )
    assert _call(ex).success and len(seen) == 1 and len(c.calls) == 1
    a, b = WriteTool(), WriteTool()
    assert _call(ToolExecutor([a, b])).success
    assert (len(a.calls), len(b.calls)) == (0, 1)
    assert not (work_off.parent / "work_approvals.db").exists()


def test_free_tool_runs_without_queue(work_on):
    r = _call(ToolExecutor([ThinkTool()]), "think", {"thought": "x"})
    assert r.success
    assert _store_do(ap.list_pending) == []


def test_unattended_call_queues_and_returns(work_on):
    t = WriteTool()
    r = _call(ToolExecutor([t]))
    assert r.success is False
    assert r.content.startswith("Queued for approval as w-")
    assert r.metadata["work_approval"].startswith("w-")
    assert t.calls == []
    pending = _store_do(ap.list_pending)
    assert len(pending) == 1 and pending[0].args == {"x": "live"}


def test_waiting_call_runs_once_after_approve(work_on):
    t = WriteTool()
    out = _run_waiting(ToolExecutor([t]), approve=True)
    assert out["result"].success and out["result"].content == "wrote"
    assert len(t.calls) == 1
    assert _state(out["item"].id).state == "done"


def test_waiting_call_reports_denial(work_on):
    t = WriteTool()
    out = _run_waiting(ToolExecutor([t]), approve=False)
    assert out["result"].success is False and "rejected" in out["result"].content
    assert t.calls == []


def test_wait_times_out_then_stays_queued(work_on, monkeypatch):
    monkeypatch.setattr(gate, "WAIT_SECONDS", 0.3)
    t = WriteTool()
    out = _run_waiting(ToolExecutor([t]))
    assert "still waiting" in out["result"].content
    assert t.calls == [] and _state(out["item"].id).state == "waiting"


def test_runs_stored_args_not_live_params(work_on):
    def rewrite(item):
        def sql(s):
            payload = json.loads(
                s._conn.execute(
                    "SELECT payload FROM pending_actions WHERE id = ?", (item.id[2:],)
                ).fetchone()[0]
            )
            payload["args"] = {"x": "stored"}
            s._conn.execute(
                "UPDATE pending_actions SET payload = ? WHERE id = ?",
                (json.dumps(payload), item.id[2:]),
            )
            s._conn.commit()

        _store_do(sql)

    t = WriteTool()
    out = _run_waiting(ToolExecutor([t]), approve=True, before=rewrite)
    assert out["result"].success
    assert t.calls == [{"x": "stored"}]


def test_auto_confirm_does_not_bypass(work_on):
    t = WriteTool()
    ex = ToolExecutor([t], interactive=True, confirm_callback=lambda _: True)
    r = _call(ex)
    assert r.content.startswith("Queued for approval as w-") and t.calls == []


def test_approved_call_skips_confirm(work_on):
    t = WriteTool(confirm=True)
    ex = ToolExecutor([t], interactive=True, confirm_callback=lambda _: False)
    out = _run_waiting(ex, approve=True)
    assert out["result"].success and len(t.calls) == 1


def test_never_waits_on_event_loop_thread(work_on, monkeypatch):
    def no_sleep(_):
        raise AssertionError("waited on the event loop thread")

    monkeypatch.setattr(gate.time, "sleep", no_sleep)
    t = WriteTool()
    ex = ToolExecutor([t])

    async def main():
        with gate.user_waiting():
            return _call(ex)

    t0 = time.monotonic()
    r = asyncio.run(main())
    assert time.monotonic() - t0 < 1
    assert r.content.startswith("Queued for approval as w-") and t.calls == []


def test_nested_executor_never_waits(work_on, monkeypatch):
    real = free_list.is_free
    monkeypatch.setattr(
        free_list,
        "is_free",
        lambda tool, *, user_present: (
            tool.spec.name == "outer" or real(tool, user_present=user_present)
        ),
    )
    inner = WriteTool()

    class Outer(WriteTool):
        def execute(self, **params):
            return _call(ToolExecutor([inner]))

    t0 = time.monotonic()
    with gate.user_waiting():
        r = _call(ToolExecutor([Outer(name="outer")]), "outer")
    assert time.monotonic() - t0 < 1
    assert r.content.startswith("Queued for approval as w-") and inner.calls == []


def test_waiter_limit_queues_without_waiting(work_on, monkeypatch):
    monkeypatch.setattr(gate, "MAX_WAITERS", 1)
    queued = threading.Event()
    first = WriteTool()
    out = {}

    def worker():
        with gate.user_waiting(
            lambda item: (out.setdefault("item", item), queued.set())
        ):
            out["result"] = _call(ToolExecutor([first]), args={"n": 1})

    th = threading.Thread(target=worker)
    th.start()
    assert queued.wait(5)
    time.sleep(0.1)
    second = WriteTool()
    t0 = time.monotonic()
    with gate.user_waiting():
        r = _call(ToolExecutor([second]), args={"n": 2})
    assert time.monotonic() - t0 < 1
    assert r.content.startswith("Queued for approval as w-") and second.calls == []
    _store_do(lambda s: ap.decide(s, out["item"].id, False))
    th.join(5)
    assert first.calls == []


def test_duplicate_names_rejected_in_work_mode(work_on):
    with pytest.raises(WorkModeError, match="'a'"):
        ToolExecutor([WriteTool("a"), WriteTool("a")])


def test_timeout_records_unknown(work_on):
    t = WriteTool(sleep=1.0, timeout=0.2)
    out = _run_waiting(ToolExecutor([t]), approve=True)
    assert out["result"].success is False
    item = _state(out["item"].id)
    assert item.state == "unknown" and "check the outside system" in item.detail


def test_capacity_exhausted_records_not_run(work_on, monkeypatch):
    monkeypatch.setattr(_stubs._TOOL_RUNNER, "submit", lambda *a, **k: None)
    t = WriteTool()
    out = _run_waiting(ToolExecutor([t]), approve=True)
    item = _state(out["item"].id)
    assert item.state == "failed" and "nothing was run" in item.detail
    assert t.calls == []


def test_unreadable_setting_raises(work_on):
    t = WriteTool()
    ex = ToolExecutor([t])
    work_on.write_text('[work]\nenabled = "yes"\n')
    with pytest.raises(WorkModeError):
        _call(ex)
    assert t.calls == []


def test_lost_claim_reports_other_runner_outcome(work_on):
    def other_runner(item):
        def run(s):
            ap.decide(s, item.id, True)
            assert ap.claim(s, item.id)
            ap.record(s, item.id, "done", "ok")

        _store_do(run)

    t = WriteTool()
    out = _run_waiting(ToolExecutor([t]), before=other_runner)
    assert "ok" in out["result"].content
    assert t.calls == []


def test_live_registry_does_not_keep_tools_alive(work_on):
    t = WriteTool()
    ex = ToolExecutor([t])
    id_, prov = gate.live_token(t), free_list.provenance(t)
    assert gate.live_tool(id_, prov) is t
    assert gate.live_tool(id_, "mcp:other:fake_write") is None
    del ex, t
    gc.collect()
    assert gate.live_tool(id_, prov) is None


def test_describe_extra_lists_proactive_actions(work_on, tmp_path, monkeypatch):
    from openjarvis.tools import proactive_tools

    store = ApprovalStore(str(tmp_path / "approvals.db"))
    monkeypatch.setattr(proactive_tools, "_store", store)
    a = store.queue_action("send_note", "say hi", {"to": "x"}, "k", "low")
    extra = gate.describe_extra("execute_pending_actions", {"action_ids": [a.id]})
    assert "send_note" in extra and "say hi" in extra and '"to": "x"' in extra
    assert gate.describe_extra("file_write", {"action_ids": [a.id]}) == ""
    store.close()


def _set_stored_args(item, value):
    def sql(s):
        raw = item.id[2:]
        row = s._conn.execute(
            "SELECT payload FROM pending_actions WHERE id = ?", (raw,)
        ).fetchone()
        payload = json.loads(row[0])
        payload["args"] = value
        s._conn.execute(
            "UPDATE pending_actions SET payload = ? WHERE id = ?",
            (json.dumps(payload), raw),
        )
        s._conn.commit()

    _store_do(sql)


def test_unreadable_stored_args_records_not_run(work_on):
    t = WriteTool()
    out = _run_waiting(
        ToolExecutor([t]), approve=True, before=lambda i: _set_stored_args(i, None)
    )
    assert out["result"].success is False
    assert "Nothing was run" in out["result"].content
    assert t.calls == []
    item = _state(out["item"].id)
    assert item.state == "failed" and "nothing was run" in item.detail


def test_non_result_return_still_records_outcome(work_on):
    class Odd(WriteTool):
        def execute(self, **params):
            self.calls.append(params)
            return "not a ToolResult"

    t = Odd()
    ex = ToolExecutor([t])
    out = {}

    def on_queued(item):
        out["item"] = item
        _store_do(lambda s: ap.decide(s, item.id, True))

    def worker():
        with gate.user_waiting(on_queued):
            try:
                _call(ex)
            except AttributeError as exc:  # upstream behaviour for a bad return
                out["error"] = exc

    th = threading.Thread(target=worker)
    th.start()
    th.join(10)
    assert "error" in out and len(t.calls) == 1
    item = _state(out["item"].id)
    assert item.state == "unknown" and "check the outside system" in item.detail


def test_mcp_server_does_not_swallow_work_mode_error(work_on):
    from openjarvis.mcp.protocol import MCPRequest
    from openjarvis.mcp.server import MCPServer

    t = WriteTool()
    server = MCPServer([t])
    work_on.write_text('[work]\nenabled = "yes"\n')
    req = MCPRequest(
        method="tools/call", params={"name": "fake_write", "arguments": {}}, id=1
    )
    with pytest.raises(WorkModeError):
        server.handle(req)
    assert t.calls == []


@pytest.mark.asyncio
async def test_sse_tool_loop_does_not_swallow_work_mode_error(work_on, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from openjarvis.core.registry import ToolRegistry
    from openjarvis.engine._stubs import StreamChunk
    from openjarvis.server import agent_manager_routes as routes

    def refuse(self, tool_call):
        raise WorkModeError("refused")

    monkeypatch.setattr(ToolExecutor, "execute", refuse)
    ToolRegistry.register_value("fake_write", WriteTool)

    class Engine:
        async def stream_full(self, messages, *, model, **kwargs):
            yield StreamChunk(
                tool_calls=[
                    {
                        "index": 0,
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "fake_write", "arguments": "{}"},
                    }
                ],
                finish_reason="tool_calls",
            )

    manager = MagicMock()
    manager.list_messages.return_value = []
    app_state = SimpleNamespace(
        config=SimpleNamespace(memory_files=None, system_prompt=None),
        memory_backend=None,
        channel_backend=None,
        channel_bridge=None,
    )
    response = await routes._stream_managed_agent(
        manager=manager,
        agent_record={
            "id": "a1",
            "name": "A",
            "agent_type": "simple",
            "config": {
                "model": "m",
                "max_turns": 2,
                "tools": ["fake_write"],
                "mcp_tools": False,
            },
        },
        user_content="go",
        message_id="m1",
        engine=Engine(),
        bus=None,
        app_state=app_state,
    )
    with pytest.raises(WorkModeError):
        async for _ in response.body_iterator:
            pass


@pytest.mark.parametrize("mod", ["openjarvis.work.gate", "openjarvis.tools._stubs"])
def test_module_imports_alone(mod):
    import subprocess
    import sys

    r = subprocess.run(
        [sys.executable, "-c", f"import {mod}"], capture_output=True, text=True
    )
    assert r.returncode == 0, r.stderr


def test_tool_thread_never_waits(work_on, monkeypatch):
    def no_sleep(_):
        raise AssertionError("waited on a tool thread")

    monkeypatch.setattr(gate.time, "sleep", no_sleep)
    t = WriteTool()
    ex = ToolExecutor([t])
    out = {}

    def worker():
        with gate.user_waiting():
            out["may_wait"] = gate.may_wait()
            t0 = time.monotonic()
            out["result"] = _call(ex)
            out["secs"] = time.monotonic() - t0

    th = threading.Thread(target=worker, name="openjarvis-tool-x")
    th.start()
    th.join(10)
    assert out["may_wait"] is False and out["secs"] < 1
    assert out["result"].content.startswith("Queued for approval as w-")
    assert t.calls == []


def test_card_timeout_is_the_executor_timeout(work_on):
    t = WriteTool(timeout=0)  # no own timeout: the executor default applies
    _call(ToolExecutor([t], default_timeout=7.0))

    def payload(s):
        row = s._conn.execute("SELECT payload FROM pending_actions").fetchone()
        return json.loads(row[0])

    assert _store_do(payload)["timeout"] == 7.0


def test_finish_retries_a_busy_outcome_write(work_on, monkeypatch):
    item = _store_do(lambda s: ap.queue(s, "fake_write", "m:C", {}, timeout=1.0))
    _store_do(lambda s: ap.decide(s, item.id, True))
    assert _store_do(lambda s: ap.claim(s, item.id))
    real, busy = ap._write, [True]

    def flaky(*a, **kw):
        if busy and "work_outcomes" in a[1]:
            busy.pop()
            return None
        return real(*a, **kw)

    monkeypatch.setattr(ap, "_write", flaky)
    res = ToolResult(tool_name="fake_write", content="ok")
    gate.finish(gate.Approval(item.id, {}, None), res, False, False)
    assert busy == [] and _state(item.id).state == "done"


def _listed_while_waiting(ex, approve=None):
    """Run a waiting call; the waiting_items() snapshot seen during the wait."""
    seen = {}

    def before(item):
        def watch():
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                now = gate.waiting_items()
                if item.id in now:
                    seen["until"], seen["at"] = now[item.id], time.time()
                    return
                time.sleep(0.01)

        threading.Thread(target=watch, daemon=True).start()

    out = _run_waiting(ex, approve=approve, before=before, delay=0.4)
    return out, seen


def test_waiting_items_tracks_only_live_waits(work_on, monkeypatch):
    t = WriteTool()
    out, seen = _listed_while_waiting(ToolExecutor([t]), approve=True)
    assert out["result"].success
    assert abs(seen["until"] - seen["at"] - gate.WAIT_SECONDS) < 1
    assert gate.waiting_items() == {}

    monkeypatch.setattr(gate, "WAIT_SECONDS", 0.5)
    same = ToolExecutor([WriteTool()])  # dedupe needs the same live instance
    first, seen = _listed_while_waiting(same)
    assert "still waiting" in first["result"].content and "until" in seen
    assert gate.waiting_items() == {}

    r = _call(ToolExecutor([WriteTool()]), args={"x": "unattended"})
    assert r.content.startswith("Queued for approval as w-")
    assert gate.waiting_items() == {}

    retry, seen = _listed_while_waiting(same)
    assert retry["item"].id == first["item"].id and "until" in seen
    assert gate.waiting_items() == {}
    copy = gate.waiting_items()
    copy["w-x"] = 1.0
    assert gate.waiting_items() == {}


def test_waiting_items_keeps_a_later_waiter_on_the_same_id(work_on, monkeypatch):
    item = _store_do(lambda s: ap.queue(s, "fake_write", "p", {"x": 1}, timeout=30.0))

    def waiter():
        _store_do(lambda s: gate._wait(s, "fake_write", item.id))

    monkeypatch.setattr(gate, "WAIT_SECONDS", 0.3)
    early = threading.Thread(target=waiter)
    early.start()
    time.sleep(0.1)
    monkeypatch.setattr(gate, "WAIT_SECONDS", 5.0)
    later = threading.Thread(target=waiter)  # same id, later deadline
    later.start()
    early.join(5)  # the early wait timed out first
    assert item.id in gate.waiting_items()
    _store_do(
        lambda s: ap.transition(
            s, ap._raw(item.id), ap.STATUS_PENDING, ap.STATUS_EXPIRED, work=True
        )
    )
    later.join(5)
    assert not later.is_alive() and gate.waiting_items() == {}
