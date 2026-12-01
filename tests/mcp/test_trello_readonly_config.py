"""The work-assistant template wires Trello read-only (no write tools reachable).

Tool names are the ones exposed by @delorenj/mcp-server-trello 1.8.1 (verified from
the published build). docs/work-assistant.md mirrors these lists; Task 7 wraps
TRELLO_WRITE_TOOLS as approval-gated propose_* tools.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import tomllib

ROOT = Path(__file__).parents[2]
TEMPLATE = ROOT / "configs/openjarvis/work-assistant.toml"
DOC = ROOT / "docs/work-assistant.md"

TRELLO_READ_TOOLS = [
    "list_boards",
    "list_workspaces",
    "list_boards_in_workspace",
    "get_lists",
    "get_cards_by_list_id",
    "get_card",
    "get_my_cards",
    "get_card_comments",
    "get_card_history",
    "get_recent_activity",
    "get_checklist_items",
    "get_checklist_by_name",
    "find_checklist_items_by_description",
    "get_acceptance_criteria",
    "get_board_labels",
    "get_board_members",
    "get_board_custom_fields",
    "get_active_board_info",
]

TRELLO_WRITE_TOOLS = [
    "add_card_to_list",
    "add_cards_to_list",
    "add_checklist_item",
    "add_comment",
    "add_list_to_board",
    "archive_card",
    "archive_list",
    "assign_member_to_card",
    "attach_data_to_card",
    "attach_file_to_card",
    "attach_image_data_to_card",
    "attach_image_to_card",
    "copy_card",
    "copy_checklist",
    "create_board",
    "create_checklist",
    "create_label",
    "delete_checklist_item",
    "delete_comment",
    "delete_label",
    "download_attachment",
    "get_health",
    "get_health_detailed",
    "get_health_metadata",
    "get_health_performance",
    "move_card",
    "perform_system_repair",
    "remove_member_from_card",
    "set_active_board",
    "set_active_workspace",
    "update_card_custom_field",
    "update_card_details",
    "update_checklist_item",
    "update_comment",
    "update_label",
    "update_list",
    "update_list_position",
    "watch_card",
    "watch_list",
]

# Verbs that mutate Trello (or local state); matched on whole "_" tokens.
WRITE_VERBS = {
    "create",
    "update",
    "move",
    "delete",
    "add",
    "archive",
    "attach",
    "assign",
    "remove",
    "copy",
    "set",
    "watch",
    "download",
    "perform",
}


def _trello_entry() -> dict:
    servers = json.loads(tomllib.loads(TEMPLATE.read_text())["tools"]["mcp"]["servers"])
    (entry,) = [s for s in servers if s["name"] == "trello"]
    return entry


def test_template_trello_entry_exposes_no_write_tools():
    entry = _trello_entry()
    include = entry["include_tools"]
    assert include and set(include) <= set(TRELLO_READ_TOOLS)
    for name in include:
        assert not WRITE_VERBS & set(name.split("_")), name
    assert set(entry["exclude_tools"]) == set(TRELLO_WRITE_TOOLS)
    assert not set(include) & set(entry["exclude_tools"])


def test_recorded_lists_are_disjoint_and_mirrored_in_docs():
    assert not set(TRELLO_READ_TOOLS) & set(TRELLO_WRITE_TOOLS)
    doc = DOC.read_text()
    for name in TRELLO_READ_TOOLS + TRELLO_WRITE_TOOLS:
        assert f"`{name}`" in doc, name


def test_trello_entry_has_no_inline_credentials():
    entry = _trello_entry()
    assert set(entry) == {"name", "command", "args", "include_tools", "exclude_tools"}
    assert not re.search(r"(key|token)=", json.dumps(entry), re.I)
