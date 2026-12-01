"""Work-assistant tool list: MCP read tools raw, outside-world writes as proposals.

``build_work_tools`` returns only:

* MCP tools from ``config.tools.mcp`` whose names are in ``TRELLO_READ_TOOLS``
  (an allowlist). Every other MCP tool, from Trello or any other server, is
  dropped with a warning; exposing another server's tools means adding them to
  the allowlist deliberately.
* In interactive mode, ``propose_*`` wrappers (see ``proposals.py``) for a small
  allow-list of Trello writes, discovered by a second loader call that reuses the
  trello server entry with include/exclude swapped, plus ``save_mail_draft`` when
  that tool is registered. Non-interactive runs (daily status) never load writes.

Git/retrieval tools are not added here; the agent's configured tool list covers
them. Approval is not a tool: the chat/terminal layer calls
``handle_approval_reply`` (``approve_by_reply`` + ``run_approved``).

Proposals live in their own ``work_approvals.db``, not the proactive agent's
``approvals.db``, so that agent's ``yes all`` / ``always`` parser and executor
can never touch them.
"""

from __future__ import annotations

import logging
import os
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from openjarvis.core.config import resolve_mcp_servers
from openjarvis.core.paths import get_config_dir
from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.mcp.loader import load_mcp_tools_from_config
from openjarvis.tools import mail_draft  # noqa: F401  (registers save_mail_draft)
from openjarvis.tools._stubs import BaseTool
from openjarvis.tools.approval_store import ApprovalStore
from openjarvis.tools.proposals import (
    ProposeTool,
    approve_by_reply,
    format_pending,
    run_approved,
    wrap_write_tools,
)

logger = logging.getLogger(__name__)

TRELLO_SERVER = "trello"
MAIL_DRAFT_TOOL = "save_mail_draft"

# Trello writes the agent may propose (create card, move card, comment).
GATED_TRELLO_WRITES = ("add_card_to_list", "move_card", "add_comment")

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
    if dropped:
        logger.warning(
            "work assistant: dropped MCP tools (not on the read allowlist, or "
            "served more than once): %s",
            ", ".join(ascii(n) for n in sorted(dropped)),
        )
    return [t for t in tools if t.spec.name not in dropped]


def work_store() -> ApprovalStore:
    """Open the work proposals DB, created and kept owner-only (0600)."""
    path = get_config_dir() / "work_approvals.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
    os.chmod(path, 0o600)
    return ApprovalStore(str(path))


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


def build_work_tools(
    config: Any, *, interactive: bool, store: Optional[ApprovalStore] = None
) -> list[BaseTool]:
    mcp_cfg = _mcp_config(config)
    read_tools, _ = load_mcp_tools_from_config(mcp_cfg)
    tools = _allowed_reads(read_tools)
    if not interactive:
        return tools

    writes: list[BaseTool] = []
    entry = _trello_write_entry(mcp_cfg)
    if entry:
        found, _ = load_mcp_tools_from_config(
            SimpleNamespace(enabled=True, servers=[entry])
        )
        writes += [t for t in found if t.spec.name in GATED_TRELLO_WRITES]
    if ToolRegistry.contains(MAIL_DRAFT_TOOL):
        writes.append(ToolRegistry.create(MAIL_DRAFT_TOOL))

    gated = set(GATED_TRELLO_WRITES) | {MAIL_DRAFT_TOOL}
    return wrap_write_tools(
        tools + writes, gated, store or work_store(), interactive=True
    )


def close_mcp_clients(tools: list) -> None:
    """Close the MCP clients behind ``tools`` (adapters hold them), best effort."""
    # ponytail: build_work_tools drops the loader's client list, so clients of a
    # server that exposed zero tools are not closed here; process exit reaps them.
    found = (getattr(getattr(t, "inner", t), "_client", None) for t in tools)
    for client in {id(c): c for c in found if c is not None}.values():
        try:
            client.close()
        except Exception:  # best-effort shutdown
            pass


def handle_approval_reply(
    text: str, tools: list[BaseTool], store: ApprovalStore
) -> tuple[list[dict], list[ToolResult]]:
    """Chat/terminal approval path: apply typed decisions, run what is approved.

    ``text`` must be what the user typed. Each decision and each result carries
    the STORED description (``"description"`` key / ``metadata``) so the
    terminal prints what actually ran, never the model's retelling. Never raises
    on a busy DB (reported as ``"ignored": "busy"``).
    """
    decisions = approve_by_reply(text, store)
    for d in decisions:
        action = store.get_action(d["id"])
        d["description"] = action.description if action else ""
    targets = {t.inner.spec.name: t.inner for t in tools if isinstance(t, ProposeTool)}
    return decisions, run_approved(store, targets)


__all__ = [
    "TRELLO_READ_TOOLS",
    "build_work_tools",
    "close_mcp_clients",
    "format_pending",
    "handle_approval_reply",
    "work_store",
]
