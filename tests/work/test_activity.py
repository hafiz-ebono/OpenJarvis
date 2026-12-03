import logging
import os

from openjarvis.work import activity


def test_activity_db_owner_only_and_newest_first(work_on):
    activity.log("user", "task", "first")
    activity.log("assistant", "task", "second")
    assert os.stat(activity.db_path()).st_mode & 0o777 == 0o600
    rows = activity.recent()
    assert [r["text"] for r in rows] == ["second", "first"]
    assert set(rows[0]) == {"id", "at", "who", "kind", "text"}
    assert rows[0]["who"] == "assistant" and rows[0]["kind"] == "task"


def test_activity_db_symlink_refused(work_on, tmp_path, caplog):
    target = tmp_path / "elsewhere"
    target.write_text("")
    activity.db_path().parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, activity.db_path())
    with caplog.at_level(logging.WARNING, logger="openjarvis.work.activity"):
        activity.log("user", "task", "x")
    assert "activity" in caplog.text.lower()
    assert target.read_text() == ""


def test_activity_text_is_truncated(work_on):
    activity.log("system", "outcome", "a" * 50_000)
    assert activity.recent(1)[0]["text"] == "a" * activity.MAX_TEXT == "a" * 300


def test_activity_failure_never_raises(work_on, tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(activity, "db_path", lambda: tmp_path)
    with caplog.at_level(logging.WARNING, logger="openjarvis.work.activity"):
        activity.log("user", "task", "x")
    assert caplog.records


def test_activity_off_writes_nothing(work_off):
    activity.log("user", "task", "x")
    assert not activity.db_path().exists()
