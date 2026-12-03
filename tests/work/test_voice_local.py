"""Work mode: voice stays on this machine (speech-to-text and text-to-speech)."""

import ast
import json
import re
from pathlib import Path

import pytest

import openjarvis.speech  # noqa: F401  (registers every backend before the snapshot)
from openjarvis.core.config import JarvisConfig
from openjarvis.core.registry import SpeechRegistry, TTSRegistry
from openjarvis.core.types import ToolResult
from openjarvis.speech import _discovery as stt
from openjarvis.speech._tts_discovery import get_tts_backend
from openjarvis.speech.tts import TTSResult
from openjarvis.tools.audio_tool import AudioTranscribeTool
from openjarvis.tools.text_to_speech import TextToSpeechTool
from openjarvis.work.policy import LOCAL_STT, LOCAL_TTS, WorkModeError

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "openjarvis"
STT_KEYS = tuple(SpeechRegistry.keys())  # snapshot: clear() elsewhere cannot empty it
TTS_KEYS = tuple(TTSRegistry.keys())
BACKEND_MODULES = (
    "openai_whisper|deepgram|openai_tts|cartesia_tts|elevenlabs_tts"
    "|faster_whisper|kokoro_tts"
)


def test_snapshots_cover_the_real_backends():
    assert LOCAL_STT in STT_KEYS and {"openai", "deepgram"} <= set(STT_KEYS)
    assert LOCAL_TTS in TTS_KEYS and {"cartesia", "elevenlabs"} <= set(TTS_KEYS)


@pytest.fixture
def spy_tts(monkeypatch):
    """Every real TTS key replaced by a spy; returns the list of keys built."""
    built: list[str] = []

    def make(key):
        class Spy:
            backend_id = key

            def __init__(self):
                built.append(key)

            def health(self):
                return True

            def synthesize(self, text, **kwargs):
                return TTSResult(audio=b"RIFF", format="wav")

        return Spy

    monkeypatch.setattr(
        TTSRegistry,
        f"_registry_entries_{TTSRegistry.__name__}",
        {key: make(key) for key in TTS_KEYS},
    )
    return built


@pytest.mark.parametrize("key", [k for k in STT_KEYS if k != LOCAL_STT])
def test_every_non_local_stt_backend_is_refused(work_on, monkeypatch, key):
    seen = []
    monkeypatch.setattr(stt, "_create_backend", lambda k, config: seen.append(k))
    config = JarvisConfig()
    config.speech.backend = key
    assert stt.get_speech_backend(config) is None
    assert seen == [LOCAL_STT]


@pytest.mark.parametrize("key", [k for k in TTS_KEYS if k != LOCAL_TTS])
def test_every_non_local_tts_backend_is_refused(work_on, spy_tts, tmp_path, key):
    assert get_tts_backend(key) is not None
    assert spy_tts == [LOCAL_TTS]
    spy_tts.clear()
    result = TextToSpeechTool().execute(
        text="hi", backend=key, voice_id="x", output_dir=str(tmp_path)
    )
    assert result.success
    assert spy_tts == [LOCAL_TTS]


def _py_files(under):
    return [p for p in sorted(under.rglob("*.py")) if "__pycache__" not in p.parts]


def _rel(path):
    return path.relative_to(SRC).as_posix()


REGISTRY_USERS = {
    "speech/_discovery.py",
    "speech/_tts_discovery.py",
    "tools/text_to_speech.py",
    "core/registry.py",
    "cli/registry_cmd.py",
}


def test_speech_registries_used_only_where_hooked():
    stray = []
    for path in _py_files(SRC):
        rel = _rel(path)
        if rel.startswith("speech/") or rel in REGISTRY_USERS:
            continue
        text = path.read_text()
        if re.search(r"\b(SpeechRegistry|TTSRegistry)\b", text):
            stray.append(f"{rel}: registry")
        for node in ast.walk(ast.parse(text)):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                mods = [base] + [f"{base}.{a.name}" for a in node.names]
            if any(re.search(rf"speech\.({BACKEND_MODULES})$", m) for m in mods):
                stray.append(f"{rel}: backend import")
        if re.search(rf"speech\.({BACKEND_MODULES})\b", text):
            stray.append(f"{rel}: backend module named")
    assert not stray, stray


PROVIDER_CALLS = re.compile(
    r"\.audio\.(transcriptions|translations|speech)|whisper-1|api\.deepgram\.com"
    r"|api\.elevenlabs\.io|api\.cartesia\.ai|api\.openai\.com/v1/audio"
    r"|assemblyai|speech\.googleapis|azure.*speech|groq"
)


# audio_tool.py is hooked; the dataset only holds prose that mentions whisper-1.
# archon.py stubs the groq text-model client (no audio).
PROVIDER_CALL_HOSTS = {"tools/audio_tool.py", "agents/hybrid/archon.py"}
PROSE_FILE = "evals/datasets/knowledge_base.py"


def _without_prose(path):
    text = path.read_text()
    if _rel(path) != PROSE_FILE:
        return text
    assert not re.search(r"^\s*(import|from)\s+openai\b", text, re.M)
    return "\n".join(ln for ln in text.splitlines() if "whisper-1" not in ln)


def test_no_direct_speech_provider_calls():
    stray = [
        _rel(p)
        for p in _py_files(SRC)
        if not _rel(p).startswith("speech/")
        and _rel(p) not in PROVIDER_CALL_HOSTS
        and PROVIDER_CALLS.search(_without_prose(p))
    ]
    assert not stray, stray


def test_audio_transcribe_tool_refuses_cloud_in_work_mode(
    work_on, monkeypatch, tmp_path
):
    import openai

    built = []
    monkeypatch.setattr(openai, "OpenAI", lambda *a, **k: built.append(1))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-FAKE")
    audio = tmp_path / "a.wav"
    audio.write_bytes(b"RIFF")
    with pytest.raises(WorkModeError):
        AudioTranscribeTool().execute(file_path=str(audio), provider="openai")
    assert built == []


FORBIDDEN_UI = (
    "SpeechRecognition",
    "webkitSpeechRecognition",
    "speechSynthesis",
    "api.openai.com",
    "deepgram",
    "elevenlabs",
    "cartesia",
    "assemblyai",
    "speech.googleapis",
    "groq",
)


def test_voice_goes_only_to_the_openjarvis_server():
    hits = []
    for folder in ("frontend/src", "frontend/src-tauri/src"):
        for p in sorted((ROOT / folder).rglob("*")):
            if p.suffix not in {".ts", ".tsx", ".js", ".rs"} or not p.is_file():
                continue
            text = p.read_text()
            if p.name == "SettingsPage.tsx":  # one help string names Deepgram
                text = text.replace("Whisper, Deepgram, or another", "")
            hits += [
                f"{p.relative_to(ROOT)}: {w}"
                for w in FORBIDDEN_UI
                if re.search(rf"{re.escape(w)}\b", text, re.I)  # not "cartesian"
            ]
    assert not hits, hits
    assert "transcribeAudio(" in (ROOT / "frontend/src/hooks/useSpeech.ts").read_text()
    api = (ROOT / "frontend/src/lib/api.ts").read_text()
    body = api[api.index("export async function transcribeAudio") :]
    body = body[: body.index("\n}\n")]
    assert "apiFetch(`/v1/speech/transcribe`" in body
    rust = (ROOT / "frontend/src-tauri/src/lib.rs").read_text()
    fn = rust[rust.index("async fn transcribe_audio(") :]
    fn = fn[: fn.index("\n}\n")]
    assert 'format!("{}/v1/speech/transcribe", api_url)' in fn
    assert "client.post(&url)" in fn
    assert fn.count("http") == 0


def test_digest_voice_is_local(work_on, spy_tts, tmp_path):
    from unittest.mock import MagicMock

    from openjarvis.agents.morning_digest import MorningDigestAgent

    engine = MagicMock()
    engine.generate.return_value = {"content": "Good morning.", "usage": {}}
    agent = MorningDigestAgent(
        engine,
        "test-model",
        tools=[],
        sections=["world"],
        digest_store_path=str(tmp_path / "digest.db"),
    )
    calls = []

    def execute(call):
        calls.append(call)
        return ToolResult(tool_name=call.name, content="", success=False)

    agent._executor.execute = execute
    agent.run("Generate morning digest")
    voice = [c for c in calls if c.name == "text_to_speech"]
    assert len(voice) == 1
    args = json.loads(voice[0].arguments)
    assert args["backend"] == "cartesia"  # the default: the hooked tool must fix it
    args["output_dir"] = str(tmp_path)
    result = TextToSpeechTool().execute(**args)
    assert result.success
    assert spy_tts == [LOCAL_TTS]


def test_work_off_voice_unchanged(work_off, spy_tts):
    assert get_tts_backend("cartesia").backend_id == "cartesia"
    assert spy_tts == ["cartesia"]
