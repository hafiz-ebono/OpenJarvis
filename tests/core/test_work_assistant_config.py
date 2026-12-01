"""The work-assistant config template loads and carries the agreed settings."""

from __future__ import annotations

import json
import re
from pathlib import Path

from openjarvis.core.config import load_config

TEMPLATE = Path(__file__).parents[2] / "configs/openjarvis/work-assistant.toml"


def test_template_loads_and_has_expected_values(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    cfg = load_config(TEMPLATE)
    assert cfg.tools.storage.enabled is True  # [memory] enabled = true
    assert cfg.security.profile == "personal"
    assert cfg.engine.default == "cloud"
    assert cfg.intelligence.default_model == "claude-sonnet-5-5"
    assert cfg.tools.mcp.enabled is True
    assert isinstance(json.loads(cfg.tools.mcp.servers), list)  # Trello, Task 5


def test_template_contains_no_secrets():
    text = TEMPLATE.read_text()
    assert "sk-" not in text
    assert "password" not in text.lower()
    assert not re.search(r"token\s*=\s*[\"']?\w", text, re.I)


def test_agent_tools_are_read_only_git(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    cfg = load_config(TEMPLATE)
    tools = {t.strip() for t in cfg.agent.tools.split(",") if t.strip()}
    assert {"git_status", "git_diff", "git_log"} <= tools
    forbidden = {
        "git_commit",
        "shell_exec",
        "code_interpreter",
        "repl",
        "apply_patch",
        "file_write",
    }
    assert not tools & forbidden


def test_pii_scanner_off_but_secret_scanner_kept(tmp_path, monkeypatch):
    """Recipient addresses must reach the model unredacted (propose_save_mail_draft);
    the explicit TOML value wins over the profile, secret scanning stays on."""
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    cfg = load_config(TEMPLATE)
    assert cfg.security.pii_scanner is False
    assert cfg.security.secret_scanner is True
    assert cfg.security.profile == "personal" and cfg.security.mode == "redact"
