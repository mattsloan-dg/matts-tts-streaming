"""Runtime configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - python-dotenv is always installed via uvicorn[standard]
    load_dotenv = None  # type: ignore[assignment]


@dataclass(frozen=True)
class Settings:
    """Process-wide settings loaded from env vars on startup.

    Attributes:
        deepgram_api_key: Deepgram API key used for both REST and WebSocket calls.
        deepgram_ws_url: Base URL for the TTS WebSocket endpoint.
        deepgram_models_url: REST URL used to fetch the list of TTS models.
        host: HTTP bind host.
        port: HTTP bind port.
        log_level: Root log level name.
    """

    deepgram_api_key: str
    deepgram_ws_url: str
    deepgram_models_url: str
    host: str
    port: int
    log_level: str


def load_settings() -> Settings:
    """Read environment variables and return a :class:`Settings`.

    A ``.env`` file at the project root is automatically loaded when present,
    so the user only needs to drop their ``DEEPGRAM_API_KEY`` there once.

    Raises:
        RuntimeError: If ``DEEPGRAM_API_KEY`` is not set.
    """
    if load_dotenv is not None:
        project_root = Path(__file__).resolve().parent.parent
        env_path = project_root / ".env"
        if env_path.exists():
            load_dotenv(env_path)

    api_key = os.environ.get("DEEPGRAM_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("DEEPGRAM_API_KEY environment variable is not set")

    return Settings(
        deepgram_api_key=api_key,
        deepgram_ws_url=os.environ.get(
            "DEEPGRAM_WS_URL", "wss://api.deepgram.com/v1/speak"
        ),
        deepgram_models_url=os.environ.get(
            "DEEPGRAM_MODELS_URL", "https://api.deepgram.com/v1/models"
        ),
        host=os.environ.get("TTS_LAB_HOST", "127.0.0.1"),
        port=int(os.environ.get("TTS_LAB_PORT", "8000")),
        log_level=os.environ.get("TTS_LAB_LOG_LEVEL", "INFO"),
    )
