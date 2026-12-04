"""All user-facing strings. English only.

Transcriptions themselves are never translated: the reply text is whatever
Whisper produced, in the source language.
"""

from __future__ import annotations

# --- bot dialogs (private chat) ---
START_TEXT = (
    "Hi! I transcribe voice messages.\n\n"
    "In any chat: reply to a voice message with <code>@{username}</code>\n"
    "Here in private: just send me a voice message\n\n"
    "/help — more details."
)

HELP_TEXT = (
    "<b>Hearify</b> — voice message transcription.\n\n"
    "<b>In any chat:</b>\n"
    "1. <b>Reply</b> to a voice message.\n"
    "2. Mention <code>@{username}</code>.\n"
    "3. I reply with the transcript.\n\n"
    "No need to add me to the chat — private conversations work too.\n\n"
    "<b>In private with me:</b> just send a voice message, video note or audio file."
)

NOT_ALLOWED_PRIVATE = "This bot is private."
NOT_ALLOWED_SILENT = ""

# --- statuses ---
BUSY = "🎤 Transcribing…"
BUSY_TITLE = "Transcribing…"
RESULT_TITLE = "Transcript"

# Stage labels for the animated progress bar. Shown in the placeholder while the
# work runs; the last frame lingers until the real text replaces the message.
STAGE_DOWNLOAD = "Downloading audio"
STAGE_LISTEN = "Listening"
STAGE_WRITE = "Writing it down"
STAGE_DONE = "Almost there"

# --- reactions on the source voice message ---
REACTION_SEEN = "👀"
REACTION_DONE = "✅"
REACTION_FAILED = "😢"

# --- errors and limits ---
NO_VOICE = "🎤 No voice message found. Reply to a voice message and mention @{username}."
NO_SPEECH = "🎤 No speech detected in that voice message."
FAILED = "😔 Could not transcribe: {detail}"
FAILED_GENERIC = "😔 Could not transcribe. Please try again later."
TOO_LONG = "🎤 Voice message is too long: {duration}. Maximum is {limit}."
TOO_LONG_AFTER_DOWNLOAD = "🎤 Voice message is too long: {duration}."
TOO_FREQUENT = "⏳ Too many requests{suffix}. Please slow down."

# --- daily quotas (free tier) ---
DAILY_TRANSCRIBE_LIMIT = (
    "⏳ Daily limit reached: {n} transcriptions per 24 hours.\n"
    "The limit resets as the oldest requests age out."
)
DAILY_LLM_LIMIT = (
    "⏳ Daily limit reached: {n} translations and summaries per 24 hours.\n"
    "The limit resets as the oldest requests age out."
)

# --- rate limit reasons ---
RATE_PER_MINUTE = "max {n} per minute"
RATE_PER_HOUR = "max {n} per hour"

# --- transcription service details ---
DETAIL_TIMEOUT = "download took longer than 2 minutes"
DETAIL_DOWNLOAD = "could not download the voice message"
DETAIL_EMPTY_FILE = "the file is empty"
DETAIL_UNKNOWN = "unknown error"
DETAIL_ASR = "recognition failed"

# --- admin ---
ADMIN_STATS = (
    "Last 24h: {total} requests, {ok} successful, {users} users, {seconds:.0f} s of audio."
)
ADMIN_UNEXPECTED = "😔 Something went wrong: {detail}"
