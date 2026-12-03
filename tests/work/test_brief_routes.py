"""Brief routes, the brief key on /v1/work/state, and the daily clock."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openjarvis.recipes import work_status as ws
from openjarvis.server.api_routes import include_all_routes
from openjarvis.server.auth_middleware import AuthMiddleware
from openjarvis.work import brief, sources
from openjarvis.work.policy import WorkModeError

KEY = "test-access-key"
ALL_ON = {"mail": "read", "trello": "read", "gdrive": "read", "claude_sessions": "read"}
_real_run_brief = brief.run_brief


def _cols(called=None):
    def make(s):
        def collect(since, tools):
            if called is not None:
                called.append(s)
            return f"data-{s}"

        return collect

    return {s: make(s) for s in ws.SOURCES}


@pytest.fixture
def fakes(work_on, tmp_path, monkeypatch):
    """Work mode on, every source on; run_brief uses fake collectors and model."""
    sources.write_sources({**ALL_ON, "repos": [str(tmp_path)]})
    monkeypatch.setattr(ws, "status_tools", lambda config: [])
    called: list[str] = []

    def run(config, *, trigger, **kw):
        return _real_run_brief(
            config, trigger=trigger, collectors=_cols(called), summarize=lambda p: "S"
        )

    monkeypatch.setattr(brief, "run_brief", run)
    return called


def _app(monkeypatch):
    monkeypatch.setenv("OPENJARVIS_API_KEY", KEY)
    app = FastAPI()
    app.state.agent_manager = None
    include_all_routes(app)
    app.add_middleware(AuthMiddleware, api_key=KEY)
    return app


def _client(monkeypatch, *, key=True):
    headers = {"Authorization": f"Bearer {KEY}"} if key else {}
    return TestClient(_app(monkeypatch), headers=headers)


def _brief_state(client):
    r = client.get("/v1/work/state")
    assert r.status_code == 200
    return r.json()["brief"]


def test_click_runs_and_state_shows_last(fakes, monkeypatch):
    client = _client(monkeypatch)
    r = client.post("/v1/work/brief")
    assert r.status_code == 200
    body = r.json()
    assert body["answered"] == list(ws.SOURCES)
    assert body["trigger"] == "click"
    state = _brief_state(client)
    assert state["last"]["text"] == body["text"] == "S"
    assert state["running"] is False
    assert state["daily_at"] is None


def test_second_run_while_running_is_409(fakes, monkeypatch):
    client = _client(monkeypatch)
    brief.update_state(daily_at="08:00")
    before = brief.brief_path().read_bytes()
    with brief._run_lock:
        r = client.post("/v1/work/brief")
        assert _brief_state(client)["running"] is True
    assert r.status_code == 409
    assert r.json() == {"detail": "A brief is already running"}
    assert brief.brief_path().read_bytes() == before
    assert fakes == []


def test_schedule_set_and_cleared(fakes, monkeypatch):
    client = _client(monkeypatch)
    r = client.put("/v1/work/brief/schedule", json={"daily_at": "07:30"})
    assert (r.status_code, r.json()) == (200, {"daily_at": "07:30"})
    assert _brief_state(client)["daily_at"] == "07:30"
    r = client.put("/v1/work/brief/schedule", json={"daily_at": None})
    assert (r.status_code, r.json()) == (200, {"daily_at": None})
    assert _brief_state(client)["daily_at"] is None
    assert (
        client.put("/v1/work/brief/schedule", json={"daily_at": "7:30"}).status_code
        == 422
    )
    assert _brief_state(client)["daily_at"] is None


def test_routes_need_the_access_key(fakes, monkeypatch):
    client = _client(monkeypatch, key=False)
    assert client.post("/v1/work/brief").status_code == 401
    r = client.put("/v1/work/brief/schedule", json={"daily_at": "07:30"})
    assert r.status_code == 401
    assert fakes == []
    assert brief.load_state()["daily_at"] is None


def test_work_off_has_no_brief_routes(work_off, monkeypatch):
    client = _client(monkeypatch)
    assert client.post("/v1/work/brief").status_code == 404
    r = client.put("/v1/work/brief/schedule", json={"daily_at": "07:30"})
    assert r.status_code == 404
    assert not brief.brief_path().exists()


def test_refusal_is_400(fakes, monkeypatch):
    def refuse(config=None):
        raise WorkModeError("x")

    client = _client(monkeypatch)  # built while work mode reads as on
    monkeypatch.setattr(ws, "work_mode", refuse)
    r = client.post("/v1/work/brief")
    assert r.status_code == 400
    assert r.json()["error"]["message"] == "x"


def test_clock_starts_on_startup_only(fakes, monkeypatch):
    calls = []
    monkeypatch.setattr(brief, "start_clock", lambda: calls.append(1))
    app = _app(monkeypatch)
    assert calls == []
    with TestClient(app):
        assert calls == [1]
    assert calls == [1]


def _at(day, hhmm):
    return datetime.fromisoformat(f"2026-12-{day:02d}T{hhmm}")


def test_clock_runs_once_per_day_across_restart(fakes):
    brief.update_state(daily_at="08:00")
    assert brief.clock_tick(_at(3, "07:59")) is False
    assert brief.clock_tick(_at(3, "08:05")) is True
    assert brief.load_state()["last"]["trigger"] == "schedule"
    assert brief.clock_tick(_at(3, "08:06")) is False
    stored = json.loads(brief.brief_path().read_text())
    assert stored["last_scheduled_day"] == "2026-12-03"
    # A restart reloads from disk; nothing in memory decides "already ran".
    assert brief.clock_tick(_at(3, "09:00")) is False
    assert brief.clock_tick(_at(4, "08:01")) is True
    assert brief.load_state()["last_scheduled_day"] == "2026-12-04"


def test_clock_skips_when_busy_and_retries(fakes):
    brief.update_state(daily_at="08:00")
    with brief._run_lock:
        assert brief.clock_tick(_at(3, "08:05")) is False
    assert brief.load_state()["last_scheduled_day"] is None
    assert brief.clock_tick(_at(3, "08:06")) is True
    assert brief.load_state()["last_scheduled_day"] == "2026-12-03"


def test_clock_survives_unexpected_error(fakes, monkeypatch):
    brief.update_state(daily_at="08:00")
    working = brief.run_brief
    calls = []

    def boom_once(config, *, trigger, **kw):
        calls.append(trigger)
        if len(calls) == 1:
            raise OSError("sk-ant-FAKE-2")
        return working(config, trigger=trigger)

    monkeypatch.setattr(brief, "run_brief", boom_once)
    assert brief.clock_tick(_at(3, "08:05")) is False
    state = brief.load_state()
    assert "OSError" in state["last"]["error"]
    assert state["last"]["trigger"] == "schedule"
    assert state["last_scheduled_day"] == "2026-12-03"
    assert "sk-ant-FAKE-2" not in brief.brief_path().read_text()
    assert brief.clock_tick(_at(3, "08:06")) is False  # no retry the same day
    assert calls == ["schedule"]
    assert brief.clock_tick(_at(4, "08:01")) is True
    assert brief.load_state()["last"]["error"] == ""


def test_clock_records_work_mode_error(fakes, monkeypatch):
    brief.update_state(daily_at="08:00")

    def refuse(config=None):
        raise WorkModeError("bad setting")

    monkeypatch.setattr(brief, "work_mode", refuse)
    assert brief.clock_tick(_at(3, "08:05")) is False
    state = brief.load_state()
    assert state["last"]["error"] == "bad setting"
    assert state["last_scheduled_day"] is None  # skipped, not marked
    assert fakes == []


def test_clock_does_nothing_with_work_mode_off(work_off, monkeypatch):
    called = []
    monkeypatch.setattr(brief, "run_brief", lambda *a, **k: called.append(1))
    assert brief.clock_tick(_at(3, "08:05")) is False
    assert called == []
    assert not brief.brief_path().exists()


def test_status_tools_are_read_only(monkeypatch):
    class Fake:
        def __init__(self, name):
            self.spec = SimpleNamespace(name=name)

    names = ["get_card", "propose_move_card", "save_mail_draft", "git_commit"]
    monkeypatch.setattr(
        ws, "build_work_tools", lambda cfg, interactive: [Fake(n) for n in names]
    )
    got = [t.spec.name for t in ws.status_tools(SimpleNamespace())]
    assert got
    assert all(n in ws._ALLOWED for n in got)
