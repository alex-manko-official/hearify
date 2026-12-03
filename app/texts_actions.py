"""Texts for the button layer."""

from __future__ import annotations

# --- keyboard messages ---
DELETED = "🗑 Transcript deleted."
STALE = "⌛ This transcript is no longer available. Please send the voice message again."
NOT_ALLOWED_CB = "⏳ This transcript belongs to another user."

# --- timestamps view ---
TIMESTAMP_HEADER = "⏱ <b>Timestamps</b>"
PLAIN_HEADER = "📄 <b>Plain text</b>"

# --- rerun ---
RERUN_BUSY = "🔁 Transcribing again…"
RERUN_NO_FILE = "🔁 The original audio is no longer available."
RERUN_FAILED = "😔 Re-run failed. The previous transcript is kept."

# --- GPU-only placeholders ---
TRANSLATE_PLACEHOLDER = (
    "🌐 <b>Translate</b>\n\n"
    "Translation needs a local model that runs on the GPU box.\n"
    "Not enabled on this machine."
)
SUMMARIZE_PLACEHOLDER = (
    "📝 <b>Summarize</b>\n\n"
    "Summarization needs a local LLM that runs on the GPU box.\n"
    "Not enabled on this machine."
)

# --- errors ---
ACTION_FAILED = "😔 Action failed: {detail}"
CALLBACK_EXPIRED = "This button is no longer valid."
