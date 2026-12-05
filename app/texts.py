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

# --- /commands: what every button and command does ---
COMMANDS_TEXT = (
    "<b>Hearify</b> — everything it can do.\n\n"
    "<b>Transcribe</b>\n"
    "Reply to a voice message with <code>@{username}</code> in any chat — I do not "
    "need to be a member. In private, just send me the audio.\n\n"
    "<b>Buttons under a transcript</b>\n"
    "⏱ <b>Timestamps</b> / 📄 <b>Plain text</b> — switch between paragraphs and "
    "<code>[0:12]</code> blocks.\n"
    "🔁 <b>Transcribe as…</b> — re-run with a fixed language, or back to auto.\n"
    "🌐 <b>Translate</b> — into English or Russian.\n"
    "📝 <b>Summarize</b> — a short written summary.\n"
    "🗑 <b>Delete</b> — clear the transcript.\n\n"
    "<b>Commands</b>\n"
    "/start — how to use me\n"
    "/help — full instructions\n"
    "/commands — this list\n"
    "/privacy — what I store\n"
    "/id — this chat's id"
)

# --- /privacy: the data policy, in plain words ---
PRIVACY_TEXT = (
    "<b>What I keep</b>\n"
    "Audio is downloaded, transcribed, then deleted. I keep the transcript text "
    "and the original <code>file_id</code>, and only so the buttons work.\n\n"
    "Transcripts live for <b>{ttl} hours</b>, then expire. After that the buttons "
    "answer “no longer available”.\n\n"
    "Speech recognition runs on this machine. No audio and no text is sent to an "
    "external service.\n\n"
    "I store usage counters (who, when, how many seconds) to enforce rate limits."
)

# --- /id ---
CHAT_ID = "This chat: <code>{chat_id}</code>\nYour id: <code>{user_id}</code>"

# --- statuses ---
BUSY = "🎤 Transcribing…"
BUSY_TITLE = "Transcribing…"
RESULT_TITLE = "Transcript"

# --- errors and limits ---
NO_VOICE = "🎤 No voice message found. Reply to a voice message and mention @{username}."
NO_SPEECH = "🎤 No speech detected in that voice message."
FAILED = "😔 Could not transcribe: {detail}"
FAILED_GENERIC = "😔 Could not transcribe. Please try again later."
TOO_LONG = "🎤 Voice message is too long: {duration}. Maximum is {limit}."
TOO_LONG_AFTER_DOWNLOAD = "🎤 Voice message is too long: {duration}."
TOO_FREQUENT = "⏳ Too many requests{suffix}. Please slow down."

# --- daily quota (LLM only; transcription has none) ---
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
