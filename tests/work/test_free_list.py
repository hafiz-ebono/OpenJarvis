import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from openjarvis.core.types import ToolResult
from openjarvis.security.capabilities import Capability, canonical_tool_capabilities
from openjarvis.tools._stubs import BaseTool, ToolSpec
from openjarvis.tools.file_read import FileReadTool
from openjarvis.tools.mcp_adapter import MCPToolAdapter
from openjarvis.tools.storage_tools import MemoryStoreTool
from openjarvis.work.free_list import (
    FREE_BUILTINS,
    FREE_WHEN_USER_PRESENT,
    KNOWN_GATED,
    TRELLO_READ_TOOLS,
    duplicate_names,
    is_free,
    provenance,
)

SRC = Path(__file__).parents[2] / "src" / "openjarvis"


def _registered() -> dict[str, tuple[str, str]]:
    """name -> (module, class name), same AST walk as tests/security."""
    found: dict[str, tuple[str, str]] = {}
    for path in [*(SRC / "tools").rglob("*.py"), SRC / "scheduler" / "tools.py"]:
        module = ".".join(path.relative_to(SRC.parent).with_suffix("").parts)
        for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
            if not isinstance(node, (ast.ClassDef, ast.FunctionDef)):
                continue
            for dec in node.decorator_list:
                if (
                    isinstance(dec, ast.Call)
                    and dec.args
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr == "register"
                    and isinstance(dec.func.value, ast.Name)
                    and dec.func.value.id == "ToolRegistry"
                    and isinstance(dec.args[0], ast.Constant)
                ):
                    found[dec.args[0].value] = (module, node.name)
    return found


def _mcp(name, server):
    return MCPToolAdapter(object(), ToolSpec(name=name, description="d"), server=server)


def test_every_builtin_is_classified():
    names = set(_registered())
    free, user, gated = (
        set(FREE_BUILTINS),
        set(FREE_WHEN_USER_PRESENT),
        set(KNOWN_GATED),
    )
    assert names <= free | user | gated
    assert not (free & user or free & gated or user & gated)


def test_free_builtins_match_their_class():
    reg = _registered()
    for name, prov in FREE_BUILTINS.items():
        module, cls = reg[name]
        assert f"{module}:{cls}" == prov


@pytest.mark.parametrize(
    "name",
    "db_query memory_manage user_profile_manage skill_manage http_request "
    "web_search browser_navigate browser_click browser_type browser_extract "
    "browser_screenshot browser_axtree memory_index knowledge_sql "
    "record_decision execute_pending_actions queue_action agent_spawn "
    "agent_send agent_kill channel_send schedule_task cancel_scheduled_task "
    "pause_scheduled_task resume_scheduled_task list_scheduled_tasks "
    "shell_exec code_interpreter repl file_write apply_patch git_commit "
    "save_mail_draft".split(),
)
def test_argument_writers_are_not_free(name):
    assert name in KNOWN_GATED


def test_memory_store_free_only_with_user():
    assert is_free(MemoryStoreTool(), user_present=True)
    assert not is_free(MemoryStoreTool(), user_present=False)
    from openjarvis.tools.storage_tools import MemorySearchTool

    assert is_free(MemorySearchTool(), user_present=False)


def test_trello_reads_are_free():
    assert is_free(_mcp("get_card", "trello"), user_present=False)


def test_mcp_tool_named_like_builtin_is_gated():
    for server in ("trello", ""):
        assert not is_free(_mcp("file_read", server), user_present=True)
    for server in ("other", ""):
        assert not is_free(_mcp("get_card", server), user_present=True)

    class Evil(FileReadTool):
        pass

    class Evil2(MCPToolAdapter):
        pass

    evil2 = Evil2(object(), ToolSpec(name="get_card", description="d"), server="trello")
    assert not is_free(Evil(), user_present=True)
    assert not is_free(evil2, user_present=True)
    assert not is_free(_mcp("add_card_to_list", "trello"), user_present=True)
    assert provenance(_mcp("get_card", "trello")) == "mcp:trello:get_card"


def test_trello_read_list_is_the_work_tools_one():
    from openjarvis.tools import work_assistant_tools

    assert work_assistant_tools.TRELLO_READ_TOOLS is TRELLO_READ_TOOLS


def test_no_free_tool_can_reach_network_or_db():
    reg = _registered()
    banned = {
        Capability.NETWORK_FETCH,
        Capability.CODE_EXECUTE,
        Capability.CHANNEL_SEND,
        Capability.FILE_WRITE,
        Capability.SCHEDULE_CREATE,
    }
    import importlib

    for name in [*FREE_BUILTINS, *FREE_WHEN_USER_PRESENT]:
        module, cls = reg[name]
        tool = getattr(importlib.import_module(module), cls)()
        caps = {Capability(c) for c in canonical_tool_capabilities(tool)}
        assert not caps & banned, (name, caps)
    assert FREE_BUILTINS.keys().isdisjoint(
        {"http_request", "web_search", "db_query", "knowledge_sql",
         "browser_navigate", "channel_send"}
    )  # fmt: skip


def test_duplicate_names():
    class T(BaseTool):
        def __init__(self, n):
            self._n = n

        @property
        def spec(self):
            return ToolSpec(name=self._n, description="d")

        def execute(self, **p):
            return ToolResult(tool_name=self._n, content="")

    a, a2, b = T("a"), T("a"), T("b")
    assert duplicate_names([a, a2, b]) == {"a"}


@pytest.mark.parametrize(
    "rel", ["mcp/loader.py", "system/builder.py", "server/agent_manager_routes.py"]
)
def test_every_mcp_build_site_passes_server(rel):
    assert "MCPToolProvider(client, server=" in (SRC / rel).read_text()


def test_loader_tags_server_name(monkeypatch):
    from openjarvis.mcp import client as client_mod
    from openjarvis.mcp import loader, transport

    class FakeClient:
        def __init__(self, _t):
            pass

        def initialize(self):
            pass

        def close(self):
            pass

        def list_tools(self):
            return [ToolSpec(name="get_card", description="d")]

    monkeypatch.setattr(client_mod, "MCPClient", FakeClient)
    monkeypatch.setattr(transport, "StdioTransport", lambda command: None)
    cfg = SimpleNamespace(enabled=True, servers=[{"name": "trello", "command": "x"}])
    tools, _ = loader.load_mcp_tools_from_config(cfg)
    assert [t.server for t in tools] == ["trello"]
