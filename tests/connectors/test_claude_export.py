import json
import zipfile
from datetime import datetime, timezone

from openjarvis.connectors.claude_export import ClaudeExportConnector

FAKE = "sk-ant-FAKEFAKEFAKE1234"


def _convs():
    return [
        {
            "uuid": "u1",
            "name": f"Plan {FAKE}",
            "created_at": "2025-03-01T10:00:00Z",
            "chat_messages": [
                {"sender": "human", "text": f"my key is {FAKE}"},
                {
                    "sender": "assistant",
                    "text": "",
                    "content": [{"type": "text", "text": "ok"}],
                },
            ],
        },
        {
            "uuid": "u2",
            "name": "B",
            "created_at": "bad",
            "chat_messages": [{"sender": "human", "text": "hi"}],
        },
    ]


def _zip(tmp_path, member="conversations.json"):
    p = tmp_path / "export.zip"
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr(member, json.dumps(_convs()))
    return p


def test_one_document_per_conversation(tmp_path):
    c = ClaudeExportConnector(str(_zip(tmp_path)))
    docs = list(c.sync())
    assert [d.doc_id for d in docs] == ["claude_export:u1", "claude_export:u2"]
    assert docs[0].doc_type == "conversation"
    assert docs[0].timestamp == datetime(2025, 3, 1, 10, tzinfo=timezone.utc)
    assert "assistant: ok" in docs[0].content
    assert docs[1].timestamp.tzinfo is not None  # mtime fallback


def test_bare_json_path(tmp_path):
    p = tmp_path / "conversations.json"
    p.write_text(json.dumps(_convs()))
    assert len(list(ClaudeExportConnector(str(p)).sync())) == 2


def test_redacts_secrets(tmp_path):
    d = next(iter(ClaudeExportConnector(str(_zip(tmp_path))).sync()))
    assert FAKE not in d.content and FAKE not in d.title


def test_empty_or_missing_file_not_connected(tmp_path):
    for path in ("", str(tmp_path / "nope.zip")):
        c = ClaudeExportConnector(path)
        assert not c.is_connected()
        assert list(c.sync()) == []
        assert c.sync_status().error


def test_malformed_json_returns_no_documents_and_sets_error(tmp_path):
    p = tmp_path / "conversations.json"
    p.write_text("{not json")
    c = ClaudeExportConnector(str(p))
    assert list(c.sync()) == []
    assert c.sync_status().error


def test_wrong_zip_member_refused(tmp_path):
    c = ClaudeExportConnector(str(_zip(tmp_path, "../evil/conversations.json")))
    assert list(c.sync()) == []
    assert c.sync_status().error


def test_oversize_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("openjarvis.connectors.claude_export._MAX_BYTES", 10)
    c = ClaudeExportConnector(str(_zip(tmp_path)))
    assert list(c.sync()) == []
    assert c.sync_status().error


def _bare(tmp_path, obj):
    p = tmp_path / "conversations.json"
    p.write_text(json.dumps(obj))
    return ClaudeExportConnector(str(p))


def _fails(c):
    assert list(c.sync()) == []
    assert c.sync_status().error


def test_corrupt_zip_member_does_not_raise(tmp_path):
    p = _zip(tmp_path)
    raw = bytearray(p.read_bytes())
    # stored (uncompressed) member: switch to deflate in both headers
    # so that the stored bytes are invalid deflate data
    for sig in (b"PK\x03\x04", b"PK\x01\x02"):
        i = raw.find(sig)
        off = i + (8 if sig == b"PK\x03\x04" else 10)
        raw[off : off + 2] = (8).to_bytes(2, "little")
    p.write_bytes(bytes(raw))
    _fails(ClaudeExportConnector(str(p)))


def test_unsupported_compression_does_not_raise(tmp_path):
    p = _zip(tmp_path)
    raw = bytearray(p.read_bytes())
    for sig in (b"PK\x03\x04", b"PK\x01\x02"):
        i = raw.find(sig)
        off = i + (8 if sig == b"PK\x03\x04" else 10)
        raw[off : off + 2] = (99).to_bytes(2, "little")
    p.write_bytes(bytes(raw))
    _fails(ClaudeExportConnector(str(p)))


def test_encrypted_zip_does_not_raise(tmp_path):
    p = _zip(tmp_path)
    raw = bytearray(p.read_bytes())
    for sig in (b"PK\x03\x04", b"PK\x01\x02"):
        i = raw.find(sig)
        off = i + (6 if sig == b"PK\x03\x04" else 8)
        raw[off] |= 1  # encrypted flag
    p.write_bytes(bytes(raw))
    _fails(ClaudeExportConnector(str(p)))


def test_lying_header_bounded_read(tmp_path, monkeypatch):
    p = _zip(tmp_path)
    size = len(json.dumps(_convs()))
    monkeypatch.setattr("openjarvis.connectors.claude_export._MAX_BYTES", size - 1)
    real = zipfile.ZipFile.getinfo

    def lying(self, name):
        info = real(self, name)
        info.file_size = 1
        return info

    monkeypatch.setattr(zipfile.ZipFile, "getinfo", lying)
    _fails(ClaudeExportConnector(str(p)))


def test_oversize_bare_file_refused(tmp_path, monkeypatch):
    monkeypatch.setattr("openjarvis.connectors.claude_export._MAX_BYTES", 10)
    _fails(_bare(tmp_path, _convs()))


def test_non_list_json_refused(tmp_path):
    _fails(_bare(tmp_path, {"uuid": "u1"}))


def test_null_messages_and_non_string_text(tmp_path):
    c = _bare(
        tmp_path,
        [
            {"uuid": "a", "chat_messages": None},
            {"uuid": "b", "chat_messages": [{"sender": "human", "text": 5}]},
            {"uuid": "c", "name": None, "chat_messages": [{"text": "yo"}]},
        ],
    )
    docs = list(c.sync())
    assert [d.doc_id for d in docs] == ["claude_export:c"]
    assert c.sync_status().items_total == 3


def test_since_filter_incl_naive(tmp_path):
    c = _bare(tmp_path, _convs()[:1])
    assert len(list(c.sync(since=datetime(2025, 2, 1)))) == 1
    assert list(c.sync(since=datetime(2025, 4, 1))) == []
    aware = datetime(2025, 4, 1, tzinfo=timezone.utc)
    assert list(c.sync(since=aware)) == []


def test_success_after_failure_clears_error(tmp_path):
    p = tmp_path / "conversations.json"
    p.write_text("{bad")
    c = ClaudeExportConnector(str(p))
    _fails(c)
    p.write_text(json.dumps(_convs()))
    assert len(list(c.sync())) == 2
    assert c.sync_status().error is None
