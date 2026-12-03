"""Which tool calls are free in work mode: pure policy, keyed by name and provenance.

A tool is free only when its name AND where it came from match: a builtin by
its defining class, an MCP tool by its exact adapter class and server name.
A name alone is never enough (an MCP server can serve any name).
"""

from __future__ import annotations

from collections import Counter

from openjarvis.tools._stubs import BaseTool

# name -> "module:qualname" of the only class allowed to use that name.
FREE_BUILTINS: dict[str, str] = {
    "file_read": "openjarvis.tools.file_read:FileReadTool",
    "git_status": "openjarvis.tools.git_tool:GitStatusTool",
    "git_diff": "openjarvis.tools.git_tool:GitDiffTool",
    "git_log": "openjarvis.tools.git_tool:GitLogTool",
    "retrieval": "openjarvis.tools.retrieval:RetrievalTool",
    "knowledge_search": "openjarvis.tools.knowledge_search:KnowledgeSearchTool",
    "memory_search": "openjarvis.tools.storage_tools:MemorySearchTool",
    "memory_retrieve": "openjarvis.tools.storage_tools:MemoryRetrieveTool",
    "calculator": "openjarvis.tools.calculator:CalculatorTool",
    "think": "openjarvis.tools.think:ThinkTool",
    "calendar_search": "openjarvis.tools.apple_calendar:CalendarSearchTool",
    "calendar_upcoming": "openjarvis.tools.apple_calendar:CalendarUpcomingTool",
    "get_pending_actions": "openjarvis.tools.proactive_tools:GetPendingActionsTool",
    "agent_list": "openjarvis.tools.agent_tools:AgentListTool",
}

# Free only while a person is chatting (injected text must not persist unseen).
_MEMORY_STORE = "openjarvis.tools.storage_tools:MemoryStoreTool"
_WORK_TASKS = "openjarvis.tools.work_tasks"
FREE_WHEN_USER_PRESENT: dict[str, str] = {
    "memory_store": _MEMORY_STORE,
    "work_task_list": f"{_WORK_TASKS}:WorkTaskListTool",
    "work_task_add": f"{_WORK_TASKS}:WorkTaskAddTool",
    "work_task_update": f"{_WORK_TASKS}:WorkTaskUpdateTool",
}

TRELLO_SERVER = "trello"

# The only MCP tools exposed raw: the recorded read tools of
# @delorenj/mcp-server-trello 1.8.1 (a test checks the recorded list).
TRELLO_READ_TOOLS = frozenset(
    {
        "list_boards", "list_workspaces", "list_boards_in_workspace", "get_lists",
        "get_cards_by_list_id", "get_card", "get_my_cards", "get_card_comments",
        "get_card_history", "get_recent_activity", "get_checklist_items",
        "get_checklist_by_name", "find_checklist_items_by_description",
        "get_acceptance_criteria", "get_board_labels", "get_board_members",
        "get_board_custom_fields", "get_active_board_info",
    }
)  # fmt: skip

# Every other registered builtin; a test fails if a new one is unclassified.
KNOWN_GATED = frozenset(
    {
        "image_generate",
        "shell_exec",
        "file_write",
        "scan_chunks",
        "audio_transcribe",
        "git_commit",
        "llm",
        "code_interpreter",
        "user_profile_manage",
        "memory_index",
        "code_interpreter_docker",
        "apply_patch",
        "docker_shell_exec",
        "kg_add_entity",
        "kg_add_relation",
        "kg_query",
        "kg_neighbors",
        "repl",
        "get_weather",
        "digest_collect",
        "knowledge_sql",
        "pdf_extract",
        "channel_send",
        "channel_list",
        "channel_status",
        "save_mail_draft",
        "db_query",
        "text_to_speech",
        "skill_manage",
        "browser_navigate",
        "browser_click",
        "browser_type",
        "browser_screenshot",
        "browser_extract",
        "browser_axtree",
        "fx_macro_data",
        "check_permission",
        "queue_action",
        "record_decision",
        "execute_pending_actions",
        "web_search",
        "http_request",
        "agent_spawn",
        "agent_send",
        "agent_kill",
        "memory_manage",
        "schedule_task",
        "list_scheduled_tasks",
        "pause_scheduled_task",
        "resume_scheduled_task",
        "cancel_scheduled_task",
    }
)

# An agent's own "may I run" check (security/runtime.authorize_secured_operation):
# its execute() only returns "authorized", so it does nothing to gate. The run it
# guards is gated separately (approve_agent_run, or each tool call). Other
# operation names guard a real action that follows, so they stay gated.
FREE_OPERATIONS: dict[str, str] = {
    "agent_run": "openjarvis.security.runtime:"
    "authorize_secured_operation.<locals>._OperationGate",
}

# Builtins that can be rebuilt from the registry with no live state.
STATELESS_BUILTINS = frozenset(
    {"save_mail_draft", "work_task_list", "work_task_add", "work_task_update"}
)


# The builtin match trusts in-process module and class names: spoofing them
# needs code already running in this process.
def provenance(tool: BaseTool) -> str:
    """Where a tool came from. MCP: only the exact adapter class counts."""
    from openjarvis.tools.mcp_adapter import MCPToolAdapter

    if type(tool) is MCPToolAdapter:
        return f"mcp:{tool.server}:{tool.spec.name}"
    cls = type(tool)
    return f"{cls.__module__}:{cls.__qualname__}"


TRELLO_OFF = "Trello is off in work mode."


def trello_refused(tool: BaseTool) -> bool:
    """A Trello MCP tool while Trello is off in work mode (any entry point)."""
    if not provenance(tool).startswith(f"mcp:{TRELLO_SERVER}:"):
        return False
    from openjarvis.work.sources import trello_off  # sources imports us

    return trello_off()


def is_free(tool: BaseTool, *, user_present: bool) -> bool:
    name = tool.spec.name
    prov = provenance(tool)
    if prov.startswith("mcp:"):
        if prov != f"mcp:{TRELLO_SERVER}:{name}" or name not in TRELLO_READ_TOOLS:
            return False
        return not trello_refused(tool)
    if name in FREE_WHEN_USER_PRESENT:
        return user_present and FREE_WHEN_USER_PRESENT.get(name) == prov
    if FREE_OPERATIONS.get(name) == prov:
        return True
    return FREE_BUILTINS.get(name) == prov


def duplicate_names(tools: list[BaseTool]) -> set[str]:
    counts = Counter(t.spec.name for t in tools)
    return {n for n, c in counts.items() if c > 1}
