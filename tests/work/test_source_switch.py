"""Switching a source off, read or propose: settings, purge, setup, start, CLI."""

from __future__ import annotations

import json
import socket
import sqlite3
from functools import partial
from types import SimpleNamespace

import click
import pytest
import tomlkit
from click.testing import CliRunner

from openjarvis.cli import work_cmd
from openjarvis.connectors import sync_engine
from openjarvis.connectors.pipeline import IngestionPipeline
from openjarvis.connectors.store import KnowledgeStore
from openjarvis.connectors.sync_engine import SyncEngine
from openjarvis.core import config as core_config
from openjarvis.core.paths import get_config_path
from openjarvis.core.registry import ToolRegistry
from openjarvis.tools import work_assistant_tools as wat
from openjarvis.tools.file_read import FileReadTool
from openjarvis.tools.work_assistant_tools import GATED_TRELLO_WRITES, MAIL_DRAFT_TOOL
from openjarvis.work import doctor, policy, sources
from openjarvis.work.files import (
    UNREDACTED,
    WORK_SETTINGS,
    plan_config,
    upsert_mcp_server,
    write_config,
)
from openjarvis.work.free_list import TRELLO_READ_TOOLS
from openjarvis.work.sources import purge_off_sources, read_sources, set_mode
from tests.tools.test_work_assistant_tools import Fake
from tests.work.test_setup_cmd import IMAP_PW, SENTINEL, FakeTesters, _run

BASE = str(WORK_SETTINGS["agent"]["tools"]).split(",")
RESTART = "Restart the server (uv run jarvis work start)"
MARKER = "zqxmarkerdrivetext"
CLAUDE_MEM_DIR = "-Users-u--claude-mem-observer-sessions--3"


@pytest.fixture(autouse=True)
def default_dbs(tmp_path, monkeypatch):
    """The default knowledge and sync-state DBs live in tmp_path."""
    monkeypatch.setattr(core_config, "DEFAULT_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(sync_engine, "DEFAULT_CONFIG_DIR", tmp_path)


@pytest.fixture
def cfg(work_on):
    doc, _ = plan_config(work_on, WORK_SETTINGS)
    write_config(work_on, doc)
    for backup in _backups(work_on):
        backup.unlink()
    return work_on


@pytest.fixture
def index(tmp_path):
    store = KnowledgeStore(db_path=tmp_path / "knowledge.db")
    yield store, str(tmp_path / "sync_state.db")
    store.close()


def _doc(path):
    return tomlkit.parse(path.read_text()).unwrap()


def _tools(path):
    return _doc(path)["agent"]["tools"].split(",")


def _backups(path):
    return sorted(path.parent.glob(f"{path.name}.bak-*"))


def _modes(**kw):
    return {**dict.fromkeys(sources.SOURCES, "off"), **kw}


def _count(db, where, *args):
    with sqlite3.connect(db) as conn:
        sql = f"SELECT COUNT(*) FROM knowledge_chunks WHERE {where}"
        return conn.execute(sql, args).fetchone()[0]


def _checkpoint(state, cid):
    with SyncEngine(IngestionPipeline(store=None), state_db=state) as engine:
        return engine.get_checkpoint(cid)


def _save_checkpoint(state, cid):
    with SyncEngine(IngestionPipeline(store=None), state_db=state) as engine:
        engine.restore_checkpoint(
            cid, {"items_synced": 1, "cursor": "c", "last_sync": None, "error": None}
        )


# -- settings -------------------------------------------------------------------


def test_agent_tools_follow_modes():
    existing = ",".join([*BASE, "calculator"])
    on = dict(gdrive="read", claude_sessions="read", folders="read", repos="read")
    names = sources.agent_tools(
        _modes(mail="propose", trello="propose", **on), existing
    ).split(",")
    assert {*BASE, "knowledge_search", MAIL_DRAFT_TOOL, "calculator"} <= set(names)
    assert TRELLO_READ_TOOLS | set(GATED_TRELLO_WRITES) <= set(names)

    reads = sources.agent_tools(_modes(mail="read", trello="read"), existing)
    reads = reads.split(",")
    assert not set(GATED_TRELLO_WRITES) & set(reads)
    assert MAIL_DRAFT_TOOL not in reads
    assert TRELLO_READ_TOOLS <= set(reads)
    assert {"knowledge_search", "calculator"} <= set(reads)

    # All off: exactly the WORK_SETTINGS base (stage 3 task tools included).
    assert sources.agent_tools(_modes(), "").split(",") == BASE
    assert sources.agent_tools(_modes(), existing).split(",") == [*BASE, "calculator"]
    # Names a source owns leave when it is off; user extras stay.
    assert sources.agent_tools(_modes(), ",".join(names)).split(",") == [
        *BASE,
        "calculator",
    ]


def test_trello_entry_follows_mode():
    def servers(doc):
        raw = json.loads(str(doc["tools"]["mcp"]["servers"]))
        return {s["name"]: s for s in raw}

    doc = tomlkit.document()
    upsert_mcp_server(doc, {"name": "other", "command": "x"})
    upsert_mcp_server(doc, sources.trello_mcp_entry())
    assert sources.apply_trello(doc, "off") is True
    assert set(servers(doc)) == {"other"}
    assert sources.apply_trello(doc, "off") is False

    sources.apply_trello(doc, "read")
    assert servers(doc)["trello"]["include_tools"] == sorted(TRELLO_READ_TOOLS)
    sources.apply_trello(doc, "propose")
    assert servers(doc)["trello"]["include_tools"] == sorted(TRELLO_READ_TOOLS) + list(
        GATED_TRELLO_WRITES
    )
    assert "other" in servers(doc)
    assert sources.trello_mcp_entry()["include_tools"] == sorted(TRELLO_READ_TOOLS)


# -- purge ----------------------------------------------------------------------


def test_set_mode_off_purges_index(cfg, index, tmp_path):
    store, state = index
    db = tmp_path / "knowledge.db"
    sources.write_sources({"gdrive": "read"})
    store.store(f"quarterly {MARKER} plan", source="gdrive", doc_id="g1", title="P")
    store.store("other words", source="slack", doc_id="s1", title="S")
    _save_checkpoint(state, "gdrive")
    assert _count(db, "source='gdrive'") > 0
    slack = _count(db, "source='slack'")

    lines = set_mode(
        "gdrive", "off", purge=partial(purge_off_sources, store=store, state_db=state)
    )

    assert "gdrive: read -> off" in lines
    assert _count(db, "source='gdrive'") == 0
    assert _count(db, "source='slack'") == slack
    assert _checkpoint(state, "gdrive") is None
    assert store.retrieve(MARKER) == []
    # The deleted text is gone from the DB file and its WAL, not just unlinked.
    for path in (db, tmp_path / "knowledge.db-wal"):
        if path.exists():
            assert MARKER.encode() not in path.read_bytes()
    # Repeatable, and other sources stay.
    assert purge_off_sources(store=store, state_db=state) == 0
    assert _count(db, "source='slack'") == slack


def test_purge_with_defaults_creates_no_db(cfg, tmp_path):
    sources.write_sources({})
    assert purge_off_sources() == 0
    assert not (tmp_path / "knowledge.db").exists()
    assert not (tmp_path / "sync_state.db").exists()


def test_purge_does_nothing_with_work_off(work_off, index, tmp_path):
    store, state = index
    sources.write_sources({"gdrive": "off"})
    store.store("words", source="gdrive", doc_id="g1")
    assert purge_off_sources(store=store, state_db=state) == 0
    assert _count(tmp_path / "knowledge.db", "source='gdrive'") == 1


def test_start_purges_off_sources_left_from_before(cfg, index, tmp_path, monkeypatch):
    store, state = index
    db = tmp_path / "knowledge.db"
    sources.write_sources({"mail": "off"})
    store.store("from imap", source="imap", doc_id="i1")
    store.store("from gmail", source="gmail", doc_id="m1")
    store.store("kept", source="slack", doc_id="s1")
    _save_checkpoint(state, "gmail_imap")
    events: list[tuple[str, int]] = []
    mail = "source IN ('imap', 'gmail')"

    def checks(*a, **kw):
        events.append(("doctor", _count(db, mail)))
        return []

    class Child:
        returncode = 0
        terminated = False

        def poll(self):
            return None

        def wait(self, timeout=None):
            if not self.terminated:
                raise KeyboardInterrupt
            return 0

        def terminate(self):
            self.terminated = True

    def popen(argv, env=None, **kw):
        events.append(("popen", _count(db, mail)))
        return Child()

    class Resp:
        def close(self):
            pass

    monkeypatch.setattr(policy, "prepare_server", lambda config: None)
    monkeypatch.setattr(doctor, "run_checks", checks)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    from openjarvis.work import start

    code = start.run_start(
        port=port,
        popen=popen,
        opener=lambda url: True,
        probe=lambda url, timeout: Resp(),
        sleep=lambda s: None,
    )
    assert code == 0
    # Purged before doctor (which fails on leftovers) and before the server.
    assert events == [("doctor", 0), ("popen", 0)]
    assert _count(db, "source='slack'") == 1
    assert _checkpoint(state, "gmail_imap") is None


def test_purge_removes_old_claude_mem_rows(cfg, index, tmp_path):
    store, state = index
    sources.write_sources({"claude_sessions": "read"})
    store.store("observer", source="claude_sessions", doc_id="a", title=CLAUDE_MEM_DIR)
    store.store("real", source="claude_sessions", doc_id="b", title="-Users-u-proj")
    assert purge_off_sources(store=store, state_db=state) == 1
    db = tmp_path / "knowledge.db"
    assert _count(db, "title=?", CLAUDE_MEM_DIR) == 0
    assert _count(db, "title=?", "-Users-u-proj") == 1
    assert purge_off_sources(store=store, state_db=state) == 0


# -- set_mode -------------------------------------------------------------------


def test_set_mode_keeps_comments_and_backs_up(cfg, index):
    cfg.write_text("# mine\n" + cfg.read_text())
    lines = set_mode("trello", "read")
    assert lines[0].startswith(RESTART)
    assert "# mine" in cfg.read_text()
    assert len(_backups(cfg)) == 1
    assert TRELLO_READ_TOOLS <= set(_tools(cfg))
    assert set(BASE) <= set(_tools(cfg))
    assert set_mode("trello", "read") == []
    assert len(_backups(cfg)) == 1


def test_read_only_and_list_sources(cfg, index):
    sources.write_sources({"repos": ["/r"], "mail": "read"})

    def snap():
        return cfg.read_bytes(), sources.sources_path().read_bytes()

    before = snap()
    with pytest.raises(click.ClickException):
        set_mode("gdrive", "propose")
    assert snap() == before
    with pytest.raises(click.ClickException, match="uv run jarvis work setup"):
        set_mode("repos", "read")
    assert snap() == before
    with pytest.raises(click.ClickException):
        set_mode("nope", "off")
    assert snap() == before
    set_mode("repos", "off")
    assert read_sources()["repos"] == []
    assert read_sources()["mail"] == "read"


def test_tools_enabled_override_refused(cfg, index):
    cfg.write_text(cfg.read_text() + '\n[tools]\nenabled = "x"\n')
    before = cfg.read_bytes()
    with pytest.raises(click.ClickException, match=r"\[tools\] enabled overrides"):
        set_mode("trello", "propose")
    assert cfg.read_bytes() == before
    assert not sources.sources_path().exists()
    assert _backups(cfg) == []


def test_set_mode_refused_with_work_off(work_off):
    with pytest.raises(click.ClickException, match="Work mode is off"):
        set_mode("trello", "read")
    assert not sources.sources_path().exists()


def test_sources_mail_on_sets_pii_and_warns(cfg, index):
    lines = set_mode("mail", "read")
    assert _doc(cfg)["security"]["pii_scanner"] is False
    assert UNREDACTED in lines
    assert UNREDACTED not in set_mode("mail", "propose")
    assert MAIL_DRAFT_TOOL in _tools(cfg)
    cfg.write_text(cfg.read_text().replace("pii_scanner = false", "pii_scanner = true"))
    lines = set_mode("mail", "off")
    assert _doc(cfg)["security"]["pii_scanner"] is True
    assert UNREDACTED not in lines
    assert MAIL_DRAFT_TOOL not in _tools(cfg)
    assert "knowledge_search" not in _tools(cfg)


def test_cli_sources_switch(cfg, index):
    runner = CliRunner()
    result = runner.invoke(work_cmd.work, ["sources", "trello", "propose"])
    assert result.exit_code == 0, result.output
    out = result.output
    assert out.index(RESTART) < out.index("trello: off -> propose")
    servers = json.loads(str(_doc(cfg)["tools"]["mcp"]["servers"]))
    assert set(GATED_TRELLO_WRITES) <= set(servers[0]["include_tools"])
    assert runner.invoke(work_cmd.work, ["sources", "trello", "maybe"]).exit_code == 2
    assert runner.invoke(work_cmd.work, ["sources", "nope", "off"]).exit_code == 2
    assert runner.invoke(work_cmd.work, ["sources", "trello"]).exit_code == 2
    listed = runner.invoke(work_cmd.work, ["sources"])
    assert listed.exit_code == 0, listed.output
    assert "trello: propose" in listed.output
    assert "gdrive: off" in listed.output


def test_cli_sources_work_off(work_off):
    result = CliRunner().invoke(work_cmd.work, ["sources", "trello", "read"])
    assert result.exit_code == 1
    assert "Work mode is off" in result.output


# -- setup ----------------------------------------------------------------------


def test_setup_asks_propose_for_mail_and_trello(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OPENJARVIS_CONFIG", raising=False)
    text = (
        f"{SENTINEL}\n"
        f"y\nme@example.invalid\n\n{IMAP_PW}\ny\n"  # mail, propose y
        "y\nkey\ntoken\nn\n"  # trello, propose n
        "y\nclient-id\nsecret\n"  # drive: no propose question
        "n\nn\nn\n"
    )
    result = _run([], text, FakeTesters())
    assert result.exit_code == 0, result.output
    assert result.output.count("Let the assistant propose") == 2
    assert "propose drafts?" in result.output
    assert "propose card changes?" in result.output
    choices = read_sources()
    assert choices["mail"] == "propose"
    assert choices["trello"] == "read"
    assert choices["gdrive"] == "read"
    path = get_config_path()
    assert MAIL_DRAFT_TOOL in _tools(path)
    assert not set(GATED_TRELLO_WRITES) & set(_tools(path))
    assert set(BASE) <= set(_tools(path))

    # Empty answers keep every previous choice, propose included.
    before = path.read_bytes()
    again = _run([], "\n" * 14, FakeTesters())
    assert again.exit_code == 0, again.output
    assert read_sources()["mail"] == "propose"
    assert read_sources()["trello"] == "read"
    assert "Config already up to date" in again.output
    assert path.read_bytes() == before


# -- file reads and terminal tools ----------------------------------------------


def _session_file(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "h"))
    path = tmp_path / "h" / ".claude" / "projects" / "p" / "s.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("session\n")
    return str(path)


def test_off_sessions_not_readable(work_on, tmp_path, monkeypatch):
    path = _session_file(tmp_path, monkeypatch)
    sources.write_sources({"claude_sessions": "off"})
    assert FileReadTool().execute(path=path).success is False
    sources.write_sources({"claude_sessions": "read"})
    assert FileReadTool().execute(path=path).success is True


def test_sessions_readable_with_work_off(work_off, tmp_path, monkeypatch):
    path = _session_file(tmp_path, monkeypatch)
    sources.write_sources({"claude_sessions": "off"})
    assert FileReadTool().execute(path=path).success is True


@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.setitem(ToolRegistry._entries(), MAIL_DRAFT_TOOL, Fake)
    served = {n: Fake(n) for n in [*sorted(TRELLO_READ_TOOLS), *GATED_TRELLO_WRITES]}

    def loader(mcp_cfg):
        (entry,) = mcp_cfg.servers
        include = set(entry["include_tools"])
        return [t for n, t in served.items() if n in include], []

    monkeypatch.setattr(wat, "load_mcp_tools_from_config", loader)
    mcp = SimpleNamespace(enabled=True, servers=[sources.trello_mcp_entry()])
    return SimpleNamespace(tools=SimpleNamespace(mcp=mcp))


def _built(config):
    return {t.spec.name for t in wat.build_work_tools(config, interactive=True)}


def test_terminal_tools_follow_modes(work_on, terminal):
    sources.write_sources({"trello": "read", "mail": "read"})
    names = _built(terminal)
    assert TRELLO_READ_TOOLS <= names
    assert not set(GATED_TRELLO_WRITES) & names
    assert MAIL_DRAFT_TOOL not in names

    sources.write_sources({"trello": "propose", "mail": "propose"})
    names = _built(terminal)
    assert set(GATED_TRELLO_WRITES) <= names
    assert MAIL_DRAFT_TOOL in names


def test_terminal_tools_work_off_unchanged(work_off, terminal):
    sources.write_sources({"trello": "off", "mail": "off"})
    assert _built(terminal) == set(TRELLO_READ_TOOLS)


def _marker_on_disk(tmp_path):
    files = (tmp_path / "knowledge.db", tmp_path / "knowledge.db-wal")
    return [p.name for p in files if p.exists() and MARKER.encode() in p.read_bytes()]


def _fill(store, n=200):
    for i in range(n):  # enough rows to force page splits
        store.store(f"x {MARKER} y {i}", source="gdrive", doc_id=f"g{i}", title="T")
        store.store(f"keep {i}", source="slack", doc_id=f"s{i}", title="K")


def test_purge_scrubs_page_splits(cfg, index, tmp_path):
    store, state = index
    sources.write_sources({"gdrive": "off"})
    _fill(store)
    assert purge_off_sources(store=store, state_db=state) == 200
    assert _marker_on_disk(tmp_path) == []
    assert _count(tmp_path / "knowledge.db", "source='slack'") == 200


def test_set_mode_with_server_reading_says_when_cleared(cfg, index, tmp_path):
    store, state = index
    sources.write_sources({"gdrive": "read"})
    _fill(store)
    reader = sqlite3.connect(tmp_path / "knowledge.db")  # a running server
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM knowledge_chunks").fetchone()
    try:
        lines = set_mode(
            "gdrive",
            "off",
            purge=partial(purge_off_sources, store=store, state_db=state),
        )
    finally:
        reader.rollback()
        reader.close()
    assert sources.NOT_CLEARED in lines
    assert _count(tmp_path / "knowledge.db", "source='gdrive'") == 0
    # Start (no server yet) finishes the job, though nothing is left to delete.
    assert purge_off_sources(store=store, state_db=state) == 0
    assert _marker_on_disk(tmp_path) == []


def test_set_mode_writes_sources_before_config(cfg, index, monkeypatch):
    order = []
    monkeypatch.setattr(sources, "write_sources", lambda c: order.append("sources"))
    monkeypatch.setattr(
        sources, "write_config", lambda p, d: order.append("config") or None
    )
    set_mode("trello", "read")
    assert order == ["sources", "config"]


def test_setup_warns_when_tools_enabled(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("OPENJARVIS_HOME", str(home))
    monkeypatch.delenv("OPENJARVIS_CONFIG", raising=False)
    get_config_path().write_text('[tools]\nenabled = "x"\n')
    result = _run(["--yes"], f"{SENTINEL}\n" + "n\n" * 6, FakeTesters())
    assert result.exit_code == 0, result.output
    assert sources.TOOLS_OVERRIDE in result.output
