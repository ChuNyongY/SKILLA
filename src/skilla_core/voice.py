from __future__ import annotations

import math
import re
import struct
import unicodedata
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from enum import StrEnum
from threading import Lock, Thread
from typing import Protocol

from pydantic import Field

from .local_responses import LocalResponseRouter, contains_private_request
from .models import FrozenModel
from .review_response import parse_review_response
from .volume_command import is_volume_request, parse_volume_command


class AudioFrame(FrozenModel):
    pcm_s16le: bytes = Field(min_length=2, repr=False)
    sample_rate: int = Field(default=16_000, ge=8_000, le=48_000)
    channels: int = Field(default=1, ge=1, le=2)


class CaptureStatus(StrEnum):
    TRANSCRIBED = "TRANSCRIBED"
    ABORTED = "ABORTED"


class VoiceCaptureResult(FrozenModel):
    status: CaptureStatus
    transcript: str | None = None
    wake_confidence: float = Field(ge=0.0, le=1.0)
    frame_count: int = Field(ge=0)
    reason: str


class VoicePipelineDiagnostics(FrozenModel):
    """Privacy-minimized counters for diagnosing an unfinished capture."""

    private_conversation: bool = False

    frame_count: int = Field(ge=0)
    speech_frame_count: int = Field(ge=0)
    max_wake_confidence: float = Field(ge=0.0, le=1.0)
    wake_detected: bool
    last_transcript: str | None = Field(default=None, max_length=200)
    recognition_reason: str = Field(default="WAITING", pattern=r"^[A-Z_]{2,40}$")
    input_level: float = Field(default=0.0, ge=0.0, le=1.0)
    input_sequence: int = Field(default=0, ge=0)
    speech_active: bool = False


def pcm_input_level(frame: AudioFrame) -> float:
    """Normalized microphone RMS for the HUD; never retain the audio samples."""
    if len(frame.pcm_s16le) % 2:
        raise ValueError("PCM must contain complete 16-bit samples")
    count = len(frame.pcm_s16le) // 2
    energy = sum(sample[0] ** 2 for sample in struct.iter_unpack("<h", frame.pcm_s16le))
    linear_level = min(1.0, math.sqrt(energy / count) / 32768.0 * 6.0)
    # Human loudness perception is closer to logarithmic than linear.  A square-root
    # response keeps quiet but real microphone input visible without changing VAD or
    # retaining any audio data.
    return math.sqrt(linear_level)


class WakeWordDetector(Protocol):
    def score(self, frame: AudioFrame) -> float: ...


class VoiceActivityDetector(Protocol):
    def is_speech(self, frame: AudioFrame) -> bool: ...


class SpeechToText(Protocol):
    def transcribe(self, frames: tuple[AudioFrame, ...]) -> str: ...


class VoicePipeline:
    """Bounded wake/VAD/STT state machine with no microphone or network dependency."""

    def __init__(
        self,
        wake_detector: WakeWordDetector,
        vad: VoiceActivityDetector,
        stt: SpeechToText,
        *,
        wake_threshold: float = 0.75,
        end_silence_frames: int = 5,
        max_capture_frames: int = 1_500,
    ) -> None:
        if not 0.0 <= wake_threshold <= 1.0:
            raise ValueError("wake_threshold must be between 0 and 1")
        if end_silence_frames < 1 or max_capture_frames < end_silence_frames:
            raise ValueError("invalid voice capture limits")
        self._wake_detector = wake_detector
        self.local_responses = LocalResponseRouter()
        self._vad = vad
        self._stt = stt
        self._wake_threshold = wake_threshold
        self._end_silence_frames = end_silence_frames
        self._max_capture_frames = max_capture_frames
        self._frames: list[AudioFrame] = []
        self._silence_frames = 0
        self._wake_confidence = 0.0
        self._diagnostic_frame_count = 0
        self._diagnostic_speech_frame_count = 0
        self._diagnostic_max_wake_confidence = 0.0
        self._diagnostic_wake_detected = False
        self._last_transcript: str | None = None
        self._recognition_reason = "WAITING"
        self._input_level = 0.0
        self._input_sequence = 0
        self._speech_active = False

    @property
    def is_capturing(self) -> bool:
        return bool(self._frames)

    @property
    def diagnostics(self) -> VoicePipelineDiagnostics:
        return VoicePipelineDiagnostics(
            frame_count=self._diagnostic_frame_count,
            speech_frame_count=self._diagnostic_speech_frame_count,
            max_wake_confidence=self._diagnostic_max_wake_confidence,
            wake_detected=self._diagnostic_wake_detected,
            private_conversation=self.local_responses.private,
            last_transcript=None if self.local_responses.private else self._last_transcript,
            recognition_reason=self._recognition_reason,
            input_level=self._input_level,
            input_sequence=self._input_sequence,
            speech_active=self._speech_active,
        )

    def feed(self, frame: AudioFrame) -> VoiceCaptureResult | None:
        self._input_level = pcm_input_level(frame)
        self._input_sequence += 1
        speech = self._vad.is_speech(frame)
        self._speech_active = speech
        self._diagnostic_frame_count += 1
        if speech:
            self._diagnostic_speech_frame_count += 1
        if not self.is_capturing:
            wake_confidence = self._wake_detector.score(frame)
            self._diagnostic_max_wake_confidence = max(
                self._diagnostic_max_wake_confidence,
                wake_confidence,
            )
            if not speech or wake_confidence < self._wake_threshold:
                return None
            self._frames.append(frame)
            self._wake_confidence = wake_confidence
            self._diagnostic_wake_detected = True
            self._last_transcript = None
            self._recognition_reason = "LISTENING"
            return None

        self._frames.append(frame)
        self._silence_frames = 0 if speech else self._silence_frames + 1
        if len(self._frames) >= self._max_capture_frames:
            return self._finish(
                CaptureStatus.ABORTED,
                transcript=None,
                reason="MAX_CAPTURE_FRAMES_EXCEEDED",
            )
        if self._silence_frames < self._end_silence_frames:
            return None

        captured = tuple(self._frames[: -self._silence_frames])
        self._recognition_reason = "TRANSCRIBING"
        try:
            transcript = self._stt.transcribe(captured).strip()
        except Exception:
            return self._finish(
                CaptureStatus.ABORTED,
                transcript=None,
                reason="STT_FAILED",
            )
        if not transcript:
            return self._finish(
                CaptureStatus.ABORTED,
                transcript=None,
                reason="EMPTY_TRANSCRIPT",
            )
        return self._finish(
            CaptureStatus.TRANSCRIBED,
            transcript=transcript,
            reason="UTTERANCE_COMPLETE",
        )

    def cancel(self, *, reset_diagnostics: bool = True) -> None:
        self._reset()
        if reset_diagnostics:
            self._reset_diagnostics()

    def _finish(
        self,
        status: CaptureStatus,
        *,
        transcript: str | None,
        reason: str,
    ) -> VoiceCaptureResult:
        result = VoiceCaptureResult(
            status=status,
            transcript=transcript,
            wake_confidence=self._wake_confidence,
            frame_count=len(self._frames),
            reason=reason,
        )
        self._reset()
        self._reset_diagnostics()
        self._last_transcript = (
            None if transcript is None or self.local_responses.private
            or contains_private_request(transcript)
            else _visible_transcript(transcript)
        )
        self._recognition_reason = "COMMAND_RECOGNIZED" if transcript is not None else reason
        return result

    def _reset(self) -> None:
        self._frames.clear()
        self._silence_frames = 0
        self._wake_confidence = 0.0

    def _reset_diagnostics(self) -> None:
        self._diagnostic_frame_count = 0
        self._diagnostic_speech_frame_count = 0
        self._diagnostic_max_wake_confidence = 0.0
        self._diagnostic_wake_detected = False
        self._speech_active = False


_KOREAN_WAKE_PREFIX = re.compile(
    r"^\s*\uc2a4\s*\ud0ac\s*\ub77c(?:\uc57c)?"
    r"(?=$|[\s,\uff0c.!?\u2026:;~\-])"
    r"[\s,\uff0c.!?\u2026:;~\-]*(.*)$",
    re.DOTALL,
)
_LOCAL_STOP_PHRASES = frozenset(
    {
        "\uba48\ucdb0",
        "\ucde8\uc18c",
        "\uc911\uc9c0",
        "\uc2a4\ud0ac\ub77c \uc2a4\ud1b1",
        "\uc2a4\ud0ac\ub77c \uba48\ucdb0",
    }
)


class KoreanWakeVoicePipeline:
    """Transcribe complete utterances and route only Korean wake-word commands.

    Unlike a frame-scoring wake model, Whisper needs a complete speech segment.  This
    pipeline therefore performs VAD first, transcribes once at the end of the segment,
    and then checks the Korean wake prefix.  A wake-only utterance arms the following
    utterance for a bounded time, so a wake word and command may be spoken either
    together or with a short pause between them.
    """

    def __init__(
        self,
        vad: VoiceActivityDetector,
        stt: SpeechToText,
        *,
        end_silence_frames: int = 5,
        max_capture_frames: int = 1_500,
        armed_timeout_frames: int = 125,
        start_speech_frames: int = 2,
        prepare_during_pause: bool = False,
        preview_skills: Callable[[str], object] | None = None,
    ) -> None:
        if (
            end_silence_frames < 1
            or max_capture_frames < end_silence_frames
            or armed_timeout_frames < end_silence_frames
            or not 2 <= start_speech_frames <= 10
        ):
            raise ValueError("invalid Korean voice capture limits")
        self._vad = vad
        self._stt = stt
        self._end_silence_frames = end_silence_frames
        self._max_capture_frames = max_capture_frames
        self._armed_timeout_frames = armed_timeout_frames
        self._start_speech_frames = start_speech_frames
        self._prepare_during_pause = prepare_during_pause
        self._preview_skills = preview_skills
        self.local_responses = LocalResponseRouter()
        self._prefix_samples = 0
        self._stt_lock = Lock()
        self._preview: tuple[tuple[AudioFrame, ...], Future[str]] | None = None
        self._speech_start: list[AudioFrame] = []
        self._pre_roll: deque[AudioFrame] = deque(maxlen=4)
        self._frames: list[AudioFrame] = []
        self._silence_frames = 0
        self._armed_remaining = 0
        self._diagnostic_frame_count = 0
        self._diagnostic_speech_frame_count = 0
        self._diagnostic_max_wake_confidence = 0.0
        self._diagnostic_wake_detected = False
        self._last_transcript: str | None = None
        self._recognition_reason = "WAITING"
        self._input_level = 0.0
        self._input_sequence = 0
        self._speech_active = False
        self._review_active = False

    @property
    def is_capturing(self) -> bool:
        return bool(self._frames)

    @property
    def diagnostics(self) -> VoicePipelineDiagnostics:
        return VoicePipelineDiagnostics(
            frame_count=self._diagnostic_frame_count,
            speech_frame_count=self._diagnostic_speech_frame_count,
            max_wake_confidence=self._diagnostic_max_wake_confidence,
            wake_detected=self._diagnostic_wake_detected,
            private_conversation=self.local_responses.private,
            last_transcript=None if self.local_responses.private else self._last_transcript,
            recognition_reason=self._recognition_reason,
            input_level=self._input_level,
            input_sequence=self._input_sequence,
            speech_active=self._speech_active,
        )

    def feed(self, frame: AudioFrame) -> VoiceCaptureResult | None:
        self._input_level = pcm_input_level(frame)
        self._input_sequence += 1
        if frame.sample_rate != 16_000 or frame.channels != 1:
            raise ValueError("Korean voice recognition requires mono 16 kHz PCM")
        speech = self._vad.is_speech(frame)
        self._speech_active = speech
        self._diagnostic_frame_count += 1
        if speech:
            self._diagnostic_speech_frame_count += 1

        if self._armed_remaining and not self._frames:
            self._armed_remaining -= 1

        if not self._frames:
            if speech:
                self._speech_start.append(frame)
                if len(self._speech_start) >= self._start_speech_frames:
                    self._frames.extend(self._pre_roll)
                    self._frames.extend(self._speech_start)
                    self._speech_start.clear()
                    self._pre_roll.clear()
                    self._silence_frames = 0
                    self._last_transcript = None
                    self._recognition_reason = "LISTENING"
            else:
                self._pre_roll.extend(self._speech_start)
                self._speech_start.clear()
                self._pre_roll.append(frame)
            if not speech and self._armed_remaining == 0:
                self._diagnostic_wake_detected = False
            return None

        self._frames.append(frame)
        self._silence_frames = 0 if speech else self._silence_frames + 1
        if len(self._frames) >= self._max_capture_frames:
            return self._complete_utterance(tuple(self._frames), "MAX_CAPTURE_FRAMES")
        self._prefix_samples += len(frame.pcm_s16le) // 2
        early_prefix = (
            self._preview_skills is not None
            and speech
            and self._preview is None
            and self._prefix_samples >= 16_000
        )
        if (
            self._prepare_during_pause
            and (early_prefix or self._silence_frames == 6)
            and (
                self._end_silence_frames > 6 and (self._preview is None or self._preview[1].done())
            )
        ):
            prefix = tuple(self._frames)
            result: Future[str] = Future()
            self._preview = prefix, result
            Thread(
                target=self._prepare_transcript,
                args=(prefix, result, self._armed_remaining > 0),
                daemon=True,
            ).start()
        if self._silence_frames < self._end_silence_frames:
            if self._silence_frames >= 9 and self._preview is not None:
                prefix, result = self._preview
                if (
                    len(prefix) == len(self._frames) - self._silence_frames + 6
                    and result.done()
                    and result.exception() is None
                ):
                    wake, command = _split_korean_wake_command(result.result())
                    if (wake or self._armed_remaining) and parse_volume_command(command) == (
                        "audio.volume.read", None,
                    ):
                        return self._complete_utterance(prefix, "UTTERANCE_COMPLETE")
            return None
        # The energy gate can label a quiet final syllable as silence.
        # Preserve weak tail syllables without extending the endpoint wait.
        trailing_frames_to_trim = max(0, self._silence_frames - 6)
        spoken = tuple(self._frames[: len(self._frames) - trailing_frames_to_trim])
        return self._complete_utterance(spoken, "UTTERANCE_COMPLETE")

    def cancel(self, *, reset_diagnostics: bool = True) -> None:
        self._reset_utterance()
        self._armed_remaining = 0
        if reset_diagnostics:
            self._reset_diagnostics()
            self._last_transcript = None
            self._recognition_reason = "WAITING"

    def set_review_active(self, active: bool) -> None:
        if type(active) is not bool:
            raise TypeError("active must be a boolean")
        if active == self._review_active:
            return
        self._reset_utterance()
        self._armed_remaining = 0
        self._last_transcript = None
        self._recognition_reason = "REVIEW_WAITING" if active else "WAITING"
        self._review_active = active

    def _complete_utterance(
        self,
        frames: tuple[AudioFrame, ...],
        completion_reason: str,
    ) -> VoiceCaptureResult | None:
        preview, self._preview = self._preview, None
        was_armed = self._armed_remaining > 0
        frame_count = len(self._frames)
        self._reset_utterance()
        self._recognition_reason = "TRANSCRIBING"
        try:
            if preview is not None and preview[0] == frames:
                transcript = preview[1].result().strip()
            else:
                with self._stt_lock:
                    transcript = self._stt.transcribe(frames).strip()
        except Exception:
            self._recognition_reason = "STT_FAILED"
            if was_armed:
                self._armed_remaining = 0
                return self._result(
                    CaptureStatus.ABORTED,
                    None,
                    frame_count,
                    "STT_FAILED",
                )
            self._reset_diagnostics()
            return None
        self._last_transcript = (
            None if self.local_responses.private or contains_private_request(transcript)
            else _visible_transcript(transcript)
        )
        if not transcript:
            self._recognition_reason = "EMPTY_TRANSCRIPT"
            if was_armed:
                self._armed_remaining = 0
                return self._result(
                    CaptureStatus.ABORTED,
                    None,
                    frame_count,
                    "EMPTY_TRANSCRIPT",
                )
            self._reset_diagnostics()
            return None

        wake_found, command = _split_korean_wake_command(transcript)
        if (wake_found or was_armed) and re.fullmatch(
            r"(?:볼륨|음량)(?:을)?(?:\s+.{1,40})?\s*취소",
            _normalize_local_phrase(command if wake_found else transcript),
        ):
            self._armed_remaining = 0
            self._recognition_reason = "LOCAL_STOP_RECOGNIZED"
            return self._result(CaptureStatus.TRANSCRIBED, "취소", frame_count, completion_reason)
        if getattr(self, "_review_active", False) and parse_review_response(transcript) is not None:
            self._armed_remaining = 0
            self._recognition_reason = "REVIEW_RESPONSE_RECOGNIZED"
            return self._result(
                CaptureStatus.TRANSCRIBED,
                transcript,
                frame_count,
                completion_reason,
            )
        if was_armed:
            self._armed_remaining = 0
            if wake_found and not command:
                self._recognition_reason = "WAKE_WORD_DETECTED"
                self._arm()
                return None
            self._recognition_reason = "COMMAND_RECOGNIZED"
            return self._result(
                CaptureStatus.TRANSCRIBED,
                command if wake_found else transcript,
                frame_count,
                completion_reason,
            )
        if _normalize_local_phrase(transcript) in _LOCAL_STOP_PHRASES:
            self._recognition_reason = "LOCAL_STOP_RECOGNIZED"
            return self._result(
                CaptureStatus.TRANSCRIBED,
                transcript,
                frame_count,
                completion_reason,
            )
        if not wake_found:
            if not self._review_active and self.local_responses.followup(transcript) is not None:
                self._recognition_reason = "LOCAL_FOLLOWUP"
                self._reset_diagnostics()
                return VoiceCaptureResult(
                    status=CaptureStatus.TRANSCRIBED,
                    transcript=transcript,
                    wake_confidence=0.0,
                    frame_count=frame_count,
                    reason="LOCAL_FOLLOWUP",
                )
            self._recognition_reason = "WAKE_WORD_NOT_FOUND"
            self._reset_diagnostics()
            return None
        if not command:
            self._recognition_reason = "WAKE_WORD_DETECTED"
            self._arm()
            return None
        self._recognition_reason = "COMMAND_RECOGNIZED"
        return self._result(
            CaptureStatus.TRANSCRIBED,
            command,
            frame_count,
            completion_reason,
        )

    def _prepare_transcript(
        self,
        frames: tuple[AudioFrame, ...],
        result: Future[str],
        armed: bool,
    ) -> None:
        try:
            with self._stt_lock:
                transcript = self._stt.transcribe(frames)
        except Exception as error:
            result.set_exception(error)
            return
        result.set_result(transcript)
        wake, command = _split_korean_wake_command(transcript)
        if (
            (wake or armed) and self._preview_skills and not self.local_responses.private
            and not contains_private_request(command) and is_volume_request(command)
        ):
            try:
                self._preview_skills(command)
            except Exception:
                # A speculative lookup must never interrupt final recognition.
                return

    def _arm(self) -> None:
        self._armed_remaining = self._armed_timeout_frames
        self._diagnostic_max_wake_confidence = 1.0
        self._diagnostic_wake_detected = True

    def _result(
        self,
        status: CaptureStatus,
        transcript: str | None,
        frame_count: int,
        reason: str,
    ) -> VoiceCaptureResult:
        result = VoiceCaptureResult(
            status=status,
            transcript=transcript,
            wake_confidence=1.0,
            frame_count=frame_count,
            reason=reason,
        )
        self._reset_diagnostics()
        return result

    def _reset_utterance(self) -> None:
        self._preview = None
        self._prefix_samples = 0
        self._speech_start.clear()
        self._pre_roll.clear()
        self._frames.clear()
        self._silence_frames = 0

    def _reset_diagnostics(self) -> None:
        self._diagnostic_frame_count = 0
        self._diagnostic_speech_frame_count = 0
        self._diagnostic_max_wake_confidence = 0.0
        self._diagnostic_wake_detected = False
        self._speech_active = False


def _split_korean_wake_command(transcript: str) -> tuple[bool, str]:
    normalized = unicodedata.normalize("NFKC", transcript).strip()
    match = _KOREAN_WAKE_PREFIX.fullmatch(normalized)
    if match is not None:
        return True, match.group(1).strip()
    # Whisper can transcribe the wake word as two ordinary Korean words.
    # Accept this variant only before a complete read-only volume query.
    variant = re.fullmatch(r"스킬\s+나[.,!?]\s*(.+)", normalized)
    if variant and parse_volume_command(variant[1]) == ("audio.volume.read", None):
        return True, variant[1]
    return False, normalized


def _normalize_local_phrase(transcript: str) -> str:
    normalized = unicodedata.normalize("NFKC", transcript).casefold()
    characters = (
        " " if unicodedata.category(character)[0] in {"P", "Z"} else character
        for character in normalized
    )
    return " ".join("".join(characters).split())


def _visible_transcript(transcript: str) -> str | None:
    normalized = unicodedata.normalize("NFKC", transcript).strip()
    visible = "".join(
        character for character in normalized if unicodedata.category(character) not in {"Cc", "Cf"}
    )
    return visible[:200] or None
