import argparse
import asyncio
import json
import os
import struct
import time
from dataclasses import dataclass, field

import websockets
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

TARGET_BYTES = 32 * 1024  # 32 KB
PAUSE_BETWEEN_TEXTS = 3  # seconds


@dataclass
class TextMeasurement:
    """Metrics for a single text within a connection."""

    text: str = ""
    index: int = 0  # 1-based index

    send_time: float | None = None
    first_byte_time: float | None = None
    target_reached_time: float | None = None
    total_bytes: int = 0
    audio_buffer: bytearray = field(default_factory=bytearray)

    done: bool = False

    @property
    def ttfb_ms(self) -> float | None:
        if self.send_time is not None and self.first_byte_time is not None:
            return (self.first_byte_time - self.send_time) * 1000
        return None

    @property
    def time_to_target_ms(self) -> float | None:
        if self.send_time is not None and self.target_reached_time is not None:
            return (self.target_reached_time - self.send_time) * 1000
        return None

    @property
    def elapsed_since_send_ms(self) -> float | None:
        if self.send_time is not None:
            return (time.perf_counter() - self.send_time) * 1000
        return None

    @property
    def data_rate_kbps(self) -> float | None:
        if self.send_time is None or self.total_bytes == 0:
            return None
        end = self.target_reached_time if self.target_reached_time else time.perf_counter()
        elapsed = end - self.send_time
        if elapsed <= 0:
            return None
        return (self.total_bytes / 1024) / elapsed


@dataclass
class SessionState:
    """State for a full websocket session (one model/encoding combo, multiple texts)."""

    texts: list[str] = field(default_factory=list)
    model: str = ""
    encoding: str = ""
    sample_rate: int = 0

    measurements: list[TextMeasurement] = field(default_factory=list)
    current_index: int = 0  # 0-based index into texts list

    status: str = "Initializing"
    done: bool = False
    error: str | None = None
    metadata: dict | None = None

    @property
    def current_measurement(self) -> TextMeasurement | None:
        if 0 <= self.current_index < len(self.measurements):
            return self.measurements[self.current_index]
        return None


def build_display(state: SessionState) -> Group:
    # --- Header ---
    if state.error:
        badge = Text(f" {state.status} ", style="bold white on red")
    elif state.done:
        badge = Text(f" {state.status} ", style="bold white on green")
    else:
        badge = Text(f" {state.status} ", style="bold white on cyan")

    header_text = Text()
    header_text.append("Deepgram TTS Streaming Latency\n", style="bold")
    header_text.append_text(badge)

    header = Panel(header_text, border_style="bright_blue", padding=(0, 1))

    # --- Config ---
    config_text = Text()
    config_text.append("Status:  ", style="dim")
    config_text.append(f"{state.status}\n")
    config_text.append("Model:   ", style="dim")
    config_text.append(f"{state.model}\n")
    config_text.append("Encode:  ", style="dim")
    config_text.append(f"{state.encoding} @ {state.sample_rate}Hz\n")
    config_text.append("Texts:   ", style="dim")
    config_text.append(f"{len(state.texts)} total, processing #{state.current_index + 1}")

    config = Panel(config_text, title="Config", border_style="blue", padding=(0, 1))

    # --- Current text info ---
    m = state.current_measurement
    if m:
        truncated = m.text[:60] + "..." if len(m.text) > 60 else m.text
        timing_text = Text()
        timing_text.append(f"Text #{m.index}: ", style="bold")
        timing_text.append(f"{truncated}\n\n")

        ttfb = m.ttfb_ms
        timing_text.append("TTFB:          ", style="dim")
        if ttfb is not None:
            timing_text.append(f"{ttfb:.1f} ms\n", style="bold green")
        else:
            timing_text.append("—\n")

        elapsed = m.elapsed_since_send_ms
        timing_text.append("Elapsed:       ", style="dim")
        if elapsed is not None:
            timing_text.append(f"{elapsed:.0f} ms\n")
        else:
            timing_text.append("—\n")

        ttt = m.time_to_target_ms
        timing_text.append("Time to 32KB:  ", style="dim")
        if ttt is not None:
            timing_text.append(f"{ttt:.1f} ms", style="bold green")
        else:
            timing_text.append("—")

        timing = Panel(timing_text, title="Current Text — Timing", border_style="yellow", padding=(0, 1))
    else:
        timing = Panel(Text("No active measurement"), title="Timing", border_style="yellow", padding=(0, 1))

    # --- Data Accumulation / Results ---
    if state.done and not state.error:
        summary = Table(show_header=True, header_style="bold", expand=True)
        summary.add_column("#", style="dim")
        summary.add_column("Text", style="dim", max_width=40)
        summary.add_column("TTFB (ms)", justify="right")
        summary.add_column("Time to 32KB (ms)", justify="right")
        summary.add_column("Total (KB)", justify="right")
        summary.add_column("Rate (KB/s)", justify="right")

        for meas in state.measurements:
            note = ""
            if meas.total_bytes < TARGET_BYTES:
                note = " *"
            summary.add_row(
                str(meas.index),
                (meas.text[:37] + "...") if len(meas.text) > 40 else meas.text,
                f"{meas.ttfb_ms:.1f}" if meas.ttfb_ms else "—",
                f"{meas.time_to_target_ms:.1f}" if meas.time_to_target_ms else "—",
                f"{meas.total_bytes / 1024:.1f}{note}",
                f"{meas.data_rate_kbps:.1f}" if meas.data_rate_kbps else "—",
            )

        data_panel = Panel(summary, title="Results", border_style="green", padding=(0, 1))
    elif m:
        progress_fraction = min(m.total_bytes / TARGET_BYTES, 1.0)
        bar = ProgressBar(total=TARGET_BYTES, completed=m.total_bytes, width=40)

        data_text = Text()
        data_text.append("Progress:   ", style="dim")
        data_text.append(f"{m.total_bytes / 1024:.1f} / {TARGET_BYTES / 1024:.0f} KB")
        data_text.append(f"  ({progress_fraction:.0%})\n")

        rate = m.data_rate_kbps
        data_text.append("Data Rate:  ", style="dim")
        if rate is not None:
            data_text.append(f"{rate:.1f} KB/s")
        else:
            data_text.append("—")

        data_panel = Panel(
            Group(bar, data_text),
            title=f"Data Accumulation — Text #{m.index}",
            border_style="magenta",
            padding=(0, 1),
        )
    else:
        data_panel = Panel(Text("Waiting..."), title="Data", border_style="magenta", padding=(0, 1))

    return Group(header, config, timing, data_panel)


async def run_measurement(state: SessionState, api_key: str, console: Console):
    params = f"model={state.model}&encoding={state.encoding}&sample_rate={state.sample_rate}"
    ws_url = f"wss://api.deepgram.com/v1/speak?{params}"
    headers = {"Authorization": f"Token {api_key}"}

    state.status = "Connecting"

    try:
        async with websockets.connect(ws_url, additional_headers=headers) as ws:
            for text_idx, text in enumerate(state.texts):
                state.current_index = text_idx
                m = TextMeasurement(text=text, index=text_idx + 1)
                state.measurements.append(m)

                is_last = text_idx == len(state.texts) - 1

                state.status = f"Sending text #{m.index}"

                # Send Speak message then Flush to trigger immediate synthesis
                speak_msg = json.dumps({"type": "Speak", "text": text})
                await ws.send(speak_msg)
                flush_msg = json.dumps({"type": "Flush"})
                await ws.send(flush_msg)
                m.send_time = time.perf_counter()

                state.status = f"Receiving audio #{m.index}"

                # Receive audio until Flushed
                async for message in ws:
                    if isinstance(message, bytes):
                        # Binary frame = audio data
                        if m.first_byte_time is None:
                            m.first_byte_time = time.perf_counter()

                        m.audio_buffer.extend(message)
                        m.total_bytes += len(message)

                        if m.total_bytes >= TARGET_BYTES and m.target_reached_time is None:
                            m.target_reached_time = time.perf_counter()
                    else:
                        # Text frame = JSON control message
                        try:
                            ctrl = json.loads(message)
                            msg_type = ctrl.get("type", "")

                            if msg_type == "Metadata":
                                state.metadata = ctrl
                                console.print(
                                    f"\n[bold yellow]Metadata received:[/]\n"
                                    f"{json.dumps(ctrl, indent=2)}"
                                )

                            elif msg_type == "Flushed":
                                # All audio for this text has been sent
                                if m.total_bytes > 0 and m.target_reached_time is None:
                                    m.target_reached_time = time.perf_counter()
                                m.done = True

                                if is_last:
                                    state.status = "All texts complete, closing"
                                    close_msg = json.dumps({"type": "Close"})
                                    await ws.send(close_msg)
                                else:
                                    state.status = f"Text #{m.index} done, waiting {PAUSE_BETWEEN_TEXTS}s"
                                break  # Exit inner receive loop for this text

                            elif msg_type in ("Warning", "Error"):
                                err_msg = ctrl.get("description", ctrl.get("message", str(ctrl)))
                                state.error = err_msg
                                state.status = f"Server error: {err_msg}"
                                state.done = True
                                return

                        except json.JSONDecodeError:
                            pass

                if state.error:
                    return

                # If not the last text, wait before sending the next one
                if not is_last:
                    await asyncio.sleep(PAUSE_BETWEEN_TEXTS)

            # After sending Close, keep listening for Metadata or other final messages
            state.status = "Waiting for final messages"
            try:
                async for message in ws:
                    if isinstance(message, str):
                        try:
                            ctrl = json.loads(message)
                            msg_type = ctrl.get("type", "")

                            if msg_type == "Metadata":
                                state.metadata = ctrl
                                console.print(
                                    f"\n[bold yellow]Metadata received:[/]\n"
                                    f"{json.dumps(ctrl, indent=2)}"
                                )
                        except json.JSONDecodeError:
                            pass
            except websockets.exceptions.ConnectionClosed:
                pass

            if not state.error:
                state.status = "Complete"
            state.done = True

    except websockets.exceptions.InvalidStatus as e:
        state.error = f"HTTP {e.response.status_code}"
        state.status = f"Auth failed ({e.response.status_code})"
        state.done = True

    except websockets.exceptions.ConnectionClosed as e:
        if not state.done:
            state.error = f"Connection closed: {e.code} {e.reason}"
            state.status = "Disconnected"
            state.done = True

    except OSError as e:
        state.error = str(e)
        state.status = "Connection failed"
        state.done = True


def save_wav(m: TextMeasurement, model: str, encoding: str, sample_rate: int, output_dir: str = ".") -> str | None:
    """Write the audio buffer to a WAV file. Returns the filepath or None on error."""
    if not m.audio_buffer:
        return None

    # Determine WAV parameters based on encoding
    n_channels = 1

    if encoding == "linear16":
        fmt_tag = 1  # WAVE_FORMAT_PCM
        bits_per_sample = 16
    elif encoding == "mulaw":
        fmt_tag = 7  # WAVE_FORMAT_MULAW
        bits_per_sample = 8
    elif encoding == "alaw":
        fmt_tag = 6  # WAVE_FORMAT_ALAW
        bits_per_sample = 8
    else:
        return None

    block_align = n_channels * (bits_per_sample // 8)
    byte_rate = sample_rate * block_align
    data_size = len(m.audio_buffer)

    # Build a sanitized filename: model_encoding_index.wav
    safe_model = model.replace("/", "_").replace(" ", "_")
    filename = f"{safe_model}_{encoding}_{m.index}.wav"
    filepath = os.path.join(output_dir, filename)

    # Write WAV file manually to support mulaw/alaw format tags
    with open(filepath, "wb") as f:
        # RIFF header
        f.write(b"RIFF")
        f.write(struct.pack("<I", 36 + data_size))  # file size - 8
        f.write(b"WAVE")
        # fmt chunk
        f.write(b"fmt ")
        f.write(struct.pack("<I", 16))  # chunk size
        f.write(struct.pack("<H", fmt_tag))
        f.write(struct.pack("<H", n_channels))
        f.write(struct.pack("<I", sample_rate))
        f.write(struct.pack("<I", byte_rate))
        f.write(struct.pack("<H", block_align))
        f.write(struct.pack("<H", bits_per_sample))
        # data chunk
        f.write(b"data")
        f.write(struct.pack("<I", data_size))
        f.write(m.audio_buffer)

    return filepath


MODELS = ["aura-2-thalia-en", "aura-asteria-en"]
ENCODINGS = ["linear16", "mulaw", "alaw"]


async def run_single(state: SessionState, api_key: str, console: Console):
    task = asyncio.create_task(run_measurement(state, api_key, console))

    with Live(build_display(state), console=console, refresh_per_second=12) as live:
        while not state.done:
            live.update(build_display(state))
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=1 / 12)
            except asyncio.TimeoutError:
                pass
            except Exception:
                break

        live.update(build_display(state))

    try:
        await asyncio.wait_for(task, timeout=60)
    except asyncio.TimeoutError:
        state.error = "Timed out after 60 seconds"
        state.status = "Timeout"
        state.done = True
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def main():
    parser = argparse.ArgumentParser(description="Measure Deepgram TTS WebSocket streaming latency")
    parser.add_argument("texts", nargs="+", help="One or more text strings to synthesize")
    parser.add_argument("--sample-rate", type=int, default=24000, help="Sample rate in Hz (default: 24000)")
    args = parser.parse_args()

    api_key = os.environ.get("DEEPGRAM_API_KEY")
    if not api_key:
        Console().print("[bold red]Error:[/] DEEPGRAM_API_KEY environment variable not set")
        return

    console = Console()
    all_sessions: list[SessionState] = []
    total = len(MODELS) * len(ENCODINGS)

    for i, (model, encoding) in enumerate(
        [(m, e) for m in MODELS for e in ENCODINGS], start=1
    ):
        console.print(f"\n[bold cyan]Run {i}/{total}:[/] model={model}  encoding={encoding}")
        state = SessionState(
            texts=args.texts,
            model=model,
            encoding=encoding,
            sample_rate=args.sample_rate,
        )
        await run_single(state, api_key, console)

        # Save audio buffers to WAV files
        if not state.error:
            for m in state.measurements:
                wav_path = save_wav(m, state.model, state.encoding, state.sample_rate)
                if wav_path:
                    console.print(f"  [green]Saved:[/] {wav_path}")

        all_sessions.append(state)

    # Print summary table
    console.print()
    summary = Table(title="Results Summary", show_header=True, header_style="bold")
    summary.add_column("Model", style="cyan")
    summary.add_column("Encoding", style="magenta")
    summary.add_column("#", style="dim")
    summary.add_column("Text", max_width=40)
    summary.add_column("TTFB (ms)", justify="right")
    summary.add_column("Time to 32KB (ms)", justify="right")
    summary.add_column("Total Data (KB)", justify="right")
    summary.add_column("Data Rate (KB/s)", justify="right")
    summary.add_column("Status", justify="right")
    summary.add_column("Request ID", style="dim")

    for s in all_sessions:
        request_id = s.metadata.get("request_id", "—") if s.metadata else "—"
        if s.error:
            summary.add_row(
                s.model, s.encoding, "—", "—", "—", "—", "—", "—",
                f"[red]{s.error}[/red]",
                request_id,
            )
        else:
            for m in s.measurements:
                summary.add_row(
                    s.model,
                    s.encoding,
                    str(m.index),
                    (m.text[:37] + "...") if len(m.text) > 40 else m.text,
                    f"{m.ttfb_ms:.1f}" if m.ttfb_ms is not None else "—",
                    f"{m.time_to_target_ms:.1f}" if m.time_to_target_ms is not None else "—",
                    f"{m.total_bytes / 1024:.1f}",
                    f"{m.data_rate_kbps:.1f}" if m.data_rate_kbps is not None else "—",
                    "[green]OK[/green]",
                    request_id,
                )

    console.print(summary)


if __name__ == "__main__":
    asyncio.run(main())
