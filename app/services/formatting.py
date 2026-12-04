"""Text output helpers: HTML escaping for Telegram.

Why HTML and not Markdown: transcription text is arbitrary user speech and may
contain `*`, `_`, `[`, backticks. Telegram's MarkdownV2 rejects unescaped ones
and the whole message fails. HTML only needs `&`, `<`, `>` escaped, so the
transcript is safe to send as-is.
"""

from __future__ import annotations

import html

MAX_MESSAGE_CHARS = 4096


def escape(text: str) -> str:
    """Escape a fragment for parse_mode=HTML."""
    return html.escape(text, quote=False)


def plain(text: str) -> str:
    """A transcript as message text: escaped, so it always renders literally."""
    return escape(text.strip())


def unescape(text: str) -> str:
    """The inverse of `plain`: back to the characters the speaker actually said.

    Needed before handing a stored transcript to a model — otherwise it sees
    `&lt;b&gt;` instead of `<b>` and may translate the entities.
    """
    return html.unescape(text)


def bold(value: str) -> str:
    return f"<b>{escape(value)}</b>"


def code(value: str) -> str:
    return f"<code>{escape(value)}</code>"


def fit_escaped(escaped: str, limit: int = MAX_MESSAGE_CHARS) -> str:
    """Truncate already-escaped HTML without cutting an entity in half."""
    if len(escaped) <= limit:
        return escaped
    head = escaped[: limit - 1]
    # не оставляем недописанный &amp; / &lt; / числовой entity
    amp = head.rfind("&")
    if amp != -1 and ";" not in head[amp:]:
        head = head[:amp]
    # не оставляем открытый тег
    lt = head.rfind("<")
    gt = head.rfind(">")
    if lt > gt:
        head = head[:lt]
    return head.rstrip() + "…"
