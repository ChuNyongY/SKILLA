from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import SecretStr

from skilla_core.approval_broker import ApprovalRequest, ApprovalResponse
from skilla_core.audit import InMemoryAuditSink
from skilla_core.cancellation import CancellationToken
from skilla_core.executor import MockExecutor
from skilla_core.models import Action, Plan, PolicyContext, Postcondition
from skilla_core.product_composition import (
    ProductCapabilityStack,
    ProductLanguageStack,
    ProductRuntimeStack,
    ProductVoiceStack,
    build_product_capability_stack,
    build_product_language_stack,
    build_product_runtime_stack,
    build_product_runtime_stack_from_capabilities,
    build_product_voice_stack,
)
from skilla_core.product_host import load_product_host_config
from skilla_core.skill_runtime import LocalSkillCatalog, SkillAwarePlanner, SkillProposal
from skilla_core.skill_use_recording import (
    CatalogSkillUseRecorder,
    product_model_configuration_sha256,
    product_tool_surface_sha256,
)
from skilla_core.stt_bundle import LoadedSttBundle, SttBundleFiles, SttModelFile
from skilla_core.verifier import PredicateVerifier
from skilla_core.voice import AudioFrame, SpeechToText, VoicePipeline, WakeWordDetector
from skilla_core.wakeword_bundle import LoadedWakeWordBundle

ROOT = Path.cwd().resolve()
CONFIGURATION = load_product_host_config(
    (ROOT / "config" / "product_host.json").resolve(),
    ROOT,
)


class Wake:
    def score(self, _frame: AudioFrame) -> float:
        return 0.0


class Vad:
    def is_speech(self, _frame: AudioFrame) -> bool:
        return False


class Stt:
    def transcribe(self, _frames: tuple[AudioFrame, ...]) -> str:
        return ""


class Source:
    def __init__(self) -> None:
        self.opened = False

    def frames(
        self,
        _cancellation: CancellationToken,
        *,
        max_frames: int,
    ) -> Iterable[AudioFrame]:
        self.opened = True
        return ()


class Transport:
    def __init__(self) -> None:
        self.calls = 0

    def complete(self, _system_prompt: str, _user_prompt: str) -> str:
        self.calls += 1
        raise AssertionError("language stack construction must not call NIM")


class StaticTransport:
    def __init__(self, response: str) -> None:
        self.response = response
        self.calls = 0

    def complete(self, _system_prompt: str, _user_prompt: str) -> str:
        self.calls += 1
        return self.response


class AlwaysWake:
    def score(self, _frame: AudioFrame) -> float:
        return 1.0


class SequencedVad:
    def __init__(self) -> None:
        self.calls = 0

    def is_speech(self, _frame: AudioFrame) -> bool:
        self.calls += 1
        return self.calls <= 2


class FixedStt:
    def transcribe(self, _frames: tuple[AudioFrame, ...]) -> str:
        return "스킬라 시스템 정보 확인"


class FiniteSource:
    def frames(
        self,
        _cancellation: CancellationToken,
        *,
        max_frames: int,
    ) -> Iterable[AudioFrame]:
        for _index in range(min(max_frames, 7)):
            yield AudioFrame(pcm_s16le=b"\0\0" * 16)


class NoApproval:
    def request(self, _approval: ApprovalRequest) -> ApprovalResponse:
        raise AssertionError("GREEN action must not request approval")


def wake_bundle(tmp_path: Path) -> LoadedWakeWordBundle:
    model = tmp_path / "model.onnx"
    model.write_bytes(b"fixture")
    return LoadedWakeWordBundle(
        wakeword_key="hey_jarvis",
        wakeword_path=model,
        wakeword_sha256="a" * 64,
        melspectrogram_path=model,
        melspectrogram_sha256="b" * 64,
        embedding_path=model,
        embedding_sha256="c" * 64,
    )


def stt_bundle(tmp_path: Path) -> LoadedSttBundle:
    def specification(name: str) -> SttModelFile:
        return SttModelFile(path=name, sha256="d" * 64, size=1)

    return LoadedSttBundle(
        root=tmp_path,
        source_repository="fixture/model",
        source_revision="e" * 40,
        files=SttBundleFiles.model_validate(
            {
                "config.json": specification("config.json"),
                "model.bin": specification("model.bin"),
                "tokenizer.json": specification("tokenizer.json"),
                "vocabulary.txt": specification("vocabulary.txt"),
            }
        ),
    )


def test_voice_stack_builds_verified_components_without_opening_source(
    tmp_path: Path,
) -> None:
    source = Source()
    observed: dict[str, object] = {}

    def load_wake(path: Path) -> LoadedWakeWordBundle:
        observed["wake_path"] = path
        return wake_bundle(tmp_path)

    def load_stt(path: Path) -> LoadedSttBundle:
        observed["stt_path"] = path
        return stt_bundle(tmp_path)

    def make_vad(*, rms_threshold: int) -> Vad:
        observed["rms"] = rms_threshold
        return Vad()

    def make_source(
        *, device: int | None, frame_ms: int, queue_capacity: int
    ) -> Source:
        observed["frame"] = (device, frame_ms, queue_capacity)
        return source

    stack = build_product_voice_stack(
        CONFIGURATION,
        wake_bundle_loader=load_wake,
        stt_bundle_loader=load_stt,
        wake_factory=lambda _bundle: Wake(),
        stt_factory=lambda _bundle: Stt(),
        vad_factory=make_vad,
        frame_source_factory=make_source,
    )

    assert isinstance(stack, ProductVoiceStack)
    assert stack.frame_source is source
    assert not source.opened
    assert observed == {
        "stt_path": CONFIGURATION.stt_manifest,
        "rms": 55,
        "frame": (1, 40, 256),
    }
    assert CONFIGURATION.settings.end_silence_frames == 20
    assert CONFIGURATION.settings.start_speech_frames == 3
    assert CONFIGURATION.settings.hud_poll_interval_ms == 100


def test_stt_bundle_failure_prevents_all_runtime_component_construction() -> None:
    calls: list[str] = []

    def fail_stt(_path: Path) -> LoadedSttBundle:
        raise ValueError("bundle invalid")

    def unexpected_wake_loader(_path: Path) -> LoadedWakeWordBundle:
        calls.append("wake-loader")
        raise AssertionError("wake loader must not run")

    def unexpected_wake_factory(bundle: LoadedWakeWordBundle) -> WakeWordDetector:
        del bundle
        calls.append("wake")
        raise AssertionError("wake factory must not run")

    def unexpected_stt_model(bundle: LoadedSttBundle) -> SpeechToText:
        del bundle
        calls.append("stt-model")
        raise AssertionError("STT factory must not run")

    def unexpected_vad(*, rms_threshold: int) -> Vad:
        calls.append(f"vad-{rms_threshold}")
        raise AssertionError("VAD factory must not run")

    def unexpected_source(
        *, device: int | None, frame_ms: int, queue_capacity: int
    ) -> Source:
        calls.append(f"source-{device}-{frame_ms}-{queue_capacity}")
        raise AssertionError("source factory must not run")

    with pytest.raises(ValueError, match="bundle invalid"):
        build_product_voice_stack(
            CONFIGURATION,
            wake_bundle_loader=unexpected_wake_loader,
            stt_bundle_loader=fail_stt,
            wake_factory=unexpected_wake_factory,
            stt_factory=unexpected_stt_model,
            vad_factory=unexpected_vad,
            frame_source_factory=unexpected_source,
        )
    assert calls == []


def test_language_stack_binds_two_typed_clients_without_network_request() -> None:
    secret = SecretStr("nvapi-abcdefghijklmnopqrstuvwxyz")
    transports: list[Transport] = []
    bindings: list[tuple[SecretStr, str]] = []

    def make_transport(api_key: SecretStr, model: str) -> Transport:
        bindings.append((api_key, model))
        transport = Transport()
        transports.append(transport)
        return transport

    stack = build_product_language_stack(
        CONFIGURATION,
        secret,
        transport_factory=make_transport,
    )

    assert isinstance(stack, ProductLanguageStack)
    assert len(transports) == 2
    assert all(transport.calls == 0 for transport in transports)
    assert bindings == [
        (secret, "z-ai/glm-5.3-flash"),
        (secret, "z-ai/glm-5.3-flash"),
    ]
    assert "nvapi" not in repr(stack)


def test_capability_stack_narrows_registry_to_exact_verified_routes() -> None:
    executor = MockExecutor({"system.info.read": lambda _action: {"safe": True}})
    verifier = PredicateVerifier()

    stack = build_product_capability_stack(
        {"system.info.read": executor},
        {"system.info.read": verifier},
    )

    assert isinstance(stack, ProductCapabilityStack)
    assert [item.capability_id for item in stack.registry.list()] == ["system.info.read"]
    assert stack.registry.get("file.list") is None
    selected = Action(
        capability_id="system.info.read",
        purpose="verify narrowed route",
        expected_postconditions=(Postcondition(predicate="execution.success"),),
    )
    execution = stack.executor.execute(selected)
    assert execution.success
    assert stack.verifier.verify(selected, execution).success


@pytest.mark.parametrize(
    ("executors", "verifiers", "reason"),
    [
        ({}, {}, "must not be empty"),
        ({"system.info.read": MockExecutor()}, {}, "must not be empty"),
        (
            {"system.info.read": MockExecutor()},
            {"file.list": PredicateVerifier()},
            "must match",
        ),
        (
            {"unknown.capability": MockExecutor()},
            {"unknown.capability": PredicateVerifier()},
            "not registered",
        ),
    ],
)
def test_capability_stack_rejects_incomplete_or_unknown_routes(
    executors: dict[str, object],
    verifiers: dict[str, object],
    reason: str,
) -> None:
    with pytest.raises(ValueError, match=reason):
        build_product_capability_stack(
            executors,  # type: ignore[arg-type]
            verifiers,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    ("executors", "verifiers"),
    [
        ({"system.info.read": object()}, {"system.info.read": PredicateVerifier()}),
        ({"system.info.read": MockExecutor()}, {"system.info.read": object()}),
    ],
)
def test_capability_stack_rejects_invalid_delegate_shapes(
    executors: dict[str, object],
    verifiers: dict[str, object],
) -> None:
    with pytest.raises(ValueError, match="invalid product capability route"):
        build_product_capability_stack(
            executors,  # type: ignore[arg-type]
            verifiers,  # type: ignore[arg-type]
        )


def test_korean_meeting_followup_is_local_and_single_use() -> None:
    from skilla_core.voice import KoreanWakeVoicePipeline

    utterances = iter((
        "스킬라, 교수님 면담이 걱정돼", "볼륨 50으로", "첫마디가 제일 걱정이야", "첫마디",
        "그다음엔 뭐라고 해?", "그다음은?",
        "스킬라 개인 대화 시작", "스킬라 내 사적인 이야기", "스킬라 볼륨 50으로",
        "스킬라 개인 대화 종료",
        "스킬라 개인 대화 시작, 교수님 면담이 걱정돼",
        "첫마디가 고민이야", "스킬라 개인 대화 종료 말고 계속해",
        "스킬라 비공개 대화 종료",
        "스킬라 우리끼리 얘기하자", "교수님 면담이 걱정돼", "긴장돼",
        "개인 대화 종료", "볼륨 50으로", "스킬라 유튜브 실행해 줘",
        "스킬라 개인 대화 종료", "교수님 면담이 걱정돼",
    ))

    class Speech:
        def transcribe(self, frames: tuple[AudioFrame, ...]) -> str:
            return next(utterances)

    class Gate:
        def is_speech(self, frame: AudioFrame) -> bool:
            return frame.pcm_s16le == b"AA"

    transport = Transport()
    pipeline = KoreanWakeVoicePipeline(Gate(), Speech(), end_silence_frames=1)
    stack = build_product_runtime_stack(
        ProductVoiceStack(frame_source=Source(), pipeline=pipeline),
        build_product_language_stack(
            CONFIGURATION, SecretStr("fixture"), transport_factory=lambda *_: transport,
        ),
        executor=MockExecutor({}),
        verifier=PredicateVerifier(),
        audit=InMemoryAuditSink(),
        approval_presenter=NoApproval(),
        policy_context_provider=lambda _: pytest.fail("unexpected action"),
    )
    for reason in (
        "MEETING", None, "MEETING_OPENING", None, "MEETING_NEXT", None,
        "PRIVATE_START", "PRIVATE_UNKNOWN", "PRIVATE_UNKNOWN", "PRIVATE_END",
        "MEETING", "MEETING_OPENING", "PRIVATE_UNKNOWN", "PRIVATE_END",
        "PRIVATE_START", "MEETING", "MEETING_OPENING", None, None,
        "PRIVATE_UNKNOWN", "PRIVATE_END", None,
    ):
        for _ in range(2):
            assert pipeline.feed(AudioFrame(pcm_s16le=b"AA")) is None
        capture = pipeline.feed(AudioFrame(pcm_s16le=b"SS"))
        if reason is None:
            assert capture is None
            continue
        assert capture is not None
        if "개인 대화" in (capture.transcript or ""):
            assert pipeline.diagnostics.last_transcript is None
        stack.runtime.submit_capture(capture)
        event = stack.runtime.wait_for_idle(timeout_seconds=2)
        assert event and event.reason == reason
        assert event.completed_actions == 0
        if reason in {"PRIVATE_START", "PRIVATE_UNKNOWN"}:
            assert pipeline.diagnostics.private_conversation
            assert pipeline.diagnostics.last_transcript is None
    assert not pipeline.diagnostics.private_conversation
    assert transport.calls == 0


def test_runtime_stack_executes_one_closed_loop_without_external_effects() -> None:
    action = Action(
        action_id=uuid4(),
        capability_id="system.info.read",
        purpose="read fixture system info",
        target_identity="fixture-machine",
        expected_postconditions=(Postcondition(predicate="execution.success"),),
    )
    plan = Plan(goal="fixture", steps=(action,))
    intent_response = (
        '{"intent_class":"COMMAND","addressed_confidence":0.99,'
        '"intent_confidence":0.99,"target_confidence":0.99,'
        '"quoted_command":false,"negated_command":false,"hypothetical":false}'
    )
    responses = [StaticTransport(intent_response), StaticTransport(plan.model_dump_json())]

    def make_transport(api_key: SecretStr, model: str) -> StaticTransport:
        del api_key, model
        return responses.pop(0)

    executor = MockExecutor({"system.info.read": lambda _action: {"fixture": True}})
    capabilities = build_product_capability_stack(
        {"system.info.read": executor},
        {"system.info.read": PredicateVerifier()},
    )
    language = build_product_language_stack(
        CONFIGURATION,
        SecretStr("nvapi-abcdefghijklmnopqrstuvwxyz"),
        registry=capabilities.registry,
        transport_factory=make_transport,
    )
    voice = ProductVoiceStack(
        frame_source=FiniteSource(),
        pipeline=VoicePipeline(
            AlwaysWake(),
            SequencedVad(),
            FixedStt(),
            end_silence_frames=5,
        ),
    )
    audit = InMemoryAuditSink()
    stack = build_product_runtime_stack_from_capabilities(
        voice,
        language,
        capabilities,
        audit=audit,
        approval_presenter=NoApproval(),
        policy_context_provider=lambda _action: PolicyContext(
            addressed_confidence=0.99,
            intent_confidence=0.99,
            target_confidence=0.99,
            target_matches_plan=True,
        ),
        approval_secret=b"a" * 32,
    )

    assert isinstance(stack, ProductRuntimeStack)
    assert not stack.capture_pump.is_running
    pump_result = stack.capture_pump.run(max_frames=20)
    completed = stack.runtime.wait_for_idle(timeout_seconds=1)

    assert pump_result.tasks_started == 1
    assert completed is not None and completed.reason == "ALL_ACTIONS_VERIFIED"
    assert len(executor.calls) == 1
    assert audit.of_type("TASK_FINISHED")
    displayed_result = stack.runtime.status_snapshot().result
    assert displayed_result is not None
    assert displayed_result.capability_id == "system.info.read"
    assert displayed_result.title == "확인된 컴퓨터 시스템 정보"


def test_product_runtime_records_exact_selected_skill_use(tmp_path: Path) -> None:
    action = Action(
        capability_id="system.info.read",
        purpose="read fixture system info",
        expected_postconditions=(Postcondition(predicate="execution.success"),),
    )
    plan = Plan(goal="스킬라 시스템 정보 확인", steps=(action,))
    intent_response = (
        '{"intent_class":"COMMAND","addressed_confidence":0.99,'
        '"intent_confidence":0.99,"target_confidence":0.99,'
        '"quoted_command":false,"negated_command":false,"hypothetical":false}'
    )
    responses = [StaticTransport(intent_response), StaticTransport(plan.model_dump_json())]

    def make_transport(api_key: SecretStr, model: str) -> StaticTransport:
        del api_key, model
        return responses.pop(0)

    executor = MockExecutor({"system.info.read": lambda _action: {"fixture": True}})
    capabilities = build_product_capability_stack(
        {"system.info.read": executor},
        {"system.info.read": PredicateVerifier()},
    )
    catalog = LocalSkillCatalog(
        (tmp_path / "skills.sqlite3").resolve(),
        capabilities.registry,
    )
    draft = catalog.propose(
        SkillProposal(
            key="system-check",
            title="시스템 정보 확인",
            description="현재 시스템 정보를 읽는다.",
            triggers=("시스템 정보",),
            procedure=("시스템 정보를 읽고 결과를 확인한다.",),
            allowed_capabilities=("system.info.read",),
        )
    )
    verified = catalog.approve(draft.skill_id)
    language = build_product_language_stack(
        CONFIGURATION,
        SecretStr("nvapi-abcdefghijklmnopqrstuvwxyz"),
        registry=capabilities.registry,
        transport_factory=make_transport,
        skill_catalog=catalog,
    )
    assert isinstance(language.planner, SkillAwarePlanner)
    recorder = CatalogSkillUseRecorder(
        catalog,
        language.planner,
        model_configuration_sha256=product_model_configuration_sha256(
            CONFIGURATION.settings.nim_model
        ),
        tool_surface_sha256=product_tool_surface_sha256(capabilities.registry),
    )
    voice = ProductVoiceStack(
        frame_source=FiniteSource(),
        pipeline=VoicePipeline(
            AlwaysWake(),
            SequencedVad(),
            FixedStt(),
            end_silence_frames=5,
        ),
    )
    stack = build_product_runtime_stack_from_capabilities(
        voice,
        language,
        capabilities,
        audit=InMemoryAuditSink(),
        approval_presenter=NoApproval(),
        policy_context_provider=lambda _action: PolicyContext(
            addressed_confidence=0.99,
            intent_confidence=0.99,
            target_confidence=0.99,
            target_matches_plan=True,
        ),
        approval_secret=b"a" * 32,
        skill_use_observer=recorder,
    )

    assert stack.capture_pump.run(max_frames=20).tasks_started == 1
    completed = stack.runtime.wait_for_idle(timeout_seconds=1)

    assert completed is not None and completed.skill_use_recorded is True
    summary = catalog.summarize_use(verified.skill_id)
    assert summary.observations == 1
    assert summary.succeeded == 1


def test_runtime_stack_rejects_language_executor_capability_drift() -> None:
    capabilities = build_product_capability_stack(
        {"system.info.read": MockExecutor()},
        {"system.info.read": PredicateVerifier()},
    )
    language = build_product_language_stack(
        CONFIGURATION,
        SecretStr("nvapi-abcdefghijklmnopqrstuvwxyz"),
        transport_factory=lambda _key, _model: Transport(),
    )
    voice = ProductVoiceStack(
        frame_source=FiniteSource(),
        pipeline=VoicePipeline(AlwaysWake(), SequencedVad(), FixedStt()),
    )

    with pytest.raises(ValueError, match="capability surfaces must match"):
        build_product_runtime_stack_from_capabilities(
            voice,
            language,
            capabilities,
            audit=InMemoryAuditSink(),
            approval_presenter=NoApproval(),
            policy_context_provider=lambda _action: PolicyContext(
                addressed_confidence=0.99,
                intent_confidence=0.99,
                target_confidence=0.99,
            ),
        )


def test_runtime_stack_rejects_short_approval_secret() -> None:
    language = build_product_language_stack(
        CONFIGURATION,
        SecretStr("nvapi-abcdefghijklmnopqrstuvwxyz"),
        transport_factory=lambda _key, _model: Transport(),
    )
    voice = ProductVoiceStack(
        frame_source=FiniteSource(),
        pipeline=VoicePipeline(AlwaysWake(), SequencedVad(), FixedStt()),
    )
    with pytest.raises(ValueError, match="at least 32 bytes"):
        build_product_runtime_stack(
            voice,
            language,
            executor=MockExecutor(),
            verifier=PredicateVerifier(),
            audit=InMemoryAuditSink(),
            approval_presenter=NoApproval(),
            policy_context_provider=lambda _action: PolicyContext(
                addressed_confidence=0.0,
                intent_confidence=0.0,
                target_confidence=0.0,
            ),
            approval_secret=b"short",
        )
