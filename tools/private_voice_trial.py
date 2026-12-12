"""Isolated Korean voice trial. No application runtime, tools, files of speech or playback."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from importlib import import_module
from pathlib import Path
from time import perf_counter

from skilla_core.supertonic_tts import SupertonicTtsRunner

ROOT = Path(__file__).resolve().parents[1]
PROMPTS = ("교수님 면담이 걱정돼", "첫마디가 제일 어려워", "그 다음엔 뭐라고 하지?")
EXAMPLES = (
    "어떤 점이 가장 걱정돼요? 같이 생각해 봐요.",
    "교수님, 잠시 시간 괜찮으세요? 이렇게 시작해 보세요.",
    "졸업 작품에 대해 조언을 구하고 싶다고 해 보세요.",
)
SYSTEM = (
    "당신은 스킬라입니다. 앞선 대화를 참고해 한국어 존댓말로 두 문장 이내로 답하세요. "
    "PC 작업을 실행할 수 없습니다. 실행했다고 주장하지 마세요."
)
Messages = list[dict[str, str]]
Generate = Callable[[Messages], Iterable[str]]
Render = Callable[[str], tuple[int, bytes] | None]


def local_model(path: Path) -> Generate:
    if path.drive.startswith("\\\\") or path.suffix.lower() != ".gguf" or not path.is_file():
        raise ValueError("LOCAL_GGUF_REQUIRED")
    engine = import_module("llama_cpp").Llama(
        model_path=str(path.resolve(strict=True)), n_ctx=2048, n_gpu_layers=-1, verbose=False,
    )

    def generate(messages: Messages) -> Iterable[str]:
        for item in engine.create_chat_completion(
            messages=messages, max_tokens=128, temperature=0, stream=True,
        ):
            choice = item["choices"][0]
            delta = choice["delta"]
            if delta.get("tool_calls") or delta.get("function_call"):
                raise ValueError("UNEXPECTED_ACTION")
            if delta.get("content"):
                yield delta["content"]

    return generate


def trial(generate: Generate, render: Render) -> list[dict[str, int]]:
    history = [{"role": "system", "content": SYSTEM}]
    metrics = []

    def synthesize(sentence: str) -> float:
        audio = render(sentence)
        if not audio or not audio[1]:
            raise ValueError("NO_AUDIO")
        return perf_counter()

    with ThreadPoolExecutor(max_workers=1) as speech:
        for prompt in PROMPTS:
            history.append({"role": "user", "content": prompt})
            started = perf_counter()
            reply = pending = ""
            jobs = []
            for chunk in generate(list(history)):
                if not isinstance(chunk, str) or len(reply) + len(chunk) > 500:
                    raise ValueError("INVALID_REPLY")
                reply += chunk
                pending += chunk
                while match := re.search(r"[.!?。！？]+", pending):
                    sentence, pending = pending[:match.end()].strip(), pending[match.end():]
                    if sentence:
                        jobs.append(speech.submit(synthesize, sentence))
            if pending.strip():
                jobs.append(speech.submit(synthesize, pending.strip()))
            if not jobs:
                raise ValueError("EMPTY_REPLY")
            times = [job.result() for job in jobs]
            metrics.append({
                "first_pcm_ms": round((times[0] - started) * 1000),
                "all_pcm_ms": round((times[-1] - started) * 1000),
                "sentences": len(times),
            })
            history.append({"role": "assistant", "content": reply})
    return metrics


def main() -> None:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fixture", action="store_true")
    mode.add_argument("--gguf", type=Path)
    args = parser.parse_args()
    runner = SupertonicTtsRunner(ROOT, ROOT)
    def fixture(messages: Messages) -> Iterable[str]:
        return iter(EXAMPLES[len(messages) // 2 - 1])

    generate = fixture if args.fixture else local_model(args.gguf)
    runner.render_pcm("안녕하세요")
    results = trial(generate, runner.render_pcm)
    print(json.dumps({"fixture": args.fixture, "turns": results}))


if __name__ == "__main__":
    main()
