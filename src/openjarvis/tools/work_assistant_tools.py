"""Work-assistant tool list: MCP read tools, plus a few writes in work mode.

``build_work_tools`` returns only:

* MCP tools from ``config.tools.mcp`` whose names are in ``TRELLO_READ_TOOLS``
  (an allowlist). Every other MCP tool, from Trello or any other server, is
  dropped with a warning; exposing another server's tools means adding them to
  the allowlist deliberately.
* In interactive mode with work mode on, a small allow-list of raw Trello
  writes when Trello is set to ``propose``, discovered by a second loader call
  that reuses the trello server entry with include/exclude swapped, plus
  ``save_mail_draft`` when mail is set to ``propose`` and that tool is
  registered, and the work task tools (free while a person chats). Each
  other write call waits in the work approval gate
  (``openjarvis.work.gate``) for a click in the browser. Work mode off, or a
  non-interactive run (daily status), never loads writes.

Git/retrieval tools are not added here; the agent's configured tool list covers
them.
"""

from __future__ import annotations

import logging
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from openjarvis.core.config import resolve_mcp_servers
from openjarvis.core.paths import get_config_dir
from openjarvis.core.registry import ToolRegistry
from openjarvis.mcp.loader import load_mcp_tools_from_config
from openjarvis.tools import (
    mail_draft,  # noqa: F401  (registers save_mail_draft)
    work_tasks,  # noqa: F401  (registers work_task_*)
)
from openjarvis.tools._stubs import BaseTool
from openjarvis.work.approvals import work_store  # noqa: F401  (re-export)
from openjarvis.work.free_list import TRELLO_READ_TOOLS, TRELLO_SERVER
from openjarvis.work.policy import work_mode

logger = logging.getLogger(__name__)

MAIL_DRAFT_TOOL = "save_mail_draft"
# Free while a person chats; gated otherwise (work.free_list).
TASK_TOOLS = ("work_task_list", "work_task_add", "work_task_update")

# Trello writes the agent may ask for (create card, move card, comment).
GATED_TRELLO_WRITES = ("add_card_to_list", "move_card", "add_comment")

# Every non-read tool of @delorenj/mcp-server-trello 1.8.1 (mirrors the
# test-owned list in tests/mcp/test_trello_readonly_config.py).
TRELLO_WRITE_TOOLS = frozenset(
    {
        "add_card_to_list", "add_cards_to_list", "add_checklist_item",
        "add_comment", "add_list_to_board", "archive_card", "archive_list",
        "assign_member_to_card", "attach_data_to_card", "attach_file_to_card",
        "attach_image_data_to_card", "attach_image_to_card", "copy_card",
        "copy_checklist", "create_board", "create_checklist", "create_label",
        "delete_checklist_item", "delete_comment", "delete_label",
        "download_attachment", "get_health", "get_health_detailed",
        "get_health_metadata", "get_health_performance", "move_card",
        "perform_system_repair", "remove_member_from_card", "set_active_board",
        "set_active_workspace", "update_card_custom_field", "update_card_details",
        "update_checklist_item", "update_comment", "update_label", "update_list",
        "update_list_position", "watch_card", "watch_list",
    }
)  # fmt: skip

# Proactive-agent tools that can approve, deny, queue or execute actions.
APPROVAL_TOOLS = frozenset(
    {
        "record_decision",
        "execute_pending_actions",
        "queue_action",
        "check_permission",
        "get_pending_actions",
    }
)


def _allowed_reads(tools: list[BaseTool]) -> list[BaseTool]:
    """Keep allowlisted read tools, matched by NAME whatever server serves them.

    A name served twice is dropped entirely (a second server must not shadow a
    Trello read tool). One warning per call names what was dropped.
    """
    counts = Counter(t.spec.name for t in tools)
    dupes = {n for n, c in counts.items() if c > 1}
    dropped = (set(counts) - TRELLO_READ_TOOLS) | dupes
    # Gated writes are listed for a propose source and loaded by their own call.
    noisy = dropped - (set(GATED_TRELLO_WRITES) - dupes)
    if noisy:
        logger.warning(
            "work assistant: dropped MCP tools (not on the read allowlist, or "
            "served more than once): %s",
            ", ".join(ascii(n) for n in sorted(noisy)),
        )
    return [t for t in tools if t.spec.name not in dropped]


def _mcp_config(config: Any) -> SimpleNamespace:
    """``[tools.mcp]`` with ``servers`` resolved (inline JSON or a file path)."""
    mcp_cfg = config.tools.mcp
    enabled = bool(getattr(mcp_cfg, "enabled", False))
    servers = getattr(mcp_cfg, "servers", None) or []
    if enabled and isinstance(servers, str):
        config_dir = getattr(config, "_config_dir", None) or get_config_dir()
        try:
            servers = resolve_mcp_servers(servers, Path(config_dir))
        except (OSError, ValueError) as exc:  # JSONDecodeError is a ValueError
            raise ValueError(
                "[tools.mcp] servers is neither valid inline JSON nor a readable "
                f"JSON file ({type(exc).__name__})"
            ) from None
    return SimpleNamespace(enabled=enabled, servers=servers)


def _is_trello(server: object) -> bool:
    return isinstance(server, dict) and server.get("name") == TRELLO_SERVER


def _trello_write_entry(mcp_cfg: SimpleNamespace) -> Optional[dict]:
    if not mcp_cfg.enabled:
        return None
    for server in mcp_cfg.servers:
        if isinstance(server, dict) and server.get("name") == TRELLO_SERVER:
            return {
                **server,
                "include_tools": list(GATED_TRELLO_WRITES),
                "exclude_tools": [],
            }
    return None


def build_work_tools(config: Any, *, interactive: bool) -> list[BaseTool]:
    from openjarvis.work.sources import proposes, trello_off  # sources imports us

    mcp_cfg = _mcp_config(config)
    if trello_off():  # the config can still hold the entry (edited by hand)
        mcp_cfg.servers = [s for s in mcp_cfg.servers if not _is_trello(s)]
    read_tools, _ = load_mcp_tools_from_config(mcp_cfg)
    tools = _allowed_reads(read_tools)
    # Writes only where the gate holds them for a click; work mode off has none.
    if not interactive or not work_mode():
        return tools

    entry = _trello_write_entry(mcp_cfg) if proposes("trello") else None
    if entry:
        found, _ = load_mcp_tools_from_config(
            SimpleNamespace(enabled=True, servers=[entry])
        )
        tools += [t for t in found if t.spec.name in GATED_TRELLO_WRITES]
    if proposes("mail") and ToolRegistry.contains(MAIL_DRAFT_TOOL):
        tools.append(ToolRegistry.create(MAIL_DRAFT_TOOL))
    tools += [ToolRegistry.create(n) for n in TASK_TOOLS if ToolRegistry.contains(n)]
    return tools


def close_mcp_clients(tools: list) -> None:
    """Close the MCP clients behind ``tools`` (adapters hold them), best effort."""
    # ponytail: build_work_tools drops the loader's client list, so clients of a
    # server that exposed zero tools are not closed here; process exit reaps them.
    found = (getattr(t, "_client", None) for t in tools)
    for client in {id(c): c for c in found if c is not None}.values():
        try:
            client.close()
        except Exception:  # best-effort shutdown
            pass


__all__ = [
    "TRELLO_READ_TOOLS",
    "build_work_tools",
    "close_mcp_clients",
    "work_store",
]
