"""Deterministic refund eligibility engine.

This module is the rules half of the "three brains" split: the LLM never
computes a refund; it calls `check_refund_eligibility`, the rules engine
returns a verdict, and the LLM only explains that verdict aloud.

All policy values are loaded from the `policies` table — never hardcoded —
so the spoken explanation, the structured rules, and the eligibility
verdict all stay in lockstep with the seed.
"""

from __future__ import annotations

from datetime import datetime, time, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Optional

from pydantic import BaseModel, ConfigDict, field_serializer

import db


class RefundVerdict(BaseModel):
    """Structured refund verdict returned by the rules engine.

    `refund_amount` is a Decimal for exact money math but is serialised to
    a JSON number so the LLM tool-call response stays a clean number.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    eligible: bool
    refund_percent: int
    refund_amount: Decimal
    currency: str
    reason: str
    booking_ref: str
    fare_type: str
    hours_to_departure: Optional[float]

    @field_serializer("refund_amount")
    def _serialize_amount(self, value: Decimal) -> float:
        return float(value)


def _quantize(amount: Decimal) -> Decimal:
    """Round to 2dp using bankers-agnostic HALF_UP — money convention."""
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _fetch_one(client: Any, table: str, filters: dict[str, Any]) -> Optional[dict]:
    """Run a `select * from <table> where k=v and ...` against Supabase.

    Returns the first row or None. Kept tiny so the fake client in tests
    only has to mimic this exact chain.
    """
    query = client.table(table).select("*")
    for column, value in filters.items():
        query = query.eq(column, value)
    response = query.execute()
    rows = getattr(response, "data", None) or []
    return rows[0] if rows else None


def _hours_until(depart_date_value: Any, now: datetime) -> float:
    """Hours from `now` until midnight UTC of the depart_date.

    Supabase returns `date` columns as ISO strings ("2026-08-12"); the fake
    client may pass a `datetime.date` directly. Both are handled.
    """
    if isinstance(depart_date_value, str):
        # `date.fromisoformat` handles "YYYY-MM-DD" cleanly.
        from datetime import date as _date

        depart_date = _date.fromisoformat(depart_date_value)
    else:
        depart_date = depart_date_value

    depart_dt = datetime.combine(depart_date, time.min, tzinfo=timezone.utc)
    delta = depart_dt - now
    return delta.total_seconds() / 3600.0


def _not_found(booking_ref: str) -> RefundVerdict:
    return RefundVerdict(
        eligible=False,
        refund_percent=0,
        refund_amount=Decimal("0.00"),
        currency="",
        reason="Booking not found.",
        booking_ref=booking_ref,
        fare_type="",
        hours_to_departure=None,
    )


def check_refund_eligibility(
    booking_ref: str,
    *,
    now: Optional[datetime] = None,
    client: Any = None,
) -> RefundVerdict:
    """Return a deterministic refund verdict for `booking_ref`.

    `now` and `client` are injectable so tests stay hermetic. Production
    callers pass neither and get UTC now + the cached Supabase client.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        # Treat naive datetimes as UTC so test fixtures stay terse.
        now = now.replace(tzinfo=timezone.utc)

    if client is None:
        client = db.get_client()
        if client is None:
            raise RuntimeError("Supabase not configured")

    booking = _fetch_one(client, "bookings", {"booking_ref": booking_ref})
    if booking is None:
        return _not_found(booking_ref)

    fare_type: str = booking.get("fare_type") or ""
    status: str = (booking.get("status") or "").lower()
    currency: str = booking.get("currency") or ""
    total_price = Decimal(str(booking.get("total_price") or "0"))

    hours_to_departure = _hours_until(booking.get("depart_date"), now)

    if status in {"cancelled", "completed"}:
        return RefundVerdict(
            eligible=False,
            refund_percent=0,
            refund_amount=Decimal("0.00"),
            currency=currency,
            reason=f"Booking status is '{status}' — no refund available.",
            booking_ref=booking_ref,
            fare_type=fare_type,
            hours_to_departure=hours_to_departure,
        )

    if hours_to_departure < 0:
        return RefundVerdict(
            eligible=False,
            refund_percent=0,
            refund_amount=Decimal("0.00"),
            currency=currency,
            reason="Departure has already occurred — no refund available.",
            booking_ref=booking_ref,
            fare_type=fare_type,
            hours_to_departure=hours_to_departure,
        )

    refund_policy = _fetch_one(
        client, "policies", {"topic": "refund", "fare_type": fare_type}
    )
    if refund_policy is None:
        return RefundVerdict(
            eligible=False,
            refund_percent=0,
            refund_amount=Decimal("0.00"),
            currency=currency,
            reason=f"No refund policy on file for fare type '{fare_type}'.",
            booking_ref=booking_ref,
            fare_type=fare_type,
            hours_to_departure=hours_to_departure,
        )

    # Cancel window lives on the cancellation policy per §9 / brief.
    cancel_policy = _fetch_one(
        client, "policies", {"topic": "cancellation", "fare_type": fare_type}
    )
    cancel_window_hr = int(
        (cancel_policy or {}).get("cancel_window_hr")
        or refund_policy.get("cancel_window_hr")
        or 0
    )

    policy_refundable = bool(refund_policy.get("refundable"))
    policy_percent = int(refund_policy.get("refund_percent") or 0)

    inside_window = hours_to_departure < cancel_window_hr
    hours_display = int(round(hours_to_departure))

    if not policy_refundable:
        return RefundVerdict(
            eligible=False,
            refund_percent=0,
            refund_amount=Decimal("0.00"),
            currency=currency,
            reason=f"Non-refundable fare → no refund.",
            booking_ref=booking_ref,
            fare_type=fare_type,
            hours_to_departure=hours_to_departure,
        )

    # Partial fares carry a flat percent (50% per seed), but only outside
    # the cancel window. Inside the window the fare turns non-refundable —
    # this matches the policy_text on the partial row in the seed and is
    # the judgment call called out in the brief.
    if fare_type == "partial":
        if inside_window:
            return RefundVerdict(
                eligible=False,
                refund_percent=0,
                refund_amount=Decimal("0.00"),
                currency=currency,
                reason=(
                    f"Partial fare cancelled inside the {cancel_window_hr}-hour "
                    "cancel window → no refund."
                ),
                booking_ref=booking_ref,
                fare_type=fare_type,
                hours_to_departure=hours_to_departure,
            )
        amount = _quantize(total_price * Decimal(policy_percent) / Decimal(100))
        return RefundVerdict(
            eligible=True,
            refund_percent=policy_percent,
            refund_amount=amount,
            currency=currency,
            reason=(
                f"Partial fare, {hours_display} hours before departure "
                f"→ {policy_percent}% refund."
            ),
            booking_ref=booking_ref,
            fare_type=fare_type,
            hours_to_departure=hours_to_departure,
        )

    # Refundable path: full percent outside the window, drops to 0 inside.
    if inside_window:
        return RefundVerdict(
            eligible=False,
            refund_percent=0,
            refund_amount=Decimal("0.00"),
            currency=currency,
            reason=(
                f"Refundable fare cancelled inside the {cancel_window_hr}-hour "
                "cancel window → no refund."
            ),
            booking_ref=booking_ref,
            fare_type=fare_type,
            hours_to_departure=hours_to_departure,
        )

    amount = _quantize(total_price * Decimal(policy_percent) / Decimal(100))
    return RefundVerdict(
        eligible=True,
        refund_percent=policy_percent,
        refund_amount=amount,
        currency=currency,
        reason=(
            f"Refundable fare, {hours_display} hours before departure "
            f"→ {policy_percent}% refund."
        ),
        booking_ref=booking_ref,
        fare_type=fare_type,
        hours_to_departure=hours_to_departure,
    )
