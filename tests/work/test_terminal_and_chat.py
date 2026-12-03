"""One gate for terminal and chat: `jarvis work` and server chat wait for the click."""

import json
import threading
import time
from types import SimpleNamespace

import pytest

from openjarvis.agents._stubs import AgentResult
from openjarvis.core.types import ToolCall, ToolResult
from openjarvis.server.models import ChatCompletionRequest, ChatMessage
from openjarvis.tools._stubs import BaseTool, ToolExecutor, ToolSpec
from openjarvis.work import approvals as ap
from openjarvis.work import free_list, gate, runner


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(gate, "WAIT_SECONDS", 3.0)
    monkeypatch.setattr(gate, "POLL_SECONDS", 0.05)


_QUEUED = SimpleNamespace(items=[], event=threading.Event())


@pytest.fixture(autouse=True)
def queued(monkeypatch):
    """Signal each queued item, so tests need not poll (polling writes)."""
    _QUEUED.items, _QUEUED.event = [], threading.Event()
    real = ap.queue

    def spy(*a, **kw):
        item = real(*a, **kw)
        _QUEUED.items.append(item)
        _QUEUED.event.set()
        return item

    monkeypatch.setattr(ap, "queue", spy)
    return _QUEUED


def _store_do(fn):
    s = ap.work_store()
    try:
        return fn(s)
    finally:
        s.close()


def _pending():
    return _store_do(ap.list_pending)


def _approve_when_queued(approve=True, timeout=5.0):
    """Decide the first work item queued, from another thread."""
    seen = {}
    q = _QUEUED

    def go():
        if q.event.wait(timeout):
            seen["item"] = q.items[0]
            _store_do(lambda s: ap.decide(s, q.items[0].id, approve))

    th = threading.Thread(target=go, daemon=True)
    th.start()
    return th, seen


class FakeClient:
    def __init__(self):
        self.calls = []

    def call_tool(self, name, params):
        self.calls.append((name, params))
        return {"content": [{"type": "text", "text": f"{name} done"}]}

    def close(self):
        pass


def _adapter(name="add_comment", client=None, server="trello"):
    from openjarvis.tools.mcp_adapter import MCPToolAdapter

    spec = ToolSpec(name=name, description="", parameters={})
    return MCPToolAdapter(client or FakeClient(), spec, server)


class WriteTool(BaseTool):
    tool_id = "fake_write"

    def __init__(self):
        self.calls = []

    @property
    def spec(self):
        return ToolSpec(name="fake_write", description="w")

    def execute(self, **params):
        self.calls.append(params)
        return ToolResult(tool_name="fake_write", content="wrote it")


class ToolAgent:
    """Stands in for the model: each run calls one tool through an executor."""

    def __init__(self, tool, args, model="claude-x", on_run=None):
        self._model = model
        self._executor = ToolExecutor([tool])
        self._name, self._args = tool.spec.name, args
        self._on_run = on_run
        self.inputs = []

    def run(self, text, context=None, **kw):
        self.inputs.append(text)
        if self._on_run:
            self._on_run(self)
        res = self._executor.execute(
            ToolCall(id="1", name=self._name, arguments=json.dumps(self._args))
        )
        return AgentResult(content=res.content, turns=1)


def _reader(*lines):
    it = iter(lines)
    return lambda: next(it, None)


# -- terminal ---------------------------------------------------------------


def _loop(agent, *lines, running):
    from openjarvis.cli import work_cmd

    store = ap.work_store()
    try:
        orig = work_cmd.server_running
        work_cmd.server_running = lambda config: running
        try:
            work_cmd.run_loop(agent, SimpleNamespace(), store, read=_reader(*lines))
        finally:
            work_cmd.server_running = orig
    finally:
        store.close()


def test_typed_yes_approves_nothing(work_on, capsys):
    item = _store_do(lambda s: ap.queue(s, "fake_write", "m:C", {"x": 1}, timeout=30.0))
    raw = item.id[2:]
    agent = ToolAgent(WriteTool(), {})
    _loop(agent, f"yes {raw}", f"approve {item.id}", running=True)
    out = capsys.readouterr().out
    assert out.count("Typed approvals do nothing") == 2
    assert agent.inputs == []
    assert _store_do(lambda s: ap.get(s, item.id)).state == "waiting"


def test_terminal_waits_when_server_runs(work_on, capsys):
    (work_on.parent / "work-sources.toml").write_text('trello = "propose"\n')
    client = FakeClient()
    agent = ToolAgent(_adapter(client=client), {"cardId": "c1", "text": "hi"})
    th, seen = _approve_when_queued()
    _loop(agent, "comment on it", running=True)
    th.join(5)
    assert client.calls == [("add_comment", {"cardId": "c1", "text": "hi"})]
    out = capsys.readouterr().out
    assert out.count("Approve in the browser (jarvis serve):") == 1
    assert seen["item"].id in out
    assert "add_comment done" in out
    assert _store_do(lambda s: ap.get(s, seen["item"].id)).state == "done"


def test_terminal_queues_when_server_down(work_on, capsys, monkeypatch):
    (work_on.parent / "work-sources.toml").write_text('trello = "propose"\n')

    def boom(_s):
        raise AssertionError("must not wait")

    monkeypatch.setattr(gate.time, "sleep", boom)
    client = FakeClient()
    agent = ToolAgent(_adapter(client=client), {"cardId": "c1", "text": "hi"})
    t0 = time.monotonic()
    _loop(agent, "comment on it", running=False)
    assert time.monotonic() - t0 < 2
    out = capsys.readouterr().out
    (item,) = _pending()
    assert item.id in out
    assert "runs after you approve it in the browser" in out
    assert "jarvis serve" in out
    assert client.calls == []


def test_server_running_probes_health(work_on, monkeypatch):
    from urllib.error import HTTPError, URLError

    from openjarvis.cli import work_cmd

    seen = []

    def fake(url, timeout):
        seen.append((url, timeout))
        raise result

    monkeypatch.setattr(work_cmd, "local_urlopen", fake)
    cfg = SimpleNamespace(server=SimpleNamespace(host="0.0.0.0", port=8123))
    result = URLError("refused")
    assert work_cmd.server_running(cfg) is False
    result = HTTPError("u", 503, "engine down", None, None)
    assert work_cmd.server_running(cfg) is True  # it answered: the bell works
    assert seen[0] == ("http://127.0.0.1:8123/health", 1.0)


# -- server chat ------------------------------------------------------------


def _request(model, text="do it"):
    return ChatCompletionRequest(
        model=model, messages=[ChatMessage(role="user", content=text)]
    )


def _chat(agent, model, text="do it", **kw):
    from openjarvis.server.routes import _handle_agent

    out = {}

    def worker():
        out["resp"] = _handle_agent(agent, model, _request(model, text), **kw)

    th = threading.Thread(target=worker)
    th.start()
    return th, out


@pytest.mark.parametrize("traced", [False, True])
def test_server_chat_waits(work_on, traced):
    saved = []
    store = SimpleNamespace(save=saved.append) if traced else None
    tool = WriteTool()
    agent = ToolAgent(tool, {"x": "chat"})
    approver, _ = _approve_when_queued()
    th, out = _chat(agent, "claude-x", trace_store=store)
    th.join(10)
    approver.join(5)
    assert out["resp"].choices[0].message.content == "wrote it"
    assert tool.calls == [{"x": "chat"}]
    assert len(saved) == (1 if traced else 0)


def test_server_chat_wait_holds_no_agent_lock(work_on):
    from openjarvis.server.routes import _get_agent_model_lock

    class TwoChats(ToolAgent):
        def run(self, text, context=None, **kw):
            if text == "b":  # chat B: no tool call
                return AgentResult(content="b done", turns=1)
            return super().run(text, context, **kw)

    tool = WriteTool()
    agent = TwoChats(tool, {"x": "a"})
    th_a, out_a = _chat(agent, "claude-x", text="a")
    assert _QUEUED.event.wait(5)
    (item,) = _QUEUED.items  # chat A is waiting for its click
    assert not _get_agent_model_lock(agent).locked()
    th_b, out_b = _chat(agent, "claude-x", text="b")
    th_b.join(3)
    assert out_b["resp"].choices[0].message.content == "b done"
    assert th_a.is_alive()  # B finished while A still waits
    _store_do(lambda s: ap.decide(s, item.id, True))
    th_a.join(5)
    assert out_a["resp"].choices[0].message.content == "wrote it"


def test_model_override_chat_does_not_wait(work_on, monkeypatch):
    from openjarvis.server.routes import _get_agent_model_lock

    def boom(_s):
        raise AssertionError("must not wait")

    monkeypatch.setattr(gate.time, "sleep", boom)
    held = []
    tool = WriteTool()
    agent = ToolAgent(
        tool,
        {"x": 1},
        on_run=lambda a: held.append(_get_agent_model_lock(a).locked()),
    )
    th, out = _chat(agent, "claude-other")
    th.join(5)
    assert held == [True]
    assert (
        out["resp"].choices[0].message.content.startswith("Queued for approval as w-")
    )
    assert tool.calls == []
    assert agent._model == "claude-x"


def test_work_off_chat_scope_is_upstream_lock(work_off):
    lock = threading.Lock()
    agent = SimpleNamespace(_model="m")
    assert gate.chat_scope(agent, None, lambda a: lock) is lock
    assert gate.chat_scope(agent, "other", lambda a: lock) is lock
    tool = WriteTool()
    th, out = _chat(ToolAgent(tool, {"x": 1}), "m")
    th.join(5)
    assert tool.calls == [{"x": 1}]


# -- work tools -------------------------------------------------------------


def _trello_config(tmp_path):
    from tests.mcp.test_trello_readonly_config import _trello_entry

    return SimpleNamespace(
        tools=SimpleNamespace(
            mcp=SimpleNamespace(enabled=True, servers=json.dumps([_trello_entry()]))
        ),
        _config_dir=tmp_path,
    )


@pytest.fixture
def fake_mcp(monkeypatch):
    """The real loader, with a fake client serving every recorded Trello tool."""
    import openjarvis.mcp.client as client_mod
    import openjarvis.mcp.transport as transport_mod
    from tests.mcp.test_trello_readonly_config import (
        TRELLO_READ_TOOLS,
        TRELLO_WRITE_TOOLS,
    )

    class Client(FakeClient):
        def __init__(self, transport):
            super().__init__()

        def initialize(self):
            pass

        def list_tools(self):
            return [
                ToolSpec(name=n, description="", parameters={})
                for n in [*TRELLO_READ_TOOLS, *TRELLO_WRITE_TOOLS]
            ]

    monkeypatch.setattr(client_mod, "MCPClient", Client)
    monkeypatch.setattr(transport_mod, "StdioTransport", lambda command: None)


def test_build_work_tools_has_no_wrappers(work_on, tmp_path, fake_mcp):
    import importlib

    from openjarvis.tools import mail_draft
    from openjarvis.tools import work_assistant_tools as wat

    importlib.reload(mail_draft)  # registries are cleared per test
    # Writes are offered only for sources set to propose (stage 4).
    (tmp_path / "work-sources.toml").write_text(
        'mail = "propose"\ntrello = "propose"\n'
    )
    tools = wat.build_work_tools(_trello_config(tmp_path), interactive=True)
    by_name = {t.spec.name: t for t in tools}
    writes = set(wat.GATED_TRELLO_WRITES)
    assert writes | {"save_mail_draft"} <= set(by_name)
    assert not any(n.startswith("propose_") for n in by_name)
    for n in writes:
        assert free_list.provenance(by_name[n]) == f"mcp:trello:{n}"
        assert by_name[n].server == "trello"
    for n in writes | {"save_mail_draft"}:
        assert not free_list.is_free(by_name[n], user_present=True)
    reads = wat.build_work_tools(_trello_config(tmp_path), interactive=False)
    assert not {t.spec.name for t in reads} & (writes | {"save_mail_draft"})


def test_build_work_tools_has_no_writes_with_work_off(work_off, tmp_path, fake_mcp):
    from openjarvis.tools import work_assistant_tools as wat

    tools = wat.build_work_tools(_trello_config(tmp_path), interactive=True)
    names = {t.spec.name for t in tools}
    assert names and not names & set(wat.GATED_TRELLO_WRITES)
    assert "save_mail_draft" not in names


def test_trello_write_runs_from_stored_content_on_server(work_on, monkeypatch):
    import openjarvis.mcp.loader as loader

    (work_on.parent / "work-sources.toml").write_text('trello = "propose"\n')

    work_on.write_text(
        "[work]\nenabled = true\n[tools.mcp]\nenabled = true\n"
        'servers = \'[{"name": "trello", "command": "npx"}]\'\n'
    )
    client = FakeClient()
    seen = []

    def fake_loader(cfg):
        (entry,) = cfg.servers
        seen.append(entry)
        assert entry["include_tools"] == ["move_card"]
        return [_adapter("move_card", client)], []

    monkeypatch.setattr(loader, "load_mcp_tools_from_config", fake_loader)
    args = {"idCard": "c1", "listId": "l2"}
    item = _store_do(
        lambda s: ap.queue(s, "move_card", "mcp:trello:move_card", args, timeout=30.0)
    )
    _store_do(lambda s: ap.decide(s, item.id, True))
    done = runner.run_item(item.id)
    assert done.state == "done"
    assert client.calls == [("move_card", args)]
    assert len(seen) == 1
    runner.run_item(item.id)  # a second run claims nothing
    assert len(client.calls) == 1


def test_mail_draft_runs_through_gate(work_on, monkeypatch, tmp_path):
    from tests.tools.test_mail_draft import ARGS, make_tool

    tool, fake = make_tool(monkeypatch, tmp_path)
    res = ToolExecutor([tool]).execute(
        ToolCall(id="1", name="save_mail_draft", arguments=json.dumps(ARGS))
    )
    assert res.content.startswith("Queued for approval as w-")
    assert fake.appended == []
    item_id = res.metadata["work_approval"]
    (item,) = _pending()
    assert item.id == item_id and item.args == ARGS
    _store_do(lambda s: ap.decide(s, item_id, True))
    assert runner.run_item(item_id).state == "done"
    runner.run_item(item_id)
    assert len(fake.appended) == 1
    assert b"Subject: Hi" in fake.appended[0][3]


def test_server_chat_can_wait_for_an_agent_run_click(work_on):
    class RunAgent:
        _model = "claude-x"

        def run(self, text, context=None, **kw):
            run_id = gate.approve_agent_run("claude_code", text)
            return AgentResult(content=f"started {run_id}", turns=1)

    approver, seen = _approve_when_queued()
    th, out = _chat(RunAgent(), "claude-x")
    th.join(10)
    approver.join(5)
    assert out["resp"].choices[0].message.content == f"started {seen['item'].id}"
