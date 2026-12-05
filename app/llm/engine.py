"""Text generation on ctranslate2 — the same engine Whisper runs on.

No torch, no transformers: `ctranslate2.Generator` loads a CT2-converted model
and runs it, and `tokenizers` (already a faster-whisper dependency) handles the
tokenizer. This keeps the buildpack install small and avoids CUDA rebuilds.

The model is loaded lazily on the first request: it takes ~4.5 GB of VRAM and
there is no reason to hold it while nobody presses the buttons.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

log = logging.getLogger(__name__)

# Called with the answer decoded so far. Must return quickly and never raise.
TokenFn = Callable[[str], Awaitable[None]]


class LlmUnavailable(Exception):
    """The model is not configured or not loadable."""


class LlmTimeout(Exception):
    """Generation did not finish within the configured timeout."""


class TextGenerator(Protocol):
    async def generate(
        self,
        system: str,
        user: str,
        *,
        on_token: TokenFn | None = None,
    ) -> str: ...

    @property
    def model_name(self) -> str: ...

    async def warmup(self) -> None: ...


class QwenEngine:
    """Qwen2.5-Instruct via ctranslate2.

    Qwen uses ChatML, so the prompt is assembled by hand: tokenizers 0.23 has no
    `apply_chat_template`, and pulling `transformers` just for that would defeat
    the point of using CT2.
    """

    def __init__(
        self,
        model_name: str,
        device: str = "cuda",
        compute_type: str = "int8",
        max_tokens: int = 1024,
        timeout_seconds: int = 60,
        cache_dir: str | Path | None = None,
    ) -> None:
        self._name = model_name
        self._device = device
        self._compute_type = compute_type
        self._max_tokens = max_tokens
        self._timeout = timeout_seconds
        self._cache_dir = str(cache_dir) if cache_dir else None

        self._lock = asyncio.Lock()
        self._load_lock = asyncio.Lock()
        self._generator = None
        self._tokenizer = None

    @property
    def model_name(self) -> str:
        return self._name

    # ---------------------------------------------------------------- loading

    def _ensure_loaded(self) -> None:
        """Blocking load. Called inside a thread, guarded by _load_lock."""
        if self._generator is not None:
            return

        import ctranslate2
        from tokenizers import Tokenizer

        t0 = time.monotonic()
        log.info(
            "загружаю LLM %s (device=%s, compute_type=%s)",
            self._name,
            self._device,
            self._compute_type,
        )
        local = Path(self._resolve_model_dir())
        self._tokenizer = Tokenizer.from_file(str(local / "tokenizer.json"))
        self._generator = ctranslate2.Generator(
            str(local),
            device=self._device,
            compute_type=self._compute_type,
            inter_threads=1,
            intra_threads=4,
        )
        log.info("LLM загружена за %.1f с", time.monotonic() - t0)

    def _resolve_model_dir(self) -> Path:
        """Find the model on disk, downloading it once if it is not there.

        The weights live on the persistent volume (5-8 GB), never in the
        container layer: the layer is rebuilt on every deploy.
        """
        cache = Path(self._cache_dir) if self._cache_dir else None
        if cache is not None:
            local = cache / Path(self._name).name
            if (local / "model.bin").exists():
                return local
            cache.mkdir(parents=True, exist_ok=True)

        from huggingface_hub import snapshot_download

        log.info("LLM нет на диске, качаю %s — это долго", self._name)
        where = snapshot_download(
            self._name,
            cache_dir=str(cache / "hf") if cache else None,
        )
        return Path(where)

    async def warmup(self) -> None:
        """Load the model now instead of on the first button press."""
        try:
            async with self._load_lock:
                await asyncio.to_thread(self._ensure_loaded)
        except Exception as exc:
            log.warning("LLM прогрев не удался: %s", exc)

    # ------------------------------------------------------------- generation

    def _chatml(self, system: str, user: str) -> str:
        return (
            f"<|im_start|>system\n{system}<|im_end|>\n"
            f"<|im_start|>user\n{user}<|im_end|>\n"
            f"<|im_start|>assistant\n"
        )

    async def generate(
        self,
        system: str,
        user: str,
        *,
        on_token: TokenFn | None = None,
    ) -> str:
        async with self._load_lock:
            await asyncio.to_thread(self._ensure_loaded)

        try:
            async with asyncio.timeout(self._timeout):
                async with self._lock:
                    if on_token is None:
                        return await asyncio.to_thread(self._generate_sync, system, user)
                    return await self._generate_streaming(system, user, on_token)
        except TimeoutError as exc:
            raise LlmTimeout(f"generation took longer than {self._timeout}s") from exc

    async def _generate_streaming(self, system: str, user: str, on_token: TokenFn) -> str:
        """Push the answer as it is produced.

        There is no throttling here: the consumer (`LiveText`) owns the edit
        pacing, because it is the only place that knows how fast Telegram
        accepts edits. Pushing every token keeps that decision in one place —
        two throttles in series would space edits at double the interval.
        """
        assert self._generator is not None and self._tokenizer is not None

        prompt = self._chatml(system, user)
        prompt_tokens = [self._tokenizer.id_to_token(i) for i in self._tokenizer.encode(prompt).ids]
        vocab = self._tokenizer.get_vocab()

        t0 = time.monotonic()
        out_ids: list[int] = []
        shown = ""

        async for step in self._generator.async_generate_tokens(
            [prompt_tokens],
            max_length=self._max_tokens,
            end_token="<|im_end|>",
            repetition_penalty=1.05,
        ):
            token_id = vocab.get(step.token)
            if token_id is None:
                continue
            out_ids.append(token_id)
            current = self._tokenizer.decode(out_ids, skip_special_tokens=True)
            if current == shown:
                continue
            shown = current
            await on_token(current)

        text = self._tokenizer.decode(out_ids, skip_special_tokens=True).strip()
        elapsed = max(time.monotonic() - t0, 1e-6)
        log.info(
            "LLM: %d токенов за %.1f с (%.1f tok/s)",
            len(out_ids),
            elapsed,
            len(out_ids) / elapsed,
        )
        return text

    def _generate_sync(self, system: str, user: str) -> str:
        assert self._generator is not None and self._tokenizer is not None

        prompt = self._chatml(system, user)
        encoding = self._tokenizer.encode(prompt)
        # CT2 expects token *strings*, not ids: passing ids silently produces
        # garbage, so map them through the vocabulary.
        prompt_tokens = [self._tokenizer.id_to_token(i) for i in encoding.ids]

        t0 = time.monotonic()
        results = self._generator.generate_batch(
            [prompt_tokens],
            max_length=self._max_tokens,
            include_prompt_in_result=False,
            end_token="<|im_end|>",
            repetition_penalty=1.05,
        )
        out_ids = [int(tok) for tok in results[0].sequences_ids[0] if tok >= 0]
        text = self._tokenizer.decode(out_ids, skip_special_tokens=True).strip()
        elapsed = max(time.monotonic() - t0, 1e-6)
        log.info(
            "LLM: %d токенов за %.1f с (%.1f tok/s)",
            len(out_ids),
            elapsed,
            len(out_ids) / elapsed,
        )
        return text


class NullLlm:
    """Used on CPU boxes, in tests, and when LLM is deliberately disabled."""

    @property
    def model_name(self) -> str:
        return "none"

    async def warmup(self) -> None:
        return None

    async def generate(
        self,
        system: str,
        user: str,
        *,
        on_token: TokenFn | None = None,
    ) -> str:
        raise LlmUnavailable("no LLM configured")


def build_llm(settings) -> TextGenerator:
    """LLM is only built when the buttons are enabled, so CPU boxes stay light."""
    if not settings.gpu_actions:
        return NullLlm()
    return QwenEngine(
        model_name=settings.llm_model,
        device=settings.llm_device,
        compute_type=settings.llm_compute_type,
        max_tokens=settings.llm_max_tokens,
        timeout_seconds=settings.llm_timeout_seconds,
        cache_dir=settings.llm_cache_dir,
    )
