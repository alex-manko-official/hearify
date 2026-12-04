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

# --- LLM actions ---
TRANSLATE_BUSY = "🌐 Translating…"
TRANSLATE_CHOOSE = "🌐 <b>Translate to</b>"
TRANSLATE_RESULT_HEADER = "🌐 <b>Translated to {lang}</b>"
SUMMARIZE_BUSY = "📝 Summarizing…"
SUMMARIZE_HEADER = "📝 <b>Summary</b>"
LLM_FAILED = "😔 The model could not answer. Original text is kept."
LLM_UNAVAILABLE = (
    "🌐 <b>Local model is not available</b>\n\n"
    "This instance runs without an LLM, so translation and summarization are off."
)

# Stage labels for the animated bar while the local model works. The model is
# loaded lazily, so the first press of the day spends most of its time here.
STAGE_LOAD_MODEL = "Waking up the model"
STAGE_THINK = "Thinking"
STAGE_POLISH = "Writing the answer"

# --- errors ---
ACTION_FAILED = "😔 Action failed: {detail}"
CALLBACK_EXPIRED = "This button is no longer valid."
