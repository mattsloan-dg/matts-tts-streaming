"""FastAPI entry point for the Deepgram TTS streaming lab."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings, load_settings
from app.deepgram_proxy import (
    VALID_ENCODINGS,
    VALID_SAMPLE_RATES,
    run_proxy_session,
    validate_params,
)
from app.logging_setup import setup_logging
from app.voices import Voice, fetch_voices, voices_to_json

logger = logging.getLogger(__name__)

STATIC_DIR: Path = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Bootstrap settings and fetch the voice catalog on startup.

    Stores the resolved :class:`Settings` and cached voice list on
    ``app.state`` so handlers can access them without additional plumbing.
    """
    settings = load_settings()
    setup_logging(settings.log_level)
    logger.info(
        "Starting TTS Lab",
        extra={"host": settings.host, "port": settings.port},
    )

    voices: list[Voice] = fetch_voices(
        models_url=settings.deepgram_models_url,
        api_key=settings.deepgram_api_key,
    )

    app.state.settings = settings
    app.state.voices = voices
    app.state.voices_json = voices_to_json(voices)

    try:
        yield
    finally:
        logger.info("Shutting down TTS Lab")


app = FastAPI(title="Deepgram TTS Lab", version="0.2.0", lifespan=lifespan)

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    """Serve the single-page frontend."""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/voices")
async def api_voices() -> JSONResponse:
    """Return the Deepgram Aura / Aura-2 voice catalog as JSON."""
    return JSONResponse(app.state.voices_json)


@app.get("/api/config")
async def api_config() -> JSONResponse:
    """Return static configuration the frontend needs at boot time.

    Currently exposes the valid encoding and sample-rate choices so the UI
    stays in sync with the backend's allow-list without duplicating it.
    """
    return JSONResponse(
        {
            "encodings": sorted(VALID_ENCODINGS),
            "sample_rates": sorted(VALID_SAMPLE_RATES),
            "default_encoding": "linear16",
            "default_sample_rate": 24000,
        }
    )


@app.websocket("/ws/tts")
async def ws_tts(
    websocket: WebSocket,
    model: str = Query(...),
    encoding: str = Query(...),
    sample_rate: int = Query(...),
) -> None:
    """Proxy a single combo (model, encoding, sample_rate) to Deepgram."""
    error = validate_params(model=model, encoding=encoding, sample_rate=sample_rate)
    if error:
        await websocket.close(code=1008, reason=error)
        return

    await websocket.accept()
    settings: Settings = app.state.settings

    try:
        await run_proxy_session(
            client_ws=websocket,
            deepgram_ws_base=settings.deepgram_ws_url,
            api_key=settings.deepgram_api_key,
            model=model,
            encoding=encoding,
            sample_rate=sample_rate,
        )
    except WebSocketDisconnect:
        logger.info("Client WebSocket disconnected during proxy")
    finally:
        try:
            await websocket.close()
        except RuntimeError:
            pass


def run() -> None:
    """Console script entry point: launch uvicorn with settings from env."""
    import uvicorn

    settings = load_settings()
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        log_config=None,
    )


if __name__ == "__main__":
    run()
