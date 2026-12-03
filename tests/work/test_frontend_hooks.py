from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_input_area_calls_work_draft():
    src = (ROOT / "frontend/src/components/Chat/InputArea.tsx").read_text()
    assert "useWorkDraft(setInput);" in src
