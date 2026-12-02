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
        f'"imessage:{LISTED}", "telegram:42", "discord:42", '
        f'"email:{LISTED}", "gmail:{LISTED}", "bluebubbles:{LISTED}"]\n'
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


def test_sender_match_is_normalized_and_direct_only(work_on):
    work_on.write_text('[work]\nenabled = true\nreply_senders = [" Slack:U1 "]\n')
    assert reply_allowed("slack", "u1 ") is True
    assert reply_allowed("slack", "U1", direct=False) is False


def test_mail_never_gets_auto_replies(listed):
    """A From header is not an authenticated sender (anyone can write it)."""
    assert reply_allowed("email", LISTED) is False
    assert reply_allowed("gmail", LISTED) is False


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


def test_slack_dm_checks_sender_and_dm(listed, tmp_path, monkeypatch):
    import openjarvis.agents.deep_research as dr
    import openjarvis.core.config as core_config
    import openjarvis.engine.ollama as ollama
    import openjarvis.security as security
    import openjarvis.server.agent_manager_routes as amr
    from openjarvis.channels import slack_daemon

    runs: list[str] = []
    monkeypatch.setattr(dr, "DeepResearchAgent", _fake_agent_cls(runs))
    monkeypatch.setattr(amr, "_build_deep_research_tools", lambda **kw: [object()])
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
    dm = captured["dm"]
    dm({"text": "hi", "ts": "1", "user": "U2", "channel_type": "im"}, say)
    dm({"text": "hi", "ts": "1", "user": "U1", "channel_type": "channel"}, say)
    dm({"text": "hi", "ts": "1", "user": "U1", "channel_type": "mpim"}, say)
    assert said == [] and runs == []
    dm({"text": "hi", "ts": "1", "user": "U1", "channel_type": "im"}, say)
    assert runs == ["hi"] and said


def _chat_db(path, rows):
    """A minimal Messages chat.db: rows of (chat identifier, sender handle)."""
    import sqlite3

    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE message (ROWID INTEGER PRIMARY KEY, text TEXT, date INT, "
        "is_from_me INT, handle_id INT);"
        "CREATE TABLE handle (ROWID INTEGER PRIMARY KEY, id TEXT);"
        "CREATE TABLE chat (ROWID INTEGER PRIMARY KEY, chat_identifier TEXT);"
        "CREATE TABLE chat_message_join (chat_id INT, message_id INT);"
    )
    for i, (chat, sender) in enumerate(rows, 1):
        conn.execute("INSERT INTO handle VALUES (?, ?)", (i, sender))
        conn.execute("INSERT INTO chat VALUES (?, ?)", (i, chat))
        conn.execute("INSERT INTO message VALUES (?, ?, 0, 0, ?)", (i, f"m{i}", i))
        conn.execute("INSERT INTO chat_message_join VALUES (?, ?)", (i, i))
    conn.commit()
    conn.close()


def test_imessage_daemon_answers_only_the_listed_contact(listed, tmp_path, monkeypatch):
    from openjarvis.channels import imessage_daemon

    db = str(tmp_path / "chat.db")
    _chat_db(
        db,
        [
            (LISTED, LISTED),  # 1:1 with the listed contact: answered
            (LISTED, UNLISTED),  # someone else in that chat
            ("chat-group", LISTED),  # a group chat
            (UNLISTED, UNLISTED),  # an unlisted contact
        ],
    )
    monkeypatch.setattr(imessage_daemon, "_get_max_rowid", lambda db_path: 0)
    monkeypatch.setattr(imessage_daemon.signal, "signal", lambda *a: None)
    monkeypatch.setattr(imessage_daemon, "_PID_FILE", str(tmp_path / "im.pid"))
    sent: list[str] = []
    monkeypatch.setattr(
        imessage_daemon, "send_imessage", lambda chat, text: sent.append(chat)
    )
    seen: list[str] = []
    for chat in (LISTED, "chat-group", UNLISTED):
        imessage_daemon.run_daemon(
            chat_identifier=chat,
            db_path=db,
            handler=lambda text: seen.append(text) or "ok",
            poll_interval=0,
            max_iterations=1,
        )
    assert seen == ["m1"] and sent == [LISTED]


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
    refused = [
        ChannelMessage("slack", "U2", "hi", conversation_id="D1"),  # unlisted
        ChannelMessage("slack", "U1", "hi", conversation_id="C1"),  # a channel
        ChannelMessage("slack", "U1", "hi", conversation_id="G1"),  # a group
        ChannelMessage("telegram", "42", "hi", conversation_id="-100"),  # group
        ChannelMessage("discord", "42", "hi", conversation_id="42"),  # no DM mark
        ChannelMessage("email", LISTED, "hi", conversation_id=LISTED),  # mail
    ]
    for m in refused:
        on_system(m)
        on_agent(m)
    agent.shutdown()  # waits for anything submitted
    system.ask.assert_not_called()
    assert runs == [] and channel.send.call_count == 0

    agent = ChannelAgent(channel, _fake_agent_cls(runs)())
    answered = [
        ChannelMessage("slack", "U1", "hi", conversation_id="D1"),
        ChannelMessage("telegram", "42", "hi", conversation_id="42"),
    ]
    for m in answered:
        on_system(m)
        handlers[-1](m)
    agent.shutdown()
    assert system.ask.call_count == 2
    assert runs == ["hi", "hi"] and channel.send.call_count == 4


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


def test_bluebubbles_group_chat_runs_nothing(listed, monkeypatch, sync_threads):
    from openjarvis.server.webhook_routes import create_webhook_router

    bridge = MagicMock()
    app = FastAPI()
    app.include_router(create_webhook_router(bridge=bridge, bluebubbles_password="pw"))
    client = TestClient(app, headers={"Authorization": "pw"})

    def post(sender, guid):
        data = {"handle": {"address": sender}, "text": "hi", "chats": [{"guid": guid}]}
        client.post("/webhooks/bluebubbles", json={"type": "new-message", "data": data})

    post(LISTED, "iMessage;+;chat-group")  # a group chat
    post(UNLISTED, f"iMessage;-;{UNLISTED}")
    post(LISTED, f"iMessage;-;{LISTED}")  # its run proves the others went first
    _wait_for(lambda: bridge.handle_incoming.called)
    assert [c.args[0] for c in bridge.handle_incoming.call_args_list] == [LISTED]


# ---------------------------------------------------------------- every path


# Functions that run an agent for an inbound sender -> the function whose source
# must call a reply check (None: itself; else the only way in, e.g. the daemon
# loop that calls the handler, or ChannelBridge.handle_incoming).
_BRIDGE = "server/channel_bridge.py::ChannelBridge.handle_incoming"
_IMESSAGE = "channels/imessage_daemon.py::run_daemon"
_WEBHOOKS = "server/webhook_routes.py::create_webhook_router."
REPLY_PATHS = {
    "server/channel_bridge.py::ChannelBridge._handle_chat": _BRIDGE,
    _WEBHOOKS + "bluebubbles_incoming": _BRIDGE,
    _WEBHOOKS + "whatsapp_incoming": _BRIDGE,
    _WEBHOOKS + "twilio_incoming._handle_twilio": None,
    _WEBHOOKS + "sendblue_incoming._handle_and_reply": None,
    "channels/slack_daemon.py::run_slack_daemon.handle_dm": None,
    "server/agent_manager_routes.py::create_agent_manager_router.bind_channel."
    "handler": _IMESSAGE,
    "cli/channels_cmd.py::imessage_start.handler": _IMESSAGE,
    "system/core.py::JarvisSystem.wire_channel._on_channel_message": None,
    "agents/channel_agent.py::ChannelAgent._process_message": (
        "agents/channel_agent.py::ChannelAgent._handle_message"
    ),
}
# Calls that answer the person at this machine or the signed-in API user.
NOT_INBOUND = {
    "server/agent_manager_routes.py::_start_managed_worker._run": "thread helper",
    "server/agent_manager_routes.py::_stream_managed_agent."
    "generate_deep_research._run_agent": "managed-agent chat route",
    "server/daemon.py::run_server": "uvicorn server.run",
    "server/digest_routes.py::_generate_digest_sync": "digest API route",
    "server/research_router.py::_stream_research._run": "research API route",
    "server/routes.py::_handle_agent": "chat API",
    "server/stream_bridge.py::AgentStreamBridge._run_agent": "chat API stream",
    "system/core.py::JarvisSystem.ask": "JarvisSystem.ask itself",
    "cli/ask.py::_run_agent": "jarvis ask",
    "cli/ask.py::_run_research": "jarvis ask",
    "cli/chat_cmd.py::chat": "jarvis chat",
    "cli/compose_cmd.py::compose_run": "jarvis compose",
    "cli/dashboard.py::DashboardApp.run": "terminal dashboard",
    "cli/dashboard.py::launch_dashboard": "terminal dashboard",
    "cli/deep_research_setup_cmd.py::_launch_chat": "terminal chat",
    "cli/digest_cmd.py::digest": "jarvis digest",
    "cli/optimize_cmd.py::optimize_run": "jarvis optimize",
    "cli/quickstart_cmd.py::_test_query": "jarvis quickstart",
    "cli/scheduler_cmd.py::scheduler_run_task": "jarvis scheduler",
    "cli/work_cmd.py::run_loop": "jarvis work",
}
_CHECKS = ("reply_allowed(", "message_reply_allowed(", "imessage_reply_allowed(")


def _functions():
    """Qualified ``file::Outer.inner`` -> source, and those naming an agent entry.

    A hit is any ``.run`` / ``.ask`` / ``.handle_incoming`` attribute, called or
    passed on (``to_thread(bridge.handle_incoming, ...)``).
    """
    files = [
        *sorted(SRC.glob("server/**/*.py")),
        *sorted(SRC.glob("channels/**/*.py")),
        *sorted(SRC.glob("cli/**/*.py")),
        SRC / "system/core.py",
        SRC / "agents/channel_agent.py",
    ]
    funcs, hits = {}, set()
    for f in files:
        text = f.read_text()
        rel = f.relative_to(SRC).as_posix()

        def walk(node, qual):
            for ch in ast.iter_child_nodes(node):
                if isinstance(
                    ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ):
                    name = f"{qual}.{ch.name}" if qual else ch.name
                    funcs[f"{rel}::{name}"] = ast.get_source_segment(text, ch)
                    walk(ch, name)
                    continue
                if (
                    isinstance(ch, ast.Attribute)
                    and ch.attr in ("run", "ask", "handle_incoming")
                    and not (
                        isinstance(ch.value, ast.Name)
                        and ch.value.id in ("subprocess", "asyncio")
                    )
                ):
                    hits.add(f"{rel}::{qual or '<module>'}")
                walk(ch, qual)

        walk(ast.parse(text), "")
    return funcs, hits


def test_every_agent_reply_path_checks_sender():
    funcs, hits = _functions()
    unclassified = hits - set(REPLY_PATHS) - set(NOT_INBOUND)
    assert not unclassified, f"classify in REPLY_PATHS or NOT_INBOUND: {unclassified}"
    for path, checker in REPLY_PATHS.items():
        assert path in hits, f"{path} no longer runs an agent; update the list"
        assert any(c in funcs[checker or path] for c in _CHECKS), checker or path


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
    out = {"queued": []}

    def on_queued(item):
        out["queued"].append(item.tool)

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
    assert out["queued"] == ["claude_code"]  # exactly one click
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


def test_claude_code_setup_failure_is_not_recorded_as_started(
    work_on, monkeypatch, tmp_path
):
    agent, calls = _claude_code(monkeypatch, tmp_path)

    def broken():
        raise RuntimeError("no node")

    monkeypatch.setattr(agent, "_ensure_runner", broken)
    out = _run_waiting(agent)
    assert "result" not in out and "error" not in out  # RuntimeError escaped
    [item] = _items()
    assert item.state == "running" and calls == []


def test_runner_install_gets_no_access_key(work_on, monkeypatch, tmp_path):
    import openjarvis.agents.claude_code as cc

    monkeypatch.setenv("OPENJARVIS_API_KEY", "access-key-test")
    monkeypatch.setattr(cc.shutil, "which", lambda name: f"/bin/{name}")
    calls: list[dict] = []
    monkeypatch.setattr(
        cc.subprocess, "run", lambda argv, **kw: calls.append((argv, kw))
    )
    cc.ClaudeCodeAgent(MagicMock(), "claude-test")._ensure_runner()
    [kw] = [kw for argv, kw in calls if argv[0] == "/bin/npm"]
    assert "OPENJARVIS_API_KEY" not in kw["env"]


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


def _work_items():
    return _store_do(
        lambda s: s._conn.execute(
            "SELECT action_type FROM pending_actions WHERE tier = 'work'"
        ).fetchall()
    )


def test_agent_run_check_is_free_other_operations_gated(work_on):
    """The agents' own "may I run" check only returns "authorized": free."""
    from openjarvis.security.runtime import authorize_secured_operation

    ok = authorize_secured_operation("agent_run", ["code:execute"], agent_id="t")
    assert ok.success and ok.content == "authorized"
    assert _work_items() == []
    guarded = authorize_secured_operation(
        "toolorchestra_worker", ["code:execute"], agent_id="t"
    )
    assert guarded.content.startswith("Queued for approval as w-")


def test_rlm_has_no_run_gate(work_on):
    from openjarvis.agents.rlm import RLMAgent, _RLMReplTool

    assert "approve_agent_run" not in inspect.getsource(RLMAgent.run)
    assert RLMAgent(MagicMock(), "claude-test")._execution_denied_result() is None
    assert _work_items() == []  # the run itself needs no click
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
