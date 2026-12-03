"""Work mode: traffic to local model services never goes through a proxy."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from openjarvis.cli import cli
from openjarvis.cli.config_cmd import _probe_engine_host
from openjarvis.cli.mine_cmd import _get_json, _post_json, _stats_from_metrics_url
from openjarvis.cli.model import ollama_pull
from openjarvis.core.types import Message, Role
from openjarvis.engine.nim import NIMEngine
from openjarvis.engine.ollama import OllamaEngine
from openjarvis.engine.openai_compat_engines import OpenAICompatEngine
from openjarvis.learning.spec_search.student_runner import VLLMStudentRunner
from openjarvis.server import cloud_router, routes
from openjarvis.tools.storage.embeddings import OllamaEmbedder as StorageEmbedder

DEAD_PROXY = "http://127.0.0.1:9"
MESSAGES = [Message(role=Role.USER, content="hi")]
CHOICE = {"message": {"content": "ok"}, "delta": {"content": "ok"}}
# One body that satisfies every endpoint used below.
BODY = {
    "models": [{"name": "m"}],
    "data": [{"id": "m"}],
    "message": {"content": "ok"},
    "done": True,
    "choices": [CHOICE],
    "usage": {},
    "embedding": [0.1],
    "embeddings": [[0.1]],
}


class _Handler(BaseHTTPRequestHandler):
    def _reply(self):
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length) or b"{}")
        text = json.dumps(BODY)
        if self.path.startswith("/v1/chat") and request.get("stream"):
            text = f"data: {text}\n\ndata: [DONE]\n"
        payload = text.encode() + b"\n"
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = do_POST = do_DELETE = _reply

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def dead_proxy(monkeypatch, server):
    for name in ("HTTP_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, DEAD_PROXY)
        monkeypatch.setenv(name.lower(), DEAD_PROXY)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.setenv("OLLAMA_HOST", server)


def _drain(iterator):
    async def run():
        return [item async for item in iterator]

    return asyncio.run(run())


@pytest.mark.parametrize("cls", [OllamaEngine, OpenAICompatEngine, NIMEngine])
def test_engine_ignores_proxy(work_on, dead_proxy, server, cls):
    engine = cls(host=server)
    assert engine.health()
    assert engine.list_models() == ["m"]
    assert engine.generate(MESSAGES, model="m")["content"] == "ok"
    assert _drain(engine.stream(MESSAGES, model="m")) == ["ok"]
    chunks = _drain(engine.stream_full(MESSAGES, model="m"))
    assert "ok" in [chunk.content for chunk in chunks]


def test_direct_ollama_calls_ignore_proxy(work_on, dead_proxy):
    assert asyncio.run(cloud_router.list_local_models()) == ["m"]
    assert _drain(cloud_router.stream_local("m", MESSAGES)) == ["ok"]


def test_embedders_ignore_proxy(work_on, dead_proxy, server):
    # Imported here: this package imported first trips an upstream import cycle.
    from openjarvis.connectors.embeddings import OllamaEmbedder

    embedder = OllamaEmbedder(model="m", host=server)
    assert embedder.is_available()
    assert embedder.embed("hi")
    assert StorageEmbedder(model="m", base_url=server).embed(["hi"]).shape == (1, 1)


@pytest.mark.parametrize("handler", ["pull_model", "delete_model"])
def test_model_management_ignores_proxy(work_on, dead_proxy, server, handler):
    async def body():
        return {"model": "m"}

    engine = SimpleNamespace(engine_id="ollama", _host=server)
    state = SimpleNamespace(engine=engine, engine_name="ollama")
    request = SimpleNamespace(app=SimpleNamespace(state=state), json=body)
    args = (request,) if handler == "pull_model" else ("m", request)
    assert asyncio.run(getattr(routes, handler)(*args))["model"] == "m"


def test_other_local_model_clients_ignore_proxy(work_on, dead_proxy, server):
    assert ollama_pull(server, "m", SimpleNamespace(print=lambda *a: None))
    assert VLLMStudentRunner(host=server)("hi").content == "ok"
    assert _get_json(f"{server}/v1/models", timeout=5)["data"]
    assert _post_json(f"{server}/v1/chat/completions", {}, timeout=5)["choices"]
    assert _stats_from_metrics_url(f"{server}/metrics", "vllm-pearl")[1] is None


def _config_probe_output(server):
    lines = []
    console = SimpleNamespace(print=lambda text, *a, **k: lines.append(str(text)))
    _probe_engine_host(server, console)
    return "".join(lines)


def _init_probe_output(server, tmp_path, monkeypatch):
    for name, value in (
        ("DEFAULT_CONFIG_DIR", tmp_path / "init"),
        ("DEFAULT_CONFIG_PATH", tmp_path / "init" / "config.toml"),
        ("PrivacyScanner", MagicMock()),
    ):
        monkeypatch.setattr(f"openjarvis.cli.init_cmd.{name}", value)
    result = CliRunner().invoke(
        cli, ["init", "--engine", "ollama", "--host", server, "--no-download"]
    )
    assert result.exit_code == 0, result.output
    return result.output


def test_config_host_probe_ignores_proxy(work_on, dead_proxy, server):
    assert "Reachable" in _config_probe_output(server)


def test_init_host_probe_ignores_proxy(
    work_on, dead_proxy, server, tmp_path, monkeypatch
):
    assert "Reachable" in _init_probe_output(server, tmp_path, monkeypatch)


def test_host_probes_still_use_proxy_when_off(
    work_off, dead_proxy, server, tmp_path, monkeypatch
):
    assert "unreachable" in _config_probe_output(server)
    assert "unreachable" in _init_probe_output(server, tmp_path, monkeypatch)


def test_proxy_still_honoured_when_off(work_off, dead_proxy, server):
    from openjarvis.connectors.embeddings import OllamaEmbedder

    assert not OllamaEngine(host=server).health()
    assert not OpenAICompatEngine(host=server).health()
    assert not OllamaEmbedder(model="m", host=server).is_available()
    assert asyncio.run(cloud_router.list_local_models()) == []
    assert _stats_from_metrics_url(f"{server}/metrics", "vllm-pearl")[1]


@pytest.mark.parametrize("on", [True, False])
def test_local_urlopen_refuses_non_http(request, tmp_path, on):
    request.getfixturevalue("work_on" if on else "work_off")
    from urllib.request import Request

    from openjarvis.work.policy import local_urlopen

    target = tmp_path / "secret.txt"
    target.write_text("x")
    for url in (target.as_uri(), "ftp://example.invalid/x"):
        for req in (url, Request(url)):
            with pytest.raises(ValueError):
                local_urlopen(req, 1)


@pytest.mark.parametrize("on", [True, False])
def test_local_urlopen_allows_loopback_http(request, monkeypatch, on):
    request.getfixturevalue("work_on" if on else "work_off")
    # urlopen caches a global opener built from the proxy variables of an earlier test.
    monkeypatch.setattr("urllib.request._opener", None)
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.request import Request

    from openjarvis.work.policy import local_urlopen

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_port}/"
        for req in (url, Request(url)):
            with local_urlopen(req, 5) as r:
                assert r.read() == b"ok"
    finally:
        srv.shutdown()
        srv.server_close()
