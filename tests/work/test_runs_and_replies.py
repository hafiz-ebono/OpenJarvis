"""claude_code runs need one click (R9, R10); channels reply only to listed senders
(R15); rlm stays step-gated (R11)."""

import ast
import asyncio
import inspect
import json
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from openjarvis.core.types import ToolCall
from openjarvis.tools._stubs import ToolExecutor
from openjarvis.work import approvals as ap
from openjarvis.work import gate, runner
from openjarvis.work.policy import (
    WorkModeError,
    agent_run_env,
    reply_allowed,
    reply_senders,
    work_mode,
)

from .test_gate import WriteTool

pytest.importorskip("fastapi", reason="openjarvis[server] not installed")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

SRC = Path(__file__).resolve().parents[2] / "src" / "openjarvis"
LISTED = "+15550000001"
UNLISTED = "+15550000002"


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(gate, "WAIT_SECONDS", 2.0)
    monkeypatch.setattr(gate, "POLL_SECONDS", 0.05)


@pytest.fixture
def listed(work_on):
    work_on.write_text(
        "[work]\nenabled = true\nreply_senders = "
        f'["slack:U1", "twilio:{LISTED}", "sendblue:{LISTED}", '
        '"imessage:chat-1"]\n'
    )
    return work_on


def _store_do(fn):
    s = ap.work_store()
    try:
        return fn(s)
    finally:
        s.close()


# ---------------------------------------------------------------- setting


def test_reply_senders_setting(work_on):
    work_on.write_text('[work]\nenabled = true\nreply_senders = ["slack:U1"]\n')
    assert reply_senders() == frozenset({"slack:U1"})
    assert reply_allowed("slack", "U1") is True
    assert reply_allowed("slack", "U2") is False
    for bad in ['"x"', "[1]"]:
        work_on.write_text(f"[work]\nenabled = true\nreply_senders = {bad}\n")
        with pytest.raises(WorkModeError, match="reply_senders"):
            reply_senders()
        with pytest.raises(WorkModeError):
            work_mode()
    work_on.write_text("[work]\nenabled = true\n")
    assert reply_senders() == frozenset()
    assert reply_allowed("slack", "U1") is False


# ---------------------------------------------------------------- bridge


def _bridge(tmp_path, **kw):
    from openjarvis.core.events import EventBus
    from openjarvis.server.channel_bridge import ChannelBridge
    from openjarvis.server.session_store import SessionStore

    store = SessionStore(db_path=str(tmp_path / "sessions.db"))
    return ChannelBridge(channels={}, session_store=store, bus=EventBus(), **kw)


def test_unlisted_sender_gets_no_reply(listed, tmp_path):
    system = MagicMock()
    system.ask.return_value = {"content": "answer"}
    bridge = _bridge(tmp_path, system=system)
    assert bridge.handle_incoming("U2", "hi", "slack") == ""
    assert bridge.handle_incoming("U2", "/agent a do it", "slack") == ""
    system.ask.assert_not_called()
    assert bridge.handle_incoming("U1", "hi", "slack") == "answer"
    system.ask.assert_called_once()


def test_reply_tool_actions_still_gated(listed, tmp_path):
    tool = WriteTool()

    class Agent:
        def run(self, text):
            ex = ToolExecutor([tool])
            res = ex.execute(ToolCall(id="1", name="fake_write", arguments="{}"))
            return SimpleNamespace(content=res.content)

    bridge = _bridge(tmp_path, deep_research_agent=Agent())
    reply = bridge.handle_incoming("U1", "write it", "slack")
    assert "Queued for approval as w-" in reply
    assert tool.calls == []


# ---------------------------------------------------------------- slack, iMessage


def _fake_agent_cls(runs):
    class FakeAgent:
        def __init__(self, *a, **kw):
            pass

        def run(self, text):
            runs.append(text)
            return SimpleNamespace(content="ok")

    return FakeAgent


def test_slack_dm_and_imessage_handler_check_sender(listed, tmp_path, monkeypatch):
    import openjarvis.agents.deep_research as dr
    import openjarvis.core.config as core_config
    import openjarvis.engine.ollama as ollama
    import openjarvis.security as security
    import openjarvis.server.agent_manager_routes as amr
    from openjarvis.channels import imessage_daemon, slack_daemon

    runs: list[str] = []
    monkeypatch.setattr(dr, "DeepResearchAgent", _fake_agent_cls(runs))
    monkeypatch.setattr(amr, "_build_deep_research_tools", lambda **kw: [object()])

    # Slack: capture the DM handler run_slack_daemon registers.
    captured = {}

    class App:
        def __init__(self, token):
            pass

        def event(self, name):
            def deco(fn):
                captured["dm"] = fn
                return fn

            return deco

    class Handler:
        def __init__(self, app, token):
            pass

        def start(self):
            pass

    for name, attrs in {
        "slack_bolt": {"App": App},
        "slack_bolt.adapter": {},
        "slack_bolt.adapter.socket_mode": {"SocketModeHandler": Handler},
    }.items():
        monkeypatch.setitem(sys.modules, name, types.SimpleNamespace(**attrs))
    monkeypatch.setattr(ollama, "OllamaEngine", lambda *a, **kw: object())
    monkeypatch.setattr(
        security,
        "setup_security",
        lambda *a: SimpleNamespace(
            engine=object(), capability_policy=None, rate_limiter=None
        ),
    )
    monkeypatch.setattr(core_config, "load_config", lambda: None)
    monkeypatch.setattr(slack_daemon.signal, "signal", lambda *a: None)
    monkeypatch.setattr(slack_daemon, "_PID_FILE", str(tmp_path / "slack.pid"))
    slack_daemon.run_slack_daemon("bot", "app")

    said: list[str] = []
    say = lambda text, thread_ts=None: said.append(text)  # noqa: E731
    captured["dm"]({"text": "hi", "ts": "1", "user": "U2"}, say)
    assert said == [] and runs == []
    captured["dm"]({"text": "hi", "ts": "1", "user": "U1"}, say)
    assert runs == ["hi"] and said

    # iMessage: capture the handler the bind route gives the daemon.
    runs.clear()
    got = threading.Event()
    handlers = {}

    def fake_run_daemon(**kw):
        handlers["h"] = kw["handler"]
        got.set()

    monkeypatch.setattr(imessage_daemon, "is_running", lambda: False)
    monkeypatch.setattr(imessage_daemon, "run_daemon", fake_run_daemon)
    manager = MagicMock()
    manager.get_agent.return_value = {"id": "a"}
    manager.bind_channel.return_value = {"id": "b"}
    app = FastAPI()
    app.include_router(amr.create_agent_manager_router(manager)[0])
    app.state.engine = object()
    client = TestClient(app)
    for chat, expected in (("chat-2", ""), ("chat-1", "ok")):
        got.clear()
        r = client.post(
            "/v1/managed-agents/a/channels",
            json={"channel_type": "imessage", "config": {"identifier": chat}},
        )
        assert r.status_code == 200
        assert got.wait(5)
        assert handlers["h"]("hi") == expected
    assert runs == ["hi"]


def test_system_and_channel_agent_check_sender(listed):
    from openjarvis.agents.channel_agent import ChannelAgent
    from openjarvis.channels._stubs import ChannelMessage
    from openjarvis.system.core import JarvisSystem

    handlers = []
    channel = MagicMock()
    channel.on_message.side_effect = handlers.append
    system = SimpleNamespace(
        session_store=MagicMock(),
        agent_name="none",
        ask=MagicMock(return_value={"content": "answer"}),
    )
    JarvisSystem.wire_channel(system, channel)
    runs: list[str] = []
    agent = ChannelAgent(channel, _fake_agent_cls(runs)())
    on_system, on_agent = handlers

    def msg(sender):
        return ChannelMessage("slack", sender, "hi", conversation_id="c")

    on_system(msg("U2"))
    on_agent(msg("U2"))
    agent.shutdown()  # waits for anything submitted
    system.ask.assert_not_called()
    assert runs == [] and channel.send.call_count == 0
    on_system(msg("U1"))
    agent = ChannelAgent(channel, _fake_agent_cls(runs)())
    handlers[-1](msg("U1"))
    agent.shutdown()
    system.ask.assert_called_once()
    assert runs == ["hi"] and channel.send.call_count == 2


# ---------------------------------------------------------------- webhooks


@pytest.fixture
def sync_threads(monkeypatch):
    """Webhook background work runs on the loop, in order (a sync point)."""

    async def to_thread(fn, *a, **kw):
        return fn(*a, **kw)

    monkeypatch.setattr(asyncio, "to_thread", to_thread)


def _wait_for(cond):
    deadline = time.monotonic() + 5
    while not cond():
        assert time.monotonic() < deadline
        time.sleep(0.02)


def test_twilio_and_sendblue_send_no_ack_to_unlisted(listed, monkeypatch, sync_threads):
    from openjarvis.server.webhook_routes import create_webhook_router

    sent: list[tuple[str, str]] = []

    class Client:
        def __init__(self, sid, tok):
            self.messages = self

        def create(self, body, from_, to):
            sent.append(("twilio", to))

    monkeypatch.setitem(sys.modules, "twilio", types.SimpleNamespace())
    monkeypatch.setitem(
        sys.modules, "twilio.rest", types.SimpleNamespace(Client=Client)
    )
    monkeypatch.setattr(
        "openjarvis.server.webhook_routes._validate_twilio_signature",
        lambda *a: True,
    )

    class SendBlue:
        webhook_secret = "s"

        def send(self, to, text):
            sent.append(("sendblue", to))

    bridge = MagicMock()
    bridge.handle_incoming.return_value = ""
    app = FastAPI()
    app.include_router(
        create_webhook_router(
            bridge=bridge, twilio_auth_token="t", sendblue_channel=SendBlue()
        )
    )
    mgr = MagicMock()
    mgr.list_agents.return_value = [{"id": "a"}]
    mgr.list_channel_bindings.return_value = [
        {
            "channel_type": "twilio",
            "config": {
                "account_sid": "sid",
                "auth_token": "tok",
                "phone_number": "+15550000009",
            },
        }
    ]
    app.state.agent_manager = mgr
    client = TestClient(app, headers={"x-sendblue-secret": "s"})

    def twilio(n):
        client.post("/webhooks/twilio", data={"From": n, "Body": "hi"})

    def sendblue(n):
        client.post("/webhooks/sendblue", json={"from_number": n, "content": "hi"})

    for kind, post in (("twilio", twilio), ("sendblue", sendblue)):
        post(UNLISTED)
        post(LISTED)  # its ack proves the unlisted one was handled first
        _wait_for(lambda: (kind, LISTED) in sent)
        assert (kind, UNLISTED) not in sent
    calls = [c.args[0] for c in bridge.handle_incoming.call_args_list]
    assert calls == [LISTED, LISTED]


# ---------------------------------------------------------------- every path


# Functions that run an agent for an inbound sender -> the function whose source
# must call reply_allowed( (None: itself; else the only entry that reaches it).
REPLY_PATHS = {
    "server/channel_bridge.py::_handle_chat": "server/channel_bridge.py::"
    "handle_incoming",
    "channels/slack_daemon.py::handle_dm": None,
    "server/agent_manager_routes.py::handler": None,
    "server/webhook_routes.py::_handle_twilio": None,
    "server/webhook_routes.py::_handle_and_reply": None,
    "system/core.py::_on_channel_message": None,
    "agents/channel_agent.py::_process_message": "agents/channel_agent.py::"
    "_handle_message",
}
# Calls that answer the signed-in user (API routes, chat), not an inbound sender.
NOT_INBOUND = {
    "server/agent_manager_routes.py::_run": "thread helper (contextvars run)",
    "server/agent_manager_routes.py::_run_agent": "managed-agent chat route",
    "server/daemon.py::run_server": "uvicorn server.run",
    "server/digest_routes.py::_generate_digest_sync": "digest API route",
    "server/research_router.py::_run": "research API route",
    "server/routes.py::_handle_agent": "chat API",
    "server/stream_bridge.py::_run_agent": "chat API stream",
    "system/core.py::ask": "JarvisSystem.ask itself",
}


def _functions():
    """``file::function`` -> source, over the scanned files."""
    files = [
        *sorted(SRC.glob("server/**/*.py")),
        *sorted(SRC.glob("channels/**/*.py")),
        SRC / "system/core.py",
        SRC / "agents/channel_agent.py",
    ]
    funcs, hits = {}, set()
    for f in files:
        text = f.read_text()
        rel = f.relative_to(SRC).as_posix()

        def walk(node, fn):
            for ch in ast.iter_child_nodes(node):
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    funcs[f"{rel}::{ch.name}"] = ast.get_source_segment(text, ch)
                    walk(ch, ch.name)
                    continue
                if (
                    isinstance(ch, ast.Call)
                    and isinstance(ch.func, ast.Attribute)
                    and ch.func.attr in ("run", "ask", "handle_incoming")
                    and not (
                        isinstance(ch.func.value, ast.Name)
                        and ch.func.value.id in ("subprocess", "asyncio")
                    )
                ):
                    hits.add(f"{rel}::{fn}")
                walk(ch, fn)

        walk(ast.parse(text), "<module>")
    return funcs, hits


def test_every_agent_reply_path_checks_sender():
    funcs, hits = _functions()
    unclassified = hits - set(REPLY_PATHS) - set(NOT_INBOUND)
    assert not unclassified, f"classify in REPLY_PATHS or NOT_INBOUND: {unclassified}"
    for path, checker in REPLY_PATHS.items():
        assert path in hits, f"{path} no longer runs an agent; update the list"
        assert "reply_allowed(" in funcs[checker or path], checker or path


# ---------------------------------------------------------------- claude_code


def _claude_code(monkeypatch, tmp_path):
    from openjarvis.agents.claude_code import ClaudeCodeAgent

    agent = ClaudeCodeAgent(MagicMock(), "claude-test", workspace=str(tmp_path))
    monkeypatch.setattr(agent, "_ensure_runner", lambda: tmp_path)
    calls: list[dict] = []

    def fake_run(argv, **kw):
        calls.append(kw)
        return SimpleNamespace(returncode=0, stdout="done", stderr="")

    monkeypatch.setattr("openjarvis.agents.claude_code.subprocess.run", fake_run)
    return agent, calls


def _items():
    def go(s):
        rows = s._conn.execute(
            "SELECT id FROM pending_actions WHERE action_type = 'claude_code'"
        ).fetchall()
        return [ap.get(s, r[0]) for r in rows]

    return _store_do(go)


def _run_waiting(agent, approve=True):
    out = {}

    def on_queued(item):
        def later():
            time.sleep(0.2)
            _store_do(lambda s: ap.decide(s, item.id, approve))

        threading.Thread(target=later, daemon=True).start()

    def worker():
        with gate.user_waiting(on_queued):
            try:
                out["result"] = agent.run("fix the build")
            except WorkModeError as exc:
                out["error"] = exc

    t = threading.Thread(target=worker)
    t.start()
    t.join(10)
    return out


def test_claude_code_run_needs_a_click(work_on, monkeypatch, tmp_path):
    agent, calls = _claude_code(monkeypatch, tmp_path)
    with pytest.raises(WorkModeError, match="start it again"):
        agent.run("fix the build")
    assert calls == []
    [item] = _items()
    assert item.state == "expired"
    assert item.description.endswith(ap.UNOBSERVED_NOTE)

    out = _run_waiting(agent, approve=True)
    assert out["result"].content == "done"
    assert len(calls) == 1
    done = [i for i in _items() if i.state == "done"]
    assert len(done) == 1 and done[0].detail == "run started"
    assert done[0].description.endswith(ap.UNOBSERVED_NOTE)

    out = _run_waiting(agent, approve=False)
    assert "rejected" in str(out["error"])
    assert len(calls) == 1


def test_claude_code_run_gets_no_access_key(work_on, monkeypatch, tmp_path):
    work_on.write_text(
        '[work]\nenabled = true\n[server.auth]\napi_key = "server-key-test"\n'
    )
    monkeypatch.setenv("OPENJARVIS_API_KEY", "access-key-test")
    monkeypatch.setenv("SOME_COPY", "server-key-test")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "anthropic-test")
    agent, calls = _claude_code(monkeypatch, tmp_path)
    _run_waiting(agent)
    [kw] = calls
    env = kw["env"]
    assert "OPENJARVIS_API_KEY" not in env and "SOME_COPY" not in env
    assert env["ANTHROPIC_API_KEY"] == "anthropic-test"


def test_runner_never_starts_agent_runs(work_on, monkeypatch, tmp_path):
    item = _store_do(
        lambda s: ap.queue(
            s,
            "claude_code",
            "agent_run:claude_code",
            {"task": "x"},
            timeout=0,
            unobserved=True,
        )
    )
    _store_do(lambda s: ap.decide(s, item.id, True))
    ran = []
    monkeypatch.setattr(
        "openjarvis.agents.claude_code.subprocess.run", lambda *a, **k: ran.append(a)
    )
    after = runner.run_item(item.id)
    assert after.state == "failed" and after.detail == runner.AGENT_RUN
    assert ran == []


# ---------------------------------------------------------------- rlm, others


def test_rlm_has_no_run_gate(work_on):
    from openjarvis.agents.rlm import RLMAgent, _RLMReplTool

    assert "approve_agent_run" not in inspect.getsource(RLMAgent.run)
    repl = MagicMock()
    ex = ToolExecutor([_RLMReplTool(repl)])
    res = ex.execute(
        ToolCall(id="1", name="rlm_repl", arguments=json.dumps({"code": "1"}))
    )
    assert res.content.startswith("Queued for approval as w-")
    repl.execute.assert_not_called()


def test_opencode_openhands_still_refused(work_on):
    from openjarvis.agents.opencode import OpenCodeAgent
    from openjarvis.agents.openhands import OpenHandsAgent

    for cls in (OpenCodeAgent, OpenHandsAgent):
        with pytest.raises(WorkModeError, match="not available"):
            cls(MagicMock(), "claude-test")


def test_work_off_replies_and_runs_unchanged(work_off, monkeypatch, tmp_path):
    assert reply_allowed("slack", "anyone") is True
    assert agent_run_env() is None
    system = MagicMock()
    system.ask.return_value = {"content": "answer"}
    assert _bridge(tmp_path, system=system).handle_incoming("U2", "hi", "x") == (
        "answer"
    )
    agent, calls = _claude_code(monkeypatch, tmp_path)
    assert agent.run("fix").content == "done"
    assert calls[0]["env"] is None
    assert _items() == []
