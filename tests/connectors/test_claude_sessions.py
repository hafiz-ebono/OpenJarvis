"""Tests for the Claude Code session connector (fabricated fixtures only)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from openjarvis.connectors.claude_sessions import ClaudeSessionsConnector, redact

FAKE_KEY = "sk-ant-FAKE123456789012345"


def _line(role: str, content) -> str:
    return json.dumps({"type": role, "message": {"role": role, "content": content}})


def _write(root: Path, project: str, sid: str, lines: list[str]) -> Path:
    d = root / project
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sid}.jsonl"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def test_yields_user_and_assistant_text(tmp_path):
    _write(
        tmp_path,
        "-proj-a",
        "sess1",
        [
            _line("user", "hello there"),
            _line("assistant", [{"type": "text", "text": "hi back"}]),
        ],
    )
    docs = list(ClaudeSessionsConnector(root=str(tmp_path)).sync())
    assert len(docs) == 1
    d = docs[0]
    assert d.doc_id == "claude_sessions:sess1"
    assert d.doc_type == "session"
    assert d.title == "-proj-a"
    assert "hello there" in d.content and "hi back" in d.content


def test_skips_tool_results_and_tool_use(tmp_path):
    _write(
        tmp_path,
        "p",
        "s",
        [
            _line(
                "assistant",
                [
                    {"type": "thinking", "thinking": "SECRETTHOUGHT"},
                    {
                        "type": "tool_use",
                        "name": "Bash",
                        "input": {"command": "TOOLINPUT"},
                    },
                ],
            ),
            _line("user", [{"type": "tool_result", "content": "TOOLOUTPUT"}]),
            json.dumps({"type": "summary", "summary": "SUMMARYTEXT"}),
            _line("user", "kept"),
        ],
    )
    c = list(ClaudeSessionsConnector(root=str(tmp_path)).sync())[0].content
    assert "kept" in c
    for bad in ("SECRETTHOUGHT", "TOOLINPUT", "TOOLOUTPUT", "SUMMARYTEXT"):
        assert bad not in c


def test_redacts_secrets(tmp_path):
    _write(
        tmp_path,
        f"proj-{FAKE_KEY}",
        "s",
        [
            _line(
                "user", f"key {FAKE_KEY} and password=hunter2 and AKIAABCDEFGHIJKLMNOP"
            ),
        ],
    )
    d = list(ClaudeSessionsConnector(root=str(tmp_path)).sync())[0]
    assert FAKE_KEY not in d.content and FAKE_KEY not in d.title
    assert "hunter2" not in d.content and "AKIAABCDEFGHIJKLMNOP" not in d.content
    assert "[REDACTED]" in d.content
    assert redact("Authorization: Bearer abc.def-1") == "Authorization: [REDACTED]"


def test_since_filters_by_mtime(tmp_path):
    old = _write(tmp_path, "p", "old", [_line("user", "old")])
    _write(tmp_path, "p", "new", [_line("user", "new")])
    os.utime(old, (1_000_000_000, 1_000_000_000))
    since = datetime(2020, 1, 1, tzinfo=timezone.utc)
    c = ClaudeSessionsConnector(root=str(tmp_path))
    ids = [d.doc_id for d in c.sync(since=since)]
    assert ids == ["claude_sessions:new"]


def test_exclude_matches_project_dir_substring(tmp_path):
    _write(tmp_path, "-Users-me-secretproj", "a", [_line("user", "x")])
    _write(tmp_path, "-Users-me-ok", "b", [_line("user", "y")])
    c = ClaudeSessionsConnector(root=str(tmp_path), exclude=["secretproj"])
    assert [d.doc_id for d in c.sync()] == ["claude_sessions:b"]


def test_malformed_line_skipped_not_fatal(tmp_path):
    _write(tmp_path, "p", "s", ["{not json", _line("user", "survivor")])
    docs = list(ClaudeSessionsConnector(root=str(tmp_path)).sync())
    assert "survivor" in docs[0].content


def test_oversize_file_skipped(tmp_path):
    _write(tmp_path, "p", "big", [_line("user", "x" * 500)])
    c = ClaudeSessionsConnector(root=str(tmp_path), max_file_bytes=100)
    assert list(c.sync()) == []


def test_is_connected_false_when_root_missing(tmp_path):
    assert not ClaudeSessionsConnector(root=str(tmp_path / "nope")).is_connected()
    assert ClaudeSessionsConnector(root=str(tmp_path)).is_connected()


def test_naive_since_treated_as_utc(tmp_path):
    p = _write(tmp_path, "p", "s", [_line("user", "x")])
    os.utime(p, (1_700_000_000, 1_700_000_000))  # 2023-11-14 UTC
    c = ClaudeSessionsConnector(root=str(tmp_path))
    assert len(list(c.sync(since=datetime(2020, 1, 1)))) == 1
    assert list(c.sync(since=datetime(2030, 1, 1))) == []


def test_non_utf8_bytes_no_crash(tmp_path):
    d = tmp_path / "p"
    d.mkdir()
    (d / "s.jsonl").write_bytes(
        b"\xff\xfe junk\n" + _line("user", "after-junk").encode() + b"\n"
    )
    docs = list(ClaudeSessionsConnector(root=str(tmp_path)).sync())
    assert "after-junk" in docs[0].content


def test_unreadable_file_skipped(tmp_path):
    p = _write(tmp_path, "p", "locked", [_line("user", "x")])
    _write(tmp_path, "p", "ok", [_line("user", "y")])
    p.chmod(0)
    try:
        ids = [d.doc_id for d in ClaudeSessionsConnector(root=str(tmp_path)).sync()]
    finally:
        p.chmod(0o644)
    assert ids == ["claude_sessions:ok"]


def test_redaction_hardening():
    for text in (
        f"Bearer {FAKE_KEY}",
        "sk-proj-FAKE1234567890abcdefgh",
        '{"token": "fakeval123"}',
        "password = hunter2",
        '"api_key": "fake key with spaces"',
        "ghp_FAKE1234567890abcdefghij",
        "xoxb-FAKE-123-abc",
    ):
        out = redact(text)
        assert "FAKE" not in out and "fake" not in out and "hunter2" not in out
        assert "[REDACTED]" in out


def test_empty_exclude_entry_excludes_nothing(tmp_path):
    _write(tmp_path, "p", "s", [_line("user", "x")])
    c = ClaudeSessionsConnector(root=str(tmp_path), exclude=[""])
    assert len(list(c.sync())) == 1


def test_claude_mem_observer_sessions_excluded(tmp_path):
    _write(
        tmp_path, "-Users-u--claude-mem-observer-sessions--3", "a", [_line("user", "x")]
    )
    _write(tmp_path, "-Users-u-proj", "b", [_line("user", "y")])
    c = ClaudeSessionsConnector(root=str(tmp_path))
    assert [d.doc_id for d in c.sync()] == ["claude_sessions:b"]
    assert c._items_total == 1
    _write(tmp_path, "-Users-u-other", "c", [_line("user", "z")])
    c = ClaudeSessionsConnector(root=str(tmp_path), exclude=["proj"])
    assert [d.doc_id for d in c.sync()] == ["claude_sessions:c"]
