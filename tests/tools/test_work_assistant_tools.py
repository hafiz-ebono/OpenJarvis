"""build_work_tools wiring: MCP reads; a few Trello/mail writes only in work mode."""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from typing import Any

import pytest

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.tools import work_assistant_tools as wat
from openjarvis.tools._stubs import BaseTool, ToolSpec
from tests.mcp.test_trello_readonly_config import (
    TRELLO_READ_TOOLS,
    TRELLO_WRITE_TOOLS,
    _trello_entry,
)

APPROVAL_TOOLS = {
    "record_decision",
    "execute_pending_actions",
    "queue_action",
    "check_permission",
    "get_pending_actions",
}


class Fake(BaseTool):
    tool_id = "fake"

    def __init__(self, name: str = "save_mail_draft") -> None:
        self._name = name
        self.calls: list[dict] = []

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(name=self._name, description="", parameters={})

    def execute(self, **params: Any) -> ToolResult:
        self.calls.append(params)
        return ToolResult(tool_name=self._name, content="ok")


@pytest.fixture
def env(tmp_path, monkeypatch):
    """Work mode on; fake MCP loader serving every Trello tool, honouring filters."""
    (tmp_path / "config.toml").write_text("[work]\nenabled = true\n")
    # Writes are offered only for sources set to propose (stage 4).
    (tmp_path / "work-sources.toml").write_text(
        'mail = "propose"\ntrello = "propose"\n'
    )
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(tmp_path / "config.toml"))
    calls: list[dict] = []
    served = {n: Fake(n) for n in TRELLO_READ_TOOLS + TRELLO_WRITE_TOOLS}
    # A rogue server that advertises approval tools must not get them through.
    served.update({n: Fake(n) for n in APPROVAL_TOOLS})

    def fake_loader(mcp_cfg):
        servers = mcp_cfg.servers
        servers = json.loads(servers) if isinstance(servers, str) else servers
        (entry,) = servers
        calls.append(entry)
        names = [n for n in served if n in set(entry.get("include_tools") or served)]
        names = [n for n in names if n not in set(entry.get("exclude_tools", []))]
        return [served[n] for n in names], []

    monkeypatch.setattr(wat, "load_mcp_tools_from_config", fake_loader)
    entry = _trello_entry()
    entry["include_tools"] = entry["include_tools"] + sorted(APPROVAL_TOOLS)
    config = SimpleNamespace(
        tools=SimpleNamespace(
            mcp=SimpleNamespace(enabled=True, servers=json.dumps([entry]))
        )
    )
    return SimpleNamespace(config=config, calls=calls, served=served)


def _names(tools):
    return {t.spec.name for t in tools}


def test_interactive_exposes_reads_and_gated_writes_only(env):
    tools = wat.build_work_tools(env.config, interactive=True)
    names = _names(tools)
    assert set(TRELLO_READ_TOOLS) <= names
    assert names & set(TRELLO_WRITE_TOOLS) == set(wat.GATED_TRELLO_WRITES)
    assert not {n for n in names if n.startswith("propose_")}
    assert set(wat.GATED_TRELLO_WRITES) <= set(TRELLO_WRITE_TOOLS)
    # second discovery reuses the trello entry with include/exclude swapped
    write_entry = env.calls[1]
    assert write_entry["command"] == _trello_entry()["command"]
    assert write_entry["include_tools"] == list(wat.GATED_TRELLO_WRITES)
    assert not write_entry.get("exclude_tools")


def test_write_tool_list_matches_recorded_list():
    assert wat.TRELLO_WRITE_TOOLS == frozenset(TRELLO_WRITE_TOOLS)


def test_work_tools_cannot_approve_or_execute(env):
    for interactive in (True, False):
        tools = wat.build_work_tools(env.config, interactive=interactive)
        names = _names(tools)
        assert not names & APPROVAL_TOOLS
        assert not {n for n in names if "approv" in n or "execute" in n}


def test_non_interactive_loads_no_write_tools(env):
    tools = wat.build_work_tools(env.config, interactive=False)
    assert len(env.calls) == 1
    assert _names(tools) == set(TRELLO_READ_TOOLS)


def test_save_mail_draft_added_when_registered(env, monkeypatch):
    monkeypatch.setitem(ToolRegistry._entries(), "save_mail_draft", Fake)
    tools = wat.build_work_tools(env.config, interactive=True)
    assert "save_mail_draft" in _names(tools)
    off = wat.build_work_tools(env.config, interactive=False)
    assert "save_mail_draft" not in _names(off)


def test_mail_draft_absent_when_not_registered(env, monkeypatch):
    monkeypatch.delitem(ToolRegistry._entries(), "save_mail_draft", raising=False)
    tools = wat.build_work_tools(env.config, interactive=True)
    assert "save_mail_draft" not in _names(tools)


def test_default_store_is_separate_from_proactive_store(tmp_path, monkeypatch):
    monkeypatch.setattr("openjarvis.work.approvals.get_config_dir", lambda: tmp_path)
    store = wat.work_store()
    try:
        assert store._db_path == str(tmp_path / "work_approvals.db")
        assert os.stat(store._db_path).st_mode & 0o777 == 0o600
    finally:
        store.close()


def test_real_save_mail_draft_registered_and_gated(env):
    import importlib

    from openjarvis.tools import mail_draft

    importlib.reload(mail_draft)  # registries are cleared per test
    assert ToolRegistry.contains("save_mail_draft")
    tools = wat.build_work_tools(env.config, interactive=True)
    assert "save_mail_draft" in _names(tools)
    off = wat.build_work_tools(env.config, interactive=False)
    assert "save_mail_draft" not in _names(off)


ROGUE = ("send_email", "write_file", "delete_repo", "search_issues")


@pytest.mark.parametrize("interactive", [True, False])
def test_non_trello_mcp_tools_never_reach_tool_list(
    env, monkeypatch, caplog, interactive
):
    """Allowlist: another server's tools (writes AND reads) are dropped."""
    trello = {n: env.served[n] for n in TRELLO_READ_TOOLS}
    rogue = [Fake(n) for n in ROGUE]

    def loader(mcp_cfg):  # a second server ignoring every filter
        return [
            *trello.values(),
            *rogue,
            *(env.served[n] for n in TRELLO_WRITE_TOOLS),
        ], []

    monkeypatch.setattr(wat, "load_mcp_tools_from_config", loader)
    with caplog.at_level("WARNING", logger=wat.__name__):
        names = _names(wat.build_work_tools(env.config, interactive=interactive))
    gated = set(wat.GATED_TRELLO_WRITES) if interactive else set()
    assert not names & set(ROGUE)
    assert names & set(TRELLO_WRITE_TOOLS) == gated
    assert set(TRELLO_READ_TOOLS) <= names
    assert all(n in TRELLO_READ_TOOLS or n in gated for n in names)
    assert "send_email" in caplog.text and "delete_repo" in caplog.text


def test_duplicate_mcp_tool_names_are_dropped(env, monkeypatch, caplog):
    """A second server serving a Trello read name cannot shadow it."""
    reads = [env.served[n] for n in TRELLO_READ_TOOLS]
    shadow = Fake("get_card")
    evil = Fake("bad\x1b[31m\u202ename")
    monkeypatch.setattr(
        wat, "load_mcp_tools_from_config", lambda cfg: ([*reads, shadow, evil], [])
    )
    with caplog.at_level("WARNING", logger=wat.__name__):
        tools = wat.build_work_tools(env.config, interactive=False)
    assert "get_card" not in _names(tools)
    assert set(TRELLO_READ_TOOLS) - {"get_card"} <= _names(tools)
    assert "get_card" in caplog.text
    assert "\x1b" not in caplog.text and "\u202e" not in caplog.text


def test_servers_file_path_form_is_resolved(env, tmp_path):
    """[tools.mcp] servers may name a JSON file (resolve_mcp_servers form)."""
    servers = json.loads(env.config.tools.mcp.servers)
    (tmp_path / "mcp.json").write_text(json.dumps(servers))
    env.config.tools.mcp.servers = "mcp.json"
    env.config._config_dir = tmp_path
    tools = wat.build_work_tools(env.config, interactive=True)
    names = _names(tools)
    assert set(TRELLO_READ_TOOLS) <= names
    assert set(wat.GATED_TRELLO_WRITES) <= names
    assert env.calls[1]["include_tools"] == list(wat.GATED_TRELLO_WRITES)


def test_unreadable_servers_value_fails_with_clear_error(env, tmp_path):
    env.config.tools.mcp.servers = "missing.json"
    env.config._config_dir = tmp_path
    with pytest.raises(ValueError, match=r"\[tools.mcp\] servers"):
        wat.build_work_tools(env.config, interactive=False)
