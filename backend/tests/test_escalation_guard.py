"""Tests for the deterministic escalation guard.

The guard enforces §7 triggers independent of the LLM. These tests are
pure (no DB, no network) and cover each trigger in isolation, multiple
triggers firing at once, the summary template, and the regex/keyword
boundaries that prevent false positives.
"""

from __future__ import annotations

import pytest

from escalation_guard import EscalationDecision, TurnContext, evaluate


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _ctx(**overrides) -> TurnContext:
    """Build a TurnContext with safe defaults; overrides flip the bits under test.

    Defaults represent a "clean" turn: text-only, intent parsed and safe,
    identity verified, no risk flag, normal message.
    """
    base = {
        "user_message": "Can you look up my booking TRYP-A1B2C3?",
        "transcript_confidence": None,
        "intent": "lookup",
        "identity_verified": True,
        "identity_attempts": 1,
        "booking_ref": "TRYP-A1B2C3",
        "customer_risk_flag": False,
        "recent_user_messages": [],
        "explicit_human_request": False,
    }
    base.update(overrides)
    return TurnContext(**base)


# ---------------------------------------------------------------------------
# unclear_transcription
# ---------------------------------------------------------------------------


def test_unclear_transcription_low_confidence_escalates():
    decision = evaluate(_ctx(transcript_confidence=0.4))
    assert decision.must_escalate is True
    assert "unclear_transcription" in decision.triggers
    assert decision.suggested_issue_type == "unclear"


def test_unclear_transcription_none_text_only_does_not_escalate():
    # Text-only path: confidence is None → guard must NOT fire on this rule.
    decision = evaluate(_ctx(transcript_confidence=None))
    assert decision.must_escalate is False
    assert decision.reason == ""
    assert decision.triggers == []


def test_unclear_transcription_boundary_just_below_floor():
    # 0.59 < 0.6 → escalates.
    decision = evaluate(_ctx(transcript_confidence=0.59))
    assert "unclear_transcription" in decision.triggers


def test_unclear_transcription_boundary_at_floor_does_not_fire():
    # 0.6 is NOT below 0.6 → safe.
    decision = evaluate(_ctx(transcript_confidence=0.6))
    assert "unclear_transcription" not in decision.triggers


# ---------------------------------------------------------------------------
# unclear_intent
# ---------------------------------------------------------------------------


def test_unclear_intent_none_long_message_escalates():
    decision = evaluate(
        _ctx(
            intent=None,
            user_message="I need help with my booking and I don't know what to do",
        )
    )
    assert decision.must_escalate is True
    assert "unclear_intent" in decision.triggers
    assert decision.suggested_issue_type == "unclear"


def test_unclear_intent_trivial_greeting_does_not_escalate():
    # "hi" is too short to escalate on — guard returns the brain to its
    # normal greeting flow.
    decision = evaluate(_ctx(intent=None, user_message="hi"))
    assert decision.must_escalate is False


@pytest.mark.parametrize("trivial", ["hi", "thanks", "ok cool", "yes"])
def test_unclear_intent_skips_trivial_messages(trivial: str):
    decision = evaluate(_ctx(intent=None, user_message=trivial))
    assert "unclear_intent" not in decision.triggers


def test_unclear_intent_literal_unclear_escalates_on_long_message():
    decision = evaluate(
        _ctx(
            intent="unclear",
            user_message="something happened with my trip and I am not sure",
        )
    )
    assert decision.must_escalate is True
    assert "unclear_intent" in decision.triggers


# ---------------------------------------------------------------------------
# identity_not_verified
# ---------------------------------------------------------------------------


def test_identity_first_attempt_does_not_escalate():
    # First ask is normal flow per §7 — only escalate AFTER a retry.
    decision = evaluate(_ctx(identity_verified=False, identity_attempts=1))
    assert "identity_not_verified" not in decision.triggers


def test_identity_second_attempt_escalates():
    decision = evaluate(_ctx(identity_verified=False, identity_attempts=2))
    assert decision.must_escalate is True
    assert "identity_not_verified" in decision.triggers
    assert decision.suggested_issue_type == "identity"


def test_identity_verified_never_fires_regardless_of_attempts():
    decision = evaluate(_ctx(identity_verified=True, identity_attempts=5))
    assert "identity_not_verified" not in decision.triggers


# ---------------------------------------------------------------------------
# risk_flag
# ---------------------------------------------------------------------------


def test_risk_flag_escalates_without_leaking_reason():
    decision = evaluate(_ctx(customer_risk_flag=True))
    assert decision.must_escalate is True
    assert "risk_flag" in decision.triggers
    # User-facing reason must NOT reveal the risk flag exists.
    assert "risk" not in decision.reason.lower()
    assert "flag" not in decision.reason.lower()
    assert decision.suggested_issue_type == "other"


# ---------------------------------------------------------------------------
# refund / date-change intents
# ---------------------------------------------------------------------------


def test_refund_processing_escalates():
    decision = evaluate(_ctx(intent="refund_process"))
    assert decision.must_escalate is True
    assert "refund_processing_requested" in decision.triggers
    assert decision.suggested_issue_type == "refund"


def test_policy_explanation_does_not_escalate():
    # We can EXPLAIN policy — only PROCESSING is human-only.
    decision = evaluate(_ctx(intent="policy"))
    assert decision.must_escalate is False


def test_date_change_escalates():
    decision = evaluate(_ctx(intent="date_change"))
    assert decision.must_escalate is True
    assert "date_change_requested" in decision.triggers
    assert decision.suggested_issue_type == "date_change"


# ---------------------------------------------------------------------------
# complaint detection
# ---------------------------------------------------------------------------


def test_complaint_intent_escalates():
    decision = evaluate(_ctx(intent="complaint"))
    assert decision.must_escalate is True
    assert "complaint_detected" in decision.triggers
    assert decision.suggested_issue_type == "complaint"


def test_complaint_keyword_in_current_message_escalates():
    decision = evaluate(_ctx(user_message="this is absolutely ridiculous"))
    assert decision.must_escalate is True
    assert "complaint_detected" in decision.triggers


def test_complaint_keyword_in_recent_messages_escalates():
    decision = evaluate(
        _ctx(
            user_message="I just want this fixed please",
            recent_user_messages=["this is unacceptable", "are you serious"],
        )
    )
    assert decision.must_escalate is True
    assert "complaint_detected" in decision.triggers


def test_complaint_word_boundary_no_false_positive_on_substring():
    # "suet" contains "sue" but is not the same word — \b boundaries protect this.
    decision = evaluate(
        _ctx(user_message="I'd like to suet up my preferences please")
    )
    assert "complaint_detected" not in decision.triggers
    assert decision.must_escalate is False


def test_complaint_keyword_case_insensitive():
    decision = evaluate(_ctx(user_message="ABSOLUTELY UNACCEPTABLE"))
    assert decision.must_escalate is True
    assert "complaint_detected" in decision.triggers


def test_complaint_does_not_fire_on_refund_request():
    # "refund" is not in the keyword set — guard must not see polite
    # "I'd like a refund" as a complaint.
    decision = evaluate(
        _ctx(intent="policy", user_message="I'd like to know about a refund")
    )
    assert "complaint_detected" not in decision.triggers


# ---------------------------------------------------------------------------
# explicit_human_request
# ---------------------------------------------------------------------------


def test_explicit_human_request_flag_escalates():
    decision = evaluate(_ctx(explicit_human_request=True))
    assert decision.must_escalate is True
    assert "explicit_human_request" in decision.triggers
    assert decision.suggested_issue_type == "other"


@pytest.mark.parametrize(
    "phrase",
    [
        "can I speak to a real human",
        "I want to talk to a person",
        "get me a manager",
        "let me speak to an agent",
        "talk to someone please",
        "get me an agent please",
    ],
)
def test_explicit_human_request_regex_phrases(phrase: str):
    decision = evaluate(_ctx(user_message=phrase))
    assert decision.must_escalate is True, f"failed on: {phrase}"
    assert "explicit_human_request" in decision.triggers


@pytest.mark.parametrize(
    "phrase",
    [
        "she's a real human being",  # unrelated mention of "human"
        "the agent at the airport was rude",  # no help-seeking framing
        "I am a person who needs my itinerary",  # no "speak/talk/get me"
    ],
)
def test_explicit_human_request_negative_regex(phrase: str):
    # Bare "human"/"person"/"agent" with no help-seeking framing must NOT
    # trigger. Keeps the guard from firing on incidental mentions.
    decision = evaluate(_ctx(intent="lookup", user_message=phrase))
    assert "explicit_human_request" not in decision.triggers


# ---------------------------------------------------------------------------
# Clean turn — no triggers
# ---------------------------------------------------------------------------


def test_clean_turn_does_not_escalate():
    decision = evaluate(_ctx())
    assert decision.must_escalate is False
    assert decision.triggers == []
    assert decision.reason == ""
    assert decision.suggested_issue_type is None
    assert decision.suggested_summary is None


# ---------------------------------------------------------------------------
# Multiple triggers
# ---------------------------------------------------------------------------


def test_multiple_triggers_priority_and_listing():
    # Date change AND complaint both fire — both must appear, priority order,
    # and suggested_issue_type comes from the first (date_change).
    decision = evaluate(
        _ctx(intent="date_change", user_message="this is absolutely ridiculous")
    )
    assert decision.must_escalate is True
    assert "date_change_requested" in decision.triggers
    assert "complaint_detected" in decision.triggers
    # Priority order from §7: date_change before complaint.
    assert decision.triggers.index("date_change_requested") < decision.triggers.index(
        "complaint_detected"
    )
    assert decision.suggested_issue_type == "date_change"


def test_risk_flag_takes_priority_over_lower_priority_triggers():
    # risk_flag sits above refund/date_change/complaint in the priority list,
    # so the user-facing category stays generic even if the user is also
    # asking for a date change.
    decision = evaluate(
        _ctx(intent="date_change", customer_risk_flag=True)
    )
    assert decision.suggested_issue_type == "other"
    assert decision.triggers[0] == "risk_flag"


# ---------------------------------------------------------------------------
# Summary template
# ---------------------------------------------------------------------------


def test_summary_template_with_full_context():
    decision = evaluate(
        _ctx(
            intent="date_change",
            booking_ref="TRYP-A1B2C3",
            identity_verified=True,
            user_message="I need to move my flight to the 18th",
        )
    )
    summary = decision.suggested_summary or ""
    assert "TRYP-A1B2C3" in summary
    assert "date_change" in summary
    assert "I need to move my flight to the 18th" in summary
    assert "Identity verified: yes" in summary


def test_summary_template_without_booking_ref():
    decision = evaluate(
        _ctx(
            intent="date_change",
            booking_ref=None,
            identity_verified=False,
            identity_attempts=0,
            user_message="I want to change my dates",
        )
    )
    summary = decision.suggested_summary or ""
    assert "not provided" in summary
    assert "Identity verified: no" in summary


def test_summary_template_truncates_long_message():
    long_message = "I am so frustrated " * 20  # > 140 chars
    assert len(long_message) > 140
    decision = evaluate(
        _ctx(intent="complaint", user_message=long_message)
    )
    summary = decision.suggested_summary or ""
    # The excerpt portion should be cut off well before the full length.
    assert "..." in summary
    # And the whole repeated string must not appear verbatim.
    assert long_message.strip() not in summary


# ---------------------------------------------------------------------------
# Return type sanity
# ---------------------------------------------------------------------------


def test_returns_pydantic_model():
    decision = evaluate(_ctx())
    assert isinstance(decision, EscalationDecision)
    dumped = decision.model_dump()
    assert dumped["must_escalate"] is False
    assert dumped["triggers"] == []
