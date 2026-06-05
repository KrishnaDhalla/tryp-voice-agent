"""Deterministic escalation guard.

Routing-by-rules, not routing-by-vibes. The LLM may *choose* to escalate,
but this module enforces the §7 triggers regardless of what the LLM
decided. Same principle as the policy engine: the LLM never gets to
*unilaterally* decide whether to hand off — a server-side deterministic
check has the final say.

Pure and in-process: no DB, no LLM, no I/O. Callers feed in a
`TurnContext` snapshot and get back an `EscalationDecision`. The tools
layer (Step 8) is what actually writes the escalation row.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, Field


# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

# Conservative complaint/anger lexicon. Word-boundary matched,
# case-insensitive. Deliberately small — false positives ("I'd like a
# refund" reading as a complaint) are worse than false negatives because
# the brain itself usually flags `intent="complaint"` anyway.
_COMPLAINT_KEYWORDS: frozenset[str] = frozenset(
    {
        "angry",
        "furious",
        "ridiculous",
        "terrible",
        "worst",
        "unacceptable",
        "complaint",
        "lawsuit",
        "lawyer",
        "sue",
        "refuse",
        "disgusting",
        "scam",
        "fraud",
    }
)

_COMPLAINT_REGEX = re.compile(
    r"\b(" + "|".join(sorted(_COMPLAINT_KEYWORDS, key=len, reverse=True)) + r")\b",
    re.IGNORECASE,
)

# Help-seeking framing required — "speak to / talk to / get me" + a
# person noun. Bare mentions of "human" elsewhere ("she's a real human
# being") must NOT trigger; that's why an explicit help-seeking verb is
# required. The optional "real" lets "speak to a real human" match via
# the same construction without licensing bare-"real" phrasing.
_HUMAN_REQUEST_REGEX = re.compile(
    r"\b("
    r"(?:speak|talk)\s+to\s+(?:a\s+|an\s+)?(?:real\s+)?(?:human|person|agent|someone|manager)"
    r"|get\s+me\s+(?:a\s+|an\s+)?(?:real\s+)?(?:human|person|agent|manager)"
    r")\b",
    re.IGNORECASE,
)

# Transcription confidence floor. Below this, the STT output is too
# fuzzy to act on — defer to a human. None means text-only (no STT),
# in which case this check is skipped.
_CONFIDENCE_FLOOR = 0.6

# How many "trivial" words an unclear-intent message must exceed before
# we escalate. "hi" / "thanks" / "ok cool" stay below the bar.
_UNCLEAR_INTENT_MIN_WORDS = 3

# Identity ask budget. The first ask is normal flow (§7 says "Ask once
# for last name/email"). We only escalate once we've already asked and
# failed at least once — i.e. attempts >= 2.
_IDENTITY_ATTEMPT_LIMIT = 2

# Summary template truncation for the user-message excerpt.
_SUMMARY_EXCERPT_MAX = 140


# Priority order: the first trigger that fires drives `suggested_issue_type`.
# Keeping this as a single list avoids the bug where two paths disagree
# about which trigger "wins" when several fire.
_TRIGGER_PRIORITY: tuple[str, ...] = (
    "unclear_transcription",
    "unclear_intent",
    "identity_not_verified",
    "risk_flag",
    "refund_processing_requested",
    "date_change_requested",
    "complaint_detected",
    "explicit_human_request",
)

_TRIGGER_TO_ISSUE_TYPE: dict[str, str] = {
    "unclear_transcription": "unclear",
    "unclear_intent": "unclear",
    "identity_not_verified": "identity",
    # Don't leak that we maintain a risk_flag — the user-facing category
    # stays generic.
    "risk_flag": "other",
    "refund_processing_requested": "refund",
    "date_change_requested": "date_change",
    "complaint_detected": "complaint",
    "explicit_human_request": "other",
}

_TRIGGER_REASONS: dict[str, str] = {
    "unclear_transcription": "Let me get a human agent who can help directly.",
    "unclear_intent": "Let me get a human agent who can help directly.",
    "identity_not_verified": (
        "I wasn't able to verify the booking — an agent can help you securely."
    ),
    "risk_flag": "For security, this needs an agent.",
    "refund_processing_requested": (
        "Refund processing is handled by a specialist agent."
    ),
    "date_change_requested": (
        "Date changes are handled by a specialist so we get your fare rules right."
    ),
    "complaint_detected": (
        "I want to make sure you're properly heard — connecting you to an agent."
    ),
    "explicit_human_request": "Of course — connecting you to a human agent.",
}


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class EscalationDecision(BaseModel):
    """Verdict returned by `evaluate`.

    `triggers` lists every rule that fired (priority-ordered) so callers
    can log the full picture even when only the first trigger drives the
    user-facing copy.
    """

    must_escalate: bool
    triggers: list[str] = Field(default_factory=list)
    reason: str = ""
    suggested_issue_type: str | None = None
    suggested_summary: str | None = None


class TurnContext(BaseModel):
    """Snapshot of the current turn the guard inspects.

    Voice slice will set `transcript_confidence`; text-only callers leave
    it None so the corresponding trigger is a no-op.
    """

    user_message: str
    transcript_confidence: float | None = None
    intent: str | None = None
    identity_verified: bool = False
    identity_attempts: int = 0
    booking_ref: str | None = None
    customer_risk_flag: bool = False
    recent_user_messages: list[str] = Field(default_factory=list)
    explicit_human_request: bool = False


# ---------------------------------------------------------------------------
# Trigger checks
# ---------------------------------------------------------------------------


def _is_unclear_transcription(ctx: TurnContext) -> bool:
    return (
        ctx.transcript_confidence is not None
        and ctx.transcript_confidence < _CONFIDENCE_FLOOR
    )


def _is_unclear_intent(ctx: TurnContext) -> bool:
    if ctx.intent not in (None, "unclear"):
        return False
    # Avoid escalating "hi" / "thanks" — they get a normal greeting back.
    word_count = len(ctx.user_message.split())
    return word_count > _UNCLEAR_INTENT_MIN_WORDS


def _is_identity_not_verified(ctx: TurnContext) -> bool:
    return (
        not ctx.identity_verified
        and ctx.identity_attempts >= _IDENTITY_ATTEMPT_LIMIT
    )


def _contains_complaint_keyword(text: str) -> bool:
    return bool(_COMPLAINT_REGEX.search(text or ""))


def _is_complaint(ctx: TurnContext) -> bool:
    if ctx.intent == "complaint":
        return True
    if _contains_complaint_keyword(ctx.user_message):
        return True
    # Scan only the last two recent messages — older context shouldn't
    # keep an old complaint alive after the user has moved on.
    for prior in ctx.recent_user_messages[-2:]:
        if _contains_complaint_keyword(prior):
            return True
    return False


def _is_explicit_human_request(ctx: TurnContext) -> bool:
    if ctx.explicit_human_request:
        return True
    return bool(_HUMAN_REQUEST_REGEX.search(ctx.user_message or ""))


# ---------------------------------------------------------------------------
# Summary template
# ---------------------------------------------------------------------------


def _truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "..."


def _build_summary(ctx: TurnContext, issue_type: str) -> str:
    booking = ctx.booking_ref or "not provided"
    excerpt = _truncate(ctx.user_message, _SUMMARY_EXCERPT_MAX)
    verified = "yes" if ctx.identity_verified else "no"
    return (
        f"Issue: {issue_type}. "
        f"Booking: {booking}. "
        f'User said: "{excerpt}". '
        f"Identity verified: {verified}."
    )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def evaluate(ctx: TurnContext) -> EscalationDecision:
    """Return whether this turn must escalate, and why.

    Each trigger is independent — they're all checked, and every one
    that fires lands in `triggers`. The first one (per `_TRIGGER_PRIORITY`)
    drives `suggested_issue_type` and `reason`.
    """

    checks: dict[str, bool] = {
        "unclear_transcription": _is_unclear_transcription(ctx),
        "unclear_intent": _is_unclear_intent(ctx),
        "identity_not_verified": _is_identity_not_verified(ctx),
        "risk_flag": ctx.customer_risk_flag,
        "refund_processing_requested": ctx.intent == "refund_process",
        "date_change_requested": ctx.intent == "date_change",
        "complaint_detected": _is_complaint(ctx),
        "explicit_human_request": _is_explicit_human_request(ctx),
    }

    triggers = [code for code in _TRIGGER_PRIORITY if checks[code]]

    if not triggers:
        return EscalationDecision(must_escalate=False)

    primary = triggers[0]
    issue_type = _TRIGGER_TO_ISSUE_TYPE[primary]
    return EscalationDecision(
        must_escalate=True,
        triggers=triggers,
        reason=_TRIGGER_REASONS[primary],
        suggested_issue_type=issue_type,
        suggested_summary=_build_summary(ctx, issue_type),
    )
