import hashlib
import json
from pathlib import Path

import pytest

from skilla_core.cancellation import CancellationToken
from skilla_core.natural_tts import NaturalTtsError
from skilla_core.supertonic_tts import SupertonicTtsRunner

MODEL_FILES = (
    "duration_predictor.int8.onnx",
    "text_encoder.int8.onnx",
    "vector_estimator.int8.onnx",
    "vocoder.int8.onnx",
    "tts.json",
    "unicode_indexer.bin",
    "voice.bin",
)


def _model(root: Path) -> None:
    model = root / "models" / "supertonic3"
    model.mkdir(parents=True)
    files = {}
    for name in MODEL_FILES:
        (model / name).write_bytes(b"model")
        files[name] = {
            "size": 5,
            "sha256": hashlib.sha256(b"model").hexdigest(),
        }
    (model / "manifest.json").write_text(
        json.dumps({"schema_version": "1.0", "files": files}),
        encoding="utf-8",
    )


def test_cancelled_generation_does_not_start_worker(tmp_path: Path) -> None:
    cancellation = CancellationToken()
    cancellation.cancel()
    output = tmp_path / "cancelled.wav"
    assert not SupertonicTtsRunner(tmp_path, tmp_path).render_wav(
        "완료", output, cancellation=cancellation
    )
    assert not output.exists()


def test_startup_prepares_silent_replies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from skilla_core import supertonic_tts
    from skilla_core.voice_feedback import GREETING_TEXT, volume_message

    com = Mock()
    backend = Mock()
    backend.read_percent.return_value = 37.0
    monkeypatch.setattr(supertonic_tts, "import_module", lambda name: com)
    monkeypatch.setattr(supertonic_tts, "PycawEndpointVolumeBackend", lambda: backend)
    runner = SupertonicTtsRunner(tmp_path, tmp_path)
    rendered: list[str] = []

    def render(text: str, **kwargs: object) -> tuple[int, bytes]:
        rendered.append(text)
        return 24000, text.encode()

    play = Mock()
    monkeypatch.setattr(runner, "render_pcm", render)
    monkeypatch.setattr(runner, "_play_pcm", play)
    runner.warm_up()
    com.CoInitialize.assert_called_once()
    com.CoUninitialize.assert_called_once()
    play.assert_not_called()
    runner.speak(volume_message(37))
    runner.speak(GREETING_TEXT)
    runner.speak(volume_message(39))
    assert rendered == [volume_message(37), GREETING_TEXT, volume_message(39)]
    assert play.call_count == 3
    assert not list(tmp_path.rglob("*.wav"))


def test_missing_runtime_reports_installation_error(tmp_path: Path) -> None:
    with pytest.raises(NaturalTtsError, match="SUPERTONIC_NOT_INSTALLED"):
        SupertonicTtsRunner(tmp_path, tmp_path).probe()


def test_probe_accepts_project_relative_complete_model(tmp_path: Path) -> None:
    _model(tmp_path)

    SupertonicTtsRunner(tmp_path, tmp_path).probe()


def test_probe_rejects_tampered_model(tmp_path: Path) -> None:
    _model(tmp_path)
    (tmp_path / "models" / "supertonic3" / "voice.bin").write_bytes(b"tampered")

    with pytest.raises(NaturalTtsError, match="SUPERTONIC_MODEL_INVALID"):
        SupertonicTtsRunner(tmp_path, tmp_path).probe()


def test_only_default_volume_phrases_are_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = SupertonicTtsRunner(tmp_path, tmp_path)
    rendered: list[str] = []
    played: list[bytes] = []

    def render(text: str, **kwargs: object) -> tuple[int, bytes]:
        rendered.append(text)
        return 24000, text.encode()

    monkeypatch.setattr(runner, "render_pcm", render)
    monkeypatch.setattr(
        runner, "_play_pcm", lambda rate, pcm, token: played.append(pcm)
    )
    phrase = "현재 볼륨은 50퍼센트예요."
    other = "현재 볼륨은 20퍼센트예요."
    for text in (phrase, phrase, other, phrase, "안녕", "안녕"):
        runner.speak(text)
    runner.speak(phrase, rate=1)
    token = CancellationToken()
    token.cancel()
    runner.speak(phrase, cancellation=token)
    assert rendered == [phrase, other, "안녕", "안녕", phrase]
    assert [data.decode() for data in played] == [
        phrase,
        phrase,
        other,
        phrase,
        "안녕",
        "안녕",
        phrase,
    ]
    assert not (tmp_path / "supertonic-tts").exists()


@pytest.mark.parametrize("mode", ["complete", "cancel", "disconnect"])
def test_pcm_stream_lifecycle(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from skilla_core import supertonic_tts

    sound = Mock()
    stream = sound.RawOutputStream.return_value
    token = CancellationToken()
    pcm = bytes(range(256)) * 10
    written = bytearray()

    def write(data: bytes) -> None:
        assert len(data) <= 960
        written.extend(data)
        if mode == "cancel":
            token.cancel()
        elif mode == "disconnect":
            raise OSError("device unavailable")

    stream.write.side_effect = write
    monkeypatch.setattr(supertonic_tts, "import_module", lambda name: sound)
    if mode == "disconnect":
        with pytest.raises(NaturalTtsError, match="SUPERTONIC_PLAYBACK_FAILED"):
            SupertonicTtsRunner._play_pcm(24000, pcm, token)
    else:
        SupertonicTtsRunner._play_pcm(24000, pcm, token)
    sound.RawOutputStream.assert_called_once_with(
        samplerate=24000, channels=1, dtype="int16", latency="low",
    )
    stream.start.assert_called_once()
    stream.close.assert_called_once()
    sound.stop.assert_not_called()
    if mode == "complete":
        assert written == pcm
        stream.stop.assert_called_once()
    else:
        assert written == pcm[:960]
        stream.stop.assert_not_called()
    if mode == "cancel":
        stream.abort.assert_called_once()
