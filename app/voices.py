"""Fetch and cache the list of Deepgram Aura / Aura-2 TTS voices."""

from __future__ import annotations

import json
import logging
import urllib.request
from dataclasses import asdict, dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Voice:
    """A single Deepgram TTS voice entry presented to the UI.

    Attributes:
        canonical_name: Model ID passed as the ``model`` query parameter, e.g.
            ``"aura-2-thalia-en"``.
        architecture: ``"aura"`` or ``"aura-2"``.
        language: Primary language tag, e.g. ``"en"`` or ``"fr"``.
        language_tag: Full BCP-47 tag when available, e.g. ``"en-US"``.
        display_name: Human-readable name surfaced to the user (e.g. ``"Thalia"``).
        accent: Accent metadata from Deepgram (may be empty).
        age: Age metadata from Deepgram (may be empty).
    """

    canonical_name: str
    architecture: str
    language: str
    language_tag: str
    display_name: str
    accent: str
    age: str


def _extract_display_name(canonical_name: str, raw: dict[str, Any]) -> str:
    """Pull a human-friendly name out of the Deepgram model entry.

    Falls back to the voice portion of the canonical name, title-cased.
    """
    metadata = raw.get("metadata") or {}
    for key in ("display_name", "name"):
        value = metadata.get(key) or raw.get(key)
        if value:
            return str(value)

    # Canonical form is like "aura-2-thalia-en"; strip prefix + trailing lang code.
    parts = canonical_name.split("-")
    if len(parts) >= 3:
        return parts[-2].title()
    return canonical_name


def _extract_languages(raw: dict[str, Any]) -> tuple[str, str]:
    """Return ``(primary_lang, full_tag)`` from a raw model entry."""
    langs = raw.get("languages") or []
    primary = langs[0] if langs else ""
    full_tag = ""
    for entry in langs:
        if "-" in entry:
            full_tag = entry
            break
    if not full_tag and primary:
        full_tag = primary
    return primary, full_tag


def fetch_voices(models_url: str, api_key: str, timeout: float = 10.0) -> list[Voice]:
    """Fetch the TTS voice catalog from Deepgram.

    Args:
        models_url: Full URL to the Deepgram ``/v1/models`` endpoint.
        api_key: Deepgram API key.
        timeout: HTTP timeout in seconds.

    Returns:
        Sorted list of :class:`Voice` entries limited to the Aura / Aura-2
        architectures.

    Raises:
        RuntimeError: If the fetch or JSON decode fails.
    """
    req = urllib.request.Request(
        models_url,
        headers={"Authorization": f"Token {api_key}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
    except Exception as exc:
        logger.error("Failed to fetch Deepgram models", extra={"error": str(exc)})
        raise RuntimeError(f"Failed to fetch Deepgram models: {exc}") from exc

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Deepgram models response was not valid JSON: {exc}") from exc

    raw_tts: list[dict[str, Any]] = payload.get("tts") or []
    voices: list[Voice] = []
    for entry in raw_tts:
        architecture = str(entry.get("architecture") or "")
        if architecture not in ("aura", "aura-2"):
            continue

        canonical = str(entry.get("canonical_name") or "")
        if not canonical:
            continue

        metadata = entry.get("metadata") or {}
        primary, full_tag = _extract_languages(entry)

        voices.append(
            Voice(
                canonical_name=canonical,
                architecture=architecture,
                language=primary,
                language_tag=full_tag,
                display_name=_extract_display_name(canonical, entry),
                accent=str(metadata.get("accent") or ""),
                age=str(metadata.get("age") or ""),
            )
        )

    # Sort: Aura-2 first (newer), then by language, then by display name.
    arch_order = {"aura-2": 0, "aura": 1}
    voices.sort(
        key=lambda v: (arch_order.get(v.architecture, 99), v.language, v.display_name.lower())
    )

    logger.info(
        "Fetched Deepgram TTS voices",
        extra={"count": len(voices), "total_tts_models": len(raw_tts)},
    )
    return voices


def voices_to_json(voices: list[Voice]) -> list[dict[str, Any]]:
    """Serialize :class:`Voice` entries for JSON transport."""
    return [asdict(v) for v in voices]
