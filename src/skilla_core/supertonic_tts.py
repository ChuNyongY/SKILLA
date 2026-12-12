from __future__ import annotations

import hashlib
import json
import re
import threading
import wave
from collections import OrderedDict
from importlib import import_module
from pathlib import Path
from typing import Any

from .cancellation import CancellationToken
from .natural_tts import NaturalTtsError
from .tts_ipc import TtsSpeakRequest
from .voice_feedback import GREETING_TEXT, volume_message
from .volume_adapter import PycawEndpointVolumeBackend, VolumeBackendError

_MODEL_FILES = (
    "duration_predictor.int8.onnx",
    "text_encoder.int8.onnx",
    "vector_estimator.int8.onnx",
    "vocoder.int8.onnx",
    "tts.json",
    "unicode_indexer.bin",
    "voice.bin",
)


class SupertonicTtsRunner:
    """Local Korean TTS using the bundled Supertonic 3 CPU ONNX model."""

    def __init__(self, project_root: Path, state_root: Path) -> None:
        self._root = project_root.resolve(strict=True)
        self._state = state_root.resolve(strict=True)
        self._model = self._root / "models" / "supertonic3"
        self._verified = False
        self._runtime: tuple[Any, Any, Any] | None = None
        self._lock = threading.Lock()
        self._announcements: OrderedDict[str, tuple[int, bytes]] = OrderedDict()
        self._prepare_lock = threading.Lock()

    def warm_up(self) -> None:
        """Prepare local replies silently while the microphone starts."""
        phrases = [GREETING_TEXT]
        try:
            pythoncom = import_module("pythoncom")
            pythoncom.CoInitialize()
            try:
                current = PycawEndpointVolumeBackend().read_percent()
                phrases.insert(0, volume_message(round(current)))
            finally:
                pythoncom.CoUninitialize()
        except (ImportError, VolumeBackendError):
            pass
        for phrase in phrases:
            try:
                self._prepare(phrase, rate=0, volume=100, cancellation=None, play=False)
            except (NaturalTtsError, OSError, wave.Error):
                return

    def probe(self) -> None:
        if self._verified:
            return
        manifest_path = self._model / "manifest.json"
        if not self._model.is_dir() or not manifest_path.is_file():
            raise NaturalTtsError("SUPERTONIC_NOT_INSTALLED")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            files = manifest["files"]
            if manifest["schema_version"] != "1.0" or set(files) != set(_MODEL_FILES):
                raise ValueError("invalid model manifest")
            for name in _MODEL_FILES:
                candidate = self._model / name
                metadata = files[name]
                if (
                    not candidate.is_file()
                    or candidate.is_symlink()
                    or candidate.stat().st_size != metadata["size"]
                    or _file_hash(candidate) != metadata["sha256"]
                ):
                    raise ValueError("model integrity mismatch")
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise NaturalTtsError("SUPERTONIC_MODEL_INVALID") from error
        self._verified = True

    def render_pcm(
        self,
        text: str,
        *,
        rate: int = 0,
        volume: int = 100,
        cancellation: CancellationToken | None = None,
    ) -> tuple[int, bytes] | None:
        request = TtsSpeakRequest(text=text, rate=rate, volume=volume)
        if cancellation is not None and cancellation.is_cancelled:
            return None
        self.probe()
        try:
            with self._lock:
                sherpa_onnx, np, generator = self._load_runtime()
                options = sherpa_onnx.GenerationConfig()
                options.sid = 0
                options.num_steps = 8
                options.speed = 1.0 + rate * 0.08
                options.extra["lang"] = "ko"
                audio = generator.generate(request.text, options)
                if cancellation is not None and cancellation.is_cancelled:
                    return None
                samples = np.clip(np.asarray(audio.samples) * volume / 100, -1, 1)
                pcm = (samples * 32767).astype("<i2").tobytes()
                if not pcm or audio.sample_rate <= 0:
                    raise NaturalTtsError("SUPERTONIC_WAV_INVALID")
                return int(audio.sample_rate), pcm
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            if isinstance(error, NaturalTtsError):
                raise
            raise NaturalTtsError("SUPERTONIC_GENERATION_FAILED") from error

    def render_wav(
        self,
        text: str,
        output: Path,
        *,
        rate: int = 0,
        volume: int = 100,
        cancellation: CancellationToken | None = None,
    ) -> bool:
        if output.exists() or output.suffix.lower() != ".wav":
            raise NaturalTtsError("SUPERTONIC_OUTPUT_INVALID")
        result = self.render_pcm(text, rate=rate, volume=volume, cancellation=cancellation)
        if result is None:
            return False
        sample_rate, pcm = result
        created = False
        try:
            with output.open("xb") as handle:
                created = True
                with wave.open(handle, "wb") as rendered:
                    rendered.setnchannels(1)
                    rendered.setsampwidth(2)
                    rendered.setframerate(sample_rate)
                    rendered.writeframes(pcm)
            with wave.open(str(output), "rb") as audio:
                if audio.getnchannels() != 1 or audio.getsampwidth() != 2 or audio.getnframes() < 1:
                    raise NaturalTtsError("SUPERTONIC_WAV_INVALID")
        except (OSError, RuntimeError, TypeError, ValueError, wave.Error, NaturalTtsError) as error:
            if created:
                output.unlink(missing_ok=True)
            if isinstance(error, NaturalTtsError):
                raise
            raise NaturalTtsError("SUPERTONIC_GENERATION_FAILED") from error
        return True

    def _load_runtime(self) -> tuple[Any, Any, Any]:
        if self._runtime is not None:
            return self._runtime
        try:
            np = import_module("numpy")
            sherpa_onnx = import_module("sherpa_onnx")
            config = sherpa_onnx.OfflineTtsConfig(
                model=sherpa_onnx.OfflineTtsModelConfig(
                    supertonic=sherpa_onnx.OfflineTtsSupertonicModelConfig(
                        duration_predictor=str(self._model / "duration_predictor.int8.onnx"),
                        text_encoder=str(self._model / "text_encoder.int8.onnx"),
                        vector_estimator=str(self._model / "vector_estimator.int8.onnx"),
                        vocoder=str(self._model / "vocoder.int8.onnx"),
                        tts_json=str(self._model / "tts.json"),
                        unicode_indexer=str(self._model / "unicode_indexer.bin"),
                        voice_style=str(self._model / "voice.bin"),
                    ),
                    num_threads=4,
                    provider="cpu",
                    debug=False,
                )
            )
            generator = sherpa_onnx.OfflineTts(config)
        except (ImportError, OSError, RuntimeError, TypeError, ValueError) as error:
            raise NaturalTtsError("SUPERTONIC_RUNTIME_UNAVAILABLE") from error
        self._runtime = (sherpa_onnx, np, generator)
        return self._runtime

    def speak(
        self,
        text: str,
        *,
        rate: int = 0,
        volume: int = 100,
        cancellation: CancellationToken | None = None,
    ) -> None:
        self._prepare(text, rate=rate, volume=volume, cancellation=cancellation, play=True)

    def _prepare(
        self, text: str, *, rate: int, volume: int,
        cancellation: CancellationToken | None, play: bool,
    ) -> None:
        if cancellation is not None and cancellation.is_cancelled:
            return
        cacheable = (
            rate == 0 and volume == 100
            and (text == GREETING_TEXT or re.fullmatch(
                r"현재 볼륨은 (?:100|[1-9]?[0-9])퍼센트예요\.", text
            ) is not None)
        )
        with self._prepare_lock:
            if cancellation is not None and cancellation.is_cancelled:
                return
            if cacheable and text in self._announcements:
                self._announcements.move_to_end(text)
                audio = self._announcements[text]
            else:
                rendered = self.render_pcm(
                    text, rate=rate, volume=volume, cancellation=cancellation,
                )
                if rendered is None:
                    return
                audio = rendered
                if cacheable:
                    self._announcements[text] = audio
                    if len(self._announcements) > 8:
                        self._announcements.popitem(last=False)
        if play and (cancellation is None or not cancellation.is_cancelled):
            self._play_pcm(*audio, cancellation)

    @staticmethod
    def _play_pcm(sample_rate: int, pcm: bytes, cancellation: CancellationToken | None) -> None:
        # Use a dedicated stream so stopping speech leaves microphone capture alone.
        chunk_size = max(1, sample_rate // 50) * 2
        try:
            sound = import_module("sounddevice")
            stream = sound.RawOutputStream(
                samplerate=sample_rate, channels=1, dtype="int16", latency="low",
            )
            try:
                stream.start()
                for offset in range(0, len(pcm), chunk_size):
                    if cancellation is not None and cancellation.is_cancelled:
                        stream.abort()
                        return
                    stream.write(pcm[offset:offset + chunk_size])
                stream.stop()
            finally:
                stream.close()
        except Exception as error:
            raise NaturalTtsError("SUPERTONIC_PLAYBACK_FAILED") from error


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
