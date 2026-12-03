"""Notes in chat: the local memory tools, free only with a person present."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import tomlkit
from fastapi import FastAPI

from openjarvis.core.events import EventBus, EventType
from openjarvis.core.types import ToolCall
from openjarvis.tools._stubs import ToolExecutor
from openjarvis.tools.storage.sqlite import SQLiteMemory
from openjarvis.tools.storage_tools import (
    MemoryRetrieveTool,
    MemorySearchTool,
    MemoryStoreTool,
)
from openjarvis.work import activity, routes, sources
from openjarvis.work import approvals as ap
from openjarvis.work.files import WORK_SETTINGS
from tests.work.test_doctor_cmd import _doctor, _line, home  # noqa: F401
from tests.work.test_task_tools import _store_do, _with_person

REPO = Path(__file__).resolve().parents[2]
TEMPLATE = REPO / "configs" / "openjarvis" / "work-assistant.toml"
MEMORY = ("memory_store", "memory_search", "memory_retrieve")
TASKS = ("work_task_list", "work_task_add", "work_task_update")
BASE = ("git_status", "git_diff", "git_log", "retrieval")
ALL_OFF = {s: "off" for s in sources.SOURCES}
# Every memory backend keeps its data on this machine. Classify a new one
# (local or not) before adding it here.
LOCAL_MEMORY = {
    "sqlite",
    "bm25",
    "dense",
    "faiss",
    "hybrid",
    "colbert",
    "knowledge_graph",
    "knowledge",
}
LOCAL_FACTS = {"local"}


def _names(value: str) -> set[str]:
    return {n.strip() for n in value.split(",")}


def _call(ex, name, args):
    return ex.execute(ToolCall(id="1", name=name, arguments=json.dumps(args)))


def _executor(backend):
    return ToolExecutor(
        [cls(backend=backend) for cls in (MemoryStoreTool, MemorySearchTool,
                                          MemoryRetrieveTool)]
    )  # fmt: skip


def test_work_config_offers_note_tools(home, monkeypatch):  # noqa: F811
    template = tomlkit.parse(TEMPLATE.read_text())["agent"]["tools"]
    for value in (str(template), str(WORK_SETTINGS["agent"]["tools"])):
        assert {*MEMORY, *TASKS, *BASE} <= _names(value)
        # In the base list, not kept as an extra: reconcile always writes them.
        assert {*MEMORY, *TASKS} <= _names(sources.agent_tools(ALL_OFF, ""))
        assert {*MEMORY, *TASKS} <= _names(sources.agent_tools(ALL_OFF, value))
        settings = sources.mode_settings(ALL_OFF, value)
        assert {*MEMORY, *TASKS} <= _names(settings["agent"]["tools"])
    result = _doctor(monkeypatch)
    assert _line(result.output, "tools") == "PASS", result.output
    assert _line(result.output, "tool config") == "PASS"  # no drift


def test_note_saved_and_found_in_chat(work_on, tmp_path):
    backend = SQLiteMemory(db_path=tmp_path / "notes.db")
    try:
        ex = _executor(backend)
        saved = _with_person(
            lambda: _call(ex, "memory_store", {"content": "Standup moved to 10:30"})
        )
        assert saved.success, saved.content
        assert _store_do(ap.list_pending) == []
        found = _with_person(lambda: _call(ex, "memory_search", {"query": "standup"}))
        assert found.success and "10:30" in found.content
    finally:
        backend.close()


def test_unattended_note_save_queues(work_on, tmp_path):
    backend = SQLiteMemory(db_path=tmp_path / "notes.db")
    try:
        r = _call(_executor(backend), "memory_store", {"content": "Injected"})
        assert r.success is False
        assert r.content.startswith("Queued for approval as w-")
        assert len(_store_do(ap.list_pending)) == 1
        assert backend.count() == 0
    finally:
        backend.close()


def _mounted_bus() -> EventBus:
    app = FastAPI()
    app.state.bus = EventBus()
    routes.mount(app)
    return app.state.bus


def test_memory_save_listed_in_activity(work_on):
    bus = _mounted_bus()
    bus.publish(
        EventType.TOOL_CALL_END,
        {"tool": "memory_store", "success": True, "result": "secret-note-text"},
    )
    bus.publish(EventType.TOOL_CALL_END, {"tool": "memory_store", "success": False})
    bus.publish(EventType.TOOL_CALL_END, {"tool": "memory_search", "success": True})
    bus.publish(EventType.TOOL_CALL_END, {})
    rows = activity.recent()
    notes = [r for r in rows if r["kind"] == "note"]
    assert [(r["who"], r["text"]) for r in notes] == [("assistant", "Saved a note")]
    assert "secret-note-text" not in json.dumps(rows)


def test_memory_stays_local():
    code = (
        "import openjarvis.tools.storage, openjarvis.connectors.store, "
        "openjarvis.memory.store\n"
        "from openjarvis.core.registry import MemoryRegistry, FactStoreRegistry\n"
        "import json\n"
        "print(json.dumps([sorted(MemoryRegistry.keys()), "
        "sorted(FactStoreRegistry.keys())]))"
    )
    # A fresh process: the test conftest clears registries between tests.
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
    )
    assert out.returncode == 0, out.stderr
    memory, facts = json.loads(out.stdout.strip().splitlines()[-1])
    assert set(memory) <= LOCAL_MEMORY
    assert set(facts) == LOCAL_FACTS
    # Also any registration not reached by those imports.
    pattern = re.compile(
        r"(?m)^\s*@?(Memory|FactStore)Registry\.register(?:_value)?\(\s*\"(\w+)\""
    )
    found = {"Memory": set(), "FactStore": set()}
    for path in (REPO / "src" / "openjarvis").rglob("*.py"):
        for kind, key in pattern.findall(path.read_text(encoding="utf-8")):
            found[kind].add(key)
    assert found["Memory"] <= LOCAL_MEMORY, found["Memory"] - LOCAL_MEMORY
    assert found["FactStore"] <= LOCAL_FACTS, found["FactStore"] - LOCAL_FACTS


def test_work_off_has_no_note_listener(work_off):
    bus = _mounted_bus()
    assert bus._subscribers.get(EventType.TOOL_CALL_END, []) == []
    bus.publish(EventType.TOOL_CALL_END, {"tool": "memory_store", "success": True})
    assert not (work_off.parent / "work_activity.db").exists()
