import os
import subprocess
import threading

import pytest

from openjarvis.core.registry import EngineRegistry
from openjarvis.engine._base import InferenceEngine


def _config(tmp_path, monkeypatch, text):
    path = tmp_path / "config.toml"
    path.write_text(text)
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    monkeypatch.setenv("OPENJARVIS_CONFIG", str(path))
    return path


_SEND_ATTEMPTS: list[str] = []


class _NoRealSend(subprocess.Popen):
    def __init__(self, args, *a, **kw):
        argv = [args] if isinstance(args, (str, bytes, os.PathLike)) else args
        if argv and os.path.basename(os.fsdecode(argv[0])).startswith("osascript"):
            _SEND_ATTEMPTS.append(os.fsdecode(argv[0]))
            raise AssertionError(f"test tried to launch {argv[0]!r} (a real send)")
        super().__init__(args, *a, **kw)


@pytest.fixture(autouse=True)
def no_real_sends(monkeypatch):
    """Safety net: no test here may reach a real message send.

    Upstream send code catches broad exceptions, so attempts are also
    recorded and fail the test at teardown.
    """
    import openjarvis.channels.imessage_daemon as imessage

    def refuse(*args, **kwargs):
        _SEND_ATTEMPTS.append("send_imessage")
        raise AssertionError("test tried a real iMessage send")

    _SEND_ATTEMPTS.clear()
    monkeypatch.setattr(subprocess, "Popen", _NoRealSend)
    monkeypatch.setattr(imessage, "send_imessage", refuse)
    yield
    assert _SEND_ATTEMPTS == [], f"real send attempted: {_SEND_ATTEMPTS}"


@pytest.fixture(autouse=True)
def restore_environ():
    """Work commands load the env file into os.environ (load_work_env); a
    monkeypatch.delenv(..., raising=False) on an absent name records no undo,
    so restore the whole environment after each test."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture(autouse=True)
def no_leftover_runner_timers():
    """A runner timer from one test must not run against the next test's DB."""
    yield
    for t in threading.enumerate():
        if isinstance(t, threading.Timer):
            t.cancel()
            t.join(10)


@pytest.fixture
def work_on(tmp_path, monkeypatch):
    return _config(tmp_path, monkeypatch, "[work]\nenabled = true\n")


@pytest.fixture
def work_off(tmp_path, monkeypatch):
    return _config(tmp_path, monkeypatch, "")


@pytest.fixture
def add_engine():
    """Register a fake engine; returns the list of keys that were instantiated."""
    created: list[str] = []

    def add(key, *, healthy=True, cloud=False, host=None, serves=None, models=()):
        def __init__(self, **_kwargs):
            created.append(key)
            if host is not None:
                self._host = host

        async def stream(self, messages, *, model, **kwargs):
            yield "ok"

        EngineRegistry.register_value(
            key,
            type(
                f"Fake_{key}",
                (InferenceEngine,),
                {
                    "engine_id": key,
                    "is_cloud": cloud,
                    "__init__": __init__,
                    "health": lambda self: healthy,
                    "can_serve": lambda self, m: serves(m) if serves else True,
                    "list_models": lambda self: list(models),
                    "generate": lambda self, messages, *, model, **kw: {
                        "content": "ok",
                        "usage": {},
                    },
                    "stream": stream,
                },
            ),
        )
        return created

    return add


@pytest.fixture(autouse=True)
def _no_brief_clock(monkeypatch):
    """Tests never start the real daily brief clock (clock tests tick directly)."""
    monkeypatch.setattr(
        "openjarvis.work.brief.start_clock", lambda *a, **k: None, raising=False
    )
