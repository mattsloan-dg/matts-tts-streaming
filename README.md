# tts-stream-ttfb

A Deepgram TTS WebSocket playground. Two things in one repo:

1. **Interactive web lab** (`app/`): a modern single-page UI that connects to Deepgram's `/v1/speak` WebSocket, lets you push `Speak` and `Flush` messages by hand, measures server-side TTFB, buffers the resulting audio, and plays it back.
2. **Benchmark CLI** (`scripts/benchmark_tts_latency.py`): the original Rich/TUI tool that sweeps every combination of models and encodings and prints a summary table.

Both share one project, one `uv` environment, and one Deepgram API key.

## Requirements

- Python 3.13+
- [`uv`](https://github.com/astral-sh/uv)
- A [Deepgram API key](https://console.deepgram.com/)

## Setup

```bash
uv sync
```

Provide your API key either as an environment variable or in a `.env` file at the project root:

```bash
# Option A: shell env
export DEEPGRAM_API_KEY="your-api-key-here"

# Option B: project .env (git-ignored)
echo 'DEEPGRAM_API_KEY=your-api-key-here' > .env
```

## Web lab

Start the server:

```bash
uv run tts-lab          # uses the script entry point in pyproject.toml
# or equivalently:
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Then open http://127.0.0.1:8000 in a browser.

### What the UI does

- **Voice dropdown** — fetched live from Deepgram's `/v1/models` endpoint at startup, grouped by architecture (Aura-2 first, then Aura).
- **Encoding + sample-rate multi-select** — each selected combination opens its own WebSocket to Deepgram and gets its own card in the grid.
- **Session buttons** — `Connect` is pressed automatically on page load with the defaults `linear16 @ 24000 Hz`. Changing the voice, encoding, or sample-rate selection exposes a `Reconnect` button that tears down the existing session and re-opens with the new parameters. `Disconnect` closes everything.
- **Input + Speak/Flush** — type text, click `Speak` to send a `{"type": "Speak", "text": ...}` message. `Flush` forces Deepgram to render the internal text buffer and is only enabled once there is buffered text (i.e. at least one `Speak` since the last `Flush`).
- **Chunk mode** — a checkbox that splits your text by word (each chunk is the word plus its trailing whitespace) and sends one `Speak` per chunk. When enabled, a delay input appears (default 50 ms) that controls the pause between chunks.
- **Per-combo cards** — show live status, TTFB (measured server-side from the first `Speak` to the first audio byte), time-to-32KB, running byte count, data rate, a progress bar toward the 32KB threshold, and a "buffer" bar showing the current cycle's accumulated audio.
- **Playback** — when a `Flushed` event arrives, the accumulated bytes are wrapped as a WAV in the browser (using the same encoding logic as the CLI) and decoded into an `AudioBuffer` via the Web Audio API. `linear16`, `mulaw`, and `alaw` are all decoded manually so playback works even where browsers don't natively support companded WAVs. If exactly **one** combo is active, the audio auto-plays as soon as `Flushed` arrives; otherwise each card gets its own `▶ Play` button. Every card also exposes a `Download WAV` link.

### Architecture notes

- The browser opens **one WebSocket per combo** to the FastAPI backend (`/ws/tts`). The backend in turn opens one WebSocket to Deepgram and proxies messages bidirectionally.
- TTFB and time-to-32KB are measured **server-side** so they reflect the real Deepgram latency, not the browser↔backend hop. The backend sends timing control messages to the browser alongside the audio.
- Logging is structured JSON via `python-json-logger`; uvicorn's access logs are routed through the same handler.

## Benchmark CLI

The original latency benchmark is now at `scripts/benchmark_tts_latency.py`. It still takes one or more positional text arguments and sweeps every combination of the models/encodings defined at the top of the file:

```bash
uv run python scripts/benchmark_tts_latency.py "Hello, world!" "A second sentence."
uv run python scripts/benchmark_tts_latency.py --sample-rate 16000 "Testing at 16 kHz."
```

It saves WAV files in the current directory and prints a Rich summary table at the end.

## Project layout

```
tts-stream-ttfb/
├── app/                        # FastAPI web lab
│   ├── main.py                 # FastAPI app + routes
│   ├── config.py               # Env / .env loading
│   ├── logging_setup.py        # JSON logging config
│   ├── voices.py               # /v1/models fetcher
│   ├── deepgram_proxy.py       # Browser ↔ Deepgram WS proxy with metrics
│   └── static/                 # Frontend (index.html / app.js / style.css)
├── scripts/
│   └── benchmark_tts_latency.py   # CLI latency benchmark (formerly main.py)
├── pyproject.toml
└── README.md
```

## Environment variables

| Variable              | Default                                   | Description                                       |
| --------------------- | ----------------------------------------- | ------------------------------------------------- |
| `DEEPGRAM_API_KEY`    | *(required)*                              | Deepgram API key.                                 |
| `DEEPGRAM_WS_URL`     | `wss://api.deepgram.com/v1/speak`         | Base Deepgram TTS WebSocket URL.                  |
| `DEEPGRAM_MODELS_URL` | `https://api.deepgram.com/v1/models`      | REST endpoint used to fetch the voice catalog.    |
| `TTS_LAB_HOST`        | `127.0.0.1`                               | HTTP bind host for the web lab.                   |
| `TTS_LAB_PORT`        | `8000`                                    | HTTP bind port for the web lab.                   |
| `TTS_LAB_LOG_LEVEL`   | `INFO`                                    | Root log level.                                   |
