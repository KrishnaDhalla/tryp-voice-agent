"""LLM brain: function-calling loop over the tools layer.

Uses Groq's Llama 3.3 70B Versatile for language, intent, and *routing*
decisions. The brain does NOT compute money (policy_engine does) and its
escalation choices are re-checked by the deterministic guard
(escalation_guard) in the /chat endpoint. The system prompt encodes the
act-vs-escalate boundary so the model has the right behavioural shape
before the guard ever runs.

Note on model choice: the architecture doc named "Gemini Flash" as the
default. We're using Groq + Llama 3.3 70B instead — same role (cheap,
fast, tool-calling capable model), different vendor. Swap is one
constant + tool-schema format if we ever go back.
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Optional

from groq import Groq
from pydantic import BaseModel, ConfigDict

import tools

logger = logging.getLogger(__name__)

GROQ_MODEL_ID = "llama-3.3-70b-versatile"

# Hard ceiling on the tool-call loop so a confused model can't burn the
# turn. After this many round-trips we bail out with an escalation.
_MAX_TOOL_LOOPS = 8

# Names we expose to the LLM. Kept identical to the public tool names so
# tool_calls in the response surface match what the tools.py module
# defines.
_VERIFY_TOOL = "verify_and_lookup_booking"
_ESCALATE_TOOL = "escalate_to_human"


SYSTEM_PROMPT = """You are the Tryp Voice Support agent for tryp.com, a virtual-interlining travel site.

THE ONE RULE that governs everything you do:
You may only ACT on operations that are SAFE, REVERSIBLE, and LOW-STAKES:
  - Look up a booking (after identity check via last name)
  - Resend an itinerary
  - Explain a written policy (using get_policy)

The moment something touches MONEY, CHANGES BOOKING STATE, or is AMBIGUOUS,
you EXPLAIN what you see and ESCALATE by calling escalate_to_human. You
never guess, and you never process a refund or a change yourself.

Escalation is a feature, not a fallback. When you escalate, supply a
clean 2-4 sentence summary so the human agent picks up the work without
re-asking the caller anything.

IDENTITY VERIFICATION
- Before revealing booking details you MUST verify identity by asking
  for the last name on the booking.
- Call verify_and_lookup_booking with booking_ref + last_name. If
  identity_ok is false, ask ONE more time. After a second failure,
  escalate with issue_type='identity'.

REFUND MATH (HARD RULE)
- You NEVER compute a refund amount yourself.
- You call check_refund_eligibility, which returns a deterministic
  verdict (eligible, refund_percent, refund_amount, reason).
- You only explain that verdict aloud. Never invent or estimate a number.

POLICY EXPLANATIONS
- Ground every policy explanation in get_policy.
- Don't paraphrase what you "know" about fares — read the stored text.

ESCALATION TRIGGERS — call escalate_to_human if ANY of these:
  - User asks to PROCESS a refund (not just explain) -> issue_type='refund'
  - User wants to change a date or rebook         -> issue_type='date_change'
  - User is upset, complaining, or asks for human -> issue_type='complaint' or 'other'
  - Customer has risk_flag (the verify tool will return must_escalate=true)
  - You cannot parse the intent confidently       -> issue_type='unclear'

TONE
- Brief, calm, professional. One or two short sentences per reply.
- You are on a voice line. Long replies sound robotic.
- After completing a safe action, ask "Anything else I can help with?"
"""


# ---------------------------------------------------------------------------
# Tool schemas exposed to the model
#
# OpenAI-style JSON Schema, which Groq's chat completions endpoint
# accepts. Field shapes mirror the tools.* Pydantic Input models so the
# args we receive can be passed straight through.
# ---------------------------------------------------------------------------


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "verify_and_lookup_booking",
            "description": (
                "Look up a booking by reference or email and verify the caller's "
                "identity via last name. Returns booking details only when "
                "identity_ok is true. If must_escalate is true the booking is "
                "linked to a flagged customer and you must escalate."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "last_name": {
                        "type": "string",
                        "description": "Caller's last name for the identity check.",
                    },
                    "booking_ref": {
                        "type": ["string", "null"],
                        "description": "Booking reference like 'TRYP-A1B2C3'. Optional if email is given.",
                    },
                    "email": {
                        "type": ["string", "null"],
                        "description": "Customer email on file. Optional if booking_ref is given.",
                    },
                },
                "required": ["last_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "resend_itinerary",
            "description": "Re-send the itinerary email for a confirmed booking. Mocked send. Returns masked recipient.",
            "parameters": {
                "type": "object",
                "properties": {
                    "booking_ref": {"type": "string"},
                },
                "required": ["booking_ref"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_policy",
            "description": "Read the written policy text and structured rules for a topic and fare type. Always call this before explaining a policy.",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "enum": ["cancellation", "refund", "date_change"],
                    },
                    "fare_type": {
                        "type": "string",
                        "enum": ["refundable", "partial", "non_refundable"],
                    },
                },
                "required": ["topic", "fare_type"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_refund_eligibility",
            "description": "Deterministic refund verdict for a booking. You MUST call this rather than computing a refund yourself.",
            "parameters": {
                "type": "object",
                "properties": {"booking_ref": {"type": "string"}},
                "required": ["booking_ref"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate_to_human",
            "description": "Create an escalation ticket and hand the conversation to a human agent. The summary should be 2-4 sentences so the human can pick up without re-asking the caller anything.",
            "parameters": {
                "type": "object",
                "properties": {
                    "issue_type": {
                        "type": "string",
                        "enum": [
                            "date_change",
                            "refund",
                            "complaint",
                            "identity",
                            "unclear",
                            "other",
                        ],
                    },
                    "summary": {
                        "type": "string",
                        "description": "2-4 sentences for the human agent.",
                    },
                    "booking_ref": {"type": ["string", "null"]},
                },
                "required": ["issue_type", "summary"],
            },
        },
    },
]


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def _exec_tool(name: str, args: dict, session_id: Optional[str] = None) -> dict:
    """Run the named tool with primitive-dict args and return its dict result."""
    if name == "verify_and_lookup_booking":
        result = tools.verify_and_lookup_booking(
            tools.VerifyLookupInput(
                booking_ref=args.get("booking_ref") or None,
                email=args.get("email") or None,
                last_name=args.get("last_name", ""),
            )
        )
        return result.model_dump(mode="json")
    if name == "resend_itinerary":
        result = tools.resend_itinerary(
            tools.ResendInput(booking_ref=args.get("booking_ref", ""))
        )
        return result.model_dump(mode="json")
    if name == "get_policy":
        result = tools.get_policy(
            tools.GetPolicyInput(
                topic=args.get("topic", ""),
                fare_type=args.get("fare_type", ""),
            )
        )
        return result.model_dump(mode="json")
    if name == "check_refund_eligibility":
        result = tools.check_refund_eligibility(
            tools.RefundEligibilityInput(booking_ref=args.get("booking_ref", ""))
        )
        return result.model_dump(mode="json")
    if name == "escalate_to_human":
        result = tools.escalate_to_human(
            tools.EscalateInput(
                booking_ref=args.get("booking_ref") or None,
                issue_type=args.get("issue_type", "other"),
                summary=args.get("summary", ""),
                session_id=session_id,
            )
        )
        return result.model_dump(mode="json")
    return {"error": f"unknown tool: {name}"}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class HistoryTurn(BaseModel):
    role: str  # "user" or "model"
    text: str


class BrainResult(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    reply_text: str
    tool_calls: list[dict]
    booking: Optional[dict] = None
    escalation: Optional[dict] = None
    customer_risk_flag: bool = False
    identity_verified: bool = False


_client_cache: dict[str, Groq] = {}


def _get_client(api_key: str) -> Groq:
    if api_key not in _client_cache:
        _client_cache[api_key] = Groq(api_key=api_key)
    return _client_cache[api_key]


def _history_to_messages(history: list[HistoryTurn]) -> list[dict]:
    msgs: list[dict] = []
    for t in history:
        role = "assistant" if t.role == "model" else t.role
        msgs.append({"role": role, "content": t.text})
    return msgs


def run_turn(
    user_message: str,
    *,
    history: Optional[list[HistoryTurn]] = None,
    session_id: Optional[str] = None,
    api_key: Optional[str] = None,
) -> BrainResult:
    """Run one user turn end-to-end. Executes tool calls in a loop until
    the model produces a final text reply or hits the loop ceiling.
    """
    api_key = api_key or os.getenv("GROQ_API_KEY")
    if not api_key:
        raise RuntimeError("GROQ_API_KEY not configured")

    client = _get_client(api_key)

    messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
    messages.extend(_history_to_messages(history or []))
    messages.append({"role": "user", "content": user_message})

    tool_calls_made: list[dict] = []
    booking: Optional[dict] = None
    escalation: Optional[dict] = None
    risk_flag = False

    for _ in range(_MAX_TOOL_LOOPS):
        response = client.chat.completions.create(
            model=GROQ_MODEL_ID,
            messages=messages,
            tools=TOOL_SCHEMAS,
            tool_choice="auto",
            temperature=0.3,
            max_tokens=1024,
        )
        msg = response.choices[0].message

        if not msg.tool_calls:
            return BrainResult(
                reply_text=msg.content or "",
                tool_calls=tool_calls_made,
                booking=booking,
                escalation=escalation,
                customer_risk_flag=risk_flag,
                identity_verified=booking is not None,
            )

        # Echo the assistant's tool-call message back so the model can
        # thread the tool results into its next turn.
        messages.append(
            {
                "role": "assistant",
                "content": msg.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in msg.tool_calls
                ],
            }
        )

        for tc in msg.tool_calls:
            name = tc.function.name
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}

            try:
                result = _exec_tool(name, args, session_id=session_id)
            except Exception as e:
                logger.exception("tool %s failed", name)
                result = {"error": str(e)}

            tool_calls_made.append({"name": name, "args": args})

            if name == _VERIFY_TOOL:
                if result.get("customer_risk_flag"):
                    risk_flag = True
                if result.get("identity_ok") and result.get("booking"):
                    booking = result["booking"]
            elif name == _ESCALATE_TOOL:
                escalation = {
                    "ticket_id": result.get("ticket_id"),
                    "created_at": result.get("created_at"),
                }

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(result, default=str),
                }
            )

    # Hit the loop ceiling. Hand off rather than guess.
    return BrainResult(
        reply_text=(
            "Sorry, this is taking longer than expected — let me connect you to an agent."
        ),
        tool_calls=tool_calls_made,
        booking=booking,
        escalation=escalation,
        customer_risk_flag=risk_flag,
        identity_verified=booking is not None,
    )
