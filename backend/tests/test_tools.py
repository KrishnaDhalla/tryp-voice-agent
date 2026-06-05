"""Tests for the tools layer.

Hermetic — no real Supabase. A tiny in-memory fake mimics the PostgREST
chain that the tools use: select, eq, insert, execute.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

import pytest

from policy_engine import RefundVerdict
from tools import (
    BookingSnapshot,
    EscalateInput,
    EscalateOutput,
    GetPolicyInput,
    GetPolicyOutput,
    RefundEligibilityInput,
    ResendInput,
    ResendOutput,
    StructuredRules,
    TOOLS,
    VerifyLookupInput,
    VerifyLookupOutput,
    check_refund_eligibility,
    escalate_to_human,
    get_policy,
    resend_itinerary,
    verify_and_lookup_booking,
)


# ---------------------------------------------------------------------------
# Fake Supabase client
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, data: list[dict]) -> None:
        self.data = data


class _FakeQuery:
    """Mimics PostgREST chain: select -> eq -> eq -> execute, or insert -> execute."""

    def __init__(self, table_name: str, rows: list[dict], parent: "FakeClient") -> None:
        self._table_name = table_name
        self._rows = rows
        self._parent = parent
        self._filters: dict[str, Any] = {}
        self._pending_insert: list[dict] | None = None

    def select(self, _columns: str) -> "_FakeQuery":
        return self

    def eq(self, column: str, value: Any) -> "_FakeQuery":
        self._filters[column] = value
        return self

    def insert(self, payload: dict | list[dict]) -> "_FakeQuery":
        if isinstance(payload, dict):
            self._pending_insert = [payload]
        else:
            self._pending_insert = list(payload)
        return self

    def execute(self) -> _FakeResponse:
        if self._pending_insert is not None:
            return self._do_insert()
        matched = [
            row
            for row in self._rows
            if all(row.get(k) == v for k, v in self._filters.items())
        ]
        return _FakeResponse(matched)

    def _do_insert(self) -> _FakeResponse:
        inserted: list[dict] = []
        for payload in self._pending_insert or []:
            row = dict(payload)
            row.setdefault(
                "created_at",
                datetime(2026, 6, 4, 12, 0, 0, tzinfo=timezone.utc).isoformat(),
            )
            self._rows.append(row)
            inserted.append(row)
        self._pending_insert = None
        return _FakeResponse(inserted)


class FakeClient:
    def __init__(
        self,
        *,
        customers: list[dict] | None = None,
        bookings: list[dict] | None = None,
        policies: list[dict] | None = None,
        escalations: list[dict] | None = None,
    ) -> None:
        self._tables: dict[str, list[dict]] = {
            "customers": list(customers or []),
            "bookings": list(bookings or []),
            "policies": list(policies or []),
            "escalations": list(escalations or []),
        }

    def table(self, name: str) -> _FakeQuery:
        rows = self._tables.setdefault(name, [])
        return _FakeQuery(name, rows, self)

    def rows(self, name: str) -> list[dict]:
        return self._tables.setdefault(name, [])


# ---------------------------------------------------------------------------
# Fixture data
# ---------------------------------------------------------------------------


SEED_POLICIES: list[dict] = [
    {"topic": "cancellation", "fare_type": "refundable",
     "refundable": True, "cancel_window_hr": 24, "refund_percent": 100,
     "change_allowed": True, "change_fee": 0,
     "policy_text": "Refundable cancellation policy."},
    {"topic": "cancellation", "fare_type": "partial",
     "refundable": True, "cancel_window_hr": 12, "refund_percent": 50,
     "change_allowed": True, "change_fee": 2000,
     "policy_text": "Partial cancellation policy."},
    {"topic": "cancellation", "fare_type": "non_refundable",
     "refundable": False, "cancel_window_hr": 0, "refund_percent": 0,
     "change_allowed": False, "change_fee": 0,
     "policy_text": "Non-refundable cancellation policy."},
    {"topic": "refund", "fare_type": "refundable",
     "refundable": True, "cancel_window_hr": 24, "refund_percent": 100,
     "change_allowed": True, "change_fee": 0,
     "policy_text": "Refundable refund policy."},
    {"topic": "refund", "fare_type": "partial",
     "refundable": True, "cancel_window_hr": 12, "refund_percent": 50,
     "change_allowed": True, "change_fee": 2000,
     "policy_text": "Partial refund policy."},
    {"topic": "refund", "fare_type": "non_refundable",
     "refundable": False, "cancel_window_hr": 0, "refund_percent": 0,
     "change_allowed": False, "change_fee": 0,
     "policy_text": "Non-refundable refund policy."},
]


def _customer(
    *,
    id: int = 1,
    full_name: str = "Aarav Sharma",
    last_name: str = "Sharma",
    email: str = "aarav.sharma@example.com",
    risk_flag: bool = False,
) -> dict:
    return {
        "id": id,
        "full_name": full_name,
        "last_name": last_name,
        "email": email,
        "risk_flag": risk_flag,
        "risk_reason": "Multiple chargebacks" if risk_flag else None,
    }


def _booking(
    *,
    booking_ref: str = "TRYP-A1B2C3",
    customer_id: int = 1,
    status: str = "confirmed",
    origin: str = "DEL",
    destination: str = "BKK",
    segments: list[dict] | None = None,
    depart_date: str = "2026-08-12",
    return_date: str | None = "2026-08-26",
    fare_type: str = "refundable",
    total_price: Any = 78500,
    currency: str = "INR",
) -> dict:
    return {
        "booking_ref": booking_ref,
        "customer_id": customer_id,
        "status": status,
        "origin": origin,
        "destination": destination,
        "segments": segments if segments is not None else [
            {"flight_no": "EK513", "from": "DEL", "to": "DXB"},
            {"flight_no": "EK372", "from": "DXB", "to": "BKK"},
        ],
        "depart_date": depart_date,
        "return_date": return_date,
        "fare_type": fare_type,
        "total_price": total_price,
        "currency": currency,
        "created_at": f"2026-01-01T00:00:00+00:00",
    }


def _client(
    *,
    customers: list[dict] | None = None,
    bookings: list[dict] | None = None,
    escalations: list[dict] | None = None,
) -> FakeClient:
    return FakeClient(
        customers=customers if customers is not None else [_customer()],
        bookings=bookings if bookings is not None else [],
        policies=SEED_POLICIES,
        escalations=escalations or [],
    )


NOW = datetime(2026, 6, 4, 0, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# verify_and_lookup_booking
# ---------------------------------------------------------------------------


def test_verify_by_ref_last_name_matches_returns_snapshot():
    booking = _booking(booking_ref="TRYP-A1B2C3", customer_id=1)
    client = _client(bookings=[booking])

    out = verify_and_lookup_booking(
        VerifyLookupInput(booking_ref="TRYP-A1B2C3", last_name="Sharma"),
        client=client,
    )

    assert out.found is True
    assert out.identity_ok is True
    assert out.must_escalate is False
    assert out.customer_risk_flag is False
    assert isinstance(out.booking, BookingSnapshot)
    assert out.booking.booking_ref == "TRYP-A1B2C3"
    assert out.booking.origin == "DEL"
    assert out.booking.destination == "BKK"
    assert out.booking.fare_type == "refundable"
    assert out.booking.total_price == Decimal("78500")
    assert out.booking.currency == "INR"
    assert out.booking.depart_date == date(2026, 8, 12)
    assert out.booking.return_date == date(2026, 8, 26)
    assert len(out.booking.segments) == 2


def test_verify_by_ref_last_name_mismatch_hides_booking():
    booking = _booking(booking_ref="TRYP-A1B2C3", customer_id=1)
    client = _client(bookings=[booking])

    out = verify_and_lookup_booking(
        VerifyLookupInput(booking_ref="TRYP-A1B2C3", last_name="Wrong"),
        client=client,
    )

    assert out.found is True
    assert out.identity_ok is False
    assert out.booking is None
    assert "identity check failed" in out.reason.lower()


def test_verify_risk_flag_sets_must_escalate_even_on_success():
    customer = _customer(id=5, last_name="Banerjee", risk_flag=True)
    booking = _booking(
        booking_ref="TRYP-N7M6L5", customer_id=5, fare_type="non_refundable"
    )
    client = _client(customers=[customer], bookings=[booking])

    out = verify_and_lookup_booking(
        VerifyLookupInput(booking_ref="TRYP-N7M6L5", last_name="Banerjee"),
        client=client,
    )

    assert out.found is True
    assert out.identity_ok is True
    assert out.customer_risk_flag is True
    assert out.must_escalate is True
    assert "security" in out.reason.lower()
    assert out.booking is not None


def test_verify_by_email_finds_latest_confirmed_booking():
    customer = _customer(id=2, last_name="Iyer", email="priya.iyer@example.com")
    earlier = _booking(
        booking_ref="TRYP-EARLY1",
        customer_id=2,
        depart_date="2026-06-04",
    )
    later = _booking(
        booking_ref="TRYP-LATER1",
        customer_id=2,
        depart_date="2026-09-20",
    )
    client = _client(customers=[customer], bookings=[earlier, later])

    out = verify_and_lookup_booking(
        VerifyLookupInput(email="priya.iyer@example.com", last_name="Iyer"),
        client=client,
    )

    assert out.found is True
    assert out.identity_ok is True
    assert out.booking is not None
    assert out.booking.booking_ref == "TRYP-LATER1"


def test_verify_by_email_still_requires_identity_check():
    customer = _customer(id=2, last_name="Iyer", email="priya.iyer@example.com")
    booking = _booking(booking_ref="TRYP-X7Y8Z9", customer_id=2)
    client = _client(customers=[customer], bookings=[booking])

    out = verify_and_lookup_booking(
        VerifyLookupInput(email="priya.iyer@example.com", last_name="NotIyer"),
        client=client,
    )

    assert out.found is True
    assert out.identity_ok is False
    assert out.booking is None


def test_verify_missing_both_ref_and_email():
    out = verify_and_lookup_booking(
        VerifyLookupInput(last_name="Sharma"),
        client=_client(),
    )

    assert out.found is False
    assert out.identity_ok is False
    assert out.booking is None
    assert "booking reference" in out.reason.lower() or "email" in out.reason.lower()
    assert out.must_escalate is False


def test_verify_booking_not_found():
    client = _client(bookings=[])
    out = verify_and_lookup_booking(
        VerifyLookupInput(booking_ref="TRYP-NOPE", last_name="Sharma"),
        client=client,
    )

    assert out.found is False
    assert out.identity_ok is False
    assert out.booking is None
    assert "no booking" in out.reason.lower()


def test_verify_case_insensitive_last_name():
    customer = _customer(id=5, last_name="Banerjee", risk_flag=True)
    booking = _booking(booking_ref="TRYP-N7M6L5", customer_id=5)
    client = _client(customers=[customer], bookings=[booking])

    out = verify_and_lookup_booking(
        VerifyLookupInput(booking_ref="TRYP-N7M6L5", last_name="banerjee"),
        client=client,
    )

    assert out.identity_ok is True


def test_verify_strips_whitespace_on_last_name():
    customer = _customer(id=5, last_name="Banerjee", risk_flag=True)
    booking = _booking(booking_ref="TRYP-N7M6L5", customer_id=5)
    client = _client(customers=[customer], bookings=[booking])

    out = verify_and_lookup_booking(
        VerifyLookupInput(booking_ref="TRYP-N7M6L5", last_name="  Banerjee  "),
        client=client,
    )

    assert out.identity_ok is True


# ---------------------------------------------------------------------------
# resend_itinerary
# ---------------------------------------------------------------------------


def test_resend_existing_booking_returns_masked_email():
    customer = _customer(id=1, email="aarav.sharma@example.com")
    booking = _booking(booking_ref="TRYP-A1B2C3", customer_id=1)
    client = _client(customers=[customer], bookings=[booking])

    out = resend_itinerary(ResendInput(booking_ref="TRYP-A1B2C3"), client=client)

    assert out.sent is True
    assert out.sent_to == "a***@example.com"
    assert out.reason


def test_resend_booking_not_found():
    client = _client(bookings=[])
    out = resend_itinerary(ResendInput(booking_ref="TRYP-NOPE"), client=client)

    assert out.sent is False
    assert out.sent_to is None
    assert "not found" in out.reason.lower()


def test_resend_short_local_part_email_masks_safely():
    customer = _customer(id=42, email="a@x.com")
    booking = _booking(booking_ref="TRYP-SHORT1", customer_id=42)
    client = _client(customers=[customer], bookings=[booking])

    out = resend_itinerary(ResendInput(booking_ref="TRYP-SHORT1"), client=client)

    assert out.sent is True
    assert out.sent_to == "a***@x.com"


# ---------------------------------------------------------------------------
# get_policy
# ---------------------------------------------------------------------------


def test_get_policy_cancellation_refundable():
    out = get_policy(
        GetPolicyInput(topic="cancellation", fare_type="refundable"),
        client=_client(),
    )

    assert out.found is True
    assert "refundable" in out.policy_text.lower()
    assert out.structured_rules.refundable is True
    assert out.structured_rules.cancel_window_hr == 24
    assert out.structured_rules.refund_percent == 100
    assert out.structured_rules.change_allowed is True
    assert out.structured_rules.change_fee == Decimal("0")


def test_get_policy_refund_non_refundable_zero_percent():
    out = get_policy(
        GetPolicyInput(topic="refund", fare_type="non_refundable"),
        client=_client(),
    )

    assert out.found is True
    assert out.structured_rules.refundable is False
    assert out.structured_rules.refund_percent == 0
    assert out.structured_rules.change_allowed is False


def test_get_policy_unknown_combination_returns_found_false():
    # Build a client with no policies at all.
    client = FakeClient(
        customers=[_customer()], bookings=[], policies=[], escalations=[]
    )

    out = get_policy(
        GetPolicyInput(topic="date_change", fare_type="refundable"), client=client
    )

    assert out.found is False
    assert out.policy_text == ""
    assert out.structured_rules.refundable is False
    assert out.structured_rules.cancel_window_hr == 0
    assert out.structured_rules.refund_percent == 0
    assert out.structured_rules.change_allowed is False
    assert out.structured_rules.change_fee is None


# ---------------------------------------------------------------------------
# check_refund_eligibility (wrapper)
# ---------------------------------------------------------------------------


def test_refund_eligibility_wrapper_passes_through_verdict():
    booking = _booking(
        booking_ref="TRYP-A1B2C3",
        fare_type="refundable",
        depart_date="2026-08-12",
        total_price=78500,
        currency="INR",
    )
    client = _client(bookings=[booking])

    verdict = check_refund_eligibility(
        RefundEligibilityInput(booking_ref="TRYP-A1B2C3"),
        client=client,
        now=NOW,
    )

    assert isinstance(verdict, RefundVerdict)
    assert verdict.eligible is True
    assert verdict.refund_percent == 100
    assert verdict.refund_amount == Decimal("78500.00")
    assert verdict.currency == "INR"


def test_refund_eligibility_wrapper_passes_now_through():
    # Inside the 24-hour refundable window → ineligible.
    booking = _booking(
        booking_ref="TRYP-NOW1",
        fare_type="refundable",
        depart_date="2026-06-04",
        total_price=1000,
        currency="INR",
    )
    client = _client(bookings=[booking])
    now_inside = datetime(2026, 6, 3, 12, 0, 0, tzinfo=timezone.utc)

    verdict = check_refund_eligibility(
        RefundEligibilityInput(booking_ref="TRYP-NOW1"),
        client=client,
        now=now_inside,
    )

    assert verdict.eligible is False
    assert verdict.refund_percent == 0


# ---------------------------------------------------------------------------
# escalate_to_human
# ---------------------------------------------------------------------------


_TICKET_PATTERN = re.compile(r"^TRYP-ESC-[0-9A-F]{8}$")


def test_escalate_inserts_row_with_correct_ticket_pattern():
    client = _client()

    out = escalate_to_human(
        EscalateInput(
            booking_ref="TRYP-A1B2C3",
            issue_type="date_change",
            summary="User wants to move from 14 to 18 May.",
            session_id="sess-1",
            transcript="full convo",
        ),
        client=client,
    )

    assert isinstance(out, EscalateOutput)
    assert _TICKET_PATTERN.match(out.ticket_id), out.ticket_id
    assert isinstance(out.created_at, datetime)

    rows = client.rows("escalations")
    assert len(rows) == 1
    row = rows[0]
    assert row["ticket_id"] == out.ticket_id
    assert row["booking_ref"] == "TRYP-A1B2C3"
    assert row["issue_type"] == "date_change"
    assert row["summary"] == "User wants to move from 14 to 18 May."
    assert row["session_id"] == "sess-1"
    assert row["transcript"] == "full convo"
    assert row["status"] == "open"


def test_escalate_consecutive_calls_produce_unique_ticket_ids():
    client = _client()

    a = escalate_to_human(
        EscalateInput(issue_type="complaint", summary="First."),
        client=client,
    )
    b = escalate_to_human(
        EscalateInput(issue_type="complaint", summary="Second."),
        client=client,
    )

    assert a.ticket_id != b.ticket_id
    assert _TICKET_PATTERN.match(a.ticket_id)
    assert _TICKET_PATTERN.match(b.ticket_id)


def test_escalate_allows_missing_booking_ref():
    client = _client()

    out = escalate_to_human(
        EscalateInput(
            issue_type="complaint",
            summary="User upset, no booking yet.",
            session_id="sess-x",
        ),
        client=client,
    )

    assert _TICKET_PATTERN.match(out.ticket_id)
    rows = client.rows("escalations")
    assert rows[0]["booking_ref"] is None


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_tools_registry_has_exactly_the_five_tools():
    assert set(TOOLS.keys()) == {
        "verify_and_lookup_booking",
        "resend_itinerary",
        "get_policy",
        "check_refund_eligibility",
        "escalate_to_human",
    }
    # Each value is (callable, input_model, output_model).
    for name, (fn, input_model, output_model) in TOOLS.items():
        assert callable(fn), name
        assert issubclass(input_model, __import__("pydantic").BaseModel), name
        assert issubclass(output_model, __import__("pydantic").BaseModel), name
