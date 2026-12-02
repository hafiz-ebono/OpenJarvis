"""Work mode: "local" means content stays on this machine."""

import asyncio
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openjarvis.analytics.client import AnalyticsClient
from openjarvis.analytics.identity import is_analytics_enabled
from openjarvis.core.config import AnalyticsConfig, JarvisConfig, load_config
from openjarvis.core.registry import TTSRegistry
from openjarvis.core.types import Message, Role
from openjarvis.engine._discovery import discover_engines, get_engine
from openjarvis.engine.ollama import OllamaEngine
from openjarvis.server import analytics_routes, cloud_router
from openjarvis.server.api_routes import speech_router
from openjarvis.speech import _discovery as stt
from openjarvis.speech._tts_discovery import get_tts_backend
from openjarvis.speech.tts import TTSResult
from openjarvis.tools.storage.embeddings import OllamaEmbedder as StorageEmbedder
from openjarvis.tools.text_to_speech import TextToSpeechTool
from openjarvis.work.policy import WorkModeError

REMOTE = "http://192.0.2.1:11434"
CLOUD_MODELS = ["gpt-oss:120b-cloud", "kimi-k2:cloud", "qwen-cloud:latest"]
MESSAGES = [Message(role=Role.USER, content="hi")]


def _forbidden(request):
    raise AssertionError(f"request sent to {request.url}")


def _offline_engine(handler=_forbidden):
    engine = OllamaEngine(host="http://127.0.0.1:11434")
    engine._client = httpx.Client(
        base_url=engine._host, transport=httpx.MockTransport(handler)
    )
    engine._async_transport = httpx.MockTransport(handler)
    return engine


@pytest.mark.parametrize(
    "host",
    [REMOTE, "http://localhost@192.0.2.1:11434", "0.0.0.0:11434", "example.invalid"],
)
def test_remote_ollama_cannot_be_built(work_on, monkeypatch, host):
    with pytest.raises(WorkModeError, match="not on this machine"):
        OllamaEngine(host=host)
    monkeypatch.setenv("OLLAMA_HOST", host)
    with pytest.raises(WorkModeError, match="not on this machine"):
        OllamaEngine()


@pytest.mark.parametrize(
    "host",
    ["http://localhost:11434", "http://127.0.0.1:11434", "http://[::1]:11434"],
)
def test_loopback_ollama_can_be_built(work_on, host):
    assert OllamaEngine(host=host)._host == host


def test_remote_ollama_allowed_when_off(work_off):
    assert OllamaEngine(host=REMOTE)._host == REMOTE


@pytest.mark.parametrize("model", CLOUD_MODELS)
@pytest.mark.parametrize("method", ["generate", "stream", "stream_full"])
def test_ollama_cloud_model_is_refused(work_on, method, model):
    engine = _offline_engine()

    async def drain():
        async for _ in getattr(engine, method)(MESSAGES, model=model):
            pass

    with pytest.raises(WorkModeError, match="cloud model"):
        if method == "generate":
            engine.generate(MESSAGES, model=model)
        else:
            asyncio.run(drain())


def _tags(request):
    names = ["qwen3.5:9b", *CLOUD_MODELS]
    return httpx.Response(200, json={"models": [{"name": n} for n in names]})


def test_ollama_cloud_models_are_not_listed(work_on):
    assert _offline_engine(_tags).list_models() == ["qwen3.5:9b"]


def test_ollama_cloud_models_listed_when_off(work_off):
    assert _offline_engine(_tags).list_models() == ["qwen3.5:9b", *CLOUD_MODELS]


def test_exo_is_refused(work_on, add_engine):
    add_engine("exo", host="http://localhost:52415")
    config = JarvisConfig()
    with pytest.raises(WorkModeError, match="not local"):
        get_engine(config, "exo")
    assert discover_engines(config) == []


@pytest.mark.parametrize("kind", ["connectors", "storage"])
def test_remote_embedder_is_refused(work_on, kind):
    # Imported here: this package imported first trips an upstream import cycle.
    from openjarvis.connectors.embeddings import OllamaEmbedder

    cls = OllamaEmbedder if kind == "connectors" else StorageEmbedder
    kwargs = {"host" if kind == "connectors" else "base_url": REMOTE}
    with pytest.raises(WorkModeError, match="not on this machine"):
        cls(**kwargs)
    with pytest.raises(WorkModeError, match="cloud model"):
        cls(model="embed:cloud")
    cls()


def _drain_local(model):
    async def run():
        async for _ in cloud_router.stream_local(model, MESSAGES):
            pass

    asyncio.run(run())


def test_direct_ollama_stream_stays_local(work_on, monkeypatch):
    monkeypatch.setattr(cloud_router.httpx, "AsyncClient", None)  # never reached
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    with pytest.raises(WorkModeError, match="cloud model"):
        _drain_local("kimi-k2:cloud")
    monkeypatch.setenv("OLLAMA_HOST", REMOTE)
    with pytest.raises(WorkModeError, match="not on this machine"):
        _drain_local("qwen3.5:9b")
    assert asyncio.run(cloud_router.list_local_models()) == []


def test_direct_ollama_list_hides_cloud_models(work_on, monkeypatch):
    real = httpx.AsyncClient
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    monkeypatch.setattr(
        cloud_router.httpx,
        "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(_tags), **kw),
    )
    assert asyncio.run(cloud_router.list_local_models()) == ["qwen3.5:9b"]


class _Remote:
    backend_id = "cartesia"

    def health(self):
        return True


def _only_remote_tts():
    import openjarvis.speech  # noqa: F401  (real registrations happen first)

    TTSRegistry.clear()
    TTSRegistry.register_value("cartesia", _Remote)


def test_speech_to_text_stays_local(work_on, monkeypatch):
    seen = []
    monkeypatch.setattr(stt, "_create_backend", lambda key, config: seen.append(key))
    config = JarvisConfig()
    config.speech.backend = "openai"
    assert stt.get_speech_backend(config) is None
    assert seen == ["faster-whisper"]


def test_text_to_speech_stays_local(work_on):
    _only_remote_tts()
    assert get_tts_backend("cartesia") is None
    result = TextToSpeechTool().execute(text="hi", backend="cartesia", voice_id="x")
    assert not result.success
    assert "kokoro" in result.content


def test_work_off_may_use_remote_voice(work_off):
    _only_remote_tts()
    assert get_tts_backend("cartesia") is not None


@pytest.mark.parametrize(
    "backend, voice, kept",
    [("cartesia", "x", None), ("", "x", None), ("kokoro", "bf_emma", "bf_emma")],
)
def test_tts_tool_uses_kokoro_and_drops_foreign_voice(
    work_on, tmp_path, backend, voice, kept
):
    # No backend and nothing configured for it: the digest default is Cartesia.
    work_on.write_text('[work]\nenabled = true\n[speech]\ntts_backend = ""\n')
    load_config.cache_clear()
    _only_remote_tts()
    kokoro = MagicMock()
    kokoro.synthesize.return_value = TTSResult(audio=b"RIFF", format="wav")
    TTSRegistry.register_value("kokoro", lambda: kokoro)
    result = TextToSpeechTool().execute(
        text="hi", backend=backend, voice_id=voice, output_dir=str(tmp_path)
    )
    assert result.metadata["backend"] == "kokoro"
    assert kokoro.synthesize.call_args.kwargs.get("voice_id") == kept


def _speech_backend(backend_id):
    backend = MagicMock()
    backend.backend_id = backend_id
    backend.health.return_value = True
    backend.transcribe.return_value = MagicMock(
        text="hi", language="en", confidence=1.0, duration_seconds=1.0
    )
    backend.synthesize.return_value = TTSResult(audio=b"RIFF", format="wav")
    return backend


def _speech_client(config=None, **state):
    app = FastAPI()
    app.include_router(speech_router)
    app.state.config = config
    for name, value in state.items():
        setattr(app.state, name, value)
    return TestClient(app)


def _transcribe(client):
    return client.post("/v1/speech/transcribe", files={"file": ("a.wav", b"RIFF")})


def _synthesize(client):
    return client.post(
        "/v1/speech/synthesize", json={"text": "hi", "voice_id": "remote-voice"}
    )


@pytest.mark.parametrize("backend_id", ["openai", "deepgram"])
def test_route_refuses_remote_transcription(work_on, backend_id):
    backend = _speech_backend(backend_id)
    client = _speech_client(speech_backend=backend)
    for response in (_transcribe(client), client.get("/v1/speech/health")):
        assert response.status_code == 403
        assert "Work mode" in response.json()["detail"]
    assert backend.method_calls == []


@pytest.mark.parametrize("backend_id", ["openai_tts", "cartesia", "elevenlabs"])
def test_route_refuses_cached_remote_voice(work_on, backend_id):
    backend = _speech_backend(backend_id)
    client = _speech_client(tts_backend=backend, tts_resolved=True)
    for response in (_synthesize(client), client.get("/v1/speech/tts/health")):
        assert response.status_code == 403
    assert backend.method_calls == []


def test_route_never_builds_configured_remote_voice(work_on):
    _only_remote_tts()
    built = MagicMock()
    for key in ("openai_tts", "elevenlabs"):
        TTSRegistry.register_value(key, built)
    config = JarvisConfig()
    config.speech.tts_backend = "elevenlabs"
    assert _synthesize(_speech_client(config)).status_code == 501
    built.assert_not_called()


def test_route_reads_work_mode_from_server_config(work_off, tmp_path):
    path = tmp_path / "server.toml"
    path.write_text("[work]\nenabled = true\n")
    config = load_config(path)
    _only_remote_tts()  # discovery sees work mode off; the route must still refuse
    config.speech.tts_backend = "cartesia"
    assert _synthesize(_speech_client(config)).status_code == 403
    backend = _speech_backend("openai")
    assert (
        _transcribe(_speech_client(config, speech_backend=backend)).status_code == 403
    )
    assert backend.method_calls == []


def test_routes_allow_local_speech(work_on):
    stt_client = _speech_client(speech_backend=_speech_backend("faster-whisper"))
    assert _transcribe(stt_client).status_code == 200
    tts_client = _speech_client(
        tts_backend=_speech_backend("kokoro"), tts_resolved=True
    )
    assert _synthesize(tts_client).status_code == 200


def test_routes_allow_remote_speech_when_off(work_off):
    stt_client = _speech_client(speech_backend=_speech_backend("openai"))
    assert _transcribe(stt_client).status_code == 200
    tts_client = _speech_client(
        tts_backend=_speech_backend("cartesia"), tts_resolved=True
    )
    assert _synthesize(tts_client).status_code == 200


def test_analytics_off(work_on):
    assert is_analytics_enabled(AnalyticsConfig(enabled=True)) is False


def test_analytics_follows_config_when_work_off(work_off):
    assert is_analytics_enabled(AnalyticsConfig(enabled=True)) is True


@pytest.fixture
def analytics_app(tmp_path, monkeypatch):
    """An analytics server and a config factory; nothing real is ever sent."""

    def fake_sdk(client):
        client._posthog = MagicMock()

    monkeypatch.setattr(AnalyticsClient, "_init_sdk", fake_sdk)
    monkeypatch.setenv("OPENJARVIS_HOME", str(tmp_path))
    app = FastAPI()
    app.include_router(analytics_routes.router)

    def load(own, *, env, explicit=True):
        """Config whose own file holds *own*; the environment's file holds *env*."""
        env_path = tmp_path / "env.toml"
        env_path.write_text(env if explicit else own)
        monkeypatch.setenv("OPENJARVIS_CONFIG", str(env_path))
        if explicit:
            (tmp_path / "own.toml").write_text(own)
        cfg = load_config(tmp_path / "own.toml" if explicit else None)
        cfg.analytics.enabled = True
        cfg.analytics.anon_id_path = str(tmp_path / "anon_id")
        return cfg

    yield app, load
    analytics_routes.stop_analytics(app)


WORK_ON = "[work]\nenabled = true\n"


@pytest.mark.parametrize(
    "own, env, explicit, expected",
    [
        (WORK_ON, "", True, False),
        (WORK_ON, "", False, False),
        ("", WORK_ON, True, True),  # the explicit file decides
    ],
)
def test_analytics_follows_the_config_in_use(
    analytics_app, own, env, explicit, expected
):
    app, load = analytics_app
    cfg = load(own, env=env, explicit=explicit)
    assert is_analytics_enabled(cfg.analytics, cfg) is expected
    assert AnalyticsClient(cfg.analytics, app_config=cfg).enabled is expected

    analytics_routes.configure_analytics(app, cfg)
    assert (app.state.analytics_client is not None) is expected
    if expected:
        assert app.state.analytics_client.enabled
    http = TestClient(app)
    assert http.get("/v1/analytics/identity").json()["enabled"] is expected
    response = http.post("/v1/analytics/preference", json={"enabled": True})
    assert response.json()["enabled"] is expected
    assert (app.state.analytics_client is not None) is expected


def test_broken_work_setting_never_switches_analytics_on(analytics_app):
    app, load = analytics_app
    cfg = load('[work]\nenabled = "yes"\n', env="")
    with pytest.raises(WorkModeError):
        analytics_routes.configure_analytics(app, cfg)
    assert getattr(app.state, "analytics_client", None) is None
    with pytest.raises(WorkModeError):
        AnalyticsClient(cfg.analytics, app_config=cfg)
    app.state.config = cfg
    with pytest.raises(WorkModeError):
        TestClient(app).post("/v1/analytics/preference", json={"enabled": True})
    assert getattr(app.state, "analytics_client", None) is None
