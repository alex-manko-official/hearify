# Hearify — Telegram voice message transcriber

A Telegram bot that transcribes voice messages **without being added to the chat**.

You reply to a voice message, mention `@HearifyBot`, and the bot posts the transcript
right there in the chat. It also works in private conversations between two people,
and in its own private chat.

Everything runs locally: `faster-whisper` on your own machine, no external API calls
for speech recognition.

Built on `aiogram 3.34` (Telegram Bot API 10.5, guest mode) and `faster-whisper`.

---

## Features

### Transcribing

| | |
|---|---|
| **Works without being added** | Reply to a voice message in any chat and mention `@HearifyBot`. Guest mode hands the bot the message it replies to, so membership is not needed. Works in group chats and in private conversations between two people. |
| **Private chat** | Send a voice message, video note, audio file — or a document whose MIME type is `audio/*` or `video/*`. |
| **Video notes and videos** | Both are accepted; the audio track is extracted. |
| **Language** | Detected automatically. A transcript is **never translated**: it stays in the source language. |
| **Long audio** | Up to `MAX_VOICE_SECONDS` (600 s / 10 min by default). Anything longer is refused **before** download, so no bandwidth is spent. |
| **Truncation** | A transcript longer than `MAX_MESSAGE_CHARS` (4096) is cut to fit one Telegram message. |
| **Reply to the bot** | Answering the bot's own message ("thanks" under a transcript) is ignored: no "No voice message found", no help text, no status. Audio in the reply still transcribes normally. |

### Result buttons

Every transcript arrives with an inline keyboard. A button edits **the same message** — the chat never fills with duplicates. Every submenu has a `← Back` that returns to the main keyboard.

| Button | What it does |
|---|---|
| `⏱ Timestamps` / `📄 Plain text` | Toggle between paragraphs and `[0:12] text` blocks |
| `🔁 Transcribe as…` → `RU` / `EN` / `Auto` | Re-run ASR on the original audio with a fixed language, or back to auto-detect |
| `🗑 Delete` | Clear the transcript (guest) or delete the message (private chat) |
| `🌐 Translate` → `EN` / `RU` | Translate into English or Russian with the local model |
| `📝 Summarize` | A short summary written by the local model, always as flowing prose — never a bullet list |

The last two are hidden entirely while `GPU_ACTIONS=False`. They need the local LLM — see [Local LLM](#local-llm-translate--summarize).

### Progress and feedback

| | |
|---|---|
| **Live transcript** | The placeholder fills in with the real text as Whisper decodes it; a `▍` cursor marks the growing end |
| **Live AI answer** | Translate/Summarize stream the model's answer into the same message under the result header |
| **`typing…`** | Private chats only; guest mode cannot use it because the bot is not a member |

The text is throttled to five edits per second (`STREAM_INTERVAL_SECONDS=0.2`, the fastest rate Telegram tolerates before it starts returning 429) and switches off with `STREAMING=False`. Details in [Live transcript](#live-transcript).

### Commands and limits

| Command | Where | What it does |
|---|---|---|
| `/start` | Private | Short intro and how to summon the bot |
| `/help` | Anywhere | Full instructions |
| `/commands` | Anywhere | Every command and button in one message |
| `/privacy` | Anywhere | What is stored, for how long, and where it runs |
| `/id` | Anywhere | This chat's id and your own |
| `/stats` | Private, admins | Last 24 h: requests, successes, users, seconds of audio |

The whole list is registered with `set_my_commands`, so `typing /` shows it. Private
chats get all six; groups get only `/help` and `/privacy`, because the rest is noise
in someone else's conversation. `/stats` is admin-only: it used to check
`ALLOWED_USER_IDS`, which is empty by default, so anyone could read the metrics.

- **Open to everyone.** `ALLOWED_USER_IDS` is empty by default; a non-empty list turns the bot into a whitelist.
- **Unlimited transcriptions** — no daily cap on ASR.
- **Free tier on AI actions** — 3 translate/summarize actions per rolling 24 h. Admins in `ADMIN_USER_IDS` have no limits. See [Free tier and quotas](#free-tier-and-quotas).
- **Burst protection** — `RATE_PER_USER_MINUTE` / `RATE_PER_USER_HOUR` stop scripted abuse on transcriptions and on re-runs alike.
- **Failures are not counted** against the LLM quota.

### Privacy

Audio is downloaded, transcribed and discarded. Only the transcript text and the original `file_id` are kept, and only for `TRANSCRIPT_TTL_HOURS` (24 h) — they exist so the buttons can work. Model weights run locally; no audio or text leaves the machine. See [Data policy](#data-policy).

---

## How it works

```
Telegram ──guest_message──> aiogram Dispatcher
                                │
                        handlers/guest.py       validation, rate limit
                                │
                        services/transcribe.py  download → ASR → text
                                │
                        asr/engine.py           faster-whisper, loaded once
                                │
                        answerGuestQuery / editMessageText
```

Guest mode gives the bot a dedicated `guest_message` update that contains the
summoning message **and the message it replies to** — that is how the bot gets the
voice file without being a chat member. The reply goes through `answerGuestQuery`,
which accepts exactly one `InlineQueryResult`.

### Two-phase reply

`answerGuestQuery` gives no way to edit a message later by chat/message id, so:

1. Immediately answer with a placeholder (`🎤 Transcribing…`) — this tells the user
   the bot picked the voice message up.
2. After transcription, replace that message via
   `editMessageText(inline_message_id=...)` using `SentGuestMessage.inline_message_id`.

If the edit fails, the bot falls back to sending the transcript as a second answer.

There is no typing indicator in guest mode: the bot is not a chat member, so
`sendChatAction` fails with `PEER_ID_INVALID`. The placeholder is the only option.

### Live transcript

Telegram bots cannot show a native progress bar, and an invented one lies: it
would guess at a stage the engine never reports. Instead the message being
transcribed is filled in with **real text as the engine decodes it**, with a
`▍` cursor after the last word.

The decoder is chunky, though: faster-whisper hands over a whole segment at once,
often 100+ characters, and rendering that in one edit looks like a paste. So the
decoded text becomes a *target* and the worker **types it out** a word or two at
a time, speeding up when a large backlog is waiting. A 90 s clip arrives as ~28
edits of ~15 characters each instead of 4 edits of ~140.

Translate and Summarize do the same with the model's answer: the result header
appears immediately and the answer grows under it, token by token.

Both are one message edit loop, and that imposes four hard rules, all covered
by tests:

1. **Pushes never block the decoder.** `push()` only stores the target text and
   wakes a worker; the ASR thread returns immediately. A slow Telegram edit can
   never stall recognition.
2. **One worker owns every edit, so order is guaranteed.** The message only ever
   grows: the worker reveals a prefix, never a prefix that moves backwards.
3. **Edits are paced at `STREAM_INTERVAL_SECONDS` (0.2 s).** The old "one edit
   per second" figure is folklore — measured against the live bot, 60
   back-to-back edits were accepted. 0.2 s is well inside the limit and looks
   continuous. A slice is capped at ~24 characters, so even a huge backlog
   arrives in readable steps.
4. **The worker is drained then stopped before the result is written, and
   `stop()` waits for the edit already on the wire.** Without the drain, text
   still buffered at the end would appear as one final jump; without the wait, a
   late edit could land *after* the final transcript and truncate it. The handler
   also captures any failure and handles it only after `stop()`, so an error path
   can never race a live edit.

A rejected edit is non-fatal: "message is not modified" is ignored, flood control
is honoured by pausing for the `retry_after` Telegram returns, and the run
resumes — one bad edit must not leave the message stuck mid-sentence.

The growing text is capped and truncated with the same entity-safe helper as the
final transcript, so a long recording never produces an oversized message.

Set `STREAMING=False` to send a static `🎤 Transcribing…` placeholder instead.
Guest mode has no `typing…` indicator: the bot is not a chat member, so
`sendChatAction` fails with `PEER_ID_INVALID`. The growing message is the only
progress signal there.

### Formatting

All bot output uses `parse_mode=HTML`. Transcripts are escaped, so speech
containing `*`, `_`, backticks or `<tag>` renders literally instead of breaking
the message (MarkdownV2 would reject it). HTML only needs `&`, `<`, `>` escaped.

The transcript itself is never translated: it stays in the language Whisper detected.

### Buttons

Two buttons carry the common cases, everything else lives behind `More`:

```
[ 📝 Summarize ] [ ⋯ More ]
[        🗑 Delete        ]
```

Five full-width rows pushed the transcript itself off the screen on a phone. `More`
holds the rest — the timestamp toggle, Translate and Transcribe as… — and `Back`
returns to this row without toggling the view. Pressing a button edits **the same
message**; no new messages appear in the chat.

Without a local model (`GPU_ACTIONS=False`) there is no Summarize, so the toggle
takes its place rather than leaving a lone button on the row.

Colour marks only what it can distinguish, everything else stays a normal button:

| Colour | Meaning | Buttons |
|---|---|---|
| **success** (green) | the main action of this keyboard | Summarize |
| **primary** (blue) | navigation only | More, Back |
| **danger** (red) | irreversible | Delete only |
| plain | alternatives of equal weight | Timestamps, Translate, Transcribe as…, language choices |

The buttons inside `More` are deliberately uncoloured. They are a list of
alternatives, not a call to action, and colouring all of them turned the column
into a traffic light that said nothing.

Delete is also the last row, alone: it used to share a row with a harmless toggle,
so aiming at one could hit the other.

The Bot API accepts exactly `danger`, `primary` and `success`, and **rejects the
whole request** on anything else, so the values are pinned by a test.

Callbacks arrive with `inline_message_id` (guest) or `chat_id` + `message_id`
(private chat), so the handler resolves the target with one rule.

`Transcribe as…` needs the original `file_id`, so it is stored alongside the
transcript. This is why transcripts are kept for a while — see [Data policy](#data-policy).

---

## Local LLM (Translate / Summarize)

Text generation runs on **CTranslate2**, the same engine Whisper already uses.
No `torch`, no `transformers`: `ctranslate2.Generator` loads a CT2-converted model
and `tokenizers` (already a faster-whisper dependency) does the tokenizing. The
buildpack install therefore stays the same size, and `requirements.txt` does not
change.

Model: **Qwen2.5-7B-Instruct, int8 CTranslate2** — 7.6 GB on disk. Measured on the
RTX 5090: Whisper sits at ~2.2 GB and the model takes it to ~11.8 GB, so plan for
about **9.5 GB of free VRAM** while a translation or summary runs. Loaded
**lazily**, on the first button press, so that VRAM is not held while nobody uses it
— the first call pays ~6 s for the load, later ones do not. Weights are downloaded
once into `LLM_CACHE_DIR` (`data/llm`), which lives on the persistent volume.

```powershell
GPU_ACTIONS=True      # shows the buttons AND builds the model
LLM_MODEL=jncraton/Qwen2.5-7B-Instruct-ct2-int8
LLM_DEVICE=cuda
LLM_COMPUTE_TYPE=int8
```

If the model cannot be loaded, the button answers "local model is not available"
and the original transcript is put back — the message is never left half-edited.

---

## Free tier and quotas

The bot is open to everyone. **Transcriptions have no daily quota** — only the
burst limit applies, so a scripted loop is still stopped but a person can
transcribe as much as they want. Translate and Summarize keep a rolling 24-hour
allowance:

| Quota | Default |
|---|---|
| Transcriptions | no limit |
| Translate + Summarize | 3 per 24 h combined |

When the LLM quota runs out the bot says so and does nothing else. A slot is
reserved the moment you press the button and returned if the model fails, so a
failure never costs an action — but six presses fired in the same second cannot
all slip past a limit of three either.

The window is rolling, not a calendar day — no timezone is involved, and a restart
of the process cannot hand out a fresh allowance, because everything is counted in
SQLite.

Users listed in `ADMIN_USER_IDS` never hit the LLM limit.

---

## Requirements

- Python 3.11+
- ~500 MB disk for the `small` model (on the GPU box `large-v3-turbo` is ~1.6 GB);
  the local LLM adds ~7.6 GB, kept on the volume
- No external `ffmpeg`: PyAV ships FFmpeg libraries inside the wheel

> **PyAV pin matters.** `faster-whisper 1.2.1` calls `av.open(..., metadata_errors=...)`,
> which `av >= 17` removed. `requirements.txt` pins `av==16.1.0`. Without the pin,
> every transcription fails with `TypeError: open() got an unexpected keyword argument`.

---

## Setup

```powershell
git clone https://github.com/alex-manko-official/hearify.git
cd hearify
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
# put BOT_TOKEN into .env
.\.venv\Scripts\python.exe app\main.py
```

First start downloads the model and warms it up (a few seconds once the weights are
cached), then polls.

### BotFather

1. Create a bot, copy the token into `.env`.
2. Open the BotFather MiniApp → **Guest Mode** → enable.
3. **Turn inline mode off** (`/setinline` → disable, or the bot does it itself on
   startup). While inline mode is on, Telegram clients treat `@YourBot` as an
   inline query: the send button turns into a cross and the message cannot be sent.

The bot checks both on startup, logs a warning, and disables inline mode
automatically.

---

## Configuration

All settings live in `.env`:

| Variable | Default | Meaning |
|---|---|---|
| `BOT_TOKEN` | — | Bot token from BotFather |
| `ASR_MODEL` | `small` | `small` locally, `large-v3-turbo` on the GPU box |
| `ASR_DEVICE` | `cpu` | `cpu` or `cuda` |
| `ASR_COMPUTE_TYPE` | `int8` | `int8` on CPU, `float16` on CUDA |
| `ASR_LANGUAGE` | *(empty)* | Empty = auto-detect. `ru` skips detection |
| `ASR_BEAM_SIZE` | `1` | 1 is fastest, 5 is slightly more accurate |
| `MODELS_DIR` | `models` | Where faster-whisper downloads weights |
| `MAX_VOICE_SECONDS` | `600` | Longer audio is refused before download |
| `RATE_PER_USER_MINUTE` | `3` | Per-user sliding window |
| `RATE_PER_USER_HOUR` | `20` | Per-user sliding window |
| `RATE_GLOBAL_CONCURRENCY` | `2` | Jobs allowed in flight; the engine still runs them one at a time |
| `ALLOWED_USER_IDS` | *(empty)* | Empty = everyone. Comma-separated = whitelist |
| `DB_PATH` | `data/voice2text.db` | SQLite with metrics and transcripts |
| `LOG_LEVEL` | `INFO` | |
| `MAX_MESSAGE_CHARS` | `4096` | Transcript is truncated to fit one message |
| `TRANSCRIPT_TTL_HOURS` | `24` | How long transcript text is kept for buttons |
| `STREAMING` | `True` | Type the transcript out while ASR/LLM decode |
| `STREAM_INTERVAL_SECONDS` | `0.2` | Gap between live edits (measured limit is far looser) |
| `GPU_ACTIONS` | `False` | Show Translate/Summarize buttons; also builds the local LLM |
| `LLM_MODEL` | `jncraton/Qwen2.5-7B-Instruct-ct2-int8` | CTranslate2 model used for Translate/Summarize |
| `LLM_DEVICE` | `cuda` | `cuda` on the GPU box, `cpu` elsewhere |
| `LLM_COMPUTE_TYPE` | `int8` | Quantization of the generator |
| `LLM_MAX_TOKENS` | `1024` | Answer length cap |
| `LLM_TIMEOUT_SECONDS` | `60` | A generation that runs longer ends with an error |
| `LLM_CACHE_DIR` | `data/llm` | Where model weights are downloaded (keep it on the volume) |
| `DAILY_LLM_LIMIT` | `3` | Free tier: translations + summaries per rolling 24 h |
| `ADMIN_USER_IDS` | *(empty)* | Comma-separated user ids with no LLM quota |
| `TG_API_IP_FALLBACK` | *(empty)* | Pin `api.telegram.org` to a specific IP |
| `TG_API_PROXY` | *(empty)* | Reserved |

### `TG_API_IP_FALLBACK`

Some ISPs block specific Telegram datacenter IPs. Symptom: `getMe` works sometimes
and times out otherwise, or every call fails with `ClientConnectorError`.

Set it to an IP that works for you:

```powershell
curl.exe -s -o NUL -w "%{http_code}`n" --resolve "api.telegram.org:443:149.154.167.220" `
  "https://api.telegram.org/bot<TOKEN>/getMe"
```

The bot then resolves `api.telegram.org` to that IP while keeping correct SNI.

### Speed notes (CPU)

Language auto-detection always pads the clip to 30 s, which costs ~4 s per request
regardless of audio length. On a 10 s clip: **8.6 s auto** vs **4.8 s with
`ASR_LANGUAGE=ru`**. Set a fixed language for single-language deployments, or use
the `Transcribe as…` button to pin a language per message.

---

## Data policy

- The downloaded audio lives in a temp file and is deleted in a `finally` block
  after transcription, including on errors.
- **Transcript text is stored for `TRANSCRIPT_TTL_HOURS` (default 24 h)** in
  `data/voice2text.db`, keyed by message. Buttons need the text to edit the
  message, and re-transcription needs the original `file_id`. Expired rows are
  swept on startup and every 30 minutes after that, so the TTL is real and not
  "until the next deploy". `Delete` removes the row immediately.
- Metrics also go to SQLite: timestamp, user id, chat id, audio duration, ASR time,
  character count, status, model name.
- `/stats` (private chat, admins only) prints the last 24 hours from the metrics table.
- To purge everything: stop the bot and delete `data\voice2text.db`.

Local-only by design: audio and text never leave the machine running the bot.
Translate and Summarize run a downloaded model **on that same machine** — the
transcript is not sent to any external API.

---

## Running as a Windows service

NSSM (`winget install NSSM.NSSM`). From an **elevated** PowerShell in the project root:

```powershell
.\deploy\windows\install-service.ps1
```

That registers `HearifyBot`, sets the working directory, redirects stdout/stderr to
`data\service-*.log`, and configures restart-on-crash.

```powershell
nssm restart HearifyBot     # apply code changes
nssm stop HearifyBot
nssm remove HearifyBot confirm
```

Without NSSM: `.\deploy\windows\restart.ps1` runs it as a plain background process
(it dies on reboot — use NSSM or Task Scheduler for persistence).

---

## Deploying to Coolify

The bot runs as a Coolify application built with the **railpack** buildpack — there
is no `Dockerfile` in the repo, deliberately: railpack reads `requirements.txt`,
creates a venv and installs the model dependencies itself. Adding a Dockerfile would
silently take over the build.

Settings that must not be changed:

| Setting | Value |
|---|---|
| Start command | `/app/.venv/bin/python -m app.main` |
| Port | `8000` |
| GPU | `--gpus all` |
| Health check | disabled |
| `LD_LIBRARY_PATH` | the cublas/cudnn dirs inside the venv |

The health check stays off: a bot that is up but cannot reach Telegram is not a
condition a health check can distinguish cheaply, and flapping on a healthy
instance is worse than the failure it would catch. The real problem was that a
fatal error left a *live* process behind, and that is fixed in code rather than
by polling:

- **Startup survives dropped connections.** `_connect()` retries the `getMe` +
  `deleteWebhook` handshake with exponential backoff (2 s → 60 s). The box
  reaches Telegram only through a pinned datacenter IP and individual
  connections do get reset. Auth errors are not retried.
- **A fatal error actually exits.** ctranslate2 leaves ~20 native threads that
  CPython waits on forever, so an unhandled exception used to print a traceback
  and then sit at 0% CPU while Docker reported `Up`. `os._exit` after the loop
  unwinds makes the container stop, so `unless-stopped` restarts it in seconds.

Both are covered by tests. Verified by running the pre-fix image against the
same fatal error: it stayed `running=true` with 20 threads at 0.07% CPU; the
fixed image exits with code 1.

### Auto-deploy

Pushing to `main` deploys itself with about a minute of latency. Coolify cannot poll
a repository in this build, and the box has no public URL for a GitHub webhook, so a
systemd timer on the box watches GitHub instead:

```bash
systemctl status hearify-autodeploy.timer
journalctl -u hearify-autodeploy.service -n 30 -o cat
```

See [`deploy/autodeploy/README.md`](deploy/autodeploy/README.md) for the script, the
retry rules and the recovery steps.

---

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

185 tests, no network and no model download: ASR is replaced by `FakeEngine`,
Telegram calls are captured by a fake `Bot`, and the LLM is a stub. Several
tests exist purely as regression pins for bugs that reached production — the
message that exceeded 4096 characters, the callback answered twice, the quota
bypassed by six simultaneous presses, the Delete that kept the row, the "No
voice message found" that answered a "thanks" under a transcript.

```
tests/test_text.py          segment → paragraph assembly, truncation
tests/test_formatting.py    HTML escaping, entity-safe truncation
tests/test_limits.py        burst limits, failed requests not counted
tests/test_commands.py      command menu scopes, every listed command handled
tests/test_guest_flow.py    handler logic: no voice, reply to the bot, too long, whitelist, no daily cap
tests/test_transcripts.py   storage, TTL, schema migration
tests/test_callbacks.py     callback routing, keyboards, re-run, Back
tests/test_llm.py           prompt assembly, quotas, prose summaries, timeouts
tests/test_animation.py     live transcript, throttling, the stop() race
tests/test_streaming.py     ASR segment stream, LLM token stream
tests/test_startup.py       handshake retries, exit after a fatal error
```

Lint and format:

```powershell
.\.venv\Scripts\ruff.exe check app tests scripts
.\.venv\Scripts\ruff.exe format app tests scripts
```

## Benchmarks

```powershell
.\.venv\Scripts\python.exe scripts\bench_asr.py tests\fixtures\sample_ru.mp3
.\.venv\Scripts\python.exe scripts\bench_asr.py audio.ogg --model large-v3-turbo --device cuda --compute-type float16
```

Prints load time, RTF (real-time factor), language, text and memory.

Measured on a laptop (Ryzen 7 7730U, no CUDA, `small`/`int8`):

| Audio | Auto language | `language=ru` |
|---|---|---|
| 10.4 s | 8.6 s (RTF 0.84) | 4.8 s (RTF 0.49) |

---

## Moving to a GPU box (RTX 5090)

1. NVIDIA driver, CUDA 12.8+ runtime.
2. `ctranslate2>=4.9.1` — the first release with Blackwell (sm_120) build targets.
   Already pinned in `requirements.txt`.
3. `.env`:
   ```ini
   ASR_MODEL=large-v3-turbo
   ASR_DEVICE=cuda
   ASR_COMPUTE_TYPE=float16
   RATE_GLOBAL_CONCURRENCY=4
   ```
4. Model name: just `large-v3-turbo` — faster-whisper resolves it to
   `mobiuslabsgmbh/faster-whisper-large-v3-turbo` itself.
5. Verify: `scripts\bench_asr.py` should show RTF ≈ 0.02–0.05 (measured median on
   this box: 0.035).

The model warms up at startup with a 1 s silence clip, so the first real request
does not pay the kernel-compilation cost.

Startup warm-up is not enough on a laptop GPU. The card drops out of boost when
idle, and the first message after a gap pays for waking it: measured on the
school box, 146 ms while warm, 1.7 s after five idle minutes, 27.8 s after three
idle hours. A background task therefore decodes the same silent second every
`GPU_KEEPALIVE_SECONDS` (120 s) — the cheapest call that touches the real path —
so the cost never lands on a user. It logs at debug level and a failed probe is
ignored rather than allowed to kill the loop.

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Cross instead of send button when typing `@bot` | inline mode enabled | bot disables it on startup; restart the Telegram client |
| `TypeError: open() got an unexpected keyword argument 'metadata_errors'` | `av >= 17` | `pip install av==16.1.0` |
| `ClientConnectorError` / timeout to `api.telegram.org` | ISP blocks that DC IP | set `TG_API_IP_FALLBACK` |
| Bot replies `undefined` / `[object Object]` | calling `bot.me` without `await` | `me()` is a coroutine in aiogram 3.34 |
| Placeholder never replaced | `editMessageText` failed | check log; bot falls back to a second answer |
| `Conflict: terminated by other getUpdates` | two bot instances | kill the duplicate |
| Buttons answer "no longer available" | transcript expired (`TRANSCRIPT_TTL_HOURS`) | resend the voice message |
| Slow on CPU | auto-detect pads to 30 s | set `ASR_LANGUAGE=ru` |

Logs: `data\bot.log` (application) and `data\run_stdout.txt` / `data\run_stderr.txt`
(manual runs).

---

## License

MIT — see [LICENSE](LICENSE).

Third-party: `faster-whisper` (MIT), `aiogram` (MIT), `ctranslate2` (MIT),
`PyAV` (BSD-3-Clause), Whisper model weights (MIT, downloaded at runtime — not
bundled here).
