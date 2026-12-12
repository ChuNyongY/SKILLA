from __future__ import annotations

import threading
import time
from collections.abc import Iterable

from test_always_on_runtime import (
    BlockingExecutor,
    BlockingPlanner,
    capture,
    runtime_with_executor,
)

from skilla_core import (
    AlwaysOnCapturePump,
    AudioFrame,
    CancellationToken,
    CapturePumpResult,
    CapturePumpStatus,
    CaptureStatus,
    VoiceCaptureResult,
)
from skilla_core.always_on_runtime import RuntimeEventType

FRAME = AudioFrame(pcm_s16le=b"\x00\x00")


class FiniteFrameSource:
    def __init__(self, count: int) -> None:
        self._count = count

    def frames(
        self,
        cancellation: CancellationToken,
        *,
        max_frames: int,
    ) -> Iterable[AudioFrame]:
        for _index in range(min(self._count, max_frames)):
            if cancellation.is_cancelled:
                return
            yield FRAME


class BlockingFrameSource:
    def __init__(self) -> None:
        self.started = threading.Event()

    def frames(
        self,
        cancellation: CancellationToken,
        *,
        max_frames: int,
    ) -> Iterable[AudioFrame]:
        self.started.set()
        for _index in range(max_frames):
            if cancellation.is_cancelled:
                return
            yield FRAME
            time.sleep(0.005)


class ScriptedPipeline:
    def __init__(self, results: list[VoiceCaptureResult | None]) -> None:
        self._results = iter(results)
        self.cancelled = False
        self.feed_count = 0

    def feed(self, frame: AudioFrame) -> VoiceCaptureResult | None:
        del frame
        self.feed_count += 1
        return next(self._results, None)

    def cancel(self) -> None:
        self.cancelled = True


def test_single_capture_pump_delivers_stop_while_planning() -> None:
    planner = BlockingPlanner()
    runtime, _classifier, _planner = runtime_with_executor(
        BlockingExecutor(),
        planner=planner,
    )
    pipeline = ScriptedPipeline([capture("긴 계획"), capture("멈춰")])
    pump = AlwaysOnCapturePump(
        frame_source=FiniteFrameSource(2),
        voice_pipeline=pipeline,
        runtime=runtime,
    )

    result = pump.run(max_frames=2)
    planner.release.set()
    completion = runtime.wait_for_idle(timeout_seconds=1)

    assert result.status is CapturePumpStatus.FRAME_LIMIT_REACHED
    assert result.capture_count == 2
    assert result.tasks_started == 1
    assert result.stops_accepted == 1
    assert result.last_event is not None
    assert result.last_event.event_type is RuntimeEventType.STOP_ACCEPTED
    assert completion is not None
    assert completion.reason == "PLANNING_CANCELLED"
    assert pipeline.cancelled


def test_request_stop_ends_active_capture_loop() -> None:
    runtime, _classifier, _planner = runtime_with_executor(BlockingExecutor())
    source = BlockingFrameSource()
    pipeline = ScriptedPipeline([])
    pump = AlwaysOnCapturePump(
        frame_source=source,
        voice_pipeline=pipeline,
        runtime=runtime,
    )
    results: list[CapturePumpResult] = []
    worker = threading.Thread(target=lambda: results.append(pump.run(max_frames=500)))
    worker.start()
    assert source.started.wait(timeout=1)

    assert pump.request_stop()
    worker.join(timeout=1)

    assert not worker.is_alive()
    assert len(results) == 1
    result = results[0]
    assert result.status is CapturePumpStatus.STOPPED
    assert pipeline.cancelled
    assert not pump.is_running


def test_eight_hour_equivalent_idle_frame_window_completes_without_task() -> None:
    eight_hours_at_80_ms = 8 * 60 * 60 * 1_000 // 80
    runtime, _classifier, _planner = runtime_with_executor(BlockingExecutor())
    pipeline = ScriptedPipeline([])
    pump = AlwaysOnCapturePump(
        frame_source=FiniteFrameSource(eight_hours_at_80_ms),
        voice_pipeline=pipeline,
        runtime=runtime,
    )

    result = pump.run(max_frames=eight_hours_at_80_ms)

    assert result.status is CapturePumpStatus.FRAME_LIMIT_REACHED
    assert result.frame_count == eight_hours_at_80_ms
    assert result.capture_count == 0
    assert result.tasks_started == 0
    assert result.stops_accepted == 0
    assert result.busy_ignored == 0
    assert not pump.is_running
    assert pipeline.cancelled


def test_feedback_playback_and_tail_are_not_sent_to_stt_or_runtime() -> None:
    runtime, _classifier, _planner = runtime_with_executor(BlockingExecutor())
    pipeline = ScriptedPipeline([capture("스킬라 자체 안내 음성")])
    states = iter((True, True, False, False, False))
    pump = AlwaysOnCapturePump(
        frame_source=FiniteFrameSource(5),
        voice_pipeline=pipeline,
        runtime=runtime,
        feedback_active_provider=lambda: next(states, False),
        feedback_cooldown_frames=3,
    )

    result = pump.run(max_frames=5)

    assert result.status is CapturePumpStatus.FRAME_LIMIT_REACHED
    assert result.capture_count == 0
    assert result.tasks_started == 0
    assert pipeline.feed_count == 0
    assert pipeline.cancelled


def test_aborted_capture_is_forwarded_without_transcript_retention() -> None:
    runtime, _classifier, _planner = runtime_with_executor(BlockingExecutor())
    aborted = VoiceCaptureResult(
        status=CaptureStatus.ABORTED,
        transcript=None,
        wake_confidence=0.8,
        frame_count=3,
        reason="STT_FAILED",
    )
    pump = AlwaysOnCapturePump(
        frame_source=FiniteFrameSource(1),
        voice_pipeline=ScriptedPipeline([aborted]),
        runtime=runtime,
    )

    result = pump.run(max_frames=1)
    completed = runtime.wait_for_idle(timeout_seconds=1)

    assert result.capture_count == 1
    assert completed is not None
    assert completed.event_type is RuntimeEventType.FAILED
    assert "transcript" not in result.model_dump_json()


def test_immediate_duplicate_command_is_not_submitted_twice() -> None:
    planner = BlockingPlanner()
    runtime, _classifier, _planner = runtime_with_executor(
        BlockingExecutor(),
        planner=planner,
    )
    pipeline = ScriptedPipeline(
        [capture("시스템 정보 확인"), None, capture("  시스템  정보 확인  ")]
    )
    pump = AlwaysOnCapturePump(
        frame_source=FiniteFrameSource(3),
        voice_pipeline=pipeline,
        runtime=runtime,
    )

    result = pump.run(max_frames=3)
    planner.release.set()
    runtime.wait_for_idle(timeout_seconds=1)

    assert result.capture_count == 2
    assert result.tasks_started == 1
    assert result.duplicate_ignored == 1
    assert result.status is CapturePumpStatus.FRAME_LIMIT_REACHED


def test_repeated_command_can_run_again_after_completion() -> None:
    planner = BlockingPlanner()
    planner.release.set()
    runtime, _, _ = runtime_with_executor(BlockingExecutor(), planner=planner)
    pipeline = ScriptedPipeline([capture("스킬라 자기소개해 봐")] * 2)

    class WaitForCompletionSource:
        def frames(
            self, cancellation: CancellationToken, *, max_frames: int,
        ) -> Iterable[AudioFrame]:
            yield FRAME
            assert runtime.wait_for_idle(timeout_seconds=2) is not None
            yield FRAME

    result = AlwaysOnCapturePump(
        frame_source=WaitForCompletionSource(),
        voice_pipeline=pipeline,
        runtime=runtime,
    ).run(max_frames=2)
    runtime.close()

    assert result.tasks_started == 2
    assert result.duplicate_ignored == 0
