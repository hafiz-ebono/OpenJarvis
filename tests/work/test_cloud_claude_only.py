import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from openjarvis.core.types import Message, Role
from openjarvis.engine.cloud import CloudEngine
from openjarvis.work.policy import WorkModeError

MSG = [Message(role=Role.USER, content="hi")]
CLAUDE = "claude-sonnet-5-5"
REFUSED = [
    "gpt-4o",
    "",
    "openrouter/anthropic/claude-sonnet-4.5",
    "codex/gpt-4o",
    "gemini-2.5-pro",
    "qwen3.5:9b",
]


@pytest.fixture
def engine(monkeypatch):
    for name in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    return CloudEngine()


async def _drain(iterator):
    return [item async for item in iterator]


@pytest.mark.parametrize("model", REFUSED)
def test_all_request_paths_refuse_non_claude(work_on, engine, model):
    with pytest.raises(WorkModeError, match="only Claude"):
        engine.generate(MSG, model=model)
    for method in (engine.stream, engine.stream_full):
        with pytest.raises(WorkModeError, match="only Claude"):
            asyncio.run(_drain(method(MSG, model=model)))


def test_claude_reaches_only_the_anthropic_client(work_on, engine):
    # Every client attribute, so one added by upstream is covered too.
    others = {
        name: MagicMock(name=name)
        for name in vars(engine)
        if name.endswith("_client") and name != "_anthropic_client"
    }
    assert len(others) >= 7
    vars(engine).update(others)
    anthropic = engine._anthropic_client = MagicMock()
    anthropic.messages.create.return_value = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="ok")],
        usage=None,
        model=CLAUDE,
        stop_reason="end_turn",
    )
    stream = anthropic.messages.stream.return_value.__enter__.return_value
    stream.text_stream = ["ok"]
    delta = SimpleNamespace(type="text_delta", text="ok")
    stream.__iter__.return_value = [
        SimpleNamespace(type="content_block_delta", delta=delta)
    ]
    stream.get_final_message.return_value = None

    assert engine.generate(MSG, model=CLAUDE)["content"] == "ok"
    assert asyncio.run(_drain(engine.stream(MSG, model=CLAUDE))) == ["ok"]
    chunks = asyncio.run(_drain(engine.stream_full(MSG, model=CLAUDE)))
    assert [chunk.content for chunk in chunks] == ["ok"]

    requests = (
        anthropic.messages.create.call_args_list
        + anthropic.messages.stream.call_args_list
    )
    assert [call.kwargs["model"] for call in requests] == [CLAUDE] * 3
    assert {name: mock.mock_calls for name, mock in others.items()} == {
        name: [] for name in others
    }


def test_lists_only_claude_including_current_model(work_on, engine):
    engine._anthropic_client = engine._openai_client = object()
    models = engine.list_models()
    assert "claude-sonnet-5-5" in models
    assert all(m.startswith("claude-") for m in models)


def test_work_off_lists_everything(work_off, engine):
    engine._anthropic_client = engine._openai_client = object()
    assert any(m.startswith("gpt-") for m in engine.list_models())
