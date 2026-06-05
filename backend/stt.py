"""Speech-to-text via Groq Whisper.

Single public surface: `transcribe(audio_bytes, ...) -> Transcript`.

Confidence note: Whisper's verbose_json returns per-segment `avg_logprob`
(natural-log token probability per segment, typically in [-1.0, 0.0]).
We average those, then `exp(...)` to map back to a probability in (0, 1].
Clamped defensively because rare numerical artifacts could push the
value just outside the range, and the escalation guard's
`unclear_transcription` trigger expects a strict probability.

If no segments are present (e.g., empty audio that Whisper still
returned), confidence is None — distinguishable from "confident zero".
"""

from __future__ import annotations

import math
import os
from typing import Any, Optional

from groq import Groq
from pydantic import BaseModel


# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

_WHISPER_MODEL: str = "whisper-large-v3-turbo"

# Confidence is a probability — clamp to a strict [0, 1] interval before
# returning. See module docstring for the rationale.
_CONFIDENCE_CLAMP: tuple[float, float] = (0.0, 1.0)

# Groq's audio endpoint expects either a file path or a (filename, bytes)
# tuple. We always send bytes, so a sensible default extension matters:
# Whisper sniffs the container format from the filename.
_DEFAULT_FILENAME: str = "audio.webm"


# ---------------------------------------------------------------------------
# Public schema
# ---------------------------------------------------------------------------


class Transcript(BaseModel):
    """Normalised STT result.

    `confidence` is derived from segment-level avg_logprob and is None
    when Whisper did not return any segments. `language` and
    `duration_seconds` are passed through from verbose_json.
    """

    text: str
    confidence: Optional[float] = None
    language: Optional[str] = None
    duration_seconds: Optional[float] = None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _confidence_from_segments(segments: Any) -> Optional[float]:
    """Average avg_logprob across segments, map via exp, clamp to [0, 1].

    Returns None when segments are absent or unusable so callers can
    surface "unknown confidence" rather than mis-reading it as 0.0.
    """
    if not segments:
        return None

    logprobs: list[float] = []
    for seg in segments:
        # Segments come back as dicts under verbose_json. Be liberal in
        # what we accept (also handle attr-access in case the SDK wraps
        # them in pydantic models in a future version).
        avg = None
        if isinstance(seg, dict):
            avg = seg.get("avg_logprob")
        else:
            avg = getattr(seg, "avg_logprob", None)
        if avg is None:
            continue
        try:
            logprobs.append(float(avg))
        except (TypeError, ValueError):
            continue

    if not logprobs:
        return None

    mean_logprob = sum(logprobs) / len(logprobs)
    confidence = math.exp(mean_logprob)
    return _clamp(confidence, *_CONFIDENCE_CLAMP)


def _extract_field(response: Any, name: str) -> Any:
    """Read a field from the Groq Transcription response.

    Groq's pydantic models allow extra fields (`extra='allow'`) so
    verbose_json fields like `segments`, `language`, `duration` are
    accessible via attribute access. Tests may also pass plain dicts,
    so fall back to `.get` in that case.
    """
    if isinstance(response, dict):
        return response.get(name)
    return getattr(response, name, None)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def transcribe(
    audio_bytes: bytes,
    *,
    filename: str = _DEFAULT_FILENAME,
    api_key: Optional[str] = None,
    client: Any = None,
) -> Transcript:
    """Transcribe `audio_bytes` with Groq Whisper.

    Parameters
    ----------
    audio_bytes:
        Raw audio bytes (webm/mp3/wav/...). Format is sniffed from
        `filename`, so pass the original upload's filename when you have
        one.
    filename:
        File name hint for Whisper's container detection. Defaults to
        ``audio.webm`` to match the browser MediaRecorder output we
        expect from the React client.
    api_key:
        Override for the Groq key. Defaults to env ``GROQ_API_KEY``.
    client:
        Optional injected Groq client. Used by tests to skip the real
        SDK; production callers should not pass this.
    """
    if not audio_bytes:
        raise ValueError("audio_bytes is empty")

    if client is None:
        api_key = api_key or os.getenv("GROQ_API_KEY")
        if not api_key:
            raise RuntimeError("GROQ_API_KEY not configured")
        client = Groq(api_key=api_key)

    # The SDK accepts a (filename, bytes) tuple. Passing bytes directly
    # would make it try to interpret the value as a path on disk.
    file_arg = (filename or _DEFAULT_FILENAME, audio_bytes)

    response = client.audio.transcriptions.create(
        file=file_arg,
        model=_WHISPER_MODEL,
        response_format="verbose_json",
    )

    text = (_extract_field(response, "text") or "").strip()
    segments = _extract_field(response, "segments")
    language = _extract_field(response, "language")
    duration = _extract_field(response, "duration")

    confidence = _confidence_from_segments(segments)

    duration_seconds: Optional[float] = None
    if duration is not None:
        try:
            duration_seconds = float(duration)
        except (TypeError, ValueError):
            duration_seconds = None

    return Transcript(
        text=text,
        confidence=confidence,
        language=language if isinstance(language, str) and language else None,
        duration_seconds=duration_seconds,
    )
