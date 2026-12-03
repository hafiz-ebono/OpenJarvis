"""Per-source modes: parsing, and refusal of off sources in sync and digest."""

from unittest.mock import patch

import pytest

from openjarvis.connectors import sync_engine
from openjarvis.connectors.pipeline import IngestionPipeline
from openjarvis.connectors.store import KnowledgeStore
from openjarvis.connectors.sync_engine import SyncEngine
from openjarvis.core.registry import ConnectorRegistry
from openjarvis.tools.digest_collect import DigestCollectTool
from openjarvis.work import sources
from openjarvis.work.policy import WorkModeError
from openjarvis.work.sources import SOURCES, SourceOffError


def _fake(cid, calls):
    class Fake:
        connector_id = cid

        def is_connected(self):
            return True

        def sync(self, *, since=None, cursor=None, **kw):
            calls.append(cid)
            return iter(())

    return Fake


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setattr(sync_engine, "DEFAULT_CONFIG_DIR", tmp_path)
    store = KnowledgeStore(db_path=tmp_path / "k.db")
    return SyncEngine(IngestionPipeline(store=store), state_db=str(tmp_path / "s.db"))


def _write(text):
    sources.sources_path().write_text(text)


def test_modes_parse_and_validate(work_on):
    _write(
        'mail = "propose"\ntrello = "read"\ngdrive = "off"\n'
        'repos = ["/x"]\nfolders = []\nclaude_sessions = "read"\n'
    )
    modes = sources.source_modes()
    assert modes["mail"] == "propose" and modes["trello"] == "read"
    assert modes["gdrive"] == "off" and modes["claude_sessions"] == "read"
    assert modes["repos"] == "read" and modes["folders"] == "off"

    _write('mail = "read"\ntrello = "off"\ngdrive = "read"\n')  # stage 2 file
    assert sources.source_modes()["claude_sessions"] == "off"

    for text in (
        'gdrive = "propose"\n',
        'mail = "write"\n',
        'repos = "x"\n',
        "mail = [unclosed\n",
    ):
        _write(text)
        with pytest.raises(WorkModeError):
            sources.source_modes()


def test_missing_file_means_all_off_in_work_mode(work_on):
    assert sources.source_modes() == {n: "off" for n in SOURCES}


def test_work_off_means_unrestricted(work_off):
    _write('gdrive = "off"\n')
    assert sources.source_modes() == {n: "read" for n in SOURCES}
    sources.sync_allowed("gdrive")


def test_sync_refused_when_off(work_on, engine):
    calls = []
    _write('gdrive = "off"\nmail = "read"\n')
    with pytest.raises(SourceOffError) as err:
        engine.sync(_fake("gdrive", calls)())
    assert "gdrive is off in work mode" in str(err.value)
    assert calls == []
    assert engine.get_checkpoint("gdrive") is None

    _write('gdrive = "read"\n')
    engine.sync(_fake("gdrive", calls)())
    assert calls == ["gdrive"]

    _write('mail = "off"\n')
    for cid in ("outlook", "gmail_imap", "imap", "gmail"):
        with pytest.raises(SourceOffError):
            engine.sync(_fake(cid, calls)())
    assert calls == ["gdrive"]


def test_unmapped_connectors_refused_in_work_mode(work_on, engine):
    calls = []
    _write('mail = "read"\n')
    with pytest.raises(SourceOffError) as err:
        engine.sync(_fake("slack", calls)())
    assert str(err.value) == "slack is not a work source"
    assert calls == []
    assert engine.get_checkpoint("slack") is None


def test_unmapped_connectors_sync_when_work_off(work_off, engine):
    calls = []
    engine.sync(_fake("slack", calls)())
    assert calls == ["slack"]


def test_unreadable_work_setting_stops_sync(work_on, engine):
    calls = []
    work_on.write_text("[work\n")
    with pytest.raises(WorkModeError):
        engine.sync(_fake("slack", calls)())
    assert calls == []


def test_invalid_file_stops_sync(work_on, engine):
    calls = []
    _write('mail = "nope"\n')
    with pytest.raises(WorkModeError):
        engine.sync(_fake("imap", calls)())
    assert calls == []


def _digest(calls, cid="gdrive"):
    with patch.object(ConnectorRegistry, "contains", return_value=True):
        with patch.object(ConnectorRegistry, "get", return_value=_fake(cid, calls)):
            return DigestCollectTool().execute(sources=[cid])


def test_digest_collect_skips_off_source(work_on):
    calls = []
    _write('gdrive = "off"\n')
    result = _digest(calls)
    assert calls == []
    assert "Connector 'gdrive' is off" in result.content


def test_digest_collect_work_off_unchanged(work_off):
    calls = []
    _write('gdrive = "off"\n')
    _digest(calls)
    assert calls == ["gdrive"]


def test_digest_collect_skips_unmapped_in_work_mode(work_on):
    calls = []
    _write('mail = "read"\n')
    result = _digest(calls, "slack")
    assert calls == []
    assert "Connector 'slack' is off" in result.content
