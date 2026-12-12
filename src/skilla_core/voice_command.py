from __future__ import annotations

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from .cancellation import CancellationToken
from .intent import GateResult, GateRoute, InputSource, IntentEvidence, IntentGate
from .local_responses import LocalResponse, LocalResponseRouter
from .models import Plan
from .voice import CaptureStatus, VoiceCaptureResult


class VoiceCommandStatus(StrEnum):
    CAPTURE_ABORTED = "CAPTURE_ABORTED"
    ROUTED = "ROUTED"
    RESPONSE_READY = "RESPONSE_READY"
    PLAN_READY = "PLAN_READY"
    FAILED = "FAILED"


@dataclass(frozen=True, repr=False)
class VoiceCommandDecision:
    status: VoiceCommandStatus
    reason: str
    gate: GateResult | None = None
    plan: Plan | None = None
    local_response: LocalResponse | None = None


class EvidenceClassifier(Protocol):
    def classify(
        self,
        transcript: str,
        *,
        wake_confidence: float,
        explicit_wake_word: bool,
        source: InputSource = "MIC",
    ) -> IntentEvidence: ...


class CommandPlanner(Protocol):
    def plan(
        self,
        goal: str,
        *,
        trusted_context: Mapping[str, object] | None = None,
        untrusted_context: str | None = None,
    ) -> Plan: ...


class VoiceCommandCoordinator:
    """Route a completed voice capture without acquiring execution authority."""

    def __init__(
        self,
        classifier: EvidenceClassifier,
        planner: CommandPlanner,
        cancellation: CancellationToken,
        *,
        gate: IntentGate | None = None,
        local_response_router: LocalResponseRouter | None = None,
    ) -> None:
        self._classifier = classifier
        self._planner = planner
        self._cancellation = cancellation
        self._gate = gate or IntentGate()
        self._local_response_router = local_response_router or LocalResponseRouter()

    def process(
        self,
        capture: VoiceCaptureResult,
        *,
        task_active: bool,
        trusted_context: Mapping[str, object] | None = None,
    ) -> VoiceCommandDecision:
        if capture.status is CaptureStatus.ABORTED:
            return VoiceCommandDecision(
                status=VoiceCommandStatus.CAPTURE_ABORTED,
                reason=capture.reason,
            )
        if capture.status is not CaptureStatus.TRANSCRIBED or not capture.transcript:
            return VoiceCommandDecision(
                status=VoiceCommandStatus.FAILED,
                reason="INVALID_VOICE_CAPTURE",
            )
        if capture.reason == "LOCAL_FOLLOWUP":
            router = self._local_response_router
            if not task_active and router.followup(capture.transcript) is not None:
                reply = router.resolve(capture.transcript)
                if reply is not None:
                    return VoiceCommandDecision(
                        status=VoiceCommandStatus.RESPONSE_READY,
                        reason=reply.reason,
                        local_response=reply,
                    )
            return VoiceCommandDecision(
                status=VoiceCommandStatus.ROUTED, reason="LOCAL_FOLLOWUP_EXPIRED",
            )
        return self._process_transcript(
            capture.transcript,
            wake_confidence=capture.wake_confidence,
            explicit_wake_word=True,
            source="MIC",
            task_active=task_active,
            trusted_context=trusted_context,
        )

    def process_text(
        self,
        text: str,
        *,
        task_active: bool,
        trusted_context: Mapping[str, object] | None = None,
    ) -> VoiceCommandDecision:
        """Route explicit local UI text through the same typed planning boundary."""
        try:
            normalized = validate_trusted_text_command(text)
        except ValueError:
            return VoiceCommandDecision(
                status=VoiceCommandStatus.FAILED,
                reason="INVALID_TRUSTED_TEXT",
            )
        return self._process_transcript(
            normalized,
            wake_confidence=1.0,
            explicit_wake_word=False,
            source="TRUSTED_TEXT",
            task_active=task_active,
            trusted_context=trusted_context,
        )

    def _process_transcript(
        self,
        transcript: str,
        *,
        wake_confidence: float,
        explicit_wake_word: bool,
        source: InputSource,
        task_active: bool,
        trusted_context: Mapping[str, object] | None,
    ) -> VoiceCommandDecision:
        local_response = self._local_response_router.resolve(transcript)
        if local_response is not None:
            return VoiceCommandDecision(
                status=VoiceCommandStatus.RESPONSE_READY,
                reason=local_response.reason,
                local_response=local_response,
            )
        try:
            classify_cancellable = getattr(
                self._classifier, "classify_cancellable", None
            )
            if callable(classify_cancellable):
                evidence = classify_cancellable(
                    transcript,
                    wake_confidence=wake_confidence,
                    explicit_wake_word=explicit_wake_word,
                    source=source,
                    cancellation=self._cancellation,
                )
            else:
                evidence = self._classifier.classify(
                    transcript,
                    wake_confidence=wake_confidence,
                    explicit_wake_word=explicit_wake_word,
                    source=source,
                )
            gate_result = self._gate.evaluate(evidence, task_active=task_active)
        except Exception:
            return VoiceCommandDecision(
                status=VoiceCommandStatus.FAILED,
                reason="INTENT_CLASSIFICATION_FAILED",
            )
        if gate_result.route is GateRoute.CANCEL and gate_result.accepted:
            self._cancellation.cancel("LOCAL_STOP")
            return VoiceCommandDecision(
                status=VoiceCommandStatus.ROUTED,
                reason=gate_result.reason,
                gate=gate_result,
            )
        if gate_result.route is not GateRoute.PLAN or not gate_result.accepted:
            return VoiceCommandDecision(
                status=VoiceCommandStatus.ROUTED,
                reason=gate_result.reason,
                gate=gate_result,
            )
        try:
            plan_cancellable = getattr(self._planner, "plan_cancellable", None)
            if callable(plan_cancellable):
                plan = plan_cancellable(
                    evidence.transcript,
                    trusted_context=trusted_context or {},
                    cancellation=self._cancellation,
                )
            else:
                plan = self._planner.plan(
                    evidence.transcript,
                    trusted_context=trusted_context or {},
                )
        except Exception:
            return VoiceCommandDecision(
                status=VoiceCommandStatus.FAILED,
                reason="PLANNING_FAILED",
                gate=gate_result,
            )
        return VoiceCommandDecision(
            status=VoiceCommandStatus.PLAN_READY,
            reason="TYPED_PLAN_READY",
            gate=gate_result,
            plan=plan,
        )


def validate_trusted_text_command(text: str, *, max_characters: int = 2_000) -> str:
    if not isinstance(text, str) or not 1 <= max_characters <= 10_000:
        raise ValueError("invalid trusted text command")
    normalized = text.strip()
    if (
        not normalized
        or len(normalized) > max_characters
        or any(unicodedata.category(character) == "Cc" for character in normalized)
    ):
        raise ValueError("invalid trusted text command")
    return normalized
