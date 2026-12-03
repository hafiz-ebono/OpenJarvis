"""Claude Code session connector.

Reads ``~/.claude/projects/<project>/<session>.jsonl`` transcripts and yields
one :class:`Document` per session containing only user/assistant text.
Transcripts are private: all content and titles are redacted before yield.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator, List, Optional

from openjarvis.connectors._stubs import BaseConnector, Document, SyncStatus
from openjarvis.core.registry import ConnectorRegistry

_REDACT_PATTERNS = [
    re.compile(r"sk-ant-[\w-]+"),
    re.compile(r"sk-[\w-]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"xox[abpr]-[\w-]+"),
    re.compile(r"Bearer\s+[\w.+/=-]+"),
    re.compile(
        r"""["']?(password|passwd|secret|token|api[_-]?key)["']?\s*[=:]\s*"""
        r"""(?:"[^"]*"|'[^']*'|\S+)""",
        re.IGNORECASE,
    ),
]


def redact(text: str) -> str:
    for pat in _REDACT_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    return text


def _texts(obj: dict) -> List[str]:
    """Return user/assistant text blocks of one transcript line."""
    if obj.get("type") not in ("user", "assistant"):
        return []
    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    if isinstance(content, str):
        parts = [content]
    elif isinstance(content, list):
        parts = [
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("type") == "text"
        ]
    else:
        return []
    # ponytail: only the plain injected-tag prefix is detected
    return [
        f"{obj['type']}: {p}"
        for p in parts
        if isinstance(p, str)
        and p.strip()
        and not p.lstrip().startswith("<system-reminder>")
    ]


# claude-mem observer logs are not user work. ponytail: dir-name match only.
ALWAYS_EXCLUDE = ("claude-mem-observer-sessions",)


@ConnectorRegistry.register("claude_sessions")
class ClaudeSessionsConnector(BaseConnector):
    connector_id = "claude_sessions"
    display_name = "Claude Code Sessions"
    auth_type = "filesystem"

    def __init__(
        self,
        root: str = "~/.claude/projects",
        exclude: Optional[List[str]] = None,
        max_file_bytes: int = 20_000_000,
    ) -> None:
        self._root = Path(root).expanduser()
        self._exclude = [x for x in (exclude or []) if x] + list(ALWAYS_EXCLUDE)
        self._max_file_bytes = max_file_bytes
        self._items_synced = 0
        self._items_total = 0

    def is_connected(self) -> bool:
        return self._root.is_dir()

    def disconnect(self) -> None:
        pass

    def sync(
        self,
        *,
        since: Optional[datetime] = None,
        cursor: Optional[str] = None,  # noqa: ARG002
    ) -> Iterator[Document]:
        self._items_synced = self._items_total = 0
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)  # naive => UTC
        if not self.is_connected():
            return
        for fpath in sorted(self._root.glob("*/*.jsonl")):
            project = fpath.parent.name
            if any(x in project for x in self._exclude):
                continue
            self._items_total += 1
            try:
                st = fpath.stat()
                if st.st_size > self._max_file_bytes:
                    continue
                mtime = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                if since is not None and mtime < since:
                    continue
                chunks: List[str] = []
                with fpath.open(encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        try:
                            obj = json.loads(line)
                        except (ValueError, RecursionError):
                            continue
                        if isinstance(obj, dict):
                            chunks.extend(_texts(obj))
            except OSError:
                continue
            if not chunks:
                continue
            self._items_synced += 1
            yield Document(
                doc_id=f"claude_sessions:{fpath.stem}",
                source="claude_sessions",
                doc_type="session",
                content=redact("\n\n".join(chunks)),
                title=redact(project),
                timestamp=mtime,
            )

    def sync_status(self) -> SyncStatus:
        return SyncStatus(
            state="idle",
            items_synced=self._items_synced,
            items_total=self._items_total,
        )
