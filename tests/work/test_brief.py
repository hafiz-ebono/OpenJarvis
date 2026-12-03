"""Work brief core: sources in use only, owner-only state, one run, no tools."""

from __future__ import annotations

import json
import stat
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

from openjarvis.recipes import work_status as ws
from openjarvis.work import brief, sources
from openjarvis.work.policy import WorkModeError

CFG = SimpleNamespace()
ALL_ON = {
    "mail": "read",
    "trello": "read",
    "gdrive": "read",
    "claude_sessions": "read",
}


@pytest.fixture
def on(work_on, tmp_path, monkeypatch):
    """Work mode on, every source on, no real tools."""
    sources.write_sources({**ALL_ON, "repos": [str(tmp_path)]})
    monkeypatch.setattr(ws, "status_tools", lambda config: [])
    return work_on


def _cols(**over):
    col = {s: (lambda since, t, s=s: f"data-{s}") for s in ws.SOURCES}
    col.update(over)
    return col


def _raise(exc):
    def collect(since, tools):
        raise exc

    return collect


def _run(col=None, trigger="click", summarize=None):
    prompts = []
    b = brief.run_brief(
        CFG,
        trigger=trigger,
        collectors=col or _cols(),
        summarize=summarize or (lambda p: prompts.append(p) or "SUMMARY"),
    )
    return b, prompts


def test_run_status_terminal_output_unchanged(on):
    sources.write_sources({"mail": "read", "trello": "read", "claude_sessions": "read"})
    prompts = []
    col = _cols(mail=_raise(RuntimeError("login failed")))
    out = ws.run_status(
        CFG, collectors=col, tools=[], summarize=lambda p: prompts.append(p) or "S"
    )
    assert out == "S\nmail unavailable: RuntimeError: login failed"
    prompt = prompts[0]
    assert "covering: mail, Trello, Drive, git, Claude sessions." in prompt
    assert prompt.count("off (not used)") == 2  # Drive and git
    assert "mail unavailable: RuntimeError: login failed" in prompt


def test_off_source_absent_from_brief(on):
    sources.write_sources({**ALL_ON, "gdrive": "off", "repos": ["/x"]})
    called = []
    b, prompts = _run(_cols(Drive=lambda since, t: called.append(1) or "x"))
    assert called == []
    assert "Drive" not in b.answered and "Drive" not in b.failed
    assert "Drive" not in prompts[0]
    assert "off (not used)" not in prompts[0]
    assert b.off == ["Drive"]


def test_failed_source_listed_others_answer(on):
    calls = []
    b, _ = _run(
        _cols(mail=_raise(RuntimeError("login failed"))),
        summarize=lambda p: calls.append(p) or "SUMMARY",
    )
    assert b.failed == ["mail unavailable: RuntimeError: login failed"]
    assert b.answered == ["Trello", "Drive", "git", "Claude sessions"]
    assert len(calls) == 1
    assert (b.text, b.error, b.trigger) == ("SUMMARY", "", "click")


def test_collect_reraises_work_mode_error(on):
    with pytest.raises(WorkModeError):
        ws.collect_material(CFG, collectors=_cols(git=_raise(WorkModeError("no"))))
    with pytest.raises(WorkModeError):
        _run(_cols(git=_raise(WorkModeError("no"))))


def test_model_failure_is_plain_and_secret_free(on, caplog):
    def boom(prompt):
        raise RuntimeError("sk-ant-FAKE-brief-1")

    b, _ = _run(summarize=boom)
    assert b.error == "The model did not answer (RuntimeError). Try again later."
    assert b.text == ""
    assert "sk-ant-FAKE-brief-1" not in brief.brief_path().read_text()
    assert "sk-ant-FAKE-brief-1" not in caplog.text
    assert brief.load_state()["last"]["error"] == b.error

    def refused(prompt):
        raise WorkModeError("Claude key missing")

    b, _ = _run(summarize=refused)
    assert b.error == "Claude key missing"


def test_brief_model_call_has_no_tools(on, monkeypatch):
    calls = []

    class FakeJarvis:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def ask(self, prompt, **kwargs):
            calls.append(kwargs)
            return "SUMMARY"

    monkeypatch.setattr("openjarvis.sdk.Jarvis", FakeJarvis)
    b = brief.run_brief(CFG, trigger="click", collectors=_cols())
    assert b.text == "SUMMARY"
    assert len(calls) == 1
    assert calls[0]["tools"] == []
    assert calls[0]["context"] is False
    assert "agent" not in calls[0]


def _model_config(work_on, engine="cloud"):
    work_on.write_text(
        "[work]\nenabled = true\n"
        f'[engine]\ndefault = "{engine}"\n'
        '[intelligence]\ndefault_model = "claude-sonnet-5-5"\n'
        "[telemetry]\nenabled = false\n"
    )


def test_brief_model_is_claude_or_local_only(on, add_engine):
    """The default summarizer goes through work mode's engine pinning."""
    _model_config(on)
    add_engine("cloud", cloud=True, healthy=False)
    created = add_engine("nim", cloud=True)
    b = brief.run_brief(CFG, trigger="click", collectors=_cols())
    assert "Claude is unavailable" in b.error
    assert b.text == ""
    assert "nim" not in created  # no other provider stands in


def test_brief_model_uses_claude(on, add_engine):
    _model_config(on)
    created = add_engine("cloud", cloud=True)
    add_engine("nim", cloud=True)
    assert brief.run_brief(CFG, trigger="click", collectors=_cols()).text == "ok"
    assert created == ["cloud"]


def _at(day, hhmm):
    return datetime.fromisoformat(f"2026-12-{day:02d}T{hhmm}")


@pytest.mark.parametrize(
    ("now", "daily_at", "last_day", "due"),
    [
        (_at(3, "09:00"), None, None, False),
        (_at(3, "07:59"), "08:00", None, False),
        (_at(3, "08:00"), "08:00", None, True),
        (_at(3, "10:00"), "08:00", "2026-12-02", True),
        (_at(3, "10:00"), "08:00", "2026-12-03", False),
        (_at(3, "10:00"), "08:00", "2026-12-04", False),  # date moved back
    ],
)
def test_brief_due_rules(now, daily_at, last_day, due):
    assert brief.brief_due(now, daily_at, last_day) is due


def test_parse_daily_at():
    assert brief.parse_daily_at("08:00") == "08:00"
    assert brief.parse_daily_at("23:59") == "23:59"
    assert brief.parse_daily_at(None) is None
    for bad in ("8:00", "24:00", "08:60", ""):
        with pytest.raises(ValueError):
            brief.parse_daily_at(bad)


def test_state_file_owner_only_and_tolerant(on):
    brief.update_state(daily_at="08:00")
    path = brief.brief_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert brief.load_state()["daily_at"] == "08:00"

    path.write_text("not json {")
    assert brief.load_state() == {
        "daily_at": None,
        "last_scheduled_day": None,
        "last": None,
    }
    path.write_text(json.dumps({"daily_at": "25:00", "last": {"text": 3}}))
    state = brief.load_state()
    assert state["daily_at"] is None and state["last"] is None
    with pytest.raises(ValueError):
        brief.update_state(daily_at="25:00")


def test_run_brief_is_one_at_a_time(on, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    stored = []
    real_update = brief.update_state
    monkeypatch.setattr(
        brief,
        "update_state",
        lambda **c: stored.append(c) or real_update(**c),
    )

    def slow(prompt):
        entered.set()
        release.wait(10)
        return "FIRST"

    result = {}
    t = threading.Thread(
        target=lambda: result.update(b=_run(summarize=slow, trigger="schedule")[0])
    )
    t.start()
    assert entered.wait(10)
    assert brief.brief_view()["running"] is True
    with pytest.raises(brief.BriefBusy):
        _run()
    release.set()
    t.join(10)
    assert result["b"].text == "FIRST"
    assert len(stored) == 1
    assert brief.load_state()["last"]["text"] == "FIRST"
    assert brief.brief_view()["running"] is False


def test_schedule_change_during_run_survives(on):
    entered, release = threading.Event(), threading.Event()

    def slow(prompt):
        entered.set()
        release.wait(10)
        return "DONE"

    t = threading.Thread(target=lambda: _run(summarize=slow))
    t.start()
    assert entered.wait(10)
    brief.update_state(daily_at="07:30")
    release.set()
    t.join(10)
    state = brief.load_state()
    assert state["daily_at"] == "07:30"
    assert state["last"]["text"] == "DONE"


def test_brief_logs_activity(on, monkeypatch):
    logged = []
    monkeypatch.setattr(brief, "log", lambda *a: logged.append(a))
    _run(_cols(mail=_raise(RuntimeError("login failed"))), trigger="click")
    _run(trigger="schedule")
    assert logged == [
        ("user", "brief", "Brief ran: 4 sources answered, 1 failed"),
        ("system", "brief", "Brief ran: 5 sources answered, 0 failed"),
    ]


def test_brief_round_trips(on):
    b, _ = _run()
    assert brief.Brief.from_dict(b.to_dict()) == b


def test_all_off_makes_no_model_call(on, monkeypatch):
    sources.write_sources({})
    logged, calls = [], []
    monkeypatch.setattr(brief, "log", lambda *a: logged.append(a))
    b, _ = _run(summarize=lambda p: calls.append(p) or "X")
    assert calls == []
    assert (b.text, b.error) == ("", brief.NO_SOURCES)
    assert b.answered == [] and b.failed == []
    assert b.off == list(ws.SOURCES)
    assert brief.load_state()["last"]["error"] == brief.NO_SOURCES
    assert logged == [("user", "brief", "Brief ran: 0 sources answered, 0 failed")]


def test_brief_state_refuses_symlink(on, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"daily_at": "08:00"}))
    brief.brief_path().symlink_to(target)
    with pytest.raises(WorkModeError, match="symbolic link"):
        brief.load_state()
    with pytest.raises(WorkModeError, match="symbolic link"):
        brief.update_state(daily_at="09:00")
    with pytest.raises(WorkModeError, match="symbolic link"):
        _run()
    assert brief.brief_path().is_symlink()
    assert json.loads(target.read_text()) == {"daily_at": "08:00"}
