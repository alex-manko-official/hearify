# Hearify — Telegram voice message transcriber

A Telegram bot that transcribes voice messages **without being added to the chat**.

You reply to a voice message, mention `@HearifyBot`, and the bot posts the transcript
right there in the chat. It also works in private conversations between two people,
and in its own private chat.

Everything runs locally: `faster-whisper` on your own machine, no external API calls
for speech recognition.

Built on `aiogram 3.34` (Telegram Bot API 10.5, guest mode) and `faster-whisper`.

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

### Formatting

All bot output uses `parse_mode=HTML`. Transcripts are escaped, so speech
containing `*`, `_`, backticks or `<tag>` renders literally instead of breaking
the message (MarkdownV2 would reject it). HTML only needs `&`, `<`, `>` escaped.

The transcript itself is never translated: it stays in the language Whisper detected.

### Buttons

Under each transcript there is an inline keyboard. Pressing a button edits **the
same message** — no new messages in the chat.

| Button | What it does |
|---|---|
| `⏱ Timestamps` / `📄 Plain text` | Toggle between paragraphs and `[00:12] text` blocks |
| `🔁 Transcribe as…` → `RU` / `EN` / `Auto` | Re-run ASR on the original audio with a fixed language |
| `🗑 Delete` | Clear the transcript (guest) or delete the message (private chat) |
| `🌐 Translate`, `📝 Summarize` | Only when `GPU_ACTIONS=True`; otherwise hidden |

Callbacks arrive with `inline_message_id` (guest) or `chat_id` + `message_id`
(private chat), so the handler resolves the target with one rule.

`Transcribe as…` needs the original `file_id`, so it is stored alongside the
transcript. This is why transcripts are kept for a while — see [Data policy](#data-policy).

---

## Requirements

- Python 3.11+
- ~500 MB disk for the `small` model (`large-v3-turbo` adds ~1.6 GB)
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

First start downloads the model and warms it up (~20–30 s), then polls.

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
| `ASR_WORKERS` | `1` | Model instances |
| `MAX_VOICE_SECONDS` | `600` | Longer audio is refused before download |
| `RATE_PER_USER_MINUTE` | `3` | Per-user sliding window |
| `RATE_PER_USER_HOUR` | `20` | Per-user sliding window |
| `RATE_GLOBAL_CONCURRENCY` | `2` | Parallel transcriptions |
| `ALLOWED_USER_IDS` | *(empty)* | Empty = everyone. Comma-separated = whitelist |
| `DB_PATH` | `data/voice2text.db` | SQLite with metrics and transcripts |
| `LOG_LEVEL` | `INFO` | |
| `MAX_MESSAGE_CHARS` | `4096` | Transcript is truncated to fit one message |
| `TRANSCRIPT_TTL_HOURS` | `24` | How long transcript text is kept for buttons |
| `GPU_ACTIONS` | `False` | Show Translate/Summarize buttons |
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

**Not optional on the deploy host.** It was measured from inside a container there:

| Endpoint | Result |
|---|---|
| `149.154.167.220:443` | open |
| `149.154.166.110:443` (DNS default) | timeout |
| `149.154.175.50:443` | timeout |
| `github.com` | open |
| `google.com` | timeout |

So the default DNS answer is blackholed and the bot would hang on startup without
the fallback. Keep `TG_API_IP_FALLBACK=149.154.167.220` in production.

> Do not judge connectivity by a raw TCP connect: `huggingface.co` fails a TCP test
> against its IPv6 address while HTTPS over IPv4 returns `200`. Verify with a real
> HTTP request.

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
  pruned on startup.
- Metrics also go to SQLite: timestamp, user id, chat id, audio duration, ASR time,
  character count, status, model name.
- `/stats` (private chat) prints the last 24 hours from the metrics table.
- To purge everything: stop the bot and delete `data\voice2text.db`.

Local-only by design: audio and text never leave the machine running the bot.

---

## Docker

The image needs **no `apt-get`**: every runtime dependency ships inside its
manylinux wheel. `ctranslate2 4.9.1` bundles `libgomp` in
`ctranslate2.libs/libgomp-*.so.1.0.0` and links only against `libstdc++`,
`libgcc_s`, `libm`, `libpthread`, `libc`. `av` bundles FFmpeg, so no system
`ffmpeg`. This matters on networks where `deb.debian.org:443` is blocked.

```powershell
docker build -t hearify .
docker run --rm hearify python -c "import ctranslate2, av, faster_whisper, onnxruntime; print('ok')"
# ok
```

Run it:

```powershell
docker run -d --name hearify `
  -e BOT_TOKEN=<token> `
  -e TG_API_IP_FALLBACK=149.154.167.220 `
  -v hearify-data:/app/data `
  --restart unless-stopped `
  hearify
```

### State and volumes

Everything stateful lives under **`/app/data`**, so one volume covers it:

| Path inside the container | What it is |
|---|---|
| `/app/data/voice2text.db` | SQLite: metrics + transcripts for the buttons |
| `/app/data/models/` | Whisper weights, downloaded on first start |
| `/app/data/bot.log` | application log (with rotation) |
| `/app/data/tmp/` | warm-up clip |
| `/app/data/heartbeat` | touched every 30 s, read by `HEALTHCHECK` |

The directory is created in the image and owned by uid `10001`, so a fresh
named volume inherits the right permissions. For a **bind mount** on a Linux host,
fix ownership first:

```bash
sudo chown -R 10001:10001 /srv/hearify-data
```

The model is deliberately **not** baked into the image: `ASR_MODEL` stays a runtime
decision, and the image stays ~800 MB instead of growing by 0.5–1.6 GB. Cost: the
first start downloads it from `huggingface.co` (the host reaches it over HTTPS).
`HEALTHCHECK` therefore uses `--start-period=180s`.

### Healthcheck

The bot listens on no port, so a TCP check would report a healthy container even
with a stuck polling loop. Instead a background task touches `/app/data/heartbeat`
every 30 s and the healthcheck requires the mtime to be younger than 120 s.
A frozen event loop stops touching the file and the container goes `unhealthy`.

The task starts **before** the model is built, so the heartbeat is alive during the
cold start too; `--start-period=180s` covers a warm volume. On a truly cold volume
the model download (~470 MB for `small`) can take longer than that, so the first
few healthcheck failures are expected.

```powershell
docker inspect --format '{{.State.Health.Status}}' hearify
```

### Why the process force-exits

Once a `WhisperModel` is loaded, `ctranslate2` keeps non-daemon threads alive and
the interpreter never leaves `asyncio.run()` — it sleeps forever instead of
returning. In a container that is the worst failure mode: the process stays `Up`,
`restart: unless-stopped` never fires, and only the healthcheck notices.

Measured on a real build: after `TelegramUnauthorizedError` the container sat
`Up 11 minutes` with `ExitCode=0` and no heartbeat. `main.py` therefore ends every
run through `os._exit(code)` so a fatal error exits with code 1 and the orchestrator
restarts the container.

### docker-compose.coolify.yml

For **local verification only**. Coolify ignores it: the platform builds with its
own build pack and sets persistent storage in its UI. Configure the same two things
there by hand:

- Build Pack: **Dockerfile**
- Persistent storage: volume mounted at **`/app/data`**

```powershell
docker compose -f docker-compose.coolify.yml up --build
```

---

## Deploying to Coolify

1. Create a resource from the GitHub repo, build pack **Dockerfile**.
2. Environment variables:

   | Variable | Value | Secret |
   |---|---|---|
   | `BOT_TOKEN` | token from BotFather | **yes** |
   | `TG_API_IP_FALLBACK` | `149.154.167.220` | no — **required**, see above |
   | `ASR_MODEL` | `small` (`large-v3-turbo` on a GPU host) | no |
   | `ASR_DEVICE` | `cpu` (`cuda` with the NVIDIA runtime) | no |
   | `ASR_COMPUTE_TYPE` | `int8` (`float16` on CUDA) | no |
   | `DB_PATH` | `/app/data/voice2text.db` | no |
   | `MODELS_DIR` | `/app/data/models` | no |
   | `TRANSCRIPT_TTL_HOURS` | `24` | no |
   | `GPU_ACTIONS` | `False` | no |

3. Persistent storage: volume at `/app/data`.
4. Healthcheck is inherited from the `HEALTHCHECK` in the Dockerfile — leave it on.
5. First deploy takes several minutes: the model downloads and warms up.

Only one instance may poll a bot token. Two containers (or a container plus a local
bot) produce `Conflict: terminated by other getUpdates`.

---

## Running as a Windows service (alternative)

Use this only when hosting on a Windows machine directly, without Docker.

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

## Tests

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

66 tests, no network and no model download: ASR is replaced by `FakeEngine`,
Telegram calls are captured by a fake `Bot`.

```
tests/test_text.py          segment → paragraph assembly, truncation
tests/test_formatting.py    HTML escaping, entity-safe truncation
tests/test_limits.py        rate limiting, dedup markers
tests/test_guest_flow.py    handler logic: no voice, too long, whitelist
tests/test_transcripts.py   storage, TTL, schema migration
tests/test_callbacks.py     callback routing, keyboards, re-run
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
   ASR_WORKERS=4
   RATE_GLOBAL_CONCURRENCY=4
   ```
4. Model name: `deepdml/faster-whisper-large-v3-turbo-ct2` (or `large-v3-turbo`, which
   faster-whisper resolves itself).
5. Verify: `scripts\bench_asr.py` should show RTF ≈ 0.02–0.05.

The model warms up at startup with a 1 s silence clip, so the first real request
does not pay the kernel-compilation cost.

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
| Container `Up` but bot silent after a crash | `ctranslate2` threads block interpreter exit | fixed: `main.py` exits via `os._exit`, check `docker logs` |
| Cold start healthcheck failing | model still downloading | wait; `start-period` is 180 s, keep the volume between restarts |
| Slow on CPU | auto-detect pads to 30 s | set `ASR_LANGUAGE=ru` |

Logs: `data\bot.log` (application) and `data\run_stdout.txt` / `data\run_stderr.txt`
(manual runs).

---

## License

MIT — see [LICENSE](LICENSE).

Third-party: `faster-whisper` (MIT), `aiogram` (MIT), `ctranslate2` (MIT),
`PyAV` (BSD-3-Clause), Whisper model weights (MIT, downloaded at runtime — not
bundled here).

<!-- deploy test 2026-12-04 -->
<!-- cache proof 2 -->
<!-- autodeploy test -->
