"""Tests for `stt.transcribe`.

The Groq SDK is never invoked — every test injects a fake client via
the `client=` kwarg so the suite runs hermetically. The fake records the
exact call args so we can assert that the file tuple, model id, and
response_format are wired correctly.
"""

from __future__ import annotations

import math
import os
from typing import Any

import pytest

import stt


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeTranscriptions:
    """Stand-in for `client.audio.transcriptions`."""

    def __init__(self, response: Any) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self.response


class _FakeAudio:
    def __init__(self, response: Any) -> None:
        self.transcriptions = _FakeTranscriptions(response)


class _FakeGroq:
    """Minimal stand-in mirroring `client.audio.transcriptions.create`."""

    def __init__(self, response: Any) -> None:
        self.audio = _FakeAudio(response)


def _fake_client(response: Any) -> _FakeGroq:
    return _FakeGroq(response)


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_transcribe_happy_path_returns_text_and_confidence():
    # avg_logprob mean = -0.15 -> confidence ~= exp(-0.15) ~= 0.8607
    response = {
        "text": "Hi, my reference is TRYP-A1B2C3.",
        "language": "english",
        "duration": 3.42,
        "segments": [
            {"avg_logprob": -0.1, "text": "Hi, "},
            {"avg_logprob": -0.2, "text": "my reference is "},
            {"avg_logprob": -0.15, "text": "TRYP-A1B2C3."},
        ],
    }
    fake = _fake_client(response)

    result = stt.transcribe(b"fake-audio-bytes", client=fake)

    assert result.text == "Hi, my reference is TRYP-A1B2C3."
    assert result.language == "english"
    assert result.duration_seconds == pytest.approx(3.42)
    assert result.confidence is not None
    assert result.confidence == pytest.approx(math.exp(-0.15), rel=1e-6)

    # Verify the call shape.
    call = fake.audio.transcriptions.calls[0]
    assert call["model"] == "whisper-large-v3-turbo"
    assert call["response_format"] == "verbose_json"
    filename, data = call["file"]
    assert filename == "audio.webm"
    assert data == b"fake-audio-bytes"


def test_transcribe_passes_custom_filename_through():
    fake = _fake_client({"text": "ok", "segments": []})

    stt.transcribe(b"abc", filename="speech.mp3", client=fake)

    call = fake.audio.transcriptions.calls[0]
    assert call["file"][0] == "speech.mp3"


# ---------------------------------------------------------------------------
# Edge: no segments
# ---------------------------------------------------------------------------


def test_transcribe_no_segments_returns_none_confidence():
    response = {
        "text": "hello",
        "language": "english",
        "duration": 0.5,
        "segments": [],
    }
    fake = _fake_client(response)

    result = stt.transcribe(b"bytes", client=fake)

    assert result.text == "hello"
    assert result.confidence is None
    # Language and duration still pass through.
    assert result.language == "english"
    assert result.duration_seconds == pytest.approx(0.5)


def test_transcribe_segments_missing_avg_logprob_returns_none_confidence():
    response = {
        "text": "hi",
        "segments": [{"text": "hi"}, {"text": "there"}],
    }
    fake = _fake_client(response)

    result = stt.transcribe(b"bytes", client=fake)

    assert result.confidence is None


# ---------------------------------------------------------------------------
# Edge: empty audio
# ---------------------------------------------------------------------------


def test_transcribe_empty_bytes_raises_before_calling_groq():
    fake = _fake_client({"text": "should-not-be-returned", "segments": []})

    with pytest.raises(ValueError):
        stt.transcribe(b"", client=fake)

    # SDK must NOT have been called.
    assert fake.audio.transcriptions.calls == []


# ---------------------------------------------------------------------------
# Edge: missing API key
# ---------------------------------------------------------------------------


def test_transcribe_missing_api_key_raises(monkeypatch):
    # Force the env var off and pass no client + no api_key override.
    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    with pytest.raises(RuntimeError, match="GROQ_API_KEY"):
        stt.transcribe(b"audio")


# ---------------------------------------------------------------------------
# Pass-through: language + duration
# ---------------------------------------------------------------------------


def test_transcribe_passes_language_and_duration_through():
    response = {
        "text": "bonjour",
        "language": "french",
        "duration": 12.0,
        "segments": [{"avg_logprob": -0.05}],
    }
    fake = _fake_client(response)

    result = stt.transcribe(b"bytes", client=fake)

    assert result.language == "french"
    assert result.duration_seconds == pytest.approx(12.0)


def test_transcribe_missing_language_returns_none():
    response = {
        "text": "hi",
        "segments": [{"avg_logprob": -0.1}],
    }
    fake = _fake_client(response)

    result = stt.transcribe(b"bytes", client=fake)

    assert result.language is None
    assert result.duration_seconds is None


# ---------------------------------------------------------------------------
# Edge: confidence clamping (positive avg_logprob shouldn't happen but defend)
# ---------------------------------------------------------------------------


def test_transcribe_confidence_clamps_to_one_when_logprob_positive():
    # avg_logprob of 2.0 would map to exp(2) ~= 7.39 — clamp to 1.0.
    response = {
        "text": "ok",
        "segments": [{"avg_logprob": 2.0}],
    }
    fake = _fake_client(response)

    result = stt.transcribe(b"bytes", client=fake)

    assert result.confidence == 1.0


def test_transcribe_confidence_clamps_to_zero_for_extreme_negative():
    # Extremely negative logprob underflows to ~0; ensure we don't return
    # a tiny negative due to floating-point noise.
    response = {
        "text": "ok",
        "segments": [{"avg_logprob": -10000.0}],
    }
    fake = _fake_client(response)

    result = stt.transcribe(b"bytes", client=fake)

    assert result.confidence is not None
    assert 0.0 <= result.confidence <= 1.0


# ---------------------------------------------------------------------------
# Attribute-style response (defensive against future SDK changes)
# ---------------------------------------------------------------------------


class _AttrResponse:
    def __init__(self, **fields: Any) -> None:
        for k, v in fields.items():
            setattr(self, k, v)


def test_transcribe_accepts_attribute_style_response():
    """The real Groq SDK returns a pydantic model with attribute access.

    Our tests use dicts for convenience but the helper must handle both.
    """
    response = _AttrResponse(
        text="attr-style",
        language="english",
        duration=1.0,
        segments=[
            {"avg_logprob": -0.1},
        ],
    )
    fake = _fake_client(response)

    result = stt.transcribe(b"bytes", client=fake)

    assert result.text == "attr-style"
    assert result.language == "english"
    assert result.duration_seconds == pytest.approx(1.0)
    assert result.confidence == pytest.approx(math.exp(-0.1), rel=1e-6)
