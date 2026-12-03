"""Tool config always matches the source modes; search reads only chosen sources."""

from __future__ import annotations

import socket
import sqlite3

import pytest
import tomlkit

from openjarvis.channels.email_channel import EmailChannel
from openjarvis.connectors import sync_engine
from openjarvis.connectors.store import KnowledgeStore
from openjarvis.core import config as core_config
from openjarvis.core.config import load_config
from openjarvis.tools.knowledge_search import KnowledgeSearchTool
from openjarvis.work import doctor, policy, sources, start
from openjarvis.work.files import WORK_SETTINGS, plan_config, write_config
from openjarvis.work.free_list import TRELLO_READ_TOOLS
from openjarvis.work.policy import WorkModeError
from tests.work.test_setup_cmd import SENTINEL, FakeTesters, _run


@pytest.fixture(autouse=True)
def default_dbs(tmp_path, monkeypatch):
    monkeypatch.setattr(core_config, "DEFAULT_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(sync_engine, "DEFAULT_CONFIG_DIR", tmp_path)


@pytest.fixture
def trello_cfg(work_on):
    """A config set up with Trello on read, as setup leaves it."""
    modes = {**dict.fromkeys(sources.SOURCES, "off"), "trello": "read"}
    doc, _ = plan_config(work_on, {**WORK_SETTINGS, **sources.mode_settings(modes, "")})
    sources.apply_trello(doc, "read")
    write_config(work_on, doc)
    sources.write_sources({"trello": "read"})
    return work_on


def _checks(name):
    found = doctor.run_checks(load_config(), which=lambda n: None)
    return [c for c in found if c.name == name]


def _has_trello(path):
    return "trello" in path.read_text().split("[tools.mcp]")[-1]


@pytest.mark.parametrize("case", ["hand-edited off", "missing file"])
def test_drift_refused_by_serve_and_doctor(trello_cfg, case, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_API_KEY", "x" * 43)
    assert sources.config_drift() is False
    assert [c.status for c in _checks("tool config")] == ["PASS"]
    if case == "hand-edited off":
        sources.write_sources({"trello": "off"})
    else:
        sources.sources_path().unlink()
    assert sources.config_drift() is True
    with pytest.raises(WorkModeError, match="does not match work sources"):
        policy.prepare_server(load_config())
    assert [c.status for c in _checks("tool config")] == ["FAIL"]


@pytest.mark.parametrize("case", ["hand-edited off", "missing file"])
def test_start_reconciles_before_serving(trello_cfg, case, monkeypatch, capsys):
    if case == "hand-edited off":
        sources.write_sources({"trello": "off"})
    else:
        sources.sources_path().unlink()
    monkeypatch.setenv("OPENJARVIS_API_KEY", "x" * 43)  # real prepare_server runs
    monkeypatch.setattr(doctor, "run_checks", lambda *a, **kw: [])
    launched = []

    class Child:
        returncode = 0
        terminated = False

        def poll(self):
            return None

        def wait(self, timeout=None):
            if not self.terminated:
                raise KeyboardInterrupt
            return 0

        def terminate(self):
            self.terminated = True

    def popen(argv, env=None, **kw):
        launched.append(sources.config_drift())
        return Child()

    class Resp:
        def close(self):
            pass

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    code = start.run_start(
        port=port,
        popen=popen,
        opener=lambda url: True,
        probe=lambda url, timeout: Resp(),
        sleep=lambda s: None,
    )
    assert code == 0
    assert launched == [False]
    assert "Tool config updated to match work sources" in capsys.readouterr().out
    assert not _has_trello(trello_cfg)
    assert sources.reconcile_config() == []


def test_start_refuses_cleanly_when_index_locked(work_on, monkeypatch, capsys):
    monkeypatch.setenv("OPENJARVIS_API_KEY", "x" * 43)

    def locked():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(sources, "purge_off_sources", locked)
    launched = []
    code = start.run_start(port=1, popen=lambda *a, **kw: launched.append(1))
    assert code == 1
    assert "knowledge index is in use" in capsys.readouterr().out
    assert launched == []


def test_set_mode_says_removed_at_next_start_when_delete_locked(work_on, tmp_path):
    store = KnowledgeStore(db_path=tmp_path / "knowledge.db")
    store.store("words", source="gdrive", doc_id="g1")
    store._conn.execute("PRAGMA busy_timeout = 50")
    sources.write_sources({"gdrive": "read"})
    writer = sqlite3.connect(tmp_path / "knowledge.db")
    writer.execute("BEGIN IMMEDIATE")
    try:
        lines = sources.set_mode(
            "gdrive",
            "off",
            purge=lambda: sources.purge_off_sources(store=store, state_db=""),
        )
    finally:
        writer.rollback()
        writer.close()
        store.close()
    assert sources.NOT_REMOVED in lines
    assert sources.NOT_CLEARED not in lines


# -- search reads only chosen sources --------------------------------------------


@pytest.fixture
def search(tmp_path):
    store = KnowledgeStore(db_path=tmp_path / "k.db")
    store.store("budget plan", source="gdrive", doc_id="g1", title="G")
    store.store("budget plan", source="slack", doc_id="s1", title="S")
    store.store("budget plan", source="upload", doc_id="u1", title="U")
    yield KnowledgeSearchTool(store=store)
    store.close()


def test_search_skips_off_and_other_sources(work_on, search):
    sources.write_sources({"gdrive": "read"})
    out = search.execute(query="budget").content
    assert "[gdrive]" in out and "[upload]" in out
    assert "[slack]" not in out
    sources.write_sources({"gdrive": "off"})
    out = search.execute(query="budget", source="gdrive").content
    assert "[gdrive]" not in out


def test_search_unchanged_with_work_off(work_off, search):
    out = search.execute(query="budget").content
    assert "[slack]" in out and "[gdrive]" in out


def test_doctor_warns_on_other_indexed_sources(trello_cfg, tmp_path):
    store = KnowledgeStore(db_path=tmp_path / "knowledge.db")
    store.store("words", source="slack", doc_id="s1")
    store.close()
    (check,) = _checks("other indexed sources")
    assert check.status == "WARN"
    assert "slack" in check.detail


def test_doctor_trello_reads_are_free(trello_cfg):
    doc = tomlkit.parse(trello_cfg.read_text())
    assert set(TRELLO_READ_TOOLS) <= set(str(doc["agent"]["tools"]).split(","))
    (check,) = _checks("tools")
    assert check.status == "PASS", check.detail


# -- email channel and setup -------------------------------------------------------


def test_email_channel_refused_in_work_mode(work_on):
    with pytest.raises(WorkModeError, match="email channel"):
        EmailChannel(smtp_host="smtp.example.invalid", username="u").connect()


def test_email_channel_unchanged_with_work_off(work_off):
    channel = EmailChannel()  # not configured: upstream marks it as an error
    channel.connect()


def test_setup_prints_restart_when_config_changes(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OPENJARVIS_CONFIG", raising=False)
    first = _run([], f"{SENTINEL}\n" + "n\n" * 6, FakeTesters())
    assert first.exit_code == 0, first.output
    assert sources.RESTART not in first.output  # a new config: no server yet
    again = _run(["--yes"], "\nn\ny\nkey\ntoken\nn\nn\nn\nn\nn\n", FakeTesters())
    assert again.exit_code == 0, again.output
    assert sources.RESTART in again.output


# -- Trello off is refused at the gate on every path -------------------------------


def _trello_tool(name, calls):
    from openjarvis.tools._stubs import ToolSpec
    from openjarvis.tools.mcp_adapter import MCPToolAdapter

    class Client:
        def call_tool(self, tool, params):
            calls.append(tool)
            return {"content": [{"type": "text", "text": "ran"}]}

    spec = ToolSpec(name=name, description="", parameters={})
    return MCPToolAdapter(Client(), spec, server="trello")


def _execute(tool):
    import json

    from openjarvis.core.types import ToolCall
    from openjarvis.tools._stubs import ToolExecutor

    call = ToolCall(id="1", name=tool.spec.name, arguments=json.dumps({"x": "y"}))
    return ToolExecutor([tool]).execute(call)


def _pending():
    from openjarvis.work import approvals as ap

    store = ap.work_store()
    try:
        return ap.list_pending(store)
    finally:
        store.close()


@pytest.mark.parametrize("name", ["get_card", "add_comment"])
def test_trello_off_refused_at_gate(trello_cfg, name):
    from openjarvis.work import free_list

    sources.write_sources({"trello": "off"})  # hand-edited: entry still there
    assert _has_trello(trello_cfg)
    calls: list[str] = []
    tool = _trello_tool(name, calls)
    assert free_list.is_free(tool, user_present=True) is False
    result = _execute(tool)
    assert result.success is False
    assert result.content == "Trello is off in work mode."
    assert calls == []
    assert _pending() == []


def test_trello_read_free_when_on(trello_cfg):
    calls: list[str] = []
    result = _execute(_trello_tool("get_card", calls))
    assert result.success is True and calls == ["get_card"]


def test_trello_tools_run_with_work_off(work_off):
    sources.write_sources({"trello": "off"})
    calls: list[str] = []
    assert _execute(_trello_tool("add_comment", calls)).success is True
    assert calls == ["add_comment"]


def test_terminal_has_no_trello_tools_when_off(trello_cfg, monkeypatch):
    from types import SimpleNamespace

    from openjarvis.tools import work_assistant_tools as wat

    loaded = []

    def loader(mcp_cfg):
        loaded.extend(s["name"] for s in mcp_cfg.servers)
        return [_trello_tool(n, []) for n in sorted(TRELLO_READ_TOOLS)], []

    monkeypatch.setattr(wat, "load_mcp_tools_from_config", loader)
    sources.write_sources({"trello": "off"})
    mcp = SimpleNamespace(enabled=True, servers=[sources.trello_mcp_entry()])
    config = SimpleNamespace(tools=SimpleNamespace(mcp=mcp))
    for interactive in (True, False):
        loaded.clear()
        wat.build_work_tools(config, interactive=interactive)
        assert "trello" not in loaded


def test_approved_trello_item_never_runs_after_trello_off(work_on):
    from openjarvis.work import approvals as ap
    from openjarvis.work import free_list, gate, runner

    sources.write_sources({"trello": "propose"})
    calls: list[str] = []
    tool = _trello_tool("add_comment", calls)
    store = ap.work_store()
    try:
        item = ap.queue(
            store,
            "add_comment",
            free_list.provenance(tool),
            {"x": "y"},
            timeout=5.0,
            instance=gate.live_token(tool),
        )
        sources.write_sources({"trello": "off"})
        ap.decide(store, item.id, True)
    finally:
        store.close()
    done = runner.run_item(item.id)
    assert done.state == "failed"
    assert done.detail == "Trello is off in work mode."
    assert calls == []


def test_waiting_chat_trello_call_refused_after_trello_off(work_on, monkeypatch):
    import threading

    from openjarvis.work import approvals as ap
    from openjarvis.work import gate

    monkeypatch.setattr(gate, "POLL_SECONDS", 0.02)
    sources.write_sources({"trello": "propose"})
    calls: list[str] = []
    tool = _trello_tool("add_comment", calls)
    out = {}

    def on_queued(item):
        out["id"] = item.id
        sources.write_sources({"trello": "off"})  # switched off while waiting
        store = ap.work_store()
        try:
            ap.decide(store, item.id, True)
        finally:
            store.close()

    def worker():
        with gate.user_waiting(on_queued):
            out["result"] = _execute(tool)

    th = threading.Thread(target=worker)
    th.start()
    th.join(10)
    assert out["result"].success is False
    assert "Trello is off in work mode." in out["result"].content
    assert calls == []
    store = ap.work_store()
    try:
        assert ap.get(store, out["id"]).state == "failed"
    finally:
        store.close()
