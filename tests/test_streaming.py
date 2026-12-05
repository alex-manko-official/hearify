"""The two streaming bridges: ASR segments and LLM tokens.

Both engines are the place where "text appears gradually" is actually produced,
so the loop must really be fed — not just the final result. These tests use
minimal fakes for faster-whisper and ctranslate2 instead of the real models.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.asr.engine import FakeEngine, Segment, WhisperEngine
from app.llm.engine import LlmUnavailable, NullLlm, QwenEngine

# --- ASR: segments reach the loop while decoding -----------------------------


class LazyWhisperModel:
    """Stands in for faster_whisper.WhisperModel.

    `transcribe` returns a generator that only produces the next segment when
    it is pulled, like the real decoder. The test asserts that the consumer
    sees them one at a time, not all at the end.
    """

    def __init__(self, texts: list[str]) -> None:
        self._texts = texts
        self.pulled: list[int] = []

    def transcribe(self, *args, **kwargs):
        info = SimpleNamespace(language="ru", language_probability=0.98)

        def gen():
            for i, text in enumerate(self._texts):
                self.pulled.append(i)
                yield SimpleNamespace(start=float(i), end=float(i + 1), text=text)

        return gen(), info


def make_engine(model) -> WhisperEngine:
    """A WhisperEngine with the model swapped in.

    `WhisperEngine.__init__` loads 1.6 GB of weights, so the object is built
    without it and only the fields `_transcribe_sync` actually reads are set.
    """
    engine = object.__new__(WhisperEngine)
    engine._name = "fake"
    engine._beam_size = 1
    engine._lock = asyncio.Lock()
    engine._model = model
    return engine


async def test_partials_arrive_incrementally(tmp_path: Path) -> None:
    model = LazyWhisperModel(["раз", "два", "три"])
    engine = make_engine(model)
    seen: list[list[str]] = []

    async def on_partial(segments: list[Segment]) -> None:
        seen.append([s.text for s in segments])
        # The decoder must have produced only what was handed over so far.
        assert len(model.pulled) == len(segments)

    transcript = await engine.transcribe(tmp_path / "a.ogg", 12.0, on_partial=on_partial)

    assert seen == [["раз"], ["раз", "два"], ["раз", "два", "три"]]
    assert transcript.text == "раз два три"
    assert len(transcript.segments) == 3


async def test_empty_segments_are_skipped_but_the_rest_still_streams(tmp_path: Path) -> None:
    model = LazyWhisperModel(["раз", "   ", "три"])
    engine = make_engine(model)
    seen: list[list[str]] = []

    async def on_partial(segments: list[Segment]) -> None:
        seen.append([s.text for s in segments])

    transcript = await engine.transcribe(tmp_path / "a.ogg", 12.0, on_partial=on_partial)

    assert seen == [["раз"], ["раз", "три"]]
    assert transcript.text == "раз три"


async def test_no_callback_means_a_plain_transcript(tmp_path: Path) -> None:
    engine = make_engine(LazyWhisperModel(["раз"]))

    transcript = await engine.transcribe(tmp_path / "a.ogg", 5.0)

    assert transcript.text == "раз"
    assert transcript.language == "ru"


async def test_a_slow_consumer_does_not_lose_segments(tmp_path: Path) -> None:
    """The 5 s wait is a safety valve; a slow-but-working consumer keeps all data."""
    engine = make_engine(LazyWhisperModel(["раз", "два"]))
    seen: list[int] = []

    async def slow(segments: list[Segment]) -> None:
        await asyncio.sleep(0.05)
        seen.append(len(segments))

    transcript = await engine.transcribe(tmp_path / "a.ogg", 5.0, on_partial=slow)

    assert seen == [1, 2]
    assert transcript.text == "раз два"


async def test_a_raising_consumer_does_not_break_transcription(tmp_path: Path) -> None:
    engine = make_engine(LazyWhisperModel(["раз", "два"]))

    async def boom(segments: list[Segment]) -> None:
        raise RuntimeError("edit failed")

    transcript = await engine.transcribe(tmp_path / "a.ogg", 5.0, on_partial=boom)

    assert transcript.text == "раз два"


async def test_fake_engine_emits_growing_prefixes() -> None:
    engine = FakeEngine(text="один два три четыре", partials=2)
    seen: list[str] = []

    async def on_partial(segments: list[Segment]) -> None:
        seen.append(" ".join(s.text for s in segments))

    await engine.transcribe(Path("a.ogg"), 5.0, on_partial=on_partial)

    assert seen == ["один два", "один два три четыре"]
    assert engine.partial_calls == 2


# --- LLM: tokens reach the consumer while generating ------------------------


class FakeGenerator:
    """Stands in for ctranslate2.Generator.async_generate_tokens."""

    def __init__(self, tokens: list[str]) -> None:
        self._tokens = tokens

    async def async_generate_tokens(self, *args, **kwargs):
        for token in self._tokens:
            await asyncio.sleep(0)
            yield SimpleNamespace(token=token)


class FakeTokenizer:
    """Byte-level-ish standing: decoding a prefix is just joining it."""

    def __init__(self) -> None:
        self._vocab = {"a": 1, "b": 2, "c": 3, " ": 4}
        self._by_id = {v: k for k, v in self._vocab.items()}

    def encode(self, text: str):
        return SimpleNamespace(ids=[1])

    def id_to_token(self, token_id: int) -> str:
        return self._by_id.get(token_id, "")

    def get_vocab(self) -> dict[str, int]:
        return self._vocab

    def decode(self, ids: list[int], skip_special_tokens: bool = False) -> str:
        return "".join(self._by_id.get(i, "") for i in ids)


def make_llm(tokens: list[str]) -> QwenEngine:
    engine = QwenEngine("x", max_tokens=16, timeout_seconds=5)
    engine._generator = FakeGenerator(tokens)
    engine._tokenizer = FakeTokenizer()
    engine._loaded = True
    return engine


async def test_tokens_are_pushed_while_generating(monkeypatch) -> None:
    engine = make_llm(["a", "b", "c"])
    monkeypatch.setattr(engine, "_ensure_loaded", lambda: None)
    seen: list[str] = []

    async def on_token(text: str) -> None:
        seen.append(text)

    answer = await engine.generate("s", "u", on_token=on_token)

    assert seen == ["a", "ab", "abc"], "the answer was not streamed token by token"
    assert answer == "abc"


async def test_without_a_callback_generation_is_not_streamed(monkeypatch) -> None:
    engine = make_llm(["a", "b"])
    monkeypatch.setattr(engine, "_ensure_loaded", lambda: None)

    calls: list[str] = []

    def fake_sync(system: str, user: str) -> str:
        calls.append(user)
        return "ab"

    monkeypatch.setattr(engine, "_generate_sync", fake_sync)

    assert await engine.generate("s", "u") == "ab"
    assert calls == ["u"]


async def test_a_raising_token_callback_propagates(monkeypatch) -> None:
    """Unlike ASR partials, a failed edit here must not be swallowed silently.

    The handler turns any exception into the "model could not answer" path and
    restores the transcript; quietly continuing would leave the message stuck
    on a partial answer.
    """
    engine = make_llm(["a", "b"])
    monkeypatch.setattr(engine, "_ensure_loaded", lambda: None)

    async def boom(text: str) -> None:
        raise RuntimeError("edit failed")

    with pytest.raises(RuntimeError):
        await engine.generate("s", "u", on_token=boom)


async def test_null_llm_refuses_and_has_no_streaming() -> None:
    with pytest.raises(LlmUnavailable):
        await NullLlm().generate("s", "u", on_token=lambda text: asyncio.sleep(0))


def test_engines_are_importable_without_gpu_libraries() -> None:
    """`app.llm.engine` must not import torch; the buildpack has no CUDA wheels."""
    assert "torch" not in sys.modules
