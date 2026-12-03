"""Source health: one fixed reason per source in doctor, the terminal and the route."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import closing
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from openjarvis.cli import work_cmd
from openjarvis.connectors import sync_engine
from openjarvis.connectors.pipeline import IngestionPipeline
from openjarvis.connectors.store import KnowledgeStore
from openjarvis.connectors.sync_engine import SyncEngine
from openjarvis.core import config as core_config
from openjarvis.core.paths import get_config_dir
from openjarvis.recipes import work_status as ws
from openjarvis.work import routes, sources
from openjarvis.work.policy import WorkModeError
from tests.work.test_approval_routes_work import KEY, _app
from tests.work.test_doctor_cmd import _doctor, _line, home  # noqa: F401

SENTINELS = ("SENTINEL-XYZ", "SENTINEL-PW", "boom SENTINEL")
OK = sources.SourceResult


@pytest.fixture(autouse=True)
def default_dbs(tmp_path, monkeypatch):
    """The default knowledge and sync-state DBs live in tmp_path."""
    monkeypatch.setattr(core_config, "DEFAULT_CONFIG_DIR", tmp_path)
    monkeypatch.setattr(sync_engine, "DEFAULT_CONFIG_DIR", tmp_path)


@pytest.fixture
def set_up(monkeypatch):
    """Mail and Drive count as set up (offline) without real credentials."""
    monkeypatch.setattr(
        sources,
        "_mail_status",
        lambda live: OK("mail", True, "Mail credentials saved."),
    )
    monkeypatch.setattr(
        sources,
        "_gdrive_connector",
        lambda: SimpleNamespace(is_connected=lambda: True),
    )
    monkeypatch.setenv("TRELLO_API_KEY", "k")
    monkeypatch.setenv("TRELLO_TOKEN", "t")


def _cols(**over):
    col = {s: (lambda since, t, s=s: f"data-{s}") for s in ws.SOURCES}
    col.update(over)
    return col


def _run(col, **kw):
    prompts = []
    out = ws.run_status(
        SimpleNamespace(), collectors=col, tools=[],
        summarize=lambda p: prompts.append(p) or "SUMMARY", **kw,
    )  # fmt: skip
    return out, prompts[0]


def _raise(exc):
    def collect(since, tools):
        raise exc

    return collect


def _health():
    return {h.name: h for h in sources.source_health()}


def _checkpoint_error(cid, error):
    state = str(sync_engine.DEFAULT_CONFIG_DIR / "sync_state.db")
    with SyncEngine(IngestionPipeline(store=None), state_db=state) as engine:
        engine.restore_checkpoint(
            cid, {"items_synced": 0, "cursor": None, "last_sync": None, "error": error}
        )


def _client(tmp_path, monkeypatch, **kw):
    app, _ = _app(tmp_path, monkeypatch)
    return TestClient(app, **kw)


def _auth():
    return {"headers": {"Authorization": f"Bearer {KEY}"}}


# -- run_status ----------------------------------------------------------------


def test_off_source_not_collected(work_on, set_up):
    sources.write_sources({"mail": "read", "trello": "read", "claude_sessions": "read"})
    called = []
    col = _cols(Drive=lambda since, t: called.append(1) or "x")
    out, prompt = _run(col)
    assert called == []
    assert "off (not used)" in prompt
    assert "Drive" in prompt  # still named among the five sources
    assert "gdrive" not in json.loads(sources.health_path().read_text())


def test_invalid_sources_file_stops_status(work_on):
    sources.sources_path().write_text('mail = "nope"\n')
    called = []
    col = {s: (lambda since, t: called.append(1) or "x") for s in ws.SOURCES}
    with pytest.raises(WorkModeError):
        _run(col)
    assert called == []


def test_work_mode_error_in_collector_not_swallowed(work_on, set_up):
    sources.write_sources({"mail": "read"})
    with pytest.raises(WorkModeError):
        _run(_cols(mail=_raise(WorkModeError("refused"))))


def test_one_failed_source_others_ok(home, set_up, monkeypatch):  # noqa: F811
    sources.write_sources({"mail": "read", "trello": "read"})
    sources.reconcile_config()  # as start or setup leaves it
    _run(_cols(mail=_raise(RuntimeError("login failed"))))
    health = _health()
    assert (health["mail"].state, health["mail"].detail) == ("failed", "login failed")
    assert health["trello"].state == "ok"
    result = _doctor(monkeypatch)
    assert result.exit_code == 0, result.output
    assert _line(result.output, "mail source") == "WARN"
    assert _line(result.output, "trello source") == "PASS"
    assert "mail source: login failed" in result.output


def test_health_never_shows_raw_errors(home, set_up, monkeypatch, tmp_path):  # noqa: F811
    sources.write_sources(
        {"mail": "read", "trello": "read", "gdrive": "read", "claude_sessions": "read"}
    )
    _checkpoint_error("gdrive", "401 for url https://x.invalid/?token=SENTINEL-XYZ")
    _run(
        _cols(
            mail=_raise(ValueError("password SENTINEL-PW")),
            Trello=_raise(RuntimeError("boom SENTINEL")),
        )
    )
    health = _health()
    assert health["gdrive"].detail == "login failed"
    assert health["mail"].detail == "login failed"
    assert health["trello"].detail == "sync error"
    texts = [repr(sources.source_health())]
    monkeypatch.setenv("OPENJARVIS_API_KEY", KEY)
    client = _client(tmp_path, monkeypatch, **_auth())
    route = client.get("/v1/work/sources")
    assert route.status_code == 200
    texts.append(route.text)
    listed = CliRunner().invoke(work_cmd.work, ["sources"])
    assert listed.exit_code == 0, listed.output
    assert "gdrive: read, failed: login failed" in listed.output
    texts.append(listed.output)
    texts.append(_doctor(monkeypatch).output)
    for text in texts:
        for sentinel in SENTINELS:
            assert sentinel not in text


def test_safe_reason_fixed_strings_only():
    assert sources.safe_reason(RuntimeError("timeout")) == "timeout"
    assert sources.safe_reason(RuntimeError("boom SENTINEL")) == "sync error"
    assert sources.safe_reason(ValueError("pw")) == "login failed"
    assert sources.safe_reason(TimeoutError("x")) == "timeout"
    assert sources.status_reason("HTTP 403 Forbidden") == "login failed"
    assert sources.status_reason("401 for url") == "login failed"
    assert sources.status_reason("Unauthorized") == "login failed"
    assert sources.status_reason("read timed out") == "timeout"
    assert sources.status_reason("whatever") == "sync error"


def test_failed_if_either_failed(work_on, set_up):
    sources.write_sources({"gdrive": "read"})
    _checkpoint_error("gdrive", "network down")
    sources.record_result("gdrive", True)
    assert _health()["gdrive"].state == "failed"

    _checkpoint_error("gdrive", None)
    sources.record_result("gdrive", False, "timeout")
    assert (_health()["gdrive"].state, _health()["gdrive"].detail) == (
        "failed",
        "timeout",
    )

    sources.record_result("gdrive", True)
    h = _health()["gdrive"]
    recorded = json.loads(sources.health_path().read_text())["gdrive"]["at"]
    assert h.state == "ok"
    assert h.checked_at == recorded
    assert recorded.endswith("+00:00")


def test_hand_edited_health_file_shows_fixed_reason(work_on, set_up):
    sources.write_sources({"gdrive": "read"})
    sources.health_path().write_text(
        json.dumps({"gdrive": {"ok": False, "reason": "SENTINEL-XYZ", "at": "t"}})
    )
    assert _health()["gdrive"].detail == "sync error"


@pytest.mark.parametrize(
    "damage",
    [
        "not json {",
        "[1, 2]",
        json.dumps({"gdrive": "broken"}),
        json.dumps({"gdrive": {"ok": True, "reason": "", "at": "yesterday"}}),
    ],
)
def test_damaged_health_file_fails_closed(work_on, set_up, damage):
    sources.write_sources({"gdrive": "read", "trello": "read"})
    sources.record_result("gdrive", False, "timeout")
    sources.health_path().write_text(damage)
    for h in sources.source_health():
        if h.mode != "off":
            assert (h.state, h.detail) == ("failed", "sync error")


def test_not_set_up(work_on, monkeypatch):
    monkeypatch.delenv("TRELLO_API_KEY", raising=False)
    monkeypatch.delenv("TRELLO_TOKEN", raising=False)
    sources.write_sources({"trello": "read"})
    h = _health()
    assert h["trello"].state == "not set up"
    assert h["trello"].detail == sources.status("trello", {"trello": "read"}).message
    assert (h["mail"].state, h["mail"].mode, h["mail"].detail) == ("off",) * 3
    assert [x.name for x in sources.source_health()] == list(sources.SOURCES)


def test_repos_from_sources_file(work_on, tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    sources.write_sources({"repos": [str(repo)]})
    seen = []

    class GitLog:
        spec = SimpleNamespace(name="git_log")

        def execute(self, **args):
            seen.append(args["repo_path"])
            return SimpleNamespace(success=True, content="commit")

    ws.run_status(SimpleNamespace(), tools=[GitLog()], summarize=lambda p: "SUMMARY")
    assert seen == [str(repo)]
    assert _health()["repos"].state == "ok"


# -- doctor --------------------------------------------------------------------


def test_doctor_fails_when_off_source_still_indexed(home, monkeypatch, tmp_path):  # noqa: F811
    sources.write_sources({"trello": "read"})
    sources.reconcile_config()
    store = KnowledgeStore(db_path=tmp_path / "knowledge.db")
    store.store("words", source="imap", doc_id="m1", title="T")
    store.close()
    result = _doctor(monkeypatch)
    assert result.exit_code == 1, result.output
    assert _line(result.output, "indexed off source") == "FAIL"
    assert "indexed off source: mail; run uv run jarvis work start" in result.output
    assert "words" not in result.output


def test_doctor_creates_no_index(home, monkeypatch, tmp_path):  # noqa: F811
    _doctor(monkeypatch)
    assert not (tmp_path / "knowledge.db").exists()
    assert not (tmp_path / "sync_state.db").exists()


def test_doctor_reads_index_without_changing_it(home, monkeypatch, tmp_path):  # noqa: F811
    sources.write_sources({"trello": "read"})
    sources.reconcile_config()
    store = KnowledgeStore(db_path=tmp_path / "knowledge.db")
    store.store("words", source="slack", doc_id="s1", title="T")
    store.close()
    db = tmp_path / "knowledge.db"
    before = (db.stat().st_mtime_ns, db.read_bytes())
    result = _doctor(monkeypatch)
    assert result.exit_code == 0, result.output
    # A WAL reader may add empty -wal/-shm files; the index itself is unchanged.
    assert (db.stat().st_mtime_ns, db.read_bytes()) == before
    assert "indexed off source" not in result.output


def test_doctor_unreadable_index_warns(home, monkeypatch, tmp_path):  # noqa: F811
    sources.write_sources({"trello": "read"})
    sources.reconcile_config()
    db = tmp_path / "knowledge.db"
    with closing(sqlite3.connect(db)) as conn:  # rollback journal: locks readers
        conn.execute("CREATE TABLE knowledge_chunks (source TEXT)")
        conn.commit()
    locker = sqlite3.connect(db)
    locker.execute("BEGIN EXCLUSIVE")
    try:
        result = _doctor(monkeypatch)
    finally:
        locker.rollback()
        locker.close()
    assert result.exit_code == 0, result.output
    assert _line(result.output, "indexed off source") == "WARN"
    assert "index could not be read" in result.output
    assert "Traceback" not in result.output

    db.write_bytes(b"not a database at all, just bytes" * 10)
    result = _doctor(monkeypatch)
    assert _line(result.output, "indexed off source") == "WARN"


def _token(scope=None):
    folder = get_config_dir() / "connectors"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / "gdrive.json"
    payload = {"access_token": "a", "refresh_token": "r"}
    if scope is not None:
        payload["scope"] = scope
    path.write_text(json.dumps(payload))
    os.chmod(path, 0o600)


def test_doctor_warns_on_broad_google_token(home, monkeypatch):  # noqa: F811
    g = "https://www.googleapis.com/auth/"
    _token(f"{g}drive.readonly {g}gmail.modify")
    result = _doctor(monkeypatch)
    assert result.exit_code == 0, result.output
    assert _line(result.output, "google sign-in") == "WARN"
    assert "reconnect Google (uv run jarvis work setup)" in result.output

    _token()
    assert _line(_doctor(monkeypatch).output, "google sign-in") == "WARN"

    _token(f"openid {g}userinfo.email {g}drive.readonly {g}calendar.readonly")
    result = _doctor(monkeypatch)
    assert _line(result.output, "google sign-in") == "PASS"

    path = get_config_dir() / "connectors" / "gdrive.json"
    path.write_text(json.dumps({"token": "legacy"}))  # older token shape, no scope
    assert _line(_doctor(monkeypatch).output, "google sign-in") == "WARN"


# -- route ---------------------------------------------------------------------


def test_route_lists_health(work_on, tmp_path, monkeypatch):
    sources.write_sources({"trello": "read"})
    client = _client(tmp_path, monkeypatch, **_auth())
    r = client.get("/v1/work/sources")
    assert r.status_code == 200
    body = r.json()["sources"]
    assert [s["name"] for s in body] == list(sources.SOURCES)
    assert set(body[0]) == {"name", "mode", "state", "detail", "checked_at"}
    assert _client(tmp_path, monkeypatch).get("/v1/work/sources").status_code == 401


def test_route_work_off(work_off, tmp_path, monkeypatch):
    # The work router is mounted only in work mode, so the app is upstream's.
    r = _client(tmp_path, monkeypatch, **_auth()).get("/v1/work/sources")
    assert r.status_code == 404
    assert routes.work_sources() == {"sources": []}  # setting turned off later


def test_route_invalid_file_is_clean_500(work_on, tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch, **_auth())
    sources.sources_path().write_text("not toml [")
    r = client.get("/v1/work/sources")
    assert r.status_code == 500
    assert r.json() == {
        "detail": "work-sources.toml is not valid. Run: uv run jarvis work setup"
    }
    assert "Traceback" not in r.text


# -- file ----------------------------------------------------------------------


def test_health_file_owner_only(work_on):
    sources.record_result("mail", False, "password SENTINEL-PW")
    path = sources.health_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "SENTINEL" not in path.read_text()
