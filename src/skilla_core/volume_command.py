"""Exact built-in voice commands for the default Windows audio endpoint."""

import re

_DIGITS = "일이삼사오육칠팔구"
_VALUE = rf"(?:100|[1-9]?[0-9]|백|영|공|[{_DIGITS}]?십[{_DIGITS}]?|[{_DIGITS}])"
_COMMAND = re.compile(
    rf"(?:볼륨|음량)(?:을|이|은)?\s*(?:(얼마야|몇이야)|"
    rf"({_VALUE})\s*(?:%|퍼센트)?(?:으로|로)(?:\s*맞춰\s*줘)?)[.!?]?"
)


def parse_volume_command(text: str) -> tuple[str, int | None] | None:
    match = _COMMAND.fullmatch(text.strip())
    if not match:
        return None
    if match[1]:
        return "audio.volume.read", None
    value = match[2]
    if value.isascii():
        percent = int(value)
    elif value == "백":
        percent = 100
    elif value in {"영", "공"}:
        percent = 0
    elif "십" in value:
        tens, ones = value.split("십")
        percent = 10 * (_DIGITS.index(tens) + 1 if tens else 1)
        percent += _DIGITS.index(ones) + 1 if ones else 0
    else:
        percent = _DIGITS.index(value) + 1
    return "audio.volume.set", percent
