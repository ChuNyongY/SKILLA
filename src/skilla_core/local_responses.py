from __future__ import annotations

import unicodedata
from enum import StrEnum
from time import monotonic

from pydantic import Field

from .models import FrozenModel
from .volume_command import is_volume_request, parse_volume_command


class LocalResponseCode(StrEnum):
    VOLUME_CLARIFY = "VOLUME_CLARIFY"
    VOLUME_CANCELLED = "VOLUME_CANCELLED"
    PRIVATE_START = "PRIVATE_START"
    PRIVATE_END = "PRIVATE_END"
    PRIVATE_UNKNOWN = "PRIVATE_UNKNOWN"
    SELF_INTRODUCTION = "SELF_INTRODUCTION"
    GREETING = "GREETING"
    CAPABILITY_OVERVIEW = "CAPABILITY_OVERVIEW"
    THANKS = "THANKS"
    GOODBYE = "GOODBYE"
    TRAVEL = "TRAVEL"
    DAY_TRIP = "DAY_TRIP"
    OVERNIGHT_TRIP = "OVERNIGHT_TRIP"
    MEETING = "MEETING"
    MEETING_OPENING = "MEETING_OPENING"
    MEETING_NEXT = "MEETING_NEXT"
    NERVOUS = "NERVOUS"


class LocalResponse(FrozenModel):
    """A product-owned response that never contains model or user supplied text."""

    code: LocalResponseCode
    reason: str = Field(
        min_length=2,
        max_length=128,
        pattern=r"^[A-Za-z0-9_.:-]+$",
    )
    title: str = Field(min_length=1, max_length=80)
    lines: tuple[str, ...] = Field(min_length=1, max_length=8)


_SELF_INTRODUCTION = LocalResponse(
    code=LocalResponseCode.SELF_INTRODUCTION,
    reason="SELF_INTRODUCTION_DELIVERED",
    title="SKILLA 자기소개",
    lines=(
        "반복 작업을 스킬로 저장하고 다시 사용하는 로컬 인공지능 에이전트입니다.",
        "음성과 텍스트 명령을 받아 저장된 스킬을 검색하고 실행합니다.",
        "중요한 작업은 사용자 승인 후 실행하며 실제 결과를 다시 확인합니다.",
    ),
)

_SELF_INTRODUCTION_UTTERANCES = frozenset(
    {
        "자기소개",
        "자기소개해봐",
        "자기소개해줘",
        "자기소개해주세요",
        "너는누구야",
        "넌누구야",
        "스킬라가뭐야",
        "스킬라는뭐야",
        "스킬라소개해줘",
        "스킬라를소개해줘",
    }
)

_GREETING = LocalResponse(
    code=LocalResponseCode.GREETING,
    reason="GREETING_DELIVERED",
    title="SKILLA 인사",
    lines=(
        "안녕하세요. 필요한 작업을 말씀해 주세요.",
        "반복 작업은 스킬로 저장해 다음 요청에서 다시 사용할 수 있습니다.",
    ),
)

_CAPABILITY_OVERVIEW = LocalResponse(
    code=LocalResponseCode.CAPABILITY_OVERVIEW,
    reason="CAPABILITY_OVERVIEW_DELIVERED",
    title="SKILLA가 할 수 있는 일",
    lines=(
        "음성과 텍스트로 Windows 작업을 요청할 수 있습니다.",
        "성공한 반복 작업은 스킬로 저장·검색·재사용할 수 있습니다.",
        "파일·프로그램·소리·브라우저 작업은 등록된 기능 범위에서 실행합니다.",
        "실행 전 필요한 승인을 받고 실행 후 실제 상태를 다시 확인합니다.",
    ),
)

_THANKS = LocalResponse(
    code=LocalResponseCode.THANKS,
    reason="THANKS_DELIVERED",
    title="SKILLA 응답",
    lines=("도움이 되어 기뻐요. 다음 작업도 말씀해 주세요.",),
)

_GOODBYE = LocalResponse(
    code=LocalResponseCode.GOODBYE,
    reason="GOODBYE_DELIVERED",
    title="SKILLA 인사",
    lines=("네, 다음에 필요할 때 다시 불러 주세요.",),
)

_LOCAL_RESPONSE_UTTERANCES: tuple[tuple[LocalResponse, frozenset[str]], ...] = (
    (
        _SELF_INTRODUCTION,
        _SELF_INTRODUCTION_UTTERANCES,
    ),
    (
        _GREETING,
        frozenset({"안녕", "안녕하세요", "반가워", "반가워요", "좋은아침", "좋은아침이야"}),
    ),
    (
        _CAPABILITY_OVERVIEW,
        frozenset(
            {
                "뭐할수있어",
                "무엇을할수있어",
                "어떤기능이있어",
                "할수있는게뭐야",
                "기능알려줘",
                "기능을알려줘",
            }
        ),
    ),
    (
        _THANKS,
        frozenset({"고마워", "고맙다", "고마워요", "감사합니다", "수고했어", "잘했어"}),
    ),
    (
        _GOODBYE,
        frozenset({"잘가", "또보자", "다음에보자", "잘자", "다음에봐"}),
    ),
)


ADVICE_LINES = {
    LocalResponseCode.VOLUME_CLARIFY: (
        "볼륨을 바꾸지 않았어요. 현재 값을 물어보거나, 볼륨을 몇으로 맞출지 말해 주세요."
    ),
    LocalResponseCode.VOLUME_CANCELLED: "볼륨을 바꾸지 않았어요.",
    LocalResponseCode.PRIVATE_START: (
        "개인 대화를 시작했어요. 지금은 면담과 여행 준비를 도와드릴 수 있어요. "
        "끝내려면 스킬라, 개인 대화 종료라고 말씀해 주세요."
    ),
    LocalResponseCode.PRIVATE_END: "개인 대화를 마쳤어요. 이제 일반 명령을 받습니다.",
    LocalResponseCode.PRIVATE_UNKNOWN: (
        "개인 대화 중이에요. 아직 이 내용에 답할 수 없어요. "
        "외부에 보내거나 PC 작업을 실행하지 않았어요."
    ),
    LocalResponseCode.MEETING_NEXT: (
        "그다음엔 어디까지 해 봤는지 한 문장으로 말해 보세요. "
        "예를 들면, 두 가지 방법을 시험했는데 어떤 기준으로 비교하면 좋을까요?"
    ),
    LocalResponseCode.TRAVEL: (
        "이번 주에 쓸 수 있는 시간부터 정해 볼까요? 당일치기가 좋아요, 아니면 하룻밤 묵고 싶어요?"
    ),
    LocalResponseCode.DAY_TRIP: (
        "당일치기라면 돌아올 시간을 먼저 정하고, 가장 가고 "
        "싶은 곳 하나와 근처 식당 하나만 골라 보세요."
    ),
    LocalResponseCode.OVERNIGHT_TRIP: (
        "하룻밤 묵는다면 첫날 가장 가고 싶은 곳 근처에 숙소를 잡아 "
        "보세요. 다음 날 돌아오는 길에 한 곳을 들르면 이동이 짧아요."
    ),
    LocalResponseCode.MEETING: (
        "교수님께 꼭 묻고 싶은 것 하나부터 골라 볼까요? 첫마디가 고민이면 같이 정리해 봐요."
    ),
    LocalResponseCode.MEETING_OPENING: (
        "첫마디는 이렇게 해 보세요. 교수님, 오늘은 제가 진행한 "
        "내용과 막힌 부분 한 가지를 말씀드리고 싶습니다."
    ),
    LocalResponseCode.NERVOUS: ("긴장되는군요. 지금 제일 마음에 걸리는 게 어떤 부분이에요?"),
}


_FOLLOWUPS = {
    LocalResponseCode.MEETING_OPENING: dict.fromkeys(
        ("그다음은", "그다음엔", "그다음엔뭐라고해", "그다음은어떻게말해"),
        LocalResponseCode.MEETING_NEXT,
    ),
    LocalResponseCode.TRAVEL: {
        **dict.fromkeys(("당일치기", "당일치기가좋아", "당일치기로"), LocalResponseCode.DAY_TRIP),
        **dict.fromkeys(
            ("하룻밤", "하룻밤묵고싶어", "일박이일", "1박2일"),
            LocalResponseCode.OVERNIGHT_TRIP,
        ),
    },
    LocalResponseCode.MEETING: dict.fromkeys(
        ("긴장돼", "첫마디", "첫마디가고민이야", "첫마디가제일걱정이야"),
        LocalResponseCode.MEETING_OPENING,
    ),
}


_PRIVATE_PREFIXES = ("비공개대화", "개인대화", "비밀대화")
_PRIVATE_ENDINGS = frozenset({"종료", "종료해줘", "끝내줘", "그만"})
_PRIVATE_INVITATIONS = (
    "우리끼리얘기하자", "우리끼리이야기하자", "비밀로해줘", "개인적인얘기",
    "개인적인이야기", "사적인얘기", "사적인이야기", "비공개로얘기하자",
)


def contains_private_request(text: str) -> bool:
    normalized = _normalize_utterance(text)
    return any(prefix in normalized for prefix in _PRIVATE_PREFIXES + _PRIVATE_INVITATIONS)


def _advice_topic(phrase: str) -> LocalResponseCode | None:
    if phrase in {"이번주여행은어떻게갈까", "이번주여행어떻게갈까", "여행계획어떻게짜지"}:
        return LocalResponseCode.TRAVEL
    elif phrase in {
        "교수님면담있는데어떻게하지",
        "이번주에교수님면담있는데어떻게하지",
        "이번주에그교수님면담있는데어떻게하지",
        "교수님면담어떻게준비하지",
        "교수님면담때문에긴장돼",
        "교수님면담이걱정돼",
    }:
        return LocalResponseCode.MEETING
    elif phrase in {"긴장돼", "좀긴장돼", "너무긴장돼"}:
        return LocalResponseCode.NERVOUS
    return None


class LocalResponseRouter:
    """Resolve a narrow allowlist of conversational requests without a model call."""

    def __init__(self) -> None:
        self.private = False
        self._topic: LocalResponseCode | None = None
        self._topic_until = 0.0

    def followup(self, text: str) -> LocalResponseCode | None:
        phrase = _normalize_utterance(text)
        topic = self._topic
        if topic is not None and monotonic() < self._topic_until:
            advice = _FOLLOWUPS.get(topic, {}).get(phrase)
            if advice is not None:
                return advice
        # Only local advice may start a topic without a wake word.
        return _advice_topic(phrase) if self.private else None

    def resolve(self, text: str) -> LocalResponse | None:
        normalized = _normalize_utterance(text)
        candidates = (normalized, normalized.removeprefix("스킬라"))
        phrase = candidates[-1]
        prefix = next((word for word in _PRIVATE_PREFIXES if phrase.startswith(word)), None)
        if prefix:
            remainder = phrase[len(prefix):]
            if remainder in _PRIVATE_ENDINGS:
                self.private = False
                self._topic = None
                return self._reply(LocalResponseCode.PRIVATE_END)
            self.private = True
            self._topic = None
            phrase = remainder.removeprefix("시작해줘").removeprefix("시작")
            if not phrase:
                return self._reply(LocalResponseCode.PRIVATE_START)
        elif not self.private and contains_private_request(text):
            self.private = True
            self._topic = None
            return self._reply(LocalResponseCode.PRIVATE_START)
        advice = self.followup(phrase) or _advice_topic(phrase)
        self._topic = None
        if advice is not None:
            self._topic = advice
            self._topic_until = monotonic() + 20
            return self._reply(advice)
        for response, utterances in _LOCAL_RESPONSE_UTTERANCES:
            if any(candidate in utterances for candidate in candidates):
                return response.model_copy(deep=True)
        if self.private:
            return self._reply(LocalResponseCode.PRIVATE_UNKNOWN)
        if is_volume_request(text) and parse_volume_command(text) is None:
            if phrase.endswith(("취소", "하지마", "하지마세요", "바꾸지마", "그만")):
                return self._reply(LocalResponseCode.VOLUME_CANCELLED)
            return self._reply(LocalResponseCode.VOLUME_CLARIFY)
        return None

    @staticmethod
    def _reply(code: LocalResponseCode) -> LocalResponse:
        return LocalResponse(
            code=code, reason=code.value, title="스킬라 대화", lines=(ADVICE_LINES[code],)
        )


def _normalize_utterance(text: str) -> str:
    if not isinstance(text, str):
        return ""
    return "".join(
        character.casefold()
        for character in unicodedata.normalize("NFKC", text)
        if not character.isspace() and not unicodedata.category(character).startswith(("P", "S"))
    )
