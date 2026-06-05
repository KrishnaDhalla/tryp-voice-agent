"""FastAPI entry point for the Tryp voice support backend.

Loads environment variables from the project root `.env` and exposes:
  - GET  /health      — liveness + service-config check
  - POST /chat        — one conversational turn (text-only)
  - POST /voice-turn  — one voice turn (multipart audio -> STT -> brain)

Both `/chat` and `/voice-turn` share the same orchestration body via
`_run_turn`: persist user message -> brain (Groq + tools) -> deterministic
escalation guard -> persist assistant reply. Voice additionally passes
`transcript_confidence` so the guard's `unclear_transcription` trigger
becomes live (it stays dormant for text-only callers).
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_PROJECT_ROOT / ".env")

# Local imports go after load_dotenv so module-level config sees the env.
import brain  # noqa: E402
import db  # noqa: E402
import escalation_guard  # noqa: E402
import stt  # noqa: E402
import tools  # noqa: E402

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

app = FastAPI(title="Tryp Voice Support", version="0.2.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://localhost:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# /health
# ---------------------------------------------------------------------------


@app.get("/health")
def health() -> dict:
    db_configured = bool(
        os.getenv("SUPABASE_URL") and os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    )
    llm_configured = bool(os.getenv("GROQ_API_KEY"))
    return {
        "status": "ok",
        "service": "tryp-voice-support",
        "db_configured": db_configured,
        "llm_configured": llm_configured,
    }


# ---------------------------------------------------------------------------
# Shared chat orchestration
# ---------------------------------------------------------------------------


# How many prior turns to feed back to the brain as context. Keeps token
# use bounded and avoids the model re-litigating closed sub-turns.
_HISTORY_TURN_LIMIT = 12


class ChatRequest(BaseModel):
    session_id: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1)


class ChatResponse(BaseModel):
    session_id: str
    reply_text: str
    booking: Optional[dict] = None
    escalation: Optional[dict] = None
    tool_calls: list[dict] = Field(default_factory=list)
    triggers: list[str] = Field(default_factory=list)
    # Populated by /voice-turn only; None for /chat callers.
    transcript: Optional[str] = None
    transcript_confidence: Optional[float] = None


def _ensure_conversation(client, session_id: str) -> str:
    """Return the conversation UUID for `session_id`, creating one if needed."""
    existing = (
        client.table("conversations")
        .select("id")
        .eq("session_id", session_id)
        .limit(1)
        .execute()
    )
    if existing.data:
        return existing.data[0]["id"]
    created = (
        client.table("conversations")
        .insert({"session_id": session_id})
        .execute()
    )
    return created.data[0]["id"]


def _load_history(client, conversation_id: str) -> list[brain.HistoryTurn]:
    rows = (
        client.table("messages")
        .select("role, content")
        .eq("conversation_id", conversation_id)
        .order("created_at", desc=False)
        .execute()
    ).data or []
    rows = rows[-_HISTORY_TURN_LIMIT:]
    turns: list[brain.HistoryTurn] = []
    for r in rows:
        role = "model" if r["role"] == "assistant" else r["role"]
        turns.append(brain.HistoryTurn(role=role, text=r.get("content") or ""))
    return turns


def _persist_message(client, conversation_id: str, role: str, content: str) -> None:
    client.table("messages").insert(
        {"conversation_id": conversation_id, "role": role, "content": content}
    ).execute()


def _intent_from_tool_calls(tool_calls: list[dict]) -> Optional[str]:
    """Derive a coarse intent label from what the brain called.

    Used by the escalation guard for the few triggers that depend on a
    parsed intent. Not a real classifier — best-effort signal.
    """
    if not tool_calls:
        return None
    # If the brain escalated itself, the issue_type is the strongest signal.
    for tc in reversed(tool_calls):
        if tc["name"] == "escalate_to_human":
            issue = (tc.get("args") or {}).get("issue_type")
            if issue == "refund":
                return "refund_process"
            if issue == "date_change":
                return "date_change"
            if issue == "complaint":
                return "complaint"
            if issue == "identity":
                return "unclear"
            return "other"
    # Otherwise infer from the last non-escalate call.
    last = tool_calls[-1]["name"]
    return {
        "verify_and_lookup_booking": "lookup",
        "resend_itinerary": "resend",
        "get_policy": "policy",
        "check_refund_eligibility": "refund_explain",
    }.get(last)


def _count_identity_attempts(client, conversation_id: str) -> int:
    """How many user turns in this conversation followed an identity ask.

    Approximation: count assistant messages mentioning 'last name' — each
    one represents an identity prompt.
    """
    rows = (
        client.table("messages")
        .select("role, content")
        .eq("conversation_id", conversation_id)
        .eq("role", "assistant")
        .execute()
    ).data or []
    return sum(1 for r in rows if "last name" in (r.get("content") or "").lower())


def _recent_user_messages(client, conversation_id: str, limit: int = 3) -> list[str]:
    rows = (
        client.table("messages")
        .select("content")
        .eq("conversation_id", conversation_id)
        .eq("role", "user")
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    ).data or []
    return [r["content"] for r in rows if r.get("content")]


def _build_transcript(client, conversation_id: str) -> str:
    rows = (
        client.table("messages")
        .select("role, content")
        .eq("conversation_id", conversation_id)
        .order("created_at", desc=False)
        .execute()
    ).data or []
    lines: list[str] = []
    for r in rows:
        role = r.get("role") or ""
        content = (r.get("content") or "").strip()
        if content:
            lines.append(f"{role}: {content}")
    return "\n".join(lines)


def _override_with_escalation(
    *,
    decision: escalation_guard.EscalationDecision,
    session_id: str,
    booking_ref: Optional[str],
    transcript: str,
) -> dict:
    """Create an escalation row when the guard fires but the brain didn't."""
    result = tools.escalate_to_human(
        tools.EscalateInput(
            booking_ref=booking_ref,
            issue_type=decision.suggested_issue_type or "other",
            summary=decision.suggested_summary or decision.reason,
            session_id=session_id,
            transcript=transcript,
        )
    )
    return {
        "ticket_id": result.ticket_id,
        "created_at": result.created_at.isoformat(),
    }


def _run_turn(
    *,
    session_id: str,
    user_message: str,
    transcript_confidence: Optional[float] = None,
    client,
) -> ChatResponse:
    """Run one conversational turn end-to-end.

    Shared by both `/chat` and `/voice-turn`. The only difference between
    the two callers is that `/voice-turn` passes a `transcript_confidence`
    (so the guard's `unclear_transcription` trigger can fire) and then
    attaches the transcript fields to the response after this returns.
    """
    conversation_id = _ensure_conversation(client, session_id)

    # Persist the user turn BEFORE calling the brain so identity-attempt
    # counts and recent-message scans see it.
    _persist_message(client, conversation_id, "user", user_message)

    history = _load_history(client, conversation_id)
    # The history we pass to the brain should exclude the message we
    # just added (the brain receives that separately as user_message).
    prior_history = history[:-1] if history else []

    try:
        brain_result = brain.run_turn(
            user_message, history=prior_history, session_id=session_id
        )
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("brain.run_turn failed")
        raise HTTPException(status_code=500, detail=f"brain error: {e}")

    # Build TurnContext for the deterministic guard. `transcript_confidence`
    # is None for /chat (text-only) and a real probability for /voice-turn —
    # the guard's unclear_transcription check is a no-op when None.
    ctx = escalation_guard.TurnContext(
        user_message=user_message,
        transcript_confidence=transcript_confidence,
        intent=_intent_from_tool_calls(brain_result.tool_calls),
        identity_verified=brain_result.identity_verified,
        identity_attempts=_count_identity_attempts(client, conversation_id),
        booking_ref=(brain_result.booking or {}).get("booking_ref")
        if brain_result.booking
        else None,
        customer_risk_flag=brain_result.customer_risk_flag,
        recent_user_messages=_recent_user_messages(client, conversation_id),
    )
    decision = escalation_guard.evaluate(ctx)

    reply_text = brain_result.reply_text or ""
    escalation = brain_result.escalation
    triggers = decision.triggers

    if decision.must_escalate and escalation is None:
        # Brain didn't escalate but the guard says we must. Override.
        transcript = _build_transcript(client, conversation_id)
        booking_ref = (
            (brain_result.booking or {}).get("booking_ref")
            if brain_result.booking
            else None
        )
        escalation = _override_with_escalation(
            decision=decision,
            session_id=session_id,
            booking_ref=booking_ref,
            transcript=transcript,
        )
        reply_text = decision.reason

    if not reply_text:
        reply_text = (
            "Sorry, I couldn't put a reply together — connecting you to an agent."
        )

    _persist_message(client, conversation_id, "assistant", reply_text)

    return ChatResponse(
        session_id=session_id,
        reply_text=reply_text,
        booking=brain_result.booking,
        escalation=escalation,
        tool_calls=brain_result.tool_calls,
        triggers=triggers,
    )


# ---------------------------------------------------------------------------
# /chat
# ---------------------------------------------------------------------------


def _require_runtime() -> object:
    """Validate runtime config and return the Supabase client.

    Both endpoints need the DB + Groq key, so the precondition lives here.
    """
    client = db.get_client()
    if client is None:
        raise HTTPException(status_code=503, detail="Database not configured")
    if not os.getenv("GROQ_API_KEY"):
        raise HTTPException(status_code=503, detail="GROQ_API_KEY not configured")
    return client


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest) -> ChatResponse:
    client = _require_runtime()
    return _run_turn(
        session_id=req.session_id,
        user_message=req.message,
        client=client,
    )


# ---------------------------------------------------------------------------
# /voice-turn
# ---------------------------------------------------------------------------


@app.post("/voice-turn", response_model=ChatResponse)
async def voice_turn(
    session_id: str = Form(..., min_length=1),
    audio: UploadFile = File(...),
) -> ChatResponse:
    """Multipart voice endpoint: STT -> shared chat orchestration.

    The frontend posts a recorded audio blob and a session id; we
    transcribe with Groq Whisper, then feed the transcript into the same
    `_run_turn` body as `/chat`. Voice additionally passes the STT
    confidence into the escalation guard so a low-confidence transcript
    routes straight to a human.
    """
    client = _require_runtime()

    audio_bytes = await audio.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio upload")

    try:
        transcript = stt.transcribe(
            audio_bytes,
            filename=audio.filename or "audio.webm",
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:
        logger.exception("stt.transcribe failed")
        raise HTTPException(status_code=502, detail=f"STT error: {e}")

    if not transcript.text.strip():
        raise HTTPException(status_code=400, detail="Could not transcribe audio")

    response = _run_turn(
        session_id=session_id,
        user_message=transcript.text,
        transcript_confidence=transcript.confidence,
        client=client,
    )
    # Attach the STT surface so the frontend can render what we heard.
    response.transcript = transcript.text
    response.transcript_confidence = transcript.confidence
    return response
