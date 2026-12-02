"""The one-time browser key handoff route (``jarvis work start``)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from openjarvis.work import start  # noqa: E402
from openjarvis.work.start import BOOTSTRAP_ENV, EXCHANGE_PATH  # noqa: E402

TOKEN = "t" * 43
SHA = hashlib.sha256(TOKEN.encode()).hexdigest()
KEY = "k-SENTINEL"
MAIN_TSX = Path(__file__).parents[2] / "frontend" / "src" / "main.tsx"


def _client(key=KEY):
    app = FastAPI()
    start.mount_bootstrap(app, key)
    # TestClient's socket port is 80; browsers send Origin on every POST.
    return TestClient(app, headers={"Origin": "http://127.0.0.1:80"})


def test_exchange_once(work_on, monkeypatch):
    monkeypatch.setenv(BOOTSTRAP_ENV, SHA)
    client = _client()
    assert BOOTSTRAP_ENV not in os.environ
    first = client.post(EXCHANGE_PATH, json={"token": TOKEN})
    assert first.status_code == 200
    assert first.json() == {"api_key": KEY}
    assert first.headers["cache-control"] == "no-store"
    again = client.post(EXCHANGE_PATH, json={"token": TOKEN})
    assert again.status_code == 403
    assert again.json() == {"error": "invalid or used"}
    assert KEY not in again.text


def test_exchange_wrong_or_expired(work_on, monkeypatch):
    monkeypatch.setenv(BOOTSTRAP_ENV, SHA)
    client = _client()
    assert client.post(EXCHANGE_PATH, json={"token": "x" * 43}).status_code == 403
    assert client.post(EXCHANGE_PATH, json={"token": SHA}).status_code == 403
    assert client.post(EXCHANGE_PATH, json={}).status_code == 403
    assert client.post(EXCHANGE_PATH, content=b"not json").status_code == 403
    now = start._clock()
    monkeypatch.setattr(start, "_clock", lambda: now + start.BOOTSTRAP_TTL + 1)
    assert client.post(EXCHANGE_PATH, json={"token": TOKEN}).status_code == 403


def test_exchange_body_too_large(work_on, monkeypatch):
    monkeypatch.setenv(BOOTSTRAP_ENV, SHA)
    client = _client()
    big = client.post(EXCHANGE_PATH, json={"token": TOKEN, "pad": "x" * 2000})
    assert big.status_code == 413
    assert client.post(EXCHANGE_PATH, json={"token": TOKEN}).status_code == 200


def test_exchange_rejects_foreign_origin(work_on, monkeypatch):
    monkeypatch.setenv(BOOTSTRAP_ENV, SHA)
    client = _client()
    for origin in ("http://evil.example", "http://127.0.0.1:1", "null"):
        resp = client.post(
            EXCHANGE_PATH, json={"token": TOKEN}, headers={"Origin": origin}
        )
        assert resp.status_code == 403, origin
    port = client.base_url.port or 80
    ok = client.post(
        EXCHANGE_PATH,
        json={"token": TOKEN},
        headers={"Origin": f"http://127.0.0.1:{port}"},
    )
    assert ok.status_code == 200


def test_exchange_needs_an_origin(work_on, monkeypatch):
    monkeypatch.setenv(BOOTSTRAP_ENV, SHA)
    client = _client()
    del client.headers["origin"]
    assert client.post(EXCHANGE_PATH, json={"token": TOKEN}).status_code == 403
    ok = client.post(
        EXCHANGE_PATH, json={"token": TOKEN}, headers={"Origin": "http://localhost:80"}
    )
    assert ok.status_code == 200


@pytest.mark.parametrize("case", ["work_off", "no_env", "no_key"])
def test_exchange_not_mounted_when_off(case, tmp_path, monkeypatch, request):
    request.getfixturevalue("work_off" if case == "work_off" else "work_on")
    if case != "no_env":
        monkeypatch.setenv(BOOTSTRAP_ENV, SHA)
    else:
        monkeypatch.delenv(BOOTSTRAP_ENV, raising=False)
    client = _client("" if case == "no_key" else KEY)
    assert client.post(EXCHANGE_PATH, json={"token": TOKEN}).status_code in (404, 405)
    assert BOOTSTRAP_ENV not in os.environ


def test_create_app_mounts_bootstrap_hook(work_on, monkeypatch):
    from openjarvis.core.config import JarvisConfig
    from openjarvis.server.app import create_app

    monkeypatch.setenv(BOOTSTRAP_ENV, SHA)
    engine = MagicMock()
    engine.engine_id = "mock"
    engine.health.return_value = True
    engine.list_models.return_value = ["test-model"]
    cfg = JarvisConfig()
    cfg.analytics.enabled = False
    cfg.traces.enabled = False
    client = TestClient(create_app(engine, "test-model", config=cfg, api_key="k"))
    assert client.get("/v1/models").status_code == 401
    resp = client.post(
        EXCHANGE_PATH, json={"token": TOKEN}, headers={"Origin": "http://127.0.0.1:80"}
    )
    assert resp.status_code == 200
    assert resp.json() == {"api_key": "k"}


def test_main_tsx_calls_bootstrap():
    src = MAIN_TSX.read_text()
    assert "then(consumeBootstrapToken)" in src
    assert src.index("then(consumeBootstrapToken)") < src.index("createRoot(document")
