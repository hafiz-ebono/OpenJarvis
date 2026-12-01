import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.core.registry import EngineRegistry
from openjarvis.engine._discovery import discover_engines, get_engine
from openjarvis.engine.ollama import OllamaEngine
from openjarvis.work.policy import WorkModeError

MODEL = "claude-sonnet-5-5"


def _cfg(default="cloud"):
    cfg = JarvisConfig()
    cfg.engine.default = default
    cfg.intelligence.default_model = MODEL
    return cfg


def test_no_substitute_when_claude_is_down(work_on, add_engine):
    add_engine("cloud", cloud=True, healthy=False)
    add_engine("nim", cloud=True)
    add_engine("ollama", host="http://localhost:11434")
    with pytest.raises(WorkModeError, match="Claude is unavailable"):
        get_engine(_cfg(), None, model=MODEL)


def test_other_provider_key_does_not_stand_in(work_on, add_engine):
    add_engine("cloud", cloud=True, serves=lambda m: m.startswith("gpt-"))
    with pytest.raises(WorkModeError):
        get_engine(_cfg(), None)  # no model given: default_model is checked


def test_claude_selected(work_on, add_engine):
    add_engine("cloud", cloud=True)
    assert get_engine(_cfg(), None, model=MODEL)[0] == "cloud"


def test_explicit_local_engine_allowed(work_on, add_engine):
    add_engine("ollama", host="http://127.0.0.1:11434")
    assert get_engine(_cfg(), "ollama")[0] == "ollama"


@pytest.mark.parametrize("kwargs", [{"host": "http://10.0.0.5:11434"}, {"cloud": True}])
def test_remote_engine_refused_even_when_named(work_on, add_engine, kwargs):
    add_engine("ollama", **kwargs)
    with pytest.raises(WorkModeError, match="not local"):
        get_engine(_cfg(), "ollama")


def test_discovery_keeps_claude_and_local_only(work_on, add_engine):
    add_engine("cloud", cloud=True)
    add_engine("ollama", host="http://localhost:11434")
    add_engine("vllm", host="http://gpu.example.invalid:8000")
    created = add_engine("nim", cloud=True)
    assert [k for k, _ in discover_engines(_cfg())] == ["cloud", "ollama"]
    assert "nim" not in created  # not even probed


def test_remote_ollama_host_is_named_in_the_error(work_on):
    EngineRegistry.register_value("ollama", OllamaEngine)
    cfg = _cfg("ollama")
    cfg.engine.ollama.host = "http://10.0.0.5:11434"
    with pytest.raises(WorkModeError, match="'10.0.0.5' is not on this machine"):
        get_engine(cfg, "ollama")


def test_work_off_still_falls_back(work_off, add_engine):
    add_engine("cloud", cloud=True, healthy=False)
    add_engine("nim", cloud=True)
    assert get_engine(_cfg(), None)[0] == "nim"


def test_refused_cloud_model_is_not_blamed_on_the_key(work_on, add_engine):
    add_engine("cloud", cloud=True, serves=lambda m: m.startswith("claude-"))
    with pytest.raises(WorkModeError, match="only Claude models.*refused 'gpt-4o'"):
        get_engine(_cfg(), "cloud", model="gpt-4o")


def test_no_model_set_keeps_the_claude_unavailable_message(work_on, add_engine):
    add_engine("cloud", cloud=True, healthy=False)
    cfg = _cfg()
    cfg.intelligence.default_model = ""
    with pytest.raises(WorkModeError, match="Claude is unavailable"):
        get_engine(cfg, "cloud")
