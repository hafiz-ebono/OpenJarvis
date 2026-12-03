"""Work mode: /v1/models keeps the configured Claude model listed first."""

import asyncio
from types import SimpleNamespace

import pytest

from openjarvis.core.config import JarvisConfig
from openjarvis.core.registry import EngineRegistry
from openjarvis.engine.multi import MultiEngine
from openjarvis.server import cloud_router, routes

MODEL = "claude-sonnet-5-5"


@pytest.fixture
def engines(add_engine):
    def build(**listed):
        for key, models in listed.items():
            add_engine(key, cloud=key == "cloud", models=models)
        return MultiEngine([(key, EngineRegistry.get(key)()) for key in listed])

    return build


def _listed(engine, *, active="", default="", server=""):
    config = JarvisConfig()
    config.intelligence.default_model = default
    config.server.model = server
    state = SimpleNamespace(engine=engine, model=active, config=config)
    request = SimpleNamespace(app=SimpleNamespace(state=state))
    return [m.id for m in asyncio.run(routes.list_models(request)).data]


@pytest.mark.parametrize("where", ["default", "server"])
def test_claude_only_server_lists_claude(work_on, engines, monkeypatch, where):
    async def forbidden():
        raise AssertionError("fell back to Ollama")

    monkeypatch.setattr(cloud_router, "list_local_models", forbidden)
    engine = engines(cloud=[MODEL, "claude-haiku-4-5"])
    assert _listed(engine, active=MODEL, **{where: MODEL}) == [MODEL]


def test_claude_is_listed_before_local_models(work_on, engines):
    engine = engines(ollama=["qwen3.5:9b"], cloud=[MODEL])
    listed = _listed(engine, active="qwen3.5:9b", default=MODEL)
    assert listed == [MODEL, "qwen3.5:9b"]


def test_unservable_claude_is_not_listed(work_on, engines):
    engine = engines(ollama=["qwen3.5:9b"])
    assert _listed(engine, default=MODEL) == ["qwen3.5:9b"]


def test_local_server_model_is_not_overridden(work_on, engines):
    engine = engines(ollama=["qwen3.5:9b"], cloud=[MODEL])
    listed = _listed(engine, default=MODEL, server="qwen3.5:9b")
    assert listed == ["qwen3.5:9b"]


def test_model_list_unchanged_when_off(work_off, engines):
    engine = engines(ollama=["qwen3.5:9b"], cloud=[MODEL])
    assert _listed(engine, default=MODEL) == ["qwen3.5:9b"]


def test_refused_ollama_host_gives_an_empty_list(work_on, engines, monkeypatch):
    monkeypatch.setenv("OLLAMA_HOST", "http://192.0.2.1:11434")
    monkeypatch.setattr(cloud_router.httpx, "AsyncClient", None)  # never reached
    assert _listed(engines(cloud=[])) == []
