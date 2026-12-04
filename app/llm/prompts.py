"""Prompts for the local LLM.

Kept out of texts.py: those are user-facing strings, these are model
instructions and are only ever read by the model.
"""

from __future__ import annotations

TRANSLATE_SYSTEM = (
    "You are a translator. Translate the user's text into English. "
    "Keep the meaning, names, numbers and the order of ideas. "
    "Do not add explanations, comments or notes. "
    "Output only the translation."
)

TRANSLATE_USER = "{text}"

SUMMARIZE_SYSTEM = (
    "You summarize transcripts of spoken voice messages. "
    "Decide the shape yourself: a short paragraph for a story, a bulleted list "
    "for several distinct points. Use only facts present in the text. "
    "Never invent details, names or numbers. Never mention that the text was "
    "spoken, transcribed or provided by a user. Write in the same language as "
    "the input. Output only the summary."
)

SUMMARIZE_USER = "{text}"


def translate_prompt(text: str) -> tuple[str, str]:
    return TRANSLATE_SYSTEM, TRANSLATE_USER.format(text=text)


def summarize_prompt(text: str) -> tuple[str, str]:
    return SUMMARIZE_SYSTEM, SUMMARIZE_USER.format(text=text)
