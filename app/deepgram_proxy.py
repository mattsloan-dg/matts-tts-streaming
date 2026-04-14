"""Proxy a browser WebSocket to a Deepgram TTS WebSocket with per-cycle metrics.

One browser ``WebSocket`` instance corresponds to one Deepgram connection
parameterized by ``(model, encoding, sample_rate)``. This module:

- Relays action messages from the browser (``speak``, ``flush``, ``clear``) to
  Deepgram using the server-side wire format (``{"type": "Speak", ...}``).
- Forwards binary audio frames and control messages from Deepgram back to the
  browser, enriched with server-measured timing metrics (TTFB, time-to-32KB,
  total bytes, throughput) so the UI can display the real Deepgram latency
  rather than a value inflated by the browser-to-backend hop.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import websockets
from fastapi import WebSocket, WebSocketDisconnect
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import ConnectionClosed, InvalidStatus

logger = logging.getLogger(__name__)

TARGET_BYTES: int = 32 * 1024
"""Byte threshold used for the ``time_to_32kb_ms`` metric."""

VALID_ENCODINGS: frozenset[str] = frozenset({"linear16", "mulaw", "alaw"})
VALID_SAMPLE_RATES: frozenset[int] = frozenset({8000, 16000, 22050, 24000, 32000, 44100, 48000})


@dataclass
class CycleMetrics:
    """Metrics captured for a single Speak → Flushed cycle.

    Attributes:
        first_speak_time: Monotonic time of the first Speak sent in this cycle.
        last_flush_time: Monotonic time of the most recent Flush sent in this cycle.
        first_byte_time: Monotonic time of the first audio byte received.
        target_reached_time: Monotonic time at which 32KB of audio had arrived.
        flushed_time: Monotonic time at which the Flushed event was received.
        total_bytes: Running count of audio bytes received.
        speak_count: Number of Speak messages sent in this cycle.
    """

    first_speak_time: float | None = None
    last_flush_time: float | None = None
    first_byte_time: float | None = None
    target_reached_time: float | None = None
    flushed_time: float | None = None
    total_bytes: int = 0
    speak_count: int = 0

    def reset(self) -> None:
        """Clear all fields so the next cycle starts from zero."""
        self.first_speak_time = None
        self.last_flush_time = None
        self.first_byte_time = None
        self.target_reached_time = None
        self.flushed_time = None
        self.total_bytes = 0
        self.speak_count = 0

    def summary(self) -> dict[str, Any]:
        """Return a JSON-serializable summary of this cycle.

        ``None`` is used wherever a measurement was not captured (for example,
        if fewer than 32KB of audio were produced).
        """

        def ms_between(start: float | None, end: float | None) -> float | None:
            if start is None or end is None:
                return None
            return (end - start) * 1000.0

        ttfb_from_first_speak = ms_between(self.first_speak_time, self.first_byte_time)
        ttfb_from_flush = ms_between(self.last_flush_time, self.first_byte_time)
        time_to_32kb = ms_between(self.first_speak_time, self.target_reached_time)
        duration = ms_between(self.first_speak_time, self.flushed_time)

        rate_kbps: float | None = None
        if self.first_speak_time is not None and self.flushed_time is not None and self.total_bytes > 0:
            elapsed = self.flushed_time - self.first_speak_time
            if elapsed > 0:
                rate_kbps = (self.total_bytes / 1024.0) / elapsed

        return {
            "ttfb_from_first_speak_ms": ttfb_from_first_speak,
            "ttfb_from_flush_ms": ttfb_from_flush,
            "time_to_32kb_ms": time_to_32kb,
            "duration_ms": duration,
            "total_bytes": self.total_bytes,
            "speak_count": self.speak_count,
            "data_rate_kbps": rate_kbps,
            "hit_target": self.target_reached_time is not None,
        }


@dataclass
class SessionState:
    """Per-connection state shared between the client and Deepgram loops."""

    model: str
    encoding: str
    sample_rate: int
    cycle: CycleMetrics = field(default_factory=CycleMetrics)


def build_deepgram_url(base_url: str, model: str, encoding: str, sample_rate: int) -> str:
    """Assemble the full Deepgram TTS WebSocket URL with query parameters."""
    return f"{base_url}?model={model}&encoding={encoding}&sample_rate={sample_rate}"


def validate_params(model: str, encoding: str, sample_rate: int) -> str | None:
    """Validate combo parameters. Returns an error string or ``None`` if valid."""
    if not model:
        return "model is required"
    if encoding not in VALID_ENCODINGS:
        return f"unsupported encoding '{encoding}'"
    if sample_rate not in VALID_SAMPLE_RATES:
        return f"unsupported sample_rate {sample_rate}"
    return None


async def _forward_client_to_deepgram(
    client_ws: WebSocket,
    deepgram_ws: ClientConnection,
    state: SessionState,
) -> None:
    """Read JSON actions from the browser and forward them to Deepgram.

    Records timing information on the shared :class:`SessionState` before each
    relevant send so that the Deepgram-side read loop can compute TTFB and
    related metrics without any additional coordination.

    Exits cleanly when either peer closes the connection.
    """
    try:
        while True:
            raw = await client_ws.receive_text()
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning("Client sent non-JSON message", extra={"raw": raw[:200]})
                continue

            action = msg.get("action")

            if action == "speak":
                text = msg.get("text", "")
                if not isinstance(text, str) or not text:
                    continue
                now = time.perf_counter()
                if state.cycle.first_speak_time is None:
                    state.cycle.first_speak_time = now
                state.cycle.speak_count += 1
                await deepgram_ws.send(json.dumps({"type": "Speak", "text": text}))
                await client_ws.send_json(
                    {
                        "type": "speak_sent",
                        "text": text,
                        "cycle_first_speak": state.cycle.first_speak_time == now,
                        "speak_count": state.cycle.speak_count,
                    }
                )

            elif action == "flush":
                state.cycle.last_flush_time = time.perf_counter()
                await deepgram_ws.send(json.dumps({"type": "Flush"}))
                await client_ws.send_json({"type": "flush_sent"})

            elif action == "clear":
                await deepgram_ws.send(json.dumps({"type": "Clear"}))
                state.cycle.reset()
                await client_ws.send_json({"type": "clear_sent"})

            else:
                logger.warning(
                    "Unknown client action",
                    extra={"action": action, "model": state.model},
                )

    except WebSocketDisconnect:
        logger.info("Client disconnected", extra={"model": state.model})
    except ConnectionClosed:
        logger.info("Deepgram connection closed during send", extra={"model": state.model})


async def _forward_deepgram_to_client(
    client_ws: WebSocket,
    deepgram_ws: ClientConnection,
    state: SessionState,
) -> None:
    """Read audio and control messages from Deepgram and forward to the browser.

    Binary audio frames are forwarded verbatim so the browser can accumulate
    them into a buffer and render WAV on demand. JSON control messages
    (``Metadata``, ``Flushed``, ``Warning``, etc.) are augmented with server-
    side timing information before being sent.
    """
    try:
        async for message in deepgram_ws:
            if isinstance(message, (bytes, bytearray)):
                now = time.perf_counter()
                cycle = state.cycle
                first_byte = False
                if cycle.first_byte_time is None:
                    cycle.first_byte_time = now
                    first_byte = True

                cycle.total_bytes += len(message)
                target_hit = False
                if cycle.total_bytes >= TARGET_BYTES and cycle.target_reached_time is None:
                    cycle.target_reached_time = now
                    target_hit = True

                # Ship a small JSON marker first so the UI can record the
                # authoritative server-side timing before it sees the bytes.
                if first_byte and cycle.first_speak_time is not None:
                    await client_ws.send_json(
                        {
                            "type": "first_byte",
                            "ttfb_from_first_speak_ms": (now - cycle.first_speak_time) * 1000.0,
                            "ttfb_from_flush_ms": (
                                (now - cycle.last_flush_time) * 1000.0
                                if cycle.last_flush_time is not None
                                else None
                            ),
                            "bytes": len(message),
                        }
                    )
                if target_hit and cycle.first_speak_time is not None:
                    await client_ws.send_json(
                        {
                            "type": "target_reached",
                            "elapsed_ms": (now - cycle.first_speak_time) * 1000.0,
                            "total_bytes": cycle.total_bytes,
                        }
                    )

                await client_ws.send_bytes(bytes(message))
                continue

            # Text frame → JSON control message from Deepgram.
            try:
                payload: dict[str, Any] = json.loads(message)
            except json.JSONDecodeError:
                logger.warning("Deepgram sent non-JSON text", extra={"raw": str(message)[:200]})
                continue

            msg_type = payload.get("type", "")

            if msg_type == "Flushed":
                state.cycle.flushed_time = time.perf_counter()
                summary = state.cycle.summary()
                state.cycle.reset()
                await client_ws.send_json(
                    {
                        "type": "flushed",
                        "sequence_id": payload.get("sequence_id"),
                        "summary": summary,
                    }
                )

            elif msg_type == "Cleared":
                state.cycle.reset()
                await client_ws.send_json({"type": "cleared", "raw": payload})

            elif msg_type == "Metadata":
                await client_ws.send_json(
                    {
                        "type": "metadata",
                        "request_id": payload.get("request_id"),
                        "raw": payload,
                    }
                )

            elif msg_type in ("Warning", "Error"):
                description = payload.get("description") or payload.get("message") or ""
                await client_ws.send_json(
                    {
                        "type": "warning" if msg_type == "Warning" else "error",
                        "description": description,
                        "raw": payload,
                    }
                )

            else:
                await client_ws.send_json({"type": "passthrough", "raw": payload})

    except ConnectionClosed as exc:
        logger.info(
            "Deepgram connection closed",
            extra={"model": state.model, "code": exc.code, "reason": exc.reason},
        )


async def run_proxy_session(
    client_ws: WebSocket,
    deepgram_ws_base: str,
    api_key: str,
    model: str,
    encoding: str,
    sample_rate: int,
) -> None:
    """Run the bidirectional proxy until either peer disconnects.

    Args:
        client_ws: Accepted FastAPI WebSocket to the browser.
        deepgram_ws_base: Base Deepgram WebSocket URL (without query string).
        api_key: Deepgram API key used for authorization.
        model: Deepgram TTS model canonical name (e.g. ``"aura-2-thalia-en"``).
        encoding: Audio encoding (``"linear16"``, ``"mulaw"``, ``"alaw"``).
        sample_rate: Audio sample rate in Hz.
    """
    url = build_deepgram_url(deepgram_ws_base, model, encoding, sample_rate)
    headers = {"Authorization": f"Token {api_key}"}
    state = SessionState(model=model, encoding=encoding, sample_rate=sample_rate)

    logger.info(
        "Opening Deepgram TTS session",
        extra={"model": model, "encoding": encoding, "sample_rate": sample_rate},
    )

    try:
        async with websockets.connect(url, additional_headers=headers) as dg_ws:
            await client_ws.send_json(
                {
                    "type": "connected",
                    "model": model,
                    "encoding": encoding,
                    "sample_rate": sample_rate,
                }
            )

            client_task = asyncio.create_task(
                _forward_client_to_deepgram(client_ws, dg_ws, state),
                name=f"tts-client-{encoding}-{sample_rate}",
            )
            dg_task = asyncio.create_task(
                _forward_deepgram_to_client(client_ws, dg_ws, state),
                name=f"tts-dg-{encoding}-{sample_rate}",
            )

            done, pending = await asyncio.wait(
                {client_task, dg_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, ConnectionClosed, WebSocketDisconnect):
                    pass

            # Surface any exception from the completed task(s).
            for task in done:
                exc = task.exception()
                if exc and not isinstance(exc, (ConnectionClosed, WebSocketDisconnect)):
                    logger.error(
                        "Proxy task raised",
                        extra={"task": task.get_name(), "error": str(exc)},
                    )

    except InvalidStatus as exc:
        status = exc.response.status_code
        logger.error(
            "Deepgram WebSocket auth/handshake failure",
            extra={"status": status, "model": model},
        )
        await _safe_send_json(
            client_ws,
            {"type": "error", "description": f"Deepgram handshake failed (HTTP {status})"},
        )

    except OSError as exc:
        logger.error("Deepgram WebSocket network error", extra={"error": str(exc)})
        await _safe_send_json(
            client_ws, {"type": "error", "description": f"Connection failed: {exc}"}
        )

    finally:
        logger.info("Closing proxy session", extra={"model": model})


async def _safe_send_json(ws: WebSocket, payload: dict[str, Any]) -> None:
    """Send JSON to the browser, swallowing errors from an already-closed socket."""
    try:
        await ws.send_json(payload)
    except (WebSocketDisconnect, RuntimeError):
        pass
