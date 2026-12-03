"""claude.ai data-export connector.

Reads ``conversations.json`` (bare file or inside the export zip) and yields
one :class:`Document` per conversation. Content and titles are redacted.
"""

from __future__ import annotations

import json
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, List, Optional

from openjarvis.connectors._stubs import BaseConnector, Document, SyncStatus
from openjarvis.connectors.claude_sessions import redact
from openjarvis.core.registry import ConnectorRegistry

_MAX_BYTES = 200_000_000
_MEMBER = "conversations.json"


def _msg_text(m: dict) -> str:
    text = m.get("text")
    if isinstance(text, str) and text.strip():
        return text
    blocks = m.get("content")
    if isinstance(blocks, list):
        return "\n".join(
            b["text"]
            for b in blocks
            if isinstance(b, dict)
            and b.get("type") == "text"
            and isinstance(b.get("text"), str)
        )
    return ""


def _parse_ts(value: Any, fallback: datetime) -> datetime:
    try:
        # py3.10 fromisoformat rejects fractional secs not 3/6 digits => mtime fallback
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return fallback
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


@ConnectorRegistry.register("claude_export")
class ClaudeExportConnector(BaseConnector):
    connector_id = "claude_export"
    display_name = "Claude.ai Export"
    auth_type = "filesystem"

    def __init__(self, export_path: str = "") -> None:
        self._path = Path(export_path).expanduser() if export_path else None
        self._items_synced = 0
        self._items_total = 0
        self._error: Optional[str] = None

    def is_connected(self) -> bool:
        return self._path is not None and self._path.is_file()

    def disconnect(self) -> None:
        pass

    def _load(self) -> bytes:
        assert self._path is not None
        if zipfile.is_zipfile(self._path):
            with zipfile.ZipFile(self._path) as zf:
                try:
                    info = zf.getinfo(_MEMBER)
                except KeyError:
                    raise ValueError(f"{_MEMBER} not found in zip") from None
                if info.file_size > _MAX_BYTES:
                    raise ValueError("conversations.json too large")
                with zf.open(info) as fh:
                    data = fh.read(_MAX_BYTES + 1)  # header size can lie
        else:
            if self._path.stat().st_size > _MAX_BYTES:
                raise ValueError("conversations.json too large")
            data = self._path.read_bytes()
        if len(data) > _MAX_BYTES:
            raise ValueError("conversations.json too large")
        return data

    def sync(
        self,
        *,
        since: Optional[datetime] = None,
        cursor: Optional[str] = None,  # noqa: ARG002
    ) -> Iterator[Document]:
        self._items_synced = self._items_total = 0
        self._error = None
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)  # naive => UTC
        if not self.is_connected():
            self._error = "export file not found"
            return
        try:
            mtime = datetime.fromtimestamp(self._path.stat().st_mtime, tz=timezone.utc)
            convs = json.loads(self._load())
            if not isinstance(convs, list):
                raise ValueError("conversations.json is not a list")
        except Exception as exc:  # noqa: BLE001 - sync() must never raise (zip errors vary)
            self._error = f"{type(exc).__name__}: {exc}"
            return
        # counts every list entry, including ones skipped (no uuid / no text)
        self._items_total = len(convs)
        for conv in convs:
            if not isinstance(conv, dict) or not conv.get("uuid"):
                continue
            msgs = conv.get("chat_messages")
            chunks: List[str] = []
            for m in msgs if isinstance(msgs, list) else []:
                if isinstance(m, dict) and (t := _msg_text(m)).strip():
                    chunks.append(f"{m.get('sender', 'unknown')}: {t}")
            if not chunks:
                continue
            ts = _parse_ts(conv.get("created_at"), mtime)
            if since is not None and ts < since:
                continue
            self._items_synced += 1
            yield Document(
                doc_id=f"claude_export:{conv['uuid']}",
                source="claude_export",
                doc_type="conversation",
                content=redact("\n\n".join(chunks)),
                title=redact(str(conv.get("name") or "Untitled")),
                timestamp=ts,
            )

    def sync_status(self) -> SyncStatus:
        return SyncStatus(
            state="error" if self._error else "idle",
            items_synced=self._items_synced,
            items_total=self._items_total,
            error=self._error,
        )
