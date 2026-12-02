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
