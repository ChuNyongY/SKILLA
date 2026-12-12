from collections.abc import Iterable
from pathlib import Path
from threading import Event

import pytest

from tools.private_voice_trial import PROMPTS, Messages, local_model, trial


def test_first_voice_overlaps_generation_and_history_stays_in_session() -> None:
    speaking, continued = Event(), Event()
    seen: list[str] = []

    def generate(messages: Messages) -> Iterable[str]:
        turn = len(seen)
        assert len(messages) == 2 + turn * 2
        if turn:
            assert messages[-2] == {"role": "assistant", "content": "첫 문장. 다음 문장."}
        seen.append(messages[-1]["content"])
        yield "첫 "
        yield "문장."
        assert speaking.wait(2)
        continued.set()
        yield " 다음 문장."

    def render(text: str) -> tuple[int, bytes]:
        if text == "첫 문장.":
            speaking.set()
            assert continued.wait(2)
        else:
            assert text == "다음 문장."
            continued.clear()
            speaking.clear()
        return 24000, b"aa"

    for _ in range(2):
        seen.clear()
        metrics = trial(generate, render)
        assert tuple(seen) == PROMPTS
        assert all(turn["sentences"] == 2 for turn in metrics)
        assert "문장" not in str(metrics)


def test_missing_model_and_invalid_reply_fail_without_fallback(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="LOCAL_GGUF_REQUIRED"):
        local_model(tmp_path / "missing.gguf")
    with pytest.raises(ValueError, match="EMPTY_REPLY"):
        trial(lambda _: [], lambda _: pytest.fail("unexpected speech"))
    with pytest.raises(ValueError, match="NO_AUDIO"):
        trial(lambda _: ["안녕하세요"], lambda _: None)
