"""Сборка текста ответа из сегментов Whisper."""

from __future__ import annotations

import re

from app import texts
from app.asr.engine import Segment

# Whisper ставит точку в конце каждого сегмента. Склеиваем в абзац.
_SENTENCE_END = re.compile(r"[.!?…]\s*$")
_ABBREV = re.compile(r"\b(?:т\.\s*е|т\.\s*д|т\.\s*п|др|г|ул|рис|стр)\.\s*$", re.IGNORECASE)
_PARAGRAPH_GAP = 1.2  # секунд паузы -> новый абзац
_MAX_PARAGRAPH = 600  # символов


def segments_to_text(segments: list[Segment], max_chars: int = 4096) -> str:
    if not segments:
        return ""

    paragraphs: list[str] = []
    buf: list[str] = []
    prev_end: float | None = None

    for seg in segments:
        text = seg.text.strip()
        if not text:
            continue
        if prev_end is not None and (seg.start - prev_end) > _PARAGRAPH_GAP:
            _flush(buf, paragraphs)
        buf.append(text)
        prev_end = seg.end
        if sum(len(x) + 1 for x in buf) > _MAX_PARAGRAPH:
            _flush(buf, paragraphs)

    _flush(buf, paragraphs)
    result = "\n\n".join(paragraphs)
    result = re.sub(r"[ \t]+", " ", result)
    result = re.sub(r"\n{3,}", "\n\n", result).strip()

    if len(result) > max_chars:
        result = _truncate(result, max_chars)
    return result


def _flush(buf: list[str], paragraphs: list[str]) -> None:
    if not buf:
        return
    paragraph = " ".join(buf)
    paragraph = _join_sentences(paragraph)
    paragraphs.append(paragraph)
    buf.clear()


def _join_sentences(text: str) -> str:
    """Склеивает сегменты, не ломая предложения и не дублируя точки."""
    text = text.strip()
    text = re.sub(r"\s+([,.;:!?])", r"\1", text)
    text = re.sub(r"([.!?…])\s*([А-ЯA-Z])", r"\1 \2", text)
    return text


def _truncate(text: str, limit: int) -> str:
    """Обрезает по границе предложения, добавляет многоточие."""
    head = text[: limit - 1]
    cut = max(head.rfind(". "), head.rfind("! "), head.rfind("? "), head.rfind("\n\n"))
    if cut > limit * 0.5:
        return head[: cut + 1].rstrip() + "…"
    return head.rstrip() + "…"


def format_reply(text: str) -> str:
    """Финальный вид сообщения в чате."""
    if not text:
        return texts.NO_SPEECH
    return text
