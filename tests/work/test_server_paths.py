import asyncio
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from openjarvis.cli import cli
from openjarvis.cli.serve import _resolve_server_model
from openjarvis.core.config import JarvisConfig
from openjarvis.core.registry import AgentRegistry, EngineRegistry
from openjarvis.engine.multi import MultiEngine
from openjarvis.server import cloud_router, routes
from openjarvis.server.agent_manager_routes import _make_lightweight_system
from openjarvis.server.models import ChatCompletionRequest
from openjarvis.work import policy, sources
from openjarvis.work.policy import WorkModeError

MODEL = "claude-sonnet-5-5"


def test_serve_needs_an_api_key(work_on, monkeypatch):
    monkeypatch.delenv("OPENJARVIS_API_KEY", raising=False)
    result = CliRunner().invoke(cli, ["serve"])
    assert result.exit_code != 0
    assert "OPENJARVIS_API_KEY" in result.output


def test_server_model_is_never_replaced(work_on, add_engine):
    add_engine("cloud", cloud=True, models=["gpt-4o"])
    cfg = JarvisConfig()
    cfg.intelligence.default_model = MODEL
    cfg.intelligence.fallback_model = "gpt-4o"
    chosen = _resolve_server_model(
        None,
        config=cfg,
        engine_name="cloud",
        engine=EngineRegistry.get("cloud")(),
        all_models={},
    )
    assert chosen == MODEL


@pytest.mark.parametrize("model", ["openrouter/auto", "gpt-4o", MODEL])
def test_no_direct_cloud_route(work_on, model):
    assert routes._uses_direct_cloud_router(MagicMock(), model) is False


def test_streaming_claude_is_not_sent_to_ollama(work_on, add_engine, monkeypatch):
    add_engine("cloud", cloud=True, models=[MODEL])
    engine = MultiEngine([("cloud", EngineRegistry.get("cloud")())])

    def forbidden(*args, **kwargs):
        raise AssertionError("sent to Ollama")

    monkeypatch.setattr(cloud_router, "stream_local", forbidden)
    request = ChatCompletionRequest(
        model=MODEL, messages=[{"role": "user", "content": "hi"}], stream=True
    )

    async def run():
        response = await routes._handle_stream(engine, MODEL, request)
        return "".join([str(chunk) async for chunk in response.body_iterator])

    body = asyncio.run(run())
    assert '"ok"' in body
    assert "sent to Ollama" not in body


def test_agent_tick_does_not_fall_back(work_on):
    cfg = JarvisConfig()
    cfg.engine.default = "cloud"
    with pytest.raises(WorkModeError):
        _make_lightweight_system(object(), MODEL, cfg)


@pytest.mark.parametrize(
    "target",
    [
        "openjarvis.agents.hybrid._base:LocalCloudAgent",
        "openjarvis.agents.openhands:OpenHandsAgent",
        "openjarvis.agents.opencode:OpenCodeAgent",
    ],
)
def test_agents_with_own_provider_clients_are_refused(work_on, target):
    import importlib

    module, name = target.split(":")
    agent_cls = getattr(importlib.import_module(module), name)
    with pytest.raises(WorkModeError, match="not available yet"):
        agent_cls.__init__(MagicMock(), None, MODEL)


@pytest.mark.parametrize(
    "target",
    [
        "openjarvis.tools.image_tool:ImageGenerateTool",
        "openjarvis.tools.audio_tool:AudioTranscribeTool",
    ],
)
def test_tools_with_own_provider_clients_are_refused(work_on, target):
    import importlib

    module, name = target.split(":")
    tool_cls = getattr(importlib.import_module(module), name)
    audio = work_on.parent / "x.wav"
    audio.write_bytes(b"0")
    with pytest.raises(WorkModeError, match="not available yet"):
        tool_cls().execute(prompt="x", file_path=str(audio))


def test_server_key_from_work_env_file(work_on, monkeypatch):
    monkeypatch.setenv("OPENJARVIS_API_KEY", "")  # restored after the test
    monkeypatch.delenv("OPENJARVIS_API_KEY")
    env = work_on.parent / "env"
    env.write_text("OPENJARVIS_API_KEY=placeholder\n")
    env.chmod(0o600)
    sources.reconcile_config()  # tools match the (missing: all off) sources
    policy.prepare_server(JarvisConfig())


def test_server_key_from_config_file(work_on, monkeypatch):
    monkeypatch.delenv("OPENJARVIS_API_KEY", raising=False)
    work_on.write_text(
        '[work]\nenabled = true\n[server.auth]\napi_key = "placeholder"\n'
    )
    sources.reconcile_config()
    policy.prepare_server(JarvisConfig())


def test_server_key_not_needed_when_off(work_off, monkeypatch):
    monkeypatch.delenv("OPENJARVIS_API_KEY", raising=False)
    policy.prepare_server(JarvisConfig())


@pytest.mark.parametrize("command", ["serve", "chat"])
def test_refused_agent_is_not_replaced_by_the_bare_engine(
    work_on, add_engine, monkeypatch, command
):
    from openjarvis.agents.openhands import OpenHandsAgent

    monkeypatch.setenv("OPENJARVIS_API_KEY", "placeholder")
    work_on.write_text(
        "[work]\nenabled = true\n"
        f'[intelligence]\ndefault_model = "{MODEL}"\n'
        "[telemetry]\nenabled = false\n"
        "[agent_manager]\nenabled = false\n"
    )
    sources.reconcile_config()
    add_engine("cloud", cloud=True, models=[MODEL])
    if not AgentRegistry.contains("openhands"):
        AgentRegistry.register_value("openhands", OpenHandsAgent)
    monkeypatch.setattr("openjarvis.server.daemon.run_server", lambda *a, **k: None)
    result = CliRunner().invoke(
        cli, [command, "-e", "cloud", "-m", MODEL, "-a", "openhands"], input="/quit\n"
    )
    assert result.exit_code != 0
    assert "not available yet" in result.output


def _chat_client(engine):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(routes.router)
    app.state.engine = engine
    app.state.config = None
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("extra", [{}, {"tools": [{"type": "function"}]}])
def test_refused_model_is_a_clean_400(work_on, extra):
    engine = MagicMock()  # like CloudEngine, refuses before any request
    engine.generate.side_effect = lambda *a, **k: policy.require_cloud_model("gpt-4o")
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
    resp = _chat_client(engine).post("/v1/chat/completions", json=body | extra)
    assert resp.status_code == 400
    assert "refused 'gpt-4o'" in resp.json()["error"]["message"]


def test_refused_model_in_the_agent_path_is_a_clean_400(work_on):
    client = _chat_client(MagicMock())

    def refuse(*args, **kwargs):
        policy.require_cloud_model("gpt-4o")

    client.app.state.agent = MagicMock()
    client.app.state.agent.run.side_effect = refuse
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "hi"}]}
    resp = client.post("/v1/chat/completions", json=body)
    assert resp.status_code == 400
    assert "refused 'gpt-4o'" in resp.json()["error"]["message"]
