"""Tests for the deterministic refund policy engine.

The engine is the rules half of the three-brain split — money decisions
must be exact and auditable. These tests are hermetic: no DB, no network.
A tiny in-memory fake mimics the Supabase client chain the engine uses:
`client.table(t).select("*").eq(k, v)[.eq(...)].execute().data`.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

import pytest

from policy_engine import RefundVerdict, check_refund_eligibility


# ---------------------------------------------------------------------------
# Fake Supabase client
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, data: list[dict]) -> None:
        self.data = data


class _FakeQuery:
    """Mimics PostgREST chain: select -> eq -> eq -> execute."""

    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self._filters: dict[str, Any] = {}

    def select(self, _columns: str) -> "_FakeQuery":
        return self

    def eq(self, column: str, value: Any) -> "_FakeQuery":
        self._filters[column] = value
        return self

    def execute(self) -> _FakeResponse:
        matched = [
            row
            for row in self._rows
            if all(row.get(k) == v for k, v in self._filters.items())
        ]
        return _FakeResponse(matched)


class FakeClient:
    """In-memory stand-in for `supabase.Client` covering the engine's surface."""

    def __init__(
        self,
        *,
        bookings: list[dict] | None = None,
        policies: list[dict] | None = None,
    ) -> None:
        self._tables: dict[str, list[dict]] = {
            "bookings": list(bookings or []),
            "policies": list(policies or []),
        }

    def table(self, name: str) -> _FakeQuery:
        return _FakeQuery(self._tables.get(name, []))


# ---------------------------------------------------------------------------
# Fixture data — mirrors the seed exactly so tests catch any drift.
# ---------------------------------------------------------------------------


SEED_POLICIES: list[dict] = [
    # cancellation
    {"topic": "cancellation", "fare_type": "refundable",
     "refundable": True, "cancel_window_hr": 24, "refund_percent": 100},
    {"topic": "cancellation", "fare_type": "partial",
     "refundable": True, "cancel_window_hr": 12, "refund_percent": 50},
    {"topic": "cancellation", "fare_type": "non_refundable",
     "refundable": False, "cancel_window_hr": 0, "refund_percent": 0},
    # refund
    {"topic": "refund", "fare_type": "refundable",
     "refundable": True, "cancel_window_hr": 24, "refund_percent": 100},
    {"topic": "refund", "fare_type": "partial",
     "refundable": True, "cancel_window_hr": 12, "refund_percent": 50},
    {"topic": "refund", "fare_type": "non_refundable",
     "refundable": False, "cancel_window_hr": 0, "refund_percent": 0},
]


def _booking(
    *,
    booking_ref: str = "TRYP-TEST01",
    status: str = "confirmed",
    fare_type: str = "refundable",
    depart_date: str = "2026-08-12",
    total_price: Any = 78500,
    currency: str = "INR",
) -> dict:
    return {
        "booking_ref": booking_ref,
        "status": status,
        "fare_type": fare_type,
        "depart_date": depart_date,
        "total_price": total_price,
        "currency": currency,
    }


def _client(*bookings: dict) -> FakeClient:
    return FakeClient(bookings=list(bookings), policies=SEED_POLICIES)


# Reference "now": 2026-06-04 00:00 UTC — matches the seed comment.
NOW = datetime(2026, 6, 4, 0, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_refundable_far_future_full_refund():
    booking = _booking(
        booking_ref="TRYP-A1B2C3",
        fare_type="refundable",
        depart_date="2026-08-12",
        total_price=78500,
        currency="INR",
    )
    verdict = check_refund_eligibility(
        "TRYP-A1B2C3", now=NOW, client=_client(booking)
    )

    assert verdict.eligible is True
    assert verdict.refund_percent == 100
    assert verdict.refund_amount == Decimal("78500.00")
    assert verdict.currency == "INR"
    assert verdict.fare_type == "refundable"
    assert verdict.hours_to_departure is not None
    assert verdict.hours_to_departure > 24
    assert "refundable" in verdict.reason.lower()


def test_refundable_inside_cancel_window_no_refund():
    # Depart 2026-06-04 from a "now" of 2026-06-03 12:00 UTC → 12 hours out,
    # which is inside the 24-hour refundable cancel window.
    booking = _booking(
        fare_type="refundable", depart_date="2026-06-04", total_price=1450, currency="USD"
    )
    now = datetime(2026, 6, 3, 12, 0, 0, tzinfo=timezone.utc)
    verdict = check_refund_eligibility(
        booking["booking_ref"], now=now, client=_client(booking)
    )

    assert verdict.eligible is False
    assert verdict.refund_percent == 0
    assert verdict.refund_amount == Decimal("0.00")
    assert "cancel window" in verdict.reason.lower()
    assert verdict.currency == "USD"


def test_partial_far_future_fifty_percent():
    booking = _booking(
        booking_ref="TRYP-V2W3X4",
        fare_type="partial",
        depart_date="2026-11-05",
        total_price=690,
        currency="USD",
    )
    verdict = check_refund_eligibility(
        "TRYP-V2W3X4", now=NOW, client=_client(booking)
    )

    assert verdict.eligible is True
    assert verdict.refund_percent == 50
    assert verdict.refund_amount == Decimal("345.00")
    assert verdict.currency == "USD"
    assert "partial" in verdict.reason.lower()


def test_partial_inside_cancel_window_no_refund():
    # 6 hours before departure → inside the 12-hour partial cancel window.
    booking = _booking(
        fare_type="partial", depart_date="2026-06-04", total_price=42300, currency="INR"
    )
    now = datetime(2026, 6, 3, 18, 0, 0, tzinfo=timezone.utc)
    verdict = check_refund_eligibility(
        booking["booking_ref"], now=now, client=_client(booking)
    )

    assert verdict.eligible is False
    assert verdict.refund_percent == 0
    assert verdict.refund_amount == Decimal("0.00")
    assert "cancel window" in verdict.reason.lower()
    assert "partial" in verdict.reason.lower()


@pytest.mark.parametrize(
    "depart_date,now",
    [
        # Far future
        ("2026-09-03", NOW),
        # Same day but still future
        ("2026-06-05", datetime(2026, 6, 4, 23, 0, 0, tzinfo=timezone.utc)),
    ],
)
def test_non_refundable_never_eligible(depart_date: str, now: datetime):
    booking = _booking(
        fare_type="non_refundable",
        depart_date=depart_date,
        total_price=31900,
        currency="INR",
    )
    verdict = check_refund_eligibility(
        booking["booking_ref"], now=now, client=_client(booking)
    )

    assert verdict.eligible is False
    assert verdict.refund_percent == 0
    assert verdict.refund_amount == Decimal("0.00")
    assert "non-refundable" in verdict.reason.lower()


def test_booking_not_found():
    verdict = check_refund_eligibility(
        "TRYP-NOPE", now=NOW, client=_client()
    )

    assert verdict.eligible is False
    assert verdict.refund_percent == 0
    assert verdict.refund_amount == Decimal("0.00")
    assert verdict.reason == "Booking not found."
    assert verdict.booking_ref == "TRYP-NOPE"
    assert verdict.fare_type == ""
    assert verdict.hours_to_departure is None


@pytest.mark.parametrize("status", ["cancelled", "completed"])
def test_cancelled_or_completed_booking(status: str):
    booking = _booking(
        status=status,
        fare_type="refundable",
        depart_date="2026-12-01",
        total_price=50000,
    )
    verdict = check_refund_eligibility(
        booking["booking_ref"], now=NOW, client=_client(booking)
    )

    assert verdict.eligible is False
    assert verdict.refund_percent == 0
    assert status in verdict.reason.lower()


def test_past_departure_not_eligible():
    booking = _booking(
        # Note: status confirmed so the past-departure branch fires (not the
        # status branch). In reality a past trip would also be 'completed',
        # but the engine should still defend the past-date case independently.
        status="confirmed",
        fare_type="refundable",
        depart_date="2026-01-01",
        total_price=64200,
    )
    verdict = check_refund_eligibility(
        booking["booking_ref"], now=NOW, client=_client(booking)
    )

    assert verdict.eligible is False
    assert verdict.refund_percent == 0
    assert "departure" in verdict.reason.lower()
    assert verdict.hours_to_departure is not None
    assert verdict.hours_to_departure < 0


def test_decimal_precision_no_floating_drift():
    # 78500 * 100 / 100 must be exactly 78500.00 — no 78499.999... drift.
    booking = _booking(
        fare_type="refundable",
        depart_date="2026-08-12",
        total_price="78500",  # Supabase numeric arrives as string
        currency="INR",
    )
    verdict = check_refund_eligibility(
        booking["booking_ref"], now=NOW, client=_client(booking)
    )

    assert verdict.refund_amount == Decimal("78500.00")
    # And a partial-fare amount that would otherwise hit float trouble:
    booking2 = _booking(
        booking_ref="TRYP-PART",
        fare_type="partial",
        depart_date="2026-11-05",
        total_price="690.33",
        currency="USD",
    )
    verdict2 = check_refund_eligibility(
        "TRYP-PART", now=NOW, client=_client(booking2)
    )
    # 690.33 * 0.5 = 345.165 → HALF_UP → 345.17
    assert verdict2.refund_amount == Decimal("345.17")


@pytest.mark.parametrize(
    "currency,total_price,expected_amount",
    [
        ("INR", 78500, Decimal("78500.00")),
        ("USD", 1450, Decimal("1450.00")),
        ("EUR", 999.50, Decimal("999.50")),
    ],
)
def test_currency_passthrough(currency: str, total_price: Any, expected_amount: Decimal):
    booking = _booking(
        fare_type="refundable",
        depart_date="2026-08-12",
        total_price=total_price,
        currency=currency,
    )
    verdict = check_refund_eligibility(
        booking["booking_ref"], now=NOW, client=_client(booking)
    )

    assert verdict.currency == currency
    assert verdict.refund_amount == expected_amount


def test_now_injection_flips_verdict_around_cancel_window():
    """Same booking, two different `now`s, opposite verdicts.

    Locks in that `now` is actually plumbed through and that the 24-hour
    refundable boundary is the pivot.
    """
    booking = _booking(
        fare_type="refundable",
        depart_date="2026-06-10",
        total_price=10000,
        currency="INR",
    )

    # 48 hours before departure — outside the 24h window.
    outside = datetime(2026, 6, 8, 0, 0, 0, tzinfo=timezone.utc)
    # 6 hours before departure — well inside the 24h window.
    inside = datetime(2026, 6, 9, 18, 0, 0, tzinfo=timezone.utc)

    verdict_outside = check_refund_eligibility(
        booking["booking_ref"], now=outside, client=_client(booking)
    )
    verdict_inside = check_refund_eligibility(
        booking["booking_ref"], now=inside, client=_client(booking)
    )

    assert verdict_outside.eligible is True
    assert verdict_outside.refund_percent == 100
    assert verdict_inside.eligible is False
    assert verdict_inside.refund_percent == 0


def test_no_client_and_no_supabase_raises(monkeypatch):
    """If nothing is injected and Supabase isn't configured, raise loudly."""
    import db as db_module

    monkeypatch.setattr(db_module, "get_client", lambda: None)

    with pytest.raises(RuntimeError, match="Supabase not configured"):
        check_refund_eligibility("TRYP-A1B2C3")


def test_returns_pydantic_model_with_clean_json():
    booking = _booking(
        fare_type="refundable",
        depart_date="2026-08-12",
        total_price=78500,
        currency="INR",
    )
    verdict = check_refund_eligibility(
        booking["booking_ref"], now=NOW, client=_client(booking)
    )

    assert isinstance(verdict, RefundVerdict)
    dumped = verdict.model_dump(mode="json")
    # refund_amount must serialise as a JSON number, not a Decimal string.
    assert isinstance(dumped["refund_amount"], (int, float))
    assert dumped["refund_amount"] == 78500.0
    assert dumped["eligible"] is True


def test_depart_date_accepts_date_object():
    """Fake clients may return a real `date` object; engine must handle it."""
    booking = _booking(
        fare_type="refundable",
        depart_date=date(2026, 8, 12),  # not a string
        total_price=78500,
        currency="INR",
    )
    verdict = check_refund_eligibility(
        booking["booking_ref"], now=NOW, client=_client(booking)
    )

    assert verdict.eligible is True
    assert verdict.refund_percent == 100
